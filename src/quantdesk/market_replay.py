"""Replay completed Upstox sessions or audit pinned historical exchange reports."""
import argparse
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from .data import universe
from .data.credentials import access_token
from .data.upstox import NoDailyCandles, inspect, instant

IST = ZoneInfo("Asia/Kolkata")
# Public archived copies of exchange-format files. Preserve publisher and mirror separately.
ARCHIVES = {
    "gold": ("kunalAgarwal35/mcx-gold-backtest", "53eab6e0f7bc628dd1817f1d6f08a2358960a828",
             "gold_bhavcopy.csv", "57e42f12c90d927739f998c8efb7a05eb9ee84cd"),
    "july02": ("LodhaJay/web-scraping-project", "2e764d07ce0d0d507e07ee9ad61f1608a2e4b734",
               "data/raw/nse_reports/Currency Derivatives/Daily/CDSett_prce_02072026.csv",
               "4e15e62c0ad8439205ea217631760cb7b7295ce7"),
    "july29": ("prakharyadav128/FNO-Research", "92fe2127f4070f6e489f794b6799ed205cc31d77",
               "data/raw/settlement/CDSett_prce_29072026.csv", "3c203e4518a176517bc174fa53929e651943182c"),
}


def read_source(db, url, token=None, local=None, blob=None):
    cached = db.execute("SELECT body, digest, received FROM receipt WHERE url=?", (url,)).fetchone()
    if cached:
        raw, previous, received = cached
    else:
        if local:
            raw = local.read_bytes()
        else:
            headers = {"Accept": "application/json" if token else "*/*"}
            if token:
                headers["User-Agent"] = "quantdesk/1.0"
                headers["Content-Type"] = "application/json"
                headers["Authorization"] = "Bearer " + token
            with urlopen(Request(url, headers=headers), timeout=20) as response:
                raw = response.read(16_000_001)
        if len(raw) > 16_000_000:
            raise ValueError("Source exceeds download limit")
        received = datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(raw).hexdigest()
    if cached and previous != digest:
        raise ValueError("Corrupt cached receipt")
    if blob and hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != blob:
        raise ValueError("Archived bytes do not match pinned Git blob")
    if token:
        inspect(raw, received)
    with db:
        db.execute("INSERT OR IGNORE INTO receipt VALUES(?,?,?,?)", (url, raw, digest, received))
    return raw, dict(source=url, sha256=digest, received_at=received)


def replay(rows, lookback):
    """Research diagnostic in quoted units, using the prior observed closes only."""
    if lookback < 1 or len(rows) < lookback + 2:
        raise ValueError("Insufficient observations for lookback")
    history = []
    signals = []
    skipped = 0
    for day, opening, closing, volume in sorted(rows):
        if volume <= 0:
            skipped += 1
            history.clear()
            continue
        if not all(p.is_finite() and p > 0 for p in (opening, closing)):
            raise ValueError(f"Invalid traded price on {day}")
        if len(history) > lookback and history[-1][1] > history[-lookback-1][1]:
            signals.append(dict(signal_date=str(history[-1][0]), session=str(day),
                                open=str(opening), close=str(closing), points=str(closing-opening)))
        history.append((day, closing))
    return dict(method="Prior close above close N observations earlier; next observed open to close",
                lookback=lookback, first=str(min(r[0] for r in rows)), last=str(max(r[0] for r in rows)),
                observations=len(rows), zero_volume_sessions=skipped, signals=signals,
                gross_price_points=str(sum((Decimal(s["points"]) for s in signals), Decimal(0))),
                measurement="Historical bar diagnostic before costs; no fill or margin evidence")


def archive_report(db, folder, lookback):
    receipts, marks, bars = {}, [], []
    seen = set()
    for name, (repo, rev, path, blob) in ARCHIVES.items():
        url = f"https://raw.githubusercontent.com/{repo}/{rev}/{quote(path)}"
        local = folder / Path(path).name if folder else None
        raw, receipts[name] = read_source(db, url, local=local, blob=blob)
        records = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        if name == "gold":
            for row in records:
                if (row["Symbol"].strip(), row["ExpiryDate"], row["InstrumentName"]) != ("GOLD","05DEC2025","FUTCOM"):
                    raise ValueError("Unexpected MCX contract")
                day = date.fromisoformat(row["Date"])
                if day in seen or day > date(2025,12,5):
                    raise ValueError("Duplicate or post-expiry session")
                seen.add(day)
                bars.append((day, Decimal(row["Open"]), Decimal(row["Close"]), int(row["Volume"])))
        else:
            selected = [r for r in records if (r["INSTRUMENT"], r["UNDERLYING"], r["EXPIRY DATE"]) ==
                        ("FUTCUR", "USDINR", "27-AUG-2026")]
            if len(selected) != 1:
                raise ValueError("Expected exactly one USDINR settlement")
            marks.append((selected[0]["DATE"], Decimal(selected[0]["MTM SETTLEMENT PRICE"])))
    return dict(receipts=receipts, mcx_gold_dec_2025=replay(bars, lookback),
                nse_usdinr_aug_2026=dict(marks=[(d,str(p)) for d,p in marks],
                    one_long_lot_change_inr=str((marks[1][1]-marks[0][1])*1000),
                    coverage="Two settlement observations; intermediate daily marks unavailable"))


def upstox_report(db, keys, start, end, lookback):
    if not date.fromisoformat(start) <= date.fromisoformat(end) < datetime.now(IST).date():
        raise ValueError("Supply a completed date range")
    token = access_token()
    if not token:
        raise ValueError("Run python3 results.py --save-token or set UPSTOX_ACCESS_TOKEN")
    if lookback < 1:
        raise ValueError("Lookback must be positive")
    result = {}
    for key in dict.fromkeys(keys):
        segment, separator, identifier = key.partition("|")
        if segment not in ("NSE_EQ","NSE_CD","MCX_FO") or not separator or not identifier:
            raise ValueError("Expected a listed NSE_EQ, NSE_CD or MCX_FO instrument key")
        url = f"https://api.upstox.com/v3/historical-candle/{quote(key,safe='')}/days/1/{end}/{start}"
        try:
            raw, receipt = read_source(db, url, token=token)
        except NoDailyCandles:
            result[key] = dict(status="no_candles", observations=0, start=start, end=end)
            continue
        rows = []
        for c in json.loads(raw)["data"]["candles"]:
            day = instant(c[0]).astimezone(IST).date()
            if not start <= day.isoformat() <= end:
                raise ValueError("Candle outside requested interval")
            rows.append((day, Decimal(str(c[1])), Decimal(str(c[4])), c[5]))
        if len(rows) < lookback + 2:
            result[key] = dict(status="short_history", observations=len(rows), receipt=receipt)
        else:
            result[key] = dict(receipt=receipt, replay=replay(rows, lookback))
    return result


def selected_keys(args):
    if args.keys and (args.industry or args.nifty200):
        raise ValueError("Choose explicit keys or a Nifty 200 selection")
    if args.keys:
        return args.keys
    if not (args.industry or args.nifty200):
        raise ValueError("Supply keys, --industry, or --nifty200")
    # Use a real locally observed snapshot. Never label a current list as historic membership.
    path = args.universe_db.resolve()
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as universe_db:
        with tempfile.SpooledTemporaryFile(mode="w+", newline="") as stream:
            universe.export(universe_db, "official", stream)
            stream.seek(0)
            records = list(csv.DictReader(stream))
    members = [r for r in records if not args.industry or
               r["industry"].casefold() == args.industry.casefold()]
    if not members:
        raise ValueError("Industry absent from observed official snapshot")
    return [r["instrument_key"] for r in members]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, default=Path("private-data/market-replay.sqlite"))
    cli.add_argument("--lookback", type=int, default=5)
    sub = cli.add_subparsers(dest="mode", required=True)
    sub.add_parser("archive").add_argument("--files", type=Path, help="Directory of the three pinned source files")
    live = sub.add_parser("upstox")
    live.add_argument("start")
    live.add_argument("end")
    live.add_argument("keys", nargs="*", help="Explicit instrument keys from the dated master or universe export")
    live.add_argument("--industry", help="Industry in your latest official Nifty 200 snapshot")
    live.add_argument("--nifty200", action="store_true")
    live.add_argument("--universe-db", type=Path, default=Path("private-data/nifty200.sqlite"))
    args = cli.parse_args()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(args.db)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS receipt(url TEXT PRIMARY KEY, body BLOB, digest TEXT, received TEXT)")
        report = (archive_report(db, args.files, args.lookback) if args.mode == "archive" else
                  upstox_report(db, selected_keys(args), args.start, args.end, args.lookback))
        if args.mode == "upstox" and (args.industry or args.nifty200):
            report = dict(selection="Latest locally observed Nifty 200 snapshot, fixed basket",
                          industry=args.industry, instruments=report)
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        sys.exit(f"Replay unavailable: {exc}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
