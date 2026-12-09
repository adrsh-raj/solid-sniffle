"""S20 — Meta-Strategy Allocator (MSA) consuming independent OOS sleeves, shrunk IC, ERC & S09 regime."""
from __future__ import annotations

import math
from typing import Any, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field
from sklearn.covariance import LedoitWolf

from .base import StrategyPlugin, clean_optional_float
from .s09_vrs import S09Parameters, S09VolatilityRegimeSwitcher


class S20Parameters(BaseModel):
    cov_window: int = Field(45, ge=15, le=252)
    ic_shrinkage: float = Field(0.50, ge=0.0, le=1.0)
    max_risk_share: float = Field(0.50, ge=0.10, le=1.0)
    rebalance_every: int = Field(5, ge=1, le=60)
    zero_negative_ic: bool = True


def _risk_parity_with_cap(
    cov: np.ndarray,
    ic_scores: np.ndarray,
    max_risk_share: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute shrunk-IC-tilted ERC weights with iterative risk-share cap enforcement."""
    k = cov.shape[0]
    if k == 0:
        return np.array([]), np.array([])
    if k == 1:
        return np.array([1.0]), np.array([1.0])

    # Positive IC tilts scale inverse-vol risk budget before ERC iteration
    active_mask = ic_scores > 0.0
    if not active_mask.any():
        return np.zeros(k, dtype=float), np.zeros(k, dtype=float)

    sub_idx = np.where(active_mask)[0]
    m = len(sub_idx)
    sub_cov = cov[np.ix_(sub_idx, sub_idx)]
    # Ensure strict positive-definite covariance
    sub_cov = sub_cov + np.eye(m) * 1e-8
    inv_vol = 1.0 / np.sqrt(np.maximum(np.diag(sub_cov), 1e-10))
    tilt = np.maximum(ic_scores[sub_idx], 1e-4)
    w_sub = inv_vol * tilt
    w_sub /= np.sum(w_sub)

    eff_cap = max(max_risk_share, 1.0 / m + 1e-6)
    # Fixed-point cyclical scaling for Risk Parity + cap enforcement on risk contributions
    for _ in range(40):
        sig_w = sub_cov @ w_sub
        port_var = float(w_sub @ sig_w)
        if port_var <= 1e-14:
            break
        rc = (w_sub * sig_w) / port_var
        for j in range(m):
            if rc[j] > eff_cap:
                w_sub[j] *= math.sqrt(eff_cap / rc[j])
        w_sub = np.maximum(w_sub, 1e-6)
        w_sub /= np.sum(w_sub)

    sig_w = sub_cov @ w_sub
    port_var = float(w_sub @ sig_w)
    rc_sub = (w_sub * sig_w) / port_var if port_var > 1e-14 else np.full(m, 1.0 / m)

    w_full = np.zeros(k, dtype=float)
    rc_full = np.zeros(k, dtype=float)
    w_full[sub_idx] = w_sub
    rc_full[sub_idx] = rc_sub
    return w_full, rc_full


class S20MetaStrategyAllocator(StrategyPlugin):
    strategy_id = "S20"
    name = "Meta-Strategy Allocator"
    version = "1.0.0"
    params_schema = S20Parameters
    search_space: ClassVar[dict[str, Any]] = {"ic_shrinkage": [0.25, 0.50, 0.75], "max_risk_share": [0.40, 0.50]}
    hypothesis = "Dynamically combining orthogonal strategy sleeves via shrunk trailing IC, Ledoit-Wolf risk parity, and S09 regime gating improves risk-adjusted return over static equal weight."
    economic_rationale = "Allocator penalizes unstable/overcrowded sleeves while capping concentration of portfolio variance in any single strategy."
    formulas = "IC_shrunk = (1-lam)*IC_k + lam*mean(IC); w_t = capped_ERC(LedoitWolf(R_{<=t}), max(0, IC_shrunk)); composite_score_t = sum_k w_{k,t} * score_{k,t}."
    required_datasets = ("ohlcv",)
    optional_datasets = ("sleeve_returns", "sleeve_ic", "s09_regime_series")
    warmup_bars = 50
    holding_horizon = "5d-20d meta allocation"
    execution_timing = "Weights computed purely from matured trailing sleeve OOS returns/ICs <= t-1 + S09 state; allocates across assets/sleeves at open t+1."
    supported_position_modes = ("LONG_ONLY", "FUTURES")
    output_type = "sleeve"
    explainability_fields = ("allocation_weights", "marginal_risk_shares", "meta_vs_equal_return")
    failure_conditions = "Correlated crisis drawdowns across all sleeves; negative IC shrinks active weights cleanly toward zero."
    capacity_notes = "Governed by minimum capacity across underlying allocated sleeves."

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: S20Parameters,
        optional_data: dict[str, Any] | None = None,
        position_mode: str = "LONG_ONLY",
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        opt = optional_data or {}
        piv = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
        dates = piv.index.to_list()
        n = len(dates)
        syms = sorted(piv.columns.tolist())

        # Consume supplied independent OOS sleeve return streams OR derive independent causal sleeve signals from bars
        ext_ret = opt.get("sleeve_returns")
        ext_ic = opt.get("sleeve_ic")
        sleeve_signal_dfs: dict[str, pd.DataFrame] = {}

        if isinstance(ext_ret, pd.DataFrame) and not ext_ret.empty:
            def _norm_panel(df_in: pd.DataFrame) -> pd.DataFrame:
                df_c = df_in.copy()
                if "timestamp" in df_c.columns:
                    ts = pd.to_datetime(df_c["timestamp"])
                    df_c["timestamp"] = ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
                    df_c = df_c.set_index("timestamp").sort_index()
                return df_c.reindex(piv.index)

            ret_df = _norm_panel(ext_ret)
            sleeves = sorted(ret_df.columns.tolist())
            ret_df = ret_df[sleeves].apply(pd.to_numeric, errors="coerce")
            if isinstance(ext_ic, pd.DataFrame) and not ext_ic.empty:
                ic_raw_df = _norm_panel(ext_ic)
                for c in sleeves:
                    if c not in ic_raw_df.columns:
                        ic_raw_df[c] = 0.0
                ic_df = ic_raw_df[sleeves].apply(pd.to_numeric, errors="coerce").ffill()
            else:
                ic_df = None
        else:
            # Generate independent sleeve signals strictly causally from active strategies S01, S03, S13, S19
            from .s01_srsr import S01SectorRelativeStrength
            from .s03_snrr import S03SectorNeutralResidualReversion
            from .s13_msvt import S13MultiSpeedTrend
            from .s19_tqml import S19TechnicalQualityMomentumLowVol

            active_plugins = [
                S01SectorRelativeStrength(),
                S03SectorNeutralResidualReversion(),
                S13MultiSpeedTrend(),
                S19TechnicalQualityMomentumLowVol(),
            ]
            # Filter out cross-sectional plugins if universe has < 2 stocks
            if len(syms) < 2:
                active_plugins = [S13MultiSpeedTrend()]

            ret_dict: dict[str, pd.Series] = {}
            ic_dict: dict[str, pd.Series] = {}

            for plug in active_plugins:
                res = plug.transform(bars, optional_data=opt, position_mode=position_mode)
                if not res["available"]:
                    continue
                sf = res["signals"]
                piv_sc = sf.pivot_table(index="timestamp", columns="symbol", values="normalised_score").reindex(piv.index)
                sleeve_signal_dfs[plug.strategy_id] = piv_sc
                # Causal sleeve return = cross-sectional weighted normalized signal[t-1] * return[t]
                w_mat = piv_sc.shift(1)
                denom = w_mat.abs().sum(axis=1).replace(0.0, np.nan)
                w_norm = w_mat.div(denom, axis=0).fillna(0.0)
                realized_day_r = (piv / piv.shift(1) - 1.0).fillna(0.0)
                ret_dict[plug.strategy_id] = (w_norm * realized_day_r).sum(axis=1)
                # Matured trailing daily IC correlation between score[t-1] and realized return[t]
                ic_s = []
                for idx_t in range(len(dates)):
                    if idx_t < 2 or len(syms) < 2:
                        ic_s.append(np.nan)
                        continue
                    s_v = piv_sc.iloc[idx_t - 1].to_numpy(dtype=float)
                    r_v = realized_day_r.iloc[idx_t].to_numpy(dtype=float)
                    ok = np.isfinite(s_v) & np.isfinite(r_v)
                    if ok.sum() >= 2 and np.std(s_v[ok]) > 1e-12 and np.std(r_v[ok]) > 1e-12:
                        ic_s.append(float(np.corrcoef(s_v[ok], r_v[ok])[0, 1]))
                    else:
                        ic_s.append(0.0)
                ic_dict[plug.strategy_id] = pd.Series(ic_s, index=piv.index)

            ret_df = pd.DataFrame(ret_dict, index=piv.index)
            ic_df = pd.DataFrame(ic_dict, index=piv.index)
            sleeves = sorted(ret_df.columns.tolist())

        if not sleeves:
            raise ValueError("S20 requires at least one available underlying strategy sleeve")

        # Obtain S09 forward-filtered regime weighting if universe >= 1
        s09_series = opt.get("s09_regime_series")
        if not s09_series and n >= 65:
            s09_res = S09VolatilityRegimeSwitcher().transform(
                bars,
                S09Parameters(min_train_bars=max(30, min(60, n // 3))),
                optional_data=opt,
            )
            s09_series = s09_res["diagnostics"].get("regime_series", [])
        regime_by_ts = {pd.Timestamp(r["timestamp"]): r for r in (s09_series or [])}

        # Enforce max_risk_share feasibility check explicitly when requested < 1/K
        k_sleeves = len(sleeves)
        infeasible_cap = k_sleeves >= 2 and (params.max_risk_share * k_sleeves < 1.0 - 1e-9)

        alloc_history: list[dict[str, Any]] = []
        meta_rets: list[float] = []
        eq_rets: list[float] = []
        cur_w = np.full(k_sleeves, 1.0 / k_sleeves, dtype=float)
        cur_rc = np.full(k_sleeves, 1.0 / k_sleeves, dtype=float)
        cov_w = min(params.cov_window, max(15, n // 3))

        scores_by_dt_sym: dict[tuple[Any, str], tuple[float, list[str]]] = {}

        for t, dt in enumerate(dates):
            if t < cov_w + 1:
                for s in syms:
                    scores_by_dt_sym[(dt, s)] = (np.nan, ["warmup_meta_allocator"])
                continue

            if (t - cov_w) % params.rebalance_every == 0:
                # Covariance strictly on matured returns [t - cov_w : t] (exclusive of t -> zero same-day peek!)
                r_tr = ret_df.iloc[t - cov_w : t].fillna(0.0).to_numpy(dtype=float)
                try:
                    cov_mat = LedoitWolf().fit(r_tr).covariance_
                except (ValueError, np.linalg.LinAlgError):
                    cov_mat = np.cov(r_tr.T, ddof=1) if k_sleeves > 1 else np.array([[float(np.var(r_tr, ddof=1))]])
                cov_mat = np.atleast_2d(cov_mat)

                if ic_df is not None:
                    ic_raw = np.nan_to_num(ic_df.iloc[t - cov_w : t].mean().to_numpy(dtype=float), nan=0.0)
                else:
                    # Infer trailing Sharpe-like proxy on matured window if external returns supplied without IC
                    sd_tr = np.maximum(np.std(r_tr, axis=0, ddof=1), 1e-6)
                    ic_raw = np.mean(r_tr, axis=0) / sd_tr

                grand_ic = float(np.mean(ic_raw)) if len(ic_raw) else 0.0
                shrunk_ic = (1.0 - params.ic_shrinkage) * ic_raw + params.ic_shrinkage * grand_ic
                if params.zero_negative_ic:
                    shrunk_ic = np.where((ic_raw <= 0.0) | (shrunk_ic <= 0.0), 0.0, shrunk_ic)

                # Apply optional S09 regime gate between trend sleeves (S01/S13) and reversion sleeves (S03)
                reg = regime_by_ts.get(pd.Timestamp(dt))
                if reg and reg.get("trend_weight") is not None:
                    tw = float(reg["trend_weight"])
                    rw = float(reg["reversion_weight"])
                    for idx_s, s_name in enumerate(sleeves):
                        if s_name in ("S01", "S13"):
                            shrunk_ic[idx_s] *= (0.5 + tw)
                        elif s_name in ("S03", "S06", "S11"):
                            shrunk_ic[idx_s] *= (0.5 + rw)

                cur_w, cur_rc = _risk_parity_with_cap(cov_mat, shrunk_ic, params.max_risk_share)

            day_r_vec = ret_df.iloc[t].fillna(0.0).to_numpy(dtype=float)
            meta_rets.append(float(np.dot(cur_w, day_r_vec)))
            eq_rets.append(float(np.mean(day_r_vec)))
            alloc_history.append({
                "timestamp": str(dt),
                "weights": {s_id: clean_optional_float(w) for s_id, w in zip(sleeves, cur_w)},
                "risk_shares": {s_id: clean_optional_float(rc) for s_id, rc in zip(sleeves, cur_rc)},
            })

            # Combine underlying sleeve asset scores into instrument-level composite target
            if sleeve_signal_dfs:
                for s in syms:
                    comp_val = 0.0
                    for idx_s, s_id in enumerate(sleeves):
                        sc_s = sleeve_signal_dfs[s_id].loc[dt, s] if (dt in sleeve_signal_dfs[s_id].index and s in sleeve_signal_dfs[s_id].columns) else 0.0
                        if pd.notna(sc_s):
                            comp_val += float(cur_w[idx_s] * float(sc_s))
                    if position_mode == "LONG_ONLY":
                        comp_val = max(0.0, comp_val)
                    scores_by_dt_sym[(dt, s)] = (comp_val, [f"{s_id}:{w:.2f}" for s_id, w in zip(sleeves, cur_w)])
            else:
                gross_meta = float(np.sum(np.abs(cur_w)))
                for s in syms:
                    scores_by_dt_sym[(dt, s)] = (gross_meta, [f"{s_id}:{w:.2f}" for s_id, w in zip(sleeves, cur_w)])

        meta_cum = float(np.prod(1.0 + np.array(meta_rets)) - 1.0) if meta_rets else 0.0
        eq_cum = float(np.prod(1.0 + np.array(eq_rets)) - 1.0) if eq_rets else 0.0

        out = bars[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
        out["raw_score"] = [scores_by_dt_sym[(dt, sym)][0] for dt, sym in zip(out["timestamp"], out["symbol"])]
        out["eligible"] = out["raw_score"].notna()
        out["reason_codes"] = [scores_by_dt_sym[(dt, sym)][1] for dt, sym in zip(out["timestamp"], out["symbol"])]
        return out, {
            "sleeves": sleeves,
            "max_risk_share_infeasible": infeasible_cap,
            "meta_cumulative_return": clean_optional_float(meta_cum),
            "equal_weight_cumulative_return": clean_optional_float(eq_cum),
            "allocation_history": alloc_history[-25:],
            "latest_weights": alloc_history[-1]["weights"] if alloc_history else {},
            "latest_risk_shares": alloc_history[-1]["risk_shares"] if alloc_history else {},
        }
