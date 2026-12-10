"""Bar validation, duplicate conflict detection, stale-price & outlier diagnostics."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .calendar import evaluate_sessions_against_calendar

CORE_FIELDS = ["timestamp", "symbol", "open", "high", "low", "close", "volume"]
OPTIONAL_FIELDS = [
    "bid",
    "ask",
    "oi",
    "delivery_pct",
    "share_multiplier",
    "dividend",
    "action_type",
    "available_at",
    "instrument_id",
    "in_universe",
    "eligibility_reason",
    "delisting_recovery",
]


def validate_and_inspect_bars(
    frame: pd.DataFrame,
    mapping: dict[str, str],
    adjustment: str,
    *,
    sessions: pd.DataFrame | None = None,
    calendar_id: str | None = None,
    require_verified_calendar: bool = False,
    root: Path | None = None,
    deduplicate_identical: bool = False,
    outlier_sigma: float = 5.0,
) -> tuple[pd.DataFrame, dict[str, Any], bool, bool, list[str]]:
    """Validate OHLCV, corporate actions, duplicate semantics, and produce a QualityReport dict."""
    if adjustment not in {"unknown", "raw", "vendor-adjusted"}:
        raise ValueError("Unknown adjustment status")
    allowed = set(CORE_FIELDS + OPTIONAL_FIELDS)
    if set(CORE_FIELDS) - mapping.keys() or mapping.keys() - allowed:
        raise ValueError("Map timestamp, symbol, OHLC and volume")
    if len(set(mapping.values())) != len(mapping) or set(mapping.values()) - set(frame.columns):
        raise ValueError("Each field needs one distinct source column")

    keys = CORE_FIELDS + [k for k in OPTIONAL_FIELDS if k in mapping]
    bars = frame[[mapping[k] for k in keys]].copy()
    bars.columns = keys

    for field, default in (("share_multiplier", 1.0), ("dividend", 0.0)):
        if field in bars:
            bars[field] = bars[field].fillna(default)

    has_actions = any(k in mapping for k in ("share_multiplier", "dividend", "action_type"))
    if has_actions and adjustment != "raw":
        raise ValueError("Action columns require raw OHLC")

    # Optional columns that may legitimately be null per-row when present vs required core fields
    required_subset = [
        c
        for c in keys
        if c not in ("bid", "ask", "oi", "delivery_pct", "action_type", "available_at", "instrument_id", "eligibility_reason", "delisting_recovery")
    ]
    if bars.empty or bars[required_subset].isna().any().any():
        raise ValueError("Empty dataset or missing mapped values")

    ts = pd.to_datetime(bars.timestamp, errors="raise", format="mixed")
    bars.timestamp = (
        ts.dt.tz_localize("Asia/Kolkata")
        if ts.dt.tz is None
        else ts.dt.tz_convert("Asia/Kolkata")
    )
    bars.symbol = bars.symbol.astype(str).str.strip()
    if bars.symbol.eq("").any():
        raise ValueError("Blank symbol")

    if "available_at" in bars:
        avail = pd.to_datetime(bars.available_at, errors="raise", format="mixed")
        bars.available_at = (
            avail.dt.tz_localize("Asia/Kolkata")
            if avail.dt.tz is None
            else avail.dt.tz_convert("Asia/Kolkata")
        )

    if "in_universe" in bars:
        bars["in_universe"] = bars["in_universe"].fillna(True).astype(bool)
    if "eligibility_reason" in bars:
        bars["eligibility_reason"] = bars["eligibility_reason"].fillna("direct").astype(str)

    numeric_cols = [
        c
        for c in bars.columns
        if c not in ("symbol", "timestamp", "action_type", "available_at", "instrument_id", "in_universe", "eligibility_reason")
    ]
    bars[numeric_cols] = bars[numeric_cols].apply(pd.to_numeric, errors="raise").astype(float)

    for col in numeric_cols:
        series = bars[col]
        if col in ("bid", "ask", "oi", "delivery_pct", "delisting_recovery"):
            non_null = series.dropna()
            if not np.isfinite(non_null).all() or (non_null < 0).any():
                raise ValueError(f"Invalid numeric value in {col}")
        else:
            if not np.isfinite(series).all() or (series < 0).any():
                raise ValueError("Invalid numeric value")

    if (
        bars.low.le(0)
        | bars.open.le(0)
        | bars.high.le(0)
        | bars.close.le(0)
        | bars.low.gt(bars[["open", "close"]].min(axis=1))
        | bars.high.lt(bars[["open", "close"]].max(axis=1))
    ).any():
        raise ValueError("Invalid OHLC range")

    if "bid" in bars and "ask" in bars:
        both = bars["bid"].notna() & bars["ask"].notna()
        if (bars.loc[both, "bid"] > bars.loc[both, "ask"]).any():
            raise ValueError("Invalid bid/ask quote: bid exceeds ask")

    if "delivery_pct" in bars:
        dp = bars["delivery_pct"].dropna()
        if (dp > 100.0).any():
            raise ValueError("delivery_pct cannot exceed 100")

    if "share_multiplier" in bars and bars.share_multiplier.le(0).any():
        raise ValueError("Share multiplier must be positive")

    has_unsupported_actions = False
    unsupported_reasons: list[str] = []
    unsupported_count = 0
    if "action_type" in bars:
        raw_types = bars["action_type"].dropna().astype(str).str.strip().str.lower()
        unsupported_mask = raw_types.isin({"rights", "demerger"})
        if unsupported_mask.any():
            has_unsupported_actions = True
            unsupported_count = int(unsupported_mask.sum())
            types_found = sorted(raw_types[unsupported_mask].unique().tolist())
            unsupported_reasons.append(
                f"Unsupported corporate actions present ({', '.join(types_found)}); affected adjusted runs are blocked."
            )

    bars = bars.sort_values(["symbol", "timestamp"]).reset_index(drop=True)

    # Duplicate key analysis: conflicting duplicates ALWAYS fail; identical duplicates respect option.
    key_cols = ["symbol", "timestamp"]
    dup_mask = bars.duplicated(subset=key_cols, keep=False)
    total_dup_rows = int(bars.duplicated(subset=key_cols, keep="first").sum())
    conflicting_duplicates = 0
    identical_removed = 0

    if dup_mask.any():
        exact_dup_rows = int(bars.duplicated(subset=list(bars.columns), keep="first").sum())
        if exact_dup_rows < total_dup_rows:
            # Same (symbol, timestamp) with different field values -> conflict!
            for _, grp in bars.loc[dup_mask].groupby(key_cols, sort=False):
                if grp.drop_duplicates().shape[0] > 1:
                    conflicting_duplicates += 1
            raise ValueError(
                f"{conflicting_duplicates} conflicting duplicate symbol/timestamp keys; ingestion aborted"
            )
        # All duplicates are exact identical copies
        if not deduplicate_identical:
            raise ValueError(
                f"{total_dup_rows} duplicate symbol/timestamp rows; resolve before import"
            )
        bars = bars.drop_duplicates(subset=list(bars.columns), keep="first").reset_index(drop=True)
        identical_removed = total_dup_rows

    group = bars.groupby("symbol")
    gaps = 0
    stale_price_bars = 0
    unexplained_outliers = 0
    moves_over_20pct = 0

    for _, part in group:
        dates = part.timestamp.dt.normalize().drop_duplicates()
        gaps += len(pd.bdate_range(dates.min(), dates.max()).difference(dates))

        # Stale price check: consecutive bars with zero OHLC movement (O==H==L==C unchanged from prev close)
        flat_ohlc = (
            (part["open"] == part["close"])
            & (part["high"] == part["low"])
            & (part["open"] == part["high"])
            & (part["close"] == part["close"].shift(1))
        )
        stale_price_bars += int(flat_ohlc.sum())

        pct = part["close"].pct_change().abs()
        big_moves = pct.gt(0.20)
        if "share_multiplier" in part:
            # Expected split price drop roughly offsets multiplier; do not flag exact split ratio adjustment
            has_corp = (part["share_multiplier"] != 1.0) | (part.get("dividend", 0.0) > 0.0)
            unexplained_big = big_moves & (~has_corp)
        else:
            unexplained_big = big_moves
        moves_over_20pct += int(big_moves.sum())

        if len(part) >= 10:
            rets = part["close"].pct_change()
            vol = rets.rolling(20, min_periods=5).std().shift(1)
            sigma_outlier = rets.abs() > (outlier_sigma * vol.clip(lower=1e-6))
            if "share_multiplier" in part:
                has_corp = (part["share_multiplier"] != 1.0) | (part.get("dividend", 0.0) > 0.0)
                sigma_outlier = sigma_outlier & (~has_corp)
            unexplained_outliers += int(sigma_outlier.fillna(False).sum())
        else:
            unexplained_outliers += int(unexplained_big.sum())

    cal_info = evaluate_sessions_against_calendar(
        bars,
        sessions=sessions,
        calendar_id=calendar_id,
        require_verified_calendar=require_verified_calendar,
        root=root,
    )

    quality = {
        "duplicates": total_dup_rows if not deduplicate_identical else 0,
        "conflicting_duplicates": conflicting_duplicates,
        "identical_duplicates_removed": identical_removed,
        "missing_weekdays": int(gaps),
        "weekend_rows": int((bars.timestamp.dt.weekday >= 5).sum()),
        "moves_over_20pct": int(moves_over_20pct),
        "unexplained_outliers": int(unexplained_outliers),
        "zero_volume": int(bars.volume.eq(0).sum()),
        "stale_price_bars": int(stale_price_bars),
        "unsupported_actions": unsupported_count,
        "timezone": "Asia/Kolkata",
        **cal_info,
    }
    return bars, quality, has_actions, has_unsupported_actions, unsupported_reasons
