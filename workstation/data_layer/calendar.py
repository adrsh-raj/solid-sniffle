"""Versioned multi-year exchange trading calendar registry (NSE, MCX, FX) and CSV/JSON import."""
from __future__ import annotations

import hashlib
import json
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from .store import connect, get_root

CalendarState = Literal["VERIFIED", "PARTIAL", "UNVERIFIED", "OUTSIDE_COVERAGE"]

_SEGMENT_HOURS: dict[str, tuple[str, str, str]] = {
    "NSE": ("CM", "09:15", "15:30"),
    "NFO": ("FO", "09:15", "15:30"),
    "MCX": ("COM", "09:00", "23:30"),
    "CDS": ("CD", "09:00", "17:00"),
}

# Sourced from Upstox public market holidays endpoint (/v2/market/holidays) on 2026-12-09.
_UPSTOX_2026_EVENTS: tuple[dict[str, Any], ...] = (
    {
        "date": "2026-01-15",
        "description": "Municipal Corporation Election",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-01-26",
        "description": "Republic Day",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD", "MCX", "NSCOM"],
        "open_exchanges": [],
    },
    {
        "date": "2026-02-01",
        "description": "Budget Day Session",
        "holiday_type": "SPECIAL_TIMING",
        "closed_exchanges": ["CDS", "BCD"],
        "open_exchanges": ["NSE", "NFO", "BSE", "BFO", "MCX", "NSCOM"],
    },
    {
        "date": "2026-02-19",
        "description": "Chhatrapati Shivaji Maharaj Jayanti",
        "holiday_type": "SETTLEMENT_HOLIDAY",
        "closed_exchanges": ["CDS", "BCD"],
        "open_exchanges": ["NSE", "NFO", "BSE", "BFO", "MCX", "NSCOM"],
    },
    {
        "date": "2026-03-03",
        "description": "Holi",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-03-19",
        "description": "Gudi Padwa",
        "holiday_type": "SETTLEMENT_HOLIDAY",
        "closed_exchanges": ["CDS", "BCD"],
        "open_exchanges": ["NSE", "NFO", "BSE", "BFO", "MCX", "NSCOM"],
    },
    {
        "date": "2026-03-26",
        "description": "Ram Navami",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["NSCOM", "MCX"],
    },
    {
        "date": "2026-03-31",
        "description": "Mahavir Jayanti",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-04-01",
        "description": "Annual Bank Closing",
        "holiday_type": "SETTLEMENT_HOLIDAY",
        "closed_exchanges": ["CDS", "BCD"],
        "open_exchanges": ["MCX", "NSCOM", "NSE", "BSE", "NFO", "BFO"],
    },
    {
        "date": "2026-04-03",
        "description": "Good Friday",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD", "MCX", "NSCOM"],
        "open_exchanges": [],
    },
    {
        "date": "2026-04-14",
        "description": "Dr. Baba Saheb Ambedkar Jayanti",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-05-01",
        "description": "Maharashtra Day",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-05-28",
        "description": "Bakri Id / Eid-ul-Adha",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["NSCOM", "MCX"],
    },
    {
        "date": "2026-06-26",
        "description": "Muharram",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-08-26",
        "description": "Id-E-Milad",
        "holiday_type": "SETTLEMENT_HOLIDAY",
        "closed_exchanges": ["CDS", "BCD"],
        "open_exchanges": ["NSE", "NFO", "BSE", "BFO", "MCX", "NSCOM"],
    },
    {
        "date": "2026-09-14",
        "description": "Ganesh Chaturthi",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-10-02",
        "description": "Gandhi Jayanti",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD", "MCX", "NSCOM"],
        "open_exchanges": [],
    },
    {
        "date": "2026-10-20",
        "description": "Dussehra",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSCOM"],
    },
    {
        "date": "2026-11-08",
        "description": "Diwali Laxmi Pujan",
        "holiday_type": "SPECIAL_TIMING",
        "closed_exchanges": [],
        "open_exchanges": ["MCX", "NSCOM", "NSE", "BSE", "NFO", "CDS", "BCD", "BFO", "NSE_EG"],
    },
    {
        "date": "2026-11-10",
        "description": "Diwali-Balipratipada",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["NSCOM", "MCX", "NSE_EG"],
    },
    {
        "date": "2026-11-24",
        "description": "Guru Nanak Jayanti",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD"],
        "open_exchanges": ["MCX", "NSE_EG", "NSCOM"],
    },
    {
        "date": "2026-12-25",
        "description": "Christmas",
        "holiday_type": "TRADING_HOLIDAY",
        "closed_exchanges": ["NSE", "NFO", "CDS", "BSE", "BFO", "BCD", "MCX", "NSCOM"],
        "open_exchanges": [],
    },
)


def _build_session_records(
    exchange: str,
    market_segment: str,
    events: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    *,
    start: str,
    end: str,
    source_reference: str,
    retrieved_at: str,
    verification_status: CalendarState = "VERIFIED",
) -> dict[str, Any]:
    closed_by_date: dict[str, dict[str, Any]] = {}
    special_by_date: dict[str, dict[str, Any]] = {}
    settlement_by_date: dict[str, dict[str, Any]] = {}

    for ev in events:
        ds = str(ev["date"])[:10]
        htype = str(ev.get("holiday_type", "TRADING_HOLIDAY"))
        if htype == "TRADING_HOLIDAY" and exchange in ev.get("closed_exchanges", []):
            closed_by_date[ds] = ev
        elif htype == "SPECIAL_TIMING" and exchange in ev.get("open_exchanges", []):
            special_by_date[ds] = ev
        elif htype == "SETTLEMENT_HOLIDAY":
            settlement_by_date[ds] = ev

    default_seg, default_open, default_close = _SEGMENT_HOURS.get(exchange, (market_segment, "09:15", "15:30"))
    all_days = pd.date_range(start, end, freq="D")
    sessions: list[str] = []
    session_records: list[dict[str, Any]] = []
    for day in all_days:
        ds = day.strftime("%Y-%m-%d")
        is_special = ds in special_by_date
        is_closed = ds in closed_by_date
        if is_special:
            sessions.append(ds)
            desc = str(special_by_date[ds].get("description", "Special Session"))
            s_open, s_close = ("18:15", "19:15") if "diwali" in desc.lower() or "muhurat" in desc.lower() else (default_open, default_close)
            session_records.append({
                "exchange": exchange,
                "market_segment": market_segment or default_seg,
                "session_date": ds,
                "session_open": s_open,
                "session_close": s_close,
                "timezone": "Asia/Kolkata",
                "special_trading_session": True,
                "holiday_classification": "SPECIAL_TIMING",
                "description": desc,
            })
        elif day.weekday() < 5 and not is_closed:
            sessions.append(ds)
            cls = "SETTLEMENT_HOLIDAY" if ds in settlement_by_date else "REGULAR_SESSION"
            session_records.append({
                "exchange": exchange,
                "market_segment": market_segment or default_seg,
                "session_date": ds,
                "session_open": default_open,
                "session_close": default_close,
                "timezone": "Asia/Kolkata",
                "special_trading_session": False,
                "holiday_classification": cls,
                "description": str(settlement_by_date[ds].get("description", "")) if ds in settlement_by_date else "",
            })
        elif is_closed:
            session_records.append({
                "exchange": exchange,
                "market_segment": market_segment or default_seg,
                "session_date": ds,
                "session_open": None,
                "session_close": None,
                "timezone": "Asia/Kolkata",
                "special_trading_session": False,
                "holiday_classification": "TRADING_HOLIDAY",
                "description": str(closed_by_date[ds].get("description", "Holiday")),
            })

    closed_dates = sorted(closed_by_date)
    special_open = {ds: str(ev.get("description", "Special Session")) for ds, ev in special_by_date.items()}
    legacy_payload = {
        "exchange": exchange,
        "coverage_start": start,
        "coverage_end": end,
        "source": source_reference,
        "sessions": sessions,
        "holidays": closed_dates,
        "special_sessions": special_open,
    }
    digest = hashlib.sha256(json.dumps(legacy_payload, sort_keys=True).encode()).hexdigest()
    return {
        **legacy_payload,
        "market_segment": market_segment or default_seg,
        "timezone": "Asia/Kolkata",
        "source_reference": source_reference,
        "retrieved_at": retrieved_at,
        "verification_status": verification_status,
        "version_hash": digest,
        "content_hash": digest,
        "session_records": session_records,
    }


def _build_exchange_sessions(exchange: str, start: str = "2026-01-01", end: str = "2026-12-31") -> dict[str, Any]:
    seg, _, _ = _SEGMENT_HOURS.get(exchange, ("CM", "09:15", "15:30"))
    return _build_session_records(
        exchange,
        seg,
        _UPSTOX_2026_EVENTS,
        start=start,
        end=end,
        source_reference="https://api.upstox.com/v2/market/holidays (captured 2026-12-09)",
        retrieved_at="2026-12-09T00:00:00+00:00",
        verification_status="VERIFIED",
    )


BUILTIN_CALENDARS: dict[str, dict[str, Any]] = {
    "NSE_EQUITY_2026_V1": {
        "calendar_id": "NSE_EQUITY_2026_V1",
        **_build_exchange_sessions("NSE"),
    },
    "MCX_COMMODITY_2026_V1": {
        "calendar_id": "MCX_COMMODITY_2026_V1",
        **_build_exchange_sessions("MCX"),
    },
    "NSE_CURRENCY_2026_V1": {
        "calendar_id": "NSE_CURRENCY_2026_V1",
        **_build_exchange_sessions("CDS"),
    },
}


def register_calendar(
    *,
    calendar_id: str,
    exchange: str,
    market_segment: str,
    sessions: list[dict[str, Any]] | list[str],
    coverage_start: str,
    coverage_end: str,
    source_reference: str,
    retrieved_at: str | None = None,
    verification_status: CalendarState = "VERIFIED",
    timezone: str = "Asia/Kolkata",
    root: Path | None = None,
) -> dict[str, Any]:
    """Persist a versioned authoritative calendar year/segment entry into DuckDB."""
    retrieved = retrieved_at or datetime.now(UTC).isoformat()
    default_seg, default_open, default_close = _SEGMENT_HOURS.get(exchange, (market_segment, "09:15", "15:30"))
    records: list[dict[str, Any]] = []
    open_dates: list[str] = []
    holidays: list[str] = []
    special_sessions: dict[str, str] = {}

    for item in sessions:
        if isinstance(item, str):
            ds = date.fromisoformat(item[:10]).isoformat()
            rec = {
                "exchange": exchange,
                "market_segment": market_segment or default_seg,
                "session_date": ds,
                "session_open": default_open,
                "session_close": default_close,
                "timezone": timezone,
                "special_trading_session": False,
                "holiday_classification": "REGULAR_SESSION",
                "description": "",
            }
        else:
            ds = date.fromisoformat(str(item.get("session_date") or item.get("date"))[:10]).isoformat()
            hcls = str(item.get("holiday_classification") or "REGULAR_SESSION").upper()
            is_spec = bool(item.get("special_trading_session", hcls == "SPECIAL_TIMING"))
            is_open = hcls != "TRADING_HOLIDAY"
            rec = {
                "exchange": exchange,
                "market_segment": str(item.get("market_segment") or market_segment or default_seg),
                "session_date": ds,
                "session_open": item.get("session_open", default_open if is_open else None),
                "session_close": item.get("session_close", default_close if is_open else None),
                "timezone": str(item.get("timezone") or timezone),
                "special_trading_session": is_spec,
                "holiday_classification": hcls,
                "description": str(item.get("description") or ""),
            }
        records.append(rec)
        if rec["holiday_classification"] == "TRADING_HOLIDAY":
            holidays.append(ds)
        else:
            open_dates.append(ds)
            if rec["special_trading_session"]:
                special_sessions[ds] = rec["description"] or "Special Session"

    open_dates = sorted(set(open_dates))
    holidays = sorted(set(holidays))
    payload = {
        "calendar_id": calendar_id,
        "exchange": exchange,
        "market_segment": market_segment,
        "timezone": timezone,
        "coverage_start": date.fromisoformat(coverage_start[:10]).isoformat(),
        "coverage_end": date.fromisoformat(coverage_end[:10]).isoformat(),
        "source_reference": source_reference,
        "source": source_reference,
        "retrieved_at": retrieved,
        "verification_status": verification_status,
        "sessions": open_dates,
        "holidays": holidays,
        "special_sessions": special_sessions,
        "session_records": records,
    }
    content_hash = hashlib.sha256(
        json.dumps(
            {
                "calendar_id": payload["calendar_id"],
                "exchange": payload["exchange"],
                "market_segment": payload["market_segment"],
                "coverage_start": payload["coverage_start"],
                "coverage_end": payload["coverage_end"],
                "sessions": payload["sessions"],
                "holidays": payload["holidays"],
                "source_reference": payload["source_reference"],
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    payload["version_hash"] = content_hash
    payload["content_hash"] = content_hash

    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO calendar_registry VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                payload["calendar_id"],
                payload["exchange"],
                payload["market_segment"],
                payload["timezone"],
                payload["source_reference"],
                payload["retrieved_at"],
                payload["verification_status"],
                payload["coverage_start"],
                payload["coverage_end"],
                content_hash,
                json.dumps(payload),
            ],
        )
    return payload


def import_authoritative_calendar(
    raw_bytes: bytes,
    filename: str,
    *,
    calendar_id: str,
    exchange: str = "NSE",
    market_segment: str = "CM",
    source_reference: str,
    coverage_start: str | None = None,
    coverage_end: str | None = None,
    verification_status: CalendarState = "VERIFIED",
    root: Path | None = None,
) -> dict[str, Any]:
    """Import multi-year authoritative calendar sessions from CSV or JSON."""
    lower = filename.lower()
    if lower.endswith(".json"):
        doc = json.loads(raw_bytes.decode("utf-8"))
        rows = doc if isinstance(doc, list) else (doc.get("sessions") or doc.get("data") or [])
        if isinstance(doc, dict) and doc.get("CM") and exchange == "NSE":
            # Support direct NSE holiday-master JSON format for a year
            holidays_raw = doc.get(market_segment) or doc.get("CM") or []
            parsed_dates = [datetime.strptime(x["tradingDate"], "%d-%b-%Y").date().isoformat() for x in holidays_raw]
            yr = parsed_dates[0][:4]
            c_start = coverage_start or f"{yr}-01-01"
            c_end = coverage_end or f"{yr}-12-31"
            events = [
                {
                    "date": datetime.strptime(x["tradingDate"], "%d-%b-%Y").date().isoformat(),
                    "description": x.get("description", ""),
                    "holiday_type": "TRADING_HOLIDAY",
                    "closed_exchanges": [exchange],
                    "open_exchanges": [],
                }
                for x in holidays_raw
            ]
            built = _build_session_records(
                exchange,
                market_segment,
                events,
                start=c_start,
                end=c_end,
                source_reference=source_reference,
                retrieved_at=datetime.now(UTC).isoformat(),
                verification_status=verification_status,
            )
            return register_calendar(
                calendar_id=calendar_id,
                exchange=exchange,
                market_segment=market_segment,
                sessions=built["session_records"],
                coverage_start=built["coverage_start"],
                coverage_end=built["coverage_end"],
                source_reference=source_reference,
                retrieved_at=built["retrieved_at"],
                verification_status=verification_status,
                root=root,
            )
    else:
        frame = pd.read_csv(pd.io.common.BytesIO(raw_bytes))
        date_col = "session_date" if "session_date" in frame.columns else "date"
        if date_col not in frame.columns or frame.empty:
            raise ValueError("Calendar file must include a 'date' or 'session_date' column")
        rows = frame.rename(columns={date_col: "session_date"}).to_dict(orient="records")

    if not rows:
        raise ValueError("Authoritative calendar file contained no session rows")
    dates = [
        date.fromisoformat(str(r["session_date"] if isinstance(r, dict) else r)[:10]).isoformat()
        for r in rows
    ]
    c_start = coverage_start or min(dates)
    c_end = coverage_end or max(dates)
    return register_calendar(
        calendar_id=calendar_id,
        exchange=exchange,
        market_segment=market_segment,
        sessions=rows,
        coverage_start=c_start,
        coverage_end=c_end,
        source_reference=source_reference,
        verification_status=verification_status,
        root=root,
    )


def sync_nse_holiday_master(root: Path | None = None) -> dict[str, Any]:
    """Fetch official NSE trading holiday master JSON (public endpoint, current year)."""
    url = "https://www.nseindia.com/api/holiday-master?type=trading"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        raw = resp.read()
    doc = json.loads(raw)
    cm_rows = doc.get("CM") or []
    yr = datetime.strptime(cm_rows[0]["tradingDate"], "%d-%b-%Y").year if cm_rows else datetime.now(UTC).year
    return import_authoritative_calendar(
        raw,
        "nse_holiday_master.json",
        calendar_id=f"NSE_OFFICIAL_{yr}_CM",
        exchange="NSE",
        market_segment="CM",
        source_reference=url,
        coverage_start=f"{yr}-01-01",
        coverage_end=f"{yr}-12-31",
        verification_status="VERIFIED",
        root=root,
    )


def list_calendars(root: Path | None = None) -> list[dict[str, Any]]:
    target_root = root if root is not None else get_root()
    out: dict[str, dict[str, Any]] = {
        cid: dict(cal) for cid, cal in BUILTIN_CALENDARS.items()
    }
    if (target_root / "catalog.duckdb").is_file():
        with connect(target_root) as db:
            rows = db.execute("SELECT sessions_json FROM calendar_registry ORDER BY calendar_id").fetchall()
        for row in rows:
            if row and row[0]:
                cal = json.loads(row[0])
                out[cal["calendar_id"]] = cal
    return list(out.values())


def get_calendar(calendar_id: str = "NSE_EQUITY_2026_V1", root: Path | None = None) -> dict[str, Any]:
    if calendar_id in BUILTIN_CALENDARS:
        return BUILTIN_CALENDARS[calendar_id]
    target_root = root if root is not None else get_root()
    with connect(target_root) as db:
        row = db.execute(
            "SELECT sessions_json FROM calendar_registry WHERE calendar_id=?", [calendar_id]
        ).fetchone()
    if row and row[0]:
        return json.loads(row[0])
    raise ValueError(f"Unknown built-in or registered calendar: {calendar_id}")


def parse_custom_calendar(sessions: pd.DataFrame) -> tuple[pd.DatetimeIndex, str]:
    """Validate a user-supplied CSV calendar with a 'date' column (YYYY-MM-DD)."""
    if "date" not in sessions or sessions.empty:
        raise ValueError("Calendar CSV needs a date column with one trading date per row")
    dates = pd.DatetimeIndex(pd.to_datetime(sessions["date"], format="%Y-%m-%d", errors="raise"))
    if dates.has_duplicates or dates.hasnans:
        raise ValueError("Duplicate or missing calendar date")
    calendar = dates.tz_localize("Asia/Kolkata").sort_values()
    calendar_hash = hashlib.sha256("\n".join(map(str, calendar)).encode()).hexdigest()
    return calendar, calendar_hash


def _count_calendar_gaps(
    bars: pd.DataFrame, cal_index: pd.DatetimeIndex
) -> tuple[int, int]:
    missing = off_calendar = 0
    for _, part in bars.groupby("symbol"):
        observed = pd.DatetimeIndex(part.timestamp.dt.normalize().unique())
        expected = cal_index[(cal_index >= observed.min()) & (cal_index <= observed.max())]
        missing += len(expected.difference(observed))
        off_calendar += len(observed.difference(expected))
    return missing, off_calendar


def _resolve_verified_multi_year_union(
    min_day: date, max_day: date, exchange: str = "NSE", root: Path | None = None
) -> dict[str, Any] | None:
    """Combine registered verified calendars covering [min_day, max_day] without fabricating gaps."""
    cals = [
        c
        for c in list_calendars(root)
        if c.get("exchange") == exchange and c.get("verification_status") == "VERIFIED"
    ]
    overlapping = [
        c
        for c in cals
        if date.fromisoformat(c["coverage_start"]) <= max_day
        and date.fromisoformat(c["coverage_end"]) >= min_day
    ]
    if not overlapping:
        return None

    # Check if every calendar day in [min_day..max_day] belongs to at least one verified calendar range
    covered_days: set[date] = set()
    sessions_union: set[str] = set()
    ids: list[str] = []
    hashes: list[str] = []
    for c in sorted(overlapping, key=lambda x: x["coverage_start"]):
        cs = max(min_day, date.fromisoformat(c["coverage_start"]))
        ce = min(max_day, date.fromisoformat(c["coverage_end"]))
        for d in pd.date_range(cs, ce, freq="D"):
            covered_days.add(d.date())
        sessions_union.update(c.get("sessions", []))
        ids.append(c["calendar_id"])
        hashes.append(c.get("version_hash", ""))

    total_days_needed = (max_day - min_day).days + 1
    full_cov = len(covered_days) >= total_days_needed
    state: CalendarState = "VERIFIED" if full_cov else "PARTIAL"
    return {
        "state": state,
        "calendar_ids": ids,
        "union_hash": hashlib.sha256("|".join(hashes).encode()).hexdigest() if len(ids) > 1 else hashes[0],
        "covered_ranges": [(c["coverage_start"], c["coverage_end"]) for c in overlapping],
        "sessions": sorted(sessions_union),
        "single_id": ids[0] if len(ids) == 1 else "+".join(ids),
        "single_builtin": len(ids) == 1 and ids[0] == "NSE_EQUITY_2026_V1",
    }


def evaluate_sessions_against_calendar(
    bars: pd.DataFrame,
    *,
    sessions: pd.DataFrame | None = None,
    calendar_id: str | None = None,
    require_verified_calendar: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Evaluate missing/off-calendar sessions using custom CSV or versioned multi-year exchange calendar."""
    min_day = bars.timestamp.min().normalize()
    max_day = bars.timestamp.max().normalize()

    if sessions is not None:
        calendar, cal_hash = parse_custom_calendar(sessions)
        if calendar.min() > min_day or calendar.max() < max_day:
            raise ValueError("Provide a trading calendar spanning the full input range")
        missing, off_calendar = _count_calendar_gaps(bars, calendar)
        return {
            "calendar": "User-supplied trading dates",
            "calendar_id": "CUSTOM_CSV",
            "calendar_hash": cal_hash,
            "calendar_state": "VERIFIED",
            "calendar_verified_for_acceptance": True,
            "calendar_warning": None,
            "missing_symbol_sessions": missing,
            "off_calendar_symbol_sessions": off_calendar,
        }

    if calendar_id is not None:
        cal = get_calendar(calendar_id, root=root)
        cov_start = pd.Timestamp(cal["coverage_start"], tz="Asia/Kolkata")
        cov_end = pd.Timestamp(cal["coverage_end"], tz="Asia/Kolkata")
        cal_index = pd.DatetimeIndex(
            pd.to_datetime(cal["sessions"], format="%Y-%m-%d")
        ).tz_localize("Asia/Kolkata")
        if max_day < cov_start or min_day > cov_end:
            msg = (
                f"Input dates ({min_day.date()}..{max_day.date()}) fall completely outside "
                f"covered schedule {cal['calendar_id']} ({cal['coverage_start']}..{cal['coverage_end']}); "
                "calendar state is OUTSIDE_COVERAGE."
            )
            if require_verified_calendar:
                raise ValueError(msg)
            return {
                "calendar": f"{cal['calendar_id']} (outside coverage)",
                "calendar_id": cal["calendar_id"],
                "calendar_hash": cal["version_hash"],
                "calendar_state": "OUTSIDE_COVERAGE",
                "calendar_verified_for_acceptance": False,
                "calendar_warning": msg,
                "missing_symbol_sessions": 0,
                "off_calendar_symbol_sessions": 0,
            }
        if min_day < cov_start or max_day > cov_end:
            warning = (
                f"Input dates ({min_day.date()}..{max_day.date()}) fall partially outside "
                f"covered schedule {cal['calendar_id']} ({cal['coverage_start']}..{cal['coverage_end']}); "
                "supply a custom/multi-year calendar for uncovered dates."
            )
            if require_verified_calendar:
                raise ValueError(warning)
            covered_bars = bars[
                (bars.timestamp.dt.normalize() >= cov_start)
                & (bars.timestamp.dt.normalize() <= cov_end)
            ]
            missing, off_calendar = (
                _count_calendar_gaps(covered_bars, cal_index) if not covered_bars.empty else (0, 0)
            )
            return {
                "calendar": f"{cal['calendar_id']} (partial coverage)",
                "calendar_id": cal["calendar_id"],
                "calendar_hash": cal["version_hash"],
                "calendar_state": "PARTIAL",
                "calendar_verified_for_acceptance": False,
                "calendar_warning": warning,
                "missing_symbol_sessions": missing,
                "off_calendar_symbol_sessions": off_calendar,
            }
        missing, off_calendar = _count_calendar_gaps(bars, cal_index)
        return {
            "calendar": cal["calendar_id"],
            "calendar_id": cal["calendar_id"],
            "calendar_hash": cal["version_hash"],
            "calendar_state": "VERIFIED",
            "calendar_verified_for_acceptance": True,
            "calendar_warning": None,
            "missing_symbol_sessions": missing,
            "off_calendar_symbol_sessions": off_calendar,
        }

    # Evaluate across any registered/built-in verified calendars without guessing missing years
    union = _resolve_verified_multi_year_union(min_day.date(), max_day.date(), "NSE", root=root)
    if union is not None:
        cal_index = pd.DatetimeIndex(
            pd.to_datetime(union["sessions"], format="%Y-%m-%d")
        ).tz_localize("Asia/Kolkata")
        if union["state"] == "VERIFIED":
            missing, off_calendar = _count_calendar_gaps(bars, cal_index)
            return {
                "calendar": f"{union['single_id']} ({'auto-matched 2026' if union['single_builtin'] else 'multi-year registry'})",
                "calendar_id": union["single_id"],
                "calendar_hash": None if union["single_builtin"] else union["union_hash"],
                "calendar_state": "VERIFIED",
                "calendar_verified_for_acceptance": True,
                "calendar_warning": None,
                "missing_symbol_sessions": missing,
                "off_calendar_symbol_sessions": off_calendar,
            }
        # Partial coverage across multiple years
        covered_mask = pd.Series(False, index=bars.index)
        norm = bars.timestamp.dt.normalize()
        for cs_s, ce_s in union["covered_ranges"]:
            cs_t = pd.Timestamp(cs_s, tz="Asia/Kolkata")
            ce_t = pd.Timestamp(ce_s, tz="Asia/Kolkata")
            covered_mask = covered_mask | ((norm >= cs_t) & (norm <= ce_t))
        covered_bars = bars.loc[covered_mask]
        missing, off_calendar = (
            _count_calendar_gaps(covered_bars, cal_index) if not covered_bars.empty else (0, 0)
        )
        msg = (
            f"Dates {min_day.date()}..{max_day.date()} only partially covered by verified calendars "
            f"({union['single_id']}); exploratory only until uncovered years are imported."
        )
        if require_verified_calendar:
            raise ValueError(msg)
        return {
            "calendar": f"{union['single_id']} (partial coverage)",
            "calendar_id": union["single_id"],
            "calendar_hash": union["union_hash"],
            "calendar_state": "PARTIAL",
            "calendar_verified_for_acceptance": False,
            "calendar_warning": msg,
            "missing_symbol_sessions": missing,
            "off_calendar_symbol_sessions": off_calendar,
        }

    msg = (
        f"No sourced holiday calendar covers {min_day.date()}..{max_day.date()}; "
        "built-in NSE schedule covers 2026-01-01..2026-12-31 only."
    )
    if require_verified_calendar:
        raise ValueError(msg)
    return {
        "calendar": "Weekday screen only; holidays and special sessions unverified",
        "calendar_id": None,
        "calendar_hash": None,
        "calendar_state": "UNVERIFIED",
        "calendar_verified_for_acceptance": False,
        "calendar_warning": msg,
        "missing_symbol_sessions": 0,
        "off_calendar_symbol_sessions": 0,
    }
