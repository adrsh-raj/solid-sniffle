"""S13 — Multi-Speed Volatility-Scaled Trend (MSVT)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin


class S13Parameters(BaseModel):
    speeds: list[int] = Field(default_factory=lambda: [20, 60, 120])
    vol_window: int = Field(20, ge=5, le=90)
    vol_floor: float = Field(0.004, ge=0.0005, le=0.10)
    target_vol_annual: float = Field(0.15, ge=0.02, le=0.50)
    max_leverage: float = Field(1.5, ge=0.25, le=3.0)


class S13MultiSpeedTrend(StrategyPlugin):
    strategy_id = "S13"
    name = "Multi-Speed Volatility-Scaled Trend"
    version = "1.0.0"
    params_schema = S13Parameters
    search_space: ClassVar[dict[str, Any]] = {"vol_window": [15, 20, 30], "target_vol_annual": [0.10, 0.15, 0.20]}
    hypothesis = "Multi-horizon breakouts combined with equal-risk inverse-volatility weighting capture sustained trends cleanly across volatility regimes."
    economic_rationale = "Trend persistence spans multiple institutional rebalancing horizons while inverse-vol sizing stabilizes tail risk."
    formulas = "pos_s,t = clip((2*(C_t - min_{t-1:t-s})/(max_{t-1:t-s} - min_{t-1:t-s}) - 1), -1, 1); target = clip(mean_s(pos_s) * (sigma_tgt / max(sigma_t, floor)), -L_max, L_max)."
    required_datasets = ("ohlcv",)
    warmup_bars = 25
    holding_horizon = "10d-60d multi-speed trend"
    execution_timing = "Prior highs/lows shift(1) exclude bar t from reference bounds; signal decided at close t, traded at open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "sleeve"
    explainability_fields = ("fast_trend", "mid_trend", "slow_trend", "realized_vol")
    failure_conditions = "Choppy whipsaw range-bound markets; zero volatility periods guarded by vol_floor."
    capacity_notes = "High capacity across liquid index/sector futures."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S13Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del optional_data
        piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        piv_h = bars.pivot_table(index="timestamp", columns="symbol", values="high").sort_index()
        piv_l = bars.pivot_table(index="timestamp", columns="symbol", values="low").sort_index()
        rets = np.log(piv_c / piv_c.shift(1))
        daily_tgt = params.target_vol_annual / math.sqrt(252.0)

        dates = piv_c.index.to_list()
        syms = sorted(piv_c.columns.tolist())
        scores: dict[tuple[Any, str], float] = {}
        reasons: dict[tuple[Any, str], list[str]] = {}

        for s in syms:
            c = piv_c[s]
            h = piv_h[s].shift(1)  # Exclude current bar strictly from Donchian bounds!
            l = piv_l[s].shift(1)
            r = rets[s]
            vol = r.rolling(params.vol_window, min_periods=max(5, params.vol_window // 2)).std(ddof=1).clip(lower=params.vol_floor)

            speed_signals: list[pd.Series] = []
            for spd in params.speeds:
                hi_s = h.rolling(spd, min_periods=max(5, spd // 2)).max()
                lo_s = l.rolling(spd, min_periods=max(5, spd // 2)).min()
                span = (hi_s - lo_s).replace(0.0, np.nan)
                sig_s = (2.0 * ((c - lo_s) / span) - 1.0).clip(-1.0, 1.0)
                speed_signals.append(sig_s)

            for t, dt in enumerate(dates):
                active = [float(ss.iloc[t]) for ss in speed_signals if pd.notna(ss.iloc[t])]
                v_t = float(vol.iloc[t]) if pd.notna(vol.iloc[t]) else np.nan
                if not active or not math.isfinite(v_t):
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_msvt"]
                    continue
                blend = float(np.mean(active))
                inv_vol_scale = float(daily_tgt / max(v_t, params.vol_floor))
                tgt = float(np.clip(blend * inv_vol_scale, -params.max_leverage, params.max_leverage))
                if position_mode == "LONG_ONLY":
                    tgt = max(0.0, tgt)
                scores[(dt, s)] = tgt
                reasons[(dt, s)] = [f"speeds:{len(active)}", f"vol:{v_t * math.sqrt(252.0):.2f}", f"blend:{blend:.2f}"]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {"speeds": params.speeds, "vol_floor": params.vol_floor}
