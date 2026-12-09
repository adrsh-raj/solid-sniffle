"""S10 — Opening-Gap Behaviour Model (strictly clock-checked gap fill vs continuation)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map, is_intraday_panel


class S10Parameters(BaseModel):
    atr_window: int = Field(14, ge=5, le=60)
    min_train_obs: int = Field(30, ge=10, le=250)
    min_bucket_count: int = Field(5, ge=2, le=50)
    shrinkage_prior_n: float = Field(10.0, ge=1.0, le=100.0)
    min_abs_gap_atr: float = Field(0.25, ge=0.05, le=3.0)
    cost_hurdle: float = Field(0.001, ge=0.0, le=0.02)


class S10OpeningGapModel(StrategyPlugin):
    strategy_id = "S10"
    name = "Opening-Gap Behaviour Model"
    version = "1.0.0"
    params_schema = S10Parameters
    search_space: ClassVar[dict[str, Any]] = {"min_abs_gap_atr": [0.25, 0.50], "shrinkage_prior_n": [5.0, 10.0]}
    hypothesis = "ATR-normalised opening gaps exhibit state-dependent continuation vs fill conditional probabilities conditioned on size and sector gap alignment."
    economic_rationale = "Small isolated overnight gaps often reflect thin-auction noise and mean-revert, whereas wide sector-aligned gaps mark institutional repricing."
    formulas = "gap_t = (open_t - close_{t-1}) / ATR_{t-1}; E[ret | bucket] = sum(ret_b) / (N_b + prior_n); requires > cost_hurdle on OOS matured buckets."
    required_datasets = ("ohlcv",)
    optional_datasets = ("intraday_bars", "sector_map")
    warmup_bars = 35
    holding_horizon = "1d intraday/next-open drift"
    execution_timing = "An opening observation CANNOT execute at that same opening price; requires subsequent intraday bar or scores next-session drift in daily research mode."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    output_type = "target"
    explainability_fields = ("gap_atr", "bucket", "bucket_count", "shrunk_expectancy", "execution_clock_note")
    failure_conditions = "Daily-only bars cannot claim same-session opening execution; sparse extreme gap buckets."
    capacity_notes = "Moderate liquidity impact near market open."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S10Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        intraday_mode = is_intraday_panel(bars) or bool(opt.get("has_subsequent_intraday_bars"))
        piv_o = bars.pivot_table(index="timestamp", columns="symbol", values="open").sort_index()
        piv_h = bars.pivot_table(index="timestamp", columns="symbol", values="high").sort_index()
        piv_l = bars.pivot_table(index="timestamp", columns="symbol", values="low").sort_index()
        piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        dates = piv_c.index.to_list()
        n = len(dates)
        syms = sorted(piv_c.columns.tolist())

        # Compute ATR strictly up to bar t-1
        prev_c = piv_c.shift(1)
        tr = pd.concat(
            [
                (piv_h - piv_l),
                (piv_h - prev_c).abs(),
                (piv_l - prev_c).abs(),
            ],
            axis=0,
        ).groupby(level=0).max()
        atr_prev = tr.rolling(params.atr_window, min_periods=max(5, params.atr_window // 2)).mean().shift(1)

        gap_atr = (piv_o - prev_c) / atr_prev.replace(0.0, np.nan)
        # Executable target after observing gap at open_t: next-day open->close or post-open continuation when intraday exists
        if intraday_mode:
            target_ret = (piv_c / piv_o) - 1.0
        else:
            # In daily-only mode, next executable fill is at t+1 open -> t+1 close (no same-open phantom fill!)
            target_ret = (piv_c.shift(-1) / piv_o.shift(-1)) - 1.0

        # Sector average gap per timestamp
        sec_gap = pd.DataFrame(index=piv_c.index, columns=syms, dtype=float)
        for s in syms:
            peers = [p for p in syms if smap.get(p) == smap.get(s)]
            sec_gap[s] = gap_atr[peers].mean(axis=1)

        scores: dict[tuple[Any, str], float] = {}
        reasons: dict[tuple[Any, str], list[str]] = {}
        # Expand matured observations [0 .. t - (1 if intraday else 2)] before predicting date t
        matured_lag = 1 if intraday_mode else 2
        bucket_stats: dict[str, list[float]] = {}
        eval_ptr = 0

        for t in range(n):
            dt = dates[t]
            while eval_ptr <= t - matured_lag:
                if eval_ptr >= params.atr_window:
                    for s in syms:
                        g_v = float(gap_atr[s].iloc[eval_ptr]) if pd.notna(gap_atr[s].iloc[eval_ptr]) else np.nan
                        sg_v = float(sec_gap[s].iloc[eval_ptr]) if pd.notna(sec_gap[s].iloc[eval_ptr]) else 0.0
                        r_v = float(target_ret[s].iloc[eval_ptr]) if pd.notna(target_ret[s].iloc[eval_ptr]) else np.nan
                        if math.isfinite(g_v) and math.isfinite(r_v) and abs(g_v) >= params.min_abs_gap_atr:
                            b_key = f"{'UP' if g_v > 0 else 'DN'}_{'WIDE' if abs(g_v) >= 1.0 else 'MED'}_{'ALIGN' if g_v * sg_v >= 0 else 'CTR'}"
                            bucket_stats.setdefault(b_key, []).append(r_v)
                eval_ptr += 1

            total_hist = sum(len(v) for v in bucket_stats.values())
            for s in syms:
                g_cur = float(gap_atr[s].iloc[t]) if pd.notna(gap_atr[s].iloc[t]) else np.nan
                sg_cur = float(sec_gap[s].iloc[t]) if pd.notna(sec_gap[s].iloc[t]) else 0.0
                if not math.isfinite(g_cur):
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_atr"]
                    continue
                if total_hist < params.min_train_obs:
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_gap_buckets"]
                    continue
                if abs(g_cur) < params.min_abs_gap_atr:
                    scores[(dt, s)] = 0.0
                    reasons[(dt, s)] = ["below_min_gap_atr"]
                    continue
                b_key = f"{'UP' if g_cur > 0 else 'DN'}_{'WIDE' if abs(g_cur) >= 1.0 else 'MED'}_{'ALIGN' if g_cur * sg_cur >= 0 else 'CTR'}"
                hist = bucket_stats.get(b_key, [])
                cnt = len(hist)
                if cnt < params.min_bucket_count:
                    scores[(dt, s)] = 0.0
                    reasons[(dt, s)] = [f"sparse_bucket:{b_key}:{cnt}"]
                    continue
                shrunk_exp = float(np.sum(hist)) / (cnt + params.shrinkage_prior_n)
                if abs(shrunk_exp) <= params.cost_hurdle:
                    scores[(dt, s)] = 0.0
                    reasons[(dt, s)] = [f"below_cost_hurdle:{b_key}:{shrunk_exp:.4f}"]
                else:
                    sc = float(np.sign(shrunk_exp) * min(abs(shrunk_exp) / max(params.cost_hurdle, 1e-4), 2.0))
                    if position_mode == "LONG_ONLY" and sc < 0:
                        sc = 0.0
                    scores[(dt, s)] = sc
                    reasons[(dt, s)] = [f"bucket:{b_key}", f"exp:{shrunk_exp:.4f}", f"n:{cnt}"]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {
            "intraday_execution_verified": intraday_mode,
            "daily_research_mode": not intraday_mode,
            "learned_bucket_counts": {k: len(v) for k, v in bucket_stats.items()},
        }
