"""Shared-capital netted portfolio combination & Pareto search explorer logging all trials."""
from __future__ import annotations

import itertools
import math
from pathlib import Path
from typing import Any, Literal

import numpy as np
from scipy.stats import qmc
from sklearn.gaussian_process import GaussianProcessRegressor
from sklearn.gaussian_process.kernels import Matern

from .. import jobs
from ..portfolio.optimizers import _solve_erc
from ..signals.base import clean_optional_float
from ..validation.statistics import deflated_sharpe_ratio, non_annualized_sharpe
from .compare import _extract_run_series

CombinationMethod = Literal["equal", "custom", "risk_parity", "grid", "random", "bayesian"]


def _aligned_exposure_and_asset_returns(
    runs: list[dict[str, Any]],
) -> tuple[list, np.ndarray, np.ndarray, list[str]]:
    """Reconstruct per-run exposure series w_{t,k} and invested-return / underlying bar return."""
    run_ids = [str(r["id"]) for r in runs]
    eq_ser = {}
    inv_ser = {}
    date_sets = []
    for r in runs:
        rid = str(r["id"])
        eq, _, inv = _extract_run_series(r)
        eq_ser[rid] = eq
        inv_ser[rid] = inv
        date_sets.append(set(eq.index))

    common = sorted(set.intersection(*date_sets))
    if len(common) < 4:
        raise ValueError("Fewer than 4 common dates for shared-capital combination")

    # Portfolio daily return r_{t,k} = eq_k[t]/eq_k[t-1] - 1, invested weight e_{t,k} = inv_k[t]/eq_k[t]
    ret_mat = np.column_stack([
        eq_ser[rid].reindex(common).pct_change().fillna(0.0).to_numpy(dtype=float)
        for rid in run_ids
    ])
    exp_mat = np.column_stack([
        inv_ser[rid].reindex(common).fillna(0.0).to_numpy(dtype=float)
        for rid in run_ids
    ])
    return common, ret_mat, exp_mat, run_ids


def simulate_netted_combination(
    runs: list[dict[str, Any]],
    weights: list[float],
    *,
    gross_cap: float = 1.0,
    turnover_cost_bps: float = 15.0,
    capital: float = 100000.0,
) -> dict[str, Any]:
    """Simulate a single shared-capital portfolio with gross capping & netted turnover transaction costs."""
    k = len(runs)
    if len(weights) != k or k == 0:
        raise ValueError("weights length must match runs count")
    w = np.asarray(weights, dtype=float)
    w_sum = float(np.sum(np.abs(w)))
    if w_sum <= 1e-12:
        raise ValueError("At least one non-zero combination weight required")
    w = w / w_sum

    dates, ret_mat, exp_mat, run_ids = _aligned_exposure_and_asset_returns(runs)
    n_t = len(dates)

    # Netted gross exposure ratio at each bar across sleeves sharing ONE pool of capital
    net_exp = exp_mat @ w
    cap_scale = np.where(np.abs(net_exp) > gross_cap, gross_cap / np.maximum(np.abs(net_exp), 1e-9), 1.0)
    capped_net_exp = net_exp * cap_scale

    # Combined return scales sleeve returns proportionally when aggregate gross cap binds
    raw_port_ret = (ret_mat @ w) * cap_scale
    # Netted turnover cost charged on delta in net aggregate position (crossed legs save cost!)
    prev_exp = 0.0
    net_rets = np.empty(n_t, dtype=float)
    tot_turnover = 0.0
    tot_cost_inr = 0.0
    eq = float(capital)
    peak = eq
    ledger: list[dict[str, Any]] = []

    for t in range(n_t):
        d_exp = abs(float(capped_net_exp[t]) - prev_exp)
        tot_turnover += d_exp
        cost_frac = d_exp * (turnover_cost_bps * 1e-4)
        tot_cost_inr += cost_frac * eq
        net_r = float(raw_port_ret[t]) - cost_frac
        net_rets[t] = net_r
        eq = max(0.0, eq * (1.0 + net_r))
        peak = max(peak, eq)
        dd = 1.0 - eq / peak if peak > 0 else 0.0
        ledger.append({
            "timestamp": str(dates[t]),
            "equity": round(eq, 4),
            "drawdown": round(dd, 6),
            "net_exposure": round(float(capped_net_exp[t]), 6),
        })
        prev_exp = float(capped_net_exp[t])

    sr, _, _, _ = non_annualized_sharpe(net_rets[1:])
    sr_ann = (sr * math.sqrt(252.0)) if sr is not None else None
    vol_ann = float(np.std(net_rets[1:], ddof=1)) * math.sqrt(252.0) if n_t > 2 else 0.0
    max_dd = max((row["drawdown"] for row in ledger), default=0.0)

    # Also quantify naive un-netted turnover vs netted turnover
    gross_sleeve_turnover = float(np.sum(np.abs(np.diff(exp_mat, axis=0, prepend=0.0)) @ np.abs(w)))
    netting_savings_ratio = max(0.0, 1.0 - (tot_turnover / max(gross_sleeve_turnover, 1e-9)))

    return {
        "run_ids": run_ids,
        "weights": {rid: round(float(val), 6) for rid, val in zip(run_ids, w)},
        "ledger": ledger,
        "metrics": {
            "total_return": round(eq / capital - 1.0, 6),
            "sharpe": clean_optional_float(sr_ann),
            "volatility": round(vol_ann, 6),
            "max_drawdown": round(max_dd, 6),
            "netted_turnover": round(tot_turnover, 6),
            "gross_sleeve_turnover": round(gross_sleeve_turnover, 6),
            "netting_turnover_savings_pct": round(netting_savings_ratio * 100.0, 2),
            "total_cost_inr": round(tot_cost_inr, 2),
        },
        "returns": net_rets[1:].tolist(),
    }


def _pareto_frontier(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find non-dominated points maximizing total_return and minimizing max_drawdown & netted_turnover."""
    frontier: list[dict[str, Any]] = []
    for i, a in enumerate(candidates):
        ma = a["metrics"]
        dominated = False
        for j, b in enumerate(candidates):
            if i == j:
                continue
            mb = b["metrics"]
            no_worse = (
                mb["total_return"] >= ma["total_return"]
                and mb["max_drawdown"] <= ma["max_drawdown"]
                and mb["netted_turnover"] <= ma["netted_turnover"]
            )
            strictly_better = (
                mb["total_return"] > ma["total_return"]
                or mb["max_drawdown"] < ma["max_drawdown"]
                or mb["netted_turnover"] < ma["netted_turnover"]
            )
            if no_worse and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(a)
    return sorted(frontier, key=lambda x: x["metrics"]["total_return"], reverse=True)


def explore_combinations(
    runs: list[dict[str, Any]],
    *,
    method: CombinationMethod = "equal",
    custom_weights: list[float] | None = None,
    n_trials_budget: int = 24,
    gross_cap: float = 1.0,
    turnover_cost_bps: float = 15.0,
    seed: int = 42,
    dataset_id: str = "",
    record_trials_root: Path | None = None,
) -> dict[str, Any]:
    """Explore shared-capital portfolio weights via Equal/Custom/ERC/Grid/Random/Bayesian search + Pareto + DSR."""
    k = len(runs)
    if k < 2:
        raise ValueError("Need at least 2 runs to explore combinations")

    dates, ret_mat, _, run_ids = _aligned_exposure_and_asset_returns(runs)
    del dates
    weight_vectors: list[np.ndarray] = []

    if method == "equal":
        weight_vectors = [np.full(k, 1.0 / k)]
    elif method == "custom":
        if not custom_weights or len(custom_weights) != k:
            raise ValueError("custom_weights must match number of runs")
        w = np.asarray(custom_weights, dtype=float)
        weight_vectors = [w / max(float(np.sum(np.abs(w))), 1e-12)]
    elif method == "risk_parity":
        cov = np.cov(ret_mat.T, ddof=1) * 252.0 if k > 1 else np.array([[float(np.var(ret_mat, ddof=1)) * 252.0]])
        cov = np.atleast_2d(cov)
        w_erc = _solve_erc(cov, np.zeros(k), np.ones(k), 1.0)
        weight_vectors = [w_erc / max(float(np.sum(w_erc)), 1e-12)]
    elif method == "grid":
        steps = 5 if k == 2 else (4 if k == 3 else 3)
        raw_grid = itertools.product(np.linspace(0.0, 1.0, steps), repeat=k)
        seen = set()
        for tup in raw_grid:
            arr = np.asarray(tup, dtype=float)
            s = float(np.sum(arr))
            if s <= 1e-9:
                continue
            wn = np.round(arr / s, 4)
            key = tuple(wn.tolist())
            if key not in seen:
                seen.add(key)
                weight_vectors.append(wn)
                if len(weight_vectors) >= max(n_trials_budget, 25):
                    break
    elif method == "random":
        rng = np.random.default_rng(seed)
        draws = rng.dirichlet(np.ones(k), size=n_trials_budget)
        weight_vectors = [d for d in draws]
    elif method == "bayesian":
        # Sobol quasi-random initial design followed by GP UCB surrogate search on the simplex
        n_init = max(6, min(10, n_trials_budget // 2))
        sobol = qmc.Sobol(d=k, scramble=True, seed=seed)
        m_pow = max(3, math.ceil(math.log2(max(n_init, 8))))
        raw_sobol = sobol.random_base2(m=m_pow)[:n_init]
        raw_sobol = np.maximum(raw_sobol, 1e-4)
        init_w = raw_sobol / np.sum(raw_sobol, axis=1, keepdims=True)
        weight_vectors.extend(init_w)
    else:
        raise ValueError(f"Unknown combination method: {method}")

    candidates: list[dict[str, Any]] = []

    def _eval_and_record(w_vec: np.ndarray, idx_num: int) -> dict[str, Any]:
        sim = simulate_netted_combination(
            runs,
            w_vec.tolist(),
            gross_cap=gross_cap,
            turnover_cost_bps=turnover_cost_bps,
        )
        if record_trials_root is not None:
            jobs.record_trial(
                config_id=f"combo_{method}_{hash(tuple(round(float(x), 4) for x in w_vec))}",
                run_id=None,
                dataset_id=dataset_id,
                strategy_id="+".join(run_ids[:3]),
                status="succeeded",
                seed=seed,
                params={"method": method, "weights": sim["weights"], "trial_idx": idx_num},
                root=record_trials_root,
            )
        return sim

    for idx, wv in enumerate(weight_vectors):
        candidates.append(_eval_and_record(wv, idx))

    if method == "bayesian" and len(candidates) < n_trials_budget:
        rng_b = np.random.default_rng(seed + 101)
        remaining = n_trials_budget - len(candidates)
        for step in range(remaining):
            X_obs = np.array([[c["weights"][rid] for rid in run_ids] for c in candidates], dtype=float)
            y_obs = np.array([float(c["metrics"].get("sharpe") or 0.0) for c in candidates], dtype=float)
            gp = GaussianProcessRegressor(kernel=Matern(nu=2.5), alpha=1e-3, random_state=seed + step)
            gp.fit(X_obs, y_obs)
            pool = rng_b.dirichlet(np.ones(k), size=80)
            mu_p, std_p = gp.predict(pool, return_std=True)
            ucb = mu_p + 1.5 * std_p
            next_w = pool[int(np.argmax(ucb))]
            candidates.append(_eval_and_record(next_w, len(candidates)))

    best = max(candidates, key=lambda x: float(x["metrics"].get("sharpe") or -999.0))
    total_global_trials = len(candidates)
    if record_trials_root is not None:
        tr = jobs.list_trials(limit=10, root=record_trials_root)
        total_global_trials = max(total_global_trials, int(tr["total_attempts"]))

    dsr_best = deflated_sharpe_ratio(best["returns"], n_trials=total_global_trials)
    pareto = _pareto_frontier(candidates)

    warning = None
    if len(candidates) >= 10:
        warning = (
            f"OVERFITTING WARNING: Searched {len(candidates)} combinations (global trials={total_global_trials}); "
            f"best raw Sharpe={best['metrics']['sharpe']} vs DSR={dsr_best['dsr']}."
        )

    # Omit heavy full ledger from non-winning candidates in explorer summary to keep responses fast
    summary_rows = [
        {"weights": c["weights"], "metrics": c["metrics"]}
        for c in sorted(candidates, key=lambda x: float(x["metrics"].get("sharpe") or -999.0), reverse=True)
    ]
    return {
        "method": method,
        "n_combinations_evaluated": len(candidates),
        "global_trial_count": total_global_trials,
        "best_combination": best,
        "best_deflated_sharpe": dsr_best,
        "pareto_frontier": [{"weights": p["weights"], "metrics": p["metrics"]} for p in pareto],
        "candidates": summary_rows,
        "overfitting_warning": warning,
    }
