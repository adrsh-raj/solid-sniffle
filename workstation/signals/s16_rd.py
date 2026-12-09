"""S16 — Results Drift (post-earnings announcement drift with strict PIT timestamp gating)."""
from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map


class S16Parameters(BaseModel):
    hold_days: int = Field(10, ge=1, le=60)
    min_abs_sue: float = Field(0.5, ge=0.0, le=5.0)
    decay_weight: bool = True


class S16ResultsDrift(StrategyPlugin):
    strategy_id = "S16"
    name = "Results Drift (PEAD)"
    version = "1.0.0"
    params_schema = S16Parameters
    search_space: ClassVar[dict[str, Any]] = {"hold_days": [5, 10, 20], "min_abs_sue": [0.5, 1.0]}
    hypothesis = "Standardized earnings surprises drift in the surprise direction relative to sector peers over subsequent weeks."
    economic_rationale = "Analyst model updates, mutual fund mandate re-allocations, and underreaction to earnings news produce slow post-announcement drift."
    formulas = "SUE = (EPS_actual - EPS_consensus) / std_hist(surprises); gated on announcement_ts <= decision_time (bar close 15:30 IST); holds hold_days."
    required_datasets = ("ohlcv", "results_calendar")
    optional_datasets = ("sector_map",)
    warmup_bars = 5
    holding_horizon = "5d-20d post-earnings"
    execution_timing = "After-close announcements (>=15:30 IST) cannot trade same-day close and execute only after next completed session."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("sue_score", "announcement_ts", "days_since_release")
    failure_conditions = "Reversal when guidance disappoints despite headline EPS beat; missing consensus/timestamps blocks run."
    capacity_notes = "Post-earnings liquidity is typically elevated; still obeys ADV cap."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S16Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        raw_rc = opt.get("results_calendar")
        rc = pd.DataFrame(raw_rc) if not isinstance(raw_rc, pd.DataFrame) else raw_rc.copy()
        req = {"symbol", "announcement_ts", "eps_actual", "eps_consensus"}
        missing = req - set(rc.columns)
        if missing:
            raise ValueError(f"results_calendar missing required columns {sorted(missing)}")

        ann_ts = pd.to_datetime(rc["announcement_ts"], errors="raise")
        rc["announcement_ts"] = (
            ann_ts.dt.tz_localize("Asia/Kolkata") if ann_ts.dt.tz is None else ann_ts.dt.tz_convert("Asia/Kolkata")
        )
        rc["surprise"] = rc["eps_actual"].astype(float) - rc["eps_consensus"].astype(float)
        rc = rc.sort_values("announcement_ts").reset_index(drop=True)

        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        dates = piv.index.to_list()
        syms = sorted(piv.columns.tolist())

        # Market close decision cutoff at 15:30 IST per session
        decision_cutoffs = [
            pd.Timestamp(d).tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
            for d in dates
        ]

        scores: dict[tuple[Any, str], float] = {(dt, s): 0.0 for dt in dates for s in syms}
        reasons: dict[tuple[Any, str], list[str]] = {(dt, s): ["no_recent_earnings"] for dt in dates for s in syms}
        smap = extract_sector_map(bars, opt)
        processed_events: list[dict[str, Any]] = []

        # Strict chronological expansion of observed surprises -> MAD/std denominator uses ONLY prior releases!
        hist_surprises: list[float] = []
        event_ptr = 0
        # Keep active drift window per symbol
        active_by_sym: dict[str, tuple[float, int, str]] = {}

        for t, dt in enumerate(dates):
            cutoff = decision_cutoffs[t]
            while event_ptr < len(rc) and rc.loc[event_ptr, "announcement_ts"] <= cutoff:
                row = rc.loc[event_ptr]
                sym = str(row["symbol"])
                surp = float(row["surprise"])
                if len(hist_surprises) >= 3:
                    denom = max(float(np.std(hist_surprises, ddof=1)), 1e-4)
                else:
                    denom = max(abs(float(row["eps_consensus"])) * 0.1, 1.0)
                sue = surp / denom
                hist_surprises.append(surp)
                if abs(sue) >= params.min_abs_sue:
                    active_by_sym[sym] = (sue, t, row["announcement_ts"].isoformat())
                    processed_events.append({"symbol": sym, "sue": round(sue, 3), "eligible_bar": str(dt)})
                event_ptr += 1

            for s in syms:
                if s in active_by_sym:
                    sue, start_t, ann_iso = active_by_sym[s]
                    age = t - start_t
                    if 0 <= age < params.hold_days:
                        w = (1.0 - age / params.hold_days) if params.decay_weight else 1.0
                        sc = float(np.clip(sue * w, -3.0, 3.0))
                        if position_mode == "LONG_ONLY":
                            sc = max(0.0, sc)
                        scores[(dt, s)] = sc
                        reasons[(dt, s)] = [f"sue:{sue:.2f}", f"age:{age}d", f"ann:{ann_iso[:16]}"]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["sector"] = out["symbol"].map(smap)
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {"events_processed": processed_events}
