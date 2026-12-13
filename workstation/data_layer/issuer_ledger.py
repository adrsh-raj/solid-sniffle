"""NSE issuer releases, original XBRL evidence and same-session raw price repairs."""

import argparse
import gzip
import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import xml.etree.ElementTree as ET
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import duckdb
import httpx

from .nse_evidence import bars, bhav, fetch

IST = ZoneInfo("Asia/Kolkata")
API = {
    "shp": "corporate-share-holdings-master?index=equities",
    "res": "corporates-financial-results?index=equities&period=Quarterly",
    "ann": "corporate-announcements?index=equities",
}
ALIASES = {
    "TMPV": ("TATAMOTORS", "INE155A01022"),
    "INDUSTOWER": ("INFRATEL", "INE121J01017"),
    "SAMMAANCAP": ("IBULHSGFIN", "INE148I01020"),
}
XML = r"https://nsearchives\.nseindia\.(?:in|com)/corporate/xbrl/[a-zA-Z0-9_.-]+\.xml"


def stamp(value):
    if not value:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=IST)
        except ValueError:
            pass
    return None


def numeric(v):
    try:
        n = float(v)
        if math.isfinite(n):
            return n
    except (TypeError, ValueError):
        pass
    return None


def digest(b):
    return hashlib.sha256(b).hexdigest()


def parse_document(raw, symbol, period, kind, start=None):
    """Select company-wide contexts for the reported period. No segment or YTD totals."""
    if len(raw) > 5000000 or b"<!DOCTYPE" in raw.upper():
        raise ValueError("Unsupported XML")
    root = ET.fromstring(raw)

    def tags(tag):
        return root.findall("{*}" + tag)

    if {e.text for e in tags("Symbol")} != {symbol}:
        raise ValueError("Unmatched filing symbol")
    contexts = set()
    for e in tags("context"):
        p = e.find("{*}period")
        if p is None:
            continue
        if kind == "shp":
            if (
                e.get("id") in ("ShareholdingPatternI", "ShareholdingPattern_ContextI")
                and p.findtext("{*}instant") == period
            ):
                contexts.add(e.get("id"))
        elif (
            e.get("id") == "OneD"
            and start
            and p.findtext("{*}startDate") == start
            and p.findtext("{*}endDate") == period
            and e.find("{*}scenario") is None
            and e.find(".//{*}segment") is None
            and 79
            <= (date.fromisoformat(period) - date.fromisoformat(start)).days
            <= 99
        ):
            contexts.add(e.get("id"))

    # Some older NSE exports omit the OneD context declaration, but include
    # both explicit reporting dates as facts on the same quarterly context.
    if (
        kind == "res"
        and start
        and not any(c.get("id") == "OneD" for c in tags("context"))
    ):

        def dates(tag):
            return {v.text for v in tags(tag) if v.get("contextRef") == "OneD"}

        if (
            dates("DateOfStartOfReportingPeriod") == {start}
            and dates("DateOfEndOfReportingPeriod") == {period}
            and 79
            <= (date.fromisoformat(period) - date.fromisoformat(start)).days
            <= 99
        ):
            contexts.add("OneD")

    def field(tag, unit):
        values = {
            numeric(e.text)
            for e in tags(tag)
            if e.get("contextRef") in contexts and e.get("unitRef", "").lower() in unit
        }
        return values.pop() if len(values) == 1 else None

    if kind == "shp":
        shares = field("NumberOfShares", ("shares", "share", "number", "pure"))
        if not shares or not shares.is_integer() or not 0 < shares < 1e15:
            raise ValueError("Missing total shares")
        return int(shares), None, None, None
    return (
        None,
        field("RevenueFromOperations", ("inr",)),
        field("ProfitLossForPeriod", ("inr",)),
        field(
            "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
            ("inrpershare",),
        ),
    )


def classify(label):
    for key, pattern in [
        ("dividend", "dividend"),
        ("split", "split|sub.division"),
        ("bonus", "bonus"),
        ("buyback", "buy.back|buyback"),
        ("merger", "merger|amalgamation|scheme of arrangement"),
        ("rights", "rights issue"),
        ("insider", "insider trading"),
        ("earnings", "financial result"),
        ("capital", "allotment of securities"),
    ]:
        if re.search(pattern, label or "", re.IGNORECASE):
            return key
    return "other"


def release(folder, kind, sym, r, url):
    if r.get("symbol") != sym:
        raise ValueError("Wrong symbol")
    key = r.get({"shp": "recordId", "ann": "seq_id", "res": "seqNumber"}[kind])
    when = max(
        (
            v
            for v in (
                stamp(r.get(k))
                for k in (
                    "systemDate",
                    "broadcastDate",
                    "exchdisstime",
                    "broadCastDate",
                    "an_dt",
                    "revisedDate",
                    "revisionDate",
                )
            )
            if v
        ),
        default=None,
    )
    if not sym or not when or not key or when > datetime.now(IST):
        raise ValueError("No dated disclosure")
    if (
        kind == "shp"
        and r.get("revisedData") == "Y"
        and not (stamp(r.get("revisedDate")) or stamp(r.get("revisionDate")))
    ):
        raise ValueError("Unknown revision time")
    end = stamp(r.get("date") or r.get("toDate")) if kind != "ann" else when
    if not end or end.date() > when.date():
        raise ValueError("Invalid reporting period")
    period = end.date().isoformat()
    label = (
        r.get("desc")
        if kind == "ann"
        else ("Shareholding" if kind == "shp" else r.get("consolidated"))
    )
    link = r.get("xbrl") or r.get("attchmntFile") or ""
    if not re.match(
        r"^https://(?:nsearchives|archives|www)\.nseindia\.(?:in|com)/", link
    ) or link.endswith("/-"):
        link = url
    prom, pub = (numeric(r.get(k)) for k in ("pr_and_prgrp", "public_val"))
    if (
        any(v is not None and not 0 <= v <= 100 for v in (prom, pub))
        or (pub or 0) + (prom or 0) > 100.1
    ):
        raise ValueError("Invalid ownership")
    shares = sales = profit = eps = sha = None
    quality = "metadata"
    xml = folder / (digest(link.encode()) + ".xml.gz")
    if kind in ("shp", "res") and re.fullmatch(XML, link) and xml.is_file():
        try:
            with gzip.open(xml) as f:
                raw = f.read(5000001)
            sha = digest(raw)
            start = stamp(r.get("fromDate"))
            shares, sales, profit, eps = parse_document(
                raw, sym, period, kind, str(start.date()) if start else None
            )
            quality = (
                "parsed"
                if any(v is not None for v in (shares, sales, profit, eps))
                else "no matching fields"
            )
        except (ValueError, ET.ParseError, EOFError, OSError):
            quality = "unmatched XML"
    return (
        kind,
        sym,
        str(key),
        r.get("sm_isin") or r.get("isin"),
        period,
        when.isoformat(),
        label,
        classify(label) if kind == "ann" else kind,
        prom,
        pub,
        shares,
        sales,
        profit,
        eps,
        link,
        sha,
        quality,
    )


def repair(root, db, online):
    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as f:
        pairs = f.execute(
            "select day,symbol from panel where closing is null or origin like 'NSE raw%' order by day"
        ).fetchall()
    days = sorted({d for d, s in pairs if d <= date(2024, 7, 5)})
    if online and days:
        fetch(root, [bhav(d) for d in days])
    for day in days:
        file, url = bhav(day)
        p = root / "nse-evidence" / file
        if not p.exists():
            continue
        raw = p.read_bytes()
        records = {v[1]: v for v in bars(raw, day)}
        for d, s in pairs:
            if day != d:
                continue
            old, isin = ALIASES.get(s, (None, None))
            row = records.get(s)
            if not row and old in records and records[old][2] == isin:
                row = records[old]
            if not row:
                continue
            _, ticker, code, o, h, l, c, v = row
            if (
                all(map(math.isfinite, [o, h, l, c, v]))
                and 0 < l <= min(o, c) <= max(o, c) <= h
                and v >= 0
            ):
                db.execute(
                    "insert or ignore into repairs values(?,?,?,?,?,?,?,?,?)",
                    (str(d), s, ticker, code, o, c, v, url, digest(raw)),
                )


def build(root, online=False, daily=False):
    folder = root / "issuer-source"
    path = root / "issuers.sqlite"
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        target = Path(tmp) / path.name
        with closing(sqlite3.connect(target)) as db:
            if path.exists():
                with closing(sqlite3.connect(path)) as old:
                    old.backup(db)
            db.executescript("""
   create table if not exists filings(kind,symbol,record_id,reported_isin,period,available_at,label,category,promoter_pct,public_pct,shares,revenue_inr,profit_inr,basic_eps_inr,url,xml_sha256,quality,primary key(kind,symbol,record_id,available_at));
   create index if not exists issuer_time on filings(symbol,kind,available_at);
   create table if not exists sources(file primary key,url,received,sha256,accepted,rejected);
   create table if not exists repairs(day,symbol,ticker,isin,opening,closing,volume,url,sha256,primary key(day,symbol));
   """)
            for p in sorted(folder.glob("*-recent.json.gz" if daily else "*.json.gz")):
                kind, sym = p.name[:-8].split("-", 1)
                raw = gzip.decompress(p.read_bytes())
                data = json.loads(raw)
                good = bad = 0
                for r in data["rows"]:
                    try:
                        row = release(
                            folder,
                            kind,
                            r.get("symbol") if sym == "recent" else sym,
                            r,
                            data["url"],
                        )
                    except ValueError:
                        bad += 1
                        continue
                    db.execute(
                        """insert into filings values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) on conflict do update set shares=excluded.shares,revenue_inr=excluded.revenue_inr,profit_inr=excluded.profit_inr,basic_eps_inr=excluded.basic_eps_inr,xml_sha256=excluded.xml_sha256,quality=excluded.quality where filings.quality!='parsed' and excluded.quality='parsed' and filings.url=excluded.url""",
                        row,
                    )
                    good += 1
                db.execute(
                    "insert or replace into sources values(?,?,?,?,?,?)",
                    (p.name, data["url"], data["received"], digest(raw), good, bad),
                )
            if not daily:
                repair(root, db, online)
            db.commit()
        os.replace(target, path)


def read(root, symbol=None, at=None, limit=12):
    path = Path(root) / "issuers.sqlite"
    if not path.exists():
        return {}
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if not symbol:
            return {
                "coverage": [
                    dict(r)
                    for r in db.execute(
                        "select kind,count(*) records,count(distinct symbol) symbols,min(period) first_period,max(period) last_period,count(shares) share_counts,count(basic_eps_inr) eps_values,count(revenue_inr) revenues from filings group by kind"
                    )
                ],
                "repairs": db.execute("select count(*) from repairs").fetchone()[0],
                "rejected": db.execute("select sum(rejected) from sources").fetchone()[
                    0
                ],
            }
        cutoff = (at or datetime.now(IST)).astimezone(IST).isoformat()

        def query(predicate):
            return [
                dict(r)
                for r in db.execute(
                    f"select * from filings where symbol=? and available_at<=? and {predicate} order by available_at desc,record_id desc limit ?",
                    (symbol, cutoff, limit),
                )
            ]

        return {
            "ownership": query("kind='shp'"),
            "results": query("kind='res' and quality='parsed'"),
            "disclosures": query("kind='ann' and category!='other'"),
            "latest": query("kind='ann'"),
        }


def archive_response(folder, url, payload, received, kind):
    """Preserve exact payload once and record each retrieval separately."""
    store = folder / "bronze"
    store.mkdir(exist_ok=True)
    sha = digest(payload)
    target = store / (sha + ".gz")
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=store, delete=False) as f:
            f.write(gzip.compress(payload, compresslevel=2))
        try:
            os.link(f.name, target)
        except FileExistsError:
            pass
        finally:
            os.unlink(f.name)
    with closing(sqlite3.connect(store / "manifest.sqlite", timeout=20)) as db, db:
        db.execute(
            "create table if not exists receipts(url,received,sha256,kind,primary key(url,received,sha256))"
        )
        db.execute(
            "insert or ignore into receipts values(?,?,?,?)", (url, received, sha, kind)
        )
    return sha


def preserve_cache(folder):
    """Existing JSON is a normalized envelope, never relabel it as a raw reply."""
    for p in folder.glob("*.json.gz"):
        payload = gzip.decompress(p.read_bytes())
        meta = json.loads(payload)
        archive_response(
            folder, meta["url"], payload, meta["received"], "legacy envelope"
        )


def sync(root, *, daily=False):
    """Fetch every listed issuer on request. Startup only refreshes recent disclosures."""
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    folder = root / "issuer-source"
    folder.mkdir(exist_ok=True)
    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as db:
        names = {
            r[0] for r in db.execute("select distinct symbol from members").fetchall()
        } | {"MARKSANS", "UNITDSPR"}
    today = datetime.now(IST).date()

    def write(path, raw):
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
            f.write(gzip.compress(raw))
        os.replace(f.name, path)

    def task(pair):
        kind, s = pair
        url = "https://www.nseindia.com/api/" + API[kind]
        if s:
            url += "&symbol=" + quote(s, safe="")
        if daily or kind == "ann":
            since = today - timedelta(days=4) if daily else date(2014, 1, 1)
            url += f"&from_date={since:%d-%m-%Y}&to_date={today:%d-%m-%Y}"
        try:
            r = c.get(url)
            r.raise_for_status()
            rows = r.json()
            if not isinstance(rows, list) or not rows:
                return False
            received = datetime.now(UTC).isoformat()
            raw_sha = archive_response(folder, url, r.content, received, "NSE JSON")
            if daily:
                rows = [t for t in rows if t.get("symbol") in names]
            elif any(t.get("symbol") != s for t in rows):
                return False
            body = json.dumps(
                {"url": url, "received": received, "raw_sha256": raw_sha, "rows": rows}
            ).encode()
            p = folder / f"{kind}-{s or 'recent'}.json.gz"
            if (
                not daily
                and p.exists()
                and len(rows) < len(json.loads(gzip.decompress(p.read_bytes()))["rows"])
            ):
                return False
            if p.exists():
                previous = gzip.decompress(p.read_bytes())
                old = json.loads(previous)
                archive_response(
                    folder,
                    old["url"],
                    previous,
                    old["received"],
                    "normalized envelope"
                    if old.get("raw_sha256")
                    else "legacy envelope",
                )
            write(p, body)
            return True
        except (httpx.HTTPError, ValueError, OSError):
            return False

    def document(u):
        p = folder / (digest(u.encode()) + ".xml.gz")
        if p.exists():
            return True
        try:
            r = c.get(u)
            r.raise_for_status()
            if len(r.content) > 5000000 or b"xbrl" not in r.content[:1000]:
                return False
            archive_response(
                folder, u, r.content, datetime.now(UTC).isoformat(), "XBRL"
            )
            write(p, r.content)
            return True
        except (httpx.HTTPError, OSError):
            return False

    with (
        httpx.Client(
            timeout=20, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}
        ) as c,
        ThreadPoolExecutor(3) as pool,
    ):
        pairs = (
            [(k, None) for k in API]
            if daily
            else [(k, s) for s in sorted(names) for k in API]
        )
        ok = sum(pool.map(task, pairs))
        print(ok, "of", len(pairs), "NSE issuer responses refreshed", flush=True)
        urls = set()
        for path in folder.glob("*-recent.json.gz" if daily else "*.json.gz"):
            if path.name.startswith("ann-"):
                continue
            for row in json.loads(gzip.decompress(path.read_bytes()))["rows"]:
                u = row.get("xbrl") or ""
                if path.name.startswith("res-") and (
                    row.get("consolidated") != "Consolidated"
                    or row.get("cumulative") != "Non-cumulative"
                ):
                    continue
                if re.fullmatch(XML, u):
                    urls.add(u)
        jobs = sorted(urls)
        if daily:
            jobs = [
                u
                for u in jobs
                if not (folder / (digest(u.encode()) + ".xml.gz")).exists()
            ][:12]
        print(
            sum(pool.map(document, jobs)),
            "of",
            len(jobs),
            "XBRL files cached",
            flush=True,
        )
    return ok


def update_daily(root):
    if not (root / "issuers.sqlite").exists():
        return
    today = datetime.now(IST).date()
    folder = root / "issuer-source"
    if all(
        p.exists() and datetime.fromtimestamp(p.stat().st_mtime, IST).date() == today
        for p in [folder / f"{k}-recent.json.gz" for k in API]
    ):
        return
    success = sync(root, daily=True)
    build(root, daily=True)
    if success < len(API):
        raise ValueError("Partial issuer update")


def panel_evidence(root, day, members):
    path = Path(root) / "issuers.sqlite"
    if not path.exists() or not members:
        return []
    cutoff = f"{day}T16:00:00+05:30"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = []
        for m in members:
            row = db.execute(
                """select symbol,period,available_at,shares,promoter_pct,public_pct,url from filings
     where symbol=? and kind='shp' and available_at<=? order by period desc,available_at desc limit 1""",
                (m["symbol"], cutoff),
            ).fetchone()
            if row:
                rows.append(dict(row))
        return rows


def fill_panel(root, db):
    """Display only. Keep raw observations out of the adjusted research matrix."""
    path = root / "issuers.sqlite"
    if not path.exists():
        return
    with closing(
        sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    ) as ledger:
        rows = ledger.execute(
            "select opening,closing,volume,'NSE raw EQ · '||ticker,isin,day,symbol,isin from repairs"
        ).fetchall()
    if rows:
        import pandas as pd

        db.register(
            "raw_fills",
            pd.DataFrame(
                rows,
                columns=[
                    "o",
                    "c",
                    "v",
                    "origin",
                    "isin",
                    "day",
                    "symbol",
                    "original_isin",
                ],
            ),
        )
        try:
            db.execute("""update panel as p set opening=r.o,closing=r.c,volume=r.v,origin=r.origin,isin=r.isin
             from raw_fills r where p.day=r.day::date and p.symbol=r.symbol and p.closing is null and (p.isin is null or p.isin=r.isin)""")
        finally:
            db.unregister("raw_fills")


def quarterly(root, manual):
    """Explicit imports take precedence for each issuer. Keep each dated revision."""
    import pandas as pd

    path = Path(root) / "issuers.sqlite"
    if not path.exists():
        return manual
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        df = pd.read_sql_query(
            """select symbol,'eps_quarter' field,period,available_at,cast(basic_eps_inr as text) value,
        'INR/share' unit,record_id revision,url source from filings where kind='res' and label='Consolidated'
        and basic_eps_inr is not null and quality='parsed' order by available_at,record_id""",
            db,
        )
    if df.empty:
        return manual
    if not manual.empty:
        df = df[~df.symbol.isin(manual.loc[manual.field == "eps_quarter", "symbol"])]
    df = df[~df.duplicated(["symbol", "period", "available_at"], keep=False)]
    df["available_at"] = df.available_at.map(
        lambda s: datetime.fromisoformat(s).astimezone(UTC).isoformat()
    )
    return (
        pd.concat([manual, df], ignore_index=True)
        .sort_values(["period", "available_at", "symbol", "field"], kind="stable")
        .reset_index(drop=True)
    )


if __name__ == "__main__":
    from .. import data
    from . import focus

    parser = argparse.ArgumentParser()
    parser.add_argument("--sync", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--symbol")
    parser.add_argument("--preserve-cache", action="store_true")
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        help="Issuer disclosures available by 16:00 IST",
    )
    args = parser.parse_args()
    root = Path(data.ROOT)
    if args.as_of and not args.symbol:
        parser.error("--as-of requires --symbol")
    if args.preserve_cache:
        preserve_cache(root / "issuer-source")
    if args.sync:
        sync(root)
    if args.sync or args.offline:
        build(root, online=args.sync)
        focus.build(root, root / "focus_sources")
    cutoff = (
        datetime.combine(args.as_of, datetime.min.time(), tzinfo=IST).replace(hour=16)
        if args.as_of
        else None
    )
    print(json.dumps(read(root, args.symbol, cutoff), indent=2, ensure_ascii=False))
