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
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

import duckdb
import httpx

from .store import connect, get_root

_MAX_DOWNLOAD_BYTES = 1_500_000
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
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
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
        # DNS may fail offline cleanly; let HTTP client surface availability error instead of crashing
        pass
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


def extract_pdf_pages_pure_python(pdf_bytes: bytes) -> list[dict[str, Any]]:
    """Extract readable text snippets per page from simple/FlateDecode PDFs using stdlib zlib (untrusted input)."""
    raw_latin = pdf_bytes.decode("latin1", errors="ignore")
    pages: list[dict[str, Any]] = []
    # Match compressed or uncompressed stream bodies
    for idx, m in enumerate(re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, flags=re.S), start=1):
        chunk = m.group(1)
        decoded_txt = ""
        try:
            decomp = zlib.decompress(chunk)
            decoded_txt = decomp.decode("latin1", errors="ignore")
        except zlib.error:
            decoded_txt = chunk.decode("latin1", errors="ignore")
        lit_parts = re.findall(r"\(([^()\\]{2,200})\)\s*Tj|\[(.*?)\]\s*TJ", decoded_txt, flags=re.S)
        extracted: list[str] = []
        for single, arr in lit_parts:
            if single:
                extracted.append(single)
            elif arr:
                extracted.extend(re.findall(r"\(([^()\\]{1,200})\)", arr))
        if not extracted and ("BT" in decoded_txt or "ET" in decoded_txt):
            # Fallback plain ASCII strings inside text blocks
            extracted = re.findall(r"[A-Za-z0-9%,.\-:₹$/]{4,}", decoded_txt)
        joined = " ".join(extracted).strip()
        if joined:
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
    with httpx.Client(timeout=httpx.Timeout(12.0, connect=8.0), follow_redirects=True, headers=hdr) as client:
        if method.upper() == "POST":
            r = client.post(url, json=json_body)
        else:
            r = client.get(url)
        content = r.content[: _MAX_DOWNLOAD_BYTES + 1]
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
        pages = extract_pdf_pages_pure_python(raw_bytes)
        if pages:
            page_ref = f"Page {pages[0]['page']} of {len(pages)}"
            passage = pages[0]["text"]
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
        passage, had_inj2 = sanitize_untrusted_text(body_txt, max_len=1200)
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
    ev_id = f"wev_{raw_sha[:12]}_{uuid.uuid4().hex[:6]}"

    def _save(conn: duckdb.DuckDBPyConnection) -> None:
        nonlocal changed_from
        prev = conn.execute(
            "SELECT raw_sha256 FROM web_evidence_cache WHERE normalized_url = ? ORDER BY retrieved_at DESC LIMIT 1",
            [norm_u],
        ).fetchone()
        if prev and prev[0] and str(prev[0]) != raw_sha:
            changed_from = str(prev[0])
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
            "tavily_configured": bool(os.environ.get("TAVILY_API_KEY")),
            "items": [],
            "errors": ["Empty search query after scrubbing credentials/local identifiers."],
        }

    fetcher = fetch_fn or _default_fetch_url
    tavily_key = (os.environ.get("TAVILY_API_KEY") or "").strip() if use_tavily_if_configured else ""
    candidates: list[dict[str, Any]] = []
    web_leads: list[dict[str, Any]] = []
    errors: list[str] = []
    paths_used: list[str] = []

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

    if tavily_key and not direct_urls:
        try:
            tav_resp = fetcher(
                "https://api.tavily.com/search",
                method="POST",
                json_body={
                    "api_key": tavily_key,
                    "query": clean_q,
                    "search_depth": "basic",
                    "max_results": 4,
                    "include_answer": False,
                },
                headers={"Content-Type": "application/json"},
            )
            if int(tav_resp.get("status_code") or 0) == 200:
                paths_used.insert(0, "tavily_discovery")
                data = json.loads(bytes(tav_resp["content"]).decode("utf-8", errors="ignore"))
                for res in (data.get("results") or [])[:4]:
                    u = str(res.get("url") or "").strip()
                    snip, _ = sanitize_untrusted_text(str(res.get("content") or ""), max_len=360)
                    lead = {
                        "state": "found_on_web",
                        "source_verified": False,
                        "eligible_for_numerical_analysis": False,
                        "title": str(res.get("title") or u),
                        "url": u,
                        "publisher": urlparse(u).hostname or "web",
                        "snippet": snip,
                        "retrieval_path": "tavily_snippet_lead",
                    }
                    web_leads.append(lead)
                    if u and all(c["url"] != u for c in candidates):
                        candidates.append({
                            "url": u,
                            "publisher": lead["publisher"],
                            "title": lead["title"],
                            "retrieval_path": "tavily_then_direct_open",
                            "eligible_hint": False,
                        })
            else:
                errors.append(f"Tavily search returned HTTP {tav_resp.get('status_code')}; fell back to direct official retrieval.")
        except Exception as exc:
            errors.append(f"Tavily discovery failed ({type(exc).__name__}); using direct official archives.")

    # Default official archive if query didn't hit a specific keyword and no direct/Tavily candidate matched
    if not candidates:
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
    for cand in candidates[:4]:
        u = str(cand["url"])
        if fetch_fn is None:
            safe_ok, safe_err = _is_safe_public_url(u)
            if not safe_ok:
                errors.append(f"{u}: {safe_err}")
                continue
        try:
            resp = fetcher(u, method="GET")
            code = int(resp.get("status_code") or 0)
            if code != 200 or not resp.get("content"):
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
            verified_items.append(item)
        except Exception as exc:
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
                "error": f"{type(exc).__name__}: {exc}",
            })

    verified_ok = [x for x in verified_items if x.get("source_verified")]
    status = "ok" if verified_ok else ("partial" if web_leads else "unavailable")
    return {
        "status": status,
        "query": clean_q,
        "path_used": " + ".join(dict.fromkeys(paths_used)) if paths_used else "direct_official_archive",
        "tavily_configured": bool(tavily_key),
        "web_leads": web_leads,
        "items": verified_items,
        "verified_count": len(verified_ok),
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
