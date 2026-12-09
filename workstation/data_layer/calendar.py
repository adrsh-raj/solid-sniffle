"""Versioned exchange trading calendars (NSE, MCX, FX) and custom CSV calendar validation."""
from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any

import pandas as pd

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


def _build_exchange_sessions(exchange: str, start: str = "2026-01-01", end: str = "2026-12-31") -> dict[str, Any]:
    closed_dates = {
        ev["date"]
        for ev in _UPSTOX_2026_EVENTS
        if ev["holiday_type"] == "TRADING_HOLIDAY" and exchange in ev["closed_exchanges"]
    }
    special_open = {
        ev["date"]: ev["description"]
        for ev in _UPSTOX_2026_EVENTS
        if ev["holiday_type"] == "SPECIAL_TIMING" and exchange in ev["open_exchanges"]
    }
    all_days = pd.date_range(start, end, freq="D")
    sessions: list[str] = []
    for day in all_days:
        ds = day.strftime("%Y-%m-%d")
        if ds in special_open or day.weekday() < 5 and ds not in closed_dates:
            sessions.append(ds)
    payload = {
        "exchange": exchange,
        "coverage_start": start,
        "coverage_end": end,
        "source": "https://api.upstox.com/v2/market/holidays (captured 2026-12-09)",
        "sessions": sessions,
        "holidays": sorted(closed_dates),
        "special_sessions": special_open,
    }
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    payload["version_hash"] = digest
    return payload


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


def get_calendar(calendar_id: str = "NSE_EQUITY_2026_V1") -> dict[str, Any]:
    if calendar_id not in BUILTIN_CALENDARS:
        raise ValueError(f"Unknown built-in calendar: {calendar_id}")
    return BUILTIN_CALENDARS[calendar_id]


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


def evaluate_sessions_against_calendar(
    bars: pd.DataFrame,
    *,
    sessions: pd.DataFrame | None = None,
    calendar_id: str | None = None,
) -> dict[str, Any]:
    """Evaluate missing/off-calendar sessions using custom CSV or versioned exchange calendar."""
    group = bars.groupby("symbol")
    min_day = bars.timestamp.min().normalize()
    max_day = bars.timestamp.max().normalize()

    if sessions is not None:
        calendar, cal_hash = parse_custom_calendar(sessions)
        if calendar.min() > min_day or calendar.max() < max_day:
            raise ValueError("Provide a trading calendar spanning the full input range")
        missing = off_calendar = 0
        for _, part in group:
            observed = pd.DatetimeIndex(part.timestamp.dt.normalize().unique())
            expected = calendar[(calendar >= observed.min()) & (calendar <= observed.max())]
            missing += len(expected.difference(observed))
            off_calendar += len(observed.difference(expected))
        return {
            "calendar": "User-supplied trading dates",
            "calendar_id": "CUSTOM_CSV",
            "calendar_hash": cal_hash,
            "calendar_warning": None,
            "missing_symbol_sessions": missing,
            "off_calendar_symbol_sessions": off_calendar,
        }

    if calendar_id is not None:
        cal = get_calendar(calendar_id)
        cov_start = pd.Timestamp(cal["coverage_start"], tz="Asia/Kolkata")
        cov_end = pd.Timestamp(cal["coverage_end"], tz="Asia/Kolkata")
        cal_index = pd.DatetimeIndex(
            pd.to_datetime(cal["sessions"], format="%Y-%m-%d")
        ).tz_localize("Asia/Kolkata")
        warning = None
        if min_day < cov_start or max_day > cov_end:
            warning = (
                f"Input dates ({min_day.date()}..{max_day.date()}) fall partially or wholly outside "
                f"covered schedule {cal['calendar_id']} ({cal['coverage_start']}..{cal['coverage_end']}); "
                "supply a custom calendar CSV for uncovered years."
            )
            missing = off_calendar = 0
            covered_bars = bars[(bars.timestamp.dt.normalize() >= cov_start) & (bars.timestamp.dt.normalize() <= cov_end)]
            if not covered_bars.empty:
                for _, part in covered_bars.groupby("symbol"):
                    observed = pd.DatetimeIndex(part.timestamp.dt.normalize().unique())
                    expected = cal_index[(cal_index >= observed.min()) & (cal_index <= observed.max())]
                    missing += len(expected.difference(observed))
                    off_calendar += len(observed.difference(expected))
            return {
                "calendar": f"{cal['calendar_id']} (partial coverage)",
                "calendar_id": cal["calendar_id"],
                "calendar_hash": cal["version_hash"],
                "calendar_warning": warning,
                "missing_symbol_sessions": missing,
                "off_calendar_symbol_sessions": off_calendar,
            }
        missing = off_calendar = 0
        for _, part in group:
            observed = pd.DatetimeIndex(part.timestamp.dt.normalize().unique())
            expected = cal_index[(cal_index >= observed.min()) & (cal_index <= observed.max())]
            missing += len(expected.difference(observed))
            off_calendar += len(observed.difference(expected))
        return {
            "calendar": cal["calendar_id"],
            "calendar_id": cal["calendar_id"],
            "calendar_hash": cal["version_hash"],
            "calendar_warning": None,
            "missing_symbol_sessions": missing,
            "off_calendar_symbol_sessions": off_calendar,
        }

    # Check if dates are inside default NSE 2026 schedule; if so apply it automatically as advisory metadata
    default_cal = get_calendar("NSE_EQUITY_2026_V1")
    cov_start = date.fromisoformat(default_cal["coverage_start"])
    cov_end = date.fromisoformat(default_cal["coverage_end"])
    if cov_start <= min_day.date() <= cov_end and cov_start <= max_day.date() <= cov_end:
        cal_index = pd.DatetimeIndex(
            pd.to_datetime(default_cal["sessions"], format="%Y-%m-%d")
        ).tz_localize("Asia/Kolkata")
        missing = off_calendar = 0
        for _, part in group:
            observed = pd.DatetimeIndex(part.timestamp.dt.normalize().unique())
            expected = cal_index[(cal_index >= observed.min()) & (cal_index <= observed.max())]
            missing += len(expected.difference(observed))
            off_calendar += len(observed.difference(expected))
        return {
            "calendar": "NSE_EQUITY_2026_V1 (auto-matched 2026)",
            "calendar_id": default_cal["calendar_id"],
            "calendar_hash": None,
            "calendar_warning": None,
            "missing_symbol_sessions": missing,
            "off_calendar_symbol_sessions": off_calendar,
        }

    return {
        "calendar": "Weekday screen only; holidays and special sessions unverified",
        "calendar_id": None,
        "calendar_hash": None,
        "calendar_warning": (
            f"No sourced holiday calendar covers {min_day.date()}..{max_day.date()}; "
            "built-in NSE schedule covers 2026-01-01..2026-12-31 only."
        ),
        "missing_symbol_sessions": 0,
        "off_calendar_symbol_sessions": 0,
    }
