"""S06 — Sector Relative-Value Spreads (explicitly gated by S09 Volatility Regime Switcher)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map
from .s09_vrs import S09Parameters, S09VolatilityRegimeSwitcher


class S06Parameters(BaseModel):
    z_window: int = Field(20, ge=10, le=90)
    entry_z: float = Field(1.75, ge=0.5, le=4.0)
    exit_z: float = Field(0.5, ge=0.0, le=2.0)
    max_half_life: float = Field(25.0, ge=2.0, le=120.0)
    min_s09_reversion_prob: float = Field(0.35, ge=0.0, le=1.0)


class S06SectorRelativeValue(StrategyPlugin):
    strategy_id = "S06"
    name = "Sector Relative-Value Spreads"
    version = "1.0.0"
    params_schema = S06Parameters
    search_space: ClassVar[dict[str, Any]] = {"z_window": [15, 20, 30], "entry_z": [1.5, 2.0]}
    hypothesis = "Related sector ratios revert after temporary flow dislocations, except during persistent macro regime trends."
    economic_rationale = "Balanced asset allocators rebalance sector divergences, while S09 regime gating halts reversion during strong trend/stress shifts."
    formulas = "spread_t = log(S_i,t) - beta_t log(Mkt_t); z_t = (spread_t - mu)/sig; gated to 0 if S09 reversion_weight < min_s09_reversion_prob or phi >= 0.98."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("india_vix", "sector_map")
    warmup_bars = 65
    holding_horizon = "3d-15d spread reversion"
    execution_timing = "Sector relative spread scored at bar close t after S09 regime gate; filled at open t+1."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    short_leg_policy_applies = True
    output_type = "target"
    explainability_fields = ("spread_z", "half_life", "s09_reversion_weight", "gated_by_s09")
    failure_conditions = "Structural sector re-rating or sustained trending markets; requires valid S09 state."
    capacity_notes = "Implemented via sector ETFs or liquid sector constituent baskets."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S06Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        # Explicitly obtain S09 regime probabilities unless caller injects precomputed S09 output
        s09_series = opt.get("s09_regime_series")
        if not s09_series:
            s09_res = S09VolatilityRegimeSwitcher().transform(
                bars,
                S09Parameters(min_train_bars=max(30, min(60, bars["timestamp"].nunique() // 3))),
                optional_data=opt,
            )
            s09_series = s09_res["diagnostics"].get("regime_series", [])
        if not s09_series:
            raise ValueError("S06 requires S09 regime output and cannot run with missing regime state")

        rev_by_ts = {
            pd.Timestamp(r["timestamp"]): r.get("reversion_weight")
            for r in s09_series
        }

        smap = extract_sector_map(bars, opt)
        b = bars.copy()
        b["sector"] = b["symbol"].map(smap)
        # Sector equal-weight index level reconstruction via cumulative mean log return
        piv = b.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        rets = np.log(piv / piv.shift(1))
        sectors = sorted(set(b["sector"]))
        sec_levels = pd.DataFrame(index=piv.index)
        for sec in sectors:
            cols = [c for c in piv.columns if smap.get(c) == sec]
            sec_r = rets[cols].mean(axis=1).fillna(0.0)
            sec_levels[sec] = np.cumsum(sec_r)
        mkt_log = rets.mean(axis=1).fillna(0.0).cumsum()

        dates = piv.index.to_list()
        sec_scores: dict[tuple[Any, str], tuple[float, list[str]]] = {}
        gated_count = 0

        for sec in sectors:
            spread = sec_levels[sec] - mkt_log
            state_pos = 0.0
            for t in range(len(dates)):
                dt = dates[t]
                rev_w = rev_by_ts.get(pd.Timestamp(dt))
                if t + 1 < params.z_window or rev_w is None or not math.isfinite(float(rev_w)):
                    sec_scores[(dt, sec)] = (np.nan, ["warmup_or_missing_s09"])
                    continue

                if float(rev_w) < params.min_s09_reversion_prob:
                    state_pos = 0.0
                    gated_count += 1
                    sec_scores[(dt, sec)] = (0.0, ["gated_by_s09_trend_regime"])
                    continue

                win = spread.iloc[t + 1 - params.z_window : t + 1].to_numpy(dtype=float)
                sd = float(np.std(win, ddof=1))
                if sd <= 1e-12:
                    sec_scores[(dt, sec)] = (0.0, ["flat_spread"])
                    continue
                # Causal AR(1) phi check
                x0, x1 = win[:-1] - win[:-1].mean(), win[1:] - win[1:].mean()
                denom = float(np.dot(x0, x0))
                phi = float(np.dot(x0, x1) / denom) if denom > 1e-12 else 1.0
                if not (0.0 < phi < 0.985):
                    state_pos = 0.0
                    sec_scores[(dt, sec)] = (0.0, ["nonstationary_spread"])
                    continue
                hl = -math.log(2.0) / math.log(phi)
                if hl > params.max_half_life:
                    state_pos = 0.0
                    sec_scores[(dt, sec)] = (0.0, ["half_life_exceeds_max"])
                    continue

                z = (win[-1] - float(np.mean(win))) / sd
                if abs(z) >= params.entry_z:
                    state_pos = float(-np.sign(z) * min(abs(z) / params.entry_z, 2.0))
                elif abs(z) <= params.exit_z:
                    state_pos = 0.0
                sec_scores[(dt, sec)] = (state_pos, [f"spread_z:{round(z, 2)}", f"s09_rev:{round(float(rev_w), 2)}"])

        out = b[["timestamp", "symbol", "instrument_id", "available_at", "sector"]].copy()
        scores: list[float] = []
        reasons: list[list[str]] = []
        for ts_val, sec_val in zip(out["timestamp"].tolist(), out["sector"].tolist()):
            sc, rsn = sec_scores.get((ts_val, sec_val), (np.nan, ["missing_sector"]))
            scores.append(sc)
            reasons.append(rsn)
        out["raw_score"] = scores
        out["eligible"] = [pd.notna(s) for s in scores]
        out["reason_codes"] = reasons
        return out, {"sectors_evaluated": sectors, "gated_by_s09_count": gated_count}
