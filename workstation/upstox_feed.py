"""Real daily Upstox candles and dated constituent/contract selection."""

import gzip
import json
import sqlite3
import tempfile
import time
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from src.quantdesk.data.credentials import access_token
from src.quantdesk.data.universe import parse
from src.quantdesk.data.upstox import NoDailyCandles, inspect
from src.quantdesk.market_replay import read_source

from . import data
from .data_layer.upstox_institutional import (
    calibrate_upstox_charges,
    probe_upstox_expired_fno,
    quote_upstox_charges,
    resolve_isin_to_instrument_key,
    sync_upstox_corporate_actions,
    sync_upstox_fundamentals,
    sync_upstox_holidays,
    sync_upstox_instrument_master,
    sync_upstox_intraday,
    sync_upstox_vix,
)

router = APIRouter(prefix="/api/upstox")
BASKETS = {
    "Nifty 50": ("nifty50", 50),
    "Nifty 200": ("nifty200", 200),
    "Nifty Midcap 150": ("niftymidcap150", 150),
    "Nifty Smallcap 50": ("niftysmallcap50", 50),
    "Nifty Smallcap 100": ("niftysmallcap100", 100),
    "Nifty Smallcap 250": ("niftysmallcap250", 250),
    "Nifty 500": ("nifty500", 500),
}
SEGMENTS = {
    "Commodity futures": "MCX_FO",
    "Currency futures": "NCD_FO",
    "Index levels": "NSE_INDEX",
}
IST = ZoneInfo("Asia/Kolkata")
fetching = Lock()
CACHE = Path("private-data/market-replay.sqlite")


def public_source(label, urls, decode):
    folder = data.ROOT / "catalogs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (date.today().isoformat() + "-" + label + ".json")
    if path.exists():
        return json.loads(path.read_bytes())
    errors = []
    for url in urls:
        try:
            with urlopen(
                Request(url, headers={"User-Agent": "QuantDesk/1.0"}), timeout=30
            ) as res:
                raw = res.read(32_000_001)
            if len(raw) > 32_000_000:
                raise ValueError("Catalog exceeds size limit")
            items = decode(raw)
            result = {
                "items": items,
                "source": url,
                "observed": datetime.now(UTC).isoformat(),
                "sha256": data.digest(raw),
            }
            with tempfile.NamedTemporaryFile(dir=folder, mode="w", delete=False) as out:
                json.dump(result, out)
            Path(out.name).replace(path)
            return result
        except (OSError, ValueError, KeyError) as exc:
            errors.append(str(exc))
    raise ValueError("Market catalog unavailable: " + " / ".join(errors))


def catalog(group):
    if group in BASKETS:
        slug, count = BASKETS[group]
        filename = f"ind_{slug}list.csv"
        urls = [
            f"https://nsearchives.nseindia.com/content/indices/{filename}",
            f"https://www.niftyindices.com/IndexConstituent/{filename}",
        ]

        def members(raw):
            return [
                {"key": "NSE_EQ|" + isin, "label": symbol, "industry": industry}
                for _, industry, symbol, _, isin in parse(raw, count)
            ]

        return public_source(slug, urls, members)
    if group not in SEGMENTS:
        raise ValueError("Unknown market selection")

    def contracts(raw):
        rows = json.loads(gzip.decompress(raw))
        return sorted(
            [
                {
                    "key": r["instrument_key"],
                    "label": r["trading_symbol"],
                    "industry": "",
                    "expiry": r.get("expiry"),
                    "lot_size": r.get("lot_size"),
                }
                for r in rows
                if (
                    r["segment"] == "NSE_INDEX"
                    if group == "Index levels"
                    else r["segment"]
                    in (
                        {"MCX_FO"}
                        if group == "Commodity futures"
                        else {"NCD_FO", "NSE_CD", "BCD_FO", "BSE_CD"}
                    )
                    and r["instrument_type"] == "FUT"
                )
            ],
            key=lambda r: r["label"],
        )

    return public_source(
        SEGMENTS[group],
        [
            "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
        ],
        contracts,
    )


@router.get("/groups")
def groups():
    return {"baskets": list(BASKETS), "markets": list(SEGMENTS)}


@router.get("/catalog")
def choices(group: str):
    return catalog(group)


class Selection(BaseModel):
    group: str
    industry: str = ""
    key: str = ""
    start: date
    end: date


def collect(req):
    if (
        not req.start <= req.end < datetime.now(IST).date()
        or (req.end - req.start).days > 3649
    ):
        raise ValueError("Select completed dates covering at most ten years")
    source = catalog(req.group)
    items = [
        i
        for i in source["items"]
        if (not req.key or i["key"] == req.key)
        and (not req.industry or i["industry"] == req.industry)
    ]
    if not items or (req.group in SEGMENTS and len(items) != 1):
        raise ValueError("Select a listed instrument or a nonempty equity basket")
    token = access_token()
    rows = []
    missing = []
    receipts = []
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(CACHE, timeout=30) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS receipt(url TEXT PRIMARY KEY,body BLOB,digest TEXT,received TEXT)"
        )
        for item in items:
            key = item["key"]
            url = f"https://api.upstox.com/v3/historical-candle/{quote(key, safe='')}/days/1/{req.end}/{req.start}"
            cached = db.execute("SELECT 1 FROM receipt WHERE url=?", (url,)).fetchone()
            if not cached and not token:
                raise ValueError(
                    "Save your Upstox token locally with python3 results.py --save-token"
                )
            try:
                if not cached:
                    time.sleep(0.35)
                raw, receipt = read_source(db, url, token=token or None)
                validated = inspect(raw, receipt["received_at"])
                if (
                    validated.sessions[0] < req.start
                    or validated.sessions[-1] > req.end
                ):
                    raise ValueError("Candle outside requested dates")
            except NoDailyCandles:
                missing.append(item["label"])
                continue
            except HTTPError as exc:
                raise ValueError(
                    f"Upstox HTTP {exc.code} for {item['label']}; completed receipts are cached"
                ) from exc
            except OSError as exc:
                raise ValueError(
                    f"Upstox connection failed for {item['label']}: {exc}"
                ) from exc
            receipts.append(
                {"key": key, "label": item["label"], "sha256": receipt["sha256"]}
            )
            for bar in json.loads(raw)["data"]["candles"]:
                symbol = (
                    item["label"]
                    if req.group in BASKETS
                    else f"{item['label']} ({key})"
                )
                rows.append([symbol, *bar[:6], bar[6] if len(bar) > 6 else None])
    if not rows:
        raise ValueError(
            "Upstox returned zero daily candles for the selection and date range"
        )
    frame = pd.DataFrame(
        rows,
        columns=["symbol", "timestamp", "open", "high", "low", "close", "volume", "oi"],
    )
    if frame.oi.isna().any():
        frame.drop(columns="oi", inplace=True)
    name = f"Upstox · {req.group} · {req.key or req.industry or 'all members'} · {req.start}–{req.end}"
    adj_basis = "vendor-adjusted" if req.group in BASKETS else "raw"
    meta = data.snapshot(
        frame,
        {k: k for k in frame},
        name,
        adj_basis,
        provider="upstox",
        segment=SEGMENTS.get(req.group, "NSE_EQ"),
        frequency="1d",
        deduplicate_identical=True,
    )
    manifest = {
        "selection": req.model_dump(mode="json"),
        "catalog": {k: v for k, v in source.items() if k != "items"},
        "requested": len(items),
        "received": len(receipts),
        "missing": missing,
        "receipts": receipts,
        "dataset": meta["id"],
    }
    folder = data.ROOT / "upstox-manifests"
    folder.mkdir(exist_ok=True)
    raw = json.dumps(manifest, sort_keys=True).encode()
    (folder / (data.digest(raw) + ".json")).write_bytes(raw)
    return {
        "dataset": meta, "received": len(receipts), "requested": len(items), "missing": missing
    }


@router.post("/fetch")
def fetch(req: Selection):
    if not fetching.acquire(blocking=False):
        raise HTTPException(409, "Another fetch is active")
    try:
        return collect(req)
    finally:
        fetching.release()


class VixSyncRequest(BaseModel):
    start: date
    end: date


class IsinSyncRequest(BaseModel):
    isin: str
    symbol: str | None = None


class IntradaySyncRequest(BaseModel):
    instrument_key: str
    symbol: str
    interval_minutes: int = Field(5, ge=1, le=300)
    start: date
    end: date


class ChargeCalibrateRequest(BaseModel):
    equity_token: str = "NSE_EQ|INE009A01021"
    futures_token: str | None = None
    futures_lot: int = Field(1, ge=1)


@router.post("/holidays/sync")
def holidays_sync(target_date: str | None = Query(None)):
    return sync_upstox_holidays(target_date=target_date, root=data.ROOT)


@router.get("/charges/quote")
def charges_quote(
    instrument_token: str = Query(...),
    quantity: int = Query(..., gt=0),
    product: str = Query("D"),
    transaction_type: str = Query("BUY"),
    price: float = Query(..., gt=0),
):
    return quote_upstox_charges(
        instrument_token=instrument_token,
        quantity=quantity,
        product=product,
        transaction_type=transaction_type,
        price=price,
    )


@router.post("/charges/sync")
def charges_sync(req: ChargeCalibrateRequest):
    return calibrate_upstox_charges(
        equity_token=req.equity_token,
        futures_token=req.futures_token,
        futures_lot=req.futures_lot,
        root=data.ROOT,
    )


@router.post("/vix/sync")
def vix_sync(req: VixSyncRequest):
    return sync_upstox_vix(start=req.start, end=req.end, root=data.ROOT)


@router.post("/corporate-actions/sync")
def corporate_actions_sync(req: IsinSyncRequest):
    return sync_upstox_corporate_actions(isin=req.isin, symbol=req.symbol, root=data.ROOT)


@router.post("/fundamentals/sync")
def fundamentals_sync(req: IsinSyncRequest):
    return sync_upstox_fundamentals(isin=req.isin, root=data.ROOT)


@router.post("/intraday/sync")
def intraday_sync(req: IntradaySyncRequest):
    return sync_upstox_intraday(
        instrument_key=req.instrument_key,
        symbol=req.symbol,
        interval_minutes=req.interval_minutes,
        start=req.start,
        end=req.end,
        root=data.ROOT,
    )


@router.get("/expired-fno/status")
def expired_fno_status(instrument_key: str = Query("NSE_INDEX|Nifty 50")):
    return probe_upstox_expired_fno(instrument_key=instrument_key)


class InstrumentMasterRequest(BaseModel):
    exchange_url: str = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"


@router.post("/instruments/sync")
def instruments_sync(req: InstrumentMasterRequest):
    return sync_upstox_instrument_master(exchange_url=req.exchange_url, root=data.ROOT)


@router.get("/instruments/resolve/{isin}")
def resolve_isin(isin: str, segment: str = Query("NSE_EQ")):
    key = resolve_isin_to_instrument_key(isin, segment=segment, root=data.ROOT)
    return {"isin": isin.strip().upper(), "segment": segment, "instrument_key": key}
