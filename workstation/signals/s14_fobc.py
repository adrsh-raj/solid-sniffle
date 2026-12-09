"""S14 — Futures OI Buildup Classifier (FOBC)."""
from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin


class S14Parameters(BaseModel):
    vol_window: int = Field(20, ge=5, le=90)
    oi_z_weight: float = Field(0.5, ge=0.0, le=2.0)
    basis_weight: float = Field(0.25, ge=0.0, le=2.0)


class S14FuturesOIBuildup(StrategyPlugin):
    strategy_id = "S14"
    name = "Futures OI Buildup Classifier"
    version = "1.0.0"
    params_schema = S14Parameters
    search_space: ClassVar[dict[str, Any]] = {"oi_z_weight": [0.25, 0.5, 1.0]}
    hypothesis = "Price-OI buildup quadrants paired with futures-spot basis distinguish conviction institutional buildup from weak short covering."
    economic_rationale = "Rising price + rising OI confirms fresh long positioning; rising price + falling OI signals transient short covering."
    formulas = "Quadrant: (+dP,+dOI)=+1 LB, (-dP,+dOI)=-1 SB, (+dP,-dOI)=+0.5 SC, (-dP,-dOI)=-0.5 LU; scaled by |dP|/vol + basis tilt."
    required_datasets = ("ohlcv", "open_interest")
    optional_datasets = ("spot_close", "fno_chain")
    warmup_bars = 25
    holding_horizon = "1d-5d futures swing"
    execution_timing = "Computed from daily close & settlement OI at close t; executed in futures at open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("buildup_quadrant", "oi_change_pct", "basis_bps")
    failure_conditions = "Contract expiry rollovers causing OI drops without directional exits; missing OI blocks run."
    capacity_notes = "Subject to F&O lot sizes and expiry roll slippage."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S14Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        spot_map = opt.get("spot_close") or {}
        piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        piv_oi = bars.pivot_table(index="timestamp", columns="symbol", values="oi").sort_index()
        dates = piv_c.index.to_list()
        syms = sorted(piv_c.columns.tolist())

        scores: dict[tuple[Any, str], float] = {}
        reasons: dict[tuple[Any, str], list[str]] = {}
        quad_counts = {"LONG_BUILDUP": 0, "SHORT_BUILDUP": 0, "SHORT_COVERING": 0, "LONG_UNWINDING": 0}

        for s in syms:
            c = piv_c[s].astype(float)
            oi = piv_oi[s].astype(float)
            rets = c.pct_change(fill_method=None)
            oi_chg = oi.pct_change(fill_method=None)
            vol = rets.rolling(params.vol_window, min_periods=max(5, params.vol_window // 2)).std(ddof=1).clip(lower=1e-4)
            spot_s = spot_map.get(s)

            for t, dt in enumerate(dates):
                if t < params.vol_window or pd.isna(rets.iloc[t]) or pd.isna(oi_chg.iloc[t]) or pd.isna(vol.iloc[t]):
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_fobc"]
                    continue
                dp = float(rets.iloc[t])
                doi = float(oi_chg.iloc[t])
                if dp >= 0 and doi >= 0:
                    quad, base_dir = "LONG_BUILDUP", 1.0
                elif dp < 0 and doi >= 0:
                    quad, base_dir = "SHORT_BUILDUP", -1.0
                elif dp >= 0 and doi < 0:
                    quad, base_dir = "SHORT_COVERING", 0.5
                else:
                    quad, base_dir = "LONG_UNWINDING", -0.5
                quad_counts[quad] += 1

                mag = min(abs(dp) / float(vol.iloc[t]), 3.0)
                oi_boost = 1.0 + params.oi_z_weight * min(abs(doi) * 5.0, 2.0)
                basis_tilt = 0.0
                if isinstance(spot_s, pd.Series) and dt in spot_s.index and float(spot_s.loc[dt]) > 0:
                    basis = (float(c.iloc[t]) / float(spot_s.loc[dt])) - 1.0
                    basis_tilt = params.basis_weight * float(np.clip(basis * 100.0, -1.0, 1.0))

                raw = float(base_dir * mag * oi_boost + basis_tilt)
                if position_mode == "LONG_ONLY":
                    raw = max(0.0, raw)
                scores[(dt, s)] = raw
                reasons[(dt, s)] = [quad, f"dOI:{doi * 100:.1f}%"]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {"quadrant_counts": quad_counts}
