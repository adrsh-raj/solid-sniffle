"""S11 — Liquidity-Shock Reversal (LSR)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map


class S11Parameters(BaseModel):
    vol_window: int = Field(20, ge=5, le=90)
    vol_z_thresh: float = Field(2.0, ge=0.5, le=6.0)
    ret_z_thresh: float = Field(1.5, ge=0.5, le=5.0)
    min_adv: float = Field(1000.0, ge=0.0, le=1e10)
    min_delivery_pct: float = Field(30.0, ge=0.0, le=100.0)


class S11LiquidityShockReversal(StrategyPlugin):
    strategy_id = "S11"
    name = "Liquidity-Shock Reversal"
    version = "1.0.0"
    params_schema = S11Parameters
    search_space: ClassVar[dict[str, Any]] = {"vol_z_thresh": [1.5, 2.0, 3.0], "ret_z_thresh": [1.0, 1.5, 2.0]}
    hypothesis = "Extreme volume spikes accompanied by idiosyncratic price moves unconfirmed by sector peers mark temporary liquidity exhaustion that mean-reverts over 1–5 sessions."
    economic_rationale = "Uninformed flow shocks or passive index/basket executions push prices away from fair value without sector fundamental changes."
    formulas = "vol_z = (vol_t - median_vol)/MAD_vol; resid_r = r_i - r_sec; score = -resid_r/sigma_resid when vol_z >= thresh & |resid_z| >= thresh."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("delivery_pct", "events", "sector_map", "has_futures_chain")
    warmup_bars = 25
    holding_horizon = "1d-5d reversal"
    execution_timing = "Shock & volume anomaly verified at close t; reversal entered at open t+1."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    short_leg_policy_applies = True
    output_type = "target"
    explainability_fields = ("vol_mad_z", "residual_ret_z", "variant_features")
    failure_conditions = "Genuine company news/earnings announcements (blocked if events calendar supplied); illiquid stocks."
    capacity_notes = "Requires trailing ADV filter; partial fill constraints apply."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S11Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del position_mode
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        has_delivery = "delivery_pct" in bars.columns and bool(bars["delivery_pct"].notna().any())

        known_events: set[tuple[str, Any]] = set()
        ev_df = opt.get("events")
        if isinstance(ev_df, pd.DataFrame) and not ev_df.empty and {"symbol", "date"}.issubset(ev_df.columns):
            for sym_e, d_e in zip(ev_df["symbol"].astype(str), pd.to_datetime(ev_df["date"]).dt.date):
                known_events.add((sym_e, d_e))

        piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        piv_v = bars.pivot_table(index="timestamp", columns="symbol", values="volume").sort_index()
        piv_del = (
            bars.pivot_table(index="timestamp", columns="symbol", values="delivery_pct").sort_index()
            if has_delivery
            else None
        )
        rets = piv_c.pct_change(fill_method=None)
        mkt_r = rets.mean(axis=1)
        dates = piv_c.index.to_list()
        n = len(dates)
        syms = sorted(piv_c.columns.tolist())

        # Sector LOO average return
        sec_r = pd.DataFrame(index=piv_c.index, columns=syms, dtype=float)
        for s in syms:
            peers = [p for p in syms if p != s and smap.get(p) == smap.get(s)]
            sec_r[s] = rets[peers].mean(axis=1) if peers else mkt_r

        resid = rets - sec_r
        scores: dict[tuple[Any, str], float] = {}
        reasons: dict[tuple[Any, str], list[str]] = {}
        triggers = 0

        for s in syms:
            r_arr = resid[s].to_numpy(dtype=float)
            v_arr = piv_v[s].to_numpy(dtype=float)
            for t in range(n):
                dt = dates[t]
                if t < params.vol_window:
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_lsr"]
                    continue
                if (s, pd.Timestamp(dt).date()) in known_events:
                    scores[(dt, s)] = 0.0
                    reasons[(dt, s)] = ["excluded_known_event_window"]
                    continue

                v_win = v_arr[t - params.vol_window : t]  # strictly trailing volume prior to t
                adv = float(np.mean(v_win[np.isfinite(v_win)])) if np.isfinite(v_win).any() else 0.0
                if adv < params.min_adv:
                    scores[(dt, s)] = 0.0
                    reasons[(dt, s)] = ["below_min_adv"]
                    continue

                med_v = float(np.median(v_win))
                mad_v = float(np.median(np.abs(v_win - med_v))) * 1.4826
                if mad_v <= 1e-9:
                    mad_v = max(float(np.std(v_win, ddof=1)), 1.0)
                vol_z = (v_arr[t] - med_v) / mad_v

                r_win = r_arr[t - params.vol_window : t]
                r_ok = r_win[np.isfinite(r_win)]
                sig_r = float(np.std(r_ok, ddof=1)) if len(r_ok) >= 5 else 0.0
                r_z = (r_arr[t] / sig_r) if (sig_r > 1e-12 and math.isfinite(r_arr[t])) else 0.0

                if has_delivery and piv_del is not None:
                    d_val = piv_del[s].iloc[t]
                    if pd.notna(d_val) and float(d_val) < params.min_delivery_pct:
                        scores[(dt, s)] = 0.0
                        reasons[(dt, s)] = [f"low_delivery_pct:{float(d_val):.1f}"]
                        continue

                if vol_z >= params.vol_z_thresh and abs(r_z) >= params.ret_z_thresh:
                    triggers += 1
                    scores[(dt, s)] = float(-r_z)
                    reasons[(dt, s)] = [
                        f"vol_z:{vol_z:.2f}",
                        f"resid_z:{r_z:.2f}",
                        "full" if has_delivery else "reduced_feature_without_delivery_pct",
                    ]
                else:
                    scores[(dt, s)] = 0.0
                    reasons[(dt, s)] = ["no_liquidity_shock"]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {
            "has_delivery_pct": has_delivery,
            "variant_name": "full_delivery_filtered" if has_delivery else "reduced_feature_without_delivery_pct",
            "liquidity_shock_triggers": triggers,
        }
