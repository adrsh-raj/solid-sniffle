"""Multi-run comparison, incompatibility disclosure, run diffs & marginal book contribution."""
from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
import pandas as pd

from ..signals.base import clean_optional_float
from ..validation.statistics import non_annualized_sharpe

ComparisonPolicy = Literal["strict_fail", "common_dates", "union_sparse_disclosure"]


def _extract_run_series(run_obj: dict[str, Any]) -> tuple[pd.Series, pd.Series, pd.Series]:
    led = run_obj.get("ledger") or []
    ts = pd.to_datetime([r["timestamp"] for r in led])
    eq = pd.Series([float(r["equity"]) for r in led], index=ts).sort_index()
    dd = pd.Series([float(r.get("drawdown", 0.0)) for r in led], index=ts).sort_index()
    inv = pd.Series([float(r.get("invested", 0.0)) / max(float(r["equity"]), 1e-6) for r in led], index=ts).sort_index()
    return eq, dd, inv


def compare_runs(
    runs: list[dict[str, Any]],
    *,
    comparison_policy: ComparisonPolicy = "common_dates",
    rolling_window: int = 20,
    benchmark_run_id: str | None = None,
) -> dict[str, Any]:
    """Compare N runs cleanly with strict incompatibility checks and NO silent forward-filling."""
    if len(runs) < 2:
        raise ValueError("Comparison requires at least 2 runs")

    run_ids = [str(r["id"]) for r in runs]
    eq_map: dict[str, pd.Series] = {}
    dd_map: dict[str, pd.Series] = {}
    ret_map: dict[str, pd.Series] = {}
    date_sets: list[set] = []
    cost_models = set()
    cost_modes = set()
    synthetics = set()

    for r in runs:
        rid = str(r["id"])
        eq, dd, _ = _extract_run_series(r)
        eq_map[rid] = eq
        dd_map[rid] = dd
        ret_map[rid] = eq.pct_change().fillna(0.0)
        date_sets.append(set(eq.index))
        cfg = r.get("config") or {}
        cost_models.add(str(cfg.get("cost_model", "zero")))
        prov = r.get("provenance") or {}
        cost_modes.add(str(prov.get("cost_mode", "ILLUSTRATIVE")))
        synthetics.add(bool(r.get("synthetic", False)))

    common_dates = sorted(set.intersection(*date_sets))
    union_dates = sorted(set.union(*date_sets))

    incompatibilities: list[str] = []
    if len(common_dates) < len(union_dates):
        incompatibilities.append(
            f"Date range mismatch across runs: common={len(common_dates)} dates vs union={len(union_dates)} dates"
        )
    if len(cost_models) > 1 or len(cost_modes) > 1:
        incompatibilities.append(
            f"Cost basis differs across runs: schedules={sorted(cost_models)}, modes={sorted(cost_modes)}"
        )
    if len(synthetics) > 1:
        incompatibilities.append("Mixing SYNTHETIC runs with HISTORICAL RESEARCH runs")

    if incompatibilities and comparison_policy == "strict_fail":
        raise ValueError("Run comparison blocked under strict_fail policy: " + "; ".join(incompatibilities))
    if len(common_dates) < 3:
        raise ValueError("Fewer than 3 overlapping dates exist across selected runs")

    target_dates = common_dates if comparison_policy in ("common_dates", "strict_fail") else union_dates

    # Rebased equity (100 start) & return frame NEVER forward-filled!
    rebased_curves: dict[str, list[dict[str, Any]]] = {}
    roll_series: dict[str, list[dict[str, Any]]] = {}
    ret_df = pd.DataFrame({rid: ret_map[rid].reindex(target_dates) for rid in run_ids})
    bench_id = benchmark_run_id if benchmark_run_id in run_ids else run_ids[0]
    bench_r = ret_df[bench_id]

    rw = min(rolling_window, max(5, len(common_dates) // 3))
    metrics_rows: list[dict[str, Any]] = []

    for r in runs:
        rid = str(r["id"])
        eq_al = eq_map[rid].reindex(target_dates)
        dd_al = dd_map[rid].reindex(target_dates)
        first_valid = eq_al.dropna().iloc[0] if not eq_al.dropna().empty else 1.0
        rebased = (eq_al / first_valid) * 100.0
        rebased_curves[rid] = [
            {
                "timestamp": str(dt),
                "rebased_100": clean_optional_float(float(rebased.loc[dt])) if pd.notna(rebased.loc[dt]) else None,
                "log_rebased": clean_optional_float(math.log(max(float(rebased.loc[dt]), 1e-6))) if pd.notna(rebased.loc[dt]) else None,
                "drawdown": clean_optional_float(float(dd_al.loc[dt])) if pd.notna(dd_al.loc[dt]) else None,
            }
            for dt in target_dates
        ]

        r_ser = ret_df[rid]
        r_mu = r_ser.rolling(rw, min_periods=5).mean()
        r_sd = r_ser.rolling(rw, min_periods=5).std(ddof=1)
        r_sr = (r_mu / r_sd.replace(0.0, np.nan)) * math.sqrt(252.0)
        r_vol = r_sd * math.sqrt(252.0)
        cov_b = r_ser.rolling(rw, min_periods=5).cov(bench_r)
        var_b = bench_r.rolling(rw, min_periods=5).var(ddof=1).replace(0.0, np.nan)
        r_beta = cov_b / var_b
        roll_series[rid] = [
            {
                "timestamp": str(dt),
                "rolling_sharpe": clean_optional_float(float(r_sr.loc[dt])) if pd.notna(r_sr.loc[dt]) else None,
                "rolling_vol": clean_optional_float(float(r_vol.loc[dt])) if pd.notna(r_vol.loc[dt]) else None,
                "rolling_beta": clean_optional_float(float(r_beta.loc[dt])) if pd.notna(r_beta.loc[dt]) else None,
            }
            for dt in target_dates
        ]

        r_clean = r_ser.dropna().to_numpy(dtype=float)
        sr, _, _, _ = non_annualized_sharpe(r_clean)
        m = r.get("metrics") or {}
        cfg = r.get("config") or {}
        metrics_rows.append({
            "run_id": rid,
            "strategy": cfg.get("strategy", ""),
            "cost_model": cfg.get("cost_model", ""),
            "synthetic": bool(r.get("synthetic", False)),
            "total_return": clean_optional_float(float(m.get("total_return", 0.0))),
            "sharpe": round(sr * math.sqrt(252.0), 4) if sr is not None else None,
            "max_drawdown": clean_optional_float(float(m.get("max_drawdown", 0.0))),
            "exposure": clean_optional_float(float(m.get("exposure", 0.0))),
            "total_cost": clean_optional_float(float(m.get("total_cost", 0.0))),
            "net_pnl": clean_optional_float(float(m.get("net_pnl", 0.0))),
        })

    # Best/Worst highlight summary
    highlights: dict[str, dict[str, str]] = {}
    for metric_k, higher_better in (("total_return", True), ("sharpe", True), ("max_drawdown", False), ("total_cost", False)):
        valid = [row for row in metrics_rows if row.get(metric_k) is not None]
        if valid:
            best = max(valid, key=lambda x: x[metric_k]) if higher_better else min(valid, key=lambda x: x[metric_k])
            worst = min(valid, key=lambda x: x[metric_k]) if higher_better else max(valid, key=lambda x: x[metric_k])
            highlights[metric_k] = {"best_run_id": best["run_id"], "worst_run_id": worst["run_id"]}

    corr_mat = ret_df.corr().fillna(0.0)
    corr_dict = {
        r1: {r2: round(float(corr_mat.loc[r1, r2]), 4) for r2 in run_ids}
        for r1 in run_ids
    }

    return {
        "run_ids": run_ids,
        "comparison_policy": comparison_policy,
        "incompatibilities": incompatibilities,
        "aligned_date_count": len(target_dates),
        "rebased_curves": rebased_curves,
        "rolling_series": roll_series,
        "metrics_matrix": metrics_rows,
        "highlights": highlights,
        "correlation_matrix": corr_dict,
    }


def diff_two_runs(run_a: dict[str, Any], run_b: dict[str, Any]) -> dict[str, Any]:
    """Compare parameters, metrics, fills overlap/exclusives, and relative outperformance dates."""
    cfg_a = run_a.get("config") or {}
    cfg_b = run_b.get("config") or {}
    all_cfg_keys = sorted(set(cfg_a) | set(cfg_b))
    param_deltas = [
        {"key": k, "run_a": cfg_a.get(k), "run_b": cfg_b.get(k)}
        for k in all_cfg_keys
        if cfg_a.get(k) != cfg_b.get(k) and k not in ("engine", "include_analytics")
    ]

    ma = run_a.get("metrics") or {}
    mb = run_b.get("metrics") or {}
    metric_deltas = {
        k: round(float(ma[k]) - float(mb[k]), 6)
        for k in set(ma) & set(mb)
        if isinstance(ma.get(k), (int, float)) and isinstance(mb.get(k), (int, float))
    }

    # Fills overlap by (timestamp, side, symbol)
    def _fill_keys(r: dict[str, Any]) -> set[tuple[str, str, str]]:
        return {
            (str(f.get("timestamp", "")), str(f.get("side", "")), str(f.get("symbol", "")))
            for f in (r.get("fills") or [])
        }

    fa = _fill_keys(run_a)
    fb = _fill_keys(run_b)

    eq_a, _, _ = _extract_run_series(run_a)
    eq_b, _, _ = _extract_run_series(run_b)
    common = sorted(set(eq_a.index) & set(eq_b.index))
    ra = eq_a.reindex(common).pct_change().fillna(0.0)
    rb = eq_b.reindex(common).pct_change().fillna(0.0)
    spread = ra - rb
    a_beat_dates = [str(dt) for dt in spread.nlargest(5).index]
    b_beat_dates = [str(dt) for dt in spread.nsmallest(5).index]

    return {
        "run_a_id": str(run_a["id"]),
        "run_b_id": str(run_b["id"]),
        "param_deltas": param_deltas,
        "metric_deltas_a_minus_b": metric_deltas,
        "trades_only_in_a": len(fa - fb),
        "trades_only_in_b": len(fb - fa),
        "overlapping_trades": len(fa & fb),
        "top_periods_a_beat_b": a_beat_dates,
        "top_periods_b_beat_a": b_beat_dates,
    }


def compute_marginal_contribution(
    book_runs: list[dict[str, Any]],
    candidate_run: dict[str, Any],
) -> dict[str, Any]:
    """Measure marginal risk & return effect of adding candidate_run to an existing shared-capital book."""
    from .combine import simulate_netted_combination

    if not book_runs:
        raise ValueError("Existing book needs at least 1 run")
    k_book = len(book_runs)
    before = simulate_netted_combination(book_runs, [1.0 / k_book] * k_book)
    with_cand = simulate_netted_combination(
        [*book_runs, candidate_run], [1.0 / (k_book + 1)] * (k_book + 1)
    )
    bm = before["metrics"]
    am = with_cand["metrics"]
    return {
        "candidate_run_id": str(candidate_run["id"]),
        "book_run_ids": [str(r["id"]) for r in book_runs],
        "before_book": bm,
        "with_candidate": am,
        "delta_sharpe": round(float((am.get("sharpe") or 0.0) - (bm.get("sharpe") or 0.0)), 4),
        "delta_max_drawdown": round(float((am.get("max_drawdown") or 0.0) - (bm.get("max_drawdown") or 0.0)), 6),
        "delta_total_return": round(float((am.get("total_return") or 0.0) - (bm.get("total_return") or 0.0)), 6),
        "delta_volatility": round(float((am.get("volatility") or 0.0) - (bm.get("volatility") or 0.0)), 6),
    }
