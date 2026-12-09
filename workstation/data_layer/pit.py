"""Point-in-Time (PIT) bar filtering and historical membership interval resolution."""
from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def _to_ist_datetime(value: datetime | date | str) -> datetime:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, 16, 0, 0, tzinfo=IST)
    else:
        parsed = datetime.fromisoformat(str(value))
        if parsed.utcoffset() is None:
            dt = parsed.replace(tzinfo=IST)
        else:
            dt = parsed.astimezone(IST)
    if dt.utcoffset() is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def query_bars_as_of(
    bars: pd.DataFrame,
    decision_time: datetime | date | str,
    *,
    requested_end: datetime | date | str | None = None,
    ingested_at: datetime | str | None = None,
) -> pd.DataFrame:
    """Return only bars causally available at or before decision_time.

    Rejects explicit requests for future windows (`requested_end > decision_time`).
    If `available_at` is absent on bars, uses `ingested_at` (never assuming download time
    equals historical event publication time without explicit evidence).
    """
    cutoff = _to_ist_datetime(decision_time)
    if requested_end is not None:
        req_end = _to_ist_datetime(requested_end)
        if req_end > cutoff:
            raise ValueError(
                f"Future observation requested: {req_end.isoformat()} > decision_time {cutoff.isoformat()}"
            )

    if bars.empty:
        return bars.copy()

    frame = bars.copy()
    ev_ts = pd.to_datetime(frame["timestamp"], errors="raise")
    if ev_ts.dt.tz is None:
        ev_ts = ev_ts.dt.tz_localize("Asia/Kolkata")
    else:
        ev_ts = ev_ts.dt.tz_convert("Asia/Kolkata")

    if "available_at" in frame and frame["available_at"].notna().all():
        avail_ts = pd.to_datetime(frame["available_at"], errors="raise")
        if avail_ts.dt.tz is None:
            avail_ts = avail_ts.dt.tz_localize("Asia/Kolkata")
        else:
            avail_ts = avail_ts.dt.tz_convert("Asia/Kolkata")
    elif ingested_at is not None:
        ing_dt = _to_ist_datetime(ingested_at)
        avail_ts = pd.Series(pd.Timestamp(ing_dt), index=frame.index)
    else:
        avail_ts = ev_ts

    cutoff_ts = pd.Timestamp(cutoff)
    mask = (ev_ts <= cutoff_ts) & (avail_ts <= cutoff_ts)
    return frame.loc[mask].reset_index(drop=True)


def resolve_membership_as_of(
    intervals: list[dict[str, Any]],
    decision_time: datetime | date | str,
    *,
    universe_id: str | None = None,
    current_snapshot_fallback: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve active point-in-time constituents as of decision_time.

    Emits an explicit survivorship warning if falling back to an undated current snapshot.
    """
    cutoff = _to_ist_datetime(decision_time)
    decision_day = cutoff.date()

    relevant = [
        iv
        for iv in intervals
        if universe_id is None or iv.get("universe_id") == universe_id
    ]
    if relevant:
        members: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for iv in relevant:
            if not iv.get("is_member", True):
                continue
            avail = _to_ist_datetime(iv["available_at"])
            if avail > cutoff:
                continue
            eff_from = date.fromisoformat(str(iv["effective_from"])[:10])
            eff_to_raw = iv.get("effective_to")
            eff_to = date.fromisoformat(str(eff_to_raw)[:10]) if eff_to_raw else None
            if eff_from <= decision_day and (eff_to is None or decision_day <= eff_to):
                iid = str(iv["instrument_id"])
                if iid not in seen_ids:
                    seen_ids.add(iid)
                    members.append(iv)
        has_backfill = any(
            "SURVIVORSHIP" in str(m.get("source", "")).upper()
            or "BACKFILL" in str(m.get("source", "")).upper()
            for m in members
        )
        return {
            "decision_time": cutoff.isoformat(),
            "universe_id": universe_id,
            "pit_verified": not has_backfill,
            "survivorship_warning": (
                "CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT: Historical point-in-time additions/removals are unverified."
                if has_backfill
                else None
            ),
            "members": sorted(members, key=lambda r: (str(r.get("symbol", "")), str(r["instrument_id"]))),
        }

    if current_snapshot_fallback:
        return {
            "decision_time": cutoff.isoformat(),
            "universe_id": universe_id,
            "pit_verified": False,
            "survivorship_warning": (
                "SURVIVORSHIP BIAS WARNING: No historical point-in-time membership intervals found; "
                "using undated/current snapshot fallback which does not establish historical eligibility."
            ),
            "members": [
                {"instrument_id": sym, "symbol": sym, "source": "undated_fallback"}
                for sym in sorted(set(current_snapshot_fallback))
            ],
        }

    return {
        "decision_time": cutoff.isoformat(),
        "universe_id": universe_id,
        "pit_verified": False,
        "survivorship_warning": "No point-in-time membership intervals available for decision time.",
        "members": [],
    }
