"""Canonical strategy plugin contract for Institutional QuantDesk strategies S01–S20."""
from __future__ import annotations

import json
import math
from typing import Any, ClassVar, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel

from ..research_lab.signals import build_signal_frame
from ..schemas import ShortLegPolicy

OutputKind = Literal["rank", "target", "overlay", "sleeve"]


def benjamini_hochberg_fdr(p_values: list[float]) -> list[float]:
    """Return Benjamini-Hochberg adjusted p-values (q-values) preserving input ordering."""
    m = len(p_values)
    if m == 0:
        return []
    arr = np.asarray([1.0 if (p is None or not math.isfinite(float(p))) else float(p) for p in p_values], dtype=float)
    order = np.argsort(arr)
    ranked = arr[order] * m / np.arange(1, m + 1, dtype=float)
    # Enforce monotonicity from largest rank backwards
    q_sorted = np.minimum.accumulate(ranked[::-1])[::-1]
    q_sorted = np.clip(q_sorted, 0.0, 1.0)
    out = np.empty(m, dtype=float)
    out[order] = q_sorted
    return [float(x) for x in out]


def clean_optional_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def normalize_ohlcv(bars: pd.DataFrame) -> pd.DataFrame:
    """Validate and sort multi-symbol OHLCV bars in IST without mutating caller frame."""
    req = {"timestamp", "symbol", "open", "high", "low", "close", "volume"}
    missing = req - set(bars.columns)
    if missing:
        raise ValueError(f"Missing required OHLCV columns: {sorted(missing)}")
    df = bars.copy()
    ts = pd.to_datetime(df["timestamp"], errors="raise")
    df["timestamp"] = ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
    df["symbol"] = df["symbol"].astype(str).str.strip()
    if "instrument_id" not in df.columns:
        df["instrument_id"] = df["symbol"]
    if "available_at" not in df.columns:
        df["available_at"] = df["timestamp"]
    else:
        av = pd.to_datetime(df["available_at"], errors="raise")
        df["available_at"] = av.dt.tz_localize("Asia/Kolkata") if av.dt.tz is None else av.dt.tz_convert("Asia/Kolkata")
    if "in_universe" in df.columns:
        df["in_universe"] = df["in_universe"].fillna(True).astype(bool)
    if "eligibility_reason" in df.columns:
        df["eligibility_reason"] = df["eligibility_reason"].fillna("direct").astype(str)
    if "delisting_recovery" in df.columns:
        df["delisting_recovery"] = pd.to_numeric(df["delisting_recovery"], errors="coerce")
    return df.sort_values(["timestamp", "symbol"]).reset_index(drop=True)


def pivot_universe_mask(
    bars: pd.DataFrame,
    index: pd.Index,
    columns: pd.Index,
) -> pd.DataFrame:
    """Return boolean (timestamp x symbol) matrix aligned to index/columns respecting dated `in_universe`."""
    if "in_universe" not in bars.columns:
        return pd.DataFrame(True, index=index, columns=columns, dtype=bool)
    mp = (
        bars.pivot_table(index="timestamp", columns="symbol", values="in_universe", aggfunc="last")
        .reindex(index=index, columns=columns)
        .fillna(False)
        .astype(bool)
    )
    return mp


def extract_sector_map(
    bars: pd.DataFrame,
    optional_data: dict[str, Any] | None = None,
) -> dict[str, str]:
    opt = optional_data or {}
    smap = dict(opt.get("sector_map") or {})
    if "sector" in bars.columns:
        for sym, sec in zip(bars["symbol"].astype(str), bars["sector"].astype(str)):
            if sym not in smap and sec and sec != "nan":
                smap[sym] = sec
    for sym in bars["symbol"].astype(str).unique():
        if sym not in smap:
            if "BANK" in sym.upper():
                smap[sym] = "Banks"
            elif "IT" in sym.upper():
                smap[sym] = "IT"
            elif "AUTO" in sym.upper():
                smap[sym] = "Auto"
            elif "PHARMA" in sym.upper():
                smap[sym] = "Pharma"
            else:
                smap[sym] = "General"
    return smap


def enforce_short_leg_score_policy(
    score: float | None,
    position_mode: ShortLegPolicy,
    *,
    short_leg_policy_applies: bool,
) -> tuple[float | None, str | None]:
    """Under LONG_ONLY on L/S-capable stock strategies, map negative shorts cleanly or block as zero with tag."""
    if score is None or not math.isfinite(score):
        return None, None
    if short_leg_policy_applies and position_mode == "LONG_ONLY" and score < 0.0:
        return 0.0, "long_only_short_leg_suppressed"
    return float(score), None


def _parse_ist_series(values: pd.Series) -> pd.Series:
    """Parse timestamps individually supporting mixed UTC offsets; naive timestamps mean Asia/Kolkata."""
    ist = "Asia/Kolkata"
    parsed: list[pd.Timestamp] = []
    for raw in values.tolist():
        if raw is None or (isinstance(raw, float) and math.isnan(raw)) or pd.isna(raw):
            parsed.append(pd.NaT)
            continue
        ts = pd.Timestamp(raw)
        if ts.tzinfo is None:
            ts = ts.tz_localize(ist)
        else:
            ts = ts.tz_convert(ist)
        parsed.append(ts)
    return pd.Series(pd.DatetimeIndex(parsed), index=values.index)


def validate_fii_dii_cash_inputs(
    bars: pd.DataFrame,
    optional_data: dict[str, Any] | None = None,
    *,
    min_obs: int = 25,
    max_staleness_days: int = 7,
) -> tuple[bool, str, pd.DataFrame | None]:
    """Validate that fii_dii provides daily INR crore cash flows with publication evidence overlapping bars."""
    opt = optional_data or {}
    raw_fd = opt.get("fii_dii")
    if raw_fd is None or (isinstance(raw_fd, pd.DataFrame) and raw_fd.empty) or (isinstance(raw_fd, (list, dict)) and not raw_fd):
        return False, "fii_dii (daily INR crore cash flows missing)", pd.DataFrame()
    fd = pd.DataFrame(raw_fd) if not isinstance(raw_fd, pd.DataFrame) else raw_fd.copy()
    if fd.empty or "fii_net_cr" not in fd.columns:
        return False, "fii_dii (missing fii_net_cr cash column)", pd.DataFrame()
    if "available_at" not in fd.columns:
        return False, "fii_dii (missing available_at publication evidence)", pd.DataFrame()
    if "unit" in fd.columns:
        units = {str(u).strip().lower() for u in fd["unit"].dropna().unique()}
        if any("contract" in u for u in units):
            return False, "fii_dii (derivatives contracts cannot substitute for INR crore cash flows)", pd.DataFrame()
    if "quality_disposition" in fd.columns:
        fd = fd[~fd["quality_disposition"].astype(str).str.upper().isin(["REFERENCE_ONLY", "QUARANTINED"])].copy()
    if "release_evidence" in fd.columns:
        fd = fd[fd["release_evidence"].astype(str) != "unverified_release_time"].copy()
    if "frequency" in fd.columns:
        fd = fd[fd["frequency"].astype(str).str.lower() == "daily"].copy()
    if fd.empty:
        return False, "fii_dii (no daily verified cash observations; monthly/reference-only rows excluded)", pd.DataFrame()

    date_col = "date" if "date" in fd.columns else ("timestamp" if "timestamp" in fd.columns else None)
    if date_col is None:
        return False, "fii_dii (missing date/timestamp column)", pd.DataFrame()

    fd["fii_net_cr"] = pd.to_numeric(fd["fii_net_cr"], errors="coerce")
    if "dii_net_cr" in fd.columns:
        fd["dii_net_cr"] = pd.to_numeric(fd["dii_net_cr"], errors="coerce")
    fd = fd[fd["fii_net_cr"].notna() & np.isfinite(fd["fii_net_cr"])].copy()
    if fd.empty:
        return False, "fii_dii (all cash values null or non-finite)", pd.DataFrame()

    try:
        fd["flow_date"] = _parse_ist_series(fd[date_col])
        fd["available_at"] = _parse_ist_series(fd["available_at"])
    except Exception:
        return False, "fii_dii (unparseable date or available_at timestamp)", pd.DataFrame()

    fd = fd[fd["flow_date"].notna() & fd["available_at"].notna()].sort_values("available_at").reset_index(drop=True)
    if len(fd) < min_obs:
        return False, f"fii_dii (insufficient daily cash observations: {len(fd)} < {min_obs})", pd.DataFrame()

    # Reject monthly/sparse cadence even when no explicit frequency column was supplied
    unique_fd_dates = fd["flow_date"].dt.normalize().drop_duplicates().sort_values()
    if len(unique_fd_dates) >= 2:
        med_gap_days = float(unique_fd_dates.diff().dropna().dt.total_seconds().median() / 86400.0)
        if med_gap_days > 10.0:
            return False, f"fii_dii (cadence too coarse: median gap {med_gap_days:.1f}d; daily required)", pd.DataFrame()

    if bars is not None and not bars.empty and "timestamp" in bars.columns:
        bar_ts = _parse_ist_series(bars["timestamp"]).dropna().sort_values()
        if not bar_ts.empty:
            bar_min = bar_ts.iloc[0] - pd.Timedelta(days=max_staleness_days)
            bar_max = bar_ts.iloc[-1].tz_convert("Asia/Kolkata").replace(hour=23, minute=59, second=59)
            in_range = fd[(fd["available_at"] >= bar_min) & (fd["available_at"] <= bar_max)]
            if len(in_range) < min_obs:
                return (
                    False,
                    f"fii_dii (daily cash outside/sparse in run window: {len(in_range)} < {min_obs} overlapping observations)",
                    pd.DataFrame(),
                )
    return True, "ok", fd


_FREQ_STALENESS_DAYS: dict[str, int] = {
    "daily": 7,
    "weekly": 14,
    "monthly": 45,
    "annual": 400,
}


def normalize_macro_long(
    raw_macro: Any,
) -> tuple[pd.DataFrame, list[str]]:
    """Normalize wide or long macro DataFrame into canonical long rows preserving per-series available_at."""
    if raw_macro is None or (isinstance(raw_macro, pd.DataFrame) and raw_macro.empty) or (isinstance(raw_macro, (list, dict)) and not raw_macro):
        return pd.DataFrame(), []
    m_df = pd.DataFrame(raw_macro) if not isinstance(raw_macro, pd.DataFrame) else raw_macro.copy()
    if m_df.empty:
        return pd.DataFrame(), []

    if {"series_id", "value"}.issubset(m_df.columns):
        ts_col = "observation_date" if "observation_date" in m_df.columns else ("timestamp" if "timestamp" in m_df.columns else "date")
        if ts_col not in m_df.columns or "available_at" not in m_df.columns:
            return pd.DataFrame(), []
        long_df = m_df.copy()
        long_df["obs_ts"] = _parse_ist_series(long_df[ts_col])
        long_df["avail_ts"] = _parse_ist_series(long_df["available_at"])
        long_df["value"] = pd.to_numeric(long_df["value"], errors="coerce")
        if "quality_disposition" in long_df.columns:
            long_df = long_df[~long_df["quality_disposition"].astype(str).str.upper().isin(["REFERENCE_ONLY", "QUARANTINED"])].copy()
        if "release_evidence" in long_df.columns:
            long_df = long_df[long_df["release_evidence"].astype(str) != "unverified_release_time"].copy()
        long_df = long_df[
            long_df["obs_ts"].notna()
            & long_df["avail_ts"].notna()
            & long_df["value"].notna()
            & np.isfinite(long_df["value"])
        ].copy()
        if long_df.empty:
            return pd.DataFrame(), []
        if "frequency" not in long_df.columns:
            long_df["frequency"] = "daily"
        if "unit" not in long_df.columns:
            long_df["unit"] = ""
        return long_df.sort_values(["series_id", "avail_ts", "obs_ts"]).reset_index(drop=True), sorted(long_df["series_id"].astype(str).unique().tolist())

    # Legacy wide format (e.g. test_p4_strategies): must supply timestamp and available_at
    ts_col = "timestamp" if "timestamp" in m_df.columns else ("date" if "date" in m_df.columns else None)
    if ts_col is None or "available_at" not in m_df.columns:
        return pd.DataFrame(), []
    m_df["obs_ts"] = _parse_ist_series(m_df[ts_col])
    m_df["avail_ts"] = _parse_ist_series(m_df["available_at"])
    value_cols = [c for c in m_df.columns if c not in (ts_col, "available_at", "obs_ts", "avail_ts", "frequency", "unit", "quality_disposition")]
    if not value_cols:
        return pd.DataFrame(), []
    rows: list[dict[str, Any]] = []
    for col in value_cols:
        vals = pd.to_numeric(m_df[col], errors="coerce")
        for o_ts, a_ts, val in zip(m_df["obs_ts"], m_df["avail_ts"], vals):
            if pd.notna(o_ts) and pd.notna(a_ts) and pd.notna(val) and math.isfinite(float(val)):
                rows.append({
                    "series_id": str(col),
                    "obs_ts": o_ts,
                    "avail_ts": a_ts,
                    "value": float(val),
                    "frequency": "daily",
                    "unit": "percent" if any(k in str(col).upper() for k in ("YIELD", "10Y", "RATE")) else "",
                })
    if not rows:
        return pd.DataFrame(), []
    out = pd.DataFrame(rows).sort_values(["series_id", "avail_ts", "obs_ts"]).reset_index(drop=True)
    return out, sorted(out["series_id"].unique().tolist())


def validate_macro_inputs(
    bars: pd.DataFrame,
    optional_data: dict[str, Any] | None = None,
    *,
    min_overlap: int = 15,
) -> tuple[bool, str, pd.DataFrame]:
    """Validate that macro observations have usable PIT availability and overlap with bars."""
    opt = optional_data or {}
    long_df, sids = normalize_macro_long(opt.get("macro"))
    if long_df.empty or not sids:
        return False, "macro (no usable macro observations with valid available_at)", pd.DataFrame()

    if bars is not None and not bars.empty and "timestamp" in bars.columns:
        bar_ts = _parse_ist_series(bars["timestamp"]).dropna().sort_values()
        if not bar_ts.empty:
            bar_min = bar_ts.iloc[0] - pd.Timedelta(days=14)
            bar_max = bar_ts.iloc[-1].tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
            usable_sids: list[str] = []
            for sid in sids:
                sub = long_df[long_df["series_id"] == sid]
                freq = str(sub["frequency"].iloc[0] or "daily").lower()
                if freq not in ("daily", "weekly"):
                    continue
                in_win = sub[(sub["avail_ts"] >= bar_min) & (sub["avail_ts"] <= bar_max)]
                if in_win.empty:
                    continue
                distinct_obs = int(in_win["obs_ts"].dt.tz_convert("Asia/Kolkata").dt.date.nunique())
                max_avail = in_win["avail_ts"].max()
                max_tail_gap = pd.Timedelta(days=21 if freq == "weekly" else 14)
                if distinct_obs >= min_overlap and (bar_max - max_avail) <= max_tail_gap:
                    usable_sids.append(sid)
            if not usable_sids:
                return (
                    False,
                    f"macro (insufficient non-stale daily/weekly macro overlap in run window; required >= {min_overlap} observations)",
                    pd.DataFrame(),
                )
            long_df = long_df[long_df["series_id"].isin(usable_sids)].reset_index(drop=True)
    return True, "ok", long_df


def validate_s14_oi_inputs(
    bars: pd.DataFrame,
    optional_data: dict[str, Any] | None = None,
    *,
    warmup_bars: int = 25,
    vol_window: int = 20,
) -> tuple[bool, str, pd.DataFrame | None]:
    """Validate positive finite contract-aligned OI with expiry/release hygiene for S14."""
    if bars is None or bars.empty:
        return False, "open_interest (no OHLCV bars supplied)", None
    opt = optional_data or {}
    req_len = max(int(warmup_bars), int(vol_window) + 2)

    df = bars.copy()
    df["ts_ist_tmp"] = _parse_ist_series(df["timestamp"])
    df["av_ist_tmp"] = _parse_ist_series(df["available_at"]) if "available_at" in df.columns else df["ts_ist_tmp"]
    if "instrument_id" not in df.columns:
        df["instrument_id"] = df["symbol"].astype(str)

    # Reject pure cash-equity tickers (even if sharing an underlying symbol with an F&O contract)
    is_cash_row = df["instrument_id"].astype(str).str.upper().str.startswith(("NSE_EQ|", "BSE_EQ|", "EQ|"))
    deriv_df = df[~is_cash_row].copy()
    if deriv_df.empty:
        return (
            False,
            "open_interest (cash equity instrument sharing an underlying symbol cannot substitute for derivatives contract OI)",
            None,
        )

    fno_val = opt.get("fno_chain")
    aligned_rows: list[dict[str, Any]] = []

    if fno_val is not None:
        if isinstance(fno_val, dict):
            return False, "open_interest (fno_chain placeholder dict without contract rows is invalid)", None
        if isinstance(fno_val, list):
            if not fno_val or not all(isinstance(r, dict) and r for r in fno_val):
                return False, "open_interest (fno_chain list contains empty or non-contract placeholders)", None
            fdf = pd.DataFrame(fno_val)
        elif isinstance(fno_val, pd.DataFrame):
            if fno_val.empty:
                return False, "open_interest (fno_chain DataFrame is empty)", None
            fdf = fno_val.copy()
        else:
            return False, "open_interest (fno_chain must be a contract DataFrame)", None

        ts_col = "timestamp" if "timestamp" in fdf.columns else ("date" if "date" in fdf.columns else None)
        req_cols = {"symbol", "expiry", "oi", "available_at"}
        missing_cols = req_cols - set(fdf.columns)
        if ts_col is None:
            missing_cols.add("date/timestamp")
        if missing_cols:
            return (
                False,
                f"open_interest (fno_chain missing required contract columns: {', '.join(sorted(missing_cols))})",
                None,
            )

        fdf["f_obs"] = _parse_ist_series(fdf[ts_col]).dt.normalize()
        fdf["f_av"] = _parse_ist_series(fdf["available_at"])
        fdf["f_exp"] = pd.to_datetime(fdf["expiry"], errors="coerce")
        fdf["f_oi"] = pd.to_numeric(fdf["oi"], errors="coerce")
        fdf = fdf[
            fdf["f_obs"].notna()
            & fdf["f_av"].notna()
            & fdf["f_exp"].notna()
            & np.isfinite(fdf["f_oi"])
            & (fdf["f_oi"] > 0.0)
        ].copy()
        if fdf.empty:
            return False, "open_interest (fno_chain contains zero valid positive finite contract OI rows)", None

        bar_syms = set(deriv_df["symbol"].astype(str))
        if not bar_syms.intersection(set(fdf["symbol"].astype(str))):
            return False, "open_interest (fno_chain has no contracts matching bar symbols)", None

        bar_exp_col = "expiry" if "expiry" in deriv_df.columns else None
        for row in deriv_df.to_dict("records"):
            ts_v = row["ts_ist_tmp"]
            sym_v = str(row["symbol"])
            if pd.isna(ts_v):
                continue
            dec_cut = ts_v.tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
            obs_d = ts_v.normalize()
            cand = fdf[(fdf["symbol"].astype(str) == sym_v) & (fdf["f_obs"] == obs_d) & (fdf["f_av"] <= dec_cut)]
            cand = cand[cand["f_exp"].dt.normalize() >= obs_d.tz_localize(None)]
            if bar_exp_col is not None and pd.notna(row.get(bar_exp_col)):
                b_exp = pd.to_datetime(row[bar_exp_col], errors="coerce")
                if pd.notna(b_exp):
                    cand = cand[cand["f_exp"].dt.normalize() == b_exp.normalize()]
            if cand.empty:
                continue
            chosen = cand.sort_values(["f_exp", "f_av"]).iloc[0]
            chg_val = np.nan
            if "chg_oi" in chosen.index and pd.notna(chosen["chg_oi"]):
                try:
                    c_f = float(chosen["chg_oi"])
                    prev_implied = float(chosen["f_oi"]) - c_f
                    if math.isfinite(c_f) and prev_implied > 0.0:
                        chg_val = c_f / prev_implied
                except (TypeError, ValueError):
                    chg_val = np.nan
            aligned_rows.append({
                "timestamp": ts_v,
                "symbol": sym_v,
                "oi": float(chosen["f_oi"]),
                "expiry": chosen["f_exp"].strftime("%Y-%m-%d"),
                "chain_oi_chg": chg_val,
            })
    else:
        if "oi" not in deriv_df.columns:
            return False, "open_interest (neither valid fno_chain nor positive futures bar oi supplied)", None
        deriv_df["oi_num_tmp"] = pd.to_numeric(deriv_df["oi"], errors="coerce")
        exp_col = "expiry" if "expiry" in deriv_df.columns else None
        for row in deriv_df.to_dict("records"):
            ts_v = row["ts_ist_tmp"]
            av_v = row["av_ist_tmp"]
            oi_v = row["oi_num_tmp"]
            if pd.isna(ts_v) or pd.isna(av_v) or pd.isna(oi_v):
                continue
            dec_cut = ts_v.tz_convert("Asia/Kolkata").replace(hour=15, minute=30, second=0)
            if av_v > dec_cut:
                continue
            oi_f = float(oi_v)
            if not (math.isfinite(oi_f) and oi_f > 0.0):
                continue
            exp_v = str(row[exp_col])[:10] if (exp_col and pd.notna(row.get(exp_col))) else "CONTINUOUS"
            aligned_rows.append({
                "timestamp": ts_v,
                "symbol": str(row["symbol"]),
                "oi": oi_f,
                "expiry": exp_v,
                "chain_oi_chg": np.nan,
            })

    if not aligned_rows:
        return False, "open_interest (no valid positive finite contract OI aligned by contract/expiry/release time)", None

    oi_df = pd.DataFrame(aligned_rows).sort_values(["symbol", "timestamp"]).reset_index(drop=True)
    # Require >= req_len valid positive OI observations and >= min same-expiry transitions on at least one symbol
    good_syms: list[str] = []
    out_frames: list[pd.DataFrame] = []
    min_trans = max(5, int(vol_window) // 2)
    for sym, grp in oi_df.groupby("symbol", sort=True):
        g = grp.sort_values("timestamp").copy()
        same_exp = g["expiry"] == g["expiry"].shift(1)
        prev_oi = g["oi"].shift(1)
        comp_chg = np.where(
            same_exp & prev_oi.notna() & (prev_oi > 0.0),
            (g["oi"] - prev_oi) / prev_oi,
            g["chain_oi_chg"],
        )
        g["oi_chg"] = pd.to_numeric(pd.Series(comp_chg, index=g.index), errors="coerce")
        g["expiry_roll"] = (~same_exp) & prev_oi.notna()
        out_frames.append(g)
        if len(g) >= req_len and int(g["oi_chg"].notna().sum()) >= min_trans:
            good_syms.append(str(sym))

    if not good_syms:
        return (
            False,
            f"open_interest (insufficient valid positive same-expiry OI history; required >= {req_len} bars & >= {min_trans} transitions)",
            None,
        )
    merged = pd.concat(out_frames, ignore_index=True)
    return True, "ok", merged


def is_intraday_panel(bars: pd.DataFrame) -> bool:
    if bars.empty:
        return False
    first_sym = str(bars["symbol"].iloc[0])
    sub = bars[bars["symbol"] == first_sym]
    if len(sub) < 2:
        return False
    dates = pd.to_datetime(sub["timestamp"]).dt.date
    return int(dates.nunique()) < len(sub)


class StrategyPlugin:
    """Base contract satisfied by all institutional QuantDesk strategies S01–S20."""

    strategy_id: ClassVar[str]
    name: ClassVar[str]
    version: ClassVar[str] = "1.0.0"
    params_schema: ClassVar[type[BaseModel]]
    search_space: ClassVar[dict[str, list[Any]]] = {}
    hypothesis: ClassVar[str]
    economic_rationale: ClassVar[str]
    formulas: ClassVar[str]
    required_datasets: ClassVar[tuple[str, ...]] = ("ohlcv",)
    optional_datasets: ClassVar[tuple[str, ...]] = ()
    warmup_bars: ClassVar[int] = 20
    holding_horizon: ClassVar[str] = "5d"
    execution_timing: ClassVar[str] = "Signal at bar close t, execute at next bar open t+1"
    supported_position_modes: ClassVar[tuple[ShortLegPolicy, ...]] = ("LONG_ONLY", "FUTURES")
    output_type: ClassVar[OutputKind] = "rank"
    explainability_fields: ClassVar[tuple[str, ...]] = ("raw_score", "reason_codes")
    failure_conditions: ClassVar[str] = ""
    capacity_notes: ClassVar[str] = ""
    short_leg_policy_applies: ClassVar[bool] = False
    implementation_status: ClassVar[Literal["IMPLEMENTED", "PARTIAL", "NOT_DONE"]] = "IMPLEMENTED"

    def __init__(self) -> None:
        self._fitted_state: dict[str, Any] = {}

    def reset(self) -> None:
        self._fitted_state = {}

    def metadata(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "version": self.version,
            "params_schema": self.params_schema.model_json_schema(),
            "search_space": self.search_space,
            "hypothesis": self.hypothesis,
            "economic_rationale": self.economic_rationale,
            "formulas": self.formulas,
            "required_datasets": list(self.required_datasets),
            "optional_datasets": list(self.optional_datasets),
            "warmup_bars": self.warmup_bars,
            "holding_horizon": self.holding_horizon,
            "execution_timing": self.execution_timing,
            "supported_position_modes": list(self.supported_position_modes),
            "output_type": self.output_type,
            "explainability_fields": list(self.explainability_fields),
            "failure_conditions": self.failure_conditions,
            "capacity_notes": self.capacity_notes,
            "short_leg_policy_applies": self.short_leg_policy_applies,
            "implementation_status": self.implementation_status,
        }

    def check_data_availability(
        self,
        bars: pd.DataFrame,
        optional_data: dict[str, Any] | None = None,
        *,
        position_mode: ShortLegPolicy = "LONG_ONLY",
        params: dict[str, Any] | BaseModel | None = None,
    ) -> dict[str, Any]:
        """Separate software readiness from dataset availability with fine-grained readiness states."""
        opt = optional_data or {}
        missing: list[str] = []
        custom_reasons: list[str] = []
        n_syms = 0
        max_sym_bars = 0
        intraday_flag = False
        has_sector = False

        if bars is None or bars.empty:
            missing.append("ohlcv")
        else:
            n_syms = int(bars["symbol"].nunique())
            sym_counts = bars.groupby("symbol").size()
            max_sym_bars = int(sym_counts.max()) if not sym_counts.empty else 0
            intraday_flag = is_intraday_panel(bars)
            has_sector = ("sector" in bars.columns and bars["sector"].notna().any()) or bool(opt.get("sector_map"))

        for req in self.required_datasets:
            if req == "ohlcv":
                continue
            if req == "open_interest":
                p_dict = params.model_dump() if isinstance(params, BaseModel) else (params or {})
                vol_w = int(p_dict.get("vol_window", 20))
                ok_oi, oi_reason, _ = validate_s14_oi_inputs(bars, opt, warmup_bars=self.warmup_bars, vol_window=vol_w)
                if not ok_oi:
                    missing.append("open_interest")
                    custom_reasons.append(oi_reason)
            elif req == "fii_dii":
                p_dict = params.model_dump() if isinstance(params, BaseModel) else (params or {})
                min_fii = int(p_dict.get("min_train_obs", 25))
                ok_fii, fii_reason, _ = validate_fii_dii_cash_inputs(bars, opt, min_obs=min_fii)
                if not ok_fii:
                    missing.append("fii_dii")
                    custom_reasons.append(fii_reason)
            elif req == "macro":
                ok_macro, macro_reason, _ = validate_macro_inputs(bars, opt)
                if not ok_macro:
                    missing.append("macro")
                    custom_reasons.append(macro_reason)
            elif req == "intraday_bars" and not intraday_flag:
                missing.append("intraday_bars")
            elif req == "multi_symbol" and n_syms < 2:
                missing.append("multi_symbol_universe")
            elif req == "universe_constituents" and n_syms < 4:
                missing.append("universe_constituents")
            elif req not in ("open_interest", "fii_dii", "macro", "intraday_bars", "multi_symbol", "universe_constituents"):
                val = opt.get(req)
                if val is None or (isinstance(val, pd.DataFrame) and val.empty) or (isinstance(val, (list, dict)) and not val):
                    missing.append(req)

        if position_mode == "INTRADAY" and not intraday_flag:
            missing.append("intraday_bars")
        elif position_mode == "FUTURES" and not opt.get("has_futures_chain"):
            p_dict = params.model_dump() if isinstance(params, BaseModel) else (params or {})
            vol_w = int(p_dict.get("vol_window", 20))
            ok_fut_oi, _, _ = validate_s14_oi_inputs(bars, opt, warmup_bars=self.warmup_bars, vol_window=vol_w)
            if not ok_fut_oi:
                missing.append("fno_chain")

        missing = list(dict.fromkeys(missing))
        insufficient_hist = bars is not None and not bars.empty and max_sym_bars < int(self.warmup_bars)

        if "ohlcv" in missing:
            readiness_state = "NEEDS_OPTIONAL_DATA"
            reason = f"{self.strategy_id} requires OHLCV bar data."
        elif "intraday_bars" in missing:
            readiness_state = "UNSUPPORTED_TIMEFRAME"
            reason = f"{self.strategy_id} ({position_mode}) requires intraday bars (5m/15m/1h); current dataset is daily or single-bar-per-day."
        elif "multi_symbol_universe" in missing or "universe_constituents" in missing:
            readiness_state = "INSUFFICIENT_INSTRUMENTS"
            req_cnt = 4 if "universe_constituents" in missing else 2
            reason = (
                f"{self.strategy_id} requires >= {req_cnt} symbols (selected scope has {n_syms}). "
                "Switch to Nifty 200, Nifty 50, or a multi-stock Sector/Basket scope."
            )
        elif missing:
            readiness_state = "NEEDS_OPTIONAL_DATA"
            reason = f"{self.strategy_id} missing/invalid required auxiliary dataset(s): {'; '.join(custom_reasons or missing)}."
        elif insufficient_hist:
            readiness_state = "INSUFFICIENT_HISTORY"
            missing.append(f"history>={self.warmup_bars}")
            reason = (
                f"{self.strategy_id} requires >= {self.warmup_bars} bars per symbol for warm-up; "
                f"selected dataset has max {max_sym_bars} bars. Switch timeframe to 1d multi-year or extend start date."
            )
        else:
            readiness_state = "READY"
            reason = f"{self.strategy_id} ready ({n_syms} symbols, max {max_sym_bars} bars, sector_map={'yes' if has_sector else 'fallback'})."

        recommended_scopes = (
            ["INDEX", "NIFTY_200"]
            if self.output_type == "overlay"
            else (["NIFTY_200", "SECTOR:IT", "SECTOR:Banks"] if "multi_symbol" in self.required_datasets else ["SINGLE:INFY", "NIFTY_200", "INDEX"])
        )
        min_syms = 4 if "universe_constituents" in self.required_datasets else (2 if "multi_symbol" in self.required_datasets else 1)
        if bars is None or bars.empty:
            usable_syms = 0
        elif "open_interest" in self.required_datasets and any(
            str(m).startswith("open_interest") for m in missing
        ):
            usable_syms = 0
        elif "in_universe" in bars.columns:
            usable_syms = int(bars.loc[bars["in_universe"].fillna(True).astype(bool), "symbol"].nunique())
        else:
            usable_syms = n_syms

        if missing:
            return {
                "data_status": f"NEEDS DATA: {', '.join(missing)}",
                "readiness_state": readiness_state,
                "status_reason": reason,
                "available": False,
                "missing_datasets": missing,
                "required_history_bars": int(self.warmup_bars),
                "minimum_symbols": min_syms,
                "observed_max_bars": max_sym_bars,
                "observed_instruments": n_syms,
                "usable_instruments": usable_syms,
                "timeframe_detected": "intraday" if intraday_flag else "1d",
                "recommended_scopes": recommended_scopes,
                "variant": "blocked_missing_data",
            }
        return {
            "data_status": "AVAILABLE",
            "readiness_state": "READY",
            "status_reason": reason,
            "available": True,
            "missing_datasets": [],
            "required_history_bars": int(self.warmup_bars),
            "minimum_symbols": min_syms,
            "observed_max_bars": max_sym_bars,
            "observed_instruments": n_syms,
            "usable_instruments": usable_syms,
            "timeframe_detected": "intraday" if intraday_flag else "1d",
            "recommended_scopes": recommended_scopes,
            "variant": position_mode.lower() if self.short_leg_policy_applies else "standard",
        }

    def fit(
        self,
        train_bars: pd.DataFrame,
        params: BaseModel | None = None,
        optional_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del train_bars, params, optional_data
        return {}

    def _compute_raw(
        self,
        bars: pd.DataFrame,
        params: BaseModel,
        optional_data: dict[str, Any] | None = None,
        position_mode: ShortLegPolicy = "LONG_ONLY",
    ) -> pd.DataFrame:
        raise NotImplementedError

    def transform(
        self,
        bars: pd.DataFrame,
        params: BaseModel | dict[str, Any] | None = None,
        state: dict[str, Any] | None = None,
        optional_data: dict[str, Any] | None = None,
        position_mode: ShortLegPolicy = "LONG_ONLY",
    ) -> dict[str, Any]:
        del state
        validated = (
            params
            if isinstance(params, self.params_schema)
            else self.params_schema(**(params or {}))
        )
        df = normalize_ohlcv(bars)
        avail = self.check_data_availability(df, optional_data, position_mode=position_mode, params=validated)
        if not avail["available"]:
            # Return explicitly blocked SignalFrame (scores NaN, eligible False, exact NEEDS DATA reason)
            empty_frame = df[["timestamp", "symbol", "instrument_id", "available_at"]].copy()
            empty_frame["raw_score"] = np.nan
            empty_frame["eligible"] = False
            empty_frame["reason_codes"] = json.dumps([avail["data_status"]])
            sf = build_signal_frame(
                empty_frame,
                strategy_id=self.strategy_id,
                strategy_version=self.version,
                sector_map=extract_sector_map(df, optional_data),
            )
            return {
                "strategy_id": self.strategy_id,
                "name": self.name,
                "version": self.version,
                "implementation_status": self.implementation_status,
                "data_status": avail["data_status"],
                "readiness_state": avail.get("readiness_state"),
                "status_reason": avail.get("status_reason"),
                "minimum_symbols": avail.get("minimum_symbols"),
                "observed_instruments": avail.get("observed_instruments"),
                "usable_instruments": avail.get("usable_instruments"),
                "available": False,
                "position_mode": position_mode,
                "output_type": self.output_type,
                "variant": avail["variant"],
                "signals": sf,
                "diagnostics": {"missing_datasets": avail["missing_datasets"]},
            }

        raw_result, diagnostics = self._compute_raw(
            df, validated, optional_data=optional_data, position_mode=position_mode
        )
        # Apply Section 20.1 short-leg policy if relevant
        raw_result = raw_result.copy()
        if "in_universe" in df.columns:
            iu_map = dict(zip(zip(df["timestamp"], df["symbol"]), df["in_universe"].fillna(True).astype(bool)))
            iu_mask = [iu_map.get((ts_v, sym_v), True) for ts_v, sym_v in zip(raw_result["timestamp"], raw_result["symbol"])]
            extra_r: list[Any] = raw_result.get("reason_codes", ["ok"] * len(raw_result)).tolist()
            scores_masked = raw_result["raw_score"].tolist()
            elig_masked = raw_result.get("eligible", pd.Series(True, index=raw_result.index)).tolist()
            for idx, is_in in enumerate(iu_mask):
                if not is_in:
                    scores_masked[idx] = np.nan
                    elig_masked[idx] = False
                    r_cur = extra_r[idx]
                    codes = list(r_cur) if isinstance(r_cur, list) else ([r_cur] if r_cur else [])
                    if "outside_universe_as_of_date" not in codes:
                        codes.append("outside_universe_as_of_date")
                    extra_r[idx] = codes
            raw_result["raw_score"] = scores_masked
            raw_result["eligible"] = elig_masked
            raw_result["reason_codes"] = extra_r
        extra_reason: list[Any] = raw_result.get("reason_codes", ["ok"] * len(raw_result)).tolist()
        if self.short_leg_policy_applies and position_mode == "LONG_ONLY":
            new_scores = []
            for idx, val in enumerate(raw_result["raw_score"].tolist()):
                if val is not None and pd.notna(val) and float(val) < 0.0:
                    new_scores.append(0.0)
                    r_cur = extra_reason[idx]
                    codes = list(r_cur) if isinstance(r_cur, list) else ([r_cur] if r_cur else [])
                    if "long_only_short_suppressed" not in codes:
                        codes.append("long_only_short_suppressed")
                    extra_reason[idx] = codes
                else:
                    new_scores.append(val)
            raw_result["raw_score"] = new_scores
            raw_result["reason_codes"] = extra_reason

        sf = build_signal_frame(
            raw_result,
            strategy_id=self.strategy_id,
            strategy_version=self.version,
            sector_map=extract_sector_map(df, optional_data),
        )
        diagnostics = {**diagnostics, "variant": avail["variant"], "position_mode": position_mode}
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "version": self.version,
            "implementation_status": self.implementation_status,
            "data_status": avail["data_status"],
            "available": True,
            "position_mode": position_mode,
            "output_type": self.output_type,
            "variant": avail["variant"],
            "signals": sf,
            "diagnostics": diagnostics,
        }
