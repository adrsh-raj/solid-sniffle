"""S02 — Industry Lead-Lag Chain (walk-forward lagged regressions with FDR control)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import statsmodels.api as sm
from pydantic import BaseModel, Field

from ..data_layer.reference import DEFAULT_LINKAGE_GRAPH
from .base import StrategyPlugin, benjamini_hochberg_fdr, extract_sector_map


class S02Parameters(BaseModel):
    max_lag: int = Field(5, ge=1, le=10)
    train_window: int = Field(120, ge=40, le=504)
    fdr_alpha: float = Field(0.15, ge=0.01, le=0.50)
    refit_every: int = Field(10, ge=1, le=60)
    shock_lookback: int = Field(20, ge=5, le=60)


class S02IndustryLeadLag(StrategyPlugin):
    strategy_id = "S02"
    name = "Industry Lead-Lag Chain"
    version = "1.0.0"
    params_schema = S02Parameters
    search_space: ClassVar[dict[str, Any]] = {"max_lag": [3, 5, 10], "fdr_alpha": [0.10, 0.20]}
    hypothesis = "Supply-chain and macro input shocks transmit with multi-day frictions from upstream drivers into downstream follower sectors/stocks."
    economic_rationale = "Gradual information diffusion and institutional order slicing cause follower repricing across lags 1..10."
    formulas = "Follower_t ~ alpha + beta * Driver_{t-L}; select edges passing sign prior & BH-FDR across (edge, lag) in trailing walk-forward window."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("linkage_graph", "macro", "sector_map")
    warmup_bars = 50
    holding_horizon = "1d-5d shock transmission"
    execution_timing = "Trained strictly on matured dates <= t; forecast evaluated from driver shock at t for execution at t+1 open."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("active_edges", "selected_lag", "adjusted_p_value", "driver_shock")
    failure_conditions = "Regime shifts reversing economic causality or instantaneous news pricing."
    capacity_notes = "Moderate-capacity swing strategy across linked sectors/stocks."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S02Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del position_mode
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        piv_close = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        rets = np.log(piv_close / piv_close.shift(1))
        dates = rets.index.to_list()
        n = len(dates)

        # Build series map supporting both symbol names and sector aggregates
        node_rets: dict[str, pd.Series] = {sym: rets[sym] for sym in rets.columns}
        for sec in sorted(set(smap.values())):
            cols = [c for c in rets.columns if smap.get(c) == sec]
            if cols:
                node_rets[sec] = rets[cols].mean(axis=1)

        raw_edges = list(opt.get("linkage_graph") or DEFAULT_LINKAGE_GRAPH)
        # Filter to edges whose source & target resolve in node_rets; fallback auto-build sector linkage if explicit graph provided
        active_edges: list[dict[str, Any]] = [
            e for e in raw_edges if e["source"] in node_rets and e["target"] in node_rets
        ]
        # Allow sector-symbol or user-passed explicit stock->stock links
        syms = sorted(rets.columns.tolist())

        if not active_edges:
            # Explicit fallback disabled unless linkage_graph matches available nodes -> return zero signal with reason
            out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
            out["raw_score"] = 0.0
            out["eligible"] = True
            out["reason_codes"] = [["no_matching_linkage_edges"]] * len(out)
            return out, {"selected_edges": [], "note": "No matching source->target edges in linkage_graph"}

        # Walk-forward refit strictly on matured dates [0 .. t]
        selected_models: list[dict[str, Any]] = []
        last_fit = -999
        target_scores: dict[tuple[Any, str], tuple[float, list[str]]] = {}
        min_train = min(params.train_window, max(35, n // 2))

        for t in range(n):
            dt = dates[t]
            if t < min_train:
                for sym in syms:
                    target_scores[(dt, sym)] = (np.nan, ["warmup_lead_lag"])
                continue

            if (t - last_fit) >= params.refit_every:
                last_fit = t
                w_start = max(1, t + 1 - params.train_window)
                cand_tests: list[dict[str, Any]] = []
                p_vals: list[float] = []

                for edge in active_edges:
                    src, tgt, sign_prior = edge["source"], edge["target"], int(edge.get("sign", 1))
                    src_s = node_rets[src].iloc[w_start : t + 1].to_numpy(dtype=float)
                    tgt_s = node_rets[tgt].iloc[w_start : t + 1].to_numpy(dtype=float)
                    for lag in range(1, params.max_lag + 1):
                        if len(src_s) <= lag + 12:
                            continue
                        x = src_s[:-lag]
                        y = tgt_s[lag:]
                        mask = np.isfinite(x) & np.isfinite(y)
                        x_v, y_v = x[mask], y[mask]
                        if len(x_v) < 15 or float(np.std(x_v, ddof=1)) <= 1e-12 or float(np.std(y_v, ddof=1)) <= 1e-12:
                            continue
                        mod = sm.OLS(y_v, sm.add_constant(x_v)).fit(cov_type="HAC", cov_kwds={"maxlags": 1})
                        beta = float(mod.params[1])
                        pval = float(mod.pvalues[1])
                        # Check rolling subwindow sign stability (first half vs second half)
                        mid = len(x_v) // 2
                        b1 = float(np.cov(x_v[:mid], y_v[:mid])[0, 1]) if mid >= 5 else beta
                        b2 = float(np.cov(x_v[mid:], y_v[mid:])[0, 1]) if (len(x_v) - mid) >= 5 else beta
                        stable = (beta * sign_prior > 0) and (b1 * sign_prior > 0) and (b2 * sign_prior > 0)
                        cand_tests.append({
                            "source": src,
                            "target": tgt,
                            "lag": lag,
                            "beta": beta,
                            "raw_p": pval,
                            "stable": stable,
                            "sample_size": len(x_v),
                        })
                        p_vals.append(pval if stable else 1.0)

                q_vals = benjamini_hochberg_fdr(p_vals)
                selected_models = []
                best_per_pair: dict[tuple[str, str], dict[str, Any]] = {}
                for cand, qv in zip(cand_tests, q_vals):
                    if cand["stable"] and qv <= params.fdr_alpha:
                        key = (cand["source"], cand["target"])
                        if key not in best_per_pair or qv < best_per_pair[key]["q_value"]:
                            best_per_pair[key] = {**cand, "q_value": qv}
                selected_models = list(best_per_pair.values())

            # Evaluate current forecast from matured shock at t (or t - (lag - 1))
            node_forecast: dict[str, float] = {tgt: 0.0 for tgt in node_rets}
            reasons_by_node: dict[str, list[str]] = {tgt: [] for tgt in node_rets}
            for mod in selected_models:
                src, tgt, lag, beta = mod["source"], mod["target"], mod["lag"], mod["beta"]
                # Lag L means follower[t+1] responds to driver[t + 1 - L]; at L=1 uses shock[t]!
                shock_idx = t + 1 - lag
                if shock_idx < params.shock_lookback:
                    continue
                src_hist = node_rets[src].iloc[shock_idx + 1 - params.shock_lookback : shock_idx + 1].to_numpy(dtype=float)
                sd = float(np.std(src_hist[np.isfinite(src_hist)], ddof=1)) if np.isfinite(src_hist).sum() >= 5 else 0.0
                cur_val = float(node_rets[src].iloc[shock_idx])
                if math.isfinite(cur_val) and sd > 1e-12:
                    z_shock = cur_val / sd
                    contrib = beta * z_shock * sd * 100.0
                    node_forecast[tgt] += contrib
                    reasons_by_node[tgt].append(f"{src}->L{lag}:q={mod['q_value']:.3f}")

            for sym in syms:
                sec = smap.get(sym, "")
                val = node_forecast.get(sym, 0.0) + node_forecast.get(sec, 0.0)
                rsns = reasons_by_node.get(sym, []) + reasons_by_node.get(sec, [])
                target_scores[(dt, sym)] = (float(val), rsns or ["no_significant_edge_shock"])

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        sc_arr, rsn_arr = [], []
        for dt_v, sym_v in zip(out["timestamp"].tolist(), out["symbol"].tolist()):
            sc, rsn = target_scores.get((dt_v, sym_v), (np.nan, ["missing"]))
            sc_arr.append(sc)
            rsn_arr.append(rsn)
        out["raw_score"] = sc_arr
        out["eligible"] = [pd.notna(x) for x in sc_arr]
        out["reason_codes"] = rsn_arr
        return out, {"selected_edges": selected_models}
