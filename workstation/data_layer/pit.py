"""Point-in-Time (PIT) bar filtering and historical membership interval resolution."""
from __future__ import annotations

import math
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

IST = ZoneInfo("Asia/Kolkata")


def _to_ist_datetime(value: datetime | date | str, *, default_naive_tz: ZoneInfo = IST) -> datetime:
    """Convert a datetime/date/ISO string to IST.

    Naive timestamps (without a UTC offset) are interpreted as wall-clock time in
    `default_naive_tz` (IST, Asia/Kolkata, UTC+05:30 by default).
    Date-only values default to 16:00 local time.
    """
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, 16, 0, 0, tzinfo=default_naive_tz)
    else:
        raw = str(value).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.utcoffset() is None:
            dt = parsed.replace(tzinfo=default_naive_tz)
        else:
            dt = parsed.astimezone(IST)
    if dt.utcoffset() is None:
        dt = dt.replace(tzinfo=default_naive_tz)
    return dt.astimezone(IST)


def parse_ist_timestamp_series(
    values: pd.Series,
    *,
    default_naive_tz: str = "Asia/Kolkata",
) -> pd.Series:
    """Parse timestamps row-by-row into IST, handling mixed UTC offsets individually.

    A naive local timestamp (no explicit offset) is interpreted in `default_naive_tz`
    (default `Asia/Kolkata`, UTC+05:30). Null/NaT/empty entries remain `pd.NaT`.
    """
    naive_zone = ZoneInfo(default_naive_tz)
    parsed: list[pd.Timestamp] = []
    for raw in values.tolist():
        if raw is None or (isinstance(raw, float) and math.isnan(raw)) or pd.isna(raw) or str(raw).strip() == "":
            parsed.append(pd.NaT)
            continue
        if isinstance(raw, pd.Timestamp):
            ts = raw
            if ts.tzinfo is None:
                ts = ts.tz_localize(naive_zone)
            ts = ts.tz_convert(IST)
            parsed.append(ts)
        else:
            dt = _to_ist_datetime(raw, default_naive_tz=naive_zone)
            parsed.append(pd.Timestamp(dt))
    return pd.Series(pd.DatetimeIndex(parsed), index=values.index)


def query_bars_as_of(
    bars: pd.DataFrame,
    decision_time: datetime | date | str,
    *,
    requested_end: datetime | date | str | None = None,
    ingested_at: datetime | str | None = None,
    strict_replay: bool = False,
    naive_tz: str = "Asia/Kolkata",
) -> pd.DataFrame:
    """Return only bars causally available at or before decision_time.

    - Rejects explicit requests for future windows (`requested_end > decision_time`).
    - Converts timezone-aware timestamps individually when offsets differ; naive local
      timestamps are interpreted in `naive_tz` (default `Asia/Kolkata`).
    - Preserves known `available_at` per row (never overwriting a known future release
      with an earlier fallback).
    - For rows missing `available_at`: uses `max(first_seen_at/ingested_at, timestamp)`
      when `strict_replay=False` and an ingestion/first-observed timestamp is supplied;
      otherwise excludes unknown rows.
    """
    cutoff = _to_ist_datetime(decision_time, default_naive_tz=ZoneInfo(naive_tz))
    if requested_end is not None:
        req_end = _to_ist_datetime(requested_end, default_naive_tz=ZoneInfo(naive_tz))
        if req_end > cutoff:
            raise ValueError(
                f"Future observation requested: {req_end.isoformat()} > decision_time {cutoff.isoformat()}"
            )

    if bars.empty:
        return bars.copy()

    frame = bars.copy()
    ev_ts = parse_ist_timestamp_series(frame["timestamp"], default_naive_tz=naive_tz)

    if "available_at" in frame.columns:
        avail_ts = parse_ist_timestamp_series(frame["available_at"], default_naive_tz=naive_tz)
    else:
        avail_ts = pd.Series(pd.DatetimeIndex([pd.NaT] * len(frame), tz=IST), index=frame.index)

    missing_mask = avail_ts.isna()
    if missing_mask.any() and not strict_replay:
        fallback_ts = pd.Series(pd.DatetimeIndex([pd.NaT] * len(frame), tz=IST), index=frame.index)
        if "first_seen_at" in frame.columns:
            fallback_ts = parse_ist_timestamp_series(frame["first_seen_at"], default_naive_tz=naive_tz)
        if ingested_at is not None:
            ing_ts = pd.Timestamp(_to_ist_datetime(ingested_at, default_naive_tz=ZoneInfo(naive_tz)))
            if fallback_ts.notna().any():
                fallback_ts = fallback_ts.where(fallback_ts.notna(), ing_ts)
            else:
                fallback_ts = pd.Series([ing_ts] * len(frame), index=frame.index)
        fill_idx = missing_mask & fallback_ts.notna()
        if fill_idx.any():
            # Conservative: never earlier than event timestamp or first-observed/ingestion time
            avail_ts.loc[fill_idx] = pd.DatetimeIndex(
                [max(f, e) if pd.notna(e) else f for f, e in zip(fallback_ts.loc[fill_idx], ev_ts.loc[fill_idx])]
            )

    cutoff_ts = pd.Timestamp(cutoff)
    mask = ev_ts.notna() & avail_ts.notna() & (ev_ts <= cutoff_ts) & (avail_ts <= cutoff_ts)
    return frame.loc[mask].reset_index(drop=True)


def resolve_membership_as_of(
    intervals: list[dict[str, Any]],
    decision_time: datetime | date | str,
    *,
    universe_id: str | None = None,
    current_snapshot_fallback: list[str] | None = None,
    expected_count: int | None = None,
) -> dict[str, Any]:
    """Resolve active point-in-time constituents as of decision_time with strict integrity checks."""
    cutoff = _to_ist_datetime(decision_time)
    decision_day = cutoff.date()

    relevant = [
        iv
        for iv in intervals
        if universe_id is None or iv.get("universe_id") == universe_id
    ]
    if relevant:
        by_iid_active: dict[str, list[dict[str, Any]]] = {}
        invalid_intervals: list[dict[str, Any]] = []
        missing_evidence_reasons: list[str] = []

        for iv in relevant:
            iid = str(iv.get("instrument_id") or "").strip()
            src = str(iv.get("source") or "").strip()
            avail_raw = iv.get("available_at")
            eff_from_raw = iv.get("effective_from")
            if not iid or not eff_from_raw or not avail_raw or not src:
                invalid_intervals.append({"instrument_id": iid, "reason": "incomplete_interval_evidence"})
                continue
            try:
                avail = _to_ist_datetime(avail_raw)
                eff_from = date.fromisoformat(str(eff_from_raw)[:10])
                eff_to_raw = iv.get("effective_to")
                eff_to = date.fromisoformat(str(eff_to_raw)[:10]) if eff_to_raw else None
            except (TypeError, ValueError):
                invalid_intervals.append({"instrument_id": iid, "reason": "invalid_interval_dates"})
                continue
            if eff_to is not None and eff_from > eff_to:
                invalid_intervals.append({"instrument_id": iid, "reason": "effective_from_after_effective_to"})
                continue

            # Effective but not yet published -> invisible at cutoff
            if avail > cutoff:
                continue

            # Check listing / delisting date boundaries if supplied
            list_raw = iv.get("listing_date")
            if list_raw:
                try:
                    if decision_day < date.fromisoformat(str(list_raw)[:10]):
                        continue
                except ValueError:
                    pass
            delist_raw = iv.get("delisting_date")
            if delist_raw:
                try:
                    if decision_day > date.fromisoformat(str(delist_raw)[:10]):
                        continue
                except ValueError:
                    pass

            if eff_from <= decision_day and (eff_to is None or decision_day <= eff_to):
                by_iid_active.setdefault(iid, []).append(iv)

        members: list[dict[str, Any]] = []
        overlaps: list[dict[str, Any]] = []
        contradictions: list[dict[str, Any]] = []

        for iid, recs in by_iid_active.items():
            flags = {bool(r.get("is_member", True)) for r in recs}
            if True in flags and False in flags:
                contradictions.append({"instrument_id": iid, "reason": "contradictory_active_member_and_nonmember"})
                continue
            true_recs = [r for r in recs if bool(r.get("is_member", True))]
            if not true_recs:
                continue
            spans = {(str(r.get("effective_from", ""))[:10], str(r.get("effective_to") or "")) for r in true_recs}
            if len(spans) > 1:
                overlaps.append({"instrument_id": iid, "spans": sorted(spans)})
            # Keep the most recently published valid interval for that instrument
            chosen = max(true_recs, key=lambda r: _to_ist_datetime(r["available_at"]))
            members.append(chosen)

        has_backfill = any(
            "SURVIVORSHIP" in str(m.get("source", "")).upper()
            or "BACKFILL" in str(m.get("source", "")).upper()
            or "UNDATED" in str(m.get("source", "")).upper()
            or "UNKNOWN" in str(m.get("source", "")).upper()
            for m in members
        )
        partial_roster = expected_count is not None and len(members) < int(expected_count)

        if not members:
            missing_evidence_reasons.append("zero_eligible_members_at_decision_time")
        if has_backfill:
            missing_evidence_reasons.append("current_constituent_backfill_survivorship_bias")
        if partial_roster:
            missing_evidence_reasons.append(f"partial_roster:{len(members)}/{expected_count}")
        if invalid_intervals:
            missing_evidence_reasons.append(f"invalid_intervals:{len(invalid_intervals)}")
        if overlaps:
            missing_evidence_reasons.append(f"overlapping_intervals:{len(overlaps)}")
        if contradictions:
            missing_evidence_reasons.append(f"contradictory_intervals:{len(contradictions)}")

        pit_verified = bool(
            members
            and not has_backfill
            and not partial_roster
            and not invalid_intervals
            and not overlaps
            and not contradictions
        )

        if contradictions:
            cov_status = "CONTRADICTORY_INTERVALS"
        elif overlaps:
            cov_status = "OVERLAPPING_INTERVALS"
        elif not members:
            cov_status = "MISSING_COVERAGE"
        elif has_backfill:
            cov_status = "BACKFILL_UNVERIFIED"
        elif partial_roster:
            cov_status = "PARTIAL_ROSTER"
        elif invalid_intervals:
            cov_status = "INCOMPLETE_EVIDENCE"
        else:
            cov_status = "VERIFIED_PIT"

        warn_msg: str | None = None
        if not pit_verified:
            if has_backfill:
                warn_msg = "CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT: Historical point-in-time additions/removals are unverified."
            elif not members:
                warn_msg = "MISSING MEMBERSHIP COVERAGE: Zero eligible members resolved at decision_time."
            else:
                warn_msg = f"UNVERIFIED PIT MEMBERSHIP ({cov_status}): {', '.join(missing_evidence_reasons)}."

        return {
            "decision_time": cutoff.isoformat(),
            "universe_id": universe_id,
            "pit_verified": pit_verified,
            "coverage_status": cov_status,
            "missing_evidence_reasons": missing_evidence_reasons,
            "overlaps": overlaps,
            "contradictions": contradictions,
            "invalid_intervals": invalid_intervals,
            "survivorship_warning": warn_msg,
            "members": sorted(members, key=lambda r: (str(r.get("symbol", "")), str(r["instrument_id"]))),
        }

    if current_snapshot_fallback:
        return {
            "decision_time": cutoff.isoformat(),
            "universe_id": universe_id,
            "pit_verified": False,
            "coverage_status": "BACKFILL_FALLBACK",
            "missing_evidence_reasons": ["no_pit_intervals_fallback_used"],
            "overlaps": [],
            "contradictions": [],
            "invalid_intervals": [],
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
        "coverage_status": "MISSING_COVERAGE",
        "missing_evidence_reasons": ["no_membership_intervals"],
        "overlaps": [],
        "contradictions": [],
        "invalid_intervals": [],
        "survivorship_warning": "No point-in-time membership intervals available for decision time.",
        "members": [],
    }


def resolve_membership_panel(
    intervals: list[dict[str, Any]],
    session_dates: list[str],
    *,
    universe_id: str | None = None,
    expected_count: int | None = None,
) -> dict[str, Any]:
    """Resolve point-in-time membership across every session date without end-date hindsight."""
    ordered_dates = sorted({str(d)[:10] for d in session_dates if d})
    pit_intervals = [
        iv
        for iv in intervals
        if (universe_id is None or iv.get("universe_id") == universe_id)
        and not any(
            k in str(iv.get("source", "")).upper()
            for k in ("SURVIVORSHIP", "BACKFILL", "UNDATED", "UNKNOWN")
        )
    ]
    if not ordered_dates or not pit_intervals:
        return {
            "universe_id": universe_id,
            "pit_verified": False,
            "coverage_status": "MISSING_COVERAGE",
            "daily_members": {},
            "daily_symbols": {},
            "daily_status": {},
            "union_iids": [],
            "first_active_date": {},
            "last_active_date": {},
            "partial_roster_dates": [],
            "missing_coverage_dates": ordered_dates,
            "overlap_dates": [],
            "contradiction_dates": [],
            "incomplete_dates": [],
            "membership_revision": "missing",
            "survivorship_warning": "No dated point-in-time membership intervals available across session range.",
        }

    daily_members: dict[str, set[str]] = {}
    daily_symbols: dict[str, set[str]] = {}
    daily_status: dict[str, dict[str, Any]] = {}
    first_active: dict[str, str] = {}
    last_active: dict[str, str] = {}
    union_set: set[str] = set()
    partial_dates: list[str] = []
    missing_dates: list[str] = []
    overlap_dates: list[str] = []
    contradiction_dates: list[str] = []
    incomplete_dates: list[str] = []

    for d_str in ordered_dates:
        res = resolve_membership_as_of(
            pit_intervals,
            f"{d_str}T15:30:00+05:30",
            universe_id=universe_id,
            expected_count=expected_count,
        )
        m_iids = {str(m["instrument_id"]) for m in res.get("members", [])}
        m_syms = {str(m.get("symbol") or m["instrument_id"]) for m in res.get("members", [])}
        daily_members[d_str] = m_iids
        daily_symbols[d_str] = m_syms
        daily_status[d_str] = {
            "pit_verified": bool(res.get("pit_verified")),
            "coverage_status": res.get("coverage_status"),
            "reasons": res.get("missing_evidence_reasons") or [],
            "member_count": len(m_iids),
        }
        for iid in m_iids:
            union_set.add(iid)
            first_active.setdefault(iid, d_str)
            last_active[iid] = d_str
        st = str(res.get("coverage_status") or "")
        if st == "CONTRADICTORY_INTERVALS":
            contradiction_dates.append(d_str)
        elif st == "OVERLAPPING_INTERVALS":
            overlap_dates.append(d_str)
        elif st == "PARTIAL_ROSTER":
            partial_dates.append(d_str)
        elif st == "MISSING_COVERAGE":
            missing_dates.append(d_str)
        elif st == "INCOMPLETE_EVIDENCE":
            incomplete_dates.append(d_str)

    if contradiction_dates:
        cov_status = "CONTRADICTORY_INTERVALS"
    elif overlap_dates:
        cov_status = "OVERLAPPING_INTERVALS"
    elif missing_dates:
        cov_status = "MISSING_COVERAGE"
    elif partial_dates:
        cov_status = "PARTIAL_ROSTER"
    elif incomplete_dates:
        cov_status = "INCOMPLETE_EVIDENCE"
    else:
        cov_status = "VERIFIED_PIT"

    pit_ok = (
        cov_status == "VERIFIED_PIT"
        and bool(union_set)
        and all(daily_status[d]["pit_verified"] for d in ordered_dates)
    )
    warn_parts: list[str] = []
    if contradiction_dates:
        warn_parts.append(f"contradictory membership on {len(contradiction_dates)} session(s) (first {contradiction_dates[0]})")
    if overlap_dates:
        warn_parts.append(f"overlapping membership intervals on {len(overlap_dates)} session(s) (first {overlap_dates[0]})")
    if missing_dates:
        warn_parts.append(f"zero eligible members on {len(missing_dates)} session(s) (first {missing_dates[0]})")
    if partial_dates:
        warn_parts.append(f"partial roster (< expected {expected_count}) on {len(partial_dates)} session(s) (first {partial_dates[0]})")
    if incomplete_dates:
        warn_parts.append(f"incomplete interval evidence on {len(incomplete_dates)} session(s)")

    import hashlib
    import json as _json

    rev_payload = {
        "universe_id": universe_id,
        "dates": [ordered_dates[0], ordered_dates[-1], len(ordered_dates)],
        "expected_count": expected_count,
        "intervals": sorted(
            [
                {
                    "iid": str(iv.get("instrument_id", "")),
                    "from": str(iv.get("effective_from", "")),
                    "to": str(iv.get("effective_to") or ""),
                    "avail": str(iv.get("available_at", "")),
                    "src": str(iv.get("source", "")),
                    "mem": bool(iv.get("is_member", True)),
                }
                for iv in pit_intervals
            ],
            key=lambda x: (x["iid"], x["from"], x["avail"]),
        ),
    }
    mem_rev = hashlib.sha256(_json.dumps(rev_payload, sort_keys=True).encode()).hexdigest()[:16]

    return {
        "universe_id": universe_id,
        "pit_verified": pit_ok,
        "coverage_status": cov_status,
        "daily_members": daily_members,
        "daily_symbols": daily_symbols,
        "daily_status": daily_status,
        "union_iids": sorted(union_set),
        "first_active_date": first_active,
        "last_active_date": last_active,
        "partial_roster_dates": partial_dates,
        "missing_coverage_dates": missing_dates,
        "overlap_dates": overlap_dates,
        "contradiction_dates": contradiction_dates,
        "incomplete_dates": incomplete_dates,
        "membership_revision": mem_rev,
        "survivorship_warning": f"UNVERIFIED PIT MEMBERSHIP ({cov_status}): {'; '.join(warn_parts)}." if warn_parts else None,
    }
