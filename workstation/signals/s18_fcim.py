"""S18 — Flow Conditioned Index Model (FCIM)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import statsmodels.api as sm
from pydantic import BaseModel, Field

from .base import StrategyPlugin, pivot_universe_mask, validate_fii_dii_cash_inputs


class S18Parameters(BaseModel):
    flow_window: int = Field(5, ge=1, le=30)
    norm_window: int = Field(30, ge=10, le=252)
    mom_window: int = Field(10, ge=3, le=60)
    min_train_obs: int = Field(25, ge=10, le=252)
    max_staleness_days: int = Field(7, ge=1, le=30)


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
        ok_fii, fii_reason, fd = validate_fii_dii_cash_inputs(
            bars,
            optional_data,
            min_obs=params.min_train_obs,
            max_staleness_days=params.max_staleness_days,
        )
        if not ok_fii or fd is None or fd.empty:
            raise ValueError(f"NEEDS DATA: {fii_reason}")

        dii_col = fd["dii_net_cr"].astype(float).fillna(0.0) if "dii_net_cr" in fd.columns else 0.0
        fd["net_flow"] = fd["fii_net_cr"].astype(float) + 0.5 * dii_col
        fd = fd.sort_values(["available_at", "flow_date"]).reset_index(drop=True)

        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        u_mask = pivot_universe_mask(bars, piv.index, piv.columns)
        mkt_c = piv.where(u_mask).mean(axis=1)
        mkt_r = mkt_c.pct_change(fill_method=None)
        mkt_mom = mkt_c.pct_change(params.mom_window, fill_method=None)
        dates = piv.index.to_list()

        # Align each flow release ONCE as-of decision close (15:30 IST) without repeating stale releases
        max_stale = pd.Timedelta(days=params.max_staleness_days)
        decision_cuts = [
            pd.Timestamp(d).tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
            for d in dates
        ]
        # Build per-bar newly arrived flow impulses and track latest fresh release
        arrived_flows: list[float] = []
        flow_sum_vals: list[float] = []
        distinct_release_history: list[float] = []
        seen_release_keys: set[tuple[pd.Timestamp, pd.Timestamp]] = set()
        latest_by_flow_date: dict[pd.Timestamp, tuple[pd.Timestamp, float]] = {}
        fd_idx = 0
        n_fd = len(fd)
        fd_records = fd[["flow_date", "available_at", "net_flow"]].to_dict("records")

        for dec_ts in decision_cuts:
            newly_arrived: list[float] = []
            while fd_idx < n_fd and fd_records[fd_idx]["available_at"] <= dec_ts:
                rec = fd_records[fd_idx]
                f_dt = rec["flow_date"].normalize()
                av_ts = rec["available_at"]
                val = float(rec["net_flow"])
                rkey = (f_dt, av_ts)
                if rkey not in seen_release_keys:
                    seen_release_keys.add(rkey)
                    latest_by_flow_date[f_dt] = (av_ts, val)
                    if (dec_ts - av_ts) <= max_stale:
                        newly_arrived.append(val)
                fd_idx += 1

            # Check if most recent known flow release is within max_staleness_days
            if latest_by_flow_date:
                last_av = max(v[0] for v in latest_by_flow_date.values())
                is_fresh = (dec_ts - last_av) <= max_stale
            else:
                is_fresh = False

            arrived_flows.append(float(np.mean(newly_arrived)) if newly_arrived else np.nan)
            if is_fresh and latest_by_flow_date:
                ordered_vals = [v[1] for _, v in sorted(latest_by_flow_date.items())]
                win_vals = ordered_vals[-params.flow_window :]
                flow_sum_vals.append(float(np.mean(win_vals)))
            else:
                flow_sum_vals.append(np.nan)

        flow_sum = pd.Series(flow_sum_vals, index=dates, dtype=float)
        y_next = mkt_r.shift(-1)
        scores_by_dt: dict[Any, tuple[float, list[str]]] = {}
        preds_logged = 0

        for t, dt in enumerate(dates):
            cur_fs = float(flow_sum.iloc[t]) if pd.notna(flow_sum.iloc[t]) else np.nan
            mz = float(mkt_mom.iloc[t]) if pd.notna(mkt_mom.iloc[t]) else np.nan
            if not (math.isfinite(cur_fs) and math.isfinite(mz)) or t < params.min_train_obs + 2:
                scores_by_dt[dt] = (np.nan, ["warmup_or_stale_fcim"])
                continue

            # Fit standardization & conditional model strictly on matured training prefix [0 .. t - 2]
            tr_idx = slice(0, t - 1)
            fs_tr = flow_sum.iloc[tr_idx].to_numpy(dtype=float)
            m_tr = mkt_mom.iloc[tr_idx].to_numpy(dtype=float)
            y_tr = y_next.iloc[tr_idx].to_numpy(dtype=float)
            ok = np.isfinite(fs_tr) & np.isfinite(m_tr) & np.isfinite(y_tr)
            if ok.sum() < params.min_train_obs:
                scores_by_dt[dt] = (np.nan, ["insufficient_matured_flows"])
                continue
            fs_win = fs_tr[ok][-params.norm_window :]
            mu_f = float(np.mean(fs_win))
            sd_f = max(float(np.std(fs_win, ddof=1)) if len(fs_win) >= 2 else 1.0, 1e-4)
            f_tr_z = (fs_tr[ok] - mu_f) / sd_f
            fz = (cur_fs - mu_f) / sd_f

            X_tr = np.column_stack([np.ones(ok.sum()), f_tr_z, m_tr[ok], f_tr_z * m_tr[ok]])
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
        return out, {
            "predictions_generated": preds_logged,
            "distinct_cash_releases_consumed": len(seen_release_keys),
            "uses_sm": bool(sm),
        }
