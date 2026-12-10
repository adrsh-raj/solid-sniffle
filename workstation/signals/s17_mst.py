"""S17 — Macro Sensitivity Tilt (MST)."""
from __future__ import annotations

from bisect import bisect_left
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field
from sklearn.linear_model import Ridge

from .base import StrategyPlugin, extract_sector_map, pivot_universe_mask, validate_macro_inputs


class S17Parameters(BaseModel):
    reg_window: int = Field(60, ge=20, le=252)
    mom_window: int = Field(15, ge=5, le=60)
    ridge_alpha: float = Field(5.0, ge=0.01, le=100.0)
    max_staleness_days: int = Field(7, ge=1, le=60)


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
        ok_macro, macro_reason, long_df = validate_macro_inputs(bars, opt)
        if not ok_macro or long_df.empty:
            raise ValueError(f"NEEDS DATA: {macro_reason}")

        smap = extract_sector_map(bars, opt)
        b = bars.copy()
        b["sector"] = b["symbol"].map(smap)
        piv = b.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        u_mask = pivot_universe_mask(b, piv.index, piv.columns)
        rets = piv.pct_change(fill_method=None).where(u_mask)
        mkt_r = rets.mean(axis=1)
        sectors = sorted(set(b["sector"]))
        sec_excess = {
            sec: (rets[[c for c in piv.columns if smap.get(c) == sec]].mean(axis=1) - mkt_r)
            for sec in sectors
        }

        dates = piv.index.to_list()
        n = len(dates)
        decision_cuts = [
            pd.Timestamp(d).tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
            for d in dates
        ]

        # Join EACH macro series individually by its own available_at, preserving revisions and preventing stale repetition.
        # Build per-decision vintage matrices X_asof[t] lazily updated whenever a new observation or revision arrives.
        value_cols = sorted(long_df["series_id"].unique().tolist())
        reg_w = min(params.reg_window, max(20, n // 2))
        series_recs: dict[str, list[dict[str, Any]]] = {}
        series_meta: dict[str, tuple[str, bool, pd.Timedelta]] = {}
        for sid in value_cols:
            sub = long_df[long_df["series_id"] == sid].sort_values(["avail_ts", "obs_ts"]).reset_index(drop=True)
            freq = str(sub["frequency"].iloc[0] or "daily").lower()
            unit_str = str(sub["unit"].iloc[0] or "").lower()
            is_yield = any(k in sid.upper() for k in ("YIELD", "10Y", "RATE", "POLICY")) or "percent" in unit_str
            max_stale = pd.Timedelta(days=14 if freq == "weekly" else params.max_staleness_days)
            series_recs[sid] = sub[["obs_ts", "avail_ts", "value"]].to_dict("records")
            series_meta[sid] = (freq, is_yield, max_stale)

        def _compute_vintage_path(
            visible: dict[pd.Timestamp, tuple[pd.Timestamp, pd.Timestamp, float]],
            upto_t: int,
            is_yield: bool,
            max_stale: pd.Timedelta,
        ) -> tuple[np.ndarray, int]:
            """Compute non-stale causal shocks up to step upto_t given ONLY releases visible by decision_cuts[upto_t]."""
            path = np.full(upto_t + 1, np.nan, dtype=float)
            ordered = sorted(visible.items())
            if len(ordered) < 2:
                return path, 0
            start_cut_idx = bisect_left(decision_cuts, ordered[1][1][0], 0, upto_t + 1)
            if start_cut_idx > upto_t:
                return path, 0
            av_points = sorted(first_av for _, (first_av, _, _) in ordered)
            av_ptr = 0
            last_known_av = av_points[0]
            for u in range(start_cut_idx, upto_t + 1):
                dc = decision_cuts[u]
                while av_ptr < len(av_points) and av_points[av_ptr] <= dc:
                    last_known_av = av_points[av_ptr]
                    av_ptr += 1
                if (dc - last_known_av) <= max_stale:
                    path[u] = 0.0
            fresh_obs = 0
            for j in range(1, len(ordered)):
                first_av_j = ordered[j][1][0]
                v_prev = ordered[j - 1][1][2]
                v_curr = ordered[j][1][2]
                k = bisect_left(decision_cuts, first_av_j, 0, upto_t + 1)
                if 0 <= k <= upto_t and np.isfinite(path[k]):
                    if is_yield:
                        shock = v_curr - v_prev
                    elif v_curr > 0 and v_prev > 0:
                        shock = float(np.log(v_curr / v_prev))
                    else:
                        continue
                    path[k] = shock
                    fresh_obs += 1
            return path, fresh_obs

        # Advance chronologically through decision_cuts, capturing per-day trailing vintage state for each active series
        state_ptr = {sid: 0 for sid in value_cols}
        # obs_day -> (first_avail_ts, latest_avail_ts, latest_value)
        state_vis: dict[str, dict[pd.Timestamp, tuple[pd.Timestamp, pd.Timestamp, float]]] = {sid: {} for sid in value_cols}
        state_path: dict[str, np.ndarray] = {sid: np.full(n, np.nan, dtype=float) for sid in value_cols}
        state_fresh_end: dict[str, int] = {sid: 0 for sid in value_cols}
        # Store (X_tr, mom_slice) per t >= reg_w across active series once we know final active_cols?
        # Even cleaner: store daily per-series vector snapshots per t in a list only when t >= reg_w!
        per_t_series_windows: dict[int, dict[str, np.ndarray]] = {}

        for t, dec_ts in enumerate(decision_cuts):
            for sid in value_cols:
                recs = series_recs[sid]
                ptr = state_ptr[sid]
                vis = state_vis[sid]
                changed = False
                while ptr < len(recs) and recs[ptr]["avail_ts"] <= dec_ts:
                    r_obs = recs[ptr]
                    obs_day = r_obs["obs_ts"].normalize()
                    av_ts = r_obs["avail_ts"]
                    val_f = float(r_obs["value"])
                    if obs_day in vis:
                        first_av = min(vis[obs_day][0], av_ts)
                        vis[obs_day] = (first_av, av_ts, val_f)
                    else:
                        vis[obs_day] = (av_ts, av_ts, val_f)
                    changed = True
                    ptr += 1
                state_ptr[sid] = ptr
                if changed or t == 0:
                    _, is_yield, max_stale = series_meta[sid]
                    p_upto, f_cnt = _compute_vintage_path(vis, t, is_yield, max_stale)
                    state_path[sid][: t + 1] = p_upto
                    state_fresh_end[sid] = f_cnt
                else:
                    # No new observation/revision arrived at step t; fill 0.0 if still within staleness bound
                    if vis:
                        _, _, max_stale = series_meta[sid]
                        latest_av = max(av for _, av, _ in vis.values())
                        if len(vis) >= 2 and (dec_ts - latest_av) <= max_stale:
                            state_path[sid][t] = 0.0
                        else:
                            state_path[sid][t] = np.nan
            if t >= reg_w:
                win_s = t + 1 - reg_w
                per_t_series_windows[t] = {sid: state_path[sid][win_s : t + 1].copy() for sid in value_cols}

        active_cols = [c for c in value_cols if state_fresh_end.get(c, 0) >= 15]
        if not active_cols:
            raise ValueError("NEEDS DATA: macro (no macro series has >= 15 non-stale new observations in run window)")

        sec_scores: dict[tuple[Any, str], tuple[float, list[str]]] = {}
        last_betas: dict[str, dict[str, float]] = {}

        for sec in sectors:
            y_all = sec_excess[sec].to_numpy(dtype=float)
            for t, dt in enumerate(dates):
                if t < reg_w:
                    sec_scores[(dt, sec)] = (np.nan, ["warmup_mst"])
                    continue
                X_tr = np.column_stack([per_t_series_windows[t][c] for c in active_cols])
                y_tr = y_all[t + 1 - reg_w : t + 1]
                ok = np.all(np.isfinite(X_tr), axis=1) & np.isfinite(y_tr)
                if ok.sum() < 15:
                    sec_scores[(dt, sec)] = (0.0, ["insufficient_macro_overlap"])
                    continue
                X_clean, y_clean = X_tr[ok], y_tr[ok]
                sd = np.std(X_clean, axis=0, ddof=1)
                sd = np.where(sd > 1e-12, sd, 1.0)
                mu_x = np.mean(X_clean, axis=0)
                X_std = (X_clean - mu_x) / sd
                mod = Ridge(alpha=params.ridge_alpha)
                mod.fit(X_std, y_clean)

                # Available macro shock momentum over trailing mom_window (standardized by training slice stats)
                mom_k = min(params.mom_window, X_tr.shape[0])
                mom_slice = X_tr[-mom_k:]
                cur_mom = np.nanmean(mom_slice, axis=0)
                mom_z = np.nan_to_num((cur_mom - mu_x) / sd, nan=0.0)
                forecast = float(np.dot(mod.coef_, mom_z) * 100.0)
                if position_mode == "LONG_ONLY":
                    forecast = max(0.0, forecast)
                sec_scores[(dt, sec)] = (forecast, [f"macro_tilt:{forecast:.3f}"])
                if t == n - 1:
                    last_betas[sec] = {col: round(float(c), 4) for col, c in zip(active_cols, mod.coef_)}

        out = b[["timestamp", "symbol", "instrument_id", "available_at", "sector"]].copy()
        sc_list, r_list = [], []
        for dt_v, sec_v in zip(out["timestamp"].tolist(), out["sector"].tolist()):
            sc, rsn = sec_scores.get((dt_v, sec_v), (np.nan, ["missing"]))
            sc_list.append(sc)
            r_list.append(rsn)
        out["raw_score"] = sc_list
        out["eligible"] = [pd.notna(x) for x in sc_list]
        out["reason_codes"] = r_list
        return out, {
            "macro_factors": active_cols,
            "series_fresh_releases": state_fresh_end,
            "latest_sector_betas": last_betas,
        }
