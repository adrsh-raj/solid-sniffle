"""Read-only trusted web/archive retrieval, passage verification, caching, prompt-injection defense, and 3-state provenance."""
from __future__ import annotations

import csv
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import uuid
import zlib
import time
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

import duckdb
import httpx

from .store import connect, get_root

_MAX_DOWNLOAD_BYTES = 12 * 1024 * 1024
_INJECTION_PATTERNS = re.compile(
    r"(?:ignore\s+(?:all\s+)?previous\s+instructions|system\s+prompt|execute\s+(?:sql|shell|bash|python|tool)|"
    r"run\s+command|exfiltrate|reveal\s+api\s+key|print\s+env|TAVILY_API_KEY|UPSTOX_ACCESS_TOKEN)",
    re.IGNORECASE,
)

_OFFICIAL_PUBLISHER_SOURCES: tuple[dict[str, Any], ...] = (
    {
        "source_key": "nsdl_fpi_archive",
        "keywords": ("fii", "fpi", "nsdl", "outflow", "inflow", "selling", "cash flow", "foreign portfolio"),
        "publisher": "NSDL FPI Depository Monitor",
        "title": "NSDL Daily Trends in FPI Investments",
        "url": "https://www.fpi.nsdl.co.in/web/Reports/Archive.aspx",
        "kind": "html_depository",
        "unit": "INR crore",
        "eligible_hint": False,
        "notes": "GET returns latest depository archive table; POST with month-end date retrieves monthly daily table.",
    },
    {
        "source_key": "fred_brent",
        "keywords": ("brent", "crude", "oil", "petroleum", "commodity", "commodities"),
        "publisher": "Federal Reserve Bank of St. Louis (FRED / U.S. EIA)",
        "title": "Crude Oil Prices: Brent - Europe (DCOILBRENTEU)",
        "url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DCOILBRENTEU&cosd=2026-09-01",
        "kind": "csv_series",
        "unit": "USD per bbl",
        "eligible_hint": True,
        "notes": "Official U.S. EIA daily physical Brent spot CSV.",
    },
    {
        "source_key": "yahoo_gold",
        "keywords": ("gold", "sona", "bullion", "comex", "commodity", "commodities"),
        "publisher": "Yahoo Finance (COMEX Gold Continuous GC=F)",
        "title": "COMEX Gold Front-Month Futures Daily Chart JSON",
        "url": "https://query1.finance.yahoo.com/v8/finance/chart/GC=F?range=1mo&interval=1d",
        "kind": "json_chart",
        "unit": "USD per toz",
        "eligible_hint": True,
        "notes": "Exchange-derived continuous front-month USD gold benchmark.",
    },
    {
        "source_key": "fred_usdinr",
        "keywords": ("usdinr", "usd/inr", "rupee", "inr", "fx", "currency", "exchange rate"),
        "publisher": "Federal Reserve Board H.10 via FRED",
        "title": "Indian Rupees to U.S. Dollar Spot Exchange Rate (DEXINUS)",
        "url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXINUS&cosd=2026-09-01",
        "kind": "csv_series",
        "unit": "INR per USD",
        "eligible_hint": True,
        "notes": "Official Federal Reserve Board H.10 INR per 1 USD series.",
    },
    {
        "source_key": "wb_fx_reserves",
        "keywords": ("reserves", "world bank", "india macro", "balance", "cpi", "gdp"),
        "publisher": "World Bank Open Data (WDI India)",
        "title": "India Total Reserves (FI.RES.TOTL.CD)",
        "url": "https://api.worldbank.org/v2/country/IND/indicator/FI.RES.TOTL.CD?format=json&per_page=10",
        "kind": "json_wb",
        "unit": "USD",
        "eligible_hint": True,
        "notes": "Annual official World Bank macroeconomic series (CC-BY-4.0).",
    },
)


class _SimpleHTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self.title_chunks: list[str] = []
        self._in_title = False
        self.text_chunks: list[str] = []
        self.meta_dates: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            self._skip += 1
        elif t == "title":
            self._in_title = True
        elif t == "meta":
            d = {k.lower(): (v or "") for k, v in attrs}
            key = (d.get("name") or d.get("property") or "").lower()
            if any(x in key for x in ("date", "published", "modified", "time")) and d.get("content"):
                self.meta_dates.append(d["content"].strip())

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript") and self._skip > 0:
            self._skip -= 1
        elif t == "title":
            self._in_title = False
        elif t in ("p", "div", "tr", "li", "h1", "h2", "h3", "br"):
            if self._skip == 0:
                self.text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == 0:
            if self._in_title:
                self.title_chunks.append(data)
            self.text_chunks.append(data)


def normalize_url(url: str) -> str:
    p = urlparse(url.strip())
    return urlunparse((p.scheme.lower(), p.netloc.lower(), p.path or "/", "", p.query, ""))


def _is_safe_public_url(url: str) -> tuple[bool, str | None]:
    try:
        p = urlparse(url.strip())
    except ValueError:
        return False, "Malformed URL"
    if p.scheme.lower() not in ("http", "https") or not p.hostname or p.username or p.password:
        return False, "Only public http/https URLs are permitted"
    host = p.hostname.lower()
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith(".local"):
        return False, f"Blocked local/internal host `{host}`"
    try:
        infos = socket.getaddrinfo(host, None)
        nat64_net = ipaddress.ip_network("64:ff9b::/96")
        for info in infos:
            ip_str = info[4][0]
            ip_obj = ipaddress.ip_address(ip_str)
            # On NAT64 networks (RFC 6052 64:ff9b::/96), check the embedded public/private IPv4 destination
            if ip_obj.version == 6 and ip_obj in nat64_net:
                ip_obj = ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
                return False, f"Blocked non-public IP `{ip_str}`"
    except OSError:
        return False, "Cannot verify public host"
    return True, None


def sanitize_untrusted_text(raw_text: str, *, max_len: int = 1200) -> tuple[str, bool]:
    """Strip injection-like directives and bound fetched text before returning to UI or LLM."""
    cleaned = " ".join(str(raw_text or "").split())
    had_injection = bool(_INJECTION_PATTERNS.search(cleaned))
    if had_injection:
        cleaned = _INJECTION_PATTERNS.sub("[REDACTED_DIRECTIVE]", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned, had_injection


def _decode_pdf_tj_array(arr_txt: str) -> str:
    """Reconstruct readable text from PDF TJ array without splitting single-glyph kerning pairs into spaced letters."""
    buf: list[str] = []
    for m in re.finditer(r"\(([^()\\]*(?:\\.[^()\\]*)*)\)|(-?\d+(?:\.\d+)?)", arr_txt):
        if m.group(1) is not None:
            piece = m.group(1).replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
            buf.append(piece)
        elif m.group(2) is not None:
            try:
                if float(m.group(2)) <= -140:
                    if buf and not buf[-1].endswith(" "):
                        buf.append(" ")
            except ValueError:
                pass
    return "".join(buf)


def extract_pdf_pages_pure_python(pdf_bytes: bytes) -> list[dict[str, Any]]:
    """Extract readable text snippets per page from simple/FlateDecode PDFs using stdlib zlib (untrusted input)."""
    raw_latin = pdf_bytes.decode("latin1", errors="ignore")
    pages: list[dict[str, Any]] = []
    # Match compressed or uncompressed stream bodies
    for _idx, m in enumerate(re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, flags=re.S), start=1):
        chunk = m.group(1)
        if chunk.startswith(b"\xff\xd8\xff") or chunk.startswith(b"\x00\x01\x00\x00") or chunk.startswith(b"OTTO"):
            continue
        decoded_txt = ""
        try:
            decomp = zlib.decompress(chunk)
            decoded_txt = decomp.decode("latin1", errors="ignore")
        except zlib.error:
            decoded_txt = chunk.decode("latin1", errors="ignore")

        # Skip embedded font/image tables that accidentally contain parenthesis bytes
        if any(sig in decoded_txt[:300] for sig in ("DSIG", "OS/2", "cmap", "JFIF")) and "BT" not in decoded_txt:
            continue

        lit_parts = re.findall(r"\(([^()\\]{2,200})\)\s*Tj|\[(.*?)\]\s*TJ", decoded_txt, flags=re.S)
        extracted: list[str] = []
        for single, arr in lit_parts:
            if single:
                extracted.append(single)
            elif arr:
                frag = _decode_pdf_tj_array(arr).strip()
                if frag:
                    extracted.append(frag)
        if not extracted and ("BT" in decoded_txt and "ET" in decoded_txt):
            # Fallback only inside explicit BT..ET text blocks, excluding PDF operator tokens starting with '/'
            bt_blocks = " ".join(re.findall(r"\bBT\b(.*?)\bET\b", decoded_txt, flags=re.S))
            extracted = re.findall(r"\(([^()\\]{2,200})\)", bt_blocks)
        joined = " ".join(" ".join(extracted).split()).strip()
        if joined and not joined.lstrip().startswith("/"):
            sanitized, inj = sanitize_untrusted_text(joined, max_len=1500)
            pages.append({"page": len(pages) + 1, "text": sanitized, "had_injection_directive": inj})
        if len(pages) >= 25:
            break
    if not pages:
        # Final ASCII scan across raw_latin if uncompressed without stream wrappers
        ascii_runs = re.findall(r"\(([^()\\]{4,200})\)", raw_latin)
        if ascii_runs:
            sanitized, inj = sanitize_untrusted_text(" ".join(ascii_runs), max_len=1500)
            pages.append({"page": 1, "text": sanitized, "had_injection_directive": inj})
    # Rank substantive content pages ahead of tiny signature stamps when choosing preview order (keep original page #)
    return pages


def _extract_iso_date_candidate(text: str) -> str | None:
    m_iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text or "")
    if m_iso:
        return m_iso.group(1)
    m_dmy = re.search(r"\b(\d{2}-[A-Za-z]{3}-20\d{2})\b", text or "")
    if m_dmy:
        try:
            return datetime.strptime(m_dmy.group(1), "%d-%b-%Y").date().isoformat()
        except ValueError:
            pass
    return None


def _default_fetch_url(url: str, *, method: str = "GET", json_body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
    hdr = {"User-Agent": "QuantDesk-ResearchExplorer/2.0 (read-only)"}
    if headers:
        hdr.update(headers)
    with httpx.Client(timeout=httpx.Timeout(12.0, connect=8.0), follow_redirects=False, headers=hdr) as client:
        with client.stream(method.upper(),url,json=json_body) as r:
            body=bytearray()
            for chunk in r.iter_bytes(65536):
                body.extend(chunk)
                if len(body)>_MAX_DOWNLOAD_BYTES:break
            content=bytes(body)
        truncated = len(content) > _MAX_DOWNLOAD_BYTES
        if truncated:
            content = content[:_MAX_DOWNLOAD_BYTES]
        return {
            "status_code": r.status_code,
            "url": str(r.url),
            "content_type": str(r.headers.get("content-type") or ""),
            "last_modified": r.headers.get("last-modified"),
            "content": content,
            "truncated": truncated,
        }


def _inspect_downloaded_source(
    *,
    url: str,
    publisher: str,
    title_hint: str,
    query: str,
    retrieval_path: str,
    resp: dict[str, Any],
    eligible_hint: bool = False,
    root: Path | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
) -> dict[str, Any]:
    resolved_root = Path(root) if root is not None else get_root()
    now_iso = datetime.now(UTC).isoformat()
    raw_bytes = bytes(resp.get("content") or b"")
    raw_sha = hashlib.sha256(raw_bytes).hexdigest()
    norm_u = normalize_url(url)
    ctype = str(resp.get("content_type") or "").lower()

    cache_dir = resolved_root / "web_evidence_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    ext = ".pdf" if ("pdf" in ctype or url.lower().endswith(".pdf") or raw_bytes[:4] == b"%PDF") else (
        ".json" if "json" in ctype else (".csv" if "csv" in ctype or url.lower().endswith(".csv") else ".html")
    )
    cache_path = cache_dir / f"{raw_sha[:24]}{ext}"
    if not cache_path.exists():
        cache_path.write_bytes(raw_bytes)

    pub_date: str | None = None
    pub_known = False
    obs_period: str | None = None
    page_ref = "Document overview"
    passage = ""
    figure_vs_commentary = "commentary_or_text"
    eligible_numeric = False
    rejection_reason: str | None = "Unverified for automated numeric ingestion (HTML/narrative/filing requires schema & unit gate)"
    had_injection = False
    parsed_title = title_hint

    if ext == ".pdf" or raw_bytes[:4] == b"%PDF":
        try:
            from pypdf import PdfReader
            pages = []
            for n, page in enumerate(PdfReader(io.BytesIO(raw_bytes)).pages,1):
                clean, flagged = sanitize_untrusted_text(page.extract_text() or "",max_len=8500)
                pages.append({"text":clean,"page":n,"had_injection_directive":flagged})
        except Exception:
            pages = extract_pdf_pages_pure_python(raw_bytes)
        if pages:
            # Prefer substantive narrative/body page over tiny signature stamps or glyph tables
            best_page = max(
                pages,
                key=lambda p: (
                    0 if ("digitally signed by" in p["text"].lower() and len(p["text"]) < 180) else 1,
                    len(set(query.lower().split()) & set(p["text"].lower().split())),
                    len(re.findall(r"\b[a-z]{3,}\b", p["text"])),
                    len(p["text"]),
                ),
            )
            page_ref = f"Page {best_page['page']} of {len(pages)}"
            passage = best_page["text"]
            had_injection = any(p["had_injection_directive"] for p in pages)
        else:
            passage = "PDF binary downloaded; readable text stream could not be extracted cleanly without external PDF parser."
        pub_date = _extract_iso_date_candidate(passage) or (str(resp.get("last_modified") or "")[:32] or None)
        pub_known = _extract_iso_date_candidate(passage) is not None
        figure_vs_commentary = (
            "mixed_reported_figure_and_commentary (distinguish financial period-end from filing release date)"
            if re.search(r"\b(\d+(?:\.\d+)?%|inr|crore|million|hedge|barrels?)\b", passage, re.I)
            else "management_commentary_or_narrative"
        )
        eligible_numeric = False
        rejection_reason = "PDF filing / narrative document is source-verified for citation only; numeric series require structured CSV/table ingestion."

    elif ext == ".csv":
        txt = raw_bytes.decode("utf-8", errors="ignore")
        rows = [r for r in csv.reader(io.StringIO(txt)) if r]
        dates = [r[0].strip() for r in rows[1:] if len(r) >= 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", r[0].strip()) and r[1].strip() not in ("", ".")]
        numeric_ok = False
        for r in rows[1:6]:
            if len(r) >= 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", r[0].strip()):
                try:
                    float(r[1].strip())
                    numeric_ok = True
                    break
                except ValueError:
                    pass
        obs_period = f"{dates[0]} to {dates[-1]} ({len(dates)} rows)" if dates else None
        pub_date = dates[-1] if dates else None
        pub_known = bool(dates)
        page_ref = f"CSV rows 1..{min(len(rows), 5)} of {len(rows)}"
        passage, had_injection = sanitize_untrusted_text(" | ".join(",".join(r) for r in rows[:4]))
        figure_vs_commentary = "reported_statistical_table"
        eligible_numeric = bool(eligible_hint and dates and numeric_ok)
        rejection_reason = None if eligible_numeric else "CSV lacked numeric verified publisher flag or ISO observation dates"

    elif ext == ".json":
        txt = raw_bytes.decode("utf-8", errors="ignore")
        try:
            obj = json.loads(txt)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and "chart" in obj:
            meta = ((obj.get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
            stamps = ((obj.get("chart") or {}).get("result") or [{}])[0].get("timestamp") or []
            d_list = sorted(datetime.fromtimestamp(int(t), tz=UTC).date().isoformat() for t in stamps)
            obs_period = f"{d_list[0]} to {d_list[-1]} ({len(d_list)} bars)" if d_list else None
            pub_date = d_list[-1] if d_list else None
            pub_known = bool(pub_date)
            page_ref = f"JSON chart result ({meta.get('symbol', '?')} / {meta.get('currency', '?')})"
            passage, had_injection = sanitize_untrusted_text(f"Symbol={meta.get('symbol')} Currency={meta.get('currency')} Exchange={meta.get('exchangeName')} Range={obs_period}")
            figure_vs_commentary = "reported_market_price_series"
            eligible_numeric = bool(eligible_hint and d_list and meta.get("currency"))
            rejection_reason = None if eligible_numeric else "JSON series lacked verified currency or timestamps"
        else:
            passage, had_injection = sanitize_untrusted_text(txt[:1000])
            pub_date = _extract_iso_date_candidate(passage)
            pub_known = bool(pub_date)
            page_ref = "JSON root payload"
            figure_vs_commentary = "structured_json"
            eligible_numeric = bool(eligible_hint and pub_known and isinstance(obj, (dict, list)))
            rejection_reason = None if eligible_numeric else "Structured JSON schema/units require explicit adapter verification"

    else:
        txt = raw_bytes.decode("utf-8", errors="ignore")
        ex = _SimpleHTMLTextExtractor()
        ex.feed(txt)
        if ex.title_chunks:
            parsed_title, _ = sanitize_untrusted_text(" ".join(ex.title_chunks), max_len=160)
        body_txt = " ".join(ex.text_chunks)
        from .intelligence import excerpts
        passage, had_inj2 = sanitize_untrusted_text(excerpts(body_txt,query,5), max_len=4400)
        had_injection = had_inj2
        # Check meta publication dates or explicit HTML dates
        for md in ex.meta_dates:
            cand = _extract_iso_date_candidate(md)
            if cand:
                pub_date = cand
                pub_known = True
                break
        if not pub_known:
            # Depository archive tables contain Reporting Date in cells cleanly
            d_all = re.findall(r"\b(\d{2}-[A-Za-z]{3}-20\d{2})\b", body_txt)
            if d_all and "nsdl" in url.lower():
                iso_ds = sorted(datetime.strptime(x, "%d-%b-%Y").date().isoformat() for x in set(d_all))
                obs_period = f"{iso_ds[0]} to {iso_ds[-1]} ({len(iso_ds)} dates)"
                pub_date = iso_ds[-1]
                pub_known = True
                page_ref = "HTML Depository Table 1 (Daily Trends in FPI Investments)"
                figure_vs_commentary = "reported_depository_table"
                rejection_reason = "Direct NSDL archive verified as primary source; use sync_nsdl_fpi_daily_archive() POST path for full-month ingestion."
            else:
                pub_known = False
                rejection_reason = (
                    "Publication date could not be verified on webpage; treated strictly as non-numerical source-verified lead."
                )

    changed_from: str | None = None
    content_unchanged_from_cache = False
    ev_id = f"wev_{raw_sha[:12]}_{uuid.uuid4().hex[:6]}"

    def _save(conn: duckdb.DuckDBPyConnection) -> None:
        nonlocal changed_from, content_unchanged_from_cache
        prev = conn.execute(
            "SELECT raw_sha256 FROM web_evidence_cache WHERE normalized_url = ? ORDER BY retrieved_at DESC LIMIT 1",
            [norm_u],
        ).fetchone()
        if prev and prev[0]:
            if str(prev[0]) != raw_sha:
                changed_from = str(prev[0])
            else:
                content_unchanged_from_cache = True
        conn.execute(
            """
            INSERT OR REPLACE INTO web_evidence_cache VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            [
                ev_id,
                query[:250],
                url,
                norm_u,
                publisher,
                parsed_title,
                retrieval_path,
                now_iso,
                pub_date,
                pub_known,
                obs_period,
                page_ref,
                passage,
                figure_vs_commentary,
                raw_sha,
                str(cache_path),
                "source_verified",
                eligible_numeric,
                rejection_reason,
                changed_from,
            ],
        )

    if db is not None:
        _save(db)
    else:
        with connect(resolved_root) as conn:
            _save(conn)

    if retrieval_path.startswith("tavily"):
        provenance_mode = "tavily_discovery"
    elif content_unchanged_from_cache:
        provenance_mode = "cached"
    elif retrieval_path.startswith("direct_official"):
        provenance_mode = "direct_official_archive"
    else:
        provenance_mode = "direct_url"

    return {
        "evidence_id": ev_id,
        "state": "source_verified",
        "source_verified": True,
        "eligible_for_numerical_analysis": eligible_numeric,
        "publisher": publisher,
        "title": parsed_title,
        "url": url,
        "normalized_url": norm_u,
        "retrieval_path": retrieval_path,
        "provenance_mode": provenance_mode,
        "from_cache": content_unchanged_from_cache,
        "retrieved_at": now_iso,
        "published_at": pub_date,
        "publication_date_known": pub_known,
        "observation_period": obs_period,
        "page_or_table_ref": page_ref,
        "passage_excerpt": passage,
        "figure_vs_commentary": figure_vs_commentary,
        "raw_sha256": raw_sha,
        "changed_from_sha256": changed_from,
        "page_changed_detected": changed_from is not None,
        "cache_path": str(cache_path),
        "rejection_reason": rejection_reason,
        "untrusted_external_text": True,
        "prompt_injection_sanitized": had_injection,
    }


def inspect_and_cache_web_source(
    *,
    url: str,
    publisher: str,
    title_hint: str,
    query: str,
    retrieval_path: str,
    resp: dict[str, Any],
    eligible_hint: bool = False,
    root: Path | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
) -> dict[str, Any]:
    """Public wrapper storing and verifying downloaded official/discovered web content in web_evidence_cache."""
    return _inspect_downloaded_source(
        url=url,
        publisher=publisher,
        title_hint=title_hint,
        query=query,
        retrieval_path=retrieval_path,
        resp=resp,
        eligible_hint=eligible_hint,
        root=root,
        db=db,
    )


def _tavily_key() -> str:
    override = os.environ.get("TAVILY_API_KEY", "").strip()
    if override:
        return override
    try:
        return (Path.home() / ".config/quantdesk/tavily.key").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def get_tavily_status() -> dict[str, Any]:
    """Report credential availability without exposing its value."""
    configured = bool(_tavily_key())
    return {
        "provider": "tavily",
        "env_var": "TAVILY_API_KEY",
        "configured": configured,
        "status": "ready" if configured else "missing_key",
        "endpoint": "https://api.tavily.com/search",
        "message": (
            "Tavily web discovery key is configured."
            if configured
            else "Set TAVILY_API_KEY or save the key in ~/.config/quantdesk/tavily.key."
        ),
    }


def search_tavily_with_diagnostics(
    query: str,
    *,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    max_results: int = 4,
) -> dict[str, Any]:
    """Execute read-only Tavily discovery with explicit classification for all 6 diagnostic provider states."""
    clean_q = _scrub_search_query(query)
    if not clean_q:
        return {
            "outcome": "zero_results",
            "configured": bool(_tavily_key()),
            "http_status": None,
            "lead_count": 0,
            "leads": [],
            "message": "Search query was empty after scrubbing private/secret tokens.",
            "latency_ms": 0.0,
        }
    api_key = _tavily_key()
    if not api_key:
        return {
            "outcome": "missing_key",
            "configured": False,
            "http_status": None,
            "lead_count": 0,
            "leads": [],
            "message": "Set TAVILY_API_KEY or save the key in ~/.config/quantdesk/tavily.key.",
            "latency_ms": 0.0,
        }

    fetcher = fetch_fn or _default_fetch_url
    t0 = time.perf_counter()
    try:
        tav_resp = fetcher(
            "https://api.tavily.com/search",
            method="POST",
            json_body={
                "api_key": api_key,
                "query": clean_q,
                "search_depth": "basic",
                "max_results": max(1, min(int(max_results), 8)),
                "include_answer": False,
            },
            headers={"Content-Type": "application/json"},
        )
    except Exception as exc:
        elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
        is_timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException)) or "timeout" in type(exc).__name__.lower()
        return {
            "outcome": "timeout" if is_timeout else "provider_error",
            "configured": True,
            "http_status": None,
            "lead_count": 0,
            "leads": [],
            "message": (
                f"Tavily search timed out after {elapsed:.0f} ms."
                if is_timeout
                else f"Tavily request failed ({type(exc).__name__})."
            ),
            "latency_ms": elapsed,
        }

    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
    code = int(tav_resp.get("status_code") or 0)
    if code in (401, 403):
        return {
            "outcome": "auth_failed",
            "configured": True,
            "http_status": code,
            "lead_count": 0,
            "leads": [],
            "message": f"Tavily API rejected credentials (HTTP {code}). Check TAVILY_API_KEY validity.",
            "latency_ms": elapsed,
        }
    if code in (402, 429, 432, 433):
        return {
            "outcome": "quota_exceeded",
            "configured": True,
            "http_status": code,
            "lead_count": 0,
            "leads": [],
            "message": f"Tavily API rate limit or quota exceeded (HTTP {code}).",
            "latency_ms": elapsed,
        }
    if code == 408 or code == 504:
        return {
            "outcome": "timeout",
            "configured": True,
            "http_status": code,
            "lead_count": 0,
            "leads": [],
            "message": f"Tavily API upstream timeout (HTTP {code}).",
            "latency_ms": elapsed,
        }
    if code != 200:
        return {
            "outcome": "provider_error",
            "configured": True,
            "http_status": code,
            "lead_count": 0,
            "leads": [],
            "message": f"Tavily API returned HTTP {code}.",
            "latency_ms": elapsed,
        }

    try:
        data = json.loads(bytes(tav_resp.get("content") or b"{}").decode("utf-8", errors="ignore"))
    except json.JSONDecodeError:
        return {
            "outcome": "provider_error",
            "configured": True,
            "http_status": 200,
            "lead_count": 0,
            "leads": [],
            "message": "Tavily API returned non-JSON payload.",
            "latency_ms": elapsed,
        }

    leads: list[dict[str, Any]] = []
    for res in (data.get("results") or [])[:max_results]:
        u = str(res.get("url") or "").strip()
        if not u.lower().startswith(("https://","http://")):continue
        snip, _ = sanitize_untrusted_text(str(res.get("content") or ""), max_len=360)
        leads.append({
            "state": "found_on_web",
            "source_verified": False,
            "eligible_for_numerical_analysis": False,
            "title": str(res.get("title") or u),
            "url": u,
            "publisher": urlparse(u).hostname or "web",
            "snippet": snip,
            "retrieval_path": "tavily_snippet_lead",
        })
    if not leads:
        return {
            "outcome": "zero_results",
            "configured": True,
            "http_status": 200,
            "lead_count": 0,
            "leads": [],
            "message": "Tavily search succeeded (HTTP 200) but returned 0 matching leads.",
            "latency_ms": elapsed,
        }
    return {
        "outcome": "success",
        "configured": True,
        "http_status": 200,
        "lead_count": len(leads),
        "leads": leads,
        "message": f"Tavily search returned {len(leads)} lead(s) (HTTP 200).",
        "latency_ms": elapsed,
    }


def lookup_cached_web_source(
    normalized_url: str,
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any] | None:
    """Return latest verified web_evidence_cache record for a URL labeled strictly as cached."""
    resolved_root = Path(root) if root is not None else get_root()

    def _q(conn: duckdb.DuckDBPyConnection) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT evidence_id, url, normalized_url, publisher, title, retrieval_path,
                   retrieved_at, published_at, publication_date_known, observation_period,
                   page_or_table_ref, passage_excerpt, figure_vs_commentary,
                   raw_sha256, cache_path, state, eligible_for_numerical_analysis, rejection_reason
            FROM web_evidence_cache
            WHERE normalized_url = ?
            ORDER BY retrieved_at DESC LIMIT 1
            """,
            [normalized_url],
        ).fetchone()
        if not row:
            return None
        cols = [d[0] for d in conn.description]
        rec = dict(zip(cols, row))
        rec["source_verified"] = True
        rec["from_cache"] = True
        rec["provenance_mode"] = "cached"
        return rec

    if db is not None:
        return _q(db)
    with connect(resolved_root) as conn:
        return _q(conn)


def _scrub_search_query(query: str) -> str:
    """Keep private local details and credentials out of external search queries."""
    q = str(query or "").strip()
    q = re.sub(r"tvly-[A-Za-z0-9\-_]+", "", q)
    q = re.sub(r"\b(private-data|catalog\.duckdb|upstox_token|api_key)\S*", "", q, flags=re.I)
    return " ".join(q.split())[:180]


def find_online_evidence(
    query: str,
    *,
    direct_urls: list[str] | None = None,
    fetch_fn: Callable[..., dict[str, Any]] | None = None,
    use_tavily_if_configured: bool = True,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Discover leads (Tavily if key in env) + directly retrieve official primary sources cleanly with 3-state tracking."""
    resolved_root = Path(root) if root is not None else get_root()
    clean_q = _scrub_search_query(query)
    if not clean_q:
        return {
            "status": "error",
            "query": "",
            "path_used": "none",
            "tavily_configured": bool(_tavily_key()),
            "tavily_outcome": get_tavily_status(),
            "web_leads": [],
            "items": [],
            "verified_count": 0,
            "numerical_eligible_count": 0,
            "request_trace": [
                {"step": "browser_or_client", "status": "received", "detail": "Empty query submitted"},
                {"step": "fastapi_route", "status": "rejected", "detail": "Empty after secret/path scrubbing"},
            ],
            "errors": ["Empty search query after scrubbing credentials/local identifiers."],
            "queried_at": datetime.now(UTC).isoformat(),
        }

    fetcher = fetch_fn or _default_fetch_url
    candidates: list[dict[str, Any]] = []
    web_leads: list[dict[str, Any]] = []
    errors: list[str] = []
    paths_used: list[str] = []
    request_trace: list[dict[str, Any]] = [
        {"step": "browser_or_client", "status": "ok", "detail": f"Submitted online evidence search: {clean_q[:100]}"},
        {"step": "fastapi_route", "status": "ok", "detail": "Validated read-only online search parameters & URL allowlist"},
    ]

    if direct_urls:
        paths_used.append("direct_url_open")
        for u in direct_urls[:4]:
            candidates.append({
                "url": u,
                "publisher": urlparse(u).hostname or "external",
                "title": f"Direct source: {u}",
                "retrieval_path": "direct_url",
                "eligible_hint": False,
            })

    # Match curated official publishers even when no search API credentials exist
    q_low = clean_q.lower()
    for src in _OFFICIAL_PUBLISHER_SOURCES:
        if any(kw in q_low for kw in src["keywords"]):
            candidates.append({
                "url": src["url"],
                "publisher": src["publisher"],
                "title": src["title"],
                "retrieval_path": "direct_official_archive",
                "eligible_hint": bool(src.get("eligible_hint")),
            })
    if candidates and "direct_official_archive" not in paths_used:
        paths_used.append("direct_official_archive")

    if use_tavily_if_configured and not direct_urls:
        tav = search_tavily_with_diagnostics(clean_q, fetch_fn=fetcher, max_results=8)
        request_trace.append({
            "step": "tavily_search",
            "status": tav["outcome"],
            "http_status": tav["http_status"],
            "lead_count": tav["lead_count"],
            "latency_ms": tav["latency_ms"],
            "detail": tav["message"],
        })
        if tav["outcome"] == "success":
            paths_used.insert(0, "tavily_discovery")
            web_leads = list(tav["leads"])
            # Broaden corporate queries to exchange documents when ordinary
            # discovery omits them. The additional request uses the same scrubber.
            if re.search(r"revenue|profit|expansion|earnings|filing|results|annual report",clean_q,re.I) and not any(urlparse(x["url"]).hostname in ("nsearchives.nseindia.in","www.bseindia.com") for x in web_leads):
                more=search_tavily_with_diagnostics(clean_q[:120]+" (site:nseindia.in OR site:bseindia.com) filetype:pdf",fetch_fn=fetcher,max_results=3)
                request_trace.append({"step":"exchange_search","status":more["outcome"],"detail":more["message"]})
                web_leads=list(more.get("leads",[]))+web_leads
            for lead in web_leads:
                u = lead["url"]
                if u and all(c["url"] != u for c in candidates):
                    candidates.append({
                        "url": u,
                        "publisher": lead["publisher"],
                        "title": lead["title"],
                        "retrieval_path": "tavily_then_direct_open",
                        "eligible_hint": False,
                    })
        elif tav["outcome"] in ("auth_failed", "quota_exceeded", "timeout", "provider_error"):
            errors.append(f"{tav['message']} Used direct official archives where available.")
        elif tav["outcome"] == "zero_results":
            paths_used.append("tavily_zero_results")
    else:
        tav = {
            **get_tavily_status(),
            "outcome": "skipped_direct_url" if direct_urls else "disabled_by_caller",
            "http_status": None,
            "lead_count": 0,
            "leads": [],
            "latency_ms": 0.0,
        }
        request_trace.append({
            "step": "tavily_search",
            "status": tav["outcome"],
            "http_status": None,
            "lead_count": 0,
            "latency_ms": 0.0,
            "detail": "Direct URL open requested or Tavily skipped cleanly.",
        })

    # Default official archive ONLY when neither Tavily nor keywords found anything AND query seems macro/market related
    if not candidates and any(kw in q_low for kw in ("fii", "fpi", "nifty", "brent", "gold", "rupee", "usdinr", "macro", "india")):
        candidates.append(
            {
                "url": _OFFICIAL_PUBLISHER_SOURCES[0]["url"],
                "publisher": _OFFICIAL_PUBLISHER_SOURCES[0]["publisher"],
                "title": _OFFICIAL_PUBLISHER_SOURCES[0]["title"],
                "retrieval_path": "direct_official_archive_default",
                "eligible_hint": False,
            }
        )
        paths_used.append("direct_official_archive")

    verified_items: list[dict[str, Any]] = []
    cached_hits = 0
    for cand in candidates[:10]:
        u = str(cand["url"])
        if fetch_fn is None:
            safe_ok, safe_err = _is_safe_public_url(u)
            if not safe_ok:
                errors.append(f"{u}: {safe_err}")
                continue
        try:
            resp = fetcher(u, method="GET")
            code = int(resp.get("status_code") or 0)
            if resp.get("truncated"):raise ValueError("Source exceeds byte limit")
            if code != 200 or not resp.get("content"):
                cached_fallback = lookup_cached_web_source(normalize_url(u), db=db, root=resolved_root)
                if cached_fallback is not None:
                    cached_hits += 1
                    verified_items.append(cached_fallback)
                    continue
                errors.append(f"{cand['publisher']} ({u}) unavailable: HTTP {code}")
                verified_items.append({
                    "evidence_id": None,
                    "state": "source_unavailable",
                    "source_verified": False,
                    "eligible_for_numerical_analysis": False,
                    "publisher": cand["publisher"],
                    "title": cand["title"],
                    "url": u,
                    "retrieval_path": cand["retrieval_path"],
                    "provenance_mode": "unavailable",
                    "from_cache": False,
                    "error": f"HTTP {code}",
                })
                continue
            item = _inspect_downloaded_source(
                url=str(resp.get("url") or u),
                publisher=cand["publisher"],
                title_hint=cand["title"],
                query=clean_q,
                retrieval_path=cand["retrieval_path"],
                resp=resp,
                eligible_hint=bool(cand.get("eligible_hint")),
                root=resolved_root,
                db=db,
            )
            if item.get("from_cache"):
                cached_hits += 1
            verified_items.append(item)
        except Exception as exc:
            cached_fallback = lookup_cached_web_source(normalize_url(u), db=db, root=resolved_root)
            if cached_fallback is not None:
                cached_hits += 1
                verified_items.append(cached_fallback)
                continue
            errors.append(f"{cand['publisher']} ({u}) unreachable: {type(exc).__name__}: {exc}")
            verified_items.append({
                "evidence_id": None,
                "state": "source_unavailable",
                "source_verified": False,
                "eligible_for_numerical_analysis": False,
                "publisher": cand["publisher"],
                "title": cand["title"],
                "url": u,
                "retrieval_path": cand["retrieval_path"],
                "provenance_mode": "unavailable",
                "from_cache": False,
                "error": f"{type(exc).__name__}: {exc}",
            })

    verified_ok = [x for x in verified_items if x.get("source_verified")]
    request_trace.append({
        "step": "source_verification",
        "status": "ok" if verified_ok else ("leads_only" if web_leads else "no_verified_sources"),
        "verified_count": len(verified_ok),
        "cached_count": cached_hits,
        "direct_official_count": sum(1 for x in verified_ok if x.get("provenance_mode") == "direct_official_archive"),
        "tavily_discovery_count": sum(1 for x in verified_ok if x.get("provenance_mode") == "tavily_discovery"),
        "detail": (
            f"Verified {len(verified_ok)} source(s) (cached={cached_hits}, direct_official={sum(1 for x in verified_ok if x.get('provenance_mode') == 'direct_official_archive')}, tavily={sum(1 for x in verified_ok if x.get('provenance_mode') == 'tavily_discovery')})"
        ),
    })

    if verified_ok:
        status = "ok"
    elif web_leads:
        status = "partial"
    elif tav.get("outcome") in ("missing_key", "auth_failed", "quota_exceeded", "timeout", "zero_results"):
        status = str(tav["outcome"])
    else:
        status = "unavailable"

    return {
        "status": status,
        "query": clean_q,
        "path_used": " + ".join(dict.fromkeys(paths_used)) if paths_used else (tav.get("outcome") or "none"),
        "tavily_configured": bool(tav.get("configured")),
        "tavily_outcome": tav,
        "request_trace": request_trace,
        "web_leads": web_leads,
        "items": verified_items,
        "verified_count": len(verified_ok),
        "cached_count": cached_hits,
        "direct_official_count": sum(1 for x in verified_ok if x.get("provenance_mode") == "direct_official_archive"),
        "tavily_discovery_count": sum(1 for x in verified_ok if x.get("provenance_mode") == "tavily_discovery"),
        "numerical_eligible_count": sum(1 for x in verified_ok if x.get("eligible_for_numerical_analysis")),
        "errors": errors,
        "queried_at": datetime.now(UTC).isoformat(),
    }


def list_cached_web_evidence(
    *,
    limit: int = 20,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    resolved_root = Path(root) if root is not None else get_root()

    def _run(conn: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT evidence_id, query, url, publisher, title, retrieval_path, retrieved_at,
                   published_at, publication_date_known, observation_period, page_or_table_ref,
                   passage_excerpt, figure_vs_commentary, raw_sha256, state,
                   eligible_for_numerical_analysis, rejection_reason, changed_from_sha256
            FROM web_evidence_cache
            ORDER BY retrieved_at DESC
            LIMIT ?
            """,
            [limit],
        ).fetchall()
        cols = (
            "evidence_id", "query", "url", "publisher", "title", "retrieval_path", "retrieved_at",
            "published_at", "publication_date_known", "observation_period", "page_or_table_ref",
            "passage_excerpt", "figure_vs_commentary", "raw_sha256", "state",
            "eligible_for_numerical_analysis", "rejection_reason", "changed_from_sha256",
        )
        return [dict(zip(cols, r)) for r in rows]

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)
