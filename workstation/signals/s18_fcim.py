"""S18 — Flow Conditioned Index Model (FCIM)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import statsmodels.api as sm
from pydantic import BaseModel, Field

from .base import StrategyPlugin


class S18Parameters(BaseModel):
    flow_window: int = Field(5, ge=1, le=30)
    norm_window: int = Field(30, ge=10, le=252)
    mom_window: int = Field(10, ge=3, le=60)
    min_train_obs: int = Field(25, ge=10, le=252)


class S18FlowConditionedIndex(StrategyPlugin):
    strategy_id = "S18"
    name = "Flow Conditioned Index Model"
    version = "1.0.0"
    params_schema = S18Parameters
    search_space: ClassVar[dict[str, Any]] = {"flow_window": [3, 5, 10], "mom_window": [5, 10, 20]}
    hypothesis = "Persistent FII/DII institutional net flow impulses shift market momentum vs exhaustion probability when published before decision execution."
    economic_rationale = "Foreign institutional allocations execute across multi-day tranches; EOD provisional flow data published after close can only inform next session execution."
    formulas = "flow_z = sum_w(FII + DII) / scale_trailing; Model: r_{t+1} ~ flow_z_t + mom_t + flow_z_t * mom_t fitted on training prefix."
    required_datasets = ("ohlcv", "fii_dii")
    warmup_bars = 35
    holding_horizon = "3d-10d index flow"
    execution_timing = "Strict available_at <= bar decision_ts gating; end-of-day FII/DII release cannot predict same-day earlier close."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "overlay"
    explainability_fields = ("flow_z", "index_momentum", "conditional_forecast")
    failure_conditions = "Missing FII/DII dataset blocks run; retail/domestic shock absorption shifts beta."
    capacity_notes = "Applied to Nifty index futures/ETF; high capacity."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S18Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        raw_fd = opt.get("fii_dii")
        fd = pd.DataFrame(raw_fd) if not isinstance(raw_fd, pd.DataFrame) else raw_fd.copy()
        if "fii_net_cr" not in fd.columns:
            raise ValueError("fii_dii dataset requires fii_net_cr and available_at")
        ts_fd = pd.to_datetime(fd.get("date", fd.get("timestamp")), errors="raise")
        fd["flow_date"] = ts_fd.dt.tz_localize("Asia/Kolkata") if ts_fd.dt.tz is None else ts_fd.dt.tz_convert("Asia/Kolkata")
        if "available_at" in fd.columns:
            av = pd.to_datetime(fd["available_at"], errors="raise")
            fd["available_at"] = av.dt.tz_localize("Asia/Kolkata") if av.dt.tz is None else av.dt.tz_convert("Asia/Kolkata")
        else:
            # FII/DII flows publish post-close ~18:00 IST by default unless earlier timestamp supplied
            fd["available_at"] = fd["flow_date"].apply(lambda x: x.replace(hour=18, minute=0, second=0))
        dii = fd["dii_net_cr"].astype(float) if "dii_net_cr" in fd.columns else 0.0
        fd["net_flow"] = fd["fii_net_cr"].astype(float) + 0.5 * dii
        fd = fd.sort_values("available_at").reset_index(drop=True)

        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        mkt_c = piv.mean(axis=1)
        mkt_r = mkt_c.pct_change(fill_method=None)
        mkt_mom = mkt_c.pct_change(params.mom_window, fill_method=None)
        dates = piv.index.to_list()

        # Match ONLY flows strictly published at or before each decision close (15:30 IST)!
        cuts = pd.DataFrame({
            "bar_dt": dates,
            "decision_ts": [pd.Timestamp(d).tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0) for d in dates],
        })
        aligned = pd.merge_asof(
            cuts.sort_values("decision_ts"),
            fd[["available_at", "net_flow"]].sort_values("available_at"),
            left_on="decision_ts",
            right_on="available_at",
            direction="backward",
        ).set_index("bar_dt")

        # Causal rolling flow persistence and robust scaling
        flow_raw = aligned["net_flow"].astype(float)
        # Note: consecutive identical matched flow means no new release today — count distinct releases or rolling flow
        flow_sum = flow_raw.rolling(params.flow_window, min_periods=1).mean()
        flow_scale = flow_sum.rolling(params.norm_window, min_periods=5).std(ddof=1).shift(1).clip(lower=1e-4)
        flow_z = (flow_sum - flow_sum.rolling(params.norm_window, min_periods=5).mean().shift(1)) / flow_scale

        y_next = mkt_r.shift(-1)
        scores_by_dt: dict[Any, tuple[float, list[str]]] = {}
        preds_logged = 0

        for t, dt in enumerate(dates):
            fz = float(flow_z.iloc[t]) if pd.notna(flow_z.iloc[t]) else np.nan
            mz = float(mkt_mom.iloc[t]) if pd.notna(mkt_mom.iloc[t]) else np.nan
            if not (math.isfinite(fz) and math.isfinite(mz)) or t < params.min_train_obs + 2:
                scores_by_dt[dt] = (np.nan, ["warmup_fcim"])
                continue

            # Fit conditional model strictly on matured pairs idx <= t - 2 (next-day return y_next[idx] is realized by close t!)
            tr_idx = slice(0, t - 1)
            f_tr = flow_z.iloc[tr_idx].to_numpy(dtype=float)
            m_tr = mkt_mom.iloc[tr_idx].to_numpy(dtype=float)
            y_tr = y_next.iloc[tr_idx].to_numpy(dtype=float)
            ok = np.isfinite(f_tr) & np.isfinite(m_tr) & np.isfinite(y_tr)
            if ok.sum() < params.min_train_obs:
                scores_by_dt[dt] = (0.0, ["insufficient_matured_flows"])
                continue
            X_tr = np.column_stack([np.ones(ok.sum()), f_tr[ok], m_tr[ok], f_tr[ok] * m_tr[ok]])
            beta, *_ = np.linalg.lstsq(X_tr, y_tr[ok], rcond=None)
            pred = float(np.dot([1.0, fz, mz, fz * mz], beta) * 100.0)
            if position_mode == "LONG_ONLY":
                pred = max(0.0, pred)
            scores_by_dt[dt] = (pred, [f"flow_z:{fz:.2f}", f"mom:{mz * 100:.1f}%"])
            preds_logged += 1

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores_by_dt[dt][0] for dt in out["timestamp"]]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [scores_by_dt[dt][1] for dt in out["timestamp"]]
        return out, {"predictions_generated": preds_logged, "uses_sm": bool(sm)}
