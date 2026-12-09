"""S04 — Intra-Industry Pairs Engine (Engle-Granger FDR + Forward Kalman Filter)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field
from statsmodels.tsa.stattools import coint

from .base import StrategyPlugin, benjamini_hochberg_fdr, extract_sector_map


class S04Parameters(BaseModel):
    train_bars: int = Field(60, ge=30, le=252)
    fdr_alpha: float = Field(0.15, ge=0.01, le=0.50)
    entry_z: float = Field(2.0, ge=0.75, le=4.0)
    exit_z: float = Field(0.5, ge=0.0, le=2.0)
    stop_z: float = Field(4.0, ge=2.5, le=8.0)
    kalman_q: float = Field(1e-4, ge=1e-7, le=1e-1)
    kalman_r: float = Field(1e-2, ge=1e-6, le=1.0)
    retest_window: int = Field(45, ge=25, le=120)
    retest_p_stop: float = Field(0.25, ge=0.05, le=0.90)


class S04IntraIndustryPairs(StrategyPlugin):
    strategy_id = "S04"
    name = "Intra-Industry Pairs Engine"
    version = "1.0.0"
    params_schema = S04Parameters
    search_space: ClassVar[dict[str, Any]] = {"entry_z": [1.5, 2.0, 2.5], "kalman_q": [1e-4, 1e-3]}
    hypothesis = "Pairs sharing the same industry exposure are cointegrated; temporary spread deviations driven by flow revert meanward along a dynamic Kalman hedge ratio."
    economic_rationale = "Shared revenue drivers keep long-run valuations linked; forward Kalman updates adapt smoothly without backward smoothing leakage."
    formulas = "Engle-Granger coint with BH-FDR on training prefix -> Forward Kalman state [alpha_t, beta_t] -> z = e_t / sqrt(Q_t)."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("sector_map", "has_futures_chain")
    warmup_bars = 65
    holding_horizon = "3d-15d pair trade"
    execution_timing = "Discovery strictly on training prefix; Kalman filter advances 1 step per close t -> linked leg scores for open t+1."
    supported_position_modes = ("LONG_ONLY", "INTRADAY", "FUTURES")
    short_leg_policy_applies = True
    output_type = "target"
    explainability_fields = ("pair_id", "hedge_ratio", "spread_z", "coint_q_value")
    failure_conditions = "Cointegration structural breakdown (guarded by rolling re-test hard stop); asymmetric leg liquidity."
    capacity_notes = "Limited by thinner leg ADV and lot-size rounding across hedge ratio."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S04Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del position_mode
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        dates = piv.index.to_list()
        n = len(dates)
        syms = sorted(piv.columns.tolist())

        # Group candidate pairs strictly within identical sector/industry
        by_group: dict[str, list[str]] = {}
        for s in syms:
            by_group.setdefault(smap.get(s, "General"), []).append(s)

        train_end = min(params.train_bars, max(30, n // 2))
        candidates: list[dict[str, Any]] = []
        pvals: list[float] = []

        if n > train_end + 5:
            for grp_name, members in by_group.items():
                for i in range(len(members)):
                    for j in range(i + 1, len(members)):
                        a, b = members[i], members[j]
                        sa = np.log(piv[a].iloc[:train_end].to_numpy(dtype=float))
                        sb = np.log(piv[b].iloc[:train_end].to_numpy(dtype=float))
                        ok = np.isfinite(sa) & np.isfinite(sb)
                        if ok.sum() < 25:
                            continue
                        sa_v, sb_v = sa[ok], sb[ok]
                        if float(np.std(sa_v)) <= 1e-12 or float(np.std(sb_v)) <= 1e-12:
                            continue
                        try:
                            _, pv, _ = coint(sa_v, sb_v)
                        except ValueError:
                            pv = 1.0
                        norm_dist = float(np.mean(((sa_v - sa_v[0]) - (sb_v - sb_v[0])) ** 2))
                        candidates.append({"a": a, "b": b, "group": grp_name, "p": float(pv), "dist": norm_dist})
                        pvals.append(float(pv))

        qvals = benjamini_hochberg_fdr(pvals)
        selected_pairs: list[dict[str, Any]] = []
        used_syms: set[str] = set()
        for cand, qv in sorted(zip(candidates, qvals), key=lambda item: (item[1], item[0]["dist"])):
            if qv <= params.fdr_alpha and cand["a"] not in used_syms and cand["b"] not in used_syms:
                selected_pairs.append({**cand, "q_value": qv})
                used_syms.add(cand["a"])
                used_syms.add(cand["b"])

        # Initialize cumulative score arrays (per timestamp, symbol) -> zero when no active pairs
        scores: dict[tuple[Any, str], float] = {(dt, s): 0.0 for dt in dates for s in syms}
        reasons: dict[tuple[Any, str], list[str]] = {(dt, s): ["no_cointegrated_pair"] for dt in dates for s in syms}

        for pair in selected_pairs:
            a, b = pair["a"], pair["b"]
            # Forward-only discrete Kalman filter tracking [intercept, slope] cleanly starting from training prefix
            theta = np.zeros(2, dtype=float)
            P = np.eye(2, dtype=float) * 1.0
            Q = np.eye(2, dtype=float) * params.kalman_q
            R = params.kalman_r
            pos_spread = 0.0

            la = np.log(piv[a].to_numpy(dtype=float))
            lb = np.log(piv[b].to_numpy(dtype=float))
            for t in range(n):
                dt = dates[t]
                if not (math.isfinite(la[t]) and math.isfinite(lb[t])):
                    continue
                F = np.array([1.0, lb[t]], dtype=float)
                # Predict state covariance
                P = P + Q
                y_hat = float(np.dot(F, theta))
                e_t = float(la[t] - y_hat)
                S_t = float(F @ P @ F.T + R)
                z_t = e_t / math.sqrt(max(S_t, 1e-12))
                K = (P @ F) / max(S_t, 1e-12)
                theta = theta + K * e_t
                P = (np.eye(2) - np.outer(K, F)) @ P

                if t < train_end:
                    scores[(dt, a)] = np.nan
                    scores[(dt, b)] = np.nan
                    reasons[(dt, a)] = ["pair_training_warmup"]
                    reasons[(dt, b)] = ["pair_training_warmup"]
                    continue

                # Rolling cointegration hard-stop check strictly on trailing [t - retest_window + 1 : t + 1]
                retest_fail = False
                if t >= params.retest_window and (t - train_end) % 5 == 0:
                    wa = la[t + 1 - params.retest_window : t + 1]
                    wb = lb[t + 1 - params.retest_window : t + 1]
                    ok = np.isfinite(wa) & np.isfinite(wb)
                    if ok.sum() >= 20:
                        try:
                            _, pv_cur, _ = coint(wa[ok], wb[ok])
                            if pv_cur > params.retest_p_stop:
                                retest_fail = True
                        except ValueError:
                            pass

                if retest_fail or abs(z_t) >= params.stop_z:
                    pos_spread = 0.0
                    rsn = ["coint_break_stop" if retest_fail else f"stop_z:{z_t:.2f}"]
                else:
                    if abs(z_t) >= params.entry_z:
                        pos_spread = float(-np.sign(z_t))
                    elif abs(z_t) <= params.exit_z:
                        pos_spread = 0.0
                    rsn = [f"pair:{a}/{b}", f"z:{z_t:.2f}", f"beta:{theta[1]:.2f}"]

                beta_h = max(0.1, min(5.0, abs(float(theta[1]))))
                scores[(dt, a)] = float(pos_spread)
                scores[(dt, b)] = float(-pos_spread * beta_h)
                reasons[(dt, a)] = rsn
                reasons[(dt, b)] = rsn

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {"discovered_pairs": selected_pairs}
