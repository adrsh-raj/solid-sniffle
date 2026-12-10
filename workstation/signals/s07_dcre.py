"""S07 — Dispersion and Correlation Regime Engine."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from .base import StrategyPlugin, clean_optional_float, pivot_universe_mask


class S07Parameters(BaseModel):
    corr_window: int = Field(30, ge=10, le=120)
    rank_lookback: int = Field(60, ge=20, le=252)
    min_names: int = Field(3, ge=2, le=50)
    min_gross_scale: float = Field(0.25, ge=0.0, le=1.0)


class S07DispersionCorrelationEngine(StrategyPlugin):
    strategy_id = "S07"
    name = "Dispersion & Correlation Regime Engine"
    version = "1.0.0"
    params_schema = S07Parameters
    search_space: ClassVar[dict[str, Any]] = {"corr_window": [20, 30, 60], "rank_lookback": [60, 120]}
    hypothesis = "High cross-asset correlation compresses diversification and signals systemic macro risk; high return dispersion favors cross-sectional alpha."
    economic_rationale = "Synchronized macro shocks raise average pairwise correlation (rho -> 1), eroding stock selection diversification."
    formulas = "rho_bar = mean_{i<j}(Sigma_ij / (sig_i sig_j)); disp = std_i(r_{i,t}); gross_budget = clip(1 - pct_rank(rho_bar), min_scale, 1)."
    required_datasets = ("ohlcv", "multi_symbol")
    warmup_bars = 35
    holding_horizon = "5d-20d gross/sleeve overlay"
    execution_timing = "Computed at bar close t; controls gross exposure budget from open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "overlay"
    explainability_fields = ("avg_pairwise_corr", "cross_sectional_dispersion", "gross_budget", "cross_sectional_preference")
    failure_conditions = "Sparse overlapping histories across stocks; single-factor crash spikes."
    capacity_notes = "Portfolio-level overlay across liquid universe."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S07Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del optional_data, position_mode
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        u_mask = pivot_universe_mask(bars, piv.index, piv.columns)
        rets = np.log(piv / piv.shift(1)).where(u_mask)
        dates = rets.index.to_list()
        n = len(dates)

        hist_corr: list[float] = []
        hist_disp: list[float] = []
        rows: list[dict[str, Any]] = []

        for t in range(n):
            row_r = rets.iloc[t].dropna()
            disp = float(row_r.std(ddof=1)) if len(row_r) >= params.min_names else np.nan
            avg_corr = np.nan

            if t + 1 >= params.corr_window:
                win = rets.iloc[t + 1 - params.corr_window : t + 1]
                # Require minimum overlap per symbol column
                good_cols = win.columns[win.notna().sum() >= max(8, params.corr_window // 2)]
                sub = win[good_cols].dropna(how="any")
                if len(sub) >= 10 and sub.shape[1] >= params.min_names:
                    std_check = sub.std(ddof=1)
                    active_cols = std_check[std_check > 1e-12].index
                    if len(active_cols) >= params.min_names:
                        cmat = sub[active_cols].corr().to_numpy(dtype=float)
                        # PSD projection via eigenvalue floor
                        vals, vecs = np.linalg.eigh(cmat)
                        if np.any(vals < 0):
                            cmat = (vecs * np.maximum(vals, 0.0)) @ vecs.T
                            d = np.sqrt(np.maximum(np.diag(cmat), 1e-12))
                            cmat = cmat / np.outer(d, d)
                        k = cmat.shape[0]
                        tri = cmat[np.triu_indices(k, k=1)]
                        avg_corr = float(np.mean(tri))

            if math.isfinite(avg_corr) and math.isfinite(disp):
                hist_corr.append(avg_corr)
                hist_disp.append(disp)
                lb_c = hist_corr[-params.rank_lookback :]
                lb_d = hist_disp[-params.rank_lookback :]
                corr_pct = float(np.mean(np.array(lb_c) <= avg_corr))
                disp_pct = float(np.mean(np.array(lb_d) <= disp))
                gross_budget = float(np.clip(1.0 - (1.0 - params.min_gross_scale) * corr_pct, params.min_gross_scale, 1.0))
                xs_pref = float(np.clip(0.5 * disp_pct + 0.5 * (1.0 - corr_pct), 0.0, 1.0))
                rows.append({
                    "timestamp": dates[t],
                    "avg_corr": clean_optional_float(avg_corr),
                    "dispersion": clean_optional_float(disp),
                    "gross_budget": gross_budget,
                    "cross_sectional_preference": xs_pref,
                    "reason": "high_corr_cut" if corr_pct > 0.75 else ("high_dispersion" if disp_pct > 0.70 else "normal_regime"),
                })
            else:
                rows.append({
                    "timestamp": dates[t],
                    "avg_corr": clean_optional_float(avg_corr),
                    "dispersion": clean_optional_float(disp),
                    "gross_budget": None,
                    "cross_sectional_preference": None,
                    "reason": "warmup_corr_window",
                })

        diag_df = pd.DataFrame(rows)
        diag_df["gross_budget"] = pd.to_numeric(diag_df["gross_budget"], errors="coerce")
        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].merge(diag_df, on="timestamp", how="left")
        out["raw_score"] = out["gross_budget"]
        out["eligible"] = out["gross_budget"].notna()
        out["reason_codes"] = [[str(r)] for r in out["reason"].tolist()]
        return out, {
            "series": [{**r, "timestamp": str(r["timestamp"])} for r in rows],
        }
