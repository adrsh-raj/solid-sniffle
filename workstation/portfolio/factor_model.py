"""Transparent Barra-style cross-sectional factor risk model & exact risk decomposition."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf


def _winsorize_z(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=float)
    ok = np.isfinite(arr)
    if ok.sum() < 2:
        return np.zeros_like(arr)
    vals = arr[ok]
    lo, hi = np.quantile(vals, 0.02), np.quantile(vals, 0.98)
    clipped = np.clip(arr, lo, hi)
    sd = float(np.std(clipped[ok], ddof=1))
    mu = float(np.mean(clipped[ok]))
    if sd <= 1e-12:
        return np.zeros_like(arr)
    out = np.zeros_like(arr)
    out[ok] = np.clip((clipped[ok] - mu) / sd, -3.5, 3.5)
    return out


def build_factor_risk_model(
    bars: pd.DataFrame,
    *,
    sector_map: dict[str, str] | None = None,
    market_caps: dict[str, float] | None = None,
    fundamentals: dict[str, dict[str, float]] | None = None,
    lookback_days: int = 60,
    specific_var_floor: float = 1e-6,
    ridge_alpha: float = 1e-3,
) -> dict[str, Any]:
    """Fit a causal Barra-style Sigma = B * F * B' + D model from available market & PIT inputs."""
    req = {"timestamp", "symbol", "close", "volume"}
    if not req.issubset(bars.columns):
        raise ValueError(f"bars missing columns: {sorted(req - set(bars.columns))}")

    df = bars.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    piv_c = df.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
    piv_v = df.pivot_table(index="timestamp", columns="symbol", values="volume").sort_index()
    rets = piv_c.pct_change(fill_method=None)
    dates = piv_c.index.to_list()
    syms = sorted(piv_c.columns.tolist())
    n_sym = len(syms)
    if len(dates) < 30 or n_sym < 3:
        raise ValueError("Factor risk model requires at least 30 dates and 3 symbols")

    sec_map = {s: (sector_map or {}).get(s, "Unclassified") for s in syms}
    sectors = sorted(set(sec_map.values()))

    # Missing fundamental / market cap fields are NEVER faked with proxies!
    disabled_factors: dict[str, str] = {}
    has_size = bool(market_caps and all(s in market_caps and market_caps[s] > 0 for s in syms))
    if not has_size:
        disabled_factors["size"] = "NEEDS DATA: point_in_time_market_cap"
    has_value = bool(fundamentals and all(s in fundamentals and "value" in fundamentals[s] for s in syms))
    if not has_value:
        disabled_factors["value"] = "NEEDS DATA: point_in_time_value_fundamentals"
    has_quality = bool(fundamentals and all(s in fundamentals and "quality" in fundamentals[s] for s in syms))
    if not has_quality:
        disabled_factors["quality"] = "NEEDS DATA: point_in_time_quality_fundamentals"

    style_names = ["market", "momentum", "volatility", "liquidity", "short_reversal"]
    if has_size:
        style_names.append("size")
    if has_value:
        style_names.append("value")
    if has_quality:
        style_names.append("quality")

    factor_names = style_names + [f"sector:{sec}" for sec in sectors]
    k_fac = len(factor_names)

    def _exposures_as_of(t_idx: int) -> np.ndarray:
        """Strictly causal exposures estimated using bars <= t_idx."""
        w_mom = min(20, max(5, t_idx - 2))
        w_vol = min(20, max(5, t_idx - 1))
        mom_raw = np.zeros(n_sym)
        vol_raw = np.zeros(n_sym)
        liq_raw = np.zeros(n_sym)
        srev_raw = np.zeros(n_sym)

        for i, sym in enumerate(syms):
            r_col = rets[sym].iloc[max(1, t_idx - w_vol + 1) : t_idx + 1].dropna()
            vol_raw[i] = float(r_col.std(ddof=1)) if len(r_col) >= 3 else 0.0
            if t_idx >= w_mom + 2:
                c_end = float(piv_c[sym].iloc[t_idx - 1])
                c_beg = float(piv_c[sym].iloc[t_idx - 1 - w_mom])
                mom_raw[i] = (c_end / c_beg - 1.0) if c_beg > 0 else 0.0
            if t_idx >= 4:
                c_now = float(piv_c[sym].iloc[t_idx])
                c_4 = float(piv_c[sym].iloc[t_idx - 4])
                srev_raw[i] = -(c_now / c_4 - 1.0) if c_4 > 0 else 0.0
            adv_slice = (piv_c[sym] * piv_v[sym]).iloc[max(0, t_idx - w_vol + 1) : t_idx + 1].dropna()
            liq_raw[i] = math.log1p(max(0.0, float(adv_slice.mean()))) if not adv_slice.empty else 0.0

        cols_mat = [
            np.ones(n_sym, dtype=float),
            _winsorize_z(mom_raw),
            _winsorize_z(vol_raw),
            _winsorize_z(liq_raw),
            _winsorize_z(srev_raw),
        ]
        if has_size and market_caps:
            cols_mat.append(_winsorize_z(np.array([math.log(float(market_caps[s])) for s in syms])))
        if has_value and fundamentals:
            cols_mat.append(_winsorize_z(np.array([float(fundamentals[s]["value"]) for s in syms])))
        if has_quality and fundamentals:
            cols_mat.append(_winsorize_z(np.array([float(fundamentals[s]["quality"]) for s in syms])))

        for sec in sectors:
            cols_mat.append(np.array([1.0 if sec_map[s] == sec else 0.0 for s in syms], dtype=float))
        return np.column_stack(cols_mat)

    start_t = max(25, len(dates) - lookback_days)
    fac_rets: list[np.ndarray] = []
    spec_resids: list[np.ndarray] = []
    used_dates: list[str] = []

    for t in range(start_t, len(dates)):
        # Exposure as of t-1 predicts return at t!
        B_t = _exposures_as_of(t - 1)
        y_t = rets.iloc[t][syms].fillna(0.0).to_numpy(dtype=float)
        # Weighted least squares proportional to sqrt(ADV) when available
        adv_prev = (piv_c.iloc[t - 1][syms] * piv_v.iloc[t - 1][syms]).fillna(1.0).to_numpy(dtype=float)
        w_sqrt = np.sqrt(np.maximum(adv_prev, 1.0))
        w_sqrt /= max(float(np.mean(w_sqrt)), 1.0)
        Bw = B_t * w_sqrt[:, None]
        yw = y_t * w_sqrt
        # Ridge regularization ensures exact sector identification & stability when N <= K
        gram = Bw.T @ Bw + ridge_alpha * np.eye(k_fac)
        f_hat = np.linalg.solve(gram, Bw.T @ yw)
        e_hat = y_t - B_t @ f_hat
        fac_rets.append(f_hat)
        spec_resids.append(e_hat)
        used_dates.append(str(dates[t]))

    F_hist = np.asarray(fac_rets, dtype=float)
    E_hist = np.asarray(spec_resids, dtype=float)

    try:
        F_cov = LedoitWolf().fit(F_hist).covariance_
    except (ValueError, np.linalg.LinAlgError):
        F_cov = np.cov(F_hist.T, ddof=1)
    F_cov = 0.5 * (np.atleast_2d(F_cov) + np.atleast_2d(F_cov).T)
    eig_f, vec_f = np.linalg.eigh(F_cov)
    F_cov = (vec_f * np.maximum(eig_f, 1e-9)) @ vec_f.T

    D_diag = np.maximum(np.var(E_hist, axis=0, ddof=1), specific_var_floor)
    B_latest = _exposures_as_of(len(dates) - 1)
    Sigma = B_latest @ F_cov @ B_latest.T + np.diag(D_diag)
    Sigma = 0.5 * (Sigma + Sigma.T)
    min_eig = float(np.min(np.linalg.eigvalsh(Sigma)))

    return {
        "symbols": syms,
        "factor_names": factor_names,
        "sectors": sectors,
        "sector_map": sec_map,
        "disabled_factors": disabled_factors,
        "B": B_latest.tolist(),
        "F": F_cov.tolist(),
        "D_diag": D_diag.tolist(),
        "Sigma": Sigma.tolist(),
        "factor_returns_history": F_hist.tolist(),
        "specific_residuals_history": E_hist.tolist(),
        "dates": used_dates,
        "psd_verified": bool(min_eig >= -1e-10),
        "min_eigenvalue": round(min_eig, 10),
        "annualization_factor": 252,
    }


def decompose_portfolio_risk(
    weights: dict[str, float],
    risk_model: dict[str, Any],
    *,
    benchmark_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Exact Euler risk decomposition verifying factor + specific variance & sum(component_risk) == portfolio_vol."""
    syms = risk_model["symbols"]
    w = np.array([float(weights.get(s, 0.0)) for s in syms], dtype=float)
    B = np.asarray(risk_model["B"], dtype=float)
    F = np.asarray(risk_model["F"], dtype=float)
    D = np.diag(np.asarray(risk_model["D_diag"], dtype=float))
    Sigma = B @ F @ B.T + D
    ann = float(risk_model.get("annualization_factor", 252))

    # Annualize covariances cleanly so vols match institutional reporting
    Sigma_ann = Sigma * ann
    F_ann = F * ann
    D_ann = D * ann

    factor_exp = B.T @ w
    factor_var = float(factor_exp @ F_ann @ factor_exp)
    spec_var = float(w @ D_ann @ w)
    total_var = float(w @ Sigma_ann @ w)
    sigma_p = math.sqrt(max(total_var, 0.0))

    if sigma_p > 1e-12:
        marginal = (Sigma_ann @ w) / sigma_p
        component = w * marginal
        # Factor component contribution: C_k = (F_ann @ f_exp)_k * f_exp_k / sigma_p
        fac_comp = factor_exp * (F_ann @ factor_exp) / sigma_p
        spec_comp = spec_var / sigma_p
    else:
        marginal = np.zeros_like(w)
        component = np.zeros_like(w)
        fac_comp = np.zeros_like(factor_exp)
        spec_comp = 0.0

    # Sector aggregation of component risk
    sec_map = risk_model["sector_map"]
    by_sector: dict[str, float] = {}
    for i, sym in enumerate(syms):
        sec = sec_map.get(sym, "Unclassified")
        by_sector[sec] = by_sector.get(sec, 0.0) + float(component[i])

    # Portfolio beta & tracking error against benchmark (equal-weight default if absent)
    if benchmark_weights:
        wb = np.array([float(benchmark_weights.get(s, 0.0)) for s in syms], dtype=float)
    else:
        wb = np.full(len(syms), 1.0 / len(syms), dtype=float)
    var_b = float(wb @ Sigma_ann @ wb)
    port_beta = float((w @ Sigma_ann @ wb) / var_b) if var_b > 1e-12 else 0.0
    active_w = w - wb
    tracking_err = math.sqrt(max(float(active_w @ Sigma_ann @ active_w), 0.0))

    abs_sum = float(np.sum(np.abs(w)))
    norm_w = np.abs(w) / abs_sum if abs_sum > 1e-12 else np.zeros_like(w)
    hhi = float(np.sum(norm_w ** 2)) if abs_sum > 1e-12 else 1.0
    eff_bets = (1.0 / hhi) if hhi > 1e-12 else 0.0

    return {
        "portfolio_vol_annual": round(sigma_p, 8),
        "portfolio_var_annual": round(total_var, 10),
        "factor_var_annual": round(factor_var, 10),
        "specific_var_annual": round(spec_var, 10),
        "variance_reconciliation_diff": round(abs(total_var - (factor_var + spec_var)), 12),
        "component_sum_reconciliation_diff": round(abs(sigma_p - float(np.sum(component))), 12),
        "factor_vol_share": round(factor_var / total_var, 6) if total_var > 1e-12 else 0.0,
        "specific_vol_share": round(spec_var / total_var, 6) if total_var > 1e-12 else 0.0,
        "marginal_risk_by_symbol": {s: round(float(marginal[i]), 8) for i, s in enumerate(syms)},
        "component_risk_by_symbol": {s: round(float(component[i]), 8) for i, s in enumerate(syms)},
        "factor_risk_contributions": {
            fname: round(float(fac_comp[k]), 8) for k, fname in enumerate(risk_model["factor_names"])
        },
        "specific_risk_contribution": round(float(spec_comp), 8),
        "risk_by_sector": {sec: round(float(v), 8) for sec, v in sorted(by_sector.items())},
        "portfolio_beta": round(port_beta, 6),
        "tracking_error_annual": round(tracking_err, 6),
        "hhi": round(hhi, 6),
        "effective_number_of_bets": round(eff_bets, 4),
    }
