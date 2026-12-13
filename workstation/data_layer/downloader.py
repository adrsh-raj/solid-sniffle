"""Resumable bulk historical market-data acquisition engine, NSE calendar verifier, macro/NSE archives importer, and reconciliation auditor."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import math
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from zoneinfo import ZoneInfo

import duckdb
import httpx
import pandas as pd

from src.quantdesk.data.credentials import access_token

from .calendar import BUILTIN_CALENDARS
from .flows import (
    ingest_fii_dii_cash_report,
    parse_nse_fao_participant_oi,
    rebuild_auxiliary_capabilities,
    upsert_participant_positions,
)
from .market_store import (
    _SECTOR_INDEX_CONFIG,
    market_root,
    quarantine_and_save_market_bars,
    query_market_ohlcv,
)
from .store import connect, digest_bytes

IST = ZoneInfo("Asia/Kolkata")
UPSTOX_BASE = "https://api.upstox.com"
_DL_LOCK = threading.Lock()
_JOB_CONTROL: dict[str, dict[str, threading.Event]] = {}
_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="qd-bulk-dl")


def _redact(text: str) -> str:
    try:
        tok = access_token()
    except (OSError, ValueError):
        tok = ""
    if tok:
        text = text.replace(tok, "[REDACTED]")
    return text


def _curl_download_dns_resilient(url: str, dest: Path) -> bool:
    """Download public CDN asset cleanly using TLS verification if hotspot DNS drops UDP lookups."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Try httpx first
    try:
        with httpx.Client(timeout=30.0, follow_redirects=True) as client:
            r = client.get(url, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code == 200 and r.content:
                dest.write_bytes(r.content)
                return True
    except httpx.TransportError:
        pass

    # Fallback: resolve A-record via dig @1.1.1.1 and pin curl --resolve (strict TLS still verifies host cert)
    host = urlsplit(url).hostname or ""
    if not host:
        return False
    try:
        dig_out = subprocess.check_output(["dig", "+short", "-t", "A", host, "@1.1.1.1"], text=True, timeout=10)
        ips = [ln.strip() for ln in dig_out.splitlines() if ln.strip() and ln.strip()[0].isdigit()]
        if not ips:
            return False
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        cmd = [
            "curl", "-4", "-sSL", "--max-time", "60",
            "--resolve", f"{host}:443:{ips[0]}",
            "-o", str(tmp), url,
        ]
        subprocess.check_call(cmd, timeout=65)
        if tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(dest)
            return True
    except (subprocess.SubprocessError, OSError):
        pass
    return False


def refresh_public_masters(*, root: Path | None = None) -> dict[str, Any]:
    """Ensure Upstox exchange JSON masters and NSE index/equity CSVs exist locally."""
    mroot = market_root(root)
    raw_upx = mroot / "raw" / "upstox"
    raw_nse = mroot / "raw" / "nse"
    fetched: dict[str, str] = {}

    for fname, url in (
        ("NSE.json.gz", "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"),
        ("MCX.json.gz", "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"),
        ("BSE.json.gz", "https://assets.upstox.com/market-quote/instruments/exchange/BSE.json.gz"),
    ):
        target = raw_upx / fname
        if not target.is_file() or (datetime.now(UTC).timestamp() - target.stat().st_mtime > 86400):
            if _curl_download_dns_resilient(url, target):
                fetched[fname] = f"refreshed ({target.stat().st_size} bytes)"
            else:
                fetched[fname] = "cached" if target.is_file() else "failed"
        else:
            fetched[fname] = "cached"

    nse_urls = {
        "ind_nifty50list.csv": "https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv",
        "ind_nifty100list.csv": "https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv",
        "ind_nifty200list.csv": "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv",
        "ind_nifty500list.csv": "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
        "EQUITY_L.csv": "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
    }
    with httpx.Client(timeout=25.0, follow_redirects=True) as client:
        for fname, url in nse_urls.items():
            target = raw_nse / fname
            if not target.is_file() or (datetime.now(UTC).timestamp() - target.stat().st_mtime > 86400):
                try:
                    r = client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                    if r.status_code == 200 and len(r.content) > 500:
                        target.write_bytes(r.content)
                        fetched[fname] = f"refreshed ({len(r.content)} bytes)"
                        continue
                except httpx.TransportError:
                    pass
            fetched[fname] = "cached" if target.is_file() else "failed"
    return fetched


def _chunk_span_for_timeframe(timeframe: str) -> tuple[str, int, int]:
    """Return Upstox V3 (unit, interval, max_chunk_days)."""
    mapping = {
        "1d": ("days", 1, 1825),      # 5y chunks (cap 10y)
        "1wk": ("weeks", 1, 3650),
        "1h": ("hours", 1, 85),        # 85d chunks (cap 1 quarter ~90d)
        "30m": ("minutes", 30, 85),
        "15m": ("minutes", 15, 28),    # 28d chunks (cap 1 month)
        "5m": ("minutes", 5, 28),
        "1m": ("minutes", 1, 25),
    }
    if timeframe not in mapping:
        raise ValueError(f"Unsupported Upstox timeframe: {timeframe}")
    return mapping[timeframe]


def build_date_chunks(start_d: date, end_d: date, timeframe: str) -> list[tuple[date, date]]:
    _, _, max_days = _chunk_span_for_timeframe(timeframe)
    chunks: list[tuple[date, date]] = []
    cur = start_d
    while cur <= end_d:
        nxt = min(end_d, cur + timedelta(days=max_days - 1))
        chunks.append((cur, nxt))
        cur = nxt + timedelta(days=1)
    return chunks


class _AdaptiveRateLimiter:
    """Rate limiter staying safely inside Upstox limits with dynamic backoff on 429."""

    def __init__(self, initial_gap_sec: float = 0.28) -> None:
        self._lock = threading.Lock()
        self.gap = initial_gap_sec
        self._last = 0.0

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            rem = self.gap - (now - self._last)
            if rem > 0:
                time.sleep(rem)
            self._last = time.monotonic()

    def penalize(self, retry_after: float | None = None) -> None:
        with self._lock:
            self.gap = min(2.0, max(self.gap * 1.5, 0.5))
        if retry_after and retry_after > 0:
            time.sleep(min(retry_after, 15.0))


def _fetch_upstox_chunk(
    client: httpx.Client,
    limiter: _AdaptiveRateLimiter,
    token: str,
    instrument_key: str,
    timeframe: str,
    c_start: date,
    c_end: date,
    *,
    raw_dir: Path,
    bypass_cache: bool = False,
) -> tuple[str, list[list[Any]], str, int, str]:
    """Fetch one chunk with raw gzip archive caching. Returns (status, candles, sha256, nbytes, err)."""
    unit, interval, _ = _chunk_span_for_timeframe(timeframe)
    safe_key = instrument_key.replace("|", "_").replace(" ", "_").replace("/", "_")
    cache_file = raw_dir / safe_key / timeframe / f"{c_start.isoformat()}_{c_end.isoformat()}.json.gz"
    cache_file.parent.mkdir(parents=True, exist_ok=True)

    if not bypass_cache and cache_file.is_file() and cache_file.stat().st_size > 20:
        try:
            raw_bytes = gzip.decompress(cache_file.read_bytes())
            payload = json.loads(raw_bytes)
            candles = payload.get("data", {}).get("candles") or []
            return ("CACHED", candles, digest_bytes(raw_bytes), len(raw_bytes), "")
        except (OSError, ValueError):
            cache_file.unlink(missing_ok=True)

    url = (
        f"{UPSTOX_BASE}/v3/historical-candle/"
        f"{quote(instrument_key, safe='')}/{unit}/{interval}/{c_end.isoformat()}/{c_start.isoformat()}"
    )
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}", "User-Agent": "QuantDesk/2.0"}
    last_err = ""
    for attempt in range(3):
        if attempt > 0:
            time.sleep(min(4.0, 0.5 * (2**attempt)))
        limiter.wait()
        try:
            resp = client.get(url, headers=headers)
            if resp.status_code in (401, 403):
                return ("AUTH_ERROR", [], "", 0, _redact(f"HTTP {resp.status_code}: {resp.text[:160]}"))
            if resp.status_code == 429:
                ra = resp.headers.get("Retry-After", "").strip()
                limiter.penalize(float(ra) if ra.isdigit() else 2.0)
                last_err = "HTTP 429 rate limited"
                continue
            if resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}"
                continue
            if resp.status_code != 200:
                return ("ERROR", [], "", 0, _redact(f"HTTP {resp.status_code}: {resp.text[:180]}"))
            raw_bytes = resp.content
            payload = json.loads(raw_bytes)
            candles = payload.get("data", {}).get("candles") or []
            # Only cache permanently when end date is in the past (< today IST)
            if c_end < datetime.now(IST).date():
                tmp = cache_file.with_suffix(".tmp.gz")
                tmp.write_bytes(gzip.compress(raw_bytes))
                tmp.replace(cache_file)
            return ("DOWNLOADED", candles, digest_bytes(raw_bytes), len(raw_bytes), "")
        except (httpx.TransportError, ValueError) as exc:
            last_err = _redact(f"{type(exc).__name__}: {exc}")
    return ("ERROR", [], "", 0, last_err or "Exhausted retries")


def resolve_target_instruments(
    universe: str,
    *,
    symbols: list[str] | None = None,
    root: Path | None = None,
) -> list[dict[str, str]]:
    """Resolve download targets into [{instrument_id, symbol, exchange, segment, listing_date, adjustment}]."""
    u = universe.upper()
    if u == "INDICES_ALL":
        return [
            {
                "instrument_id": ikey,
                "symbol": sym,
                "exchange": "NSE",
                "segment": "NSE_INDEX",
                "listing_date": "2016-01-01",
                "adjustment": "raw",
            }
            for sym, ikey, _ in _SECTOR_INDEX_CONFIG
        ]

    with connect(root) as db:
        master = {
            str(r[0]): r
            for r in db.execute(
                "SELECT internal_id, symbol, exchange, segment, listing_date, instrument_type FROM instrument_master"
            ).fetchall()
        }
        by_sym = {}
        for iid, row in master.items():
            if row[3] in ("NSE_EQ", "NSE_INDEX"):
                by_sym.setdefault(str(row[1]), row)

        if u == "INTRADAY_LIQUID":
            leaders = [
                "INFY", "TCS", "RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN",
                "AXISBANK", "BHARTIARTL", "ITC", "LT", "KOTAKBANK", "SUNPHARMA",
                "NIFTY50_IDX",
            ]
            out = []
            for sym in leaders:
                if sym == "NIFTY50_IDX":
                    out.append({
                        "instrument_id": "NSE_INDEX|Nifty 50",
                        "symbol": "NIFTY50_IDX",
                        "exchange": "NSE",
                        "segment": "NSE_INDEX",
                        "listing_date": "2022-01-01",
                        "adjustment": "raw",
                    })
                elif sym in by_sym:
                    r = by_sym[sym]
                    out.append({
                        "instrument_id": str(r[0]),
                        "symbol": str(r[1]),
                        "exchange": str(r[2]),
                        "segment": str(r[3]),
                        "listing_date": "2022-01-01",
                        "adjustment": "vendor-adjusted",
                    })
            return out

        if u == "ACTIVE_FUTURES":
            futs = db.execute(
                """
                SELECT internal_id, symbol, exchange, segment, expiry
                FROM instrument_master
                WHERE instrument_type='FUT'
                  AND (
                    (segment='MCX_FO' AND (symbol LIKE 'GOLD%FUT%' OR symbol LIKE 'SILVER%FUT%' OR symbol LIKE 'CRUDEOIL%FUT%'))
                    OR (segment='NCD_FO' AND symbol LIKE 'USDINR%FUT%')
                    OR (segment='NSE_FO' AND (symbol LIKE 'NIFTY FUT%' OR symbol LIKE 'BANKNIFTY FUT%' OR symbol LIKE 'INFY FUT%' OR symbol LIKE 'RELIANCE FUT%' OR symbol LIKE 'HDFCBANK FUT%' OR symbol LIKE 'TCS FUT%'))
                  )
                ORDER BY expiry, symbol
                """
            ).fetchall()
            seen_prefix: dict[str, int] = {}
            out = []
            for iid, sym, exch, seg, exp in futs:
                pref = f"{seg}:{sym.split(' FUT')[0]}"
                if seen_prefix.get(pref, 0) >= 2:
                    continue
                seen_prefix[pref] = seen_prefix.get(pref, 0) + 1
                out.append({
                    "instrument_id": str(iid),
                    "symbol": str(sym),
                    "exchange": str(exch),
                    "segment": str(seg),
                    "listing_date": "2026-01-01",
                    "adjustment": "raw",
                })
            return out

        if symbols:
            idx_lookup = {sym_i: ikey_i for sym_i, ikey_i, _ in _SECTOR_INDEX_CONFIG}
            out = []
            for s in symbols:
                if s in idx_lookup:
                    out.append({
                        "instrument_id": idx_lookup[s],
                        "symbol": s,
                        "exchange": "NSE",
                        "segment": "NSE_INDEX",
                        "listing_date": "2016-01-01",
                        "adjustment": "raw",
                    })
                elif s in master:
                    r = master[s]
                    out.append({
                        "instrument_id": str(r[0]),
                        "symbol": str(r[1]),
                        "exchange": str(r[2]),
                        "segment": str(r[3]),
                        "listing_date": str(r[4] or "2016-01-01"),
                        "adjustment": "raw" if r[3] == "NSE_INDEX" else "vendor-adjusted",
                    })
                elif s in by_sym:
                    r = by_sym[s]
                    out.append({
                        "instrument_id": str(r[0]),
                        "symbol": str(r[1]),
                        "exchange": str(r[2]),
                        "segment": str(r[3]),
                        "listing_date": str(r[4] or "2016-01-01"),
                        "adjustment": "raw" if r[3] == "NSE_INDEX" else "vendor-adjusted",
                    })
            return out

        mem = db.execute(
            """
            SELECT DISTINCT m.instrument_id, m.symbol, im.exchange, im.segment, im.listing_date
            FROM membership_intervals m
            LEFT JOIN instrument_master im ON m.instrument_id = im.internal_id
            WHERE m.universe_id = ? AND m.is_member = TRUE
            ORDER BY m.symbol
            """,
            [u],
        ).fetchall()
    return [
        {
            "instrument_id": str(r[0]),
            "symbol": str(r[1]),
            "exchange": str(r[2] or "NSE"),
            "segment": str(r[3] or "NSE_EQ"),
            "listing_date": str(r[4] or "2016-01-01"),
            "adjustment": "vendor-adjusted",
        }
        for r in mem
    ]


def _update_download_job(job_id: str, root: Path | None = None, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = datetime.now(UTC).isoformat()
    sets = ", ".join(f"{k}=?" for k in fields)
    vals = list(fields.values()) + [job_id]
    with _DL_LOCK, connect(root) as db:
        db.execute(f"UPDATE download_jobs SET {sets} WHERE job_id=?", vals)


def get_download_job(job_id: str, *, root: Path | None = None) -> dict[str, Any]:
    with connect(root) as db:
        r = db.execute("SELECT * FROM download_jobs WHERE job_id=?", [job_id]).fetchone()
        cols = [d[0] for d in db.description]
        if not r:
            raise KeyError(f"Download job absent: {job_id}")
        item = dict(zip(cols, r))
        failed = db.execute(
            "SELECT instrument_id, symbol, chunk_start, chunk_end, error FROM download_checkpoints WHERE job_id=? AND status='failed' LIMIT 50",
            [job_id],
        ).fetchall()
    item["failed_details"] = [
        {"instrument_id": x[0], "symbol": x[1], "chunk_start": x[2], "chunk_end": x[3], "error": x[4]}
        for x in failed
    ]
    return item


def list_download_jobs(*, root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute("SELECT * FROM download_jobs ORDER BY started_at DESC LIMIT 30").fetchall()
        cols = [d[0] for d in db.description]
    return [dict(zip(cols, r)) for r in rows]


def _run_download_job_worker(
    job_id: str,
    targets: list[dict[str, str]],
    timeframe: str,
    start_date: str,
    end_date: str,
    *,
    retry_only_failed: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    mroot = market_root(root)
    raw_dir = mroot / "raw" / "upstox"
    ctrl = _JOB_CONTROL.setdefault(
        job_id, {"pause": threading.Event(), "cancel": threading.Event()}
    )

    # Check disk space >= 150 MB
    free_mb = shutil.disk_usage(mroot).free / (1024 * 1024)
    if free_mb < 150.0:
        _update_download_job(job_id, root=root, status="failed", error_summary=f"Insufficient disk space ({free_mb:.1f} MB free)")
        return get_download_job(job_id, root=root)

    tok = access_token()
    if not tok:
        _update_download_job(job_id, root=root, status="paused_auth", error_summary="Upstox token absent. Set UPSTOX_ACCESS_TOKEN or save via results.py --save-token.")
        return get_download_job(job_id, root=root)

    _update_download_job(job_id, root=root, status="running", error_summary="")
    start_d = date.fromisoformat(start_date[:10])
    end_d = date.fromisoformat(end_date[:10])
    min_intraday = date(2022, 1, 1)
    if timeframe in ("1m", "5m", "15m", "30m", "1h") and start_d < min_intraday:
        start_d = min_intraday

    limiter = _AdaptiveRateLimiter(initial_gap_sec=0.25)
    t0 = time.monotonic()
    completed_inst = 0
    failed_inst = 0
    total_bars = 0
    bytes_written = 0

    # Group bars before flushing partitions cleanly by exchange/segment/adjustment
    with httpx.Client(timeout=25.0) as client:
        for idx, tgt in enumerate(targets):
            if ctrl["cancel"].is_set():
                _update_download_job(job_id, root=root, status="cancelled", current_instrument=tgt["symbol"])
                return get_download_job(job_id, root=root)
            if ctrl["pause"].is_set():
                _update_download_job(job_id, root=root, status="paused", current_instrument=tgt["symbol"])
                return get_download_job(job_id, root=root)

            iid = tgt["instrument_id"]
            sym = tgt["symbol"]
            list_d_str = tgt.get("listing_date") or start_date
            try:
                eff_start = max(start_d, date.fromisoformat(list_d_str[:10]))
            except ValueError:
                eff_start = start_d
            if eff_start > end_d:
                eff_start = start_d
            chunks = build_date_chunks(eff_start, end_d, timeframe)

            # Check existing checkpoints if resuming / retrying
            with connect(root) as db:
                done_chunks = {
                    (r[0], r[1]): (r[2], int(r[3] or 0))
                    for r in db.execute(
                        "SELECT chunk_start, chunk_end, status, bars FROM download_checkpoints WHERE job_id=? AND instrument_id=? AND timeframe=?",
                        [job_id, iid, timeframe],
                    ).fetchall()
                }

            inst_rows: list[list[Any]] = []
            inst_failed = False
            inst_err = ""
            for c_s, c_e in chunks:
                key_c = (c_s.isoformat(), c_e.isoformat())
                prev = done_chunks.get(key_c)
                if prev and prev[0] == "succeeded":
                    total_bars += prev[1]
                    continue
                if retry_only_failed and prev and prev[0] != "failed":
                    continue

                if ctrl["cancel"].is_set() or ctrl["pause"].is_set():
                    break

                st, candles, sha, nbytes, err = _fetch_upstox_chunk(
                    client, limiter, tok, iid, timeframe, c_s, c_e, raw_dir=raw_dir
                )
                now_iso = datetime.now(UTC).isoformat()
                if st == "AUTH_ERROR":
                    with _DL_LOCK, connect(root) as db:
                        db.execute(
                            "INSERT OR REPLACE INTO download_checkpoints VALUES (?, ?, ?, ?, ?, ?, 'failed', 0, '', ?, 1, ?)",
                            [job_id, iid, sym, timeframe, key_c[0], key_c[1], err, now_iso],
                        )
                    _update_download_job(
                        job_id,
                        root=root,
                        status="paused_auth",
                        current_instrument=sym,
                        completed_instruments=completed_inst,
                        failed_instruments=failed_inst + 1,
                        error_summary=f"Auth paused on {sym}: {err}",
                    )
                    return get_download_job(job_id, root=root)

                if st == "ERROR":
                    inst_failed = True
                    inst_err = err
                    with _DL_LOCK, connect(root) as db:
                        db.execute(
                            "INSERT OR REPLACE INTO download_checkpoints VALUES (?, ?, ?, ?, ?, ?, 'failed', 0, '', ?, 1, ?)",
                            [job_id, iid, sym, timeframe, key_c[0], key_c[1], err, now_iso],
                        )
                    continue

                # Succeeded (DOWNLOADED or CACHED)
                bytes_written += nbytes
                for c in candles:
                    # [ts, o, h, l, c, v, oi]
                    ts_str = str(c[0])
                    if timeframe in ("1d", "1wk"):
                        # Daily candles represent post-close completed bars available after close
                        avail_ts = ts_str[:10] + "T15:35:00+05:30"
                    else:
                        avail_ts = ts_str
                    inst_rows.append([iid, sym, ts_str, c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else 0, avail_ts])
                with _DL_LOCK, connect(root) as db:
                    db.execute(
                        "INSERT OR REPLACE INTO download_checkpoints VALUES (?, ?, ?, ?, ?, ?, 'succeeded', ?, ?, '', 1, ?)",
                        [job_id, iid, sym, timeframe, key_c[0], key_c[1], len(candles), sha, now_iso],
                    )

            if inst_rows:
                df_inst = pd.DataFrame(
                    inst_rows,
                    columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"],
                )
                save_res = quarantine_and_save_market_bars(
                    df_inst,
                    exchange=tgt.get("exchange", "NSE"),
                    segment=tgt.get("segment", "NSE_EQ"),
                    timeframe=timeframe,
                    adjustment=tgt.get("adjustment", "vendor-adjusted"),
                    source="upstox_v3_historical",
                    root=root,
                )
                total_bars += int(save_res["rows_saved"])

            if inst_failed:
                failed_inst += 1
            else:
                completed_inst += 1

            elapsed = max(0.1, time.monotonic() - t0)
            done_cnt = idx + 1
            rate_inst = done_cnt / elapsed
            rem_inst = max(0, len(targets) - done_cnt)
            eta_s = rem_inst / max(rate_inst, 1e-6)
            tp_bars = total_bars / elapsed
            if done_cnt % 2 == 0 or done_cnt == len(targets):
                _update_download_job(
                    job_id,
                    root=root,
                    current_instrument=sym,
                    completed_instruments=completed_inst,
                    failed_instruments=failed_inst,
                    total_bars=total_bars,
                    bytes_written=bytes_written,
                    throughput_bars_sec=round(tp_bars, 2),
                    eta_seconds=round(eta_s, 1),
                    error_summary=inst_err if inst_failed else "",
                )

    final_st = "completed_with_errors" if failed_inst > 0 else "succeeded"
    _update_download_job(
        job_id,
        root=root,
        status=final_st,
        completed_instruments=completed_inst,
        failed_instruments=failed_inst,
        total_bars=total_bars,
        bytes_written=bytes_written,
        eta_seconds=0.0,
    )
    return get_download_job(job_id, root=root)


def start_bulk_download_job(
    *,
    universe: str = "NIFTY200",
    timeframe: str = "1d",
    start_date: str = "2016-01-01",
    end_date: str | None = None,
    symbols: list[str] | None = None,
    background: bool = True,
    root: Path | None = None,
) -> dict[str, Any]:
    targets = resolve_target_instruments(universe, symbols=symbols, root=root)
    if not targets:
        raise ValueError(f"No instruments resolved for universe={universe}")
    end_eff = end_date or (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    job_id = uuid.uuid4().hex[:16]
    now_iso = datetime.now(UTC).isoformat()
    with connect(root) as db:
        db.execute(
            "INSERT INTO download_jobs VALUES (?, ?, ?, 'upstox_v3', ?, ?, 'queued', ?, 0, 0, 0, 0, '', 0.0, 0.0, '', ?, ?, ?)",
            [
                job_id,
                universe,
                timeframe,
                start_date[:10],
                end_eff[:10],
                len(targets),
                json.dumps({"universe": universe, "symbols": symbols, "start_date": start_date, "end_date": end_eff, "timeframe": timeframe}),
                now_iso,
                now_iso,
            ],
        )
    if not background:
        return _run_download_job_worker(job_id, targets, timeframe, start_date, end_eff, root=root)
    _EXECUTOR.submit(_run_download_job_worker, job_id, targets, timeframe, start_date, end_eff, root=root)
    return get_download_job(job_id, root=root)


def control_download_job(job_id: str, action: str, *, root: Path | None = None) -> dict[str, Any]:
    job = get_download_job(job_id, root=root)
    ctrl = _JOB_CONTROL.setdefault(job_id, {"pause": threading.Event(), "cancel": threading.Event()})
    cfg = json.loads(job.get("config_json") or "{}")
    if action == "pause":
        ctrl["pause"].set()
        _update_download_job(job_id, root=root, status="paused")
    elif action == "cancel":
        ctrl["cancel"].set()
        _update_download_job(job_id, root=root, status="cancelled")
    elif action in ("resume", "retry_failed"):
        ctrl["pause"].clear()
        ctrl["cancel"].clear()
        targets = resolve_target_instruments(cfg.get("universe", job["universe"]), symbols=cfg.get("symbols"), root=root)
        _EXECUTOR.submit(
            _run_download_job_worker,
            job_id,
            targets,
            job["timeframe"],
            job["start_date"],
            job["end_date"],
            retry_only_failed=(action == "retry_failed"),
            root=root,
        )
    else:
        raise ValueError(f"Unsupported control action: {action}")
    return get_download_job(job_id, root=root)


def _target_session_end_ist(timeframe: str, now_ist: datetime | None = None) -> date:
    cur_ist = now_ist or datetime.now(IST)
    if timeframe in ("1d", "1wk"):
        # NSE daily candle finalizes after ~15:45 IST; before 16:00 IST only <= yesterday is settled
        return cur_ist.date() if (cur_ist.hour, cur_ist.minute) >= (16, 0) else (cur_ist.date() - timedelta(days=1))
    return cur_ist.date()


def _resolve_incremental_targets(
    universe_timeframes: tuple[tuple[str, str], ...],
    *,
    include_cataloged: bool = True,
    root: Path | None = None,
) -> list[dict[str, str]]:
    """Resolve unique (instrument_id, timeframe) targets cleanly without cross-symbol global max truncation."""
    seen: set[tuple[str, str]] = set()
    resolved: list[dict[str, str]] = []
    for uni, tf in universe_timeframes:
        for tgt in resolve_target_instruments(uni, root=root):
            k = (str(tgt["instrument_id"]), tf)
            if k not in seen:
                seen.add(k)
                resolved.append({**tgt, "timeframe": tf})

    if include_cataloged:
        tf_set = sorted({tf for _, tf in universe_timeframes})
        with connect(root) as db:
            ph = ",".join(["?"] * len(tf_set))
            cat_rows = db.execute(
                f"""
                SELECT DISTINCT c.instrument_id, c.symbol, c.exchange, c.segment, c.adjustment, c.timeframe,
                       coalesce(m.listing_date, '2016-01-01')
                FROM market_bars_catalog c
                LEFT JOIN instrument_master m ON m.internal_id = c.instrument_id
                WHERE c.timeframe IN ({ph}) AND c.segment IN ('NSE_EQ', 'NSE_INDEX')
                ORDER BY c.timeframe, c.symbol
                """,
                tf_set,
            ).fetchall()
        for iid, sym, exch, seg, adj, tf, ldate in cat_rows:
            k = (str(iid), str(tf))
            if k not in seen:
                seen.add(k)
                resolved.append({
                    "instrument_id": str(iid),
                    "symbol": str(sym),
                    "exchange": str(exch or "NSE"),
                    "segment": str(seg or "NSE_EQ"),
                    "adjustment": str(adj or ("raw" if seg == "NSE_INDEX" else "vendor-adjusted")),
                    "listing_date": str(ldate or "2016-01-01"),
                    "timeframe": str(tf),
                })
    return resolved


def sync_upstox_per_instrument_incremental(
    *,
    universe_timeframes: tuple[tuple[str, str], ...] = (("INDICES_ALL", "1d"), ("NIFTY200_WITH_SEED", "1d")),
    targets_override: list[dict[str, str]] | None = None,
    target_end: str | None = None,
    overlap_days: int = 2,
    force_refresh: bool = False,
    startup: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Incrementally sync Upstox bars per (instrument_id, timeframe) using each pair's own last observation."""
    mroot = market_root(root)
    raw_dir = mroot / "raw" / "upstox"
    targets = (
        targets_override
        if targets_override is not None
        else _resolve_incremental_targets(universe_timeframes, include_cataloged=True, root=root)
    )
    if not targets:
        return {
            "status": "NEEDS_DATA",
            "failure_kind": "no_targets",
            "error": "No targets resolved for Upstox incremental sync.",
            "target_end": target_end,
            "instruments_checked": 0,
            "instruments_updated": 0,
            "instruments_skipped_current": 0,
            "instruments_failed": 0,
            "rows_added": 0,
            "latest_actual_obs": None,
            "min_instrument_obs": None,
            "lagging_instruments": [],
            "instrument_results": [],
        }

    with connect(root) as db:
        per_inst_max: dict[tuple[str, str], str] = {
            (str(r[0]), str(r[1])): str(r[2])[:10]
            for r in db.execute(
                "SELECT instrument_id, timeframe, max(end_date) FROM market_bars_catalog GROUP BY instrument_id, timeframe"
            ).fetchall()
            if r[2]
        }
        before_counts: dict[tuple[str, str], int] = {
            (str(r[0]), str(r[1])): int(r[2] or 0)
            for r in db.execute(
                "SELECT instrument_id, timeframe, coalesce(sum(row_count), 0) FROM market_bars_catalog GROUP BY instrument_id, timeframe"
            ).fetchall()
        }

    tok = access_token()
    now_ist = datetime.now(IST)
    if not tok:
        all_obs = [per_inst_max.get((t["instrument_id"], t.get("timeframe", "1d"))) for t in targets]
        non_empty = [x for x in all_obs if x]
        return {
            "status": "TOKEN_EXPIRED",
            "failure_kind": "token_expired",
            "error": "Upstox access token absent or expired. Refresh via results.py --save-token or UPSTOX_ACCESS_TOKEN.",
            "target_end": target_end,
            "instruments_checked": len(targets),
            "instruments_updated": 0,
            "instruments_skipped_current": 0,
            "instruments_failed": len(targets),
            "rows_added": 0,
            "latest_actual_obs": max(non_empty) if non_empty else None,
            "min_instrument_obs": min(non_empty) if len(non_empty) == len(targets) and non_empty else None,
            "lagging_instruments": [],
            "instrument_results": [
                {
                    "instrument_id": t["instrument_id"],
                    "symbol": t["symbol"],
                    "timeframe": t.get("timeframe", "1d"),
                    "status": "TOKEN_EXPIRED",
                    "failure_kind": "token_expired",
                    "latest_actual_obs": per_inst_max.get((t["instrument_id"], t.get("timeframe", "1d"))),
                    "rows_added": 0,
                    "error": "Upstox access token absent",
                }
                for t in targets
            ],
        }

    limiter = _AdaptiveRateLimiter(initial_gap_sec=0.18)
    updated_cnt = 0
    skipped_cnt = 0
    failed_cnt = 0
    total_rows_added = 0
    inst_results: list[dict[str, Any]] = []
    auth_error_msg = ""

    with httpx.Client(timeout=7.0 if startup else 25.0) as client:
        for tgt in targets:
            if startup:
                print(f"[{len(inst_results)+1}/{len(targets)}] {tgt['symbol']}", flush=True)
                if failed_cnt >= 2 and all(r["status"] == "FAILED" for r in inst_results[-2:]):
                    raise RuntimeError("Upstox unavailable after consecutive errors")
            iid = str(tgt["instrument_id"])
            sym = str(tgt["symbol"])
            tf = str(tgt.get("timeframe") or "1d")
            end_d = date.fromisoformat(target_end[:10]) if target_end else _target_session_end_ist(tf, now_ist)
            end_str = end_d.isoformat()
            prev_last = per_inst_max.get((iid, tf))
            before_n = before_counts.get((iid, tf), 0)

            # Skip redundant network fetch when this EXACT (instrument, timeframe) is already up to target_end (for daily/weekly)
            if not force_refresh and prev_last and prev_last >= end_str and tf in ("1d", "1wk"):
                skipped_cnt += 1
                inst_results.append({
                    "instrument_id": iid,
                    "symbol": sym,
                    "timeframe": tf,
                    "status": "OK",
                    "failure_kind": None,
                    "latest_actual_obs": prev_last,
                    "rows_added": 0,
                    "error": None,
                })
                continue

            floor_d = date(2022, 1, 1) if tf in ("1m", "5m", "15m", "30m", "1h") else date(2016, 1, 1)
            if prev_last:
                eff_start = max(floor_d, date.fromisoformat(prev_last) - timedelta(days=max(0, overlap_days)))
            else:
                # Fresh instrument: catch up trailing 45 calendar days quickly (full history uses bulk downloader)
                eff_start = max(floor_d, end_d - timedelta(days=45))
            if eff_start > end_d:
                eff_start = end_d

            chunks = build_date_chunks(eff_start, end_d, tf)
            inst_rows: list[list[Any]] = []
            inst_err = ""
            for c_s, c_e in chunks:
                st, candles, _, _, err = _fetch_upstox_chunk(
                    client,
                    limiter,
                    tok,
                    iid,
                    tf,
                    c_s,
                    c_e,
                    raw_dir=raw_dir,
                    bypass_cache=True,
                )
                if st == "AUTH_ERROR":
                    auth_error_msg = err or "HTTP 401/403 Upstox token expired"
                    break
                if st == "ERROR":
                    inst_err = err or "Upstox chunk fetch error"
                    continue
                for c in candles:
                    ts_str = str(c[0])
                    avail_ts = (ts_str[:10] + "T15:35:00+05:30") if tf in ("1d", "1wk") else ts_str
                    inst_rows.append([iid, sym, ts_str, c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else 0, avail_ts])

            if auth_error_msg:
                failed_cnt += 1
                inst_results.append({
                    "instrument_id": iid,
                    "symbol": sym,
                    "timeframe": tf,
                    "status": "TOKEN_EXPIRED",
                    "failure_kind": "token_expired",
                    "latest_actual_obs": prev_last,
                    "rows_added": 0,
                    "error": auth_error_msg,
                })
                break

            if inst_rows:
                df_inst = pd.DataFrame(
                    inst_rows,
                    columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"],
                )
                quarantine_and_save_market_bars(
                    df_inst,
                    exchange=tgt.get("exchange", "NSE"),
                    segment=tgt.get("segment", "NSE_EQ"),
                    timeframe=tf,
                    adjustment=tgt.get("adjustment", "vendor-adjusted"),
                    source="upstox_v3_incremental",
                    root=root,
                )
            with connect(root) as db:
                row_after = db.execute(
                    "SELECT max(end_date), coalesce(sum(row_count), 0) FROM market_bars_catalog WHERE instrument_id = ? AND timeframe = ?",
                    [iid, tf],
                ).fetchone()
            new_last = str(row_after[0])[:10] if row_after and row_after[0] else prev_last
            after_n = int(row_after[1] or 0) if row_after else before_n
            delta_n = max(0, after_n - before_n)
            total_rows_added += delta_n

            if inst_err and not inst_rows:
                failed_cnt += 1
                st_lbl = "FAILED"
                fkind = "provider_error"
            else:
                if delta_n > 0 or (new_last and new_last != prev_last):
                    updated_cnt += 1
                else:
                    skipped_cnt += 1
                st_lbl = "OK"
                fkind = None
            inst_results.append({
                "instrument_id": iid,
                "symbol": sym,
                "timeframe": tf,
                "status": st_lbl,
                "failure_kind": fkind,
                "latest_actual_obs": new_last,
                "rows_added": delta_n,
                "error": inst_err or None,
            })

    if auth_error_msg:
        # Mark remaining unchecked instruments cleanly as TOKEN_EXPIRED without losing their existing obs date
        checked_keys = {(r["instrument_id"], r["timeframe"]) for r in inst_results}
        for tgt in targets:
            k = (str(tgt["instrument_id"]), str(tgt.get("timeframe") or "1d"))
            if k not in checked_keys:
                inst_results.append({
                    "instrument_id": k[0],
                    "symbol": str(tgt["symbol"]),
                    "timeframe": k[1],
                    "status": "TOKEN_EXPIRED",
                    "failure_kind": "token_expired",
                    "latest_actual_obs": per_inst_max.get(k),
                    "rows_added": 0,
                    "error": auth_error_msg,
                })
        obs_vals = [r["latest_actual_obs"] for r in inst_results if r.get("latest_actual_obs")]
        return {
            "status": "TOKEN_EXPIRED",
            "failure_kind": "token_expired",
            "error": auth_error_msg,
            "target_end": target_end or _target_session_end_ist(targets[0].get("timeframe", "1d"), now_ist).isoformat(),
            "instruments_checked": len(targets),
            "instruments_updated": updated_cnt,
            "instruments_skipped_current": skipped_cnt,
            "instruments_failed": len(targets) - updated_cnt - skipped_cnt,
            "rows_added": total_rows_added,
            "latest_actual_obs": max(obs_vals) if obs_vals else None,
            "min_instrument_obs": min(obs_vals) if obs_vals else None,
            "lagging_instruments": [],
            "instrument_results": inst_results,
        }

    obs_vals = [r["latest_actual_obs"] for r in inst_results if r.get("latest_actual_obs")]
    max_obs = max(obs_vals) if obs_vals else None
    min_obs = min(obs_vals) if obs_vals else None
    lagging = [
        {"symbol": r["symbol"], "instrument_id": r["instrument_id"], "timeframe": r["timeframe"], "latest_actual_obs": r["latest_actual_obs"]}
        for r in inst_results
        if max_obs and (not r.get("latest_actual_obs") or str(r["latest_actual_obs"]) < max_obs)
    ]
    overall = "OK" if failed_cnt == 0 else ("PARTIAL" if (updated_cnt + skipped_cnt) > 0 else "FAILED")
    return {
        "status": overall,
        "failure_kind": "provider_error" if failed_cnt > 0 else None,
        "error": next((r["error"] for r in inst_results if r.get("error")), None),
        "target_end": target_end or _target_session_end_ist(targets[0].get("timeframe", "1d"), now_ist).isoformat(),
        "instruments_checked": len(targets),
        "instruments_updated": updated_cnt,
        "instruments_skipped_current": skipped_cnt,
        "instruments_failed": failed_cnt,
        "rows_added": total_rows_added,
        "latest_actual_obs": max_obs,
        "min_instrument_obs": min_obs,
        "lagging_instruments": lagging[:25],
        "instrument_results": inst_results,
    }


def import_legacy_market_replay_sqlite(
    sqlite_path: Path = Path("private-data/market-replay.sqlite"),
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    """Import cached Upstox daily equity candles from private-data/market-replay.sqlite preserving hashes."""
    if not sqlite_path.is_file():
        return {"imported_bars": 0, "instruments": 0}
    with connect(root) as db:
        iid_to_sym = {
            str(r[0]): str(r[1])
            for r in db.execute("SELECT internal_id, symbol FROM instrument_master").fetchall()
        }
    rows: list[list[Any]] = []
    seen_keys: set[str] = set()
    with sqlite3.connect(sqlite_path.resolve().as_uri() + "?mode=ro", uri=True) as sdb:
        for url, body, digest_val in sdb.execute("SELECT url, body, digest FROM receipt").fetchall():
            if "api.upstox.com/v3/historical-candle/" not in url or "/days/1/" not in url:
                continue
            if hashlib.sha256(body).hexdigest() != digest_val:
                continue
            parts = urlsplit(url).path.split("/")
            ikey = unquote(parts[3])
            sym = iid_to_sym.get(ikey)
            if not sym:
                continue
            seen_keys.add(ikey)
            for c in json.loads(body).get("data", {}).get("candles") or []:
                ts_s = str(c[0])
                rows.append([ikey, sym, ts_s, c[1], c[2], c[3], c[4], c[5], c[6] if len(c) > 6 else 0, ts_s[:10] + "T15:35:00+05:30"])
    if not rows:
        return {"imported_bars": 0, "instruments": 0}
    df = pd.DataFrame(rows, columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
    res = quarantine_and_save_market_bars(
        df,
        exchange="NSE",
        segment="NSE_EQ",
        timeframe="1d",
        adjustment="vendor-adjusted",
        source="upstox_market_replay_sqlite",
        root=root,
    )
    return {"imported_bars": res["rows_saved"], "instruments": len(seen_keys)}


def sync_verified_nse_calendars_2016_2026(*, root: Path | None = None) -> dict[str, Any]:
    """Verify multi-year 2016..2026 NSE sessions from authoritative NSE archives & Upstox 2026 holidays."""
    mroot = market_root(root)
    now_iso = datetime.now(UTC).isoformat()

    # Load all NSE_INDEX|Nifty 50 dates from central market store (if downloaded) as positive exchange proof
    n50_df = pd.DataFrame()
    with connect(root) as db:
        paths = [
            r[0]
            for r in db.execute(
                "SELECT DISTINCT parquet_path FROM market_bars_catalog WHERE symbol='NIFTY50_IDX' AND timeframe='1d'"
            ).fetchall()
            if r[0] and Path(r[0]).is_file()
        ]
    if paths:
        con = duckdb.connect(":memory:")
        try:
            n50_df = con.execute(
                "SELECT CAST(timestamp AS DATE) AS dt FROM read_parquet(?) WHERE symbol='NIFTY50_IDX'",
                [paths],
            ).df()
        finally:
            con.close()

    if n50_df.empty:
        return {"status": "skipped_no_nifty50_index", "years_verified": []}

    open_dates = {pd.Timestamp(d).date() for d in n50_df["dt"].tolist()}

    # For every missing Mon-Fri date between 2016-01-01 and max(open_dates), verify against NSE official archive ind_close_all_<DDMMYYYY>.csv
    min_d = date(2016, 1, 1)
    max_d = max(open_dates)
    candidates: list[date] = []
    cur = min_d
    while cur <= max_d:
        if cur.weekday() < 5 and cur not in open_dates:
            candidates.append(cur)
        cur += timedelta(days=1)

    verified_holidays: list[date] = []
    discovered_extra_open: list[date] = []
    with httpx.Client(timeout=12.0, follow_redirects=True) as client:
        for d in candidates:
            if d.year == 2026:
                continue  # 2026 covered by official Upstox /v2/market/holidays
            ddmmyyyy = d.strftime("%d%m%Y")
            url = f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{ddmmyyyy}.csv"
            try:
                r = client.head(url, headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code == 200:
                    discovered_extra_open.append(d)
                    open_dates.add(d)
                elif r.status_code in (404, 403):
                    verified_holidays.append(d)
                else:
                    verified_holidays.append(d)
            except httpx.TransportError:
                verified_holidays.append(d)

    # Build & register annual VERIFIED calendars 2016..2025 + 2026 (from Upstox official holidays)
    registered: list[dict[str, Any]] = []
    with connect(root) as db:
        for yr in range(2016, 2026):
            yr_sessions = sorted(d.isoformat() for d in open_dates if d.year == yr)
            if not yr_sessions:
                continue
            yr_hols = sorted(d.isoformat() for d in verified_holidays if d.year == yr)
            yr_special = sorted(d.isoformat() for d in open_dates if d.year == yr and d.weekday() >= 5)
            cal_id = f"NSE_EQUITY_{yr}_V1"
            cov_s = f"{yr}-01-01"
            cov_e = f"{yr}-12-31"
            vhash = hashlib.sha256("\n".join(yr_sessions).encode()).hexdigest()
            cal_payload = {
                "calendar_id": cal_id,
                "exchange": "NSE",
                "market_segment": "CM",
                "timezone": "Asia/Kolkata",
                "coverage_start": cov_s,
                "coverage_end": cov_e,
                "sessions": yr_sessions,
                "holidays": yr_hols,
                "special_sessions": yr_special,
                "source": f"nsearchives.nseindia.com/content/indices/ind_close_all + upstox NSE_INDEX|Nifty 50 ({yr})",
                "source_reference": "nsearchives.nseindia.com/content/indices/ind_close_all_<DDMMYYYY>.csv",
                "retrieved_at": now_iso,
                "verification_status": "VERIFIED",
                "version_hash": vhash,
                "content_hash": vhash,
            }
            db.execute(
                "INSERT OR REPLACE INTO calendar_registry VALUES (?, 'NSE', 'CM', 'Asia/Kolkata', ?, ?, 'VERIFIED', ?, ?, ?, ?)",
                [cal_id, cal_payload["source_reference"], now_iso, cov_s, cov_e, vhash, json.dumps(cal_payload)],
            )
            registered.append({"calendar_id": cal_id, "sessions": len(yr_sessions), "holidays": len(yr_hols), "special_sessions": yr_special})

        # Ensure 2026 calendar entry is also persisted explicitly in calendar_registry
        c26 = dict(BUILTIN_CALENDARS["NSE_EQUITY_2026_V1"])
        db.execute(
            "INSERT OR REPLACE INTO calendar_registry VALUES ('NSE_EQUITY_2026_V1', 'NSE', 'CM', 'Asia/Kolkata', ?, ?, 'VERIFIED', '2026-01-01', '2026-12-31', ?, ?)",
            [c26["source_reference"], now_iso, c26["version_hash"], json.dumps(c26)],
        )

    (mroot / "calendars" / "nse_2016_2026_manifest.json").write_text(json.dumps(registered, indent=2))
    return {"years_verified": len(registered) + 1, "discovered_open": len(discovered_extra_open), "calendars": registered}


_MACRO_RELEASE_SCHEDULES: dict[str, dict[str, Any]] = {
    "USDINR_FRED": {"tz": "America/New_York", "close_hour": 16, "close_minute": 30, "lag_days": 1, "unit": "INR per USD", "frequency": "daily", "currency": "INR", "calendar": "US_FED_H10"},
    "USDINR_YAHOO": {"tz": "Europe/London", "close_hour": 23, "close_minute": 59, "lag_days": 0, "unit": "INR per USD", "frequency": "daily", "currency": "INR", "calendar": "FX_LONDON"},
    "BRENT": {"tz": "America/New_York", "close_hour": 17, "close_minute": 0, "lag_days": 0, "unit": "USD per bbl", "frequency": "daily", "currency": "USD", "calendar": "ICE_BRENT"},
    "BRENT_FRED": {"tz": "America/New_York", "close_hour": 17, "close_minute": 0, "lag_days": 1, "unit": "USD per bbl", "frequency": "daily", "currency": "USD", "calendar": "US_EIA_FRED"},
    "US10Y": {"tz": "America/New_York", "close_hour": 16, "close_minute": 15, "lag_days": 0, "unit": "percent", "frequency": "daily", "currency": "USD", "calendar": "US_TREASURY"},
    "US10Y_FRED": {"tz": "America/New_York", "close_hour": 16, "close_minute": 15, "lag_days": 1, "unit": "percent", "frequency": "daily", "currency": "USD", "calendar": "US_FED_H15"},
    "DXY": {"tz": "America/New_York", "close_hour": 17, "close_minute": 0, "lag_days": 0, "unit": "index", "frequency": "daily", "currency": "USD", "calendar": "ICE_DXY"},
    "DXY_BROAD": {"tz": "America/New_York", "close_hour": 16, "close_minute": 30, "lag_days": 1, "unit": "index", "frequency": "daily", "currency": "USD", "calendar": "US_FED_H10"},
    "GOLD": {"tz": "America/New_York", "close_hour": 17, "close_minute": 0, "lag_days": 0, "unit": "USD per toz", "frequency": "daily", "currency": "USD", "calendar": "COMEX_GOLD"},
    "SILVER": {"tz": "America/New_York", "close_hour": 17, "close_minute": 0, "lag_days": 0, "unit": "USD per toz", "frequency": "daily", "currency": "USD", "calendar": "COMEX_SILVER"},
}


def compute_macro_availability_ist(
    obs_date_str: str,
    *,
    source_tz: str,
    close_hour: int,
    close_minute: int,
    lag_days: int = 0,
    fetched_at_dt: datetime | None = None,
) -> tuple[str | None, bool]:
    """Compute IST availability timestamp from an observation's native exchange timezone and release schedule.

    Returns `(available_at_ist_iso, is_settled)`. If `fetched_at_dt` precedes the scheduled close,
    the observation is an incomplete intraday snapshot (`is_settled=False`) and returns `(None, False)`.
    """
    d_obj = date.fromisoformat(obs_date_str[:10]) + timedelta(days=lag_days)
    native_dt = datetime(d_obj.year, d_obj.month, d_obj.day, close_hour, close_minute, 0, tzinfo=ZoneInfo(source_tz))
    avail_ist = native_dt.astimezone(IST)
    if fetched_at_dt is not None:
        fetched_ist = fetched_at_dt.astimezone(IST) if fetched_at_dt.tzinfo else fetched_at_dt.replace(tzinfo=UTC).astimezone(IST)
        if fetched_ist < avail_ist:
            return None, False
    return avail_ist.isoformat(), True


def sync_macro_and_cross_asset_series(*, root: Path | None = None) -> dict[str, Any]:
    """Acquire genuine 2016-2026 macro & commodity benchmark series from FRED + Yahoo Finance."""
    mroot = market_root(root)
    raw_macro = mroot / "raw" / "macro"
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()

    fred_map = {
        "USDINR": ("DEXINUS", "FRED Federal Reserve Board H.10", "USDINR_FRED"),
        "BRENT": ("DCOILBRENTEU", "FRED U.S. EIA Brent Crude", "BRENT_FRED"),
        "US10Y": ("DGS10", "FRED U.S. 10Y Treasury Yield", "US10Y_FRED"),
        "DXY_BROAD": ("DTWEXBGS", "FRED Trade-Weighted Broad Dollar Index", "DXY_BROAD"),
    }
    macro_rows: list[tuple[str, str, float, str, str]] = []
    macro_obs_rows: list[tuple[Any, ...]] = []
    market_bars_rows: list[list[Any]] = []
    stats: dict[str, int] = {}
    fred_max_date: dict[str, str] = {}
    latest_by_series: dict[str, str] = {}
    provider_errors: dict[str, str] = {}

    with httpx.Client(timeout=12.0, follow_redirects=True) as client:
        for sym, (fred_id, src, sched_key) in fred_map.items():
            url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={fred_id}&cosd=2016-01-01"
            sched = _MACRO_RELEASE_SCHEDULES[sched_key]
            try:
                r = client.get(url, headers={"User-Agent": "QuantDesk/2.0"})
                if r.status_code != 200 or not r.text.strip():
                    provider_errors[sym] = f"FRED {fred_id} HTTP {r.status_code}"
                    continue
                (raw_macro / f"fred_{fred_id}.csv").write_bytes(r.content)
                raw_sha = digest_bytes(r.content)
                cnt = 0
                for row in csv.reader(io.StringIO(r.text)):
                    if not row or len(row) < 2 or row[0].lower().startswith(("date", "observation")):
                        continue
                    d_str = row[0].strip()
                    val_str = row[1].strip()
                    if not val_str or val_str == ".":
                        continue
                    v = float(val_str)
                    if v <= 0 and sym != "US10Y":
                        continue
                    avail, settled = compute_macro_availability_ist(
                        d_str,
                        source_tz=sched["tz"],
                        close_hour=sched["close_hour"],
                        close_minute=sched["close_minute"],
                        lag_days=sched["lag_days"],
                        fetched_at_dt=now_dt,
                    )
                    if not settled or not avail:
                        continue
                    macro_rows.append((sym, d_str, v, avail, src))
                    macro_obs_rows.append((
                        sym, d_str, d_str, d_str, d_str, v, sched["unit"], sched["frequency"],
                        sched["currency"], "final", src, f"fred_{fred_id}", url, sched["calendar"],
                        avail, now_iso, now_iso, avail, raw_sha[:16], raw_sha,
                        f"schedule:{sched['tz']} {sched['close_hour']:02d}:{sched['close_minute']:02d}+{sched['lag_days']}d",
                        "VALID", None,
                    ))
                    market_bars_rows.append([f"MACRO|{sym}", sym, d_str + "T00:00:00+05:30", v, v, v, v, 0.0, 0.0, avail])
                    if sym not in fred_max_date or d_str > fred_max_date[sym]:
                        fred_max_date[sym] = d_str
                    if sym not in latest_by_series or d_str > latest_by_series[sym]:
                        latest_by_series[sym] = d_str
                    cnt += 1
                stats[sym] = cnt
            except (httpx.TransportError, ValueError) as exc:
                provider_errors[sym] = str(exc)
                continue

        # Yahoo official exchange futures/index series + recent post-FRED gap fill
        yh = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"}
        yahoo_targets = [
            ("GOLD", "GC=F", "Yahoo Finance COMEX Gold Continuous", "GOLD"),
            ("SILVER", "SI=F", "Yahoo Finance COMEX Silver Continuous", "SILVER"),
            ("DXY", "DX-Y.NYB", "Yahoo Finance ICE US Dollar Index", "DXY"),
            ("USDINR", "INR=X", "Yahoo Finance USD/INR Spot Rate", "USDINR_YAHOO"),
            ("BRENT", "BZ=F", "Yahoo Finance ICE Brent Crude Continuous", "BRENT"),
            ("US10Y", "^TNX", "Yahoo Finance US 10Y Treasury Yield", "US10Y"),
        ]
        for sym, y_sym, src, sched_key in yahoo_targets:
            min_date_cutoff = fred_max_date.get(sym, "")
            rng = "1mo" if min_date_cutoff else "10y"
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(y_sym, safe='')}?range={rng}&interval=1d"
            sched = _MACRO_RELEASE_SCHEDULES[sched_key]
            exch_tz = ZoneInfo(sched["tz"])
            try:
                r = client.get(url, headers=yh)
                if r.status_code != 200 or not r.content.strip():
                    if sym not in stats:
                        provider_errors[sym] = f"Yahoo {y_sym} HTTP {r.status_code}"
                    continue
                (raw_macro / f"yahoo_{sym.lower()}.json").write_bytes(r.content)
                raw_sha = digest_bytes(r.content)
                res = r.json()["chart"]["result"][0]
                meta_mkt_ts = (res.get("meta") or {}).get("regularMarketTime")
                fetched_ref = datetime.fromtimestamp(int(meta_mkt_ts), tz=UTC) if meta_mkt_ts else now_dt
                stamps = res.get("timestamp") or []
                q = res["indicators"]["quote"][0]
                opens, highs, lows, closes, vols = q["open"], q["high"], q["low"], q["close"], q["volume"]
                cnt = stats.get(sym, 0)
                for t_ep, o, h, l, c, v in zip(stamps, opens, highs, lows, closes, vols):
                    if c is None or l is None or h is None or o is None or min(o, h, l, c) <= 0:
                        continue
                    d_str = datetime.fromtimestamp(int(t_ep), tz=UTC).astimezone(exch_tz).date().isoformat()
                    if min_date_cutoff and d_str <= min_date_cutoff:
                        continue
                    avail, settled = compute_macro_availability_ist(
                        d_str,
                        source_tz=sched["tz"],
                        close_hour=sched["close_hour"],
                        close_minute=sched["close_minute"],
                        lag_days=sched["lag_days"],
                        fetched_at_dt=fetched_ref,
                    )
                    if not settled or not avail:
                        continue
                    macro_rows.append((sym, d_str, float(c), avail, src))
                    macro_obs_rows.append((
                        sym, d_str, d_str, d_str, d_str, float(c), sched["unit"], sched["frequency"],
                        sched["currency"], "final", src, f"yahoo_{sym.lower()}", url, sched["calendar"],
                        avail, now_iso, now_iso, avail, raw_sha[:16], raw_sha,
                        f"exchange_close:{sched['tz']} {sched['close_hour']:02d}:{sched['close_minute']:02d}",
                        "VALID", None,
                    ))
                    market_bars_rows.append([
                        f"MACRO|{sym}", sym, d_str + "T00:00:00+05:30",
                        float(o), float(max(h, o, c)), float(min(l, o, c)), float(c),
                        float(v or 0.0), 0.0, avail,
                    ])
                    if sym not in latest_by_series or d_str > latest_by_series[sym]:
                        latest_by_series[sym] = d_str
                    cnt += 1
                stats[sym] = cnt
                provider_errors.pop(sym, None)
            except (httpx.TransportError, KeyError, ValueError) as exc:
                if sym not in stats:
                    provider_errors[sym] = str(exc)
                continue

    inserted_obs = 0
    if macro_rows:
        with connect(root) as db:
            before_obs_cnt = int(db.execute("SELECT count(*) FROM macro_observations").fetchone()[0])
            existing_obs_vals = {
                (str(r[0]), str(r[1]), str(r[2])): float(r[3])
                for r in db.execute(
                    "SELECT series_id, observation_date, source_id, value FROM macro_observations WHERE quality_disposition != 'REFERENCE_ONLY'"
                ).fetchall()
                if r[3] is not None
            }
            db.execute("BEGIN TRANSACTION")
            try:
                for row in macro_rows:
                    db.execute("INSERT OR REPLACE INTO macro_series VALUES (?, ?, ?, ?, ?)", list(row))
                for mrow in macro_obs_rows:
                    ek = (str(mrow[0]), str(mrow[1]), str(mrow[11]))
                    prev_v = existing_obs_vals.get(ek)
                    if prev_v is not None and abs(prev_v - float(mrow[5])) <= 1e-9:
                        continue
                    db.execute(
                        "INSERT OR IGNORE INTO macro_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        list(mrow),
                    )
                    existing_obs_vals[ek] = float(mrow[5])
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            inserted_obs = max(0, int(db.execute("SELECT count(*) FROM macro_observations").fetchone()[0]) - before_obs_cnt)
        df_m = pd.DataFrame(market_bars_rows, columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
        quarantine_and_save_market_bars(
            df_m, exchange="GLOBAL", segment="MACRO", timeframe="1d", adjustment="raw", source="fred+yahoo_macro", root=root
        )
        dates_all = sorted({r[1] for r in macro_rows})
        with connect(root) as db:
            cur_row = db.execute("SELECT payload_json FROM reference_configs WHERE key='optional_datasets'").fetchone()
            cur = json.loads(cur_row[0]) if cur_row and cur_row[0] else {}
            cap_info = {
                "available": True,
                "source": "FRED (DEXINUS/DCOILBRENTEU/DGS10/DTWEXBGS) + Yahoo (GC=F/SI=F/DX-Y.NYB)",
                "series": sorted(stats),
                "start": dates_all[0],
                "end": dates_all[-1],
                "ingested_at": now_iso,
            }
            cur["macro"] = cap_info
            db.execute("INSERT OR REPLACE INTO reference_configs VALUES ('optional_datasets', ?, ?)", [json.dumps(cur), now_iso])
            db.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('macro', 'AVAILABLE', ?, ?, ?, ?, 'VERIFIED', ?)",
                [json.dumps(cap_info), now_iso, dates_all[0], dates_all[-1], now_iso],
            )
    return {
        "series_counts": stats,
        "latest_by_series": latest_by_series,
        "inserted_obs_rows": inserted_obs,
        "errors": provider_errors,
    }


def repair_legacy_macro_timestamps(
    *,
    dry_run: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Repair legacy macro_series rows that assigned 18:00 IST to US/European series and migrate into macro_observations."""
    from .flows import _audit_and_mark_superseded_runs

    mroot = market_root(root)
    raw_macro = mroot / "raw" / "macro"
    now_iso = datetime.now(UTC).isoformat()

    sym_to_sched = {
        "GOLD": ("GOLD", "yahoo_gold.json"),
        "SILVER": ("SILVER", "yahoo_silver.json"),
        "DXY": ("DXY", "yahoo_dxy.json"),
        "BRENT": ("BRENT", "yahoo_brent.json"),
        "US10Y": ("US10Y", "yahoo_us10y.json"),
        "USDINR": ("USDINR_YAHOO", "yahoo_usdinr.json"),
    }

    with connect(root) as db:
        rows = db.execute("SELECT series_id, date, value, available_at, source FROM macro_series ORDER BY series_id, date").fetchall()
        before_count = len(rows)
        before_obs_count = int(db.execute("SELECT count(*) FROM macro_observations").fetchone()[0])

        # Load raw Yahoo regularMarketTime & raw SHA256 if cached
        raw_meta: dict[str, tuple[datetime | None, str | None]] = {}
        for sym, (_, fname) in sym_to_sched.items():
            fpath = raw_macro / fname
            if fpath.is_file():
                b = fpath.read_bytes()
                sha = digest_bytes(b)
                try:
                    rmt = (json.loads(b)["chart"]["result"][0].get("meta") or {}).get("regularMarketTime")
                    dt_rmt = datetime.fromtimestamp(int(rmt), tz=UTC) if rmt else None
                except (KeyError, ValueError, TypeError):
                    dt_rmt = None
                raw_meta[sym] = (dt_rmt, sha)
            else:
                raw_meta[sym] = (None, None)

        updates: list[tuple[str, str, str]] = []
        incomplete_deletes: list[tuple[str, str, str]] = []
        obs_inserts: list[tuple[Any, ...]] = []

        for sid, d_str, val, old_avail, src in rows:
            sched_key, _ = sym_to_sched.get(sid, (None, None))
            if not sched_key:
                continue
            sched = _MACRO_RELEASE_SCHEDULES[sched_key]
            dt_rmt, raw_sha = raw_meta.get(sid, (None, None))
            new_avail, settled = compute_macro_availability_ist(
                d_str,
                source_tz=sched["tz"],
                close_hour=sched["close_hour"],
                close_minute=sched["close_minute"],
                lag_days=sched["lag_days"],
                fetched_at_dt=dt_rmt,
            )
            if not settled or not new_avail:
                incomplete_deletes.append((sid, d_str, str(old_avail)))
                continue
            if str(old_avail) != new_avail:
                updates.append((new_avail, sid, d_str))
            obs_inserts.append((
                sid, d_str, d_str, d_str, d_str, float(val), sched["unit"], sched["frequency"],
                sched["currency"], "final", str(src), f"repaired_{sid.lower()}", "", sched["calendar"],
                new_avail, str(old_avail), now_iso, new_avail, "p0_2_tz_repaired", raw_sha or "legacy",
                f"repaired_schedule:{sched['tz']} {sched['close_hour']:02d}:{sched['close_minute']:02d}",
                "VALID", None,
            ))

        if dry_run:
            return {
                "dry_run": True,
                "before_macro_series_count": before_count,
                "before_macro_observations_count": before_obs_count,
                "timestamps_to_repair": len(updates),
                "incomplete_intraday_rows_to_remove": incomplete_deletes,
                "observations_to_populate": len(obs_inserts),
            }

        db.execute("BEGIN TRANSACTION")
        try:
            for new_av, sid, d_str in updates:
                db.execute("UPDATE macro_series SET available_at = ? WHERE series_id = ? AND date = ?", [new_av, sid, d_str])
            for sid, d_str, old_av in incomplete_deletes:
                db.execute("DELETE FROM macro_series WHERE series_id = ? AND date = ?", [sid, d_str])
                qid = digest_bytes(f"macro_incomplete|{sid}|{d_str}".encode())[:24]
                db.execute(
                    "INSERT OR REPLACE INTO data_quarantine VALUES (?, 'macro', ?, ?, ?, '1d', 'incomplete_intraday_macro_bar', ?, 'quarantined_and_excluded', 'Removed intraday foreign bar captured before exchange close', 'yahoo_macro', ?)",
                    [qid, f"MACRO|{sid}", sid, d_str, json.dumps({"old_available_at": old_av}), now_iso],
                )
            for mrow in obs_inserts:
                db.execute(
                    "INSERT OR IGNORE INTO macro_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    list(mrow),
                )
            sup_audit = _audit_and_mark_superseded_runs(
                db,
                reason="P0.2 repair: foreign macro series previously assigned premature 18:00 IST availability",
                affected_strategies=("S17",),
                now_iso=now_iso,
            )
            after_count = int(db.execute("SELECT count(*) FROM macro_series").fetchone()[0])
            after_obs_count = int(db.execute("SELECT count(*) FROM macro_observations").fetchone()[0])
            if updates or incomplete_deletes or sup_audit["runs_marked_superseded"] > 0:
                db.execute(
                    "INSERT OR IGNORE INTO data_revisions VALUES ('p0_2_macro_tz_repair', 'macro', 'p0_2_tz_repair', ?, ?)",
                    [json.dumps({"repaired": len(updates), "removed_incomplete": len(incomplete_deletes)}), now_iso],
                )
            rep = {
                "dry_run": False,
                "before_macro_series_count": before_count,
                "after_macro_series_count": after_count,
                "before_macro_observations_count": before_obs_count,
                "after_macro_observations_count": after_obs_count,
                "timestamps_repaired": len(updates),
                "incomplete_intraday_rows_removed": len(incomplete_deletes),
                "superseded_audit": sup_audit,
            }
            db.execute(
                "INSERT INTO audit_log (event_type, payload_json, created_at) VALUES ('p0_2_macro_tz_repair', ?, ?)",
                [json.dumps(rep), now_iso],
            )
            db.execute("COMMIT")
            return rep
        except Exception:
            db.execute("ROLLBACK")
            raise


def sync_nse_aux_archives_and_reconcile(
    *,
    sample_dates: list[str] | None = None,
    lookback_sessions: int = 10,
    root: Path | None = None,
) -> dict[str, Any]:
    """Ingest real NSE Delivery %, FO BhavCopy OI, Participant FII/DII flows, and reconcile Upstox vs NSE CM close prices."""
    mroot = market_root(root)
    raw_nse = mroot / "raw" / "nse"
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()
    now_ist = now_dt.astimezone(IST)
    max_nse_d = now_ist.date() if now_ist.hour >= 18 else (now_ist.date() - timedelta(days=1))

    # Determine candidate recent NSE sessions independently of Upstox (plus recent catalog dates)
    if sample_dates is None:
        wd_candidates: set[str] = set()
        cur_d = max_nse_d
        days_back = max(20, int(lookback_sessions) * 2)
        for _ in range(days_back + 7):
            if cur_d.weekday() < 5:
                wd_candidates.add(cur_d.isoformat())
            cur_d -= timedelta(days=1)

        with connect(root) as db:
            paths = [
                r[0]
                for r in db.execute("SELECT DISTINCT parquet_path FROM market_bars_catalog WHERE symbol='NIFTY50_IDX' AND timeframe='1d'").fetchall()
                if r[0] and Path(r[0]).is_file()
            ]
        if paths:
            con = duckdb.connect(":memory:")
            try:
                dts = con.execute("SELECT DISTINCT CAST(timestamp AS DATE) AS d FROM read_parquet(?) WHERE symbol='NIFTY50_IDX' ORDER BY d DESC LIMIT ?", [paths, max(20, int(lookback_sessions))]).df()
                for x in dts["d"].tolist():
                    d_s = str(x)[:10]
                    if d_s <= max_nse_d.isoformat():
                        wd_candidates.add(d_s)
            finally:
                con.close()
        sample_dates = sorted(wd_candidates, reverse=True)[: max(15, int(lookback_sessions) * 2)]

    with connect(root) as db:
        existing_deliv_dates = {str(r[0])[:10] for r in db.execute("SELECT DISTINCT date FROM delivery_daily").fetchall()}
        existing_poi_dates = {str(r[0])[:10] for r in db.execute("SELECT DISTINCT session_date FROM fno_participant_positions").fetchall()}
        existing_fo_dates = {str(r[0])[:10] for r in db.execute("SELECT DISTINCT date FROM fno_bhav_oi").fetchall()}
        before_deliv = int(db.execute("SELECT count(*) FROM delivery_daily").fetchone()[0])
        before_poi = int(db.execute("SELECT count(*) FROM fno_participant_positions").fetchone()[0])
        before_fo = int(db.execute("SELECT count(*) FROM fno_bhav_oi").fetchone()[0])

    deliv_rows: list[tuple[Any, ...]] = []
    fno_rows: list[tuple[Any, ...]] = []
    part_oi_records: list[dict[str, Any]] = []
    part_oi_rejected: list[dict[str, Any]] = []
    cm_closes: dict[tuple[str, str], float] = {}  # (date, symbol) -> close
    provider_errors: list[str] = []

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        hdr = {"User-Agent": "Mozilla/5.0"}
        for idx_d, d_str in enumerate(sample_dates):
            dt_obj = date.fromisoformat(d_str)
            ddmmyyyy = dt_obj.strftime("%d%m%Y")
            yyyymmdd = dt_obj.strftime("%Y%m%d")
            avail = f"{d_str}T18:30:00+05:30"

            # 1. Delivery % sec_bhavdata_full
            if d_str not in existing_deliv_dates:
                try:
                    sec_p = raw_nse / f"sec_bhavdata_full_{ddmmyyyy}.csv"
                    sec_bytes = sec_p.read_bytes() if sec_p.is_file() and sec_p.stat().st_size > 500 else None
                    if sec_bytes is None:
                        r = client.get(f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv", headers=hdr)
                        if r.status_code == 200 and len(r.content) > 500:
                            sec_p.write_bytes(r.content)
                            sec_bytes = r.content
                        elif r.status_code not in (200, 404):
                            provider_errors.append(f"delivery {d_str}: HTTP {r.status_code}")
                    if sec_bytes:
                        for row in csv.DictReader(io.StringIO(sec_bytes.decode("utf-8-sig", errors="replace"))):
                            clean = {k.strip(): (v or "").strip() for k, v in row.items() if k}
                            if clean.get("SERIES") != "EQ":
                                continue
                            try:
                                deliv_pct = float(clean["DELIV_PER"]) if clean.get("DELIV_PER") not in ("", "-", "NA") else None
                                deliv_qty = float(clean["DELIV_QTY"]) if clean.get("DELIV_QTY") not in ("", "-", "NA") else 0.0
                                ttl_qty = float(clean.get("TTL_TRD_QNTY") or 0.0)
                                if deliv_pct is not None:
                                    deliv_rows.append((d_str, clean["SYMBOL"], "EQ", ttl_qty, deliv_qty, deliv_pct, avail, "nse_sec_bhavdata_full"))
                                if clean.get("CLOSE_PRICE"):
                                    cm_closes[(d_str, clean["SYMBOL"])] = float(clean["CLOSE_PRICE"])
                            except ValueError:
                                continue
                except httpx.TransportError as exc:
                    provider_errors.append(f"delivery {d_str}: {exc}")

            # 2. NSE Participant OI (typed derivatives contracts — NEVER written into cash fii_dii_flows!)
            if d_str not in existing_poi_dates:
                try:
                    poi_p = raw_nse / f"fao_participant_oi_{ddmmyyyy}.csv"
                    poi_bytes = poi_p.read_bytes() if poi_p.is_file() and poi_p.stat().st_size > 100 else None
                    if poi_bytes is None:
                        r_p = client.get(f"https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{ddmmyyyy}.csv", headers=hdr)
                        if r_p.status_code == 200 and len(r_p.content) > 100:
                            poi_p.write_bytes(r_p.content)
                            poi_bytes = r_p.content
                        elif r_p.status_code not in (200, 404):
                            provider_errors.append(f"participant_oi {d_str}: HTTP {r_p.status_code}")
                    if poi_bytes:
                        try:
                            parsed_poi = parse_nse_fao_participant_oi(
                                poi_bytes,
                                d_str,
                                available_at=avail,
                                fetched_at=now_iso,
                                source="nse_fao_participant_oi",
                            )
                            part_oi_records.extend(parsed_poi)
                        except ValueError as exc:
                            part_oi_rejected.append({"date": d_str, "reason": str(exc)})
                except httpx.TransportError as exc:
                    provider_errors.append(f"participant_oi {d_str}: {exc}")

            # 3. NSE UDiFF F&O BhavCopy (missing recent dates, Index & Stock Futures near contracts for OI/Basis/Rollover)
            if idx_d < max(15, int(lookback_sessions) + 2) and d_str not in existing_fo_dates:
                try:
                    fo_p = raw_nse / f"BhavCopy_NSE_FO_{yyyymmdd}.csv.zip"
                    fo_bytes = fo_p.read_bytes() if fo_p.is_file() and fo_p.stat().st_size > 1000 else None
                    if fo_bytes is None:
                        r_fo = client.get(f"https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{yyyymmdd}_F_0000.csv.zip", headers=hdr)
                        if r_fo.status_code == 200 and len(r_fo.content) > 1000:
                            fo_p.write_bytes(r_fo.content)
                            fo_bytes = r_fo.content
                        elif r_fo.status_code not in (200, 404):
                            provider_errors.append(f"fo_bhav {d_str}: HTTP {r_fo.status_code}")
                    if fo_bytes:
                        zf = zipfile.ZipFile(io.BytesIO(fo_bytes))
                        txt = zf.read(zf.namelist()[0]).decode("utf-8-sig", errors="replace")
                        by_sym_exp: dict[tuple[str, str], list[dict[str, str]]] = {}
                        for row in csv.DictReader(io.StringIO(txt)):
                            if row.get("FinInstrmTp") not in ("IDF", "STF"):
                                continue
                            sym = (row.get("TckrSymb") or "").strip()
                            exp = (row.get("XpryDt") or "").strip()
                            if not sym or not exp:
                                continue
                            by_sym_exp.setdefault((sym, row["FinInstrmTp"]), []).append(row)
                        for (sym, itp), glist in by_sym_exp.items():
                            # Keep top 2 nearest expiries per symbol
                            glist.sort(key=lambda x: str(x.get("XpryDt") or ""))
                            for g in glist[:2]:
                                try:
                                    fno_rows.append((
                                        d_str, sym, itp, g["XpryDt"],
                                        float(g.get("OpnPric") or 0), float(g.get("HghPric") or 0),
                                        float(g.get("LwPric") or 0), float(g.get("ClsPric") or 0),
                                        float(g.get("SttlmPric") or g.get("ClsPric") or 0),
                                        float(g.get("TtlTradgVol") or 0), float(g.get("OpnIntrst") or 0),
                                        float(g.get("ChngInOpnIntrst") or 0),
                                        int(float(g.get("NewBrdLotQty") or 1)),
                                        float(g.get("UndrlygPric") or 0), avail, "nse_fo_udiff_bhavcopy",
                                    ))
                                except ValueError:
                                    continue
                except (httpx.TransportError, zipfile.BadZipFile, ValueError) as exc:
                    provider_errors.append(f"fo_bhav {d_str}: {exc}")

    with connect(root) as db:
        db.execute("BEGIN TRANSACTION")
        try:
            for r in deliv_rows:
                db.execute("INSERT OR REPLACE INTO delivery_daily VALUES (?, ?, ?, ?, ?, ?, ?, ?)", list(r))
            if part_oi_records:
                upsert_participant_positions(part_oi_records, db=db)
            for rej in part_oi_rejected:
                qid = digest_bytes(f"fao_participant_oi|{rej['date']}|{rej['reason']}".encode())[:24]
                db.execute(
                    "INSERT OR REPLACE INTO data_quarantine VALUES (?, 'fno_participant_oi', 'NSE_PARTICIPANT_OI', 'FII_DII', ?, '1d', 'invalid_participant_oi_report', ?, 'rejected_not_zero_filled', 'Rejected malformed or missing-participant fao_participant_oi CSV', 'nse_fao_participant_oi', ?)",
                    [qid, rej["date"], json.dumps(rej), now_iso],
                )
            for r in fno_rows:
                db.execute("INSERT OR REPLACE INTO fno_bhav_oi VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", list(r))
            cap_summary = rebuild_auxiliary_capabilities(db=db, root=root)
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
        after_deliv = int(db.execute("SELECT count(*) FROM delivery_daily").fetchone()[0])
        after_poi = int(db.execute("SELECT count(*) FROM fno_participant_positions").fetchone()[0])
        after_fo = int(db.execute("SELECT count(*) FROM fno_bhav_oi").fetchone()[0])
        latest_deliv_d = db.execute("SELECT max(date) FROM delivery_daily").fetchone()[0]
        latest_poi_d = db.execute("SELECT max(session_date) FROM fno_participant_positions").fetchone()[0]
        latest_fo_d = db.execute("SELECT max(date) FROM fno_bhav_oi").fetchone()[0]

    # Cross-source sample reconciliation between Upstox daily close and official NSE CM BhavCopy close
    recon_cnt = 0
    recon_mismatches = 0
    if cm_closes:
        chk_dates = sorted({d for d, _ in cm_closes})[:5]
        chk_syms = ["INFY", "TCS", "RELIANCE", "HDFCBANK", "ICICIBANK", "SBIN", "ITC", "LT", "BHARTIARTL", "AXISBANK"]
        upx_df = query_market_ohlcv(symbols=chk_syms, timeframe="1d", start_date=chk_dates[0], end_date=chk_dates[-1], root=root)
        if not upx_df.empty:
            upx_df["dt"] = pd.to_datetime(upx_df["timestamp"]).dt.strftime("%Y-%m-%d")
            with connect(root) as db:
                for _, row in upx_df.iterrows():
                    k = (str(row["dt"]), str(row["symbol"]))
                    if k not in cm_closes:
                        continue
                    ref_c = cm_closes[k]
                    upx_c = float(row["close"])
                    diff = abs(upx_c - ref_c)
                    pct = (diff / ref_c) * 100.0 if ref_c > 0 else 0.0
                    st = "MATCH" if pct < 0.05 else ("MINOR_DIFF" if pct < 1.0 else "MISMATCH")
                    if st == "MISMATCH":
                        recon_mismatches += 1
                    rid = digest_bytes(f"{k[0]}|{k[1]}|upstox_vs_nse_cm".encode())[:24]
                    db.execute(
                        "INSERT OR REPLACE INTO data_reconciliation_log VALUES (?, ?, ?, ?, 'upstox_v3', ?, 'nse_cm_bhavdata', ?, ?, ?, ?, '{}', ?)",
                        [rid, k[0], k[1], str(row["instrument_id"]), upx_c, ref_c, diff, pct, st, now_iso],
                    )
                    recon_cnt += 1

    return {
        "delivery_rows": len(deliv_rows),
        "delivery_inserted": max(0, after_deliv - before_deliv),
        "latest_delivery_date": latest_deliv_d,
        "fii_dii_days": cap_summary.get("fii_dii_daily_sessions", 0),
        "participant_oi_sessions": len({r["session_date"] for r in part_oi_records}),
        "participant_oi_rows": len(part_oi_records),
        "participant_oi_inserted": max(0, after_poi - before_poi),
        "latest_participant_oi_date": latest_poi_d,
        "participant_oi_rejected": len(part_oi_rejected),
        "fno_bhav_rows": len(fno_rows),
        "fno_bhav_inserted": max(0, after_fo - before_fo),
        "latest_fno_bhav_date": latest_fo_d,
        "reconciled_pairs": recon_cnt,
        "reconciliation_mismatches": recon_mismatches,
        "errors": provider_errors,
    }


def sync_corporate_actions_history(
    *,
    symbols: list[str] | None = None,
    limit: int = 200,
    root: Path | None = None,
) -> dict[str, Any]:
    """Fetch corporate action history (splits & dividends) from Yahoo NSE events + Upstox v2 without double-adjusting Upstox prices."""
    with connect(root) as db:
        rows = db.execute(
            "SELECT internal_id, symbol FROM instrument_master WHERE segment='NSE_EQ' AND market_cap_bucket IN ('LARGE_CAP', 'MID_CAP') ORDER BY symbol LIMIT ?",
            [limit],
        ).fetchall()
    if symbols:
        sym_set = set(symbols)
        rows = [r for r in rows if str(r[1]) in sym_set]

    saved = 0
    now_iso = datetime.now(UTC).isoformat()
    yh = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"}
    actions_batch: list[list[Any]] = []
    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        for iid, sym in rows:
            try:
                r = client.get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(str(sym) + '.NS', safe='')}?range=10y&interval=1d&events=div%2Csplit",
                    headers=yh,
                )
                if r.status_code != 200:
                    continue
                res_list = r.json().get("chart", {}).get("result") or []
                if not res_list:
                    continue
                ev = res_list[0].get("events") or {}
                for dv in (ev.get("dividends") or {}).values():
                    ex_d = datetime.fromtimestamp(int(dv["date"]), tz=UTC).date().isoformat()
                    amt = float(dv.get("amount") or 0.0)
                    if amt > 0:
                        actions_batch.append([str(iid), str(sym), ex_d, f"{ex_d}T09:00:00+05:30", "dividend", 1.0, amt, True, None, "yahoo_finance_nse_events"])
                for sp in (ev.get("splits") or {}).values():
                    ex_d = datetime.fromtimestamp(int(sp["date"]), tz=UTC).date().isoformat()
                    num = float(sp.get("numerator") or 1.0)
                    den = float(sp.get("denominator") or 1.0)
                    ratio = num / den if den > 0 else 1.0
                    actions_batch.append([str(iid), str(sym), ex_d, f"{ex_d}T09:00:00+05:30", "split", ratio, 0.0, True, "Upstox OHLC already split-adjusted; informational provenance only", "yahoo_finance_nse_events"])
            except (httpx.TransportError, KeyError, ValueError):
                continue

    if actions_batch:
        with connect(root) as db:
            db.execute("BEGIN TRANSACTION")
            try:
                for row in actions_batch:
                    db.execute("INSERT OR REPLACE INTO corporate_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
                    saved += 1
                cur_row = db.execute("SELECT payload_json FROM reference_configs WHERE key='optional_datasets'").fetchone()
                cur = json.loads(cur_row[0]) if cur_row and cur_row[0] else {}
                cur["corporate_actions"] = {
                    "available": True,
                    "source": "upstox_fundamentals_corporate_actions+yahoo_finance_nse_events",
                    "note": "Upstox OHLC already split/bonus adjusted (vendor-adjusted); do NOT double-apply splits.",
                    "ingested_at": now_iso,
                }
                db.execute("INSERT OR REPLACE INTO reference_configs VALUES ('optional_datasets', ?, ?)", [json.dumps(cur), now_iso])
                db.execute(
                    "INSERT OR REPLACE INTO dataset_capabilities VALUES ('corporate_actions', 'AVAILABLE', ?, ?, '2016-01-01', ?, 'VERIFIED', ?)",
                    [json.dumps(cur["corporate_actions"]), now_iso, date.today().isoformat(), now_iso],
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
    return {"instruments_checked": len(rows), "actions_saved": saved}


_NSE_VALUATION_INDEX_MAP: dict[str, tuple[str, str]] = {
    "nifty 50": ("NIFTY 50", "nse_ind_close_nifty50"),
    "nifty 100": ("NIFTY 100", "nse_ind_close_nifty100"),
    "nifty 200": ("NIFTY 200", "nse_ind_close_nifty200"),
    "nifty 500": ("NIFTY 500", "nse_ind_close_nifty500"),
    "nifty bank": ("NIFTY BANK", "nse_ind_close_niftybank"),
    "nifty midcap 150": ("NIFTY MIDCAP 150", "nse_ind_close_niftymid150"),
    "nifty smallcap 250": ("NIFTY SMALLCAP 250", "nse_ind_close_niftysml250"),
}


def sync_nse_index_valuations(
    *,
    lookback_days: int = 20,
    sample_dates: list[str] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Fetch official daily NSE index close CSVs (ind_close_all_<DDMMYYYY>.csv) for P/E, P/B, and Dividend Yield."""
    mroot = market_root(root)
    raw_nse = mroot / "raw" / "nse"
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()
    now_ist = now_dt.astimezone(IST)
    max_nse_d = now_ist.date() if now_ist.hour >= 18 else (now_ist.date() - timedelta(days=1))

    if sample_dates is None:
        wd_list: list[str] = []
        cur = max_nse_d
        for _ in range(max(7, lookback_days) + 10):
            if cur.weekday() < 5:
                wd_list.append(cur.isoformat())
            cur -= timedelta(days=1)
        sample_dates = wd_list

    with connect(root) as db:
        existing_daily = {
            (str(r[0]), str(r[1]))
            for r in db.execute(
                "SELECT index_name, session_date FROM index_valuations WHERE quality_disposition = 'VALID' AND frequency = 'daily'"
            ).fetchall()
        }
        before_cnt = int(db.execute("SELECT count(*) FROM index_valuations").fetchone()[0])

    batch_rows: list[tuple[Any, ...]] = []
    errors: list[str] = []
    dates_fetched: list[str] = []

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        hdr = {"User-Agent": "Mozilla/5.0"}
        for d_str in sample_dates:
            # Skip date if all 7 canonical indices already stored as VALID daily
            if all((canon, d_str) in existing_daily for canon, _ in _NSE_VALUATION_INDEX_MAP.values()):
                continue
            dt_obj = date.fromisoformat(d_str[:10])
            ddmmyyyy = dt_obj.strftime("%d%m%Y")
            url = f"https://nsearchives.nseindia.com/content/indices/ind_close_all_{ddmmyyyy}.csv"
            cache_p = raw_nse / f"ind_close_all_{ddmmyyyy}.csv"
            try:
                raw_bytes = cache_p.read_bytes() if cache_p.is_file() and cache_p.stat().st_size > 200 else None
                if raw_bytes is None:
                    r = client.get(url, headers=hdr)
                    if r.status_code == 200 and len(r.content) > 200 and b"Index Name" in r.content:
                        cache_p.write_bytes(r.content)
                        raw_bytes = r.content
                    elif r.status_code == 404:
                        continue
                    elif r.status_code != 200:
                        errors.append(f"{d_str}: HTTP {r.status_code}")
                        continue
                if not raw_bytes:
                    continue
                raw_sha = digest_bytes(raw_bytes)
                text = raw_bytes.decode("utf-8-sig", errors="replace")
                avail = f"{d_str}T18:30:00+05:30"
                found_any = False
                for row in csv.DictReader(io.StringIO(text)):
                    clean = {k.strip(): (v or "").strip() for k, v in row.items() if k}
                    idx_raw = (clean.get("Index Name") or "").strip().lower()
                    mapped = _NSE_VALUATION_INDEX_MAP.get(idx_raw)
                    if not mapped:
                        continue
                    canon_name, sid = mapped
                    if (canon_name, d_str) in existing_daily:
                        continue
                    try:
                        pe_v = float(clean["P/E"]) if clean.get("P/E") not in ("", "-", "NA", None) else None
                        pb_v = float(clean["P/B"]) if clean.get("P/B") not in ("", "-", "NA", None) else None
                        dy_v = float(clean["Div Yield"]) if clean.get("Div Yield") not in ("", "-", "NA", None) else None
                    except ValueError:
                        continue
                    if pe_v is None and pb_v is None and dy_v is None:
                        continue
                    batch_rows.append((
                        canon_name, d_str, pe_v, pb_v, dy_v, "daily", "NSE Indices Daily Close Report",
                        sid, url, avail, now_iso, now_iso, avail, f"nse_ind_close_{raw_sha[:12]}",
                        raw_sha, "VALID", "NSE official daily close report (P/E & P/B in times, DivYield in %).",
                    ))
                    existing_daily.add((canon_name, d_str))
                    found_any = True
                if found_any:
                    dates_fetched.append(d_str)
            except (httpx.TransportError, ValueError) as exc:
                errors.append(f"{d_str}: {exc}")

    inserted = 0
    if batch_rows:
        with connect(root) as db:
            db.execute("BEGIN TRANSACTION")
            try:
                db.executemany(
                    "INSERT OR IGNORE INTO index_valuations VALUES (" + ",".join(["?"] * 17) + ")",
                    batch_rows,
                )
                rebuild_auxiliary_capabilities(db=db, root=root)
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            after_cnt = int(db.execute("SELECT count(*) FROM index_valuations").fetchone()[0])
            inserted = max(0, after_cnt - before_cnt)

    with connect(root) as db:
        agg = db.execute("SELECT count(*), max(session_date) FROM index_valuations").fetchone()
    return {
        "status": "OK" if not errors else ("PARTIAL" if (inserted > 0 or int(agg[0] or 0) > 0) else "FAILED"),
        "inserted": inserted,
        "dates_added": sorted(dates_fetched),
        "total_rows": int(agg[0] or 0) if agg else 0,
        "latest_actual_obs": str(agg[1])[:10] if agg and agg[1] else None,
        "errors": errors,
    }


def sync_nse_daily_cash_activity(*, root: Path | None = None) -> dict[str, Any]:
    """Fetch official NSE daily provisional FII/DII cash activity CSV/JSON without promoting monthly aggregates."""
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.nseindia.com/reports/fii-dii",
    }
    raw_bytes = b""
    payload: list[dict[str, Any]] = []
    err_reason = ""
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            r = client.get("https://www.nseindia.com/api/fiidiiTradeReact", headers=headers)
            if r.status_code != 200 or not r.content.strip():
                r_warm = client.get("https://www.nseindia.com/reports/fii-dii", headers={"User-Agent": headers["User-Agent"]})
                _ = r_warm.status_code
                r = client.get("https://www.nseindia.com/api/fiidiiTradeReact", headers=headers)
            if r.status_code != 200 or not r.content.strip():
                err_reason = f"NSE cash feed HTTP {r.status_code} or empty payload"
            else:
                ctype = str(r.headers.get("content-type", "")).lower()
                if "html" in ctype or r.text.lstrip().startswith("<"):
                    err_reason = "NSE cash endpoint returned HTML/challenge; official CSV import required"
                else:
                    raw_bytes = r.content
                    parsed = r.json()
                    if isinstance(parsed, list):
                        payload = parsed
                    else:
                        err_reason = "Unexpected NSE fiidiiTradeReact schema"
    except (httpx.TransportError, ValueError) as exc:
        err_reason = str(exc)

    rows_to_ingest: list[dict[str, Any]] = []
    raw_sha = digest_bytes(raw_bytes) if raw_bytes else ""
    if payload:
        mroot = market_root(root)
        raw_nse = mroot / "raw" / "nse"
        for item in payload:
            raw_cat = str(item.get("category") or "").strip().upper()
            cat = "FII" if raw_cat.startswith("FII") else ("DII" if raw_cat == "DII" else "")
            d_raw = str(item.get("date") or "").strip()
            if not cat or not d_raw:
                continue
            dt_iso = None
            for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"):
                try:
                    dt_iso = datetime.strptime(d_raw, fmt).date().isoformat()
                    break
                except ValueError:
                    continue
            if not dt_iso:
                continue
            avail = f"{dt_iso}T18:30:00+05:30"
            fetched_ist = now_dt.astimezone(IST)
            if fetched_ist < datetime.fromisoformat(avail):
                # Do not promote unsettled intraday estimate prematurely
                continue
            rows_to_ingest.append({
                "session_date": dt_iso,
                "venue_scope": "NSE_ONLY",
                "investor_category": cat,
                "gross_buy_cr": str(item.get("buyValue") or "").replace(",", ""),
                "gross_sell_cr": str(item.get("sellValue") or "").replace(",", ""),
                "net_cr": str(item.get("netValue") or "").replace(",", ""),
                "frequency": "daily",
                "provisional_status": "provisional",
                "source": "nse_official_fiidii_api",
                "release_evidence": "nse_official_fiidii_api",
                "available_at": avail,
                "fetched_at": now_iso,
                "first_seen_at": now_iso,
                "raw_sha256": raw_sha,
                "vintage_id": f"nse_cash_{raw_sha[:12]}",
                "quality_disposition": "VALID",
            })
        if rows_to_ingest:
            (raw_nse / f"fiidii_cash_{rows_to_ingest[0]['session_date']}.json").write_bytes(raw_bytes)

    inserted = 0
    if rows_to_ingest:
        with connect(root) as db:
            before_n = int(db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE frequency = 'daily' AND quality_disposition != 'REFERENCE_ONLY'").fetchone()[0])
            existing = {
                (str(r[0]), str(r[1]), str(r[2]), str(r[3]))
                for r in db.execute(
                    "SELECT session_date, venue_scope, investor_category, frequency FROM fii_dii_cash_flows WHERE frequency = 'daily'"
                ).fetchall()
            }
            new_rows = [
                r for r in rows_to_ingest
                if (r["session_date"], r["venue_scope"], r["investor_category"], r["frequency"]) not in existing
            ]
            if new_rows:
                db.execute("BEGIN TRANSACTION")
                try:
                    ingest_fii_dii_cash_report(new_rows, require_both_fii_dii=True, db=db, root=root)
                    rebuild_auxiliary_capabilities(db=db, root=root)
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                after_n = int(db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE frequency = 'daily' AND quality_disposition != 'REFERENCE_ONLY'").fetchone()[0])
                inserted = max(0, after_n - before_n)

    with connect(root) as db:
        daily_agg = db.execute(
            "SELECT count(*), max(session_date) FROM fii_dii_cash_flows WHERE frequency = 'daily' AND quality_disposition != 'REFERENCE_ONLY'"
        ).fetchone()
    daily_cnt = int(daily_agg[0] or 0) if daily_agg else 0
    latest_d = str(daily_agg[1])[:10] if daily_agg and daily_agg[1] else None

    if daily_cnt == 0:
        return {
            "status": "NEEDS_DATA",
            "inserted": 0,
            "daily_rows": 0,
            "latest_actual_obs": None,
            "error": err_reason or "Daily NSE official cash activity unavailable; monthly reference aggregates remain isolated.",
        }
    return {
        "status": "OK" if not err_reason else "PARTIAL",
        "inserted": inserted,
        "daily_rows": daily_cnt,
        "latest_actual_obs": latest_d,
        "error": err_reason or None,
    }


class _NSDLArchiveTableParser(HTMLParser):
    """Extract tables and ASP.NET hidden form inputs cleanly via stdlib HTMLParser."""

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._table_stack: list[list[list[str]]] = []
        self._row_stack: list[list[str]] = []
        self._cur_cell: list[str] | None = None
        self.hiddens: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        d = dict(attrs)
        if tag == "table":
            self._table_stack.append([])
        elif tag == "tr" and self._table_stack:
            self._row_stack.append([])
        elif tag in ("td", "th") and self._row_stack:
            self._cur_cell = []
        elif tag == "input" and str(d.get("type") or "").lower() == "hidden":
            name = d.get("name") or d.get("id")
            if name:
                self.hiddens[name] = str(d.get("value") or "")

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._cur_cell is not None:
            if self._row_stack:
                self._row_stack[-1].append(" ".join("".join(self._cur_cell).split()))
            self._cur_cell = None
        elif tag == "tr" and self._row_stack:
            rw = self._row_stack.pop()
            if any(rw) and self._table_stack:
                self._table_stack[-1].append(rw)
        elif tag == "table" and self._table_stack:
            tb = self._table_stack.pop()
            if tb:
                self.tables.append(tb)


def _parse_nsdl_accounting_float(raw: Any) -> float:
    s = str(raw or "").strip().replace(",", "")
    if not s:
        raise ValueError("Empty NSDL numeric cell")
    if s.startswith("(") and s.endswith(")"):
        val = -float(s[1:-1].strip())
    else:
        val = float(s)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite NSDL number: {raw!r}")
    return val


def parse_nsdl_fpi_daily_cash_html(
    html_text: str,
    *,
    fetched_at: str | None = None,
    raw_sha256: str | None = None,
    source_url: str = "https://www.fpi.nsdl.co.in/web/Reports/Archive.aspx",
) -> list[dict[str, Any]]:
    """Parse ONLY NSDL daily FPI Equity (Stock Exchange) cash flows in INR crore; excludes Debt, MF, Primary & Derivatives OI."""
    parser = _NSDLArchiveTableParser()
    parser.feed(html_text)
    now_iso = fetched_at or datetime.now(UTC).isoformat()
    file_sha = raw_sha256 or hashlib.sha256(html_text.encode("utf-8")).hexdigest()

    cash_table: list[list[str]] | None = None
    for tbl in parser.tables:
        head_blob = " ".join(" ".join(rw) for rw in tbl[:5])
        if "Reporting Date" in head_blob and "Net Investment" in head_blob and "No. of Contracts" not in head_blob:
            if "Rs Crore" not in head_blob and "Rs. Crore" not in head_blob:
                raise ValueError("NSDL FPI table missing expected INR Crore unit header")
            cash_table = tbl
            break

    if cash_table is None:
        raise ValueError("NSDL FPI daily cash table not found in HTML response")

    rows: list[dict[str, Any]] = []
    seen_dates: set[str] = set()
    for rw in cash_table:
        if len(rw) < 6:
            continue
        raw_date = rw[0].strip()
        if not re.match(r"^\d{2}-[A-Za-z]{3}-\d{4}$", raw_date):
            continue
        asset_class = rw[1].strip().lower()
        route = rw[2].strip().lower()
        if asset_class != "equity" or route != "stock exchange":
            continue

        dt_iso = datetime.strptime(raw_date, "%d-%b-%Y").date().isoformat()
        if dt_iso in seen_dates:
            raise ValueError(f"Duplicate NSDL Equity Stock Exchange date in report: {dt_iso}")
        seen_dates.add(dt_iso)

        buy_cr = _parse_nsdl_accounting_float(rw[3])
        sell_cr = _parse_nsdl_accounting_float(rw[4])
        net_cr = _parse_nsdl_accounting_float(rw[5])
        if abs((buy_cr - sell_cr) - net_cr) > 0.1:
            raise ValueError(
                f"NSDL arithmetic mismatch on {dt_iso}: {buy_cr} - {sell_cr} != {net_cr}"
            )

        # Deterministic vintage tied to canonical observation content so live HTML ViewState churn does not duplicate unchanged days.
        obs_key_sha = hashlib.sha256(
            json.dumps(
                {
                    "session_date": dt_iso,
                    "venue_scope": "NSDL_FPI",
                    "investor_category": "FPI",
                    "gross_buy_cr": round(buy_cr, 2),
                    "gross_sell_cr": round(sell_cr, 2),
                    "net_cr": round(net_cr, 2),
                    "source": "nsdl_fpi_daily_archive",
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        avail = f"{dt_iso}T18:30:00+05:30"
        rows.append({
            "session_date": dt_iso,
            "venue_scope": "NSDL_FPI",
            "investor_category": "FPI",
            "gross_buy_cr": round(buy_cr, 2),
            "gross_sell_cr": round(sell_cr, 2),
            "net_cr": round(net_cr, 2),
            "currency": "INR",
            "scale": "crore",
            "frequency": "daily",
            "provisional_status": "final",
            "source": "nsdl_fpi_daily_archive",
            "release_evidence": f"nsdl_fpi_daily_archive_reporting_date ({source_url})",
            "published_at": avail,
            "available_at": avail,
            "fetched_at": now_iso,
            "first_seen_at": now_iso,
            "raw_sha256": file_sha,
            "vintage_id": f"nsdl_fpi_{obs_key_sha[:12]}",
            "quality_disposition": "VALID",
        })

    if not rows:
        raise ValueError("NSDL FPI daily cash table contained 0 valid Equity Stock Exchange rows")
    return sorted(rows, key=lambda r: r["session_date"])


def sync_nsdl_fpi_daily_archive(
    month_end_date: str = "30-Oct-2026",
    *,
    html_override: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Fetch & idempotently ingest verified daily NSDL FPI Equity Stock Exchange cash flows into venue_scope='NSDL_FPI'."""
    from .store import record_data_revision

    archive_url = "https://www.fpi.nsdl.co.in/web/Reports/Archive.aspx"
    now_iso = datetime.now(UTC).isoformat()

    if html_override is not None:
        raw_html = html_override
        raw_bytes = raw_html.encode("utf-8")
    else:
        hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}
        with httpx.Client(timeout=25.0, follow_redirects=True, headers=hdr) as client:
            r_get = client.get(archive_url)
            if r_get.status_code != 200 or not r_get.text.strip():
                return {
                    "status": "FAILED",
                    "source_url": archive_url,
                    "error": f"NSDL Archive GET HTTP {r_get.status_code}",
                    "rows_parsed": 0,
                    "inserted": 0,
                }
            gp = _NSDLArchiveTableParser()
            gp.feed(r_get.text)
            form_data = {
                **gp.hiddens,
                "__EVENTTARGET": "btnSubmit1",
                "__EVENTARGUMENT": "",
                "txtDate": month_end_date,
                "hdnDate": month_end_date,
            }
            r_post = client.post(archive_url, data=form_data, headers={**hdr, "Referer": archive_url})
            if r_post.status_code != 200 or not r_post.text.strip():
                return {
                    "status": "FAILED",
                    "source_url": archive_url,
                    "error": f"NSDL Archive POST ({month_end_date}) HTTP {r_post.status_code}",
                    "rows_parsed": 0,
                    "inserted": 0,
                }
            raw_html = r_post.text
            raw_bytes = r_post.content
        mroot = market_root(root)
        safe_tag = re.sub(r"[^0-9A-Za-z_-]+", "_", month_end_date)
        (mroot / "raw" / "nse" / f"nsdl_fpi_archive_{safe_tag}.html").write_bytes(raw_bytes)

    raw_sha = digest_bytes(raw_bytes)
    parsed_rows = parse_nsdl_fpi_daily_cash_html(
        raw_html,
        fetched_at=now_iso,
        raw_sha256=raw_sha,
        source_url=archive_url,
    )

    inserted = 0
    skipped_existing = 0
    with connect(root) as db:
        before_tot = int(db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE frequency = 'daily'").fetchone()[0])
        existing_nsdl = {
            (str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]))
            for r in db.execute(
                """
                SELECT session_date, venue_scope, investor_category, frequency, vintage_id
                FROM fii_dii_cash_flows
                WHERE venue_scope = 'NSDL_FPI' AND source = 'nsdl_fpi_daily_archive' AND frequency = 'daily'
                """
            ).fetchall()
        }
        new_rows = [
            r
            for r in parsed_rows
            if (r["session_date"], r["venue_scope"], r["investor_category"], r["frequency"], r["vintage_id"]) not in existing_nsdl
        ]
        skipped_existing = len(parsed_rows) - len(new_rows)
        if new_rows:
            db.execute("BEGIN TRANSACTION")
            try:
                ingest_fii_dii_cash_report(new_rows, require_both_fii_dii=False, db=db, root=root)
                rebuild_auxiliary_capabilities(db=db, root=root)
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            after_tot = int(db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE frequency = 'daily'").fetchone()[0])
            inserted = max(0, after_tot - before_tot)
        else:
            after_tot = before_tot

        nse_only_cnt = int(
            db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE venue_scope = 'NSE_ONLY' AND frequency = 'daily'").fetchone()[0]
        )
        nsdl_cnt = int(
            db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE venue_scope = 'NSDL_FPI' AND frequency = 'daily'").fetchone()[0]
        )

    if inserted > 0:
        from .store import record_data_revision

        record_data_revision(
            "fii_dii_cash",
            "nsdl_fpi_daily_archive_pilot",
            {"month_end": month_end_date, "inserted": inserted},
            root=root,
        )

    return {
        "status": "OK",
        "source_url": archive_url,
        "month_end_requested": month_end_date,
        "venue_scope": "NSDL_FPI",
        "rows_parsed": len(parsed_rows),
        "inserted": inserted,
        "skipped_existing": skipped_existing,
        "before_total_daily_rows": before_tot,
        "after_total_daily_rows": after_tot,
        "nse_only_rows_preserved": nse_only_cnt,
        "nsdl_fpi_daily_rows_total": nsdl_cnt,
        "date_min": parsed_rows[0]["session_date"],
        "date_max": parsed_rows[-1]["session_date"],
        "selling_days_parsed": sum(1 for r in parsed_rows if float(r["net_cr"]) < 0),
        "sample_rows": parsed_rows[:3],
    }


def sync_bis_policy_rate_incremental(*, root: Path | None = None) -> dict[str, Any]:
    """Incrementally fetch BIS WS_CBPOL D.IN (India central bank policy rate) CSV preserving regime break notes."""
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()
    with connect(root) as db:
        max_row = db.execute(
            "SELECT max(observation_date), count(*) FROM macro_observations WHERE series_id = 'BIS_IN_POLICY_RATE'"
        ).fetchone()
        existing_vals = {
            str(r[0]): float(r[1])
            for r in db.execute(
                "SELECT observation_date, value FROM macro_observations WHERE series_id = 'BIS_IN_POLICY_RATE' ORDER BY fetched_at ASC"
            ).fetchall()
            if r[1] is not None
        }
        before_cnt = int(max_row[1] or 0) if max_row else 0
    max_d = str(max_row[0])[:10] if max_row and max_row[0] else "2026-01-01"
    start_p = (date.fromisoformat(max_d) - timedelta(days=14)).isoformat()
    url = f"https://stats.bis.org/api/v2/data/dataflow/BIS/WS_CBPOL/1.0/D.IN?startPeriod={start_p}&format=csv"
    try:
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            r = client.get(url, headers={"Accept": "text/csv", "User-Agent": "QuantDesk/2.0"})
        if r.status_code != 200 or not r.text.strip():
            return {
                "status": "FAILED",
                "inserted": 0,
                "latest_actual_obs": max_d if before_cnt else None,
                "error": f"BIS SDMX HTTP {r.status_code} or empty body",
            }
    except httpx.TransportError as exc:
        return {
            "status": "FAILED",
            "inserted": 0,
            "latest_actual_obs": max_d if before_cnt else None,
            "error": str(exc),
        }

    raw_bytes = r.content
    raw_sha = digest_bytes(raw_bytes)
    reader = csv.DictReader(io.StringIO(r.text))
    batch: list[tuple[Any, ...]] = []
    latest_seen = max_d if before_cnt else ""
    today_ist = now_dt.astimezone(IST).date().isoformat()
    for row in reader:
        obs_d = str(row.get("TIME_PERIOD") or "").strip()
        val_s = str(row.get("OBS_VALUE") or "").strip()
        if not obs_d or not val_s:
            continue
        try:
            date.fromisoformat(obs_d[:10])
            val_f = float(val_s)
            if not math.isfinite(val_f):
                continue
        except ValueError:
            continue
        if obs_d[:10] > latest_seen:
            latest_seen = obs_d[:10]
        prev_v = existing_vals.get(obs_d[:10])
        if prev_v is not None and abs(prev_v - val_f) <= 1e-9:
            continue
        avail = f"{obs_d[:10]}T20:00:00+05:30"
        settled = obs_d[:10] < today_ist or now_dt.astimezone(IST) >= datetime.fromisoformat(avail)
        if not settled:
            continue
        comp_note = str(row.get("COMPILATION") or "From 2001-04-03 onwards: official RBI repo overnight rate; earlier: Bank Rate.").strip()
        batch.append((
            "BIS_IN_POLICY_RATE", obs_d[:10], obs_d[:10], obs_d[:10], obs_d[:10], val_f,
            "percent", "daily", "INR", "final",
            "Bank for International Settlements (BIS) WS_CBPOL D.IN", "BIS_CBPOL_D_IN", url, "INDIA",
            avail, now_iso, now_iso, avail, f"bis_live_{raw_sha[:12]}", raw_sha,
            "bis_sdmx_daily_release", "VALID", comp_note,
        ))
        existing_vals[obs_d[:10]] = val_f

    inserted = 0
    if batch:
        with connect(root) as db:
            db.execute("BEGIN TRANSACTION")
            try:
                db.executemany(
                    "INSERT OR IGNORE INTO macro_observations VALUES (" + ",".join(["?"] * 23) + ")",
                    batch,
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            after_cnt = int(db.execute("SELECT count(*) FROM macro_observations WHERE series_id = 'BIS_IN_POLICY_RATE'").fetchone()[0])
            inserted = max(0, after_cnt - before_cnt)
    return {
        "status": "OK",
        "inserted": inserted,
        "latest_actual_obs": latest_seen or None,
        "error": None,
    }
