"""Monte Carlo simulations (block bootstrap, trade reshuffle, matched random entry) & placebo tests."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from ..signals.base import clean_optional_float
from ..signals.registry import get_strategy_plugin
from .statistics import non_annualized_sharpe


def _drawdown_from_equity(equity: np.ndarray, initial: float) -> tuple[float, int]:
    # The account can be underwater immediately after its first observation.
    peak = np.maximum.accumulate(np.r_[initial, equity])[1:]
    dd = 1.0 - equity / peak
    max_dd = float(np.max(dd)) if len(dd) else 0.0
    cur_rec = 0
    max_rec = 0
    for d in dd:
        if d > 1e-9:
            cur_rec += 1
            max_rec = max(max_rec, cur_rec)
        else:
            cur_rec = 0
    return max_dd, max_rec


def run_monte_carlo(
    returns: list[float] | np.ndarray,
    *,
    trade_pnls: list[float] | None = None,
    capital: float = 100000.0,
    exposure_series: list[float] | None = None,
    benchmark_returns: list[float] | None = None,
    mean_block_len: float = 10.0,
    n_sims: int = 300,
    ruin_drawdown_threshold: float = 0.25,
    seed: int = 42,
) -> dict[str, Any]:
    """Stationary block bootstrap, trade-P&L reshuffle & matched-exposure random-entry baseline."""
    rng = np.random.default_rng(seed)
    arr = np.asarray(returns, dtype=float)
    arr = arr[np.isfinite(arr)]
    n = len(arr)
    if n < 10:
        raise ValueError("Need >= 10 return observations for Monte Carlo")

    sr_act, _, _, _ = non_annualized_sharpe(arr)
    act_sr_ann = (sr_act * math.sqrt(252.0)) if sr_act is not None else 0.0
    p_stop = min(1.0, 1.0 / max(mean_block_len, 1.0))

    # 1. Politis-Romano Stationary Block Bootstrap
    boot_mdds: list[float] = []
    boot_recs: list[int] = []
    boot_rets: list[float] = []
    for _ in range(n_sims):
        sim = np.empty(n, dtype=float)
        idx = int(rng.integers(0, n))
        for k in range(n):
            sim[k] = arr[idx]
            if rng.random() < p_stop:
                idx = int(rng.integers(0, n))
            else:
                idx = (idx + 1) % n
        equity = np.cumprod(1.0 + sim)
        mdd, rec = _drawdown_from_equity(equity, 1.0)
        boot_mdds.append(mdd)
        boot_recs.append(rec)
        boot_rets.append(float(equity[-1] - 1.0))

    ruin_prob_boot = float(np.mean(np.array(boot_mdds) >= ruin_drawdown_threshold))

    # 2. Trade P&L Reshuffle
    trade_summary: dict[str, Any] | None = None
    if trade_pnls and len(trade_pnls) >= 3:
        if not math.isfinite(capital) or capital <= 0:
            raise ValueError("Trade reshuffling requires positive finite initial capital")
        t_arr = np.asarray(trade_pnls, dtype=float)
        t_mdds: list[float] = []
        for _ in range(n_sims):
            shuf = rng.permutation(t_arr)
            mdd_t, _ = _drawdown_from_equity(capital + np.cumsum(shuf), capital)
            t_mdds.append(mdd_t)
        trade_summary = {
            "n_trades": len(trade_pnls),
            "p50_max_drawdown": round(float(np.quantile(t_mdds, 0.50)), 6),
            "p95_max_drawdown": round(float(np.quantile(t_mdds, 0.95)), 6),
            "ruin_probability": round(float(np.mean(np.array(t_mdds) >= ruin_drawdown_threshold)), 6),
        }

    # 3. Matched-exposure random-entry baseline
    rand_sharpes: list[float] = []
    if exposure_series and benchmark_returns and len(benchmark_returns) >= n:
        exp_arr = np.asarray(exposure_series[:n], dtype=float)
        p_active = float(np.clip(np.mean(np.abs(exp_arr) > 1e-6), 0.05, 1.0))
        bench_arr = np.asarray(benchmark_returns[:n], dtype=float)
        for _ in range(n_sims):
            mask = (rng.random(n) < p_active).astype(float)
            sim_r = mask * bench_arr
            sr_r, _, _, _ = non_annualized_sharpe(sim_r)
            rand_sharpes.append((sr_r * math.sqrt(252.0)) if sr_r is not None else 0.0)
    else:
        # Random sign timing keeping identical return magnitude distribution
        for _ in range(n_sims):
            signs = rng.choice([-1.0, 1.0], size=n)
            sim_r = signs * arr
            sr_r, _, _, _ = non_annualized_sharpe(sim_r)
            rand_sharpes.append((sr_r * math.sqrt(252.0)) if sr_r is not None else 0.0)

    rand_pct = float(np.mean(np.array(rand_sharpes) <= act_sr_ann)) if rand_sharpes else 0.5

    return {
        "n_sims": n_sims,
        "mean_block_len": mean_block_len,
        "actual_sharpe_annual": round(act_sr_ann, 4),
        "block_bootstrap": {
            "p50_max_drawdown": round(float(np.quantile(boot_mdds, 0.50)), 6),
            "p95_max_drawdown": round(float(np.quantile(boot_mdds, 0.95)), 6),
            "p99_max_drawdown": round(float(np.quantile(boot_mdds, 0.99)), 6),
            "p50_recovery_bars": round(float(np.quantile(boot_recs, 0.50))),
            "p95_recovery_bars": round(float(np.quantile(boot_recs, 0.95))),
            "p05_total_return": round(float(np.quantile(boot_rets, 0.05)), 6),
            "p50_total_return": round(float(np.quantile(boot_rets, 0.50)), 6),
            "p95_total_return": round(float(np.quantile(boot_rets, 0.95)), 6),
            "ruin_probability": round(ruin_prob_boot, 6),
        },
        "trade_reshuffle": trade_summary,
        "random_entry_baseline": {
            "median_sharpe": round(float(np.median(rand_sharpes)), 4),
            "p95_sharpe": round(float(np.quantile(rand_sharpes, 0.95)), 4),
            "actual_beats_percentile": round(rand_pct, 4),
        },
    }


def _evaluate_signal_frame_sharpe(signal_df: pd.DataFrame, bars: pd.DataFrame) -> float:
    piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
    piv_o = bars.pivot_table(index="timestamp", columns="symbol", values="open").sort_index()
    # Causal execution: score at close t trades next-open[t+1] -> close[t+1]
    nxt_ret = (piv_c.shift(-1) / piv_o.shift(-1) - 1.0)
    piv_sc = signal_df.pivot_table(index="timestamp", columns="symbol", values="normalised_score").reindex(piv_c.index)
    denom = piv_sc.abs().sum(axis=1).replace(0.0, np.nan)
    w = piv_sc.div(denom, axis=0).fillna(0.0)
    daily_r = (w * nxt_ret).sum(axis=1).dropna().to_numpy(dtype=float)[:-1]
    sr, _, _, _ = non_annualized_sharpe(daily_r)
    return float(sr * math.sqrt(252.0)) if sr is not None else 0.0


def run_placebo_tests(
    bars: pd.DataFrame,
    strategy_id: str,
    *,
    params: dict[str, Any] | None = None,
    sector_map: dict[str, str] | None = None,
    optional_data: dict[str, Any] | None = None,
    position_mode: str = "LONG_ONLY",
    n_placebos: int = 8,
    seed: int = 123,
) -> dict[str, Any]:
    """Run signal-shuffle, time-shift, and sector-label-scrambling placebos on a strategy."""
    rng = np.random.default_rng(seed)
    plug = get_strategy_plugin(strategy_id)
    opt = {"sector_map": sector_map or {}, **(optional_data or {})}
    base_res = plug.transform(bars, params=params or {}, optional_data=opt, position_mode=position_mode)
    if not base_res["available"]:
        return {"available": False, "reason": base_res["data_status"]}

    sf = base_res["signals"].copy()
    real_sharpe = _evaluate_signal_frame_sharpe(sf, bars)

    # 1. Signal score permutation placebo
    shuf_sharpes: list[float] = []
    for _ in range(n_placebos):
        sf_p = sf.copy()
        valid_mask = sf_p["normalised_score"].notna()
        vals = sf_p.loc[valid_mask, "normalised_score"].to_numpy(dtype=float)
        sf_p.loc[valid_mask, "normalised_score"] = rng.permutation(vals)
        shuf_sharpes.append(_evaluate_signal_frame_sharpe(sf_p, bars))

    # 2. Time-shift placebo (circular shift across dates by +13..+37 bars)
    shift_sharpes: list[float] = []
    dates = sorted(sf["timestamp"].unique())
    for k in range(min(n_placebos, 5)):
        shift_k = 13 + k * 7
        date_map = {d: dates[(i + shift_k) % len(dates)] for i, d in enumerate(dates)}
        sf_t = sf.copy()
        sf_t["timestamp"] = sf_t["timestamp"].map(date_map)
        shift_sharpes.append(_evaluate_signal_frame_sharpe(sf_t, bars))

    # 3. Sector-label scrambling placebo
    sec_sharpes: list[float] = []
    if sector_map:
        syms = sorted(sector_map.keys())
        orig_secs = [sector_map[s] for s in syms]
        for _ in range(min(n_placebos, 5)):
            perm_secs = list(rng.permutation(orig_secs))
            fake_map = dict(zip(syms, perm_secs))
            opt_s = {**opt, "sector_map": fake_map}
            res_s = plug.transform(bars, params=params or {}, optional_data=opt_s, position_mode=position_mode)
            if res_s["available"]:
                sec_sharpes.append(_evaluate_signal_frame_sharpe(res_s["signals"], bars))

    return {
        "available": True,
        "strategy_id": strategy_id,
        "real_sharpe_annual": round(real_sharpe, 4),
        "signal_shuffle_mean_sharpe": clean_optional_float(float(np.mean(shuf_sharpes))),
        "signal_shuffle_p_beat": round(float(np.mean(np.array(shuf_sharpes) >= real_sharpe)), 4),
        "time_shift_mean_sharpe": clean_optional_float(float(np.mean(shift_sharpes))),
        "sector_scramble_mean_sharpe": clean_optional_float(float(np.mean(sec_sharpes))) if sec_sharpes else None,
        "sector_sensitive": bool(sec_sharpes and abs(real_sharpe - float(np.mean(sec_sharpes))) > 0.10),
    }
