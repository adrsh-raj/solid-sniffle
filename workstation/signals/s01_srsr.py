"""S01 — Sector Relative-Strength Rotation (SRSR)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map, pivot_universe_mask


class S01Parameters(BaseModel):
    short_horizon: int = Field(20, ge=5, le=90)
    mid_horizon: int = Field(60, ge=15, le=180)
    long_horizon: int = Field(120, ge=30, le=300)
    w_short: float = Field(0.30, ge=0.0, le=1.0)
    w_mid: float = Field(0.40, ge=0.0, le=1.0)
    w_long: float = Field(0.30, ge=0.0, le=1.0)
    sma_window: int = Field(50, ge=10, le=200)
    min_breadth: float = Field(0.55, ge=0.0, le=1.0)
    top_k: int = Field(3, ge=1, le=20)
    hysteresis_band: int = Field(1, ge=0, le=10)


class S01SectorRelativeStrength(StrategyPlugin):
    strategy_id = "S01"
    name = "Sector Relative-Strength Rotation"
    version = "1.0.0"
    params_schema = S01Parameters
    search_space: ClassVar[dict[str, Any]] = {"top_k": [2, 3, 4], "min_breadth": [0.45, 0.55, 0.65], "hysteresis_band": [1, 2]}
    hypothesis = "Sector leadership persists over intermediate horizons when broad constituent participation confirms trend health."
    economic_rationale = "Institutional asset allocators rebalance slowly across sectors along earnings revision and cycle shifts; hysteresis avoids costly flip-flops."
    formulas = "RS_h(S) = (log_ret_h(S) - log_ret_h(Mkt)) / sigma_h(S-Mkt); Score = sum_h w_h * RS_h if pct_above_SMA50 >= min_breadth."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("sector_map",)
    warmup_bars = 60
    holding_horizon = "10d-30d sector swing"
    execution_timing = "Sector RS and SMA50 breadth computed at close t; target constituents traded at open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("sector_rank", "rs_score", "sector_breadth_sma50", "held_hysteresis")
    failure_conditions = "Sharp V-shaped sector reversals where defensive & cyclical leadership flips overnight."
    capacity_notes = "Rotates liquid large-cap sector constituents or sector index futures."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S01Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del position_mode
        smap = extract_sector_map(bars, optional_data)
        b = bars.copy()
        b["sector"] = b["symbol"].map(smap)
        piv_close = b.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        u_mask = pivot_universe_mask(b, piv_close.index, piv_close.columns)
        dates = piv_close.index.to_list()
        n = len(dates)

        horizons = (params.short_horizon, params.mid_horizon, params.long_horizon)
        weights = (params.w_short, params.w_mid, params.w_long)
        w_sum = sum(weights) or 1.0
        weights = tuple(w / w_sum for w in weights)

        # Equal-weight benchmark & sector cumulative log prices using ONLY in-universe constituents at each date
        log_rets = np.log(piv_close / piv_close.shift(1)).where(u_mask)
        mkt_ret = log_rets.mean(axis=1).fillna(0.0)
        mkt_log = mkt_ret.cumsum()

        sectors = sorted(set(b["sector"]))
        sec_cols = {sec: [c for c in piv_close.columns if smap.get(c) == sec] for sec in sectors}
        sec_log: dict[str, pd.Series] = {}
        sec_breadth: dict[str, pd.Series] = {}
        sma_eff = min(params.sma_window, max(5, n // 3))
        sma_mat = piv_close.rolling(sma_eff, min_periods=max(3, sma_eff // 2)).mean()
        piv_u = piv_close.where(u_mask)
        sma_u = sma_mat.where(u_mask)

        for sec, cols in sec_cols.items():
            sr = log_rets[cols].mean(axis=1).fillna(0.0)
            sec_log[sec] = sr.cumsum()
            above = (piv_u[cols] > sma_u[cols]).sum(axis=1) / sma_u[cols].notna().sum(axis=1).replace(0, np.nan)
            sec_breadth[sec] = above

        held_sectors: set[str] = set()
        sec_scores: dict[tuple[Any, str], tuple[float, list[str]]] = {}
        min_req_bars = min(params.short_horizon + 2, max(10, n // 4))
        rotation_log: list[dict[str, Any]] = []

        for t in range(n):
            dt = dates[t]
            if t < min_req_bars:
                for sec in sectors:
                    sec_scores[(dt, sec)] = (np.nan, ["warmup_horizon"])
                continue

            candidates: list[tuple[str, float, float]] = []
            breadth_fails: dict[str, float] = {}
            for sec in sectors:
                br = float(sec_breadth[sec].iloc[t]) if pd.notna(sec_breadth[sec].iloc[t]) else 0.0
                diff_log = sec_log[sec] - mkt_log
                rs_blend = 0.0
                active_w = 0.0
                for h, w in zip(horizons, weights):
                    if t >= h:
                        excess_ret = float(diff_log.iloc[t] - diff_log.iloc[t - h])
                        win_diff = diff_log.diff().iloc[t + 1 - h : t + 1].dropna()
                        vol_h = float(win_diff.std(ddof=1) * math.sqrt(h)) if len(win_diff) >= 5 else 0.01
                        vol_h = max(vol_h, 1e-4)
                        rs_blend += w * (excess_ret / vol_h)
                        active_w += w
                if active_w <= 0:
                    breadth_fails[sec] = br
                    continue
                rs_blend /= active_w
                if br < params.min_breadth:
                    breadth_fails[sec] = br
                else:
                    candidates.append((sec, rs_blend, br))

            # Deterministic tie-breaking: sort by (-rs_blend, sector_name)
            candidates.sort(key=lambda item: (-item[1], item[0]))
            rank_map = {sec: (idx + 1, rs_val, br_val) for idx, (sec, rs_val, br_val) in enumerate(candidates)}

            # Hysteresis state transition
            next_held: set[str] = set()
            for sec in sorted(held_sectors):
                if sec in rank_map and rank_map[sec][0] <= (params.top_k + params.hysteresis_band):
                    next_held.add(sec)
            for sec, _, _ in candidates:
                if len(next_held) >= params.top_k:
                    break
                next_held.add(sec)
            held_sectors = next_held

            for sec in sectors:
                if sec in held_sectors:
                    rk, rsv, brv = rank_map[sec]
                    val = max(0.05, rsv) if rsv > 0 else 0.05
                    sec_scores[(dt, sec)] = (float(val / max(1, len(sec_cols[sec]))), [f"held_rank:{rk}", f"breadth:{brv:.2f}"])
                elif sec in breadth_fails:
                    sec_scores[(dt, sec)] = (0.0, [f"breadth_below_min:{breadth_fails[sec]:.2f}"])
                else:
                    sec_scores[(dt, sec)] = (0.0, ["not_top_k"])
            rotation_log.append({"timestamp": str(dt), "held_sectors": sorted(held_sectors)})

        out = b[["timestamp", "symbol", "instrument_id", "available_at", "sector"]].copy()
        sc_list, rs_list = [], []
        for dt_v, sec_v in zip(out["timestamp"].tolist(), out["sector"].tolist()):
            sc, rsn = sec_scores.get((dt_v, sec_v), (np.nan, ["missing_sector"]))
            sc_list.append(sc)
            rs_list.append(rsn)
        out["raw_score"] = sc_list
        out["eligible"] = [pd.notna(x) for x in sc_list]
        out["reason_codes"] = rs_list
        return out, {"sectors": sectors, "rotation_history_tail": rotation_log[-10:]}
