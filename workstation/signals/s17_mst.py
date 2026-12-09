"""S17 — Macro Sensitivity Tilt (MST)."""
from __future__ import annotations

from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field
from sklearn.linear_model import Ridge

from .base import StrategyPlugin, extract_sector_map


class S17Parameters(BaseModel):
    reg_window: int = Field(60, ge=20, le=252)
    mom_window: int = Field(15, ge=5, le=60)
    ridge_alpha: float = Field(5.0, ge=0.01, le=100.0)


class S17MacroSensitivityTilt(StrategyPlugin):
    strategy_id = "S17"
    name = "Macro Sensitivity Tilt"
    version = "1.0.0"
    params_schema = S17Parameters
    search_space: ClassVar[dict[str, Any]] = {"reg_window": [45, 60, 120], "mom_window": [10, 20]}
    hypothesis = "Sector excess returns respond persistently to macro regime momentum (USDINR, Brent, yields, DXY, gold) according to rolling empirical macro betas."
    economic_rationale = "Input-cost and FX revenue channels induce stable directional exposures across IT/Pharma (USDINR), OMCs/Paints/Airlines (Brent), and Financials/Realty (yields)."
    formulas = "Macro shock: diff for yields, log_ret for prices (aligned on available_at); Sector_r ~ Ridge(macro); tilt = sum(beta_{sec,m} * mom_m)."
    required_datasets = ("ohlcv", "macro", "multi_symbol")
    optional_datasets = ("sector_map",)
    warmup_bars = 65
    holding_horizon = "5d-20d macro sector tilt"
    execution_timing = "Macro observations filtered strictly by available_at <= bar decision time before scoring next open."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("sector_macro_forecast", "macro_betas", "condition_number")
    failure_conditions = "Yield differences mistakenly treated as price returns (prevented explicitly); sudden timezone-leakage macro surprises."
    capacity_notes = "Rotates liquid sector exposures."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S17Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        raw_macro = opt.get("macro")
        m_df = pd.DataFrame(raw_macro) if not isinstance(raw_macro, pd.DataFrame) else raw_macro.copy()
        ts_m = pd.to_datetime(m_df["timestamp"], errors="raise")
        m_df["timestamp"] = ts_m.dt.tz_localize("Asia/Kolkata") if ts_m.dt.tz is None else ts_m.dt.tz_convert("Asia/Kolkata")
        if "available_at" in m_df.columns:
            av = pd.to_datetime(m_df["available_at"], errors="raise")
            m_df["available_at"] = av.dt.tz_localize("Asia/Kolkata") if av.dt.tz is None else av.dt.tz_convert("Asia/Kolkata")
        else:
            m_df["available_at"] = m_df["timestamp"]
        m_df = m_df.sort_values("timestamp").reset_index(drop=True)

        value_cols = [c for c in m_df.columns if c not in ("timestamp", "available_at")]
        if not value_cols:
            raise ValueError("Macro dataset requires at least one macro factor series")

        # Treat yield columns via first differences (never log returns!), prices via log returns
        shocks = pd.DataFrame(index=m_df.index)
        for col in value_cols:
            s_val = m_df[col].astype(float)
            if "YIELD" in col.upper() or "10Y" in col.upper() or "RATE" in col.upper():
                shocks[col] = s_val.diff()
            else:
                shocks[col] = np.log(s_val.clip(lower=1e-6) / s_val.shift(1).clip(lower=1e-6))
        shocks["timestamp"] = m_df["timestamp"]
        shocks["available_at"] = m_df["available_at"]

        smap = extract_sector_map(bars, opt)
        b = bars.copy()
        b["sector"] = b["symbol"].map(smap)
        piv = b.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        rets = piv.pct_change(fill_method=None)
        mkt_r = rets.mean(axis=1)
        sectors = sorted(set(b["sector"]))
        sec_excess = {
            sec: (rets[[c for c in piv.columns if smap.get(c) == sec]].mean(axis=1) - mkt_r)
            for sec in sectors
        }

        dates = piv.index.to_list()
        n = len(dates)
        # Strict causal merge-as-of on available_at <= bar close 15:30 IST
        close_cuts = pd.DataFrame({
            "bar_dt": dates,
            "decision_ts": [
                pd.Timestamp(d).tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
                for d in dates
            ],
        })
        aligned_shocks = pd.merge_asof(
            close_cuts.sort_values("decision_ts"),
            shocks.sort_values("available_at"),
            left_on="decision_ts",
            right_on="available_at",
            direction="backward",
        ).set_index("bar_dt")

        X_all = aligned_shocks[value_cols].to_numpy(dtype=float)
        reg_w = min(params.reg_window, max(20, n // 2))
        sec_scores: dict[tuple[Any, str], tuple[float, list[str]]] = {}
        last_betas: dict[str, dict[str, float]] = {}

        for sec in sectors:
            y_all = sec_excess[sec].to_numpy(dtype=float)
            for t, dt in enumerate(dates):
                if t < reg_w:
                    sec_scores[(dt, sec)] = (np.nan, ["warmup_mst"])
                    continue
                X_tr = X_all[t + 1 - reg_w : t + 1]
                y_tr = y_all[t + 1 - reg_w : t + 1]
                ok = np.all(np.isfinite(X_tr), axis=1) & np.isfinite(y_tr)
                if ok.sum() < 15:
                    sec_scores[(dt, sec)] = (0.0, ["insufficient_macro_overlap"])
                    continue
                X_clean, y_clean = X_tr[ok], y_tr[ok]
                sd = np.std(X_clean, axis=0, ddof=1)
                sd = np.where(sd > 1e-12, sd, 1.0)
                X_std = (X_clean - np.mean(X_clean, axis=0)) / sd
                mod = Ridge(alpha=params.ridge_alpha)
                mod.fit(X_std, y_clean)

                # Available macro shock momentum over trailing mom_window
                mom_slice = X_all[max(0, t + 1 - params.mom_window) : t + 1]
                cur_mom = np.nanmean(mom_slice, axis=0)
                mom_z = np.nan_to_num((cur_mom - np.mean(X_clean, axis=0)) / sd, nan=0.0)
                forecast = float(np.dot(mod.coef_, mom_z) * 100.0)
                if position_mode == "LONG_ONLY":
                    forecast = max(0.0, forecast)
                sec_scores[(dt, sec)] = (forecast, [f"macro_tilt:{forecast:.3f}"])
                if t == n - 1:
                    last_betas[sec] = {col: round(float(c), 4) for col, c in zip(value_cols, mod.coef_)}

        out = b[["timestamp", "symbol", "instrument_id", "available_at", "sector"]].copy()
        sc_list, r_list = [], []
        for dt_v, sec_v in zip(out["timestamp"].tolist(), out["sector"].tolist()):
            sc, rsn = sec_scores.get((dt_v, sec_v), (np.nan, ["missing"]))
            sc_list.append(sc)
            r_list.append(rsn)
        out["raw_score"] = sc_list
        out["eligible"] = [pd.notna(x) for x in sc_list]
        out["reason_codes"] = r_list
        return out, {"macro_factors": value_cols, "latest_sector_betas": last_betas}
