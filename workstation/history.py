"""Load saved Upstox candles or optionally download read-only Kite history."""

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from urllib.parse import unquote, urlparse

import httpx
import pandas as pd

from . import data


def upstox(path):
    records = []
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        for url, body, digest in db.execute("SELECT url,body,digest FROM receipt"):
            route = urlparse(url)
            if route.hostname != "api.upstox.com" or "/days/1/" not in route.path:
                continue
            if data.digest(body) != digest:
                raise ValueError("Cached Upstox receipt failed hash check")
            symbol = unquote(route.path.split("/historical-candle/")[1].split("/")[0])
            for bar in json.loads(body)["data"]["candles"]:
                records.append([symbol, *bar[:6]])
    cols = ["symbol", "timestamp", "open", "high", "low", "close", "volume"]
    return pd.DataFrame(records, columns=cols).drop_duplicates()


def kite(token, symbol, interval, start, end):
    if end < start:
        raise ValueError("End precedes start")
    # Conservative caps in calendar days, inclusive of both endpoints.
    cap = {
        "minute": 59,
        "3minute": 90,
        "5minute": 90,
        "10minute": 90,
        "15minute": 90,
        "30minute": 90,
        "60minute": 90,
        "day": 365,
    }[interval]
    folder = data.ROOT / "kite-history"
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    with httpx.Client(timeout=30) as client:
        while start <= end:
            last = min(end, start + dt.timedelta(days=cap - 1))
            cache = folder / f"{int(token)}-{interval}-{start}-{last}.json"
            if cache.exists():
                candles = json.loads(cache.read_bytes())
            else:
                auth = (
                    "token "
                    + os.environ["KITE_API_KEY"]
                    + ":"
                    + os.environ["KITE_ACCESS_TOKEN"]
                )
                for attempt in range(4):
                    time.sleep(0.35)
                    try:
                        response = client.get(
                            f"https://api.kite.trade/instruments/historical/{int(token)}/{interval}",
                            headers={"X-Kite-Version": "3", "Authorization": auth},
                            params={
                                "from": f"{start} 00:00:00",
                                "to": f"{last} 23:59:59",
                                "oi": 1,
                            },
                        )
                        if response.status_code != 429 and response.status_code < 500:
                            response.raise_for_status()
                            break
                        if attempt == 3:
                            response.raise_for_status()
                    except httpx.TransportError:
                        if attempt == 3:
                            raise
                    time.sleep(2**attempt)
                candles = response.json()["data"]["candles"]
                if (
                    candles
                    and last
                    < dt.datetime.now(
                        dt.timezone(dt.timedelta(hours=5, minutes=30))
                    ).date()
                ):
                    with tempfile.NamedTemporaryFile(
                        dir=folder, delete=False, mode="w"
                    ) as tmp:
                        json.dump(candles, tmp)
                    os.replace(tmp.name, cache)
            rows.extend(candles)
            start = last + dt.timedelta(days=1)
    cols = ["timestamp", "open", "high", "low", "close", "volume", "oi"]
    frame = pd.DataFrame(rows)
    frame.columns = cols[: len(frame.columns)]
    return frame.assign(symbol=symbol)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="source", required=True)
    sub.add_parser("upstox").add_argument("database", type=Path)
    p = sub.add_parser("kite")
    p.add_argument("instrument", type=int)
    p.add_argument("symbol")
    p.add_argument(
        "interval",
        choices=[
            "minute",
            "3minute",
            "5minute",
            "10minute",
            "15minute",
            "30minute",
            "60minute",
            "day",
        ],
    )
    p.add_argument("start", type=dt.date.fromisoformat)
    p.add_argument("end", type=dt.date.fromisoformat)
    a = parser.parse_args()
    frame = (
        upstox(a.database)
        if a.source == "upstox"
        else kite(a.instrument, a.symbol, a.interval, a.start, a.end)
    )
    if frame.empty:
        parser.exit(1, "No historical candles\n")
    print(
        json.dumps(
            data.snapshot(
                frame, {k: k for k in frame}, a.source + " history", "unknown"
            ),
            indent=2,
        )
    )
