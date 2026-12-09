"""Chronological validation splits: Walk-Forward, Purged & Embargoed K-Fold/CPCV, and Parameter Stability."""
from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd

from .. import jobs
from .statistics import non_annualized_sharpe


def purged_kfold_splits(
    n_samples: int,
    *,
    n_splits: int = 5,
    label_horizon: int = 5,
    embargo_bars: int = 5,
) -> list[dict[str, Any]]:
    """Generate chronologically contiguous K-Fold splits with strict purging before test & embargo after test."""
    if n_samples < max(n_splits * 3, 15):
        raise ValueError("Insufficient samples for purged K-fold CV")
    bounds = np.linspace(0, n_samples, n_splits + 1, dtype=int)
    splits: list[dict[str, Any]] = []

    for k in range(n_splits):
        t0, t1 = int(bounds[k]), int(bounds[k + 1])
        test_idx = list(range(t0, t1))
        # Purge train observations i < t0 whose label [i, i + label_horizon] overlaps [t0, t1)
        left_end = max(0, t0 - label_horizon)
        train_left = list(range(left_end))
        purged_idx = list(range(left_end, t0))
        # Embargo train observations immediately following test fold [t1, t1 + embargo_bars)
        right_start = min(n_samples, t1 + embargo_bars)
        embargoed_idx = list(range(t1, right_start))
        train_right = list(range(right_start, n_samples))
        train_idx = train_left + train_right
        splits.append({
            "fold": k,
            "train_indices": train_idx,
            "test_indices": test_idx,
            "purged_indices": purged_idx,
            "embargoed_indices": embargoed_idx,
        })
    return splits


def combinatorial_purged_cv(
    features: np.ndarray,
    labels: np.ndarray,
    *,
    n_groups: int = 6,
    k_test: int = 2,
    label_horizon: int = 5,
    embargo_bars: int = 5,
    ridge_alpha: float = 1.0,
) -> dict[str, Any]:
    """CPCV: train-only scaling + ridge model fitted strictly on purged/embargoed train splits."""
    X = np.asarray(features, dtype=float)
    y = np.asarray(labels, dtype=float)
    n = len(X)
    if len(y) != n or n < n_groups * 4:
        raise ValueError("Insufficient aligned rows for Combinatorial Purged CV")

    group_bounds = np.linspace(0, n, n_groups + 1, dtype=int)
    group_ranges = [(int(group_bounds[g]), int(group_bounds[g + 1])) for g in range(n_groups)]
    combos = list(itertools.combinations(range(n_groups), k_test))

    oos_returns_by_obs: dict[int, list[float]] = {}
    split_sharpes: list[float] = []
    purged_total = 0
    embargoed_total = 0

    for split_id, test_groups in enumerate(combos):
        test_mask = np.zeros(n, dtype=bool)
        for tg in test_groups:
            s0, s1 = group_ranges[tg]
            test_mask[s0:s1] = True

        # Purge any i where label [i, i + label_horizon] touches ANY test index, plus embargo after test block ends
        train_mask = ~test_mask
        for tg in test_groups:
            s0, s1 = group_ranges[tg]
            p_start = max(0, s0 - label_horizon)
            e_end = min(n, s1 + embargo_bars)
            for idx_p in range(p_start, s0):
                if train_mask[idx_p]:
                    train_mask[idx_p] = False
                    purged_total += 1
            for idx_e in range(s1, e_end):
                if train_mask[idx_e]:
                    train_mask[idx_e] = False
                    embargoed_total += 1

        if int(train_mask.sum()) < 5 or int(test_mask.sum()) < 2:
            continue

        # Train-only normalization and ridge regression fit!
        X_tr, y_tr = X[train_mask], y[train_mask]
        mu_x = np.mean(X_tr, axis=0)
        sd_x = np.where(np.std(X_tr, axis=0, ddof=1) > 1e-12, np.std(X_tr, axis=0, ddof=1), 1.0)
        Z_tr = (X_tr - mu_x) / sd_x
        gram = Z_tr.T @ Z_tr + ridge_alpha * np.eye(X.shape[1])
        beta = np.linalg.solve(gram, Z_tr.T @ y_tr)

        Z_te = (X[test_mask] - mu_x) / sd_x
        pred_te = Z_te @ beta
        pos_te = np.sign(pred_te)
        strat_r = pos_te * y[test_mask]
        sr, _, _, _ = non_annualized_sharpe(strat_r)
        split_sharpes.append(round((sr * math.sqrt(252.0)) if sr is not None else 0.0, 4))

        for obs_idx, val_r in zip(np.where(test_mask)[0], strat_r):
            oos_returns_by_obs.setdefault(int(obs_idx), []).append(float(val_r))

    mean_oos = np.array([float(np.mean(oos_returns_by_obs[k])) for k in sorted(oos_returns_by_obs)], dtype=float)
    sr_comb, _, _, _ = non_annualized_sharpe(mean_oos)
    return {
        "n_groups": n_groups,
        "k_test": k_test,
        "n_splits": len(combos),
        "label_horizon": label_horizon,
        "embargo_bars": embargo_bars,
        "purged_obs_total": purged_total,
        "embargoed_obs_total": embargoed_total,
        "split_sharpes_annual": split_sharpes,
        "mean_split_sharpe": round(float(np.mean(split_sharpes)), 4) if split_sharpes else None,
        "combined_oos_sharpe": round((sr_comb * math.sqrt(252.0)), 4) if sr_comb is not None else None,
    }


def walk_forward_validation(
    bars: pd.DataFrame,
    evaluate_slice_fn: Callable[[pd.DataFrame, dict[str, Any]], dict[str, Any]],
    *,
    param_grid: list[dict[str, Any]],
    window_type: Literal["rolling", "anchored"] = "rolling",
    train_bars: int = 50,
    test_bars: int = 20,
    step_bars: int = 20,
    strategy_id: str = "",
    dataset_id: str = "",
    record_trials_root: Path | None = None,
) -> dict[str, Any]:
    """Rolling/Anchored walk-forward strictly picking params on train prefix and evaluating OOS."""
    dates = sorted(pd.to_datetime(bars["timestamp"]).unique())
    n_dates = len(dates)
    if n_dates < train_bars + test_bars:
        raise ValueError(f"Need at least train_bars+test_bars={train_bars + test_bars} dates, found {n_dates}")
    if not param_grid:
        raise ValueError("param_grid must contain at least one parameter set")

    ts_all = pd.to_datetime(bars["timestamp"])
    windows: list[dict[str, Any]] = []
    stitched_rets: list[float] = []
    stitched_dates: list[str] = []
    stitched_equity: list[float] = [1.0]

    start_pos = train_bars
    while start_pos + test_bars <= n_dates:
        train_start = 0 if window_type == "anchored" else max(0, start_pos - train_bars)
        train_end_excl = start_pos
        test_end_excl = start_pos + test_bars

        tr_dates = set(dates[train_start:train_end_excl])
        train_slice = bars.loc[ts_all.isin(tr_dates)].copy().reset_index(drop=True)

        # Tune strictly inside training slice!
        best_params = param_grid[0]
        best_is_sr = -1e18
        for p_cfg in param_grid:
            res_tr = evaluate_slice_fn(train_slice, p_cfg)
            eq_tr = np.asarray([float(x["equity"]) for x in res_tr["ledger"]], dtype=float)
            r_tr = np.diff(eq_tr) / eq_tr[:-1] if len(eq_tr) >= 2 else np.array([0.0])
            sr_tr, _, _, _ = non_annualized_sharpe(r_tr)
            score_sr = float(sr_tr) if sr_tr is not None else -1e9
            if record_trials_root is not None:
                jobs.record_trial(
                    config_id=f"wf_{strategy_id}_{train_start}_{train_end_excl}_{hash(frozenset(p_cfg.items()))}",
                    run_id=None,
                    dataset_id=dataset_id,
                    strategy_id=strategy_id or "custom",
                    status="succeeded",
                    params={**p_cfg, "wf_window": f"{dates[train_start]}..{dates[train_end_excl - 1]}"},
                    root=record_trials_root,
                )
            if score_sr > best_is_sr:
                best_is_sr = score_sr
                best_params = p_cfg

        # Evaluate selected parameters STRICTLY on OOS slice (+ small causal warmup from train tail ONLY)
        te_dates = set(dates[train_end_excl:test_end_excl])
        warm_start = max(0, train_end_excl - min(30, train_bars))
        full_eval_dates = set(dates[warm_start:test_end_excl])
        eval_slice = bars.loc[ts_all.isin(full_eval_dates)].copy().reset_index(drop=True)
        res_oos_full = evaluate_slice_fn(eval_slice, best_params)
        led = res_oos_full["ledger"]

        oos_pts = [
            (i, row)
            for i, row in enumerate(led)
            if pd.Timestamp(row["timestamp"]) in te_dates
        ]
        win_rets: list[float] = []
        for idx_l, row in oos_pts:
            if idx_l == 0:
                continue
            prev_eq = float(led[idx_l - 1]["equity"])
            cur_eq = float(row["equity"])
            r_step = (cur_eq / prev_eq - 1.0) if prev_eq > 0 else 0.0
            win_rets.append(r_step)
            stitched_rets.append(r_step)
            stitched_dates.append(str(row["timestamp"]))
            stitched_equity.append(stitched_equity[-1] * (1.0 + r_step))

        sr_oos, _, _, _ = non_annualized_sharpe(win_rets)
        windows.append({
            "window_id": len(windows) + 1,
            "window_type": window_type,
            "train_start": str(dates[train_start]),
            "train_end": str(dates[train_end_excl - 1]),
            "test_start": str(dates[train_end_excl]),
            "test_end": str(dates[test_end_excl - 1]),
            "selected_params": best_params,
            "is_sharpe_annual": round(best_is_sr * math.sqrt(252.0), 4) if best_is_sr > -1e8 else None,
            "oos_sharpe_annual": round(sr_oos * math.sqrt(252.0), 4) if sr_oos is not None else None,
            "oos_return": round(float(np.prod(1.0 + np.asarray(win_rets)) - 1.0), 6) if win_rets else 0.0,
        })
        start_pos += step_bars

    sr_tot, _, _, _ = non_annualized_sharpe(stitched_rets)
    return {
        "window_type": window_type,
        "windows": windows,
        "stitched_dates": stitched_dates,
        "stitched_returns": [round(r, 8) for r in stitched_rets],
        "stitched_equity": [round(e, 6) for e in stitched_equity[1:]],
        "oos_total_return": round(stitched_equity[-1] - 1.0, 6),
        "oos_sharpe_annual": round(sr_tot * math.sqrt(252.0), 4) if sr_tot is not None else None,
    }


def parameter_stability_scan(
    evaluate_fn: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    param_x_name: str,
    param_x_values: list[Any],
    param_y_name: str,
    param_y_values: list[Any],
    base_params: dict[str, Any] | None = None,
    strategy_id: str = "",
    dataset_id: str = "",
    record_trials_root: Path | None = None,
) -> dict[str, Any]:
    """2D parameter sensitivity grid returning heatmap, plateau-vs-spike score & neighbor robustness."""
    nx = len(param_x_values)
    ny = len(param_y_values)
    if nx == 0 or ny == 0:
        raise ValueError("Both parameter axes require >= 1 value")

    sharpe_grid = np.full((nx, ny), np.nan, dtype=float)
    ret_grid = np.full((nx, ny), np.nan, dtype=float)
    records: list[dict[str, Any]] = []

    for ix, vx in enumerate(param_x_values):
        for iy, vy in enumerate(param_y_values):
            p = {**(base_params or {}), param_x_name: vx, param_y_name: vy}
            res = evaluate_fn(p)
            eq = np.asarray([float(r["equity"]) for r in res["ledger"]], dtype=float)
            rets = np.diff(eq) / eq[:-1] if len(eq) >= 2 else np.array([0.0])
            sr, _, _, _ = non_annualized_sharpe(rets)
            sr_ann = (sr * math.sqrt(252.0)) if sr is not None else 0.0
            tot_r = float(res["metrics"].get("total_return", eq[-1] / eq[0] - 1.0))
            sharpe_grid[ix, iy] = sr_ann
            ret_grid[ix, iy] = tot_r
            records.append({
                param_x_name: vx,
                param_y_name: vy,
                "sharpe": round(sr_ann, 4),
                "total_return": round(tot_r, 6),
            })
            if record_trials_root is not None:
                jobs.record_trial(
                    config_id=f"scan_{strategy_id}_{param_x_name}_{vx}_{param_y_name}_{vy}",
                    run_id=None,
                    dataset_id=dataset_id,
                    strategy_id=strategy_id or "custom",
                    status="succeeded",
                    params=p,
                    root=record_trials_root,
                )

    flat_max_idx = int(np.nanargmax(sharpe_grid))
    bx, by = divmod(flat_max_idx, ny)
    peak_sr = float(sharpe_grid[bx, by])

    neighbors: list[float] = []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            if dx == 0 and dy == 0:
                continue
            nx_i, ny_i = bx + dx, by + dy
            if 0 <= nx_i < nx and 0 <= ny_i < ny and math.isfinite(sharpe_grid[nx_i, ny_i]):
                neighbors.append(float(sharpe_grid[nx_i, ny_i]))

    if neighbors and peak_sr > 1e-6:
        plateau_score = float(np.clip(np.median(neighbors) / peak_sr, -1.0, 1.0))
        neighbor_robustness = float(np.mean([1.0 if n_sr >= 0.6 * peak_sr else 0.0 for n_sr in neighbors]))
    else:
        plateau_score = 0.0
        neighbor_robustness = 0.0

    return {
        "param_x": param_x_name,
        "x_values": param_x_values,
        "param_y": param_y_name,
        "y_values": param_y_values,
        "sharpe_matrix": [[round(float(v), 4) for v in row] for row in sharpe_grid],
        "return_matrix": [[round(float(v), 6) for v in row] for row in ret_grid],
        "peak_sharpe": round(peak_sr, 4),
        "best_params": {param_x_name: param_x_values[bx], param_y_name: param_y_values[by]},
        "plateau_vs_spike_score": round(plateau_score, 4),
        "neighbor_robustness": round(neighbor_robustness, 4),
        "grid_points": records,
    }
