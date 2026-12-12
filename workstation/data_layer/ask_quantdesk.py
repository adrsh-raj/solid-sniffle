"""Read-only Ask QuantDesk router, deterministic FII/Nifty research tools, and grounded Qwen explainer."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
from collections import OrderedDict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pandas as pd

from . import flows
from .calendar import BUILTIN_CALENDARS
from .store import connect, get_root

IST = ZoneInfo("Asia/Kolkata")

NIFTY50_INDEX_INSTRUMENT_ID = "NSE_INDEX|Nifty 50"
NIFTY50_INDEX_SYMBOL = "NIFTY50_IDX"

SUPPORTED_EXAMPLE_QUESTIONS: tuple[str, ...] = (
    "How much daily FII cash-flow history do I have?",
    "After FII net selling, how often did Nifty 50 fall the next trading day?",
)

_PREFERRED_VENUES: tuple[str, ...] = (
    "NSE_ONLY",
    "NSE_BSE_MSEI_COMBINED",
    "NSE_BSE_MSEI",
    "NSDL_FPI",
)

_FINALITY_RANK: dict[str, int] = {
    "final": 4,
    "revised": 3,
    "provisional": 2,
}

# Process-local bounded store keeping verified snapshots so "Explain with Qwen" binds strictly to the displayed result
# without re-opening DuckDB or accepting forged client numbers.
_ASK_RESULT_CACHE_MAX = 256
_ASK_RESULT_CACHE: OrderedDict[str, dict[str, Any]] = OrderedDict()
_ASK_HMAC_KEY = secrets.token_bytes(32)

_UNSUPPORTED_INSTRUMENT_RE = re.compile(
    r"\b(bank\s*nifty|nifty\s*bank|banknifty|fin\s*nifty|finnifty|midcap|smallcap|sensex|"
    r"nifty\s*500|nifty\s*100|nifty\s*200|nifty\s*it|nifty\s*pharma|nifty\s*auto|"
    r"nifty\s*fmcg|nifty\s*metal|nifty\s*realty|nifty\s*energy)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_HORIZON_RE = re.compile(
    r"\b(two|2|three|3|four|4|five|5|ten|10|paanch|panch|teen|do)\s+days?\b|\b5d\b|\b5-day\b|"
    r"\bnext\s+week\b|\bweekly\b|\b1\s*week\b|\b5\s*trading\s*days?\b|\bfive\s+days?\s+later\b|"
    r"\bintraday\b|\bsame\s+day\b|\bhours?\b|\b15m\b|\b5m\b|\b1h\b",
    re.IGNORECASE,
)
_UNSUPPORTED_FLOW_SCOPE_RE = re.compile(
    r"\b(monthly|month-wise|monthwise|mahine|maheena|dii\s+inflows?|dii\s+flows?|dii\s+data|"
    r"futures|options|f&o|fno|participant\s+oi|\boi\b|open\s+interest|derivatives)\b",
    re.IGNORECASE,
)
_UNSUPPORTED_BUY_STUDY_RE = re.compile(
    r"\b(after\s+fii\s+(?:net\s+)?buying|fii\s+net\s+buying|fii\s+inflows?)\b",
    re.IGNORECASE,
)
_FII_MENTION_RE = re.compile(r"\b(fii|fpi|fii/fpi|fii/dii|foreign\s+institutional)\b", re.IGNORECASE)
_NIFTY_MENTION_RE = re.compile(r"\b(nifty\s*50|nifty50|nifty)\b", re.IGNORECASE)
_SELLING_CUE_RE = re.compile(r"\b(sell|selling|sold|outflow|outflows|negative|becha|bikwali|bech)\b", re.IGNORECASE)
_DECLINE_CUE_RE = re.compile(
    r"\b(fall|fell|drop|dropped|decline|declined|down|lower|loss|red|gira|giri|girna|girta|"
    r"kitni\s+baar|how\s+often|percentage|percent|rate|chance)\b|%",
    re.IGNORECASE,
)
_NEXT_SESSION_CUE_RE = re.compile(
    r"\b(next\s+(?:trading\s+)?(?:day|session)|following\s+(?:trading\s+)?(?:day|session)|"
    r"followed\s+by|agla|agle\s+din|kal|t\+1|after|ke\s+baad)\b",
    re.IGNORECASE,
)
_COVERAGE_CUE_RE = re.compile(
    r"\b(history|coverage|how\s+much|how\s+many|dates?|latest|recent|till|until|upto|up\s+to|"
    r"through|since|range|period|source|sources|venue|venues|kab\s+tak|kahan\s+tak|"
    r"kitni|kitne|tareekh|kya\s+hai|available|sync|records?|rows?|data\s+hai)\b",
    re.IGNORECASE,
)
_FUTURE_CLAIM_RE = re.compile(
    r"\b(in\s+the\s+future|future\s+date|hasn['’]t\s+happened|has\s+not\s+happened|not\s+yet\s+occurred|upcoming\s+date)\b",
    re.IGNORECASE,
)
_PCT_TOKEN_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*%")
_FRAC_TOKEN_RE = re.compile(r"\b(\d+)\s*/\s*(\d+)\b")
_DATE_TOKEN_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_TIME_TOKEN_RE = re.compile(
    r"\b\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:\d{2})?(?:\s*(?:AM|PM|am|pm))?\b|\b\d{1,2}\s*(?:AM|PM|am|pm)\b"
)
_INT_TOKEN_RE = re.compile(r"\b\d+\b")


def _parse_iso_dt_ist(raw: Any) -> datetime | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def _format_iso_ist(raw: Any) -> str | None:
    dt = _parse_iso_dt_ist(raw)
    return dt.isoformat(timespec="seconds") if dt is not None else None


def describe_date_relation(obs_date: str | None, as_of_dt: datetime) -> dict[str, Any]:
    """Compute exact calendar relationship in application code so Qwen does not guess future vs historical."""
    as_of_d = as_of_dt.astimezone(IST).date()
    if not obs_date:
        return {
            "as_of_date_ist": as_of_d.isoformat(),
            "observation_date": None,
            "days_before_as_of": None,
            "temporal_relation": "no observation available",
        }
    obs_d = date.fromisoformat(str(obs_date)[:10])
    delta = (as_of_d - obs_d).days
    if delta > 0:
        unit = "day" if delta == 1 else "days"
        rel = f"historical observation ({delta} {unit} before as-of date {as_of_d.isoformat()})"
    elif delta == 0:
        rel = f"same calendar day as as-of date ({as_of_d.isoformat()})"
    else:
        ahead = -delta
        unit = "day" if ahead == 1 else "days"
        rel = f"observation dated {ahead} {unit} after as-of date {as_of_d.isoformat()}"
    return {
        "as_of_date_ist": as_of_d.isoformat(),
        "observation_date": obs_d.isoformat(),
        "days_before_as_of": delta,
        "temporal_relation": rel,
    }


def classify_ask_question(question: str, *, root: Path | None = None) -> dict[str, Any]:
    """Deterministic intent router separating supported research capabilities cleanly from unsupported or ambiguous queries."""
    q = str(question or "").strip()
    if not q:
        raise ValueError("Question cannot be empty.")

    from .company_research import get_supported_research_capabilities

    caps = get_supported_research_capabilities(root=root)
    dynamic_examples = [c["example_question"] for c in caps if c.get("example_question")] or list(SUPPORTED_EXAMPLE_QUESTIONS)
    cap_titles = "; ".join(c["title"] for c in caps)

    def _unsupported(reason: str, *, explicit_block: bool = True) -> dict[str, Any]:
        return {
            "intent": "unsupported",
            "explicit_block": explicit_block,
            "reason": reason,
            "normalized_question": q,
            "supported_examples": dynamic_examples,
            "supported_capabilities": caps,
        }

    if _UNSUPPORTED_INSTRUMENT_RE.search(q):
        return _unsupported(
            "Other equity indices (such as Bank Nifty, Sensex, or sectoral/midcap indices) are outside supported tools. Choose one of the supported capabilities below."
        )
    if _UNSUPPORTED_FLOW_SCOPE_RE.search(q):
        return _unsupported(
            "Monthly aggregates, DII-only flow breakdowns, and derivatives/OI series are not supported in Ask QuantDesk."
        )
    if _UNSUPPORTED_HORIZON_RE.search(q):
        return _unsupported(
            "Only the immediate next scheduled NSE trading session (t+1) is supported for the Nifty 50 event study."
        )
    if _UNSUPPORTED_BUY_STUDY_RE.search(q):
        return _unsupported(
            "Only negative FII/FPI daily net cash flow days (net_cr < 0) followed by Nifty 50 next-session declines are supported."
        )

    has_fii = bool(_FII_MENTION_RE.search(q))
    has_nifty = bool(_NIFTY_MENTION_RE.search(q))
    has_selling = bool(_SELLING_CUE_RE.search(q))
    has_decline = bool(_DECLINE_CUE_RE.search(q))
    has_next = bool(_NEXT_SESSION_CUE_RE.search(q))
    has_coverage = bool(_COVERAGE_CUE_RE.search(q))

    # Tool B: Next-session Nifty 50 decline after FII net selling
    if has_fii and has_selling and has_nifty and (has_decline or has_next):
        return {
            "intent": "nifty_decline_after_fii_selling",
            "explicit_block": False,
            "reason": "Matched FII net selling + Nifty 50 next-session decline event study.",
            "normalized_question": q,
            "supported_examples": dynamic_examples,
            "supported_capabilities": caps,
        }

    # Tool A: Daily FII cash-flow coverage (never match bare "FII" without coverage/history cues)
    if has_fii and has_coverage and not has_nifty and not has_selling:
        return {
            "intent": "daily_fii_coverage",
            "explicit_block": False,
            "reason": "Matched verified daily FII/FPI cash-flow coverage lookup.",
            "normalized_question": q,
            "supported_examples": dynamic_examples,
            "supported_capabilities": caps,
        }

    # Research Explorer: multi-series commodities / FX / macro / cross-asset questions
    from .research_explorer import is_research_explorer_question

    if is_research_explorer_question(q):
        return {
            "intent": "research_explorer",
            "explicit_block": False,
            "reason": "Matched multi-series Research Explorer workflow.",
            "normalized_question": q,
            "supported_examples": dynamic_examples,
            "supported_capabilities": caps,
        }

    if has_fii and not has_coverage and not (has_nifty and has_selling):
        return _unsupported(
            "Mentioning FII alone is ambiguous. Choose verified daily FII coverage, the Nifty 50 next-session decline study, or a cross-asset FPI relationship query."
        )

    return _unsupported(
        f"No exact local series or company match found for \"{q}\". Supported workspace capabilities: {cap_titles}. You can also click Search online beside the box.",
        explicit_block=False,
    )


def _fetch_last_cash_sync_ist(conn: duckdb.DuckDBPyConnection) -> str | None:
    try:
        row = conn.execute(
            "SELECT last_success_at FROM feed_sync_state WHERE feed_key = 'cash_fii_dii' ORDER BY last_success_at DESC NULLS LAST LIMIT 1"
        ).fetchone()
    except duckdb.Error:
        return None
    if row and row[0]:
        return _format_iso_ist(row[0])
    return None


def _compute_result_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sign_result_id(result_id: str, evidence_sha256: str) -> str:
    msg = f"{result_id}:{evidence_sha256}".encode("utf-8")
    return hmac.new(_ASK_HMAC_KEY, msg, hashlib.sha256).hexdigest()


def _cache_verified_ask_result(resp: dict[str, Any]) -> dict[str, Any]:
    rid = resp["result_id"]
    _ASK_RESULT_CACHE[rid] = resp
    _ASK_RESULT_CACHE.move_to_end(rid)
    while len(_ASK_RESULT_CACHE) > _ASK_RESULT_CACHE_MAX:
        _ASK_RESULT_CACHE.popitem(last=False)
    return resp


def resolve_cached_ask_result(result_id: str | None, client_snapshot: dict[str, Any] | None = None) -> dict[str, Any] | None:
    rid = str(result_id or "").strip()
    if rid and rid in _ASK_RESULT_CACHE:
        return _ASK_RESULT_CACHE[rid]
    if isinstance(client_snapshot, dict):
        snap_rid = str(client_snapshot.get("result_id") or "")
        snap_sha = str(client_snapshot.get("evidence_sha256") or "")
        snap_sig = str(client_snapshot.get("result_sig") or "")
        if snap_rid and snap_sha and snap_sig and hmac.compare_digest(snap_sig, _sign_result_id(snap_rid, snap_sha)):
            body_for_hash = {
                "intent": client_snapshot.get("intent"),
                "status": client_snapshot.get("status"),
                "result": client_snapshot.get("result"),
                "queried_at_ist": client_snapshot.get("queried_at_ist"),
            }
            if hmac.compare_digest(snap_sha, _compute_result_digest(body_for_hash)):
                return client_snapshot
    return None


def run_daily_fii_coverage_tool(
    question: str,
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Tool A: Read-only verified daily FII/FPI cash-flow coverage reusing flows.get_fii_cash_coverage()."""
    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        cov = flows.get_fii_cash_coverage(db=conn, root=root)
        bounds = conn.execute(
            """
            SELECT min(substr(trim(session_date), 1, 10)),
                   count(*)
            FROM fii_dii_cash_flows
            WHERE lower(trim(coalesce(frequency, ''))) = 'daily'
              AND upper(trim(coalesce(investor_category, ''))) IN ('FII', 'FPI')
              AND net_cr IS NOT NULL
              AND NOT isnan(net_cr)
              AND upper(trim(coalesce(quality_disposition, ''))) NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
            """
        ).fetchone()
        venue_rows = conn.execute(
            """
            SELECT DISTINCT venue_scope, source
            FROM fii_dii_cash_flows
            WHERE lower(trim(coalesce(frequency, ''))) = 'daily'
              AND upper(trim(coalesce(investor_category, ''))) IN ('FII', 'FPI')
              AND net_cr IS NOT NULL
              AND NOT isnan(net_cr)
              AND upper(trim(coalesce(quality_disposition, ''))) NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
            ORDER BY venue_scope, source
            """
        ).fetchall()
        last_sync_ist = _fetch_last_cash_sync_ist(conn)

        cnt = int(cov["distinct_dates_count"])
        latest_d = cov["latest_trading_date"]
        earliest_d = str(bounds[0]) if bounds and bounds[0] else None
        eligible_rows = int(bounds[1] or 0) if bounds else 0
        queried_dt = _parse_iso_dt_ist(cov["queried_at_ist"]) or datetime.now(IST)
        date_ctx = describe_date_relation(latest_d, queried_dt)

        latest_sources = cov["latest_date_sources"]
        src_labels = [f"{s['source']} ({s['venue_scope']})" for s in latest_sources]
        all_source_pairs = [{"venue_scope": str(r[0]), "source": str(r[1])} for r in venue_rows]

        if cnt == 0 or not latest_d:
            status = "insufficient_data"
            answer = "0 distinct daily FII/FPI cash trading dates are stored in verified SQL records (latest date: None)."
            obs_period = None
            limitations = [
                "No verified daily FII/FPI cash rows exist in fii_dii_cash_flows (monthly REFERENCE_ONLY and QUARANTINED rows are excluded).",
            ]
        else:
            status = "ok"
            obs_period = latest_d if earliest_d == latest_d else f"{earliest_d} to {latest_d}"
            date_word = "trading date" if cnt == 1 else "trading dates"
            src_txt = ", ".join(src_labels) if src_labels else "unknown source"
            answer = (
                f"QuantDesk has {cnt} distinct daily FII/FPI cash {date_word}, "
                f"latest trading date {latest_d} from {src_txt}."
            )
            limitations = [
                "Includes only verified daily FII/FPI cash rows in INR crore (excludes monthly REFERENCE_ONLY aggregates, QUARANTINED rows, DII rows, and futures/options OI).",
                "Latest trading date reflects market observation date; NSE daily cash data is normally provisional and released post-close (~18:30 IST).",
            ]
            if cnt == 1:
                limitations.insert(0, f"Single-date history: only {latest_d} is currently present in verified daily FII/FPI cash records.")

        result_obj = {
            "distinct_dates_count": cnt,
            "eligible_rows_count": eligible_rows,
            "earliest_trading_date": earliest_d,
            "latest_trading_date": latest_d,
            "observation_period": obs_period,
            "latest_date_sources": latest_sources,
            "all_eligible_sources": all_source_pairs,
            "queried_at_ist": cov["queried_at_ist"],
            "last_successful_sync_ist": last_sync_ist,
            "temporal_relation": date_ctx["temporal_relation"],
        }
        return {
            "intent": "daily_fii_coverage",
            "status": status,
            "question": question,
            "answer": answer,
            "result": result_obj,
            "source_metadata": {
                "table": "fii_dii_cash_flows",
                "sources": src_labels,
                "venues": sorted({s["venue_scope"] for s in latest_sources}) if latest_sources else [],
                "sync_feed": "cash_fii_dii",
                "last_successful_sync_ist": last_sync_ist,
            },
            "queried_at_ist": cov["queried_at_ist"],
            "last_successful_sync_ist": last_sync_ist,
            "date_context": date_ctx,
            "calculation": {
                "formula": "count(DISTINCT substr(trim(session_date), 1, 10)) via flows.get_fii_cash_coverage()",
                "filters": [
                    "lower(trim(frequency)) = 'daily'",
                    "upper(trim(investor_category)) IN ('FII', 'FPI')",
                    "net_cr IS NOT NULL AND NOT isnan(net_cr)",
                    "upper(trim(quality_disposition)) NOT IN ('REFERENCE_ONLY', 'QUARANTINED')",
                ],
                "deduplication": "Distinct calendar session_date counts once even when multiple sources or venues report the same date.",
            },
            "limitations": limitations,
            "supported_examples": list(SUPPORTED_EXAMPLE_QUESTIONS),
            "database_summary": flows.format_database_summary(cov),
        }

    if db is not None:
        return _run(db)
    with connect(root) as conn:
        return _run(conn)


def _rank_cash_record(row: dict[str, Any]) -> tuple[int, float, float, float]:
    prov_rank = _FINALITY_RANK.get(str(row.get("provisional_status") or "").strip().lower(), 1)
    pub_dt = _parse_iso_dt_ist(row.get("published_at"))
    avail_dt = _parse_iso_dt_ist(row.get("available_at"))
    fetch_dt = _parse_iso_dt_ist(row.get("fetched_at") or row.get("first_seen_at"))
    return (
        prov_rank,
        pub_dt.timestamp() if pub_dt else float("-inf"),
        avail_dt.timestamp() if avail_dt else float("-inf"),
        fetch_dt.timestamp() if fetch_dt else float("-inf"),
    )


def _load_nse_equity_calendar(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Load NSE equity CM sessions without fabricating uncovered years."""
    registered: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            """
            SELECT calendar_id, verification_status, coverage_start, coverage_end, sessions_json
            FROM calendar_registry
            WHERE upper(coalesce(exchange, '')) = 'NSE'
              AND upper(coalesce(market_segment, '')) IN ('CM', 'EQ', 'EQUITY')
            ORDER BY calendar_id
            """
        ).fetchall()
    except duckdb.Error:
        rows = []

    for r in rows:
        try:
            doc = json.loads(r[4]) if r[4] else {}
        except Exception:
            continue
        c_start = str(r[2] or doc.get("coverage_start") or "")[:10]
        c_end = str(r[3] or doc.get("coverage_end") or "")[:10]
        if not c_start or not c_end:
            continue
        sess = sorted({str(s)[:10] for s in (doc.get("sessions") or []) if s})
        registered.append(
            {
                "calendar_id": str(r[0]),
                "verification_status": str(r[1] or "VERIFIED"),
                "coverage_start": c_start,
                "coverage_end": c_end,
                "sessions": sess,
                "builtin": False,
            }
        )

    verified_reg = [c for c in registered if c["verification_status"] == "VERIFIED"]
    active_reg = verified_reg if verified_reg else registered

    reg_ranges = [(date.fromisoformat(c["coverage_start"]), date.fromisoformat(c["coverage_end"])) for c in active_reg]
    all_cals = list(active_reg)

    # Built-in NSE_EQUITY_2026_V1 supplies 2026 schedule only where no registered calendar covers those dates.
    for cid, bcal in BUILTIN_CALENDARS.items():
        if bcal.get("exchange") != "NSE":
            continue
        bs = date.fromisoformat(bcal["coverage_start"])
        be = date.fromisoformat(bcal["coverage_end"])
        covered_by_reg = any(rs <= bs and re_ >= be for rs, re_ in reg_ranges)
        if not covered_by_reg:
            all_cals.append(
                {
                    "calendar_id": cid,
                    "verification_status": str(bcal.get("verification_status") or "VERIFIED"),
                    "coverage_start": bcal["coverage_start"],
                    "coverage_end": bcal["coverage_end"],
                    "sessions": sorted(str(s)[:10] for s in (bcal.get("sessions") or [])),
                    "builtin": True,
                }
            )

    # If a registered calendar partially overlaps built-in range (e.g. a holiday test on 2026), let registered sessions rule within reg_ranges.
    session_set: set[str] = set()
    for c in all_cals:
        if c["builtin"]:
            for s in c["sessions"]:
                sd = date.fromisoformat(s)
                if not any(rs <= sd <= re_ for rs, re_ in reg_ranges):
                    session_set.add(s)
        else:
            session_set.update(c["sessions"])

    covered_ranges = [(date.fromisoformat(c["coverage_start"]), date.fromisoformat(c["coverage_end"])) for c in all_cals]
    sorted_sessions = sorted(session_set)
    return {
        "calendar_ids": [c["calendar_id"] for c in all_cals],
        "covered_ranges": covered_ranges,
        "sessions": sorted_sessions,
        "session_index": {d: i for i, d in enumerate(sorted_sessions)},
    }


def _is_date_covered(d: date, ranges: list[tuple[date, date]]) -> bool:
    return any(s <= d <= e for s, e in ranges)


def _next_nse_session(session_date: str, cal: dict[str, Any]) -> tuple[str | None, str | None]:
    d = date.fromisoformat(session_date)
    ranges = cal["covered_ranges"]
    if not _is_date_covered(d, ranges):
        return None, "missing_nse_trading_calendar"
    idx = cal["session_index"].get(session_date)
    if idx is None:
        return None, "session_t_not_in_nse_calendar"
    sessions = cal["sessions"]
    if idx + 1 >= len(sessions):
        return None, "calendar_boundary_no_next_session"
    t_next = sessions[idx + 1]
    d_next = date.fromisoformat(t_next)
    # Ensure no uncovered multi-year gap lies between t and t+1.
    cur = d
    while cur <= d_next:
        if not _is_date_covered(cur, ranges):
            return None, "missing_next_session_calendar"
        cur = date.fromordinal(cur.toordinal() + 1)
    return t_next, None


def _load_nifty50_daily_closes(conn: duckdb.DuckDBPyConnection, root: Path | None) -> dict[str, Any]:
    """Read actual Nifty 50 Index (NSE_INDEX|Nifty 50 / NIFTY50_IDX, 1d) close prices cleanly."""
    resolved_root = Path(root) if root is not None else get_root()
    rows = conn.execute(
        """
        SELECT DISTINCT parquet_path, source, start_date, end_date
        FROM market_bars_catalog
        WHERE (
            instrument_id = ?
            OR (upper(symbol) = ? AND upper(coalesce(segment, '')) = 'NSE_INDEX')
        )
          AND lower(coalesce(timeframe, '')) = '1d'
        ORDER BY start_date, parquet_path
        """,
        [NIFTY50_INDEX_INSTRUMENT_ID, NIFTY50_INDEX_SYMBOL],
    ).fetchall()

    valid_paths: list[str] = []
    for r in rows:
        raw_p = str(r[0] or "").strip()
        if not raw_p:
            continue
        p = Path(raw_p)
        if not p.is_file():
            alt = resolved_root / raw_p
            if alt.is_file():
                p = alt
        if p.is_file() and str(p) not in valid_paths:
            valid_paths.append(str(p))

    if not valid_paths:
        return {
            "available": False,
            "closes": {},
            "sources": [],
            "date_min": None,
            "date_max": None,
            "bar_conflicts": [],
        }

    mem = duckdb.connect(":memory:")
    try:
        df = mem.execute(
            """
            SELECT instrument_id, symbol, timestamp, close, available_at, source
            FROM read_parquet(?)
            WHERE (instrument_id = ? OR upper(symbol) = ?)
              AND (segment IS NULL OR upper(segment) = 'NSE_INDEX')
              AND close IS NOT NULL
              AND NOT isnan(close)
              AND isfinite(close)
              AND close > 0
            ORDER BY timestamp
            """,
            [valid_paths, NIFTY50_INDEX_INSTRUMENT_ID, NIFTY50_INDEX_SYMBOL],
        ).df()
    finally:
        mem.close()

    if df.empty:
        return {
            "available": False,
            "closes": {},
            "sources": [],
            "date_min": None,
            "date_max": None,
            "bar_conflicts": [],
        }

    ts = pd.to_datetime(df["timestamp"])
    ts = ts.dt.tz_localize(IST) if ts.dt.tz is None else ts.dt.tz_convert(IST)
    df = df.copy()
    df["session_date"] = ts.dt.strftime("%Y-%m-%d")

    closes: dict[str, float] = {}
    bar_conflicts: list[dict[str, Any]] = []
    sources_used = sorted({str(s) for s in df["source"].dropna().tolist() if str(s).strip()})

    for s_date, grp in df.groupby("session_date", sort=True):
        if len(grp) == 1:
            closes[str(s_date)] = float(grp["close"].iloc[0])
            continue
        vals = [float(v) for v in grp["close"].tolist()]
        if max(vals) - min(vals) <= 1e-6:
            closes[str(s_date)] = vals[-1]
            continue
        # Deterministic timestamp precedence if overlapping partitions exist; otherwise surface conflict.
        ranked = sorted(
            grp.to_dict(orient="records"),
            key=lambda x: (_parse_iso_dt_ist(x.get("available_at")).timestamp() if _parse_iso_dt_ist(x.get("available_at")) else float("-inf")),
            reverse=True,
        )
        top_ts = _parse_iso_dt_ist(ranked[0].get("available_at"))
        tied = [r for r in ranked if _parse_iso_dt_ist(r.get("available_at")) == top_ts]
        tied_closes = [float(r["close"]) for r in tied]
        if max(tied_closes) - min(tied_closes) <= 1e-6:
            closes[str(s_date)] = tied_closes[0]
        else:
            bar_conflicts.append({"session_date": str(s_date), "closes": tied_closes})

    sorted_dates = sorted(closes.keys())
    return {
        "available": bool(closes),
        "closes": closes,
        "sources": sources_used,
        "date_min": sorted_dates[0] if sorted_dates else None,
        "date_max": sorted_dates[-1] if sorted_dates else None,
        "bar_conflicts": bar_conflicts,
    }


def _evaluate_venue_records(
    venue: str,
    venue_records: list[dict[str, Any]],
    *,
    cal: dict[str, Any],
    nifty: dict[str, Any],
) -> dict[str, Any]:
    """Deduplicate revisions, detect ties, and evaluate t+1 Nifty closes strictly within one coherent venue."""
    by_date: dict[str, list[dict[str, Any]]] = {}
    for r in venue_records:
        d_str = str(r["session_date"]).strip()[:10]
        by_date.setdefault(d_str, []).append(r)

    resolved_sessions: dict[str, dict[str, Any]] = {}
    conflicts: list[dict[str, Any]] = []
    revision_winners_count = 0
    cash_sources_used: set[str] = set()
    any_missing_release_time = False

    for d_str in sorted(by_date.keys()):
        grp = by_date[d_str]
        ranked = sorted(grp, key=_rank_cash_record, reverse=True)
        top_rank = _rank_cash_record(ranked[0])
        top_group = [r for r in ranked if _rank_cash_record(r) == top_rank]
        top_nets = [float(r["net_cr"]) for r in top_group]
        if max(top_nets) - min(top_nets) > 1e-6:
            conflicts.append(
                {
                    "session_date": d_str,
                    "venue_scope": venue,
                    "conflicting_net_cr": top_nets,
                    "sources": [str(r.get("source") or "") for r in top_group],
                    "vintages": [str(r.get("vintage_id") or "") for r in top_group],
                }
            )
            continue
        if len(grp) > len(top_group):
            revision_winners_count += 1
        winner = top_group[0]
        resolved_sessions[d_str] = winner
        if winner.get("source"):
            cash_sources_used.add(str(winner["source"]))
        if not (winner.get("published_at") or winner.get("available_at")) or winner.get("release_evidence") == "unverified_release_time":
            any_missing_release_time = True

    selling_dates = [d for d, r in sorted(resolved_sessions.items()) if float(r["net_cr"]) < 0.0]
    closes: dict[str, float] = nifty["closes"]
    bar_conflict_dates = {c["session_date"] for c in nifty["bar_conflicts"]}

    matched_samples: list[dict[str, Any]] = []
    unmatched_details: list[dict[str, Any]] = []
    unmatched_breakdown: dict[str, int] = {}
    decline_count = 0
    flat_count = 0
    rise_count = 0

    for t_str in selling_dates:
        t_next, cal_err = _next_nse_session(t_str, cal)
        if cal_err or not t_next:
            reason = cal_err or "missing_nse_trading_calendar"
            unmatched_breakdown[reason] = unmatched_breakdown.get(reason, 0) + 1
            unmatched_details.append({"session_date": t_str, "next_session": None, "reason": reason})
            continue
        c_t = closes.get(t_str) if t_str not in bar_conflict_dates else None
        c_next = closes.get(t_next) if t_next not in bar_conflict_dates else None
        if c_t is None or c_next is None:
            if c_t is None and c_next is None:
                reason = "missing_both_session_closes" if nifty["available"] else "missing_nifty50_index_series"
            elif c_t is None:
                reason = "missing_session_t_close"
            else:
                reason = "missing_next_session_close"
            unmatched_breakdown[reason] = unmatched_breakdown.get(reason, 0) + 1
            unmatched_details.append({"session_date": t_str, "next_session": t_next, "reason": reason})
            continue

        outcome = "decline" if c_next < c_t else ("flat" if c_next == c_t else "rise")
        if outcome == "decline":
            decline_count += 1
        elif outcome == "flat":
            flat_count += 1
        else:
            rise_count += 1
        pct_chg = round(((c_next - c_t) / c_t) * 100.0, 4)
        matched_samples.append(
            {
                "selling_session": t_str,
                "next_session": t_next,
                "fii_net_cr": round(float(resolved_sessions[t_str]["net_cr"]), 2),
                "nifty_close_t": round(c_t, 2),
                "nifty_close_next": round(c_next, 2),
                "next_day_pct": pct_chg,
                "outcome": outcome,
            }
        )

    return {
        "venue": venue,
        "resolved_sessions": resolved_sessions,
        "selling_dates": selling_dates,
        "conflicts": conflicts,
        "revision_winners_count": revision_winners_count,
        "cash_sources_used": cash_sources_used,
        "any_missing_release_time": any_missing_release_time,
        "matched_samples": matched_samples,
        "unmatched_details": unmatched_details,
        "unmatched_breakdown": unmatched_breakdown,
        "decline_count": decline_count,
        "flat_count": flat_count,
        "rise_count": rise_count,
    }


def run_fii_selling_nifty_decline_tool(
    question: str,
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Tool B: Historical frequency of next-trading-day Nifty 50 Index declines after eligible daily FII net-selling."""
    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        queried_dt = datetime.now(IST)
        queried_at_ist = queried_dt.isoformat(timespec="seconds")
        last_sync_ist = _fetch_last_cash_sync_ist(conn)

        raw_rows = conn.execute(
            """
            SELECT session_date, venue_scope, investor_category, net_cr, frequency,
                   provisional_status, source, release_evidence, published_at,
                   first_seen_at, fetched_at, available_at, vintage_id, quality_disposition
            FROM fii_dii_cash_flows
            WHERE lower(trim(coalesce(frequency, ''))) = 'daily'
              AND upper(trim(coalesce(investor_category, ''))) IN ('FII', 'FPI')
              AND upper(trim(coalesce(quality_disposition, ''))) NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
              AND upper(trim(coalesce(currency, 'INR'))) = 'INR'
              AND lower(trim(coalesce(scale, 'crore'))) = 'crore'
              AND net_cr IS NOT NULL
              AND NOT isnan(net_cr)
            ORDER BY substr(trim(session_date), 1, 10), venue_scope
            """
        ).fetchall()

        cols = [
            "session_date", "venue_scope", "investor_category", "net_cr", "frequency",
            "provisional_status", "source", "release_evidence", "published_at",
            "first_seen_at", "fetched_at", "available_at", "vintage_id", "quality_disposition",
        ]
        records = [dict(zip(cols, r)) for r in raw_rows if math.isfinite(float(r[3]))]

        available_venues = sorted({str(r["venue_scope"]).strip().upper() for r in records if r.get("venue_scope")})
        cal = _load_nse_equity_calendar(conn)
        nifty = _load_nifty50_daily_closes(conn, root)

        ordered_venues = [v for v in _PREFERRED_VENUES if v in available_venues] + [
            v for v in available_venues if v not in _PREFERRED_VENUES
        ]
        evals_by_venue: dict[str, dict[str, Any]] = {
            v: _evaluate_venue_records(
                v,
                [r for r in records if str(r.get("venue_scope") or "").strip().upper() == v],
                cal=cal,
                nifty=nifty,
            )
            for v in ordered_venues
        }

        chosen_venue: str | None = None
        if ordered_venues:
            chosen_venue = next(
                (v for v in ordered_venues if len(evals_by_venue[v]["matched_samples"]) > 0),
                ordered_venues[0],
            )
        chosen_eval = (
            evals_by_venue[chosen_venue]
            if chosen_venue
            else {
                "resolved_sessions": {},
                "selling_dates": [],
                "conflicts": [],
                "revision_winners_count": 0,
                "cash_sources_used": set(),
                "any_missing_release_time": False,
                "matched_samples": [],
                "unmatched_details": [],
                "unmatched_breakdown": {},
                "decline_count": 0,
                "flat_count": 0,
                "rise_count": 0,
            }
        )

        venue_fallback_used = bool(chosen_venue and chosen_venue != "NSE_ONLY")
        venue_fallback_note: str | None = None
        if venue_fallback_used and chosen_venue:
            if "NSE_ONLY" in evals_by_venue:
                nse_ev = evals_by_venue["NSE_ONLY"]
                nse_dates = sorted(nse_ev["resolved_sessions"].keys())
                nse_rng = f"{nse_dates[0]} to {nse_dates[-1]}" if nse_dates else "none"
                venue_fallback_note = (
                    f"NSE_ONLY preserved separately ({len(nse_dates)} eligible session(s), {nse_rng}; "
                    f"{len(nse_ev['selling_dates'])} selling day(s), 0 matched t+1 closes); "
                    f"used single coherent historical venue {chosen_venue} without mixing venues."
                )
            else:
                venue_fallback_note = f"NSE_ONLY daily cash data unavailable; used single coherent fallback venue {chosen_venue}."

        resolved_sessions = chosen_eval["resolved_sessions"]
        selling_dates = chosen_eval["selling_dates"]
        conflicts = chosen_eval["conflicts"]
        revision_winners_count = chosen_eval["revision_winners_count"]
        cash_sources_used = chosen_eval["cash_sources_used"]
        any_missing_release_time = chosen_eval["any_missing_release_time"]
        matched_samples = chosen_eval["matched_samples"]
        unmatched_details = chosen_eval["unmatched_details"]
        unmatched_breakdown = chosen_eval["unmatched_breakdown"]
        decline_count = chosen_eval["decline_count"]
        flat_count = chosen_eval["flat_count"]
        rise_count = chosen_eval["rise_count"]

        total_eligible_sessions = len(resolved_sessions)
        total_selling = len(selling_dates)
        matched = len(matched_samples)
        unmatched = len(unmatched_details)
        latest_cash_date = max(resolved_sessions.keys()) if resolved_sessions else None
        date_ctx = describe_date_relation(latest_cash_date, queried_dt)

        if matched > 0:
            rate_pct = round((100.0 * decline_count) / matched, 2)
            frac_txt = f"{decline_count}/{matched}"
            usable_range = f"{min(resolved_sessions.keys())} to {latest_cash_date}"
        else:
            rate_pct = None
            frac_txt = None
            usable_range = (
                f"{min(resolved_sessions.keys())} to {latest_cash_date}"
                if resolved_sessions
                else None
            )

        single_obs = matched == 1
        zero_match_reason: str | None = None
        if matched == 0:
            if total_selling == 0:
                zero_match_reason = "no_selling_days"
            else:
                zero_match_reason = "selling_days_missing_prices_or_calendar"

        limitations: list[str] = [
            "Historical co-movement statistic only; does not establish a verified tradable strategy.",
            "Whether daily FII net flow was known before a trading decision depends on documented publication time (NSE provisional reports are normally published post-close around 18:30 IST).",
        ]
        if any_missing_release_time:
            limitations.append("Some eligible daily FII rows lack explicit published_at/available_at release evidence.")
        if venue_fallback_note:
            limitations.append(venue_fallback_note)
        if chosen_venue == "NSDL_FPI":
            limitations.append(
                "NSDL_FPI reflects consolidated all-India depository reports (Equity -> Stock Exchange, INR crore); NSDL Reporting Date reflects custodian-confirmed trades conducted on/up to the previous trading day(s)."
            )
        if conflicts:
            limitations.append(
                f"Excluded {len(conflicts)} conflicted session(s) where equally ranked daily FII records disagreed."
            )
        if not nifty["available"]:
            limitations.append(
                f"Required index close series {NIFTY50_INDEX_INSTRUMENT_ID} ({NIFTY50_INDEX_SYMBOL}, 1d) is missing from catalog."
            )
        if unmatched > 0:
            reasons_txt = ", ".join(f"{k}: {v}" for k, v in sorted(unmatched_breakdown.items()))
            limitations.append(f"{unmatched} selling session(s) left unmatched without forward-jumping ({reasons_txt}).")

        if matched == 0:
            status = "insufficient_data"
            if total_eligible_sessions == 0:
                answer = (
                    "Insufficient data: 0 eligible daily FII/FPI cash observations were found, so next-session Nifty 50 decline rate cannot be computed."
                )
            elif total_selling == 0:
                sample_date = next(iter(resolved_sessions.keys()))
                sample_net = round(float(resolved_sessions[sample_date]["net_cr"]), 2)
                detail_tail = (
                    f"Only {total_eligible_sessions} eligible session ({sample_date}: {sample_net:+.2f} Cr net buying) exists."
                    if total_eligible_sessions == 1
                    else f"Across {total_eligible_sessions} eligible sessions, none had negative net_cr."
                )
                answer = (
                    f"Insufficient data: 0 eligible FII/FPI net-selling days (net_cr < 0) exist under {chosen_venue}. {detail_tail}"
                )
            elif not nifty["available"]:
                answer = (
                    f"Insufficient data: found {total_selling} eligible FII/FPI net-selling day(s) ({chosen_venue}), "
                    f"but required Nifty 50 Index daily close series ({NIFTY50_INDEX_INSTRUMENT_ID} / {NIFTY50_INDEX_SYMBOL}, 1d) is unavailable."
                )
            else:
                reasons_txt = ", ".join(f"{k}: {v}" for k, v in sorted(unmatched_breakdown.items()))
                answer = (
                    f"Insufficient data: {total_selling} eligible FII/FPI net-selling day(s) found under {chosen_venue}, "
                    f"but 0 sessions matched valid NSE calendar t+1 index closes ({reasons_txt})."
                )
        elif single_obs:
            status = "ok"
            answer = (
                f"Single observation ({frac_txt}, {rate_pct:.2f}%): FPIs/FIIs had net outflows on {matched} matched day "
                f"({matched_samples[0]['selling_session']} -> {matched_samples[0]['next_session']}), "
                f"and Nifty 50 Index supplied the next-session return, declining {decline_count} time under {chosen_venue}. "
                f"Treat {frac_txt} strictly as a single observation."
            )
            limitations.insert(0, f"Single observation only ({frac_txt}): sample size N=1 has no statistical reliability.")
        else:
            status = "ok"
            answer = (
                f"FPIs/FIIs had net outflows (net selling) on {matched} matched sessions, and Nifty 50 Index supplied "
                f"the next-session index return, falling in {frac_txt} matched selling days ({rate_pct:.2f}%) across "
                f"{usable_range} using {chosen_venue}."
            )

        result_obj = {
            "venue_used": chosen_venue,
            "available_venues": available_venues,
            "venue_fallback_used": venue_fallback_used,
            "venue_fallback_note": venue_fallback_note,
            "entity_roles": {
                "cash_flow_entity": "FPIs / FIIs (recorded daily net outflows / net selling in INR crore)",
                "price_return_entity": f"{NIFTY50_INDEX_INSTRUMENT_ID} (supplied next-session index close & return)",
            },
            "index_series": {
                "instrument_id": NIFTY50_INDEX_INSTRUMENT_ID,
                "symbol": NIFTY50_INDEX_SYMBOL,
                "timeframe": "1d",
                "available": nifty["available"],
                "date_range": f"{nifty['date_min']} to {nifty['date_max']}" if nifty["date_min"] else None,
                "sources": nifty["sources"],
            },
            "calendar_ids_used": cal["calendar_ids"],
            "total_eligible_cash_sessions": total_eligible_sessions,
            "total_selling_days": total_selling,
            "matched_selling_days": matched,
            "decline_count": decline_count,
            "flat_count": flat_count,
            "rise_count": rise_count,
            "unmatched_selling_days": unmatched,
            "unmatched_reasons": unmatched_breakdown,
            "conflicted_excluded_sessions": len(conflicts),
            "conflicts": conflicts,
            "revision_winners_resolved": revision_winners_count,
            "observed_decline_rate_pct": rate_pct,
            "outcome_fraction": frac_txt,
            "single_observation_warning": single_obs,
            "zero_match_reason": zero_match_reason,
            "usable_date_range": usable_range,
            "sample_pairs_preview": matched_samples[:25],
            "unmatched_preview": unmatched_details[:25],
            "queried_at_ist": queried_at_ist,
            "last_successful_sync_ist": last_sync_ist,
            "temporal_relation": date_ctx["temporal_relation"],
        }

        if matched == 0:
            db_summary = answer
        else:
            db_summary = (
                f"Verified SQL/Python records show FPIs/FIIs had {matched} matched net-outflow days while Nifty 50 Index "
                f"supplied the index return, falling the next NSE session in {decline_count}/{matched} ({rate_pct:.2f}%) "
                f"({usable_range}, venue {chosen_venue})."
            )

        return {
            "intent": "nifty_decline_after_fii_selling",
            "status": status,
            "question": question,
            "answer": answer,
            "result": result_obj,
            "source_metadata": {
                "cash_table": "fii_dii_cash_flows",
                "cash_sources": sorted(cash_sources_used),
                "venue_used": chosen_venue,
                "available_venues": available_venues,
                "index_series_id": NIFTY50_INDEX_INSTRUMENT_ID,
                "index_symbol": NIFTY50_INDEX_SYMBOL,
                "index_sources": nifty["sources"],
                "calendar_ids": cal["calendar_ids"],
                "last_successful_sync_ist": last_sync_ist,
            },
            "queried_at_ist": queried_at_ist,
            "last_successful_sync_ist": last_sync_ist,
            "date_context": date_ctx,
            "calculation": {
                "formula": "observed_decline_rate = 100 * count(close[t+1] < close[t]) / matched_selling_days",
                "selling_rule": "eligible daily FII/FPI cash net_cr < 0 (INR crore)",
                "decline_rule": "close[t+1] < close[t] (strictly negative; flat close[t+1] == close[t] stays in denominator)",
                "venue_policy": "Single coherent venue per study; prefers NSE_ONLY",
                "index_series": f"{NIFTY50_INDEX_INSTRUMENT_ID} ({NIFTY50_INDEX_SYMBOL}, 1d index close — never equity constituent basket)",
                "calendar_rule": "Immediate next scheduled NSE CM trading session from verified/registered calendars; missing t+1 close stays unmatched (no forward jump)",
                "revision_policy": "final > revised > provisional, then latest documented published_at/available_at/fetched_at; unresolved ties excluded and flagged",
                "matched_selling_days": matched,
                "unmatched_selling_days": unmatched,
                "unmatched_reasons": unmatched_breakdown,
                "conflicted_excluded_sessions": len(conflicts),
            },
            "limitations": limitations,
            "supported_examples": list(SUPPORTED_EXAMPLE_QUESTIONS),
            "database_summary": db_summary,
        }

    if db is not None:
        return _run(db)
    with connect(root) as conn:
        return _run(conn)


def ask_quantdesk(
    question: str,
    *,
    variant_overrides: dict[str, str] | None = None,
    lag_days: int = 0,
    alignment: str = "same_calendar_date",
    use_qwen_planner: bool = False,
    instrument_id: str | None = None,
    include_filing: bool = False,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Route read-only user question to Tool A, Tool B, Research Explorer, or Company Lookup, bind evidence ID, and cache snapshot."""
    from .company_research import build_company_ask_response, get_supported_research_capabilities

    from .equity_pair import compare_equities, pair_names

    route = classify_ask_question(question, root=root)
    intent = route["intent"]
    now_ist = datetime.now(IST).isoformat(timespec="seconds")

    names = pair_names(question) if intent == "unsupported" and not route.get("explicit_block") else None
    if instrument_id:
        cmp_payload = build_company_ask_response(
            route["normalized_question"],
            instrument_id=instrument_id,
            include_filing=include_filing,
            db=db,
            root=root,
        )
        if cmp_payload is not None:
            payload = cmp_payload
        else:
            intent = "unsupported"

    if not instrument_id or "payload" not in locals():
        if names and not instrument_id:
            payload = compare_equities(question, names, db=db, root=root)
        elif intent == "daily_fii_coverage":
            payload = run_daily_fii_coverage_tool(route["normalized_question"], db=db, root=root)
        elif intent == "nifty_decline_after_fii_selling":
            payload = run_fii_selling_nifty_decline_tool(route["normalized_question"], db=db, root=root)
        elif intent == "research_explorer":
            from .research_explorer import explore_research_question

            payload = explore_research_question(
                route["normalized_question"],
                variant_overrides=variant_overrides,
                lag_days=lag_days,
                alignment=alignment,
                use_qwen_planner=use_qwen_planner,
                db=db,
                root=root,
            )
        else:
            cmp_payload = None
            if not route.get("explicit_block"):
                cmp_payload = build_company_ask_response(
                    route["normalized_question"],
                    include_filing=include_filing,
                    db=db,
                    root=root,
                )
            if cmp_payload is not None:
                payload = cmp_payload
            else:
                caps = route.get("supported_capabilities") or get_supported_research_capabilities(db=db, root=root)
                payload = {
                    "intent": "unsupported",
                    "status": "unsupported",
                    "question": route["normalized_question"],
                    "answer": route["reason"],
                    "result": None,
                    "source_metadata": {"supported_tools": [c["id"] for c in caps]},
                    "queried_at_ist": now_ist,
                    "last_successful_sync_ist": None,
                    "date_context": describe_date_relation(None, datetime.now(IST)),
                    "calculation": None,
                    "limitations": [route["reason"]],
                    "supported_capabilities": caps,
                    "supported_examples": route.get("supported_examples") or list(SUPPORTED_EXAMPLE_QUESTIONS),
                    "database_summary": route["reason"],
                }

    body_for_hash = {
        "intent": payload.get("intent"),
        "status": payload.get("status"),
        "result": (
            payload.get("result")
            if payload.get("result") is not None
            else (payload.get("price_history") if payload.get("intent") == "company_research" else payload.get("target_analyses"))
        ),
        "queried_at_ist": payload.get("queried_at_ist"),
    }
    ev_sha = _compute_result_digest(body_for_hash)
    rid = f"ask_{ev_sha[:16]}"
    payload["result_id"] = rid
    payload["evidence_sha256"] = ev_sha
    payload["result_sig"] = _sign_result_id(rid, ev_sha)
    return _cache_verified_ask_result(payload)


_INDEX_AS_SELLER_RE = re.compile(
    r"\b(?:nse_index\|nifty\s*50|nifty\s*50(?:\s+index)?|nifty50|the\s+index|index)\s+"
    r"(?:had|recorded|saw|registered|showed|experienced|reported|generated|executed)\s+"
    r"(?:\d+\s+)?(?:fii\s+|fpi\s+)?(?:net\s+)?(?:selling|outflow|outflows)\b|"
    r"\b(?:nse_index\|nifty\s*50|nifty\s*50(?:\s+index)?|nifty50|the\s+index)\s+(?:net\s+)?sold\b|"
    r"\b(?:\d+\s+)?(?:selling|outflow)\s+days?\s+(?:of|for|by)\s+(?:nse_index\|nifty\s*50|nifty\s*50(?:\s+index)?|the\s+index)\b|"
    r"\b(?:fii|fpi)s?\s+(?:supplied\s+the\s+index\s+return|index\s+return\s+was\s+supplied\s+by\s+(?:fii|fpi)s?)\b",
    re.IGNORECASE,
)


def validate_entity_attribution(text: str) -> str | None:
    """Reject text that grammatically assigns FPI/FII selling to Nifty 50 Index or vice versa."""
    if not text:
        return None
    m = _INDEX_AS_SELLER_RE.search(text)
    if m:
        return (
            f"Inverted entity attribution detected ({m.group(0)!r}): FPIs/FIIs had net outflows (selling), "
            f"while Nifty 50 Index supplied the index return; showing Database summary."
        )
    return None


def _validate_ask_qwen_output(text: str, ask_result: dict[str, Any]) -> str | None:
    if not text:
        return "Empty model output."
    intent = str(ask_result.get("intent") or "")
    res = ask_result.get("result") or {}
    date_ctx = ask_result.get("date_context") or {}
    days_before = date_ctx.get("days_before_as_of")
    queried_at_ist = str(ask_result.get("queried_at_ist") or "")

    # Catch false future claims when observation date is historical or same-day
    if days_before is not None and int(days_before) >= 0 and _FUTURE_CLAIM_RE.search(text):
        return (
            f"Model falsely described historical observation ({date_ctx.get('observation_date')}) as future "
            f"relative to as-of date {date_ctx.get('as_of_date_ist')}; showing Database summary."
        )

    if intent == "daily_fii_coverage":
        allowed_dates = {
            d
            for d in (
                res.get("latest_trading_date"),
                res.get("earliest_trading_date"),
                queried_at_ist[:10],
            )
            if d
        }
        found_dates = set(_DATE_TOKEN_RE.findall(text))
        bad_dates = sorted(found_dates - allowed_dates)
        if bad_dates:
            return f"Model cited date(s) {bad_dates} outside verified SQL coverage ({sorted(allowed_dates)}); showing Database summary."

        allowed_ints: set[int] = {
            int(res.get("distinct_dates_count") or 0),
            int(res.get("eligible_rows_count") or 0),
        }
        if days_before is not None:
            allowed_ints.add(abs(int(days_before)))
        for d_str in allowed_dates:
            for part in str(d_str).split("-"):
                if part.isdigit():
                    allowed_ints.add(int(part))
        for tok in re.findall(r"\d+", queried_at_ist):
            allowed_ints.add(int(tok))

        scrubbed = _DATE_TOKEN_RE.sub(" ", _TIME_TOKEN_RE.sub(" ", text))
        scrubbed = re.sub(r"\b(?:1|one|2|two)\s+(?:line|sentence|day|source|venue)s?\b", " ", scrubbed, flags=re.IGNORECASE)
        for tok in _INT_TOKEN_RE.findall(scrubbed):
            if int(tok) not in allowed_ints:
                return f"Model cited numeric value {tok} differing from verified SQL coverage; showing Database summary."
        return None

    if intent == "nifty_decline_after_fii_selling":
        matched = int(res.get("matched_selling_days") or 0)
        declines = int(res.get("decline_count") or 0)
        rate = res.get("observed_decline_rate_pct")

        # Validate percentage tokens strictly (catches invented 1% decline threshold or wrong %)
        pct_matches = _PCT_TOKEN_RE.findall(text)
        if pct_matches:
            if matched <= 0 or rate is None:
                return f"Model cited percentage ({pct_matches[0]}%) despite 0 matched selling days; showing Database summary."
            allowed_pct_strs = {
                f"{float(rate):.2f}",
                f"{float(rate):.1f}",
                f"{float(rate):.0f}",
                str(rate),
            }
            for raw_p in pct_matches:
                val = float(raw_p)
                if raw_p not in allowed_pct_strs and abs(val - float(rate)) > 0.06:
                    return (
                        f"Model cited unsupported percentage {raw_p}% (verified rate is {float(rate):.2f}% with no percentage drop threshold); showing Database summary."
                    )

        # Validate fraction tokens (catches conflicting numerator/denominator)
        for num_s, den_s in _FRAC_TOKEN_RE.findall(text):
            if int(num_s) != declines or int(den_s) != matched:
                return (
                    f"Model cited fraction {num_s}/{den_s} conflicting with verified {declines}/{matched}; showing Database summary."
                )

        # Validate dates
        allowed_dates: set[str] = {queried_at_ist[:10]}
        for k in ("usable_date_range",):
            for d_tok in _DATE_TOKEN_RE.findall(str(res.get(k) or "")):
                allowed_dates.add(d_tok)
        idx_rng = str(((res.get("index_series") or {}).get("date_range")) or "")
        for d_tok in _DATE_TOKEN_RE.findall(idx_rng):
            allowed_dates.add(d_tok)
        for p in res.get("sample_pairs_preview") or []:
            if p.get("selling_session"):
                allowed_dates.add(str(p["selling_session"])[:10])
            if p.get("next_session"):
                allowed_dates.add(str(p["next_session"])[:10])
        if date_ctx.get("observation_date"):
            allowed_dates.add(str(date_ctx["observation_date"])[:10])

        found_dates = set(_DATE_TOKEN_RE.findall(text))
        bad_dates = sorted(found_dates - allowed_dates)
        if bad_dates:
            return f"Model cited date(s) {bad_dates} outside verified study dates; showing Database summary."

        # Check explicit entity attribution before trusting Qwen prose
        ent_err = validate_entity_attribution(text)
        if ent_err:
            return ent_err

        # Validate integer tokens outside percentages/dates/times/Nifty 50 name
        allowed_ints: set[int] = {
            50,  # Nifty 50 index name
            matched,
            declines,
            int(res.get("flat_count") or 0),
            int(res.get("rise_count") or 0),
            int(res.get("total_selling_days") or 0),
            int(res.get("total_eligible_cash_sessions") or 0),
            int(res.get("unmatched_selling_days") or 0),
            int(res.get("conflicted_excluded_sessions") or 0),
        }
        for d_str in allowed_dates:
            for part in d_str.split("-"):
                if part.isdigit():
                    allowed_ints.add(int(part))
        for tok in re.findall(r"\d+", queried_at_ist):
            allowed_ints.add(int(tok))

        scrubbed = _PCT_TOKEN_RE.sub(" ", text)
        scrubbed = _DATE_TOKEN_RE.sub(" ", _TIME_TOKEN_RE.sub(" ", scrubbed))
        scrubbed = re.sub(r"\b(?:1|one)\s+(?:day|session|observation|sentence|line)s?\b", " ", scrubbed, flags=re.IGNORECASE)
        scrubbed = re.sub(r"\bt\+1\b", " ", scrubbed, flags=re.IGNORECASE)
        for tok in _INT_TOKEN_RE.findall(scrubbed):
            if int(tok) not in allowed_ints:
                return f"Model cited unverified integer {tok} outside computed study fields; showing Database summary."
        return None

    if intent == "research_explorer":
        ent_err = validate_entity_attribution(text)
        if ent_err:
            return ent_err
        q_date = str(ask_result.get("queried_at_ist") or "")[:10]
        if q_date and _FUTURE_CLAIM_RE.search(text):
            return "Model falsely framed historical workspace observations as future dates; showing Database summary."
        return None

    return None


def explain_ask_result_with_qwen(
    ask_result: dict[str, Any],
    *,
    ollama_base_url: str | None = None,
    model: str = "qwen3:4b",
    timeout_sec: float | None = None,
    max_tokens: int = 160,
) -> dict[str, Any]:
    """Explain ONLY an already-computed Ask QuantDesk result via local Ollama /api/chat. Never accesses DuckDB."""
    db_summary = str(ask_result.get("database_summary") or ask_result.get("answer") or "").strip()
    intent = str(ask_result.get("intent") or "unsupported")
    status = str(ask_result.get("status") or "error")
    rid = ask_result.get("result_id")
    t0 = time.monotonic()

    # For missing/insufficient data or unsupported queries, emit factual database limitation directly.
    if status != "ok" or intent not in ("daily_fii_coverage", "nifty_decline_after_fii_selling", "research_explorer", "company_research"):
        return {
            "result_id": rid,
            "status": "database_summary",
            "used_qwen": False,
            "model": model,
            "text": None,
            "error": (
                "Insufficient database records to compute a rate; showing factual Database summary."
                if status == "insufficient_data"
                else "Unsupported query cannot be summarized by model."
            ),
            "fallback_label": "Database summary.",
            "fallback_text": db_summary,
            "fresh": True,
            "persisted": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "prompt_eval_count": None,
            "eval_count": None,
            "done_reason": None,
            "mismatch_warning": None,
        }

    base = (ollama_base_url or os.environ.get("QUANTDESK_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    eff_timeout = float(timeout_sec if timeout_sec is not None else os.environ.get("QUANTDESK_OLLAMA_TIMEOUT", "25.0"))

    res = ask_result.get("result") or {}
    if intent == "company_research":
        sel = ask_result.get("selected_instrument") or {}
        ph = ask_result.get("price_history") or {}
        fil = (ask_result.get("latest_filing") or {}).get("primary_filing") or {}
        evidence = {
            "symbol": sel.get("symbol"),
            "company_name": sel.get("company_name"),
            "segment": sel.get("segment"),
            "last_available_date": ph.get("last_available_date"),
            "last_close_inr": ph.get("last_close"),
            "change_1d_pct": ph.get("change_1d_pct"),
            "total_bars": ph.get("total_bars"),
            "latest_filing_title": fil.get("filing_type"),
            "latest_filing_date": fil.get("filing_date"),
            "queried_at_ist": ask_result.get("queried_at_ist"),
        }
    elif intent == "daily_fii_coverage":
        evidence = {
            "distinct_dates_count": res.get("distinct_dates_count"),
            "latest_trading_date": res.get("latest_trading_date"),
            "latest_date_sources": res.get("latest_date_sources"),
            "queried_at_ist": ask_result.get("queried_at_ist"),
            "temporal_relation": (ask_result.get("date_context") or {}).get("temporal_relation"),
        }
    elif intent == "research_explorer":
        t_analyses = ask_result.get("target_analyses") or {}
        evidence = {
            "driver_id": ask_result.get("driver_id"),
            "targets": {
                k: {
                    "n": v.get("matched_count"),
                    "r": (v.get("stats") or {}).get("pearson_r"),
                    "rho": (v.get("stats") or {}).get("spearman_rho"),
                    "p_hac": (v.get("stats") or {}).get("p_value_hac"),
                    "range": v.get("date_range"),
                }
                for k, v in t_analyses.items()
            },
            "gold_usd_vs_inr": (
                {
                    "usd_r": (ask_result.get("gold_sensitivity") or {}).get("usd_r"),
                    "inr_r": (ask_result.get("gold_sensitivity") or {}).get("inr_r"),
                }
                if ask_result.get("gold_sensitivity")
                else None
            ),
            "queried_at_ist": ask_result.get("queried_at_ist"),
        }
    else:
        evidence = {
            "venue_used": res.get("venue_used"),
            "flow_entity_role": "FPIs/FIIs recorded daily net outflows (net selling in INR crore)",
            "return_entity_role": "NSE_INDEX|Nifty 50 supplied the next-session index return",
            "usable_date_range": res.get("usable_date_range"),
            "fpi_matched_outflow_days": res.get("matched_selling_days"),
            "nifty_next_day_decline_count": res.get("decline_count"),
            "outcome_fraction": res.get("outcome_fraction"),
            "observed_decline_rate_pct": res.get("observed_decline_rate_pct"),
            "queried_at_ist": ask_result.get("queried_at_ist"),
            "temporal_relation": (ask_result.get("date_context") or {}).get("temporal_relation"),
        }

    assistant_prefix = "The database shows"
    payload = {
        "model": model,
        "think": False,
        "stream": False,
        "options": {"num_predict": int(max_tokens), "temperature": 0.0},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Summarize the JSON in one plain English sentence mentioning counts, dates, source, "
                    "and explicit roles (FPIs/FIIs had net outflows; Nifty 50 Index supplied the return — "
                    "never say the index had selling days)."
                ),
            },
            {
                "role": "user",
                "content": json.dumps(evidence, ensure_ascii=False),
            },
            {
                "role": "assistant",
                "content": f"<think>\n\n</think>\n\n{assistant_prefix}",
            },
        ],
    }

    def _fallback_resp(
        err_status: str,
        msg: str,
        *,
        prompt_eval: int | None = None,
        eval_cnt: int | None = None,
        done_reason: str | None = None,
        mismatch_warning: str | None = None,
    ) -> dict[str, Any]:
        return {
            "result_id": rid,
            "status": err_status,
            "used_qwen": False,
            "model": model,
            "text": None,
            "error": msg,
            "fallback_label": "Database summary.",
            "fallback_text": db_summary,
            "fresh": True,
            "persisted": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "prompt_eval_count": prompt_eval,
            "eval_count": eval_cnt,
            "done_reason": done_reason,
            "mismatch_warning": mismatch_warning,
        }

    try:
        with httpx.Client(timeout=httpx.Timeout(eff_timeout, connect=3.0)) as client:
            resp = client.post(f"{base}/api/chat", json=payload)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if resp.status_code != 200:
            return _fallback_resp("error", f"Ollama returned HTTP {resp.status_code}; showing Database summary.")

        body = resp.json()
        raw_content = str(((body.get("message") or {}).get("content")) or "")
        done_reason = body.get("done_reason")
        prompt_eval = body.get("prompt_eval_count")
        eval_cnt = body.get("eval_count")
        clean_text, had_think_tag = flows._strip_qwen_reasoning(raw_content)
        truncated_cot = (done_reason == "length") and not had_think_tag and raw_content.lstrip().startswith(("Okay,", "We are ", "Let's ", "First,", "Wait,", "The metadata"))
        if clean_text and not had_think_tag and not truncated_cot and (clean_text[0].islower() or re.match(r"^\d", clean_text)):
            clean_text = f"{assistant_prefix} {clean_text}"

        if not clean_text or truncated_cot:
            reason = (
                "Model hit output limit before finishing plain English sentence; showing Database summary."
                if truncated_cot
                else "Ollama returned empty explanation text; showing Database summary."
            )
            return _fallback_resp(
                "incomplete" if truncated_cot else "error",
                reason,
                prompt_eval=prompt_eval,
                eval_cnt=eval_cnt,
                done_reason=done_reason,
            )

        mismatch = _validate_ask_qwen_output(clean_text, ask_result)
        if mismatch:
            return _fallback_resp(
                "contradiction",
                mismatch,
                prompt_eval=prompt_eval,
                eval_cnt=eval_cnt,
                done_reason=done_reason,
                mismatch_warning=mismatch,
            )

        return {
            "result_id": rid,
            "status": "ok",
            "used_qwen": True,
            "model": model,
            "text": clean_text,
            "error": None,
            "fallback_label": None,
            "fallback_text": None,
            "fresh": True,
            "persisted": False,
            "duration_ms": elapsed_ms,
            "prompt_eval_count": prompt_eval,
            "eval_count": eval_cnt,
            "done_reason": done_reason,
            "mismatch_warning": None,
        }
    except httpx.TimeoutException as exc:
        return _fallback_resp("timeout", f"Ollama timeout after {eff_timeout:.0f}s ({type(exc).__name__}); showing Database summary.")
    except (httpx.TransportError, ValueError) as exc:
        return _fallback_resp("unavailable", f"Local Ollama unavailable: {type(exc).__name__}; showing Database summary.")

