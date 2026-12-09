"""S19 — Technical Quality-Momentum-LowVol Composite (TQML)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, extract_sector_map


class S19Parameters(BaseModel):
    mom_window: int = Field(252, ge=30, le=300)
    mom_skip: int = Field(21, ge=0, le=60)
    quality_window: int = Field(126, ge=25, le=252)
    vol_window: int = Field(63, ge=15, le=180)
    w_momentum: float = Field(0.35, ge=0.0, le=1.0)
    w_trend_r2: float = Field(0.25, ge=0.0, le=1.0)
    w_low_dd: float = Field(0.20, ge=0.0, le=1.0)
    w_low_downvol: float = Field(0.20, ge=0.0, le=1.0)
    use_pit_fundamentals: bool = True


class S19TechnicalQualityMomentumLowVol(StrategyPlugin):
    strategy_id = "S19"
    name = "Technical Quality-Momentum-LowVol Composite"
    version = "1.0.0"
    params_schema = S19Parameters
    search_space: ClassVar[dict[str, Any]] = {"w_momentum": [0.25, 0.35, 0.50], "quality_window": [63, 126]}
    hypothesis = "Stocks combining smooth log-price trends, shallow drawdowns, low downside volatility, and 12-1 momentum outperform erratic high-beta peers within sectors."
    economic_rationale = "Smooth return paths reduce investor disposition/panic selling; low-vol + momentum harvests behavioral underreaction while preserving sector balance."
    formulas = "TQ = rank(w1*mom_{12-1} + w2*(R2_log * sign(slope)) + w3*(-maxDD) + w4*(-downside_dev)) sector-neutralized."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("fundamentals", "sector_map", "has_futures_chain")
    warmup_bars = 40
    holding_horizon = "10d-30d factor rebalance"
    execution_timing = "Multi-factor sector-neutral composite computed at close t; rebalanced at open t+1."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    short_leg_policy_applies = True
    output_type = "rank"
    explainability_fields = ("mom_12_1", "trend_r2", "drawdown_depth", "downside_dev", "quality_variant")
    failure_conditions = "Junk/high-beta cyclical reversal rallies; unverified fundamentals excluded from PIT claims."
    capacity_notes = "Broad cross-sectional equity portfolio; high liquidity."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S19Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        dates = piv.index.to_list()
        n = len(dates)
        syms = sorted(piv.columns.tolist())

        # Adaptive minimum lookback when fixture history is shorter than full 252 sessions (logged explicitly!)
        mom_w = min(params.mom_window, max(25, n - 5)) if n <= params.mom_window else params.mom_window
        skip_w = min(params.mom_skip, mom_w // 4)
        qual_w = min(params.quality_window, max(20, n // 2))
        vol_w = min(params.vol_window, max(15, n // 2))
        min_bars = max(skip_w + 15, qual_w, vol_w)

        rets = piv.pct_change()
        log_px = np.log(piv)

        # Check optional true fundamental data ONLY if explicitly PIT-verified
        fund_data = opt.get("fundamentals")
        fund_pit_ok = bool(
            params.use_pit_fundamentals
            and isinstance(fund_data, pd.DataFrame)
            and not fund_data.empty
            and fund_data.get("pit_filing_timestamp_verified", pd.Series(False)).all()
            and {"symbol", "available_at", "roe", "debt_equity"}.issubset(fund_data.columns)
        )

        raw_metrics: dict[tuple[Any, str], tuple[float, float, float, float, float]] = {}
        x_base = np.arange(qual_w, dtype=float)
        x_dm = x_base - x_base.mean()
        x_ss = float(np.dot(x_dm, x_dm))

        for s in syms:
            c_arr = piv[s].to_numpy(dtype=float)
            lp_arr = log_px[s].to_numpy(dtype=float)
            r_arr = rets[s].to_numpy(dtype=float)
            for t in range(n):
                dt = dates[t]
                if t < min_bars or not math.isfinite(c_arr[t]):
                    continue
                idx_far = max(0, t - mom_w)
                idx_near = max(0, t - skip_w)
                if c_arr[idx_far] <= 0 or not math.isfinite(c_arr[idx_far]) or not math.isfinite(c_arr[idx_near]):
                    continue
                mom = (c_arr[idx_near] / c_arr[idx_far]) - 1.0

                y_lp = lp_arr[t + 1 - qual_w : t + 1]
                if not np.all(np.isfinite(y_lp)) or x_ss <= 0:
                    continue
                y_dm = y_lp - y_lp.mean()
                slope = float(np.dot(x_dm, y_dm) / x_ss)
                y_hat = slope * x_dm
                ss_tot = float(np.dot(y_dm, y_dm))
                r2 = float(max(0.0, 1.0 - np.sum((y_dm - y_hat) ** 2) / ss_tot)) if ss_tot > 1e-12 else 0.0
                signed_r2 = r2 * (1.0 if slope >= 0 else -1.0)

                sub_px = c_arr[t + 1 - qual_w : t + 1]
                peaks = np.maximum.accumulate(sub_px)
                max_dd = float(np.max(1.0 - sub_px / np.maximum(peaks, 1e-9)))

                sub_r = r_arr[t + 1 - vol_w : t + 1]
                sub_r = sub_r[np.isfinite(sub_r)]
                down_dev = float(np.sqrt(np.mean(np.minimum(sub_r, 0.0) ** 2))) if len(sub_r) >= 5 else 0.01

                fund_bonus = 0.0
                if fund_pit_ok:
                    f_sub = fund_data[(fund_data["symbol"] == s) & (pd.to_datetime(fund_data["available_at"]) <= dt)]
                    if not f_sub.empty:
                        latest = f_sub.iloc[-1]
                        fund_bonus = float(latest["roe"]) - 0.5 * float(latest["debt_equity"])

                raw_metrics[(dt, s)] = (mom, signed_r2, -max_dd, -down_dev, fund_bonus)

        # Sector-neutralize cross-sectional ranks per timestamp
        scores: dict[tuple[Any, str], float] = {}
        reasons: dict[tuple[Any, str], list[str]] = {}
        var_label = "fundamental_pit_quality" if fund_pit_ok else "technical_quality_only"

        for dt in dates:
            active_syms = [s for s in syms if (dt, s) in raw_metrics]
            if len(active_syms) < 2:
                for s in syms:
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_tqml"]
                continue

            mat = np.array([raw_metrics[(dt, s)] for s in active_syms], dtype=float)
            # Standardize or rank each factor [0..1] centered around 0 -> [-0.5, +0.5]
            ranked = np.zeros_like(mat)
            for col_i in range(4):
                col = mat[:, col_i]
                rk = pd.Series(col).rank(method="average").to_numpy(dtype=float)
                ranked[:, col_i] = (rk - 0.5) / len(col) - 0.5
            comp = (
                params.w_momentum * ranked[:, 0]
                + params.w_trend_r2 * ranked[:, 1]
                + params.w_low_dd * ranked[:, 2]
                + params.w_low_downvol * ranked[:, 3]
            )
            if fund_pit_ok:
                rk_f = pd.Series(mat[:, 4]).rank(method="average").to_numpy(dtype=float)
                comp = 0.8 * comp + 0.2 * ((rk_f - 0.5) / len(active_syms) - 0.5)

            sec_arr = [smap.get(s, "General") for s in active_syms]
            df_dt = pd.DataFrame({"sym": active_syms, "sec": sec_arr, "comp": comp})
            if position_mode != "LONG_ONLY":
                df_dt["comp"] = df_dt["comp"] - df_dt.groupby("sec")["comp"].transform("mean")
            for row in df_dt.itertuples(index=False):
                scores[(dt, row.sym)] = float(row.comp)
                reasons[(dt, row.sym)] = [var_label, f"score:{row.comp:.3f}"]
            for s in syms:
                if (dt, s) not in scores:
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_tqml"]

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["sector"] = out["symbol"].map(smap)
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {
            "quality_variant": var_label,
            "effective_mom_window": mom_w,
            "effective_quality_window": qual_w,
        }
