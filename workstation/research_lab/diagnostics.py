"""Signal diagnostics: cross-sectional IC/ICIR/HAC/decay/quantiles/turnover, time-series mode & orthogonalisation."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
import statsmodels.api as sm
from scipy.stats import rankdata, spearmanr

from .signals import ForwardReturnBasis, clean_float, compute_forward_returns


def _fast_spearman(a: np.ndarray, b: np.ndarray) -> float | None:
    """Exact average-rank Spearman correlation via centered rank dot product."""
    n = len(a)
    if n < 2:
        return None
    ra = rankdata(a, method="average") - 0.5 * (n + 1.0)
    rb = rankdata(b, method="average") - 0.5 * (n + 1.0)
    da = float(np.dot(ra, ra))
    db = float(np.dot(rb, rb))
    if da <= 1e-18 or db <= 1e-18:
        return None
    rho = float(np.dot(ra, rb) / math.sqrt(da * db))
    return rho if math.isfinite(rho) else None


def _hac_mean_test(series: np.ndarray, maxlags: int) -> tuple[float | None, float | None]:
    """Compute Newey-West HAC t-stat and two-sided p-value for sample mean != 0."""
    valid = series[np.isfinite(series)]
    n = len(valid)
    if n < 5 or float(np.std(valid, ddof=1)) <= 1e-12:
        return None, None
    lags = max(1, min(int(maxlags), n - 2))
    exog = np.ones((n, 1), dtype=float)
    model = sm.OLS(valid, exog).fit(cov_type="HAC", cov_kwds={"maxlags": lags})
    return clean_float(model.tvalues[0]), clean_float(model.pvalues[0])


def _effective_breadth(bars: pd.DataFrame, symbols: list[str]) -> tuple[float | None, int]:
    """Estimate correlation-adjusted effective independent bets via eigenvalue participation ratio."""
    raw_count = len(symbols)
    if raw_count < 2 or bars.empty:
        return (1.0 if raw_count == 1 else None), raw_count
    df = bars.copy()
    df["ret"] = df.groupby("symbol")["close"].pct_change(fill_method=None)
    piv = df.pivot_table(index="timestamp", columns="symbol", values="ret")
    cols = [s for s in symbols if s in piv.columns]
    piv = piv[cols].dropna(how="all")
    if len(piv) < 5 or piv.shape[1] < 2:
        return None, raw_count
    corr = piv.corr().fillna(0.0).to_numpy(dtype=float)
    np.fill_diagonal(corr, 1.0)
    eigvals = np.linalg.eigvalsh(corr)
    eigvals = np.maximum(eigvals, 0.0)
    denom = float(np.sum(eigvals**2))
    if denom <= 1e-12:
        return None, raw_count
    n_eff = float((np.sum(eigvals) ** 2) / denom)
    return clean_float(n_eff), raw_count


def _quantile_and_turnover_stats(
    merged: pd.DataFrame,
    horizon_col: str,
    *,
    n_quantiles: int = 5,
    min_cross_section: int = 3,
    assumed_cost_bps: float = 15.0,
    pos_groups: list[tuple[Any, np.ndarray]] | None = None,
    elig_arr: np.ndarray | None = None,
    score_arr: np.ndarray | None = None,
    sym_arr: np.ndarray | None = None,
    sym_code_arr: np.ndarray | None = None,
) -> dict[str, Any]:
    """Compute deterministic quantile returns, spread, monotonicity, turnover, and breakeven bps."""
    prev_weights: dict[str, float] = {}

    bucket_rets: dict[int, list[float]] = {}
    spreads_gross: list[float] = []
    spreads_net: list[float] = []
    turnovers: list[float] = []
    autocorrs: list[float] = []
    prev_sym_codes: np.ndarray | None = None
    prev_scores_arr: np.ndarray | None = None

    if pos_groups is None:
        pos_groups = sorted(merged.groupby("timestamp", sort=True).indices.items(), key=lambda x: x[0])
    if elig_arr is None:
        elig_arr = merged["eligible"].to_numpy(dtype=bool)
    if score_arr is None:
        score_arr = merged["normalised_score"].to_numpy(dtype=float)
    if sym_arr is None:
        sym_arr = merged["symbol"].astype(str).to_numpy()
    if sym_code_arr is None:
        sym_sorted = sorted(set(sym_arr.tolist()))
        sym_to_code = {s: idx for idx, s in enumerate(sym_sorted)}
        sym_code_arr = np.array([sym_to_code[s] for s in sym_arr.tolist()], dtype=np.int32)
    ret_arr = merged[horizon_col].to_numpy(dtype=float)

    for _, grp_pos in pos_groups:
        mask = elig_arr[grp_pos] & np.isfinite(score_arr[grp_pos]) & np.isfinite(ret_arr[grp_pos])
        vpos = grp_pos[mask]
        n = len(vpos)
        if n < min_cross_section:
            continue
        cur_k = min(n_quantiles, n)
        if cur_k < 2:
            continue

        sc_sub = score_arr[vpos]
        rt_sub = ret_arr[vpos]
        syms_sub = sym_arr[vpos]
        codes_sub = sym_code_arr[vpos]

        # Deterministic ordering identical to sort_values(["normalised_score", "symbol"], kind="mergesort")
        order = np.lexsort((codes_sub, sc_sub))
        rt_ord = rt_sub[order]
        sym_ord = syms_sub[order]

        edges = np.array_split(np.arange(n), cur_k)
        q_means: list[float] = []
        long_syms: list[str] = []
        short_syms: list[str] = []
        cur_weights: dict[str, float] = {}

        for q_idx, pos in enumerate(edges, start=1):
            if len(pos) == 0:
                continue
            mean_q = float(np.mean(rt_ord[pos]))
            bucket_rets.setdefault(q_idx, []).append(mean_q)
            q_means.append(mean_q)
            if q_idx == 1:
                short_syms = sym_ord[pos].tolist()
                w_s = -1.0 / len(pos)
                for s in short_syms:
                    cur_weights[s] = w_s
            elif q_idx == cur_k:
                long_syms = sym_ord[pos].tolist()
                w_l = 1.0 / len(pos)
                for s in long_syms:
                    cur_weights[s] = w_l

        if long_syms and short_syms:
            spread = q_means[-1] - q_means[0]
            all_keys = set(prev_weights) | set(cur_weights)
            l1 = sum(abs(cur_weights.get(s, 0.0) - prev_weights.get(s, 0.0)) for s in all_keys) / 2.0
            turn = l1 if prev_weights else 1.0
            cost_drag = (2.0 * turn) * (assumed_cost_bps / 10000.0)
            spreads_gross.append(spread)
            spreads_net.append(spread - cost_drag)
            turnovers.append(turn)
            prev_weights = cur_weights

        # Sort by symbol code for fast aligned Spearman autocorrelation with previous timestamp
        c_ord = np.argsort(codes_sub, kind="mergesort")
        cur_codes = codes_sub[c_ord]
        cur_sc = sc_sub[c_ord]
        if prev_sym_codes is not None and prev_scores_arr is not None:
            _, i_prev, i_cur = np.intersect1d(prev_sym_codes, cur_codes, assume_unique=False, return_indices=True)
            if len(i_prev) >= min_cross_section:
                rho = _fast_spearman(prev_scores_arr[i_prev], cur_sc[i_cur])
                if rho is not None:
                    autocorrs.append(rho)
        prev_sym_codes = cur_codes
        prev_scores_arr = cur_sc

    quantile_summary = [
        {
            "quantile": q,
            "mean_return": clean_float(np.mean(vals)),
            "count": len(vals),
        }
        for q, vals in sorted(bucket_rets.items())
    ]

    monotonicity = None
    if len(quantile_summary) >= 3:
        q_idx_arr = [q["quantile"] for q in quantile_summary]
        q_ret_arr = [q["mean_return"] for q in quantile_summary]
        if all(r is not None for r in q_ret_arr) and float(np.std(q_ret_arr)) > 1e-12:
            monotonicity = clean_float(spearmanr(q_idx_arr, q_ret_arr).statistic)

    gross_spread = clean_float(np.mean(spreads_gross)) if spreads_gross else None
    net_spread = clean_float(np.mean(spreads_net)) if spreads_net else None
    mean_turnover = clean_float(np.mean(turnovers)) if turnovers else None
    mean_autocorr = clean_float(np.mean(autocorrs)) if autocorrs else None

    breakeven_bps = None
    if gross_spread is not None and mean_turnover is not None and gross_spread > 0 and mean_turnover > 1e-9:
        breakeven_bps = clean_float((gross_spread / (2.0 * mean_turnover)) * 10000.0)

    return {
        "n_quantiles": len(quantile_summary),
        "quantiles": quantile_summary,
        "gross_spread": gross_spread,
        "net_spread": net_spread,
        "assumed_cost_bps": assumed_cost_bps,
        "monotonicity": monotonicity,
        "mean_turnover": mean_turnover,
        "signal_autocorrelation": mean_autocorr,
        "breakeven_cost_bps": breakeven_bps,
        "periods_evaluated": len(spreads_gross),
    }


def _time_series_diagnostics(
    merged: pd.DataFrame,
    horizons: tuple[int, ...],
    *,
    assumed_cost_bps: float = 15.0,
) -> dict[str, Any]:
    """Dedicated single-instrument time-series diagnostics (never computes fake cross-sectional IC)."""
    sub = merged.sort_values("timestamp").reset_index(drop=True)
    valid_score = sub["eligible"] & sub["normalised_score"].notna()
    s_raw = sub.loc[valid_score, "normalised_score"].astype(float)

    autocorr = None
    if len(s_raw) >= 5 and float(s_raw.std(ddof=1)) > 1e-12:
        autocorr = clean_float(s_raw.autocorr(lag=1))

    sign_series = np.sign(s_raw.fillna(0.0).to_numpy(dtype=float))
    turnover = clean_float(np.mean(np.abs(np.diff(sign_series)))) if len(sign_series) >= 2 else None

    horizon_stats: dict[str, Any] = {}
    decay_curve: list[dict[str, Any]] = []
    for h in horizons:
        col = f"fwd_ret_{h}d"
        mask = valid_score & sub[col].notna()
        s = sub.loc[mask, "normalised_score"].to_numpy(dtype=float)
        r = sub.loc[mask, col].to_numpy(dtype=float)
        n = len(s)
        if n < 5 or float(np.std(s, ddof=1)) <= 1e-12 or float(np.std(r, ddof=1)) <= 1e-12:
            horizon_stats[str(h)] = {
                "sample_size": n,
                "ts_spearman_corr": None,
                "ts_pearson_corr": None,
                "hac_t_stat": None,
                "hac_p_value": None,
                "hit_rate": None,
                "long_short_spread": None,
                "breakeven_cost_bps": None,
                "undefined_reason": "constant_signal_or_insufficient_samples",
            }
            decay_curve.append({"horizon": h, "metric": None})
            continue

        rho = clean_float(spearmanr(s, r).statistic)
        pear = clean_float(np.corrcoef(s, r)[0, 1])

        # Time-series regression: fwd_ret ~ 1 + std(score) with HAC SE for overlapping horizon
        s_std = (s - np.mean(s)) / float(np.std(s, ddof=1))
        lags = max(1, min(h - 1 if h > 1 else 1, n - 2))
        ols = sm.OLS(r, sm.add_constant(s_std)).fit(cov_type="HAC", cov_kwds={"maxlags": lags})
        hac_t = clean_float(ols.tvalues[1])
        hac_p = clean_float(ols.pvalues[1])

        nz = np.abs(s) > 1e-12
        hit = clean_float(np.mean(np.sign(s[nz]) == np.sign(r[nz]))) if nz.any() else None

        med = float(np.median(s))
        hi = r[s > med]
        lo = r[s <= med]
        ls_spread = clean_float(float(np.mean(hi)) - float(np.mean(lo))) if len(hi) and len(lo) else None
        breakeven = (
            clean_float((ls_spread / (2.0 * turnover)) * 10000.0)
            if ls_spread is not None and turnover is not None and ls_spread > 0 and turnover > 1e-9
            else None
        )
        horizon_stats[str(h)] = {
            "sample_size": n,
            "ts_spearman_corr": rho,
            "ts_pearson_corr": pear,
            "hac_t_stat": hac_t,
            "hac_p_value": hac_p,
            "hit_rate": hit,
            "long_short_spread": ls_spread,
            "net_spread": clean_float(ls_spread - (2.0 * (turnover or 0.0) * assumed_cost_bps / 10000.0))
            if ls_spread is not None
            else None,
            "breakeven_cost_bps": breakeven,
            "undefined_reason": None,
        }
        decay_curve.append({"horizon": h, "metric": rho})

    return {
        "mode": "time_series",
        "cross_sectional_ic": {
            "value": None,
            "undefined_reason": "single_instrument_use_time_series_diagnostics",
        },
        "time_series_autocorrelation": autocorr,
        "signal_turnover": turnover,
        "horizons": horizon_stats,
        "decay_curve": decay_curve,
    }


def compute_signal_diagnostics(
    signal_df: pd.DataFrame,
    bars: pd.DataFrame,
    *,
    horizons: tuple[int, ...] = (1, 2, 5, 10, 20),
    forward_return_basis: ForwardReturnBasis = "next_open_to_close",
    min_cross_section: int = 3,
    n_quantiles: int = 5,
    assumed_cost_bps: float = 15.0,
    rolling_window: int = 20,
) -> dict[str, Any]:
    """Compute institutional cross-sectional or single-instrument Signal Research Lab diagnostics."""
    fwd = compute_forward_returns(bars, horizons=horizons, basis=forward_return_basis)
    sig = signal_df.copy()
    ts_sig = pd.to_datetime(sig["timestamp"], errors="raise")
    sig["timestamp"] = (
        ts_sig.dt.tz_localize("Asia/Kolkata") if ts_sig.dt.tz is None else ts_sig.dt.tz_convert("Asia/Kolkata")
    )
    merged = sig.merge(fwd, on=["timestamp", "symbol"], how="left")

    total_obs = len(sig)
    eligible_obs = int((sig["eligible"] & sig["normalised_score"].notna()).sum())
    missing_scores = int(sig["normalised_score"].isna().sum())
    symbols = sorted(sig["symbol"].astype(str).unique().tolist())
    n_syms = len(symbols)

    coverage_diag = {
        "total_observations": total_obs,
        "eligible_observations": eligible_obs,
        "missing_scores": missing_scores,
        "coverage_ratio": clean_float(eligible_obs / total_obs) if total_obs > 0 else 0.0,
        "universe_symbols": n_syms,
        "forward_return_basis": forward_return_basis,
    }

    if n_syms < min_cross_section:
        ts_diag = _time_series_diagnostics(merged, horizons, assumed_cost_bps=assumed_cost_bps)
        return {
            **ts_diag,
            "coverage": coverage_diag,
        }

    # Cross-sectional diagnostics across horizons (pre-extract arrays & timestamp groups once)
    pos_groups = sorted(merged.groupby("timestamp", sort=True).indices.items(), key=lambda x: x[0])
    elig_arr = merged["eligible"].to_numpy(dtype=bool)
    score_arr = merged["normalised_score"].to_numpy(dtype=float)
    sym_arr = merged["symbol"].astype(str).to_numpy()
    sym_sorted = sorted(set(sym_arr.tolist()))
    sym_to_code = {s: idx for idx, s in enumerate(sym_sorted)}
    sym_code_arr = np.array([sym_to_code[s] for s in sym_arr.tolist()], dtype=np.int32)

    horizon_results: dict[str, Any] = {}
    decay_curve: list[dict[str, Any]] = []
    primary_h = horizons[0]
    best_t_abs = -1.0
    recommended_h = primary_h

    for h in horizons:
        col = f"fwd_ret_{h}d"
        ret_arr = merged[col].to_numpy(dtype=float)
        per_date_rows: list[dict[str, Any]] = []
        constant_dates = 0
        insufficient_dates = 0

        for dt, grp_pos in pos_groups:
            vpos = grp_pos[elig_arr[grp_pos] & np.isfinite(score_arr[grp_pos]) & np.isfinite(ret_arr[grp_pos])]
            if len(vpos) < min_cross_section:
                insufficient_dates += 1
                continue
            sc = score_arr[vpos]
            rt = ret_arr[vpos]
            if float(np.std(sc)) <= 1e-12 or float(np.std(rt)) <= 1e-12:
                constant_dates += 1
                continue
            rho = _fast_spearman(sc, rt)
            if rho is not None:
                per_date_rows.append({"timestamp": str(dt), "ic": rho, "n": len(vpos)})

        ic_arr = np.array([r["ic"] for r in per_date_rows], dtype=float)
        n_ic = len(ic_arr)
        q_stats = _quantile_and_turnover_stats(
            merged,
            col,
            n_quantiles=n_quantiles,
            min_cross_section=min_cross_section,
            assumed_cost_bps=assumed_cost_bps,
            pos_groups=pos_groups,
            elig_arr=elig_arr,
            score_arr=score_arr,
            sym_arr=sym_arr,
            sym_code_arr=sym_code_arr,
        )

        if n_ic == 0:
            reason = (
                "constant_signal_zero_variance"
                if constant_dates > 0
                else "insufficient_valid_cross_sections"
            )
            horizon_results[str(h)] = {
                "mean_ic": None,
                "ic_std": None,
                "icir": None,
                "icir_annualized": None,
                "ic_hit_rate": None,
                "naive_t_stat": None,
                "hac_t_stat": None,
                "hac_p_value": None,
                "valid_periods": 0,
                "constant_dates_skipped": constant_dates,
                "insufficient_dates_skipped": insufficient_dates,
                "undefined_reason": reason,
                "rolling_ic": [],
                "quantiles": q_stats,
            }
            decay_curve.append({"horizon": h, "mean_ic": None, "icir": None})
            continue

        mean_ic = float(np.mean(ic_arr))
        ic_std = float(np.std(ic_arr, ddof=1)) if n_ic >= 2 else None
        icir = (mean_ic / ic_std) if (ic_std is not None and ic_std > 1e-12) else None
        icir_ann = (icir * math.sqrt(252.0 / h)) if icir is not None else None
        hit_rate = float(np.mean(ic_arr > 0.0))
        naive_t = (mean_ic / (ic_std / math.sqrt(n_ic))) if (ic_std is not None and ic_std > 1e-12) else None
        hac_t, hac_p = _hac_mean_test(ic_arr, maxlags=max(1, h - 1))

        win = min(rolling_window, max(2, n_ic))
        roll_s = pd.Series(ic_arr).rolling(win, min_periods=max(2, win // 2)).mean()
        rolling_ic = [
            {"timestamp": per_date_rows[idx]["timestamp"], "ic": clean_float(ic_arr[idx]), "rolling_ic": clean_float(roll_s.iloc[idx])}
            for idx in range(n_ic)
        ]

        if hac_t is not None and abs(hac_t) > best_t_abs:
            best_t_abs = abs(hac_t)
            recommended_h = h
        elif naive_t is not None and best_t_abs < 0 and abs(naive_t) > best_t_abs:
            best_t_abs = abs(naive_t)
            recommended_h = h

        horizon_results[str(h)] = {
            "mean_ic": clean_float(mean_ic),
            "ic_std": clean_float(ic_std),
            "icir": clean_float(icir),
            "icir_annualized": clean_float(icir_ann),
            "ic_hit_rate": clean_float(hit_rate),
            "naive_t_stat": clean_float(naive_t),
            "hac_t_stat": hac_t,
            "hac_p_value": hac_p,
            "valid_periods": n_ic,
            "constant_dates_skipped": constant_dates,
            "insufficient_dates_skipped": insufficient_dates,
            "undefined_reason": "zero_ic_variance" if ic_std is not None and ic_std <= 1e-12 else None,
            "rolling_ic": rolling_ic,
            "quantiles": q_stats,
        }
        decay_curve.append({"horizon": h, "mean_ic": clean_float(mean_ic), "icir": clean_float(icir)})

    # Alpha half-life estimation from positive IC decay curve
    alpha_half_life = None
    pts = [(pt["horizon"], abs(pt["mean_ic"])) for pt in decay_curve if pt["mean_ic"] is not None and abs(pt["mean_ic"]) > 1e-6]
    if len(pts) >= 2 and pts[-1][1] < pts[0][1]:
        xs = np.array([p[0] for p in pts], dtype=float)
        ys = np.log(np.array([p[1] for p in pts], dtype=float))
        slope = float(np.polyfit(xs, ys, 1)[0])
        if slope < -1e-6:
            alpha_half_life = clean_float(-math.log(2.0) / slope)

    # Fundamental law check using effective independent breadth vs realized 1d L/S IR
    n_eff, n_raw = _effective_breadth(bars, symbols)
    ic_1d = horizon_results[str(primary_h)]["mean_ic"]
    ir_predicted = (
        clean_float(abs(ic_1d) * math.sqrt(n_eff))
        if ic_1d is not None and n_eff is not None
        else None
    )
    # Realized IR from top-vs-bottom 1d cross-sectional portfolio spread time series
    realized_ls_series: list[float] = []
    col_1d = "next_session_ret"
    for _, grp in merged.groupby("timestamp", sort=True):
        sub = grp[grp["eligible"] & grp["normalised_score"].notna() & grp[col_1d].notna()]
        if len(sub) < min_cross_section:
            continue
        sub = sub.sort_values(["normalised_score", "symbol"], kind="mergesort")
        q_cnt = max(1, len(sub) // min(n_quantiles, len(sub)))
        long_r = float(sub[col_1d].iloc[-q_cnt:].mean())
        short_r = float(sub[col_1d].iloc[:q_cnt].mean())
        realized_ls_series.append(long_r - short_r)

    realized_ir = None
    if len(realized_ls_series) >= 5:
        arr = np.array(realized_ls_series, dtype=float)
        sd_ls = float(np.std(arr, ddof=1))
        if sd_ls > 1e-12:
            realized_ir = clean_float((float(np.mean(arr)) / sd_ls) * math.sqrt(252.0))

    return {
        "mode": "cross_sectional",
        "coverage": coverage_diag,
        "horizons": horizon_results,
        "decay_curve": decay_curve,
        "alpha_half_life_sessions": alpha_half_life,
        "recommended_holding_horizon": recommended_h,
        "fundamental_law": {
            "raw_breadth": n_raw,
            "effective_independent_breadth": n_eff,
            "ic_1d": ic_1d,
            "predicted_annualized_ir": clean_float(ir_predicted * math.sqrt(252.0)) if ir_predicted is not None else None,
            "realized_annualized_ir": realized_ir,
            "approximation_note": "Predicted IR approximates IC_1d * sqrt(N_eff * 252) using eigenvalue effective breadth; not exact turnover-adjusted IR.",
        },
    }


def orthogonalise_signal(
    target_df: pd.DataFrame,
    factor_signals: dict[str, pd.DataFrame],
    bars: pd.DataFrame,
    *,
    horizon: int = 5,
    min_train_obs: int = 20,
) -> dict[str, Any]:
    """Chronologically orthogonalise target signal against factor/sibling signals (matured train-only OLS).

    Reports raw IC, residual IC at `horizon`, R-squared overlap, and full pairwise signal correlation matrix.
    """
    base = target_df[["timestamp", "symbol", "normalised_score"]].rename(columns={"normalised_score": "_target"}).copy()
    ts = pd.to_datetime(base["timestamp"], errors="raise")
    base["timestamp"] = ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")

    factor_names = sorted(factor_signals)
    for fname in factor_names:
        fdf = factor_signals[fname][["timestamp", "symbol", "normalised_score"]].rename(columns={"normalised_score": fname}).copy()
        fts = pd.to_datetime(fdf["timestamp"], errors="raise")
        fdf["timestamp"] = fts.dt.tz_localize("Asia/Kolkata") if fts.dt.tz is None else fts.dt.tz_convert("Asia/Kolkata")
        base = base.merge(fdf, on=["timestamp", "symbol"], how="inner")

    base = base.sort_values(["timestamp", "symbol"]).reset_index(drop=True)
    # Correlation matrix on available scores
    score_cols = ["_target", *factor_names]
    corr_mat = base[score_cols].corr(method="spearman").round(6)
    corr_dict = {
        ("target" if c == "_target" else c): {
            ("target" if r == "_target" else r): clean_float(corr_mat.loc[r, c])
            for r in corr_mat.index
        }
        for c in corr_mat.columns
    }

    unique_dates = sorted(base["timestamp"].unique())
    residuals = pd.Series(np.nan, index=base.index, dtype=float)
    r2_list: list[float] = []

    if factor_names:
        for dt_idx, dt in enumerate(unique_dates):
            cur_mask = base["timestamp"] == dt
            # Train only on dates strictly before decision date dt (causal!)
            if dt_idx < 1:
                continue
            train_mask = base["timestamp"] < dt
            train_sub = base.loc[train_mask, score_cols].dropna()
            if len(train_sub) < min_train_obs:
                continue
            X_tr = sm.add_constant(train_sub[factor_names].to_numpy(dtype=float), has_constant="add")
            y_tr = train_sub["_target"].to_numpy(dtype=float)
            beta, *_ = np.linalg.lstsq(X_tr, y_tr, rcond=None)
            y_hat_tr = X_tr @ beta
            ss_res = float(np.sum((y_tr - y_hat_tr) ** 2))
            ss_tot = float(np.sum((y_tr - np.mean(y_tr)) ** 2))
            if ss_tot > 1e-12:
                r2_list.append(max(0.0, 1.0 - ss_res / ss_tot))

            cur_sub = base.loc[cur_mask, score_cols].dropna()
            if not cur_sub.empty:
                X_cur = sm.add_constant(cur_sub[factor_names].to_numpy(dtype=float), has_constant="add")
                residuals.loc[cur_sub.index] = cur_sub["_target"].to_numpy(dtype=float) - (X_cur @ beta)
    else:
        residuals = base["_target"].copy()

    raw_frame = target_df.copy()
    resid_df = base[["timestamp", "symbol"]].copy()
    resid_df["normalised_score"] = residuals
    resid_df["eligible"] = resid_df["normalised_score"].notna()
    resid_df["raw_score"] = resid_df["normalised_score"]

    raw_diag = compute_signal_diagnostics(raw_frame, bars, horizons=(horizon,))
    resid_diag = compute_signal_diagnostics(resid_df, bars, horizons=(horizon,))

    raw_ic = raw_diag["horizons"][str(horizon)].get("mean_ic") if raw_diag["mode"] == "cross_sectional" else raw_diag["horizons"][str(horizon)].get("ts_spearman_corr")
    res_ic = resid_diag["horizons"][str(horizon)].get("mean_ic") if resid_diag["mode"] == "cross_sectional" else resid_diag["horizons"][str(horizon)].get("ts_spearman_corr")

    return {
        "horizon": horizon,
        "factors": factor_names,
        "raw_ic": raw_ic,
        "residual_ic": res_ic,
        "mean_factor_r2": clean_float(np.mean(r2_list)) if r2_list else None,
        "correlation_matrix": corr_dict,
        "residual_signal": resid_df,
    }
