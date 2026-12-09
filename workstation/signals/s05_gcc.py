"""S05 — Group/Cluster Contagion (GCC)."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
import statsmodels.api as sm
from pydantic import BaseModel, Field

from .base import StrategyPlugin, benjamini_hochberg_fdr, extract_sector_map


class S05Parameters(BaseModel):
    max_lag: int = Field(5, ge=1, le=10)
    train_window: int = Field(90, ge=30, le=252)
    shock_sigma: float = Field(2.0, ge=1.0, le=5.0)
    follower_caught_up_sigma: float = Field(1.0, ge=0.25, le=3.0)
    fdr_alpha: float = Field(0.20, ge=0.01, le=0.50)


class S05GroupClusterContagion(StrategyPlugin):
    strategy_id = "S05"
    name = "Group / Cluster Contagion"
    version = "1.0.0"
    params_schema = S05Parameters
    search_space: ClassVar[dict[str, Any]] = {"shock_sigma": [1.5, 2.0, 2.5], "max_lag": [3, 5]}
    hypothesis = "Conglomerate and supply-chain followers react with a multi-day lag to abnormal idiosyncratic shocks in group bellwethers."
    economic_rationale = "Lower-liquidity group affiliates reprice slower than flagship index members when a group-wide credit or order shock occurs."
    formulas = "abn_r = r - beta_mkt * r_mkt; trigger follower if leader |abn_r| >= shock_sigma * sigma_L and lagged follower response passes BH-FDR."
    required_datasets = ("ohlcv", "multi_symbol")
    optional_datasets = ("business_groups", "sector_map")
    warmup_bars = 50
    holding_horizon = "1d-5d contagion catch-up"
    execution_timing = "Leader abnormal shocks evaluated at close t; un-repriced followers traded at open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "target"
    explainability_fields = ("cluster_leader", "leader_shock_sigma", "follower_caught_up", "adjusted_p_value")
    failure_conditions = "Common market/sector shocks misinterpreted as contagion (mitigated via abnormal market-adjusted returns)."
    capacity_notes = "Smaller group affiliates often have lower ADV."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S05Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        del position_mode
        opt = optional_data or {}
        smap = extract_sector_map(bars, opt)
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        vol_piv = bars.pivot_table(index="timestamp", columns="symbol", values="volume").sort_index()
        rets = piv.pct_change(fill_method=None)
        mkt_r = rets.mean(axis=1)
        dates = piv.index.to_list()
        n = len(dates)
        syms = sorted(piv.columns.tolist())

        # Compute causal abnormal returns per stock (rolling beta on strictly past [0..t-1]!)
        abn_rets = pd.DataFrame(index=piv.index, columns=syms, dtype=float)
        for s in syms:
            arr_s = rets[s].to_numpy(dtype=float)
            arr_m = mkt_r.to_numpy(dtype=float)
            ab = np.full(n, np.nan)
            for t in range(1, n):
                if t >= 20:
                    ys = arr_s[max(1, t - 60) : t]
                    xs = arr_m[max(1, t - 60) : t]
                    ok = np.isfinite(ys) & np.isfinite(xs)
                    if ok.sum() >= 10 and float(np.var(xs[ok])) > 1e-12:
                        beta = float(np.cov(xs[ok], ys[ok])[0, 1] / np.var(xs[ok], ddof=1))
                    else:
                        beta = 1.0
                else:
                    beta = 1.0
                if math.isfinite(arr_s[t]) and math.isfinite(arr_m[t]):
                    ab[t] = arr_s[t] - beta * arr_m[t]
            abn_rets[s] = ab

        # Determine group definitions (explicit business_groups or training-only highest-volume leader per sector)
        groups = opt.get("business_groups")
        train_w = min(params.train_window, max(30, n // 2))
        cluster_links: list[tuple[str, str, str]] = []  # (group_name, leader, follower)
        if isinstance(groups, dict) and groups:
            for gname, spec in groups.items():
                ldr = str(spec["leader"])
                for mem in spec.get("members", []):
                    if str(mem) != ldr and ldr in syms and str(mem) in syms:
                        cluster_links.append((gname, ldr, str(mem)))
        else:
            # Select leader within each sector using initial training ADV ONLY (never future ADV!)
            by_sec: dict[str, list[str]] = {}
            for s in syms:
                by_sec.setdefault(smap.get(s, "General"), []).append(s)
            for sec, members in by_sec.items():
                if len(members) < 2:
                    continue
                adv_tr = vol_piv[members].iloc[:train_w].mean()
                ldr = str(adv_tr.idxmax())
                for mem in members:
                    if mem != ldr:
                        cluster_links.append((sec, ldr, mem))

        # Test lagged follower response with BH-FDR on training prefix & rolling refit
        scores: dict[tuple[Any, str], float] = {(dt, s): 0.0 for dt in dates for s in syms}
        reasons: dict[tuple[Any, str], list[str]] = {(dt, s): ["no_contagion_trigger"] for dt in dates for s in syms}
        validated_links: dict[tuple[str, str], dict[str, Any]] = {}

        for t in range(n):
            dt = dates[t]
            if t < train_w:
                for s in syms:
                    scores[(dt, s)] = np.nan
                    reasons[(dt, s)] = ["warmup_contagion"]
                continue

            if (t - train_w) % 15 == 0:
                w0 = max(1, t + 1 - params.train_window)
                pvals: list[float] = []
                cands: list[dict[str, Any]] = []
                for gname, ldr, fol in cluster_links:
                    xl = abn_rets[ldr].iloc[w0 : t + 1].to_numpy(dtype=float)
                    yf = abn_rets[fol].iloc[w0 : t + 1].to_numpy(dtype=float)
                    for lag in range(1, params.max_lag + 1):
                        if len(xl) <= lag + 12:
                            continue
                        x_v, y_v = xl[:-lag], yf[lag:]
                        ok = np.isfinite(x_v) & np.isfinite(y_v)
                        if ok.sum() < 15 or float(np.std(x_v[ok])) <= 1e-12 or float(np.std(y_v[ok])) <= 1e-12:
                            continue
                        mod = sm.OLS(y_v[ok], sm.add_constant(x_v[ok])).fit()
                        beta = float(mod.params[1])
                        pv = float(mod.pvalues[1]) if beta > 0 else 1.0
                        cands.append({"group": gname, "leader": ldr, "follower": fol, "lag": lag, "beta": beta, "p": pv})
                        pvals.append(pv)
                qvals = benjamini_hochberg_fdr(pvals)
                validated_links = {}
                for c, qv in zip(cands, qvals):
                    if qv <= params.fdr_alpha and c["beta"] > 0:
                        k = (c["leader"], c["follower"])
                        if k not in validated_links or qv < validated_links[k]["q_value"]:
                            validated_links[k] = {**c, "q_value": qv}

            # Evaluate leader shocks and follower catch-up without double-counting multiple leaders
            for s in syms:
                trig_contribs: list[float] = []
                trig_reasons: list[str] = []
                for (ldr, fol), link in validated_links.items():
                    if fol != s:
                        continue
                    lag = link["lag"]
                    sh_idx = t + 1 - lag
                    if sh_idx < 20:
                        continue
                    hist_l = abn_rets[ldr].iloc[sh_idx - 20 : sh_idx].dropna()
                    hist_f = abn_rets[fol].iloc[sh_idx - 20 : sh_idx].dropna()
                    sig_l = float(hist_l.std(ddof=1)) if len(hist_l) >= 5 else 0.0
                    sig_f = float(hist_f.std(ddof=1)) if len(hist_f) >= 5 else 0.0
                    sh_l = float(abn_rets[ldr].iloc[sh_idx]) if pd.notna(abn_rets[ldr].iloc[sh_idx]) else 0.0
                    cum_f = float(abn_rets[fol].iloc[sh_idx : t + 1].sum())
                    if sig_l > 1e-12 and abs(sh_l) >= params.shock_sigma * sig_l:
                        # Only trigger if follower hasn't already caught up in direction of shock
                        caught_up = sig_f > 1e-12 and (cum_f * np.sign(sh_l)) >= params.follower_caught_up_sigma * sig_f
                        if not caught_up:
                            trig_contribs.append(float(link["beta"] * sh_l * 100.0))
                            trig_reasons.append(f"{ldr}->L{lag}:q={link['q_value']:.3f}")
                if trig_contribs:
                    scores[(dt, s)] = float(np.mean(trig_contribs))
                    reasons[(dt, s)] = trig_reasons

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [reasons[(dt, sym)] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {"validated_links": list(validated_links.values())}
