"""S12 — Overnight vs Intraday Decomposition (OVID)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, is_intraday_panel


class S12Parameters(BaseModel):
    train_window: int = Field(60, ge=20, le=252)
    min_corr_abs: float = Field(0.05, ge=0.0, le=0.90)


class S12OvernightIntradayDecomp(StrategyPlugin):
    strategy_id = "S12"
    name = "Overnight vs Intraday Decomposition"
    version = "1.0.0"
    params_schema = S12Parameters
    search_space: ClassVar[dict[str, Any]] = {"train_window": [30, 60, 120], "min_corr_abs": [0.05, 0.15]}
    hypothesis = "Overnight gap returns and intraday session returns reflect distinct clienteles and exhibit opposite persistence signatures."
    economic_rationale = "Overnight absorbs macro/ADR/news announcements (often momentum); intraday absorbs domestic liquidity mean-reversion."
    formulas = "r_on[t] = log(O_t / C_{t-1}); r_id[t] = log(C_t / O_t); r_cc == r_on + r_id; rolling AR(1) weights persistent leg."
    required_datasets = ("ohlcv",)
    warmup_bars = 25
    holding_horizon = "1d component persistence"
    execution_timing = "Overnight leg must decide before close t (to open t+1); intraday leg requires executable open/intraday bar."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    output_type = "target"
    explainability_fields = ("overnight_slope", "intraday_slope", "component_identity_error")
    failure_conditions = "Daily-only bars cannot trade same-day open-to-close from same-day open observation."
    capacity_notes = "Higher turnover (daily horizon) limits net Sharpe under high brokerage/STT."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S12Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del optional_data, position_mode
        piv_o = bars.pivot_table(index="timestamp", columns="symbol", values="open").sort_index()
        piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        r_on = np.log(piv_o / piv_c.shift(1))
        r_id = np.log(piv_c / piv_o)
        r_cc = np.log(piv_c / piv_c.shift(1))
        max_recon_err = float((r_on + r_id - r_cc).abs().max().max())

        dates = piv_c.index.to_list()
        n = len(dates)
        syms = sorted(piv_c.columns.tolist())
        scores: dict[tuple[Any, str], float] = {}
        reasons: dict[tuple[Any, str], list[str]] = {}
        train_w = min(params.train_window, max(20, n // 2))
        intraday_ok = is_intraday_panel(bars)

        for s in syms:
            on_arr = r_on[s].to_numpy(dtype=float)
            id_arr = r_id[s].to_numpy(dtype=float)
            for t in range(n):
                dt = dates[t]
                if t < train_w:
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_ovid"]
                    continue
                w_on = on_arr[t - train_w : t]
                w_id = id_arr[t - train_w : t]
                # Predict next overnight/intraday from matured current lags strictly inside training window [t-train_w .. t]
                x_on, y_on = w_on[:-1], w_on[1:]
                ok_on = np.isfinite(x_on) & np.isfinite(y_on)
                rho_on = float(np.corrcoef(x_on[ok_on], y_on[ok_on])[0, 1]) if ok_on.sum() >= 10 and np.std(x_on[ok_on]) > 1e-12 and np.std(y_on[ok_on]) > 1e-12 else 0.0

                x_id, y_id = w_id[:-1], w_id[1:]
                ok_id = np.isfinite(x_id) & np.isfinite(y_id)
                rho_id = float(np.corrcoef(x_id[ok_id], y_id[ok_id])[0, 1]) if ok_id.sum() >= 10 and np.std(x_id[ok_id]) > 1e-12 and np.std(y_id[ok_id]) > 1e-12 else 0.0

                # Predict from component available BEFORE next execution: at bar t close both on_arr[t] and id_arr[t] are known!
                sig_on = (np.std(w_on[np.isfinite(w_on)], ddof=1) or 1e-4)
                sig_id = (np.std(w_id[np.isfinite(w_id)], ddof=1) or 1e-4)
                pred_on = (rho_on * (on_arr[t] / max(sig_on, 1e-6))) if abs(rho_on) >= params.min_corr_abs and math.isfinite(on_arr[t]) else 0.0
                pred_id = (rho_id * (id_arr[t] / max(sig_id, 1e-6))) if abs(rho_id) >= params.min_corr_abs and math.isfinite(id_arr[t]) else 0.0
                scores[(dt, s)] = float(pred_on + pred_id)
                reasons[(dt, s)] = [
                    f"rho_on:{rho_on:.2f}",
                    f"rho_id:{rho_id:.2f}",
                    "executable" if intraday_ok else "daily_research_clock",
                ]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {
            "component_identity_max_error": max_recon_err if math.isfinite(max_recon_err) else 0.0,
            "daily_research_only_intraday_clock": not intraday_ok,
        }
