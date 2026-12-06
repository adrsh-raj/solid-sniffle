"""Collect Nifty 200 observations and export an offline Upstox watchlist."""
import argparse
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

OFFICIAL = "https://www.niftyindices.com/IndexConstituent/ind_nifty200list.csv"
BLOB = "ee0a8df904ff9941b6698834b306dec08abdc650"
SEED = f"https://api.github.com/repos/sac-1999/trading/git/blobs/{BLOB}"
FIELDS = ("Company Name", "Industry", "Symbol", "Series", "ISIN Code")
IST = ZoneInfo("Asia/Kolkata")


def parse(raw):
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
    if not set(FIELDS).issubset(reader.fieldnames or ()):
        raise ValueError("Unexpected constituent file header")
    rows = []
    symbols, isins = set(), set()
    for line in reader:
        name, industry, symbol, series, isin = [(line[k] or "").strip() for k in FIELDS]
        if not all((name, industry, symbol, series)) or not re.fullmatch(r"IN[A-Z0-9]{9}[0-9]", isin):
            raise ValueError("Incomplete or invalid constituent")
        if symbol in symbols or isin in isins:
            raise ValueError("Duplicate symbol or ISIN")
        symbols.add(symbol)
        isins.add(isin)
        rows.append((name, industry, symbol, series, isin))
    if len(rows) != 200:
        raise ValueError(f"Expected 200 constituents, received {len(rows)}")
    return rows


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=35)
    db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS payload(digest TEXT PRIMARY KEY, raw BLOB NOT NULL);
        CREATE TABLE IF NOT EXISTS member(
            digest TEXT REFERENCES payload, name TEXT, industry TEXT, symbol TEXT,
            series TEXT, isin TEXT, PRIMARY KEY(digest, isin));
        CREATE TABLE IF NOT EXISTS observation(
            feed TEXT, observed REAL, url TEXT, digest TEXT REFERENCES payload,
            PRIMARY KEY(feed, observed));
        CREATE TABLE IF NOT EXISTS attempt(feed TEXT PRIMARY KEY, started REAL);
    """)
    return db


def fetch(url):
    req = Request(url, headers={"User-Agent": "Quantdesk/1.0", "Accept":
                  "application/vnd.github.raw+json" if url == SEED else "text/csv"})
    with urlopen(req, timeout=20) as response:
        raw = response.read(512001)
    if len(raw) > 512000:
        raise ValueError("Constituent file exceeds size limit")
    return raw


def latest(db, feed):
    return db.execute("SELECT observed,digest FROM observation WHERE feed=? "
                      "ORDER BY observed DESC LIMIT 1", (feed,)).fetchone()


def sync(db, feed, loader=fetch, clock=time.time):
    url = SEED if feed == "seed" else OFFICIAL
    now = clock()
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = latest(db, feed)
        if previous and (feed == "seed" or now - previous[0] < 86400):
            return "cached", previous
        attempt = db.execute("SELECT started FROM attempt WHERE feed=?", (feed,)).fetchone()
        if attempt and now - attempt[0] < 3600:
            raise ValueError("Previous request within one hour; use export for offline access")
        db.execute("INSERT OR REPLACE INTO attempt VALUES(?,?)", (feed, now))
    bundled = Path(__file__).resolve().parents[3] / "data/nifty200-seed.csv"
    raw = bundled.read_bytes() if feed == "seed" and loader is fetch and bundled.is_file() else loader(url)
    if feed == "seed":
        header = f"blob {len(raw)}\0".encode()
        if hashlib.sha1(header + raw).hexdigest() != BLOB:
            raise ValueError("Mirror does not match pinned Git object")
    rows = parse(raw)
    digest = hashlib.sha256(raw).hexdigest()
    observed = clock()
    with db:
        db.execute("INSERT OR IGNORE INTO payload VALUES(?,?)", (digest, raw))
        db.executemany("INSERT OR IGNORE INTO member VALUES(?,?,?,?,?,?)",
                       ((digest, *row) for row in rows))
        db.execute("INSERT INTO observation VALUES(?,?,?,?)", (feed, observed, url, digest))
    return "collected", (observed, digest)


def export(db, feed, stream, day=None):
    snapshots = db.execute("SELECT observed,digest,url FROM observation WHERE feed=? "
                           "ORDER BY observed DESC", (feed,))
    for timestamp, digest, url in snapshots:
        observed = datetime.fromtimestamp(timestamp, timezone.utc)
        if day is None or (feed == "official" and observed.astimezone(IST).date().isoformat() == day):
            break
    else:
        raise ValueError("No matching observation. Seed data has no verified membership date.")
    writer = csv.writer(stream)
    writer.writerow(("name", "industry", "symbol", "series", "isin", "instrument_key",
                     "feed", "observed_at", "source", "sha256"))
    for row in db.execute("SELECT name,industry,symbol,series,isin FROM member "
                          "WHERE digest=? ORDER BY symbol", (digest,)):
        writer.writerow((*row, "NSE_EQ|" + row[-1], feed, observed.isoformat(), url, digest))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("sync", "export"))
    p.add_argument("--db", default="private-data/nifty200.sqlite")
    p.add_argument("--feed", choices=("official", "seed"), default="official")
    p.add_argument("--day", help="Export observations collected on this IST date (YYYY-MM-DD)")
    args = p.parse_args()
    if args.day and args.command != "export":
        p.error("--day applies to export only")
    db = connect(args.db)
    try:
        if args.command == "sync":
            status, (ts, digest) = sync(db, args.feed)
            print(json.dumps(dict(status=status, feed=args.feed, members=200, sha256=digest,
                                  observed_at=datetime.fromtimestamp(ts, timezone.utc).isoformat())))
        else:
            export(db, args.feed, sys.stdout, args.day)
    except (ValueError, OSError, sqlite3.Error) as exc:
        p.exit(1, f"{exc}\n")
    finally:
        db.close()


if __name__ == "__main__":
    main()
