"""S03 — Sector-Neutral Residual Reversion (SNRR)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map


class S03Parameters(BaseModel):
    reg_window: int = Field(60, ge=20, le=252)
    z_window: int = Field(20, ge=10, le=90)
    entry_z: float = Field(2.0, ge=0.75, le=4.0)
    exit_z: float = Field(0.5, ge=0.0, le=2.0)
    min_half_life: float = Field(1.5, ge=0.5, le=20.0)
    max_half_life: float = Field(25.0, ge=3.0, le=90.0)
    ridge_alpha: float = Field(1e-4, ge=0.0, le=0.1)


class S03SectorNeutralResidualReversion(StrategyPlugin):
    strategy_id = "S03"
    name = "Sector-Neutral Residual Reversion"
    version = "1.0.0"
    params_schema = S03Parameters
    search_space: ClassVar[dict[str, Any]] = {"reg_window": [45, 60, 90], "entry_z": [1.5, 2.0, 2.5]}
    hypothesis = "Idiosyncratic stock residuals after removing market and sector betas follow a mean-reverting Ornstein-Uhlenbeck process."
    economic_rationale = "Temporary order-book imbalances revert quickly inside sectors once systematic factor exposure is hedged out."
    formulas = "r_i = a + b_m r_m + b_s r_s + e_i (rolling OOS); cum_e_t -> AR(1) phi; H=-ln(2)/ln(phi); score = -z(cum_e_t) neutralized per sector."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("sector_map", "has_futures_chain")
    warmup_bars = 65
    holding_horizon = "2d-10d mean reversion"
    execution_timing = "One-step causal residuals computed at close t; sector-neutral weights formed for open t+1."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    short_leg_policy_applies = True
    output_type = "target"
    explainability_fields = ("residual_z", "ar1_phi", "half_life_days", "max_hold_days")
    failure_conditions = "Earnings surprises, regulatory shocks, or structural idiosyncratic trends (rejected via AR1 half-life gate)."
    capacity_notes = "Moderate liquidity impact; spreads inside sector minimize factor leakage."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S03Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        rets = piv.pct_change(fill_method=None)
        mkt_r = rets.mean(axis=1)
        dates = piv.index.to_list()
        n = len(dates)
        syms = sorted(piv.columns.tolist())

        # Precompute sector LOO average return per symbol to reduce collinearity
        sec_map_syms = {s: smap.get(s, "General") for s in syms}
        sec_r_by_sym: dict[str, pd.Series] = {}
        for s in syms:
            peers = [p for p in syms if p != s and sec_map_syms[p] == sec_map_syms[s]]
            sec_r_by_sym[s] = rets[peers].mean(axis=1) if peers else mkt_r

        # Causal one-step residual stream per stock
        scores_by_dt_sym: dict[tuple[Any, str], tuple[float, list[str]]] = {}
        half_lives_diag: dict[str, float | None] = {}
        reg_w = min(params.reg_window, max(20, n // 3))

        raw_stock_scores: dict[str, list[float]] = {s: [np.nan] * n for s in syms}
        reasons_map: dict[tuple[int, str], list[str]] = {}

        for s in syms:
            y_all = rets[s].to_numpy(dtype=float)
            xm_all = mkt_r.to_numpy(dtype=float)
            xs_all = sec_r_by_sym[s].to_numpy(dtype=float)

            cum_resid = np.zeros(n, dtype=float)
            state_pos = 0.0
            hold_bars = 0
            last_hl = None

            for t in range(1, n):
                # Predict/residualize bar t using parameters fitted ONLY on [t - reg_w .. t - 1]
                if t >= reg_w + 1:
                    y_tr = y_all[t - reg_w : t]
                    xm_tr = xm_all[t - reg_w : t]
                    xs_tr = xs_all[t - reg_w : t]
                    ok = np.isfinite(y_tr) & np.isfinite(xm_tr) & np.isfinite(xs_tr)
                    if ok.sum() >= 12:
                        X_tr = np.column_stack([np.ones(ok.sum()), xm_tr[ok], xs_tr[ok] - xm_tr[ok]])
                        # Regularized ridge normal equations handles collinearity robustly
                        xtx = X_tr.T @ X_tr + params.ridge_alpha * np.eye(3)
                        beta = np.linalg.solve(xtx, X_tr.T @ y_tr[ok])
                        if math.isfinite(y_all[t]) and math.isfinite(xm_all[t]) and math.isfinite(xs_all[t]):
                            x_cur = np.array([1.0, xm_all[t], xs_all[t] - xm_all[t]])
                            e_t = float(y_all[t] - np.dot(x_cur, beta))
                        else:
                            e_t = 0.0
                    else:
                        e_t = 0.0
                else:
                    e_t = 0.0
                cum_resid[t] = cum_resid[t - 1] + e_t

                if t < reg_w + params.z_window:
                    reasons_map[(t, s)] = ["warmup_reg_z"]
                    continue

                win = cum_resid[t + 1 - params.z_window : t + 1]
                sd = float(np.std(win, ddof=1))
                if sd <= 1e-12:
                    raw_stock_scores[s][t] = 0.0
                    reasons_map[(t, s)] = ["zero_resid_vol"]
                    continue

                # Fit AR(1) on cumulative residual level
                x0 = win[:-1] - float(np.mean(win[:-1]))
                x1 = win[1:] - float(np.mean(win[1:]))
                denom = float(np.dot(x0, x0))
                phi = float(np.dot(x0, x1) / denom) if denom > 1e-12 else 1.0
                if not (0.0 < phi < 0.99):
                    state_pos = 0.0
                    hold_bars = 0
                    raw_stock_scores[s][t] = 0.0
                    reasons_map[(t, s)] = [f"rejected_nonstationary_phi:{phi:.3f}"]
                    continue

                hl = -math.log(2.0) / math.log(phi)
                last_hl = hl
                if hl < params.min_half_life or hl > params.max_half_life:
                    state_pos = 0.0
                    hold_bars = 0
                    raw_stock_scores[s][t] = 0.0
                    reasons_map[(t, s)] = [f"rejected_half_life:{hl:.1f}"]
                    continue

                z = (win[-1] - float(np.mean(win))) / sd
                max_hold = max(2, round(2.0 * hl))
                if state_pos != 0.0:
                    hold_bars += 1
                if abs(z) >= params.entry_z:
                    state_pos = float(-np.sign(z) * min(abs(z) / params.entry_z, 2.0))
                    hold_bars = 0
                elif abs(z) <= params.exit_z or hold_bars >= max_hold:
                    state_pos = 0.0
                    hold_bars = 0
                raw_stock_scores[s][t] = state_pos
                reasons_map[(t, s)] = [f"z:{z:.2f}", f"hl:{hl:.1f}"]
            half_lives_diag[s] = round(last_hl, 2) if last_hl is not None else None

        # Sector-level dollar & beta neutrality (subtract within-sector cross-sectional mean when L/S enabled)
        for t, dt in enumerate(dates):
            by_sec: dict[str, list[tuple[str, float]]] = {}
            for s in syms:
                val = raw_stock_scores[s][t]
                if math.isfinite(val):
                    by_sec.setdefault(sec_map_syms[s], []).append((s, val))
            for items in by_sec.values():
                mean_sec = float(np.mean([v for _, v in items])) if (len(items) >= 2 and position_mode != "LONG_ONLY") else 0.0
                for s, v in items:
                    adj = float(v - mean_sec)
                    scores_by_dt_sym[(dt, s)] = (adj, reasons_map.get((t, s), ["ok"]))
            for s in syms:
                if (dt, s) not in scores_by_dt_sym:
                    scores_by_dt_sym[(dt, s)] = (np.nan, reasons_map.get((t, s), ["warmup"]))

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["sector"] = out["symbol"].map(smap)
        out["raw_score"] = [scores_by_dt_sym[(dt, sym)][0] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [scores_by_dt_sym[(dt, sym)][1] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {"half_lives": half_lives_diag}
