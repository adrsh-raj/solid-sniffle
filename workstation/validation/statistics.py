"""Bailey & López de Prado anti-overfitting statistics: PSR, DSR, MinTRL & CSCV-based PBO."""
from __future__ import annotations

import itertools
import math
from typing import Any

import numpy as np
from scipy.stats import kurtosis, norm, skew

EULER_MASCHERONI = 0.5772156649015329


def non_annualized_sharpe(returns: list[float] | np.ndarray) -> tuple[float | None, float, float, int]:
    """Return per-bar Sharpe ratio mu/sd, skewness gamma_3, Pearson kurtosis gamma_4 (Normal=3.0), N."""
    arr = np.asarray(returns, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = len(arr)
    if n < 3:
        return None, 0.0, 3.0, int(n)
    sd = float(np.std(arr, ddof=1))
    if sd <= 1e-12:
        return None, 0.0, 3.0, int(n)
    sr = float(np.mean(arr)) / sd
    g3 = float(skew(arr, bias=False)) if n >= 4 else 0.0
    # Strictly non-excess Pearson kurtosis gamma_4 = mu_4 / sigma^4 (3.0 for Normal)!
    g4 = float(kurtosis(arr, fisher=False, bias=False)) if n >= 5 else 3.0
    return sr, g3, g4, int(n)


def probabilistic_sharpe_ratio(
    returns: list[float] | np.ndarray,
    *,
    benchmark_sr_per_bar: float = 0.0,
) -> dict[str, Any]:
    """Exact PSR(SR*) using non-annualized Sharpe, sample skew & Pearson kurtosis (Normal=3.0)."""
    sr, g3, g4, n = non_annualized_sharpe(returns)
    if sr is None:
        return {
            "psr": None,
            "sr_per_bar": None,
            "sr_annual": None,
            "benchmark_sr_per_bar": float(benchmark_sr_per_bar),
            "sample_size": n,
            "undefined_reason": "zero_variance_or_insufficient_observations",
        }
    denom_sq = 1.0 - g3 * sr + ((g4 - 1.0) / 4.0) * (sr**2)
    if denom_sq <= 1e-12:
        return {
            "psr": None,
            "sr_per_bar": round(sr, 8),
            "sr_annual": round(sr * math.sqrt(252.0), 6),
            "benchmark_sr_per_bar": float(benchmark_sr_per_bar),
            "sample_size": n,
            "undefined_reason": "non_positive_sharpe_variance_denominator",
        }
    z = ((sr - benchmark_sr_per_bar) * math.sqrt(max(n - 1, 1))) / math.sqrt(denom_sq)
    psr_val = float(norm.cdf(z))
    return {
        "psr": round(psr_val, 8),
        "z_stat": round(z, 6),
        "sr_per_bar": round(sr, 8),
        "sr_annual": round(sr * math.sqrt(252.0), 6),
        "skewness": round(g3, 6),
        "pearson_kurtosis": round(g4, 6),
        "benchmark_sr_per_bar": round(float(benchmark_sr_per_bar), 8),
        "sample_size": n,
        "undefined_reason": None,
    }


def minimum_track_record_length(
    returns: list[float] | np.ndarray,
    *,
    benchmark_sr_per_bar: float = 0.0,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Minimum Track Record Length (bars) required to exceed benchmark_sr at confidence."""
    sr, g3, g4, n = non_annualized_sharpe(returns)
    if sr is None:
        return {"min_trl_bars": None, "sample_size": n, "undefined_reason": "zero_variance_or_insufficient_obs"}
    if sr <= benchmark_sr_per_bar + 1e-12:
        return {
            "min_trl_bars": None,
            "sample_size": n,
            "sr_per_bar": round(sr, 8),
            "undefined_reason": "sharpe_below_or_equal_benchmark",
        }
    z_a = float(norm.ppf(confidence))
    factor = max(1e-12, 1.0 - g3 * sr + ((g4 - 1.0) / 4.0) * (sr**2))
    mintrl = 1.0 + factor * ((z_a / (sr - benchmark_sr_per_bar)) ** 2)
    return {
        "min_trl_bars": round(float(mintrl), 2),
        "sample_size": n,
        "sufficient_history": bool(n >= mintrl),
        "confidence": confidence,
        "undefined_reason": None,
    }


def effective_independent_trials(returns_matrix: np.ndarray | None = None, raw_trials: int = 1) -> float:
    """Estimate statistically independent trials via eigenvalue participation ratio across return streams."""
    if raw_trials <= 1:
        return float(max(raw_trials, 1))
    if returns_matrix is None or returns_matrix.ndim != 2 or returns_matrix.shape[1] < 2 or returns_matrix.shape[0] < 5:
        return float(raw_trials)
    corr = np.corrcoef(returns_matrix.T)
    if not np.all(np.isfinite(corr)):
        return float(raw_trials)
    eigvals = np.maximum(np.linalg.eigvalsh(corr), 0.0)
    s1 = float(np.sum(eigvals))
    s2 = float(np.sum(eigvals**2))
    n_eff = (s1**2 / s2) if s2 > 1e-12 else float(raw_trials)
    return float(max(1.0, min(float(raw_trials), n_eff)))


def deflated_sharpe_ratio(
    returns: list[float] | np.ndarray,
    *,
    n_trials: int = 1,
    effective_trials: float | None = None,
    trial_sharpe_values: list[float] | None = None,
) -> dict[str, Any]:
    """Deflated Sharpe Ratio accounting for multiple-testing extreme-value inflation under N trials."""
    sr, g3, g4, n = non_annualized_sharpe(returns)
    if sr is None:
        return {
            "dsr": None,
            "n_trials": int(n_trials),
            "effective_trials": float(effective_trials or n_trials),
            "sr_threshold_per_bar": None,
            "undefined_reason": "zero_variance_or_insufficient_obs",
        }
    n_eff = max(1.0, float(effective_trials if effective_trials is not None else n_trials))
    if n_eff <= 1.0 + 1e-9:
        sr_star = 0.0
        sigma_sr = 0.0
    else:
        if trial_sharpe_values and len(trial_sharpe_values) >= 2:
            sigma_sr = max(float(np.std(np.asarray(trial_sharpe_values, dtype=float), ddof=1)), 1e-6)
        else:
            # Asymptotic cross-trial SR std scales ~ 1 / sqrt(T - 1) under null
            sigma_sr = 1.0 / math.sqrt(max(n - 1, 1))
        z1 = float(norm.ppf(1.0 - 1.0 / n_eff))
        z2 = float(norm.ppf(1.0 - 1.0 / (n_eff * math.e)))
        sr_star = sigma_sr * ((1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2)

    psr_res = probabilistic_sharpe_ratio(returns, benchmark_sr_per_bar=sr_star)
    return {
        "dsr": psr_res["psr"],
        "psr_zero": probabilistic_sharpe_ratio(returns, benchmark_sr_per_bar=0.0)["psr"],
        "sr_per_bar": psr_res["sr_per_bar"],
        "sr_annual": psr_res["sr_annual"],
        "sr_threshold_per_bar": round(sr_star, 8),
        "sr_threshold_annual": round(sr_star * math.sqrt(252.0), 6),
        "trial_sr_std": round(sigma_sr, 8),
        "n_trials": int(n_trials),
        "effective_trials": round(n_eff, 4),
        "skewness": round(g3, 6),
        "pearson_kurtosis": round(g4, 6),
        "undefined_reason": psr_res["undefined_reason"],
    }


def probability_of_backtest_overfitting(
    candidate_returns_matrix: np.ndarray,
    *,
    n_partitions: int = 8,
    max_combinations: int = 140,
) -> dict[str, Any]:
    """Exact Bailey-Borwein-Lopez de Prado-Zhu (2017) CSCV Probability of Backtest Overfitting (PBO)."""
    mat = np.asarray(candidate_returns_matrix, dtype=float)
    if mat.ndim != 2 or mat.shape[1] < 2:
        return {
            "pbo": None,
            "n_candidates": int(mat.shape[1]) if mat.ndim == 2 else 0,
            "undefined_reason": "requires_at_least_2_candidate_trials",
        }
    T, N = mat.shape
    S = min(n_partitions, max(4, (T // 3) - ((T // 3) % 2)))
    if S < 4 or S % 2 != 0 or T // S < 2:
        return {
            "pbo": None,
            "n_candidates": int(N),
            "undefined_reason": "insufficient_bars_for_cscv_partitions",
        }

    block_len = T // S
    usable_T = block_len * S
    mat_trim = mat[:usable_T]
    blocks = [mat_trim[i * block_len : (i + 1) * block_len] for i in range(S)]

    all_combos = list(itertools.combinations(range(S), S // 2))
    # Complementary symmetry: evaluate canonical first half or capped deterministic subset
    combos = all_combos[: min(len(all_combos), max_combinations)]

    logits: list[float] = []
    is_sharpes: list[float] = []
    oos_sharpes: list[float] = []

    def _mat_sr(m: np.ndarray) -> np.ndarray:
        mu = np.mean(m, axis=0)
        sd = np.std(m, axis=0, ddof=1)
        out = np.zeros(m.shape[1], dtype=float)
        ok = sd > 1e-12
        out[ok] = mu[ok] / sd[ok]
        return out

    all_idx = set(range(S))
    for train_grp in combos:
        test_grp = sorted(all_idx - set(train_grp))
        J = np.vstack([blocks[i] for i in train_grp])
        J_bar = np.vstack([blocks[i] for i in test_grp])

        sr_is = _mat_sr(J)
        sr_oos = _mat_sr(J_bar)

        n_star = int(np.argmax(sr_is))
        chosen_oos = sr_oos[n_star]
        # Empirical rank in [1, N] normalized into (0, 1): fraction strictly/half beaten + 1
        rank = 1.0 + float(np.sum(sr_oos < chosen_oos)) + 0.5 * float(np.sum(sr_oos == chosen_oos) - 1)
        rel_rank = float(np.clip(rank / (N + 1.0), 1e-6, 1.0 - 1e-6))
        logit = math.log(rel_rank / (1.0 - rel_rank))

        logits.append(round(logit, 6))
        is_sharpes.append(round(float(sr_is[n_star] * math.sqrt(252.0)), 4))
        oos_sharpes.append(round(float(chosen_oos * math.sqrt(252.0)), 4))

    pbo_val = float(np.mean(np.array(logits) <= 0.0))
    return {
        "pbo": round(pbo_val, 6),
        "n_partitions": S,
        "n_combinations_evaluated": len(logits),
        "n_candidates": int(N),
        "median_logit": round(float(np.median(logits)), 6),
        "logits": logits,
        "is_vs_oos_sharpe": [{"is": a, "oos": b} for a, b in zip(is_sharpes, oos_sharpes)],
        "undefined_reason": None,
    }
