"""Upstox API institutional adapters: live holidays, brokerage calibration, India VIX, corporate actions, fundamentals, intraday bars, and expired-F&O probe."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from src.quantdesk.data.credentials import access_token
from src.quantdesk.data.upstox import NoDailyCandles, inspect

from .. import data
from .store import connect

IST = ZoneInfo("Asia/Kolkata")
UPSTOX_BASE = "https://api.upstox.com"
_SENSITIVE_ENV = ("UPSTOX_ACCESS_TOKEN", "KITE_API_KEY", "KITE_ACCESS_TOKEN")


def _redact(text: str) -> str:
    for k in _SENSITIVE_ENV:
        val = os.environ.get(k, "")
        if val:
            text = text.replace(val, "[REDACTED]")
    try:
        tok = access_token()
    except (OSError, ValueError):
        tok = ""
    if tok:
        text = text.replace(tok, "[REDACTED]")
    return text


def _get_token(required: bool = True) -> str:
    tok = access_token()
    if required and not tok:
        raise ValueError(
            "Upstox access token required. Save via `python3 results.py --save-token` or UPSTOX_ACCESS_TOKEN."
        )
    return tok


_RATE_LOCK = threading.Lock()
_LAST_REQUEST_TS = 0.0
_MIN_REQUEST_GAP = 0.35


def _throttle() -> None:
    global _LAST_REQUEST_TS
    with _RATE_LOCK:
        now = time.monotonic()
        wait = _MIN_REQUEST_GAP - (now - _LAST_REQUEST_TS)
        if wait > 0:
            time.sleep(wait)
        _LAST_REQUEST_TS = time.monotonic()


def _upstox_get(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    auth: bool = False,
    http_client: httpx.Client | None = None,
) -> tuple[int, bytes]:
    headers = {"Accept": "application/json", "User-Agent": "QuantDesk/1.0"}
    if auth:
        headers["Authorization"] = f"Bearer {_get_token(required=True)}"
    url = f"{UPSTOX_BASE}{path}"

    def _do(client: httpx.Client) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(3):
            if attempt > 0:
                time.sleep(0.35 * (2**attempt))
            try:
                _throttle()
                resp = client.get(url, headers=headers, params=params)
                if resp.status_code in (401, 403):
                    # Fail fast on auth/entitlement errors; never hammer invalid credentials.
                    return resp
                if resp.status_code == 429 or resp.status_code >= 500:
                    after = resp.headers.get("Retry-After", "").strip()
                    if attempt < 2:
                        if after.isdigit():
                            time.sleep(min(float(after), 15.0))
                        continue
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
        raise ValueError(_redact(f"Upstox request failed for {path}: {last_exc}"))

    if http_client is not None:
        resp = _do(http_client)
    else:
        with httpx.Client(timeout=20.0) as client:
            resp = _do(client)
    return resp.status_code, resp.content


def _update_optional_capability(
    key: str,
    info: dict[str, Any],
    *,
    root: Path | None = None,
) -> None:
    now = datetime.now(UTC).isoformat()
    avail = bool(info.get("available", True))
    status = "AVAILABLE" if avail else "NEEDS DATA"
    verif = (
        "UNVERIFIED_PIT"
        if info.get("pit_filing_timestamp_verified") is False
        else ("VERIFIED" if avail else "UNVERIFIED")
    )
    with connect(root) as db:
        row = db.execute(
            "SELECT payload_json FROM reference_configs WHERE key='optional_datasets'"
        ).fetchone()
        cur = json.loads(row[0]) if row and row[0] else {}
        cur[key] = info
        db.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES ('optional_datasets', ?, ?)",
            [json.dumps(cur), now],
        )
        db.execute(
            "INSERT OR REPLACE INTO dataset_capabilities VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                key,
                status,
                json.dumps(info, default=str),
                str(info.get("ingested_at") or now),
                info.get("start"),
                info.get("end"),
                verif,
                now,
            ],
        )


def sync_upstox_instrument_master(
    records: list[dict[str, Any]] | None = None,
    *,
    exchange_url: str = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Ingest Upstox instrument master (or offline list) into DuckDB instruments table."""
    if records is None:
        _throttle()
        if http_client is not None:
            resp = http_client.get(exchange_url)
            resp.raise_for_status()
            raw = resp.content
        else:
            with httpx.Client(timeout=30.0) as client:
                resp = client.get(exchange_url)
                resp.raise_for_status()
                raw = resp.content
        decompressed = gzip.decompress(raw) if exchange_url.endswith(".gz") or raw[:2] == b"\x1f\x8b" else raw
        parsed = json.loads(decompressed)
    else:
        parsed = records

    count = 0
    with connect(root) as db:
        db.execute("BEGIN TRANSACTION")
        try:
            for item in parsed:
                ikey = str(item.get("instrument_key") or "").strip()
                sym = str(item.get("trading_symbol") or item.get("symbol") or "").strip()
                if not ikey or not sym:
                    continue
                seg = str(item.get("segment") or "NSE_EQ")
                exch = str(item.get("exchange") or ("MCX" if seg.startswith("MCX") else "NSE"))
                isin = item.get("isin")
                if not isin and "|" in ikey and seg in ("NSE_EQ", "BSE_EQ"):
                    cand = ikey.split("|", 1)[1]
                    if re.fullmatch(r"IN[A-Z0-9]{9}[0-9]", cand):
                        isin = cand
                db.execute(
                    "INSERT OR REPLACE INTO instruments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        ikey,
                        exch,
                        seg,
                        isin,
                        sym,
                        str(item.get("sector") or ""),
                        str(item.get("industry") or ""),
                        max(1, int(item.get("lot_size") or 1)),
                        float(item.get("multiplier") or 1.0),
                        "INR",
                        json.dumps({**item, "instrument_id": ikey, "symbol": sym, "isin": isin}, default=str),
                    ],
                )
                count += 1
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return {"ingested": count, "source": exchange_url if records is None else "inline_records"}


def resolve_isin_to_instrument_key(
    isin: str,
    *,
    segment: str = "NSE_EQ",
    root: Path | None = None,
) -> str | None:
    """Resolve ISIN to instrument_key from local instrument registry or standard Upstox EQ format."""
    clean = isin.strip().upper()
    if not re.fullmatch(r"IN[A-Z0-9]{9}[0-9]", clean):
        raise ValueError(f"Invalid ISIN: {isin!r}")
    with connect(root) as db:
        row = db.execute(
            "SELECT instrument_id FROM instruments WHERE isin=? AND segment=? LIMIT 1",
            [clean, segment],
        ).fetchone()
        if not row:
            row = db.execute(
                "SELECT instrument_id FROM instruments WHERE isin=? LIMIT 1",
                [clean],
            ).fetchone()
    if row and row[0]:
        return str(row[0])
    return f"{segment}|{clean}" if segment in ("NSE_EQ", "BSE_EQ") else None


def sync_upstox_holidays(
    *,
    target_date: str | None = None,
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch live market holidays and session timings from Upstox public API."""
    status, raw = _upstox_get("/v2/market/holidays", auth=False, http_client=http_client)
    if status != 200:
        raise ValueError(_redact(f"Upstox holidays HTTP {status}"))
    payload = json.loads(raw)
    events = payload.get("data", [])
    sha = hashlib.sha256(raw).hexdigest()
    now = datetime.now(UTC).isoformat()

    day_str = target_date or datetime.now(IST).date().isoformat()
    t_status, t_raw = _upstox_get(f"/v2/market/timings/{day_str}", auth=False, http_client=http_client)
    timings = json.loads(t_raw).get("data", []) if t_status == 200 else []

    record = {
        "source": f"{UPSTOX_BASE}/v2/market/holidays",
        "sha256": sha,
        "ingested_at": now,
        "event_count": len(events),
        "events": events,
        "timings_date": day_str,
        "timings": timings,
    }
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES ('upstox_holidays_live', ?, ?)",
            [json.dumps(record), now],
        )
    return record


def quote_upstox_charges(
    *,
    instrument_token: str,
    quantity: int,
    product: str,
    transaction_type: str,
    price: float,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Read-only order charge breakdown via Upstox /v2/charges/brokerage."""
    if product not in ("D", "I"):
        raise ValueError("product must be 'D' (delivery/carry) or 'I' (intraday)")
    if transaction_type not in ("BUY", "SELL"):
        raise ValueError("transaction_type must be BUY or SELL")
    if quantity <= 0 or price <= 0:
        raise ValueError("quantity and price must be positive")
    status, raw = _upstox_get(
        "/v2/charges/brokerage",
        params={
            "instrument_token": instrument_token,
            "quantity": int(quantity),
            "product": product,
            "transaction_type": transaction_type,
            "price": float(price),
        },
        auth=True,
        http_client=http_client,
    )
    if status != 200:
        raise ValueError(_redact(f"Upstox charges API HTTP {status}: {raw.decode('utf-8', 'ignore')[:250]}"))
    return json.loads(raw)["data"]["charges"]


def _bps(amount: float, notional: float) -> float:
    return round((amount / notional) * 10000.0, 4) if notional > 0 else 0.0


def calibrate_upstox_charges(
    *,
    equity_token: str = "NSE_EQ|INE009A01021",
    futures_token: str | None = None,
    futures_lot: int = 1,
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Calibrate Upstox delivery, intraday, and optional futures fee schedules from live API."""
    notional = 150_000.0
    del_buy = quote_upstox_charges(
        instrument_token=equity_token,
        quantity=100,
        product="D",
        transaction_type="BUY",
        price=1500.0,
        http_client=http_client,
    )
    del_sell = quote_upstox_charges(
        instrument_token=equity_token,
        quantity=100,
        product="D",
        transaction_type="SELL",
        price=1500.0,
        http_client=http_client,
    )
    del_small = quote_upstox_charges(
        instrument_token=equity_token,
        quantity=1,
        product="D",
        transaction_type="BUY",
        price=100.0,
        http_client=http_client,
    )
    intra_buy = quote_upstox_charges(
        instrument_token=equity_token,
        quantity=100,
        product="I",
        transaction_type="BUY",
        price=1500.0,
        http_client=http_client,
    )
    intra_sell = quote_upstox_charges(
        instrument_token=equity_token,
        quantity=100,
        product="I",
        transaction_type="SELL",
        price=1500.0,
        http_client=http_client,
    )
    intra_small = quote_upstox_charges(
        instrument_token=equity_token,
        quantity=10,
        product="I",
        transaction_type="BUY",
        price=100.0,
        http_client=http_client,
    )

    now_day = datetime.now(IST).date().isoformat()
    dp_plan = del_sell.get("dpPlan") or del_sell.get("dp_plan") or {}
    dp_min = float(dp_plan.get("min_expense", 20.0) or 0.0)
    dp_with_gst = round(dp_min * 1.18, 2) if dp_min > 0 else 0.0
    dp_label = dp_plan.get("name", "DP")

    schedules: dict[str, dict[str, Any]] = {
        "upstox_delivery": {
            "version": f"upstox-delivery-{now_day}",
            "effective_from": now_day,
            "basis": f"upstox_charges_api (live {dp_label} calibrated {now_day})",
            "segment": "delivery",
            "brokerage_bps": _bps(float(del_small["brokerage"]), 100.0),
            "brokerage_flat_inr": 0.0,
            "brokerage_max_inr": float(del_buy["brokerage"]),
            "stt_buy_bps": _bps(float(del_buy["taxes"]["stt"]), notional),
            "stt_sell_bps": _bps(float(del_sell["taxes"]["stt"]), notional),
            "exchange_txn_bps": _bps(float(del_buy["otherTaxes"]["transaction"]), notional),
            "sebi_bps": _bps(float(del_buy["otherTaxes"]["sebi_turnover"]), notional),
            "stamp_buy_bps": _bps(float(del_buy["taxes"]["stamp_duty"]), notional),
            "gst_rate": 0.18,
            "dp_sell_inr": dp_with_gst,
            "borrow_daily_bps": 0.0,
        },
        "upstox_intraday": {
            "version": f"upstox-intraday-{now_day}",
            "effective_from": now_day,
            "basis": f"upstox_charges_api (live calibrated {now_day})",
            "segment": "intraday",
            "brokerage_bps": _bps(float(intra_small["brokerage"]), 1000.0),
            "brokerage_flat_inr": 0.0,
            "brokerage_max_inr": float(intra_buy["brokerage"]),
            "stt_buy_bps": _bps(float(intra_buy["taxes"]["stt"]), notional),
            "stt_sell_bps": _bps(float(intra_sell["taxes"]["stt"]), notional),
            "exchange_txn_bps": _bps(float(intra_buy["otherTaxes"]["transaction"]), notional),
            "sebi_bps": _bps(float(intra_buy["otherTaxes"]["sebi_turnover"]), notional),
            "stamp_buy_bps": _bps(float(intra_buy["taxes"]["stamp_duty"]), notional),
            "gst_rate": 0.18,
            "dp_sell_inr": 0.0,
            "borrow_daily_bps": 0.0,
        },
    }

    if futures_token:
        fut_notional = float(futures_lot) * 1500.0
        fut_buy = quote_upstox_charges(
            instrument_token=futures_token,
            quantity=futures_lot,
            product="D",
            transaction_type="BUY",
            price=1500.0,
            http_client=http_client,
        )
        fut_sell = quote_upstox_charges(
            instrument_token=futures_token,
            quantity=futures_lot,
            product="D",
            transaction_type="SELL",
            price=1500.0,
            http_client=http_client,
        )
        schedules["upstox_futures"] = {
            "version": f"upstox-futures-{now_day}",
            "effective_from": now_day,
            "basis": f"upstox_charges_api (live calibrated {now_day})",
            "segment": "futures",
            "brokerage_bps": 0.0,
            "brokerage_flat_inr": float(fut_buy["brokerage"]),
            "brokerage_max_inr": float(fut_buy["brokerage"]),
            "stt_buy_bps": _bps(float(fut_buy["taxes"]["stt"]), fut_notional),
            "stt_sell_bps": _bps(float(fut_sell["taxes"]["stt"]), fut_notional),
            "exchange_txn_bps": _bps(float(fut_sell["otherTaxes"]["transaction"]), fut_notional),
            "sebi_bps": max(0.01, _bps(float(fut_sell["otherTaxes"]["sebi_turnover"]), fut_notional)),
            "stamp_buy_bps": _bps(float(fut_buy["taxes"]["stamp_duty"]), fut_notional),
            "gst_rate": 0.18,
            "dp_sell_inr": 0.0,
            "borrow_daily_bps": 0.0,
        }

    payload = {
        "calibrated_at": datetime.now(UTC).isoformat(),
        "equity_token": equity_token,
        "futures_token": futures_token,
        "schedules": schedules,
    }
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES ('upstox_charges_calibrated', ?, ?)",
            [json.dumps(payload), payload["calibrated_at"]],
        )
    return payload


def sync_upstox_vix(
    *,
    start: date,
    end: date,
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch India VIX daily OHLC candles from Upstox V3 and register as dataset + capability."""
    if end < start:
        raise ValueError("End precedes start")
    key = "NSE_INDEX|India VIX"
    path = f"/v3/historical-candle/{quote(key, safe='')}/days/1/{end.isoformat()}/{start.isoformat()}"
    status, raw = _upstox_get(path, auth=True, http_client=http_client)
    if status != 200:
        raise ValueError(_redact(f"Upstox VIX HTTP {status}: {raw.decode('utf-8', 'ignore')[:200]}"))
    received = datetime.now(UTC).isoformat()
    try:
        inspect(raw, received)
    except NoDailyCandles as exc:
        raise ValueError(f"Upstox returned zero VIX candles for {start}..{end}") from exc

    candles = json.loads(raw)["data"]["candles"]
    rows = [["INDIA_VIX", *c[:6]] for c in candles]
    frame = pd.DataFrame(rows, columns=["symbol", "timestamp", "open", "high", "low", "close", "volume"])
    target_root = Path(root) if root is not None else data.ROOT
    receipt = data.save_raw_receipt(
        raw, f"india-vix-{start}-{end}.json", provider="upstox", segment="NSE_INDEX", root=target_root
    )
    meta = data.snapshot(
        frame,
        {k: k for k in data.FIELDS},
        f"Upstox · India VIX · {start}–{end}",
        "raw",
        synthetic=False,
        provider="upstox",
        segment="NSE_INDEX",
        raw_sha256=receipt["sha256"],
    )
    _update_optional_capability(
        "india_vix",
        {
            "available": True,
            "dataset_id": meta["id"],
            "source": "upstox_v3_historical_candle",
            "start": str(start),
            "end": str(end),
            "rows": len(frame),
            "ingested_at": received,
        },
        root=target_root,
    )
    return {"dataset": meta, "rows": len(frame)}


def _parse_event_date(raw_val: str | None) -> str | None:
    if not raw_val:
        return None
    for fmt in ("%d %b %Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw_val.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _parse_ratio(ratio_text: str | None, name: str) -> tuple[float, bool, str | None]:
    lower = name.strip().lower()
    if "rights" in lower or "demerger" in lower:
        return 1.0, False, f"Unsupported action type from Upstox: {name}"
    if not ratio_text:
        return 1.0, True, None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*$", str(ratio_text))
    if not m:
        return 1.0, True, None
    a, b = float(m.group(1)), float(m.group(2))
    if b <= 0 or a <= 0:
        return 1.0, False, f"Invalid corporate action ratio {ratio_text!r}"
    if "bonus" in lower:
        # Bonus A:B means A new shares for B old shares -> total (A + B) / B
        return (a + b) / b, True, None
    if "split" in lower:
        # Split A:B (e.g. old face value A to new B, or new:old)
        return a / b if a >= b else b / a, True, None
    return 1.0, True, None


def sync_upstox_corporate_actions(
    *,
    isin: str,
    symbol: str | None = None,
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch corporate actions for an ISIN from Upstox /v2/fundamentals/{isin}/corporate-actions."""
    clean_isin = isin.strip().upper()
    if not re.fullmatch(r"IN[A-Z0-9]{9}[0-9]", clean_isin):
        raise ValueError(f"Invalid ISIN: {isin!r}")
    status, raw = _upstox_get(
        f"/v2/fundamentals/{clean_isin}/corporate-actions", auth=True, http_client=http_client
    )
    if status != 200:
        raise ValueError(_redact(f"Upstox corporate-actions HTTP {status}"))
    ingested_at = datetime.now(UTC).isoformat()
    items = json.loads(raw).get("data") or []
    iid = f"NSE_EQ|{clean_isin}"
    sym = (symbol or clean_isin).strip()
    saved: list[dict[str, Any]] = []

    with connect(root) as db:
        for item in items:
            raw_name = str(item.get("name") or "none")
            details = {d.get("name"): d.get("value") for d in (item.get("event_details") or []) if isinstance(d, dict)}
            ex_date = (
                _parse_event_date(details.get("Ex dividend date"))
                or _parse_event_date(details.get("Ex date"))
                or _parse_event_date(item.get("expiry_date"))
            )
            if not ex_date:
                continue
            ann_date = _parse_event_date(details.get("Announcement date"))
            avail = f"{ann_date}T09:00:00+05:30" if ann_date else ingested_at

            lower = raw_name.lower()
            action_type = (
                "dividend"
                if "dividend" in lower
                else "bonus"
                if "bonus" in lower
                else "split"
                if "split" in lower
                else "rights"
                if "rights" in lower
                else "demerger"
                if "demerger" in lower
                else "none"
            )
            amt = float(item.get("amount") or 0.0) if action_type == "dividend" else 0.0
            shares_per_old, supported, unsupported_reason = _parse_ratio(item.get("ratio"), raw_name)
            row = {
                "instrument_id": iid,
                "symbol": sym,
                "ex_date": ex_date,
                "available_at": avail,
                "action_type": action_type,
                "shares_per_old": shares_per_old,
                "cash_per_old": amt,
                "supported": supported,
                "unsupported_reason": unsupported_reason,
                "source": "upstox_fundamentals_corporate_actions",
            }
            db.execute(
                "INSERT OR REPLACE INTO corporate_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    row["instrument_id"],
                    row["symbol"],
                    row["ex_date"],
                    row["available_at"],
                    row["action_type"],
                    row["shares_per_old"],
                    row["cash_per_old"],
                    row["supported"],
                    row["unsupported_reason"],
                    row["source"],
                ],
            )
            saved.append(row)

    _update_optional_capability(
        "corporate_actions",
        {
            "available": len(saved) > 0,
            "source": "upstox_fundamentals_corporate_actions",
            "note": "Trailing recent corporate actions window per ISIN from Upstox API",
            "ingested_at": ingested_at,
        },
        root=root,
    )
    return {"isin": clean_isin, "count": len(saved), "actions": saved}


def sync_upstox_fundamentals(
    *,
    isin: str,
    require_statements: bool = False,
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch company ratios, statements, shareholding, and profile from Upstox Fundamentals API.

    Note: Upstox returns period strings (e.g. 'Sep 2026') without exact filing timestamps,
    so `pit_filing_timestamp_verified` is explicitly recorded as False.
    """
    clean_isin = isin.strip().upper()
    if not re.fullmatch(r"IN[A-Z0-9]{9}[0-9]", clean_isin):
        raise ValueError(f"Invalid ISIN: {isin!r}")
    endpoints = {
        "key_ratios": f"/v2/fundamentals/{clean_isin}/key-ratios",
        "annual_income": f"/v2/fundamentals/{clean_isin}/income-statement?type=consolidated&time_period=yearly&fs=true",
        "income_statement": f"/v2/fundamentals/{clean_isin}/income-statement?type=consolidated&time_period=quarterly&fs=true",
        "balance_sheet": f"/v2/fundamentals/{clean_isin}/balance-sheet?type=consolidated&time_period=yearly&fs=true",
        "cash_flow": f"/v2/fundamentals/{clean_isin}/cash-flow?type=consolidated&time_period=yearly&fs=true",
        "share_holdings": f"/v2/fundamentals/{clean_isin}/share-holdings",
        "profile": f"/v2/fundamentals/{clean_isin}/profile",
    }
    bundle: dict[str, Any] = {
        "isin": clean_isin,
        "source": "upstox_fundamentals_v2",
        "ingested_at": datetime.now(UTC).isoformat(),
        "pit_filing_timestamp_verified": False,
        "pit_warning": (
            "Upstox fundamentals provide period labels (e.g. 'Sep 2026') without exact statutory "
            "filing timestamps; historical backtests must not assume point-in-time availability."
        ),
        "sections": {},
    }
    for name, path in endpoints.items():
        status, raw = _upstox_get(path, auth=True, http_client=http_client)
        if status == 200:
            bundle["sections"][name] = json.loads(raw).get("data")
        else:
            bundle["sections"][name] = {"error_status": status}

    if require_statements:
        for key in ("annual_income", "income_statement"):
            section=bundle["sections"].get(key)
            if not isinstance(section,dict) or not section.get("income_statement"):
                raise ValueError(f"Upstox {key} unavailable for {clean_isin}. Check token and permissions. Cached statements retained.")
        with connect(root) as db:
            old=db.execute("SELECT payload_json FROM reference_configs WHERE key=?",[f"fundamentals:{clean_isin}"]).fetchone()
            if old:
                for key,value in json.loads(old[0]).get("sections",{}).items():
                    fresh=bundle["sections"].get(key)
                    if fresh is None or (isinstance(fresh,dict) and fresh.get("error_status")):
                        bundle["sections"][key]=value
                        bundle.setdefault("retained_sections",[]).append(key)

    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES (?, ?, ?)",
            [f"fundamentals:{clean_isin}", json.dumps(bundle), bundle["ingested_at"]],
        )
    _update_optional_capability(
        "fundamentals",
        {
            "available": True,
            "source": "upstox_fundamentals_v2",
            "isins": [clean_isin],
            "pit_filing_timestamp_verified": False,
            "ingested_at": bundle["ingested_at"],
        },
        root=root,
    )
    return bundle


def sync_upstox_intraday(
    *,
    instrument_key: str,
    symbol: str,
    interval_minutes: int = 5,
    start: date,
    end: date,
    root: Path | None = None,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch intraday minute candles in compliant date chunks from Upstox V3 and snapshot as Parquet."""
    if end < start:
        raise ValueError("End precedes start")
    if interval_minutes < 1 or interval_minutes > 300:
        raise ValueError("interval_minutes must be in 1..300")

    max_days = 30 if interval_minutes <= 30 else 90
    all_candles: list[list[Any]] = []
    raw_chunks: list[bytes] = []
    cur = start
    while cur <= end:
        chunk_end = min(end, cur + timedelta(days=max_days - 1))
        path = (
            f"/v3/historical-candle/{quote(instrument_key, safe='')}/minutes/"
            f"{interval_minutes}/{chunk_end.isoformat()}/{cur.isoformat()}"
        )
        status, raw = _upstox_get(path, auth=True, http_client=http_client)
        if status != 200:
            raise ValueError(_redact(f"Upstox intraday HTTP {status}: {raw.decode('utf-8', 'ignore')[:200]}"))
        chunk_candles = json.loads(raw).get("data", {}).get("candles") or []
        all_candles.extend(chunk_candles)
        raw_chunks.append(raw)
        cur = chunk_end + timedelta(days=1)

    if not all_candles:
        raise ValueError(f"Upstox returned zero intraday candles for {symbol} ({start}..{end})")

    # Deduplicate identical bar timestamps when chunk boundaries overlap
    by_ts = {str(c[0]): c for c in all_candles}
    ordered_candles = [by_ts[k] for k in sorted(by_ts)]

    rows = [[symbol, instrument_key, *c[:6], c[6] if len(c) > 6 else 0] for c in ordered_candles]
    frame = pd.DataFrame(
        rows,
        columns=["symbol", "instrument_id", "timestamp", "open", "high", "low", "close", "volume", "oi"],
    )
    target_root = Path(root) if root is not None else data.ROOT
    receipt = data.save_raw_receipt(
        b"\n".join(raw_chunks),
        f"intraday-{symbol}-{interval_minutes}m-{start}-{end}.json",
        provider="upstox",
        segment="NSE_EQ",
        root=target_root,
    )
    meta = data.snapshot(
        frame,
        {k: k for k in frame.columns},
        f"Upstox · {symbol} · {interval_minutes}m · {start}–{end}",
        "raw",
        synthetic=False,
        provider="upstox",
        segment="NSE_EQ",
        frequency=f"{interval_minutes}m",
        deduplicate_identical=True,
        raw_sha256=receipt["sha256"],
    )
    _update_optional_capability(
        "intraday_bars",
        {
            "available": True,
            "dataset_id": meta["id"],
            "frequency": f"{interval_minutes}m",
            "symbol": symbol,
            "start": str(start),
            "end": str(end),
            "ingested_at": datetime.now(UTC).isoformat(),
        },
        root=target_root,
    )
    return {"dataset": meta, "rows": len(frame)}


def probe_upstox_expired_fno(
    *,
    instrument_key: str = "NSE_INDEX|Nifty 50",
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Check whether Upstox Plus expired-F&O endpoints are entitled on the active token."""
    status, raw = _upstox_get(
        "/v2/expired-instruments/expiries",
        params={"instrument_key": instrument_key},
        auth=True,
        http_client=http_client,
    )
    if status == 200:
        data_rows = json.loads(raw).get("data") or []
        return {
            "status": "AVAILABLE",
            "instrument_key": instrument_key,
            "expiries": data_rows,
            "message": f"{len(data_rows)} historical expiries available via Upstox Plus.",
        }
    body = json.loads(raw) if raw else {}
    codes = [e.get("errorCode") or e.get("error_code") for e in (body.get("errors") or [])]
    return {
        "status": "NEEDS DATA",
        "http_status": status,
        "error_codes": codes,
        "instrument_key": instrument_key,
        "message": (
            "NEEDS DATA: expired_fno_chain requires Upstox Plus subscription (UDAPI1149)"
            if "UDAPI1149" in codes
            else f"NEEDS DATA: Upstox expired instruments unavailable (HTTP {status})"
        ),
    }


def check_local_replay_cache_health(cache_path: Path) -> int:
    if not cache_path.is_file():
        return 0
    with sqlite3.connect(cache_path) as db:
        return int(db.execute("SELECT count(*) FROM receipt").fetchone()[0])
