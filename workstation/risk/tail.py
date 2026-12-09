"""Tail risk estimation: Historical, Cornish-Fisher, and EVT Generalized Pareto (Peaks Over Threshold)."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy.stats import genpareto, kurtosis, norm, skew


def compute_tail_risk(
    returns: list[float] | np.ndarray,
    *,
    confidence: float = 0.95,
    evt_tail_quantile: float = 0.90,
) -> dict[str, Any]:
    """Compute Historical, Cornish-Fisher, and EVT VaR/Expected Shortfall with model disagreement."""
    arr = np.asarray(returns, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = len(arr)
    if n < 20:
        return {
            "sample_size": int(n),
            "confidence": confidence,
            "historical": None,
            "cornish_fisher": None,
            "evt": None,
            "undefined_reason": "insufficient_return_observations_min_20",
            "model_disagreement_var": None,
        }

    alpha = 1.0 - confidence
    losses = -arr
    mu = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1))

    # 1. Historical VaR / ES (positive numbers = loss magnitude)
    hist_var = float(np.quantile(losses, confidence))
    tail_losses = losses[losses >= hist_var]
    hist_es = float(np.mean(tail_losses)) if len(tail_losses) > 0 else hist_var

    # 2. Cornish-Fisher expansion on returns
    z_a = float(norm.ppf(alpha))  # negative
    s_val = float(skew(arr, bias=False)) if sd > 1e-12 else 0.0
    k_val = float(kurtosis(arr, fisher=True, bias=False)) if sd > 1e-12 else 0.0
    cf_z = (
        z_a
        + (z_a**2 - 1.0) * s_val / 6.0
        + (z_a**3 - 3.0 * z_a) * k_val / 24.0
        - (2.0 * (z_a**3) - 5.0 * z_a) * (s_val**2) / 36.0
    )
    cf_var = max(0.0, -(mu + cf_z * sd))
    # Parametric normal ES fallback adjusted smoothly if CF expands tail
    normal_var = max(0.0, -(mu + z_a * sd))
    normal_es = max(normal_var, -mu + sd * float(norm.pdf(z_a)) / alpha)
    scale_cf = (cf_var / normal_var) if normal_var > 1e-9 else 1.0
    cf_es = max(cf_var, normal_es * max(scale_cf, 1.0))

    # 3. EVT Peaks-Over-Threshold (GPD) on upper loss tail above u = quantile(evt_tail_quantile)
    u = float(np.quantile(losses, evt_tail_quantile))
    exceed = losses[losses > u] - u
    n_u = len(exceed)
    evt_payload: dict[str, Any] | None = None
    evt_reason: str | None = None
    if n_u >= 15 and float(np.std(exceed)) > 1e-12:
        try:
            xi, _, beta = genpareto.fit(exceed, floc=0.0)
            p_u = n_u / n
            p_exceed = 1.0 - confidence
            ratio = p_u / max(p_exceed, 1e-9)
            if abs(xi) < 1e-6:
                evt_var = u + beta * math.log(ratio)
            else:
                evt_var = u + (beta / xi) * (ratio**xi - 1.0)
            if xi < 0.99 and math.isfinite(evt_var):
                evt_es = (evt_var + beta - xi * u) / (1.0 - xi)
                evt_payload = {
                    "var": round(float(max(0.0, evt_var)), 6),
                    "cvar_es": round(float(max(evt_var, evt_es)), 6),
                    "xi_shape": round(float(xi), 6),
                    "beta_scale": round(float(beta), 6),
                    "threshold_u": round(float(u), 6),
                    "exceedances": int(n_u),
                }
            else:
                evt_reason = "evt_infinite_mean_xi_ge_1"
        except (ValueError, RuntimeError):
            evt_reason = "evt_gpd_fit_failed"
    else:
        evt_reason = "insufficient_tail_exceedances_min_15"

    vars_avail = [hist_var, cf_var]
    if evt_payload is not None:
        vars_avail.append(evt_payload["var"])
    disagreement = float(max(vars_avail) - min(vars_avail))

    return {
        "sample_size": int(n),
        "confidence": confidence,
        "historical": {
            "var": round(hist_var, 6),
            "cvar_es": round(hist_es, 6),
        },
        "cornish_fisher": {
            "var": round(cf_var, 6),
            "cvar_es": round(cf_es, 6),
            "skewness": round(s_val, 6),
            "excess_kurtosis": round(k_val, 6),
        },
        "evt": evt_payload,
        "evt_undefined_reason": evt_reason,
        "model_disagreement_var": round(disagreement, 6),
    }
