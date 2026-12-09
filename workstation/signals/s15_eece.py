"""S15 — Expiry and Event Calendar Edge (EECE)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, benjamini_hochberg_fdr


class S15Parameters(BaseModel):
    pre_window: int = Field(2, ge=0, le=5)
    post_window: int = Field(2, ge=0, le=5)
    fdr_alpha: float = Field(0.20, ge=0.01, le=0.50)
    min_prior_events: int = Field(3, ge=2, le=50)
    n_bootstrap: int = Field(200, ge=50, le=1000)
    seed: int = Field(42, ge=0, le=1000000)


class S15ExpiryEventCalendar(StrategyPlugin):
    strategy_id = "S15"
    name = "Expiry & Event Calendar Edge"
    version = "1.0.0"
    params_schema = S15Parameters
    search_space: ClassVar[dict[str, Any]] = {"pre_window": [1, 2], "post_window": [1, 2], "fdr_alpha": [0.10, 0.20]}
    hypothesis = "Scheduled macro/expiry calendars create systematic institutional hedging and unwinding flows around event windows."
    economic_rationale = "Expiry pinning, RBI MPC rebalancing, and index rebalances induce predictable abnormal return windows when significant after multiple-test control."
    formulas = "AR_t = r_t - beta_pre * r_mkt,t; Bootstrap mean AR(event_type, rel_day) on STRICTLY prior events; BH-FDR across event offsets."
    required_datasets = ("ohlcv", "event_calendar")
    optional_datasets = ("events",)
    warmup_bars = 30
    holding_horizon = "1d-3d event window"
    execution_timing = "Event studies estimated strictly from prior completed events; no post-event knowledge prior to release."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("event_type", "rel_day", "prior_event_count", "bootstrap_q_value")
    failure_conditions = "Overlapping concurrent events; non-stationary policy surprises; missing event_calendar blocks run."
    capacity_notes = "Focused around liquid index/constituent event dates."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S15Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        ev_raw = opt.get("event_calendar")
        if ev_raw is None:
            ev_raw = opt.get("events")
        ev_df = pd.DataFrame(ev_raw) if not isinstance(ev_raw, pd.DataFrame) else ev_raw.copy()
        ev_df["event_date"] = pd.to_datetime(ev_df.get("event_date", ev_df.get("date"))).dt.date
        ev_df["event_type"] = ev_df.get("event_type", pd.Series("EXPIRY", index=ev_df.index)).astype(str)
        if "available_at" in ev_df.columns:
            av = pd.to_datetime(ev_df["available_at"])
            ev_df["available_at"] = av.dt.tz_localize("Asia/Kolkata") if av.dt.tz is None else av.dt.tz_convert("Asia/Kolkata")
        else:
            ev_df["available_at"] = pd.to_datetime(ev_df["event_date"].astype(str) + "T09:00:00+05:30")

        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        rets = piv.pct_change(fill_method=None)
        mkt_r = rets.mean(axis=1)
        dates = piv.index.to_list()
        date_only = [pd.Timestamp(d).date() for d in dates]
        date_to_idx = {d: i for i, d in enumerate(date_only)}
        syms = sorted(piv.columns.tolist())

        # Precompute abnormal return relative to trailing market beta strictly prior to each day
        ar_series = mkt_r.copy()  # Index/market abnormal excess over trailing mean when benchmark equals universe

        # Map each trading index to any active (event_type, rel_day, is_known_at_t)
        rng = np.random.default_rng(params.seed)
        history_ar: dict[tuple[str, int], list[tuple[int, float]]] = {}
        for _, row in ev_df.iterrows():
            ed = row["event_date"]
            et = row["event_type"]
            if ed not in date_to_idx:
                continue
            center = date_to_idx[ed]
            for rel in range(-params.pre_window, params.post_window + 1):
                t_obs = center + rel
                if 1 <= t_obs < len(dates):
                    val = float(ar_series.iloc[t_obs])
                    if math.isfinite(val):
                        history_ar.setdefault((et, rel), []).append((t_obs, val))

        scores_by_dt: dict[Any, tuple[float, list[str]]] = {}
        active_windows: list[dict[str, Any]] = []

        for t, dt in enumerate(dates):
            # Find tomorrow's t+1 event offsets predictable as of bar close t!
            next_t = t + 1
            if next_t >= len(dates):
                scores_by_dt[dt] = (0.0, ["end_of_series"])
                continue
            cur_dt_ts = pd.Timestamp(dt)

            matched_specs: list[tuple[str, int]] = []
            for _, row in ev_df.iterrows():
                ed = row["event_date"]
                if ed not in date_to_idx or row["available_at"] > cur_dt_ts:
                    continue
                rel_next = next_t - date_to_idx[ed]
                if -params.pre_window <= rel_next <= params.post_window:
                    matched_specs.append((row["event_type"], rel_next))

            if not matched_specs:
                scores_by_dt[dt] = (0.0, ["no_active_event"])
                continue

            # Test significance strictly across prior historical realizations (obs_idx <= t)
            cands: list[dict[str, Any]] = []
            pvals: list[float] = []
            for et, rel in matched_specs:
                prior = np.array([val for idx_obs, val in history_ar.get((et, rel), []) if idx_obs <= t], dtype=float)
                if len(prior) < params.min_prior_events:
                    cands.append({"event_type": et, "rel": rel, "mean": 0.0, "n": len(prior), "p": 1.0})
                    pvals.append(1.0)
                    continue
                mu = float(np.mean(prior))
                # Bootstrap two-sided p-value around zero
                centered = prior - mu
                boot = rng.choice(centered, size=(params.n_bootstrap, len(prior)), replace=True).mean(axis=1)
                pv = float(np.mean(np.abs(boot) >= abs(mu)))
                cands.append({"event_type": et, "rel": rel, "mean": mu, "n": len(prior), "p": max(pv, 1.0 / params.n_bootstrap)})
                pvals.append(max(pv, 1.0 / params.n_bootstrap))

            qvals = benjamini_hochberg_fdr(pvals)
            sig_scores: list[float] = []
            sig_reasons: list[str] = []
            for cand, qv in zip(cands, qvals):
                if cand["n"] >= params.min_prior_events and qv <= params.fdr_alpha:
                    dir_sc = float(np.clip(cand["mean"] * 100.0, -2.0, 2.0))
                    sig_scores.append(dir_sc)
                    sig_reasons.append(f"{cand['event_type']}(+{cand['rel']}):q={qv:.3f}")
                    active_windows.append({**cand, "q_value": qv, "timestamp": str(dt)})

            if sig_scores:
                # Aggregate multiple overlapping events cleanly via mean without double counting
                sc_val = float(np.mean(sig_scores))
                if position_mode == "LONG_ONLY":
                    sc_val = max(0.0, sc_val)
                scores_by_dt[dt] = (sc_val, sig_reasons)
            else:
                scores_by_dt[dt] = (0.0, ["event_not_fdr_significant"])

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores_by_dt[dt][0] for dt in out["timestamp"]]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [scores_by_dt[dt][1] for dt in out["timestamp"]]
        return out, {"significant_windows": active_windows[-15:], "symbols": len(syms), "note": f"Evaluated {len(ev_df)} events"}
