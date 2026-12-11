"""Defensible Python statistical engine: correlation, Newey-West HAC, block bootstrap, event comparison, and bounded combinations."""
from __future__ import annotations

import math
import random
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from .research_catalog import IST, load_series_observations
from .store import get_root


def _parse_dt(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=IST)
        return dt.astimezone(IST)
    except ValueError:
        return None


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _median(xs: list[float]) -> float | None:
    if not xs:
        return None
    s = sorted(xs)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _std_pop(xs: list[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mu = _mean(xs)
    var = sum((x - mu) ** 2 for x in xs) / n
    return math.sqrt(max(0.0, var))


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2 or len(ys) != n:
        return None
    mx = _mean(xs)
    my = _mean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    sxx = sum(a * a for a in dx)
    syy = sum(b * b for b in dy)
    if sxx <= 1e-18 or syy <= 1e-18:
        return None
    return max(-1.0, min(1.0, sum(a * b for a, b in zip(dx, dy)) / math.sqrt(sxx * syy)))


def _avg_ranks(vals: list[float]) -> list[float]:
    n = len(vals)
    indexed = sorted(enumerate(vals), key=lambda p: p[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 2 or len(xs) != len(ys):
        return None
    return _pearson(_avg_ranks(xs), _avg_ranks(ys))


def _acf1(xs: list[float]) -> float | None:
    if len(xs) < 4:
        return None
    return _pearson(xs[:-1], xs[1:])


def _two_sided_normal_p(z: float) -> float:
    return max(0.0, min(1.0, math.erfc(abs(z) / math.sqrt(2.0))))


def _ols_and_newey_west(xs: list[float], ys: list[float]) -> dict[str, Any]:
    n = len(xs)
    if n < 4:
        return {
            "slope": None,
            "intercept": None,
            "t_stat_hac": None,
            "p_value_hac": None,
            "nw_lags": 0,
        }
    mx = _mean(xs)
    my = _mean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    sxx = sum(a * a for a in dx)
    syy = sum(b * b for b in dy)
    if sxx <= 1e-18 or syy <= 1e-18:
        return {
            "slope": None,
            "intercept": None,
            "t_stat_hac": None,
            "p_value_hac": None,
            "nw_lags": 0,
        }
    b = sum(a * c for a, c in zip(dx, dy)) / sxx
    a = my - b * mx
    resids = [y - (a + b * x) for x, y in zip(xs, ys)]

    # Bartlett-kernel Newey-West HAC variance on OLS slope b
    q_lags = max(1, min(5, int(4.0 * ((n / 100.0) ** (2.0 / 9.0))) or 1))
    scores = [dx[i] * resids[i] for i in range(n)]
    omega = sum(s * s for s in scores)
    for lag in range(1, min(q_lags + 1, n)):
        w = 1.0 - (lag / (q_lags + 1.0))
        gamma_l = sum(scores[t] * scores[t - lag] for t in range(lag, n))
        omega += 2.0 * w * gamma_l
    omega = max(omega, 1e-18)
    var_b = omega / (sxx * sxx)
    se_b = math.sqrt(var_b) if var_b > 0 else None
    t_hac = (b / se_b) if (se_b is not None and se_b > 1e-15) else None
    p_hac = _two_sided_normal_p(t_hac) if t_hac is not None else None
    return {
        "slope": round(b, 8),
        "intercept": round(a, 6),
        "t_stat_hac": round(t_hac, 4) if t_hac is not None else None,
        "p_value_hac": round(p_hac, 6) if p_hac is not None else None,
        "nw_lags": q_lags,
    }


def _block_bootstrap_r_ci(xs: list[float], ys: list[float], *, n_boot: int = 300, seed: int = 42) -> list[float] | None:
    n = len(xs)
    if n < 6:
        return None
    block_len = max(2, min(5, int(round(n ** (1.0 / 3.0)))))
    rng = random.Random(seed)
    rs: list[float] = []
    for _ in range(n_boot):
        bx: list[float] = []
        by: list[float] = []
        while len(bx) < n:
            start = rng.randrange(0, n)
            for off in range(block_len):
                idx = (start + off) % n
                bx.append(xs[idx])
                by.append(ys[idx])
                if len(bx) >= n:
                    break
        r_val = _pearson(bx, by)
        if r_val is not None:
            rs.append(r_val)
    if len(rs) < 20:
        return None
    rs.sort()
    lo = rs[int(0.025 * (len(rs) - 1))]
    hi = rs[int(0.975 * (len(rs) - 1))]
    return [round(lo, 4), round(hi, 4)]


def _extract_metric_value(obs: dict[str, Any], meta: dict[str, Any], transform: str) -> tuple[float | None, str]:
    vk = meta.get("value_kind")
    if transform == "level":
        return obs.get("level"), str(meta.get("unit") or "level")
    if transform == "return_pct" or (transform == "auto" and vk == "price_return"):
        return obs.get("return_pct"), "% daily return"
    if transform == "rate_change" or (transform == "auto" and vk == "rate_change"):
        return obs.get("return_pct"), "percentage point change"
    # Flows & counts default to native net value
    return obs.get("level"), str(meta.get("unit") or "value")


def _compute_core_pair_stats(xs: list[float], ys: list[float]) -> dict[str, Any]:
    n = len(xs)
    r_val = _pearson(xs, ys)
    rho_val = _spearman(xs, ys)
    sx = _std_pop(xs)
    sy = _std_pop(ys)
    if n < 4 or sx <= 1e-18 or sy <= 1e-18 or r_val is None:
        reason = (
            "constant_series_zero_variance"
            if (n >= 2 and (sx <= 1e-18 or sy <= 1e-18))
            else "insufficient_matched_observations"
        )
        return {
            "status": "degenerate_constant_or_insufficient",
            "reason": reason,
            "n": n,
            "pearson_r": None,
            "spearman_rho": None,
            "r_squared": None,
            "p_value_hac": None,
            "t_stat_hac": None,
            "block_boot_ci95_r": None,
            "slope": None,
            "intercept": None,
            "acf1_x": _acf1(xs),
            "acf1_y": _acf1(ys),
        }
    hac = _ols_and_newey_west(xs, ys)
    ci = _block_bootstrap_r_ci(xs, ys)
    return {
        "status": "ok",
        "reason": None,
        "n": n,
        "pearson_r": round(r_val, 4),
        "spearman_rho": round(rho_val, 4) if rho_val is not None else None,
        "r_squared": round(r_val * r_val, 4),
        "p_value_hac": hac["p_value_hac"],
        "t_stat_hac": hac["t_stat_hac"],
        "nw_lags": hac["nw_lags"],
        "block_boot_ci95_r": ci,
        "slope": hac["slope"],
        "intercept": hac["intercept"],
        "acf1_x": round(_acf1(xs), 4) if _acf1(xs) is not None else None,
        "acf1_y": round(_acf1(ys), 4) if _acf1(ys) is not None else None,
    }


def compare_series(
    x_series_id: str,
    y_series_id: str,
    *,
    x_transform: str = "auto",
    y_transform: str = "auto",
    control_series_id: str | None = None,
    lag_days: int = 0,
    alignment: str = "same_calendar_date",
    start_date: str | None = None,
    end_date: str | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Run defensible Python pair correlation, HAC uncertainty, outlier sensitivity, timing audit, and optional FX control."""
    resolved_root = Path(root) if root is not None else get_root()
    if x_series_id == y_series_id:
        raise ValueError("x_series_id and y_series_id must be distinct.")
    if lag_days < 0 or lag_days > 5:
        raise ValueError("lag_days is bounded cleanly between 0 and 5.")

    x_pack = load_series_observations(x_series_id, start_date=start_date, end_date=end_date, db=db, root=resolved_root)
    y_pack = load_series_observations(y_series_id, start_date=start_date, end_date=end_date, db=db, root=resolved_root)
    c_pack = (
        load_series_observations(control_series_id, start_date=start_date, end_date=end_date, db=db, root=resolved_root)
        if control_series_id and control_series_id not in (x_series_id, y_series_id)
        else None
    )

    x_meta, y_meta = x_pack["meta"], y_pack["meta"]
    x_obs = x_pack["observations"]
    y_obs = y_pack["observations"]
    y_dates = [o["date"] for o in y_obs]
    y_map = {o["date"]: o for o in y_obs}
    c_map = {o["date"]: o for o in c_pack["observations"]} if c_pack else {}

    all_x_dates = [o["date"] for o in x_obs]
    matched_points: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    excluded_counts: dict[str, int] = {}

    def _excl(d: str, reason: str, detail: str) -> None:
        excluded_counts[reason] = excluded_counts.get(reason, 0) + 1
        excluded.append({"date": d, "status": "excluded", "reason": reason, "detail": detail})

    timing_after_driver_count = 0
    timing_unknown_count = 0

    for idx_x, xo in enumerate(x_obs):
        xd = xo["date"]
        x_val, x_unit_used = _extract_metric_value(xo, x_meta, x_transform)
        if x_val is None:
            _excl(xd, "missing_first_return_or_value", f"No usable {x_transform} metric on {xd} for {x_series_id}")
            continue

        if lag_days == 0:
            yd = xd
            yo = y_map.get(yd)
            if yo is None:
                _excl(xd, "no_target_observation_on_date", f"{y_series_id} has no observation on {xd}")
                continue
        else:
            # Strict lag on target's own scheduled observation grid without skipping missing target bars
            if xd in y_map:
                pos = y_dates.index(xd)
                if pos + lag_days >= len(y_dates):
                    _excl(xd, "missing_next_scheduled_observation", f"No t+{lag_days} observation after {xd} for {y_series_id}")
                    continue
                yd = y_dates[pos + lag_days]
                yo = y_map[yd]
            else:
                _excl(xd, "missing_base_target_date_for_lag", f"Cannot anchor t+{lag_days} lag because {y_series_id} missing on {xd}")
                continue

        y_val, y_unit_used = _extract_metric_value(yo, y_meta, y_transform)
        if y_val is None:
            _excl(xd, "missing_target_return", f"{y_series_id} lacks prior close to compute return on {yd}")
            continue

        x_avail = _parse_dt(xo.get("available_at"))
        y_avail = _parse_dt(yo.get("available_at"))
        if x_avail is None or y_avail is None:
            timing_unknown_count += 1
            prior_ok = None
        else:
            prior_ok = x_avail <= y_avail
            if lag_days == 0 and y_avail > x_avail:
                timing_after_driver_count += 1

        if alignment == "strict_prior_available" and prior_ok is not True:
            _excl(
                xd,
                "not_available_before_target_decision_time",
                f"{x_series_id} available_at={xo.get('available_at')} not provably prior to {y_series_id} ({yd}) available_at={yo.get('available_at')}",
            )
            continue

        ctrl_val = None
        if c_pack is not None:
            co = c_map.get(yd if lag_days > 0 else xd)
            if co is not None:
                ctrl_val, _ = _extract_metric_value(co, c_pack["meta"], "auto")

        matched_points.append({
            "date": xd,
            "target_date": yd,
            "x": round(float(x_val), 6),
            "y": round(float(y_val), 6),
            "x_level": xo.get("level"),
            "y_level": yo.get("level"),
            "x_unit": x_unit_used,
            "y_unit": y_unit_used,
            "x_venue": xo.get("venue"),
            "y_venue": yo.get("venue"),
            "x_source": xo.get("source"),
            "y_source": yo.get("source"),
            "x_available_at": xo.get("available_at"),
            "y_available_at": yo.get("available_at"),
            "publication_known_both": bool(xo.get("publication_date_known") and yo.get("publication_date_known")),
            "x_prior_to_y": prior_ok,
            "control_val": round(float(ctrl_val), 6) if ctrl_val is not None else None,
            "status": "included",
        })

    xs = [p["x"] for p in matched_points]
    ys = [p["y"] for p in matched_points]
    core = _compute_core_pair_stats(xs, ys)

    # Outlier sensitivity (z-score combined extremeness)
    outlier_sensitivity: dict[str, Any] = {"available": False}
    if core["status"] == "ok" and len(matched_points) >= 6:
        mx, my = _mean(xs), _mean(ys)
        sx, sy = max(_std_pop(xs), 1e-12), max(_std_pop(ys), 1e-12)
        ranked_pts = sorted(
            range(len(matched_points)),
            key=lambda i: abs((xs[i] - mx) / sx) + abs((ys[i] - my) / sy),
            reverse=True,
        )
        for rank_idx, pt_i in enumerate(ranked_pts, start=1):
            matched_points[pt_i]["outlier_rank"] = rank_idx
        top1_idx = ranked_pts[0]
        xs_no1 = [xs[i] for i in range(len(xs)) if i != top1_idx]
        ys_no1 = [ys[i] for i in range(len(ys)) if i != top1_idx]
        no1 = _compute_core_pair_stats(xs_no1, ys_no1)
        no2 = None
        if len(matched_points) >= 10:
            drop2 = set(ranked_pts[:2])
            no2 = _compute_core_pair_stats(
                [xs[i] for i in range(len(xs)) if i not in drop2],
                [ys[i] for i in range(len(ys)) if i not in drop2],
            )
        base_r = core["pearson_r"]
        no1_r = no1.get("pearson_r")
        sign_flipped = base_r is not None and no1_r is not None and (base_r * no1_r <= 0 or abs(base_r - no1_r) >= 0.2)
        outlier_sensitivity = {
            "available": True,
            "top_extreme_date": matched_points[top1_idx]["date"],
            "pearson_r_full": base_r,
            "pearson_r_without_top1": no1_r,
            "spearman_rho_without_top1": no1.get("spearman_rho"),
            "pearson_r_without_top2": no2.get("pearson_r") if no2 else None,
            "outlier_driven_warning": sign_flipped,
        }

    # Control partial correlation & stratified subgroups (e.g. USD/INR weakening vs strengthening)
    control_analysis: dict[str, Any] | None = None
    if c_pack is not None:
        triples = [p for p in matched_points if p.get("control_val") is not None]
        if len(triples) >= 6:
            tx = [p["x"] for p in triples]
            ty = [p["y"] for p in triples]
            tc = [float(p["control_val"]) for p in triples]
            r_xy = _pearson(tx, ty)
            r_xc = _pearson(tx, tc)
            r_yc = _pearson(ty, tc)
            partial_r = None
            if r_xy is not None and r_xc is not None and r_yc is not None:
                denom = math.sqrt(max(0.0, (1.0 - r_xc * r_xc) * (1.0 - r_yc * r_yc)))
                if denom > 1e-12:
                    partial_r = round(max(-1.0, min(1.0, (r_xy - r_xc * r_yc) / denom)), 4)
            pos_grp = [p for p in triples if float(p["control_val"]) > 0]
            neg_grp = [p for p in triples if float(p["control_val"]) <= 0]
            control_analysis = {
                "control_series_id": control_series_id,
                "matched_triple_count": len(triples),
                "uncontrolled_pearson_r": round(r_xy, 4) if r_xy is not None else None,
                "partial_pearson_r": partial_r,
                "stratum_positive_control": _compute_core_pair_stats([p["x"] for p in pos_grp], [p["y"] for p in pos_grp]),
                "stratum_nonpositive_control": _compute_core_pair_stats([p["x"] for p in neg_grp], [p["y"] for p in neg_grp]),
            }
        else:
            control_analysis = {
                "control_series_id": control_series_id,
                "matched_triple_count": len(triples),
                "status": "insufficient_matched_control_observations",
            }

    # Later untouched chronological validation split when sample size permits (n >= 40)
    validation_split: dict[str, Any] = {"available": False, "reason": "Sample n < 40; too short for chronological holdout split."}
    if len(matched_points) >= 40:
        cut = int(len(matched_points) * 0.8)
        disc_pts = matched_points[:cut]
        hold_pts = matched_points[cut:]
        if len(disc_pts) >= 12 and len(hold_pts) >= 8:
            validation_split = {
                "available": True,
                "split_date": hold_pts[0]["date"],
                "discovery_range": f"{disc_pts[0]['date']} to {disc_pts[-1]['date']}",
                "validation_range": f"{hold_pts[0]['date']} to {hold_pts[-1]['date']}",
                "discovery": _compute_core_pair_stats([p["x"] for p in disc_pts], [p["y"] for p in disc_pts]),
                "validation_untouched": _compute_core_pair_stats([p["x"] for p in hold_pts], [p["y"] for p in hold_pts]),
            }

    # Timing disclosure
    if timing_unknown_count == len(matched_points) and matched_points:
        timing_note = "Publication times unknown for matched points; cannot establish predictive information priority."
    elif lag_days == 0 and timing_after_driver_count > 0:
        timing_note = (
            f"Same-calendar-date descriptive pairing: {timing_after_driver_count}/{len(matched_points)} target closes "
            f"(e.g. {y_series_id} ~{y_meta.get('publication_time')}) settle AFTER {x_series_id} close ({x_meta.get('publication_time')})."
        )
    elif lag_days > 0:
        timing_note = f"Lagged comparison (t -> t+{lag_days} scheduled session on {y_series_id})."
    else:
        timing_note = f"Alignment mode: {alignment}."

    return {
        "x_series_id": x_series_id,
        "y_series_id": y_series_id,
        "x_name": x_meta["name"],
        "y_name": y_meta["name"],
        "x_unit": matched_points[0]["x_unit"] if matched_points else x_meta["unit"],
        "y_unit": matched_points[0]["y_unit"] if matched_points else y_meta["unit"],
        "x_venue": x_meta["venue"],
        "y_venue": y_meta["venue"],
        "x_sign_convention": x_meta.get("sign_convention"),
        "y_sign_convention": y_meta.get("sign_convention"),
        "lag_days": lag_days,
        "alignment": alignment,
        "timing_note": timing_note,
        "timing_unknown_count": timing_unknown_count,
        "total_candidate_dates": len(all_x_dates),
        "matched_count": len(matched_points),
        "excluded_count": len(excluded),
        "excluded_reasons": excluded_counts,
        "date_range": f"{matched_points[0]['date']} to {matched_points[-1]['date']}" if matched_points else None,
        "stats": core,
        "outlier_sensitivity": outlier_sensitivity,
        "control_analysis": control_analysis,
        "validation_split": validation_split,
        "matched_points": matched_points,
        "excluded_observations": excluded,
    }


def run_event_study(
    trigger_series_id: str,
    target_series_id: str,
    *,
    condition: str = "negative",
    threshold: float = 0.0,
    horizon_lag: int = 0,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Compare target outcomes during/after trigger condition (e.g. FPI net_cr < 0) vs disclosed baseline group."""
    pair = compare_series(
        trigger_series_id,
        target_series_id,
        lag_days=horizon_lag,
        alignment="same_calendar_date",
        db=db,
        root=root,
    )
    pts = pair["matched_points"]

    def _is_trigger(v: float) -> bool:
        if condition == "positive":
            return v > threshold
        return v < threshold

    trig = [p for p in pts if _is_trigger(float(p["x"]))]
    base = [p for p in pts if not _is_trigger(float(p["x"]))]

    def _summarize(grp: list[dict[str, Any]], label: str) -> dict[str, Any]:
        ys = [float(p["y"]) for p in grp]
        neg_cnt = sum(1 for y in ys if y < 0.0)
        flat_cnt = sum(1 for y in ys if y == 0.0)
        pos_cnt = sum(1 for y in ys if y > 0.0)
        n = len(ys)
        return {
            "label": label,
            "count": n,
            "mean_y": round(_mean(ys), 4) if n > 0 else None,
            "median_y": round(_median(ys), 4) if _median(ys) is not None else None,
            "negative_count": neg_cnt,
            "flat_count": flat_cnt,
            "positive_count": pos_cnt,
            "negative_rate_pct": round(100.0 * neg_cnt / n, 2) if n > 0 else None,
            "negative_fraction": f"{neg_cnt}/{n}",
        }

    trig_sum = _summarize(trig, f"{trigger_series_id} {'<' if condition == 'negative' else '>'} {threshold}")
    base_sum = _summarize(base, f"Baseline (non-{condition}: {trigger_series_id} {'>=' if condition == 'negative' else '<='} {threshold})")

    mean_diff = (
        round(trig_sum["mean_y"] - base_sum["mean_y"], 4)
        if (trig_sum["mean_y"] is not None and base_sum["mean_y"] is not None)
        else None
    )
    rate_diff = (
        round(trig_sum["negative_rate_pct"] - base_sum["negative_rate_pct"], 2)
        if (trig_sum["negative_rate_pct"] is not None and base_sum["negative_rate_pct"] is not None)
        else None
    )

    if len(pts) == 0:
        status = "insufficient_data"
    elif trig_sum["count"] == 0 or base_sum["count"] == 0:
        status = "partial_baseline_missing"
    else:
        status = "ok"

    return {
        "status": status,
        "trigger_series_id": trigger_series_id,
        "target_series_id": target_series_id,
        "condition": f"{condition} (threshold={threshold})",
        "horizon_lag": horizon_lag,
        "timing_note": pair["timing_note"],
        "date_range": pair["date_range"],
        "matched_total": len(pts),
        "excluded_count": pair["excluded_count"],
        "excluded_reasons": pair["excluded_reasons"],
        "trigger_group": trig_sum,
        "baseline_group": base_sum,
        "difference_mean_y": mean_diff,
        "difference_negative_rate_pct": rate_diff,
    }


def run_bounded_feature_combinations(
    target_series_id: str,
    factor_a_id: str,
    factor_b_id: str | None = None,
    *,
    max_combinations: int = 8,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Evaluate a small bounded grid of single-factor, joint (A & B same date), and sequential (A[t] -> B[t+1]) conditions."""
    resolved_root = Path(root) if root is not None else get_root()
    pa = load_series_observations(factor_a_id, db=db, root=resolved_root)
    pt = load_series_observations(target_series_id, db=db, root=resolved_root)
    pb = load_series_observations(factor_b_id, db=db, root=resolved_root) if factor_b_id else None

    amap = {o["date"]: o for o in pa["observations"]}
    tmap = {o["date"]: o for o in pt["observations"]}
    bmap = {o["date"]: o for o in pb["observations"]} if pb else {}
    tdates = sorted(tmap)
    t_idx = {d: i for i, d in enumerate(tdates)}

    specs: list[dict[str, Any]] = [
        {"id": "A_pos_lag0", "label": f"{factor_a_id} > 0 (same date t)", "lag": 0, "fn": lambda a, b: a > 0},
        {"id": "A_neg_lag0", "label": f"{factor_a_id} < 0 (same date t)", "lag": 0, "fn": lambda a, b: a < 0},
        {"id": "A_pos_lag1", "label": f"{factor_a_id}[t] > 0 -> {target_series_id}[t+1]", "lag": 1, "fn": lambda a, b: a > 0},
    ]
    if pb is not None:
        specs.extend([
            {"id": "B_pos_lag0", "label": f"{factor_b_id} > 0 (same date t)", "lag": 0, "fn": lambda a, b: b is not None and b > 0},
            {"id": "A_and_B_same_date", "label": f"{factor_a_id} > 0 AND {factor_b_id} > 0 (same date t)", "lag": 0, "fn": lambda a, b: b is not None and a > 0 and b > 0},
            {"id": "A_pos_then_B_pos_next", "label": f"{factor_a_id}[t] > 0 followed by {factor_b_id}[t+1] > 0 -> {target_series_id}[t+1]", "lag": 1, "seq": True},
        ])
    specs = specs[: max(1, min(12, max_combinations))]

    results: list[dict[str, Any]] = []
    common_dates = sorted(set(amap) & set(tmap) & (set(bmap) if pb else set(tmap)))
    for sp in specs:
        lag = int(sp.get("lag") or 0)
        hit_vals: list[float] = []
        base_vals: list[float] = []
        for d in common_dates:
            ao = amap.get(d)
            av, _ = _extract_metric_value(ao, pa["meta"], "auto") if ao else (None, "")
            if av is None:
                continue
            pos = t_idx.get(d)
            if pos is None or pos + lag >= len(tdates):
                continue
            yd = tdates[pos + lag]
            yo = tmap.get(yd)
            yv, _ = _extract_metric_value(yo, pt["meta"], "auto") if yo else (None, "")
            if yv is None:
                continue
            if sp.get("seq") and pb is not None:
                bo_prev = bmap.get(d)
                bo_next = bmap.get(yd)
                b_next_val, _ = _extract_metric_value(bo_next, pb["meta"], "auto") if bo_next else (None, "")
                if bo_prev is None or b_next_val is None:
                    continue
                is_hit = av > 0 and b_next_val > 0
            else:
                bo = bmap.get(d) if pb else None
                bv, _ = _extract_metric_value(bo, pb["meta"], "auto") if (pb and bo) else (None, "")
                is_hit = bool(sp["fn"](av, bv))
            if is_hit:
                hit_vals.append(float(yv))
            else:
                base_vals.append(float(yv))

        nh = len(hit_vals)
        nb = len(base_vals)
        results.append({
            "combo_id": sp["id"],
            "label": sp["label"],
            "lag": lag,
            "sequential": bool(sp.get("seq")),
            "hit_count": nh,
            "baseline_count": nb,
            "hit_mean_target": round(_mean(hit_vals), 4) if nh else None,
            "baseline_mean_target": round(_mean(base_vals), 4) if nb else None,
            "hit_negative_pct": round(100.0 * sum(1 for y in hit_vals if y < 0) / nh, 2) if nh else None,
        })

    return {
        "target_series_id": target_series_id,
        "combinations_tried": len(results),
        "lags_tried": sorted({int(r["lag"]) for r in results}),
        "horizons_tried": [f"t+{l}" for l in sorted({int(r["lag"]) for r in results})],
        "max_combinations_cap": max_combinations,
        "combinations": results,
    }
