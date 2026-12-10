"""S08 — Breadth Thrust and Participation Overlay."""
from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, clean_optional_float, pivot_universe_mask


class S08Parameters(BaseModel):
    sma_fast: int = Field(20, ge=5, le=60)
    sma_mid: int = Field(50, ge=15, le=120)
    sma_slow: int = Field(200, ge=40, le=252)
    high_low_window: int = Field(252, ge=30, le=252)
    thrust_low: float = Field(0.40, ge=0.1, le=0.55)
    thrust_high: float = Field(0.615, ge=0.55, le=0.95)
    thrust_window: int = Field(10, ge=3, le=30)
    min_exposure: float = Field(0.25, ge=0.0, le=1.0)
    max_exposure: float = Field(1.00, ge=0.5, le=1.5)


class S08BreadthThrustOverlay(StrategyPlugin):
    strategy_id = "S08"
    name = "Breadth Thrust & Participation Overlay"
    version = "1.0.0"
    params_schema = S08Parameters
    search_space: ClassVar[dict[str, Any]] = {"sma_mid": [40, 50], "thrust_low": [0.35, 0.40], "thrust_high": [0.60, 0.65]}
    hypothesis = "Narrow rallies without broad participation fail prematurely; thrust reversals from oversold to overbought breadth signal durable market uptrends."
    economic_rationale = "Institutional accumulation lifts the majority of constituents concurrently rather than concentrating only in mega-caps."
    formulas = "A/D_t = pct(r>0); pct_above_SMA50; NH-NL; Thrust = cross(A/D_ema10 < thrust_low -> > thrust_high within window)."
    required_datasets = ("ohlcv", "universe_constituents")
    warmup_bars = 55
    holding_horizon = "10d-30d index overlay"
    execution_timing = "Universe breadth computed at bar close t; exposure scales index proxy at open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "overlay"
    explainability_fields = ("adv_pct", "pct_above_sma50", "nh_nl_net", "thrust_active", "target_exposure")
    failure_conditions = "Structural megacap-led index melt-ups; missing constituent coverage."
    capacity_notes = "Scales liquid Nifty/index proxy; negligible impact."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S08Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del optional_data, position_mode
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        u_mask = pivot_universe_mask(bars, piv.index, piv.columns)
        rets = piv.pct_change(fill_method=None).where(u_mask)

        sma20 = piv.rolling(params.sma_fast, min_periods=max(5, params.sma_fast // 2)).mean()
        sma50 = piv.rolling(params.sma_mid, min_periods=max(10, params.sma_mid // 2)).mean()
        sma200 = piv.rolling(params.sma_slow, min_periods=min(40, params.sma_slow)).mean()

        piv_u = piv.where(u_mask)
        sma20_u = sma20.where(u_mask)
        sma50_u = sma50.where(u_mask)
        sma200_u = sma200.where(u_mask)

        adv_ratio = (rets > 0).sum(axis=1) / piv_u.notna().sum(axis=1).replace(0, np.nan)
        adv_ema = adv_ratio.ewm(span=10, adjust=False).mean()

        pct20 = (piv_u > sma20_u).sum(axis=1) / sma20_u.notna().sum(axis=1).replace(0, np.nan)
        pct50 = (piv_u > sma50_u).sum(axis=1) / sma50_u.notna().sum(axis=1).replace(0, np.nan)
        pct200 = (piv_u > sma200_u).sum(axis=1) / sma200_u.notna().sum(axis=1).replace(0, np.nan)

        win_hl = min(params.high_low_window, max(20, len(piv) // 2))
        roll_hi = piv.shift(1).rolling(win_hl, min_periods=min(20, win_hl)).max()
        roll_lo = piv.shift(1).rolling(win_hl, min_periods=min(20, win_hl)).min()
        n_syms = piv_u.notna().sum(axis=1).replace(0, np.nan)
        nh_nl = (((piv_u > roll_hi).sum(axis=1) - (piv_u < roll_lo).sum(axis=1)) / n_syms)

        dates = piv.index.to_list()
        rows: list[dict[str, Any]] = []
        last_oversold_idx = -999
        thrust_hold_until = -1

        for t in range(len(dates)):
            ae = float(adv_ema.iloc[t]) if pd.notna(adv_ema.iloc[t]) else np.nan
            p20 = float(pct20.iloc[t]) if pd.notna(pct20.iloc[t]) else np.nan
            p50 = float(pct50.iloc[t]) if pd.notna(pct50.iloc[t]) else np.nan
            p200 = float(pct200.iloc[t]) if pd.notna(pct200.iloc[t]) else p50
            nhl = float(nh_nl.iloc[t]) if pd.notna(nh_nl.iloc[t]) else 0.0

            if not np.isfinite(p50):
                rows.append({
                    "timestamp": dates[t],
                    "adv_pct": clean_optional_float(adv_ratio.iloc[t]),
                    "pct_above_sma50": None,
                    "nh_nl_net": None,
                    "thrust_active": False,
                    "target_exposure": np.nan,
                    "reason": "warmup_breadth",
                })
                continue

            if np.isfinite(ae):
                if ae < params.thrust_low:
                    last_oversold_idx = t
                elif ae > params.thrust_high and (t - last_oversold_idx) <= params.thrust_window:
                    thrust_hold_until = t + 20

            thrust_active = t <= thrust_hold_until
            comp = 0.45 * p50 + 0.25 * (p20 if np.isfinite(p20) else p50) + 0.20 * (p200 if np.isfinite(p200) else p50) + 0.10 * np.clip(0.5 + nhl, 0.0, 1.0)
            if thrust_active:
                comp = max(comp, 0.90)
            exp_val = float(params.min_exposure + (params.max_exposure - params.min_exposure) * np.clip(comp, 0.0, 1.0))
            rows.append({
                "timestamp": dates[t],
                "adv_pct": clean_optional_float(adv_ratio.iloc[t]),
                "pct_above_sma50": clean_optional_float(p50),
                "nh_nl_net": clean_optional_float(nhl),
                "thrust_active": thrust_active,
                "target_exposure": exp_val,
                "reason": "breadth_thrust" if thrust_active else ("strong_breadth" if p50 >= 0.6 else "weak_breadth"),
            })

        diag_df = pd.DataFrame(rows)
        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].merge(diag_df, on="timestamp", how="left")
        out["raw_score"] = out["target_exposure"]
        out["eligible"] = out["target_exposure"].notna()
        out["reason_codes"] = [[str(r)] for r in out["reason"].tolist()]
        return out, {
            "series": [{**r, "timestamp": str(r["timestamp"])} for r in rows],
        }
