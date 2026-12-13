"""Generic company/instrument catalog resolution, local OHLCV price history, and official exchange/issuer filing retrieval."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import duckdb
import httpx

from .store import connect, get_root
from .web_evidence import (
    _is_safe_public_url,
    get_tavily_status,
    inspect_and_cache_web_source,
    lookup_cached_web_source,
    normalize_url,
    sanitize_untrusted_text,
    search_tavily_with_diagnostics,
)

IST = ZoneInfo("Asia/Kolkata")
_MAX_FILING_PDF_BYTES = 3_000_000

_NOISE_TOKENS = {
    "share",
    "shares",
    "stock",
    "stocks",
    "equity",
    "equities",
    "company",
    "companies",
    "co",
    "ltd",
    "limited",
    "inc",
    "corp",
    "price",
    "prices",
    "history",
    "historical",
    "chart",
    "charts",
    "close",
    "closing",
    "return",
    "returns",
    "filing",
    "filings",
    "annual",
    "report",
    "reports",
    "results",
    "quarter",
    "quarterly",
    "announcement",
    "announcements",
    "disclosure",
    "disclosures",
    "sebi",
    "latest",
    "recent",
    "new",
    "news",
    "online",
    "web",
    "detail",
    "details",
    "info",
    "information",
    "data",
    "about",
    "for",
    "of",
    "the",
    "a",
    "an",
    "in",
    "on",
    "to",
    "with",
    "from",
    "me",
    "my",
    "please",
    "show",
    "give",
    "find",
    "check",
    "search",
    "lookup",
    "look",
    "up",
    "what",
    "is",
    "are",
    "was",
    "ka",
    "ki",
    "ke",
    "ko",
    "mein",
    "me",
    "kya",
    "hai",
    "hain",
    "batao",
    "dikhao",
    "chahiye",
    "aur",
}

_FILING_HINT_TOKENS = {
    "filing",
    "filings",
    "annual",
    "report",
    "reports",
    "results",
    "quarter",
    "quarterly",
    "announcement",
    "announcements",
    "disclosure",
    "disclosures",
    "sebi",
}

_PRICE_HINT_TOKENS = {
    "price",
    "prices",
    "history",
    "historical",
    "chart",
    "charts",
    "close",
    "closing",
    "bars",
    "ohlcv",
}


def _with_db(db: duckdb.DuckDBPyConnection | None, root: Path, fn: Callable[[duckdb.DuckDBPyConnection], Any]) -> Any:
    if db is not None:
        return fn(db)
    with connect(root) as conn:
        return fn(conn)


def get_supported_research_capabilities(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> list[dict[str, str]]:
    """Generate dynamic research capability descriptors from the active workspace database and environment."""
    resolved_root = Path(root) if root is not None else get_root()
    fii_dates = 0
    eq_count = 0
    eq_bars_count = 0
    macro_series_count = 0
    try:
        def _read_counts(conn: duckdb.DuckDBPyConnection) -> tuple[int, int, int, int]:
            row_fii = conn.execute(
                """
                SELECT count(DISTINCT session_date)
                FROM fii_dii_cash_flows
                WHERE COALESCE(UPPER(frequency), 'DAILY') = 'DAILY'
                  AND COALESCE(UPPER(quality_disposition), 'ELIGIBLE') NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
                  AND category IN ('FII', 'FPI')
                """
            ).fetchone()
            f_cnt = int(row_fii[0] or 0) if row_fii else 0
            row_eq = conn.execute("SELECT count(*) FROM instrument_master WHERE segment IN ('NSE_EQ', 'NSE_BE', 'NSE_SM')").fetchone()
            e_cnt = int(row_eq[0] or 0) if row_eq else 0
            row_bars = conn.execute(
                "SELECT count(DISTINCT instrument_id) FROM market_bars_catalog WHERE timeframe = '1d' AND segment = 'NSE_EQ'"
            ).fetchone()
            eb_cnt = int(row_bars[0] or 0) if row_bars else 0
            try:
                row_macro = conn.execute("SELECT count(DISTINCT series_id) FROM macro_series_observations").fetchone()
                m_cnt = int(row_macro[0] or 0) if row_macro else 0
            except Exception:
                m_cnt = 0
            return f_cnt, e_cnt, eb_cnt, m_cnt

        fii_dates, eq_count, eq_bars_count, macro_series_count = _with_db(db, resolved_root, _read_counts)
    except Exception:
        pass

    tav = get_tavily_status()
    caps = [
        {
            "id": "fpi_commodity_cross_asset",
            "title": "Cross-Asset Research Explorer",
            "description": f"Hypotheses, overlap checks, scatter/time-series charts, and relationship graphs across FPI flows, Brent crude, gold, USD/INR ({macro_series_count} macro series indexed).",
            "example_question": "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
        },
        {
            "id": "company_lookup_price_and_filings",
            "title": "Company Catalog, Local Price History & Official Filings",
            "description": f"Resolve company names/symbols/aliases across {eq_count} listed equities ({eq_bars_count} with local daily bars) and inspect Price history or Latest exchange/issuer filings.",
            "example_question": "motilal oswal share",
        },
        {
            "id": "daily_fii_coverage",
            "title": "Daily FII/FPI Cash Coverage Audit",
            "description": f"Read-only count, latest session date, and venue/source breakdown across {fii_dates} verified daily FII/FPI cash session(s).",
            "example_question": "How much daily FII cash-flow history do I have?",
        },
        {
            "id": "nifty_decline_after_fii_selling",
            "title": "Nifty 50 Next-Session Decline After FII Selling",
            "description": "NSE calendar-aligned event study pairing eligible FII/FPI net-selling sessions (t) with Nifty 50 next-session closes (t+1).",
            "example_question": "After FII net selling, how often did Nifty 50 fall the next trading day?",
        },
        {
            "id": "online_evidence_search",
            "title": "Online Evidence & Verified Document Search",
            "description": (
                "Tavily web discovery + direct official exchange/archive verification (Tavily key configured)."
                if tav["configured"]
                else "Direct official exchange/archive retrieval + cached verification (TAVILY_API_KEY not currently set in backend)."
            ),
            "example_question": "What is the relationship between Brent crude oil and USD/INR?",
        },
    ]
    return caps


def extract_company_search_tokens(question: str) -> dict[str, Any]:
    """Strip generic financial/language words to isolate generic company/symbol search tokens."""
    raw = str(question or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9&\-\s]", " ", raw)
    raw_tokens = [t for t in cleaned.split() if t]
    low_tokens = [t.lower() for t in raw_tokens]

    action_hint = "overview"
    if any(t in _FILING_HINT_TOKENS for t in low_tokens):
        action_hint = "latest_filing"
    elif any(t in _PRICE_HINT_TOKENS for t in low_tokens):
        action_hint = "price_history"
    elif "online" in low_tokens or "web" in low_tokens or "news" in low_tokens:
        action_hint = "search_online"

    core_tokens: list[str] = []
    for tok in raw_tokens:
        tl = tok.lower()
        if tl in _NOISE_TOKENS:
            continue
        if len(tl) == 1 and not tl.isdigit():
            continue
        core_tokens.append(tok)

    return {
        "raw_query": raw,
        "core_tokens": core_tokens,
        "search_phrase": " ".join(core_tokens).strip(),
        "action_hint": action_hint,
        "prefer_annual_report": ("annual" in low_tokens and "report" in low_tokens),
    }


def _score_instrument_candidate(row: dict[str, Any], core_tokens: list[str], phrase_upper: str) -> tuple[float, bool, str]:
    """Generically score an instrument_master row against extracted query tokens."""
    sym_u = str(row.get("symbol") or "").upper().strip()
    name_u = str(row.get("company_name") or "").upper().strip()
    isin_u = str(row.get("isin") or "").upper().strip()
    prev_u = str(row.get("previous_symbols_json") or "").upper()
    combined_u = f"{sym_u} {name_u} {isin_u} {prev_u}"
    name_words = [w for w in re.split(r"[^A-Z0-9&]+", name_u) if w]

    matched_count = 0
    prefix_hits = 0
    reasons: list[str] = []
    for tok in core_tokens:
        tu = tok.upper()
        if re.search(rf"(?<![A-Z0-9]){re.escape(tu)}(?![A-Z0-9])", combined_u):
            matched_count += 1
        elif tu in combined_u:
            matched_count += 1
        elif any(w.startswith(tu) or (len(w) >= 2 and tu.startswith(w)) for w in name_words):
            prefix_hits += 1

    total_tokens = max(len(core_tokens), 1)
    all_exact = matched_count == total_tokens and total_tokens > 0
    coverage_ratio = (matched_count + 0.55 * prefix_hits) / total_tokens
    if coverage_ratio < 0.5 and phrase_upper not in combined_u:
        return -1.0, False, "weak token overlap"

    score = coverage_ratio * 120.0
    if sym_u == phrase_upper or (len(core_tokens) == 1 and sym_u == core_tokens[0].upper()):
        score += 220.0
        reasons.append("exact symbol match")
    elif isin_u and isin_u == phrase_upper:
        score += 220.0
        reasons.append("exact ISIN match")

    if all_exact:
        score += 90.0
        reasons.append("all query tokens matched")
    elif matched_count > 0 and prefix_hits > 0:
        score += 20.0
        reasons.append("partial/prefix name match")

    if phrase_upper and len(phrase_upper) >= 4 and phrase_upper in name_u:
        score += 45.0
        reasons.append("contiguous company name phrase")

    seg = str(row.get("segment") or "").upper()
    itype = str(row.get("instrument_type") or "").upper()
    if seg == "NSE_EQ" and itype == "EQ":
        score += 60.0
        reasons.append("NSE Equity share")
    elif seg == "NSE_EQ" and itype in ("BE", "SM"):
        score += 18.0
        reasons.append(f"NSE {itype}")
    elif seg == "NSE_FO" or itype in ("FUT", "CE", "PE"):
        score -= 35.0
        reasons.append("derivative contract")
    elif seg == "NSE_INDEX" or itype == "INDEX":
        score -= 10.0
        reasons.append("market index")

    # Corporate equity ISINs in India start with INE, whereas ETFs/MFs use INF
    if isin_u.startswith("INE"):
        score += 30.0
    elif isin_u.startswith("INF") or "ETF" in name_u or "AMC -" in name_u or "AMC-" in name_u:
        score -= 28.0
        reasons.append("ETF / fund scheme")

    bars_1d = int(row.get("local_bars_1d") or 0)
    if bars_1d > 0:
        score += 45.0 + min(bars_1d / 120.0, 20.0)
        reasons.append(f"{bars_1d} local 1d bars")

    cap = str(row.get("market_cap_bucket") or "").upper()
    if cap == "LARGE_CAP":
        score += 10.0
    elif cap == "MID_CAP":
        score += 6.0
    elif cap == "SMALL_CAP":
        score += 3.0

    # Require substantive match quality: either exact symbol/ISIN match, all tokens matched, or >=2 tokens with partial/phrase match
    qualifies = (
        sym_u == phrase_upper
        or (len(core_tokens) == 1 and (matched_count == 1 or sym_u == core_tokens[0].upper()))
        or all_exact
        or (matched_count >= 1 and (matched_count + prefix_hits) >= total_tokens and seg.startswith("NSE"))
    )
    return round(score, 2), qualifies, ", ".join(reasons) if reasons else "catalog match"


def resolve_company_query(
    query: str,
    *,
    instrument_id: str | None = None,
    limit: int = 8,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Resolve company/stock/alias queries against instrument_master without company-specific keyword rules."""
    resolved_root = Path(root) if root is not None else get_root()
    parsed = extract_company_search_tokens(query)
    core_tokens = parsed["core_tokens"]
    phrase_upper = parsed["search_phrase"].upper()

    def _query_candidates(conn: duckdb.DuckDBPyConnection) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        if instrument_id:
            base_rows = conn.execute(
                """
                SELECT m.internal_id, m.symbol, m.company_name, m.exchange, m.segment, m.instrument_type,
                       m.isin, m.sector, m.industry, m.market_cap_bucket, m.previous_symbols_json,
                       coalesce(sum(CASE WHEN b.timeframe='1d' THEN b.row_count ELSE 0 END), 0) AS local_bars_1d,
                       min(CASE WHEN b.timeframe='1d' THEN b.start_date END) AS first_available_date,
                       max(CASE WHEN b.timeframe='1d' THEN b.end_date END) AS last_available_date,
                       string_agg(DISTINCT b.timeframe, ',') AS timeframes_raw
                FROM instrument_master m
                LEFT JOIN market_bars_catalog b ON b.instrument_id = m.internal_id
                WHERE m.internal_id = ?
                GROUP BY 1,2,3,4,5,6,7,8,9,10,11
                """,
                [instrument_id],
            ).fetchall()
            cols = [d[0] for d in conn.description]
            exact_list = [dict(zip(cols, r)) for r in base_rows]
            if not exact_list:
                return [], {
                    "matched": False,
                    "query": query,
                    "search_tokens": core_tokens,
                    "action_hint": parsed["action_hint"],
                    "prefer_annual_report": parsed["prefer_annual_report"],
                    "selected": None,
                    "matches": [],
                    "ambiguous_or_multiple": False,
                    "match_count": 0,
                }
            selected_row = exact_list[0]
            sib_tokens = core_tokens or [str(selected_row.get("company_name") or selected_row.get("symbol") or "").split()[0]]
            sib_pats = [f"%{t.upper()}%" for t in sib_tokens[:3] if len(t) >= 2]
            cands = list(exact_list)
            if sib_pats:
                or_clauses = " OR ".join(
                    "(UPPER(COALESCE(m.symbol,'')) LIKE ? OR UPPER(COALESCE(m.company_name,'')) LIKE ? OR UPPER(COALESCE(m.isin,'')) LIKE ? OR UPPER(COALESCE(m.previous_symbols_json,'')) LIKE ?)"
                    for _ in sib_pats
                )
                flat_params: list[Any] = []
                for p in sib_pats:
                    flat_params.extend([p, p, p, p])
                sib_rows = conn.execute(
                    f"""
                    SELECT m.internal_id, m.symbol, m.company_name, m.exchange, m.segment, m.instrument_type,
                           m.isin, m.sector, m.industry, m.market_cap_bucket, m.previous_symbols_json,
                           coalesce(sum(CASE WHEN b.timeframe='1d' THEN b.row_count ELSE 0 END), 0) AS local_bars_1d,
                           min(CASE WHEN b.timeframe='1d' THEN b.start_date END) AS first_available_date,
                           max(CASE WHEN b.timeframe='1d' THEN b.end_date END) AS last_available_date,
                           string_agg(DISTINCT b.timeframe, ',') AS timeframes_raw
                    FROM instrument_master m
                    LEFT JOIN market_bars_catalog b ON b.instrument_id = m.internal_id
                    WHERE m.internal_id != ? AND ({or_clauses})
                    GROUP BY 1,2,3,4,5,6,7,8,9,10,11
                    LIMIT 60
                    """,
                    [instrument_id, *flat_params],
                ).fetchall()
                scols = [d[0] for d in conn.description]
                cands.extend(dict(zip(scols, r)) for r in sib_rows)
            return cands, None

        if not core_tokens:
            return [], {
                "matched": False,
                "query": query,
                "search_tokens": [],
                "action_hint": parsed["action_hint"],
                "prefer_annual_report": parsed["prefer_annual_report"],
                "selected": None,
                "matches": [],
                "ambiguous_or_multiple": False,
                "match_count": 0,
            }
        token_pats = [f"%{t.upper()}%" for t in core_tokens[:4] if len(t) >= 2]
        if not token_pats:
            token_pats = [f"%{t.upper()}%" for t in core_tokens[:2]]
        or_clauses = " OR ".join(
            "(UPPER(COALESCE(m.symbol,'')) LIKE ? OR UPPER(COALESCE(m.company_name,'')) LIKE ? OR UPPER(COALESCE(m.isin,'')) LIKE ? OR UPPER(COALESCE(m.previous_symbols_json,'')) LIKE ?)"
            for _ in token_pats
        )
        flat_params = []
        for p in token_pats:
            flat_params.extend([p, p, p, p])
        rows = conn.execute(
            f"""
            SELECT m.internal_id, m.symbol, m.company_name, m.exchange, m.segment, m.instrument_type,
                   m.isin, m.sector, m.industry, m.market_cap_bucket, m.previous_symbols_json,
                   coalesce(sum(CASE WHEN b.timeframe='1d' THEN b.row_count ELSE 0 END), 0) AS local_bars_1d,
                   min(CASE WHEN b.timeframe='1d' THEN b.start_date END) AS first_available_date,
                   max(CASE WHEN b.timeframe='1d' THEN b.end_date END) AS last_available_date,
                   string_agg(DISTINCT b.timeframe, ',') AS timeframes_raw
            FROM instrument_master m
            LEFT JOIN market_bars_catalog b ON b.instrument_id = m.internal_id
            WHERE {or_clauses}
            GROUP BY 1,2,3,4,5,6,7,8,9,10,11
            LIMIT 100
            """,
            flat_params,
        ).fetchall()
        cols = [d[0] for d in conn.description]
        return [dict(zip(cols, r)) for r in rows], None

    candidates, early_ret = _with_db(db, resolved_root, _query_candidates)
    if early_ret is not None:
        return early_ret

    scored: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for cand in candidates:
        cid = str(cand["internal_id"])
        if cid in seen_ids:
            continue
        seen_ids.add(cid)
        score, qualifies, reason = _score_instrument_candidate(cand, core_tokens, phrase_upper)
        if not qualifies and not (instrument_id and cid == instrument_id):
            continue
        tfs = sorted(x for x in str(cand.get("timeframes_raw") or "").split(",") if x)
        scored.append({
            "instrument_id": cid,
            "symbol": cand.get("symbol"),
            "company_name": cand.get("company_name"),
            "exchange": cand.get("exchange"),
            "segment": cand.get("segment"),
            "instrument_type": cand.get("instrument_type"),
            "isin": cand.get("isin"),
            "sector": cand.get("sector"),
            "industry": cand.get("industry"),
            "market_cap_bucket": cand.get("market_cap_bucket"),
            "local_bars_1d": int(cand.get("local_bars_1d") or 0),
            "first_available_date": cand.get("first_available_date"),
            "last_available_date": cand.get("last_available_date"),
            "timeframes_available": tfs,
            "is_primary_equity": (
                str(cand.get("segment") or "") == "NSE_EQ"
                and str(cand.get("instrument_type") or "") == "EQ"
                and str(cand.get("isin") or "").startswith("INE")
            ),
            "match_score": 1000.0 if (instrument_id and cid == instrument_id) else score,
            "match_reason": "user selected match" if (instrument_id and cid == instrument_id) else reason,
        })

    scored.sort(
        key=lambda x: (
            1 if (instrument_id and x["instrument_id"] == instrument_id) else 0,
            x["match_score"],
            x["local_bars_1d"],
            str(x.get("symbol") or ""),
        ),
        reverse=True,
    )
    top_matches = scored[: max(1, min(limit, 12))]
    # Filter weak tail matches only if top match is overwhelmingly stronger and tail didn't match all tokens
    if not top_matches and not instrument_id and 1<=len(core_tokens)<=4 and len(core_tokens[0])>=6:
        # A single edit in the issuer token is allowed only for a unique NSE equity.
        def near(conn):
            return conn.execute("""select internal_id,company_name from instrument_master where segment='NSE_EQ' and instrument_type='EQ' and active and levenshtein(upper(symbol),?)=1 limit 3""",[core_tokens[0].upper()]).fetchall()
        suggestions=_with_db(db,resolved_root,near)
        if len(suggestions)==1 and all(t.upper() in (suggestions[0][1] or '').upper() for t in core_tokens[1:]):
            candidate=resolve_company_query(query,instrument_id=suggestions[0][0],limit=limit,db=db,root=root)
            candidate["spelling_suggestion"]=True
            return candidate
    if not top_matches:
        return {
            "matched": False,
            "query": query,
            "search_tokens": core_tokens,
            "action_hint": parsed["action_hint"],
            "prefer_annual_report": parsed["prefer_annual_report"],
            "selected": None,
            "matches": [],
            "ambiguous_or_multiple": False,
            "match_count": 0,
        }

    selected = top_matches[0]
    return {
        "matched": True,
        "query": query,
        "search_tokens": core_tokens,
        "action_hint": parsed["action_hint"],
        "prefer_annual_report": parsed["prefer_annual_report"],
        "selected": selected,
        "matches": top_matches,
        "ambiguous_or_multiple": len(top_matches) > 1,
        "match_count": len(top_matches),
    }


def get_company_price_history(
    instrument_id: str,
    *,
    timeframe: str = "1d",
    max_points: int = 260,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Load local verified OHLCV history and return metrics directly from market_bars_catalog + Parquet."""
    resolved_root = Path(root) if root is not None else get_root()

    def _read_meta_and_cat(conn: duckdb.DuckDBPyConnection) -> tuple[dict[str, Any] | None, list[str], list[tuple[Any, ...]]]:
        meta_row = conn.execute(
            """
            SELECT internal_id, symbol, company_name, exchange, segment, instrument_type, isin, sector, industry, market_cap_bucket
            FROM instrument_master WHERE internal_id = ?
            """,
            [instrument_id],
        ).fetchone()
        if not meta_row:
            return None, [], []
        mcols = [d[0] for d in conn.description]
        meta_dict = dict(zip(mcols, meta_row))
        tfs = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT timeframe FROM market_bars_catalog WHERE instrument_id = ? ORDER BY timeframe",
                [instrument_id],
            ).fetchall()
        ]
        c_rows = conn.execute(
            """
            SELECT parquet_path, source, adjustment, start_date, end_date, row_count
            FROM market_bars_catalog
            WHERE instrument_id = ? AND timeframe = ?
            ORDER BY year ASC
            """,
            [instrument_id, timeframe],
        ).fetchall()
        return meta_dict, tfs, c_rows

    meta, avail_tfs, cat_rows = _with_db(db, resolved_root, _read_meta_and_cat)
    if meta is None:
        return {
            "status": "not_found",
            "instrument_id": instrument_id,
            "error": f"Instrument {instrument_id} was not found in instrument_master.",
            "chart_series": [],
            "limitations": [f"{instrument_id} is not registered in the local instrument_master catalog."],
        }

    paths = [str(r[0]) for r in cat_rows if r[0] and Path(r[0]).is_file()]
    sources = sorted({str(r[1]) for r in cat_rows if r[1]})
    adjustments = sorted({str(r[2]) for r in cat_rows if r[2]})
    if not paths:
        return {
            "status": "no_local_bars",
            **meta,
            "timeframe": timeframe,
            "timeframes_available": avail_tfs,
            "total_bars": 0,
            "first_available_date": None,
            "last_available_date": None,
            "last_close": None,
            "sources": sources,
            "adjustment": adjustments[0] if adjustments else None,
            "unit": "INR per share" if str(meta.get("segment") or "") != "NSE_INDEX" else "Index points",
            "chart_series": [],
            "limitations": [
                (
                    f"No local {timeframe} OHLCV bars are cached for {meta.get('symbol') or instrument_id} ({instrument_id}). "
                    + (f"Other available local timeframes: {', '.join(avail_tfs)}." if avail_tfs else "Use Data -> Upstox/Downloader feeds or Search online.")
                )
            ],
        }

    mem = duckdb.connect(":memory:")
    try:
        df = mem.execute(
            """
            SELECT CAST(timestamp AS VARCHAR) AS ts, open, high, low, close, volume
            FROM read_parquet(?)
            WHERE instrument_id = ?
            ORDER BY timestamp ASC
            """,
            [paths, instrument_id],
        ).df()
    finally:
        mem.close()

    if df.empty:
        return {
            "status": "no_local_bars",
            **meta,
            "timeframe": timeframe,
            "timeframes_available": avail_tfs,
            "total_bars": 0,
            "first_available_date": None,
            "last_available_date": None,
            "last_close": None,
            "sources": sources,
            "adjustment": adjustments[0] if adjustments else "raw",
            "unit": "INR per share" if str(meta.get("segment") or "") != "NSE_INDEX" else "Index points",
            "chart_series": [],
            "limitations": [f"Registered parquet partitions for {instrument_id} contained 0 matching rows."],
        }

    df["date"] = df["ts"].astype(str).str.slice(0, 10)
    closes = [float(x) for x in df["close"].tolist()]
    n = len(df)
    last_row = df.iloc[-1]
    last_close = float(last_row["close"])
    prev_close = float(df.iloc[-2]["close"]) if n >= 2 else None
    chg_1d_abs = round(last_close - prev_close, 2) if prev_close is not None else None
    chg_1d_pct = round((last_close / prev_close - 1.0) * 100.0, 2) if prev_close and prev_close > 0 else None

    ret_20 = round((last_close / closes[-21] - 1.0) * 100.0, 2) if n >= 21 and closes[-21] > 0 else None
    ret_252 = round((last_close / closes[-253] - 1.0) * 100.0, 2) if n >= 253 and closes[-253] > 0 else None
    win = df.iloc[-252:] if n >= 252 else df
    high_252 = round(float(win["high"].max()), 2)
    low_252 = round(float(win["low"].min()), 2)

    tail = df.iloc[-max(1, min(int(max_points), n)) :]
    chart_series = [
        {
            "date": str(r["date"]),
            "open": round(float(r["open"]), 2),
            "high": round(float(r["high"]), 2),
            "low": round(float(r["low"]), 2),
            "close": round(float(r["close"]), 2),
            "volume": int(r["volume"] or 0),
        }
        for _, r in tail.iterrows()
    ]

    adj_label = adjustments[0] if adjustments else "raw"
    limitations = [
        f"Local OHLCV series uses stored adjustment='{adj_label}' through {str(last_row['date'])}; verify post-cutoff corporate actions or intraday ticks separately."
    ]

    return {
        "status": "ok",
        **meta,
        "timeframe": timeframe,
        "timeframes_available": avail_tfs,
        "total_bars": int(n),
        "first_available_date": str(df.iloc[0]["date"]),
        "last_available_date": str(last_row["date"]),
        "last_open": round(float(last_row["open"]), 2),
        "last_high": round(float(last_row["high"]), 2),
        "last_low": round(float(last_row["low"]), 2),
        "last_close": round(last_close, 2),
        "last_volume": int(last_row["volume"] or 0),
        "prev_close": round(prev_close, 2) if prev_close is not None else None,
        "change_1d_abs": chg_1d_abs,
        "change_1d_pct": chg_1d_pct,
        "return_20_bars_pct": ret_20,
        "return_252_bars_pct": ret_252,
        "period_high_252": high_252,
        "period_low_252": low_252,
        "sources": sources,
        "adjustment": adj_label,
        "unit": "INR per share" if str(meta.get("segment") or "") != "NSE_INDEX" else "Index points",
        "chart_series": chart_series,
        "limitations": limitations,
    }


def _fetch_nse_official_filings_list(
    symbol: str,
    *,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Query NSE corporate announcements & annual reports JSON APIs with warm session cookies."""
    sym_clean = quote(symbol.strip().upper(), safe="")
    ann_url = f"https://www.nseindia.com/api/corporate-announcements?index=equities&symbol={sym_clean}"
    ar_url = f"https://www.nseindia.com/api/annual-reports?index=equities&symbol={sym_clean}"

    announcements: list[dict[str, Any]] = []
    annual_reports: list[dict[str, Any]] = []
    errors: list[str] = []

    if fetch_fn is not None:
        for kind, url in (("ann", ann_url), ("ar", ar_url)):
            try:
                resp = fetch_fn(url, method="GET")
                if int(resp.get("status_code") or 0) == 200 and resp.get("content"):
                    data = json.loads(bytes(resp["content"]).decode("utf-8", errors="ignore"))
                    if kind == "ann" and isinstance(data, list):
                        announcements = data
                    elif kind == "ar":
                        rows = data.get("data") if isinstance(data, dict) else data
                        if isinstance(rows, list):
                            annual_reports = rows
                else:
                    errors.append(f"NSE {kind} API returned HTTP {resp.get('status_code')}")
            except Exception as exc:
                errors.append(f"NSE {kind} API error: {type(exc).__name__}")
        return {"announcements": announcements, "annual_reports": annual_reports, "errors": errors}

    hdrs = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json,text/html,*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        with httpx.Client(headers=hdrs, follow_redirects=True, timeout=httpx.Timeout(15.0, connect=8.0)) as client:
            try:
                client.get("https://www.nseindia.com/")
            except Exception as exc:
                errors.append(f"NSE cookie warmup failed ({type(exc).__name__})")
            for kind, url in (("ann", ann_url), ("ar", ar_url)):
                try:
                    r = client.get(url, headers={"Referer": "https://www.nseindia.com/companies-listing/corporate-filings-announcements"})
                    if r.status_code == 200:
                        data = r.json()
                        if kind == "ann" and isinstance(data, list):
                            announcements = data
                        elif kind == "ar":
                            rows = data.get("data") if isinstance(data, dict) else data
                            if isinstance(rows, list):
                                annual_reports = rows
                    else:
                        errors.append(f"NSE {kind} API HTTP {r.status_code}")
                except Exception as exc:
                    errors.append(f"NSE {kind} fetch error: {type(exc).__name__}")
    except Exception as exc:
        errors.append(f"NSE session setup failed: {type(exc).__name__}")
    return {"announcements": announcements, "annual_reports": annual_reports, "errors": errors}


def _fetch_document_binary(url: str, *, fetch_fn: Callable[..., dict[str, Any]] | None = None) -> dict[str, Any]:
    if fetch_fn is not None:
        return fetch_fn(url, method="GET")
    ok, err = _is_safe_public_url(url)
    if not ok:
        raise ValueError(f"Blocked unsafe URL: {err}")
    hdrs = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/pdf,text/html,application/json,*/*",
    }
    with httpx.Client(headers=hdrs, follow_redirects=True, timeout=httpx.Timeout(18.0, connect=8.0)) as client:
        with client.stream("GET", url) as r:
            buf = bytearray()
            truncated = False
            for chunk in r.iter_bytes():
                buf.extend(chunk)
                if len(buf) >= _MAX_FILING_PDF_BYTES:
                    truncated = True
                    break
            return {
                "status_code": r.status_code,
                "url": str(r.url),
                "content_type": str(r.headers.get("content-type") or ""),
                "last_modified": r.headers.get("last-modified"),
                "content": bytes(buf[:_MAX_FILING_PDF_BYTES]),
                "truncated": truncated,
            }


def fetch_company_latest_filing(
    instrument_id: str,
    *,
    query_hint: str | None = None,
    prefer_annual_report: bool = False,
    use_tavily: bool = True,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Discover and verify an original issuer/exchange filing via Tavily + official NSE corporate archives."""
    resolved_root = Path(root) if root is not None else get_root()
    row = _with_db(
        db,
        resolved_root,
        lambda conn: conn.execute(
            "SELECT internal_id, symbol, company_name, exchange, segment, isin FROM instrument_master WHERE internal_id = ?",
            [instrument_id],
        ).fetchone(),
    )
    if not row:
        return {
            "status": "not_found",
            "instrument_id": instrument_id,
            "tavily_outcome": get_tavily_status(),
            "tavily_discovered_url": None,
            "primary_filing": None,
            "recent_filings": [],
            "request_trace": [],
            "errors": [f"Instrument {instrument_id} not found in instrument_master."],
            "limitations": [f"{instrument_id} is not registered in instrument_master."],
        }

    meta = {
        "instrument_id": str(row[0]),
        "symbol": str(row[1] or ""),
        "company_name": str(row[2] or ""),
        "exchange": str(row[3] or "NSE"),
        "segment": str(row[4] or ""),
        "isin": row[5],
    }
    sym = meta["symbol"]
    cname = meta["company_name"]
    search_q = f'"{cname}" {sym} official filing annual report OR corporate announcement site:nseindia.com OR site:bseindia.com'

    request_trace: list[dict[str, Any]] = [
        {"step": "browser_or_client", "status": "ok", "detail": f"Requested Latest filing for {sym} ({cname})"},
        {"step": "fastapi_route", "status": "ok", "detail": f"Resolved {meta['instrument_id']} ({meta['exchange']}) from instrument_master"},
    ]

    # 1. Tavily discovery step (diagnosed cleanly across all 6 states)
    if use_tavily:
        tav = search_tavily_with_diagnostics(search_q, fetch_fn=fetch_fn, max_results=4)
    else:
        tav = {
            **get_tavily_status(),
            "outcome": "disabled_by_caller",
            "http_status": None,
            "lead_count": 0,
            "leads": [],
            "latency_ms": 0.0,
        }
    request_trace.append({
        "step": "tavily_search",
        "status": tav["outcome"],
        "http_status": tav["http_status"],
        "lead_count": tav["lead_count"],
        "latency_ms": tav["latency_ms"],
        "detail": tav["message"],
    })

    errors: list[str] = []
    if tav["outcome"] in ("auth_failed", "quota_exceeded", "timeout", "provider_error"):
        errors.append(tav["message"])

    tavily_leads = list(tav.get("leads") or [])
    tavily_verified_item: dict[str, Any] | None = None
    tavily_discovered_url: str | None = None
    # Prefer official NSE/BSE/issuer PDF or filing leads returned by Tavily first
    sorted_leads = sorted(
        tavily_leads,
        key=lambda ld: (
            1 if ".pdf" in str(ld.get("url") or "").lower() else 0,
            1 if any(dom in str(ld.get("url") or "").lower() for dom in ("nseindia", "bseindia", "sebi.gov")) else 0,
        ),
        reverse=True,
    )
    if sorted_leads:
        top_lead = sorted_leads[0]
        cand_url = str(top_lead.get("url") or "").strip()
        if cand_url:
            tavily_discovered_url = cand_url
            try:
                t_resp = _fetch_document_binary(cand_url, fetch_fn=fetch_fn)
                if int(t_resp.get("status_code") or 0) == 200 and t_resp.get("content"):
                    tavily_verified_item = inspect_and_cache_web_source(
                        url=str(t_resp.get("url") or cand_url),
                        publisher=str(top_lead.get("publisher") or urlparse(cand_url).hostname or "Tavily discovered source"),
                        title_hint=str(top_lead.get("title") or f"{sym} Official Filing"),
                        query=f"{sym} filing",
                        retrieval_path="tavily_then_direct_open",
                        resp=t_resp,
                        eligible_hint=False,
                        root=resolved_root,
                        db=db,
                    )
            except Exception as exc:
                errors.append(f"Tavily-discovered URL inspection failed ({cand_url}): {type(exc).__name__}")

    # 2. Direct NSE official corporate announcements & annual reports API
    nse_data = _fetch_nse_official_filings_list(sym, fetch_fn=fetch_fn) if sym else {"announcements": [], "annual_reports": [], "errors": []}
    errors.extend(nse_data["errors"])
    announcements = [a for a in nse_data["announcements"] if isinstance(a, dict)]
    annual_reports = [r for r in nse_data["annual_reports"] if isinstance(r, dict)]

    request_trace.append({
        "step": "direct_official_archive",
        "status": "ok" if (announcements or annual_reports) else "unavailable",
        "announcement_count": len(announcements),
        "annual_report_count": len(annual_reports),
        "detail": f"NSE official API returned {len(announcements)} announcements and {len(annual_reports)} annual reports for {sym}.",
    })

    recent_filings: list[dict[str, Any]] = []
    for a in announcements:
        subj, _ = sanitize_untrusted_text(str(a.get("attchmntText") or a.get("desc") or "Corporate Announcement"), max_len=240)
        recent_filings.append({
            "kind": "Corporate Announcement",
            "category": str(a.get("desc") or "Filing"),
            "filing_date": str(a.get("an_dt") or a.get("sort_date") or ""),
            "subject": subj,
            "url": str(a.get("attchmntFile") or "").strip(),
            "publisher": "NSE India Corporate Filings (Official Exchange Archive)",
        })
    for ar in annual_reports:
        from_y = str(ar.get("fromYr") or "")
        to_y = str(ar.get("toYr") or "")
        yr_lbl = f"FY {from_y}-{to_y}" if from_y and to_y else "Annual Report"
        recent_filings.append({
            "kind": "Annual Report",
            "category": f"{yr_lbl} ({ar.get('submission_type') or 'Official'})",
            "filing_date": str(ar.get("broadcast_dttm") or ar.get("disseminationDateTime") or ""),
            "subject": f"{cname} {yr_lbl} Annual Report ({ar.get('attFileSize') or 'PDF'})",
            "url": str(ar.get("fileName") or "").strip(),
            "publisher": "NSE India Annual Reports (Official Exchange Archive)",
        })

    def filing_time(filing: dict[str, Any]) -> datetime:
        value = filing["filing_date"]
        for pattern in ("%d-%b-%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(value, pattern)
            except ValueError:
                continue
        return datetime.min

    recent_filings.sort(key=filing_time, reverse=True)
    documents = [filing for filing in recent_filings if filing["url"]]
    if prefer_annual_report:
        annual = [filing for filing in documents if filing["kind"] == "Annual Report"]
        documents = annual or documents
    chosen_official = next(iter(documents), None)
    unique_filings = {}
    for filing in recent_filings:
        key = filing["url"] or (filing["filing_date"], filing["subject"])
        unique_filings.setdefault(key, filing)
    recent_filings = list(unique_filings.values())

    verified_official: dict[str, Any] | None = None
    if chosen_official and chosen_official.get("url"):
        u = chosen_official["url"]
        try:
            doc_resp = _fetch_document_binary(u, fetch_fn=fetch_fn)
            if int(doc_resp.get("status_code") or 0) == 200 and doc_resp.get("content"):
                verified_official = inspect_and_cache_web_source(
                    url=str(doc_resp.get("url") or u),
                    publisher=chosen_official["publisher"],
                    title_hint=f"{sym} — {chosen_official['category']} ({chosen_official['filing_date']})",
                    query=f"{sym} official filing",
                    retrieval_path="direct_official_archive",
                    resp=doc_resp,
                    eligible_hint=False,
                    root=resolved_root,
                    db=db,
                )
            else:
                cached = lookup_cached_web_source(normalize_url(u), db=db, root=resolved_root)
                if cached:
                    verified_official = cached
                else:
                    errors.append(f"Official filing PDF download returned HTTP {doc_resp.get('status_code')}: {u}")
        except Exception as exc:
            cached = lookup_cached_web_source(normalize_url(u), db=db, root=resolved_root)
            if cached:
                verified_official = cached
            else:
                errors.append(f"Official filing fetch failed ({type(exc).__name__}): {u}")

    primary_doc = tavily_verified_item if (tavily_verified_item and not verified_official) else (verified_official or tavily_verified_item)
    primary_filing: dict[str, Any] | None = None
    if primary_doc:
        section_lbl = chosen_official["category"] if (chosen_official and primary_doc is verified_official) else (primary_doc.get("page_or_table_ref") or "Section 1")
        filing_dt = chosen_official["filing_date"] if (chosen_official and primary_doc is verified_official) else (primary_doc.get("published_at") or "Date unknown")
        filing_subj = chosen_official["subject"] if (chosen_official and primary_doc is verified_official) else primary_doc.get("title")
        if tavily_verified_item and verified_official:
            prov_label = "tavily_and_official_verified"
        elif primary_doc.get("from_cache"):
            prov_label = "cached"
        elif primary_doc is tavily_verified_item:
            prov_label = "tavily_discovery"
        else:
            prov_label = "direct_official_archive"
        primary_filing = {
            "evidence_id": primary_doc.get("evidence_id"),
            "publisher": primary_doc.get("publisher"),
            "title": primary_doc.get("title"),
            "filing_type": section_lbl,
            "filing_date": filing_dt,
            "filing_subject": filing_subj,
            "original_document_url": primary_doc.get("url"),
            "tavily_discovered_url": tavily_discovered_url,
            "page_or_table_ref": primary_doc.get("page_or_table_ref"),
            "section_or_subject": f"{section_lbl} — {primary_doc.get('page_or_table_ref')}",
            "passage_excerpt": primary_doc.get("passage_excerpt"),
            "figure_vs_commentary": primary_doc.get("figure_vs_commentary"),
            "retrieved_at": primary_doc.get("retrieved_at"),
            "content_sha256": primary_doc.get("raw_sha256"),
            "provenance_mode": prov_label,
            "from_cache": bool(primary_doc.get("from_cache")),
            "source_verified": bool(primary_doc.get("source_verified")),
            "prompt_injection_sanitized": bool(primary_doc.get("prompt_injection_sanitized")),
            "rejection_reason": primary_doc.get("rejection_reason"),
        }

    request_trace.append({
        "step": "source_verification",
        "status": "ok" if (primary_filing and primary_filing.get("source_verified")) else "unavailable",
        "provenance_mode": primary_filing.get("provenance_mode") if primary_filing else "unavailable",
        "detail": (
            f"Verified original filing ({primary_filing['page_or_table_ref']}, provenance={primary_filing['provenance_mode']})."
            if primary_filing
            else "No original filing document could be opened and verified."
        ),
    })

    limitations = [
        "Qualitative exchange filings & corporate disclosures are source-verified for citation only; verify financial period-end dates separately from exchange dissemination dates.",
    ]
    if tav["outcome"] != "success":
        limitations.append(f"Tavily web discovery outcome: {tav['outcome']} — {tav['message']}")

    return {
        "status": "ok" if primary_filing else ("partial" if recent_filings or tavily_leads else "unavailable"),
        **meta,
        "tavily_outcome": tav,
        "tavily_discovered_url": tavily_discovered_url,
        "tavily_leads": tavily_leads,
        "primary_filing": primary_filing,
        "recent_filings": recent_filings,
        "request_trace": request_trace,
        "limitations": limitations,
        "errors": errors,
    }


def build_company_ask_response(
    question: str,
    *,
    instrument_id: str | None = None,
    include_filing: bool = False,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any] | None:
    """Resolve a natural-language company/stock query into verified local prices, disambiguation matches, and optional filings."""
    resolved_root = Path(root) if root is not None else get_root()
    resolution = resolve_company_query(question, instrument_id=instrument_id, limit=8, db=db, root=resolved_root)
    if not resolution["matched"] or not resolution["selected"]:
        return None

    selected = resolution["selected"]
    sid = selected["instrument_id"]
    price_history = get_company_price_history(sid, timeframe="1d", max_points=260, db=db, root=resolved_root)

    run_filing = not resolution.get("spelling_suggestion") and bool(include_filing or resolution["action_hint"] == "latest_filing")
    latest_filing = (
        fetch_company_latest_filing(
            sid,
            query_hint=question,
            prefer_annual_report=bool(resolution.get("prefer_annual_report")),
            use_tavily=True,
            fetch_fn=fetch_fn,
            db=db,
            root=resolved_root,
        )
        if run_filing
        else None
    )

    queried_dt = datetime.now(IST)
    queried_at_ist = queried_dt.isoformat()
    if price_history["status"] == "ok":
        chg_str = (
            f"{'+' if (price_history['change_1d_pct'] or 0) >= 0 else ''}{price_history['change_1d_pct']}% 1d"
            if price_history.get("change_1d_pct") is not None
            else "no prior close"
        )
        headline = (
            f"{selected['company_name']} ({selected['symbol']}, {selected['segment']}) last closed at "
            f"₹{price_history['last_close']:,.2f} ({chg_str}) on {price_history['last_available_date']} "
            f"across {price_history['total_bars']:,} local daily bars."
        )
    else:
        headline = (
            f"Resolved {selected['company_name']} ({selected['symbol']}, {selected['segment']}) in the instrument catalog; "
            f"0 local daily OHLCV bars are currently cached. Use Latest filing or Search online below."
        )

    if resolution.get("spelling_suggestion"):
        headline="Possible spelling match · verify the symbol before using this evidence. "+headline
    from .nse_evidence import evidence
    from .issuer_ledger import read as disclosures
    actions=evidence(resolved_root,queried_dt.date(),selected["symbol"]).get("actions",[]) if selected["segment"]=="NSE_EQ" else []
    if latest_filing and latest_filing.get("primary_filing"):
        pf = latest_filing["primary_filing"]
        headline += f" Latest verified filing: {pf['filing_type']} ({pf['filing_date']})."

    caps = get_supported_research_capabilities(root=resolved_root)
    ev_sha = hashlib.sha256(
        json.dumps({"sid": sid, "q": question, "last": price_history.get("last_available_date")}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    run_id = f"cmp_{uuid.uuid4().hex[:10]}"

    return {
        "result_id": run_id,
        "intent": "company_research",
        "status": "ok" if price_history["status"] == "ok" or (latest_filing and latest_filing.get("primary_filing")) else "no_local_bars",
        "question": question,
        "answer": headline,
        "database_summary": headline,
        "queried_at_ist": queried_at_ist,
        "nse_actions": actions,
        "issuer_ledger": disclosures(resolved_root,selected["symbol"],queried_dt) if selected["segment"]=="NSE_EQ" else {},
        "selected_instrument": selected,
        "matches": resolution["matches"],
        "action_hint": resolution["action_hint"],
        "price_history": price_history,
        "latest_filing": latest_filing,
        "tavily_status": get_tavily_status(),
        "supported_capabilities": caps,
        "supported_examples": [c["example_question"] for c in caps],
        "limitations": [
            *(price_history.get("limitations") or []),
            *((latest_filing or {}).get("limitations") or []),
        ],
        "evidence_sha256": ev_sha,
    }
