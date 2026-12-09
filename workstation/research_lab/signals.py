"""Causal signal frame standardization, preprocessing transforms, and execution-aligned forward returns."""
from __future__ import annotations

import json
import math
from typing import Any, Literal

import numpy as np
import pandas as pd
from scipy.stats import norm, rankdata

PreprocessStep = Literal["winsorise", "z_score", "rank_normalise", "sector_neutralise"]
ForwardReturnBasis = Literal["next_open_to_close", "next_open_to_next_open"]


def clean_float(val: float | None) -> float | None:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def build_signal_frame(
    df: pd.DataFrame,
    *,
    strategy_id: str,
    strategy_version: str = "1.0",
    dataset_hash: str = "",
    model_fit_id: str = "stateless",
    score_col: str = "raw_score",
    sector_map: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Standardize a dataframe into canonical institutional SignalFrame observations.

    Missing (`NaN`) scores remain `NaN` with `eligible=False` and an explicit reason code;
    they are never silently replaced with 0.0.
    """
    required = {"timestamp", "symbol"}
    if not required.issubset(df.columns) or score_col not in df.columns:
        raise ValueError(f"Signal input requires columns {sorted(required | {score_col})}")

    out = df.copy()
    ts = pd.to_datetime(out["timestamp"], errors="raise")
    out["timestamp"] = (
        ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
    )
    out["symbol"] = out["symbol"].astype(str).str.strip()
    if "instrument_id" not in out.columns:
        out["instrument_id"] = out["symbol"]
    if "available_at" not in out.columns:
        out["available_at"] = out["timestamp"]
    else:
        av = pd.to_datetime(out["available_at"], errors="raise")
        out["available_at"] = (
            av.dt.tz_localize("Asia/Kolkata") if av.dt.tz is None else av.dt.tz_convert("Asia/Kolkata")
        )

    out["raw_score"] = pd.to_numeric(out[score_col], errors="coerce").astype(float)
    out.loc[~np.isfinite(out["raw_score"]), "raw_score"] = np.nan

    if "normalised_score" not in out.columns:
        out["normalised_score"] = out["raw_score"]
    else:
        out["normalised_score"] = pd.to_numeric(out["normalised_score"], errors="coerce").astype(float)
        out.loc[~np.isfinite(out["normalised_score"]), "normalised_score"] = np.nan

    if "sector" not in out.columns:
        out["sector"] = out["symbol"].map(sector_map or {}).fillna("UNKNOWN")

    if "eligible" in out.columns:
        user_elig = out["eligible"].astype(bool)
    else:
        user_elig = pd.Series(True, index=out.index)

    has_score = out["raw_score"].notna()
    out["eligible"] = user_elig & has_score

    if "reason_codes" in out.columns:
        existing_reasons = out["reason_codes"].tolist()
    else:
        existing_reasons = [[] for _ in range(len(out))]

    cleaned_reasons: list[str] = []
    for is_ok, has_sc, prev in zip(out["eligible"].tolist(), has_score.tolist(), existing_reasons):
        codes = list(prev) if isinstance(prev, (list, tuple)) else ([prev] if isinstance(prev, str) and prev else [])
        if not has_sc and "missing_score" not in codes:
            codes.append("missing_score")
        elif not is_ok and not codes:
            codes.append("ineligible")
        elif is_ok and not codes:
            codes.append("ok")
        cleaned_reasons.append(json.dumps(codes))

    out["reason_codes"] = cleaned_reasons
    out["strategy_id"] = strategy_id
    out["strategy_version"] = strategy_version
    out["dataset_hash"] = dataset_hash
    out["model_fit_id"] = model_fit_id
    return out.sort_values(["timestamp", "symbol"]).reset_index(drop=True)


def apply_signal_pipeline(
    signal_df: pd.DataFrame,
    steps: list[PreprocessStep] | None = None,
    *,
    winsor_limits: tuple[float, float] = (0.01, 0.99),
    min_cross_section: int = 3,
) -> pd.DataFrame:
    """Apply strictly causal transformations (per-date cross-sectional or trailing single-asset).

    Never reads future rows when normalizing at timestamp t. Missing/ineligible rows stay NaN.
    """
    out = signal_df.copy()
    if not steps:
        return out

    scores = out["normalised_score"].astype(float).copy()
    is_cross_section = int(out["symbol"].nunique()) >= min_cross_section

    if is_cross_section:
        scores_arr = scores.to_numpy(dtype=float, copy=True)
        elig_arr = out["eligible"].to_numpy(dtype=bool, copy=True)
        sec_arr = out["sector"].to_numpy()
        pos_groups = list(out.groupby("timestamp", sort=True).indices.values())
        for step in steps:
            if step not in ("winsorise", "z_score", "rank_normalise", "sector_neutralise"):
                raise ValueError(f"Unknown preprocessing step: {step}")
            for grp_pos in pos_groups:
                mask = elig_arr[grp_pos] & np.isfinite(scores_arr[grp_pos])
                vpos = grp_pos[mask]
                if len(vpos) < 2:
                    continue
                vals = scores_arr[vpos]
                if step == "winsorise":
                    lo, hi = np.quantile(vals, [winsor_limits[0], winsor_limits[1]])
                    scores_arr[vpos] = np.clip(vals, lo, hi)
                elif step == "z_score":
                    sd = float(np.std(vals, ddof=1))
                    if sd > 1e-12:
                        scores_arr[vpos] = (vals - float(np.mean(vals))) / sd
                    else:
                        scores_arr[vpos] = np.nan
                        elig_arr[vpos] = False
                elif step == "rank_normalise":
                    ranks = rankdata(vals, method="average")
                    u = ranks / (len(ranks) + 1.0)
                    scores_arr[vpos] = norm.ppf(np.clip(u, 1e-4, 1.0 - 1e-4))
                elif step == "sector_neutralise":
                    secs = sec_arr[vpos]
                    out_vals = vals.copy()
                    for s_val in np.unique(secs):
                        smask = secs == s_val
                        out_vals[smask] = vals[smask] - float(np.mean(vals[smask]))
                    scores_arr[vpos] = out_vals
        scores = pd.Series(scores_arr, index=out.index)
        out["eligible"] = pd.Series(elig_arr, index=out.index)
    else:
        for step in steps:
            # Time-series mode: causal expanding statistics up to current timestamp t only
            for grp_idx in out.groupby("symbol", sort=False).groups.values():
                ordered_idx = out.loc[grp_idx].sort_values("timestamp").index
                s = scores.loc[ordered_idx]
                if step == "winsorise":
                    lo_s = s.expanding(min_periods=5).quantile(winsor_limits[0])
                    hi_s = s.expanding(min_periods=5).quantile(winsor_limits[1])
                    scores.loc[ordered_idx] = s.clip(lower=lo_s, upper=hi_s).where(lo_s.notna(), s)
                elif step == "z_score":
                    mu = s.expanding(min_periods=3).mean()
                    sd = s.expanding(min_periods=3).std(ddof=1)
                    scores.loc[ordered_idx] = np.where(sd > 1e-12, (s - mu) / sd, np.nan)
                elif step == "rank_normalise":
                    # Expanding causal percentile rank mapped to [-1, 1]
                    vals = s.to_numpy(dtype=float)
                    res = np.full(len(vals), np.nan)
                    for i in range(len(vals)):
                        if not math.isfinite(vals[i]):
                            continue
                        hist = vals[: i + 1]
                        hist = hist[np.isfinite(hist)]
                        if len(hist) >= 3:
                            rk = float(np.sum(hist <= vals[i])) / (len(hist) + 1.0)
                            res[i] = float(norm.ppf(np.clip(rk, 1e-4, 1.0 - 1e-4)))
                    scores.loc[ordered_idx] = res
                elif step == "sector_neutralise":
                    # Single-instrument cannot meaningfully sector-neutralise cross-sectionally
                    pass
                else:
                    raise ValueError(f"Unknown preprocessing step: {step}")

    out["normalised_score"] = scores
    out["eligible"] = out["eligible"] & out["normalised_score"].notna()
    return out


def compute_forward_returns(
    bars: pd.DataFrame,
    horizons: tuple[int, ...] = (1, 2, 5, 10, 20),
    *,
    basis: ForwardReturnBasis = "next_open_to_close",
) -> pd.DataFrame:
    """Compute forward returns strictly matching next-open execution at bar t+1.

    A signal observed at bar t close executes at bar t+1 open.
    - `next_open_to_close`: (close[t + h] / open[t + 1]) - 1
    - `next_open_to_next_open`: (open[t + h + 1] / open[t + 1]) - 1
    Returns DataFrame keyed by (timestamp, symbol) with columns `fwd_ret_{h}d` and `period_ret_1d`.
    """
    req = {"timestamp", "symbol", "open", "close"}
    if not req.issubset(bars.columns):
        raise ValueError(f"Bars require {sorted(req)} to compute execution-aligned forward returns")
    df = bars.copy()
    ts = pd.to_datetime(df["timestamp"], errors="raise")
    df["timestamp"] = (
        ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
    )
    df = df.sort_values(["symbol", "timestamp"]).reset_index(drop=True)

    pieces: list[pd.DataFrame] = []
    for sym, grp in df.groupby("symbol", sort=False):
        g = grp.reset_index(drop=True)
        entry_open = g["open"].astype(float).shift(-1)
        valid_entry = entry_open.where(entry_open > 0)
        row_dict: dict[str, Any] = {
            "timestamp": g["timestamp"],
            "symbol": sym,
            # Trailing realized 1d return at decision bar t (causal, for covariance/breadth)
            "realized_ret_1d": g["close"].astype(float).pct_change(fill_method=None),
        }
        # One-session return from t+1 open to t+1 close (used for per-period realized IR)
        row_dict["next_session_ret"] = g["close"].astype(float).shift(-1) / valid_entry - 1.0
        for h in horizons:
            if h < 1:
                raise ValueError("Forward horizon must be >= 1")
            if basis == "next_open_to_close":
                exit_px = g["close"].astype(float).shift(-h)
            elif basis == "next_open_to_next_open":
                exit_px = g["open"].astype(float).shift(-(h + 1))
            else:
                raise ValueError(f"Unknown forward return basis: {basis}")
            row_dict[f"fwd_ret_{h}d"] = (exit_px.where(exit_px > 0) / valid_entry) - 1.0
        pieces.append(pd.DataFrame(row_dict))

    return pd.concat(pieces, ignore_index=True) if pieces else pd.DataFrame()
