"""Reproducible NSE source archive. Evidence is independent of bar adjustments."""

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
from pypdf import PdfReader

from .. import data

CA = "https://www.nseindia.com/api/corporates-corporateActions?index=equities&from_date=01-01-{year}&to_date={end}"
NOTICE = "https://www.niftyindices.com/Press_Release/"
BASE = "https://nsearchives.nseindia.com/content/historical/EQUITIES/"


def requests(folder):
    for year in range(2004, date.today().year + 1):
        end = min(date.today(), date(year, 12, 31)).strftime("%d-%m-%Y")
        yield f"actions-{year}.json", CA.format(year=year, end=end)
    with (folder / "m.csv").open() as f:
        notices = set(re.findall(r"ind_prs[\w-]+\.pdf", f.read()))
    for name in sorted(notices):
        yield name, NOTICE + name
    for year in range(2004, 2014):
        for month in range(1, 13):
            d = date(year, month, 1)
            while d.weekday() > 4:
                d = d.replace(day=d.day + 1)
            yield bhav(d)


def bhav(d):
    mon = d.strftime("%b").upper()
    return f"cm{d}.zip", f"{BASE}{d.year}/{mon}/cm{d.day:02d}{mon}{d.year}bhav.csv.zip"


def bars(raw, day):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if len(z.infolist()) != 1 or z.infolist()[0].file_size > 30000000:
            raise ValueError("Invalid archive")
        with z.open(z.namelist()[0]) as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                if row["SERIES"].strip() != "EQ":
                    continue
                if (
                    datetime.strptime(row["TIMESTAMP"].strip(), "%d-%b-%Y").date()
                    != day
                ):
                    raise ValueError("Wrong session")
                yield (
                    day,
                    row["SYMBOL"].strip(),
                    row.get("ISIN"),
                    *[
                        float(row[k])
                        for k in ("OPEN", "HIGH", "LOW", "CLOSE", "TOTTRDQTY")
                    ],
                )


def fetch(root, tasks, refresh=False):
    dest = root / "nse-evidence"
    dest.mkdir(exist_ok=True)

    def one(task):
        name, url = task
        p = dest / name
        if p.exists() and not refresh:
            return True
        try:
            r = client.get(url)
            r.raise_for_status()
            if name.endswith(".json"):
                rows = r.json()
                if not isinstance(rows, list) or not rows or "exDate" not in rows[0]:
                    return False
                if p.exists() and len(rows) < len(json.loads(p.read_bytes())):
                    return False
            elif name.endswith(".zip"):
                if not list(bars(r.content, date.fromisoformat(name[2:-4]))):
                    return False
            elif not r.content.startswith(b"%PDF"):
                return False
            tmp = p.with_suffix(p.suffix + ".part")
            tmp.write_bytes(r.content)
            tmp.replace(p)
            return True
        except (httpx.HTTPError, ValueError, KeyError, zipfile.BadZipFile, OSError):
            return False

    with (
        httpx.Client(
            timeout=14, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}
        ) as client,
        ThreadPoolExecutor(3) as pool,
    ):
        results = list(pool.map(one, tasks))
    print(sum(results), "of", len(results), "archives available", flush=True)
    return all(results)


INDEX = "https://www.niftyindices.com/BackPage/"
METHODS = {"pr": "getHistoricaldatatabletoString", "tri": "getTotalReturnIndexString"}


def index_rows(k, raw):
    seen = set()
    for x in json.loads(raw):
        name, dt, field = (
            ("INDEX_NAME", "HistoricalDate", "CLOSE")
            if k == "pr"
            else ("Index Name", "Date", "TotalReturnsIndex")
        )
        day = datetime.strptime(x[dt], "%d %b %Y").date()
        v = float(x[field])
        if x[name].strip().upper() != "NIFTY 50" or day in seen or not 0 < v < 1e7:
            raise ValueError("Invalid index record")
        seen.add(day)
        yield k, day, v


def index_download(root):
    with httpx.Client(
        timeout=45,
        headers={
            "Referer": "https://www.niftyindices.com/reports/historical-data",
            "User-Agent": "Mozilla/5.0",
        },
    ) as c:
        for k, m in METHODS.items():
            body = (
                "{'name':'NIFTY 50','startDate':'01-Jan-1996','endDate':'"
                + date.today().strftime("%d-%b-%Y")
                + "','indexName':'NIFTY 50'}"
            )
            r = c.post(INDEX + m, json={"cinfo": body})
            r.raise_for_status()
            p = root / "nse-evidence" / f"{k}.json"
            rows = list(index_rows(k, r.content))
            if len(rows) < 5000 or (
                p.exists()
                and not {i[1] for i in index_rows(k, p.read_bytes())}.issubset(
                    i[1] for i in rows
                )
            ):
                raise ValueError("Incomplete history")
            tmp = p.with_suffix(".part")
            tmp.write_bytes(r.content)
            tmp.replace(p)


def build(root, *, incremental=False):
    dest = root / "nse-evidence"
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        path = Path(tmp) / "nse.sqlite"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
    create table benchmark(series,day,level,primary key(series,day));
    create table events(symbol,isin,ex_date,record_date,subject,available_at,source);
    create index event_key on events(symbol,ex_date);
    create table notices(file primary key,announcement_date,excerpt);
    create table quotes(day,symbol,isin,opening,high,low,closing,volume,source,primary key(day,symbol));
    create table sources(file primary key,url,sha256,received);
   """)
            cached = {}
            if incremental and (root / "nse.sqlite").is_file():
                db.execute("attach database ? as old", [str(root / "nse.sqlite")])
                db.execute("insert into quotes select * from old.quotes")
                db.execute(
                    "insert into sources select * from old.sources where file like 'cm%.zip'"
                )
                cached = dict(db.execute("select file,sha256 from sources"))
                if db.execute(
                    "select 1 from old.sqlite_master where name='attempts'"
                ).fetchone():
                    db.execute("create table attempts(day primary key,checked)")
                    db.execute("insert into attempts select * from old.attempts")
            urls = dict(requests(root / "focus_sources"))
            for p in sorted(dest.iterdir()):
                name = p.name
                raw = p.read_bytes()
                if name in cached:
                    if cached[name] == hashlib.sha256(raw).hexdigest():
                        continue
                    db.execute("delete from quotes where day=?", [p.stem[2:]])
                    db.execute("delete from sources where file=?", [name])
                url = urls.get(name)
                if p.stem in METHODS:
                    url = INDEX + METHODS[p.stem]
                    db.executemany(
                        "insert into benchmark values(?,?,?)", index_rows(p.stem, raw)
                    )
                elif name.startswith("actions-") and name.endswith(".json"):
                    for item in json.loads(raw):
                        if item.get("series") != "EQ":
                            continue
                        day = datetime.strptime(item["exDate"], "%d-%b-%Y").date()
                        if day.year != int(p.stem[-4:]):
                            raise ValueError("Wrong action year")
                        db.execute(
                            "insert into events values(?,?,?,?,?,?,?)",
                            (
                                item["symbol"],
                                item["isin"],
                                day,
                                item.get("recDate"),
                                item["subject"],
                                item.get("caBroadcastDate"),
                                name,
                            ),
                        )
                elif name.startswith("ind_prs") and name.endswith(".pdf"):
                    text = " ".join(
                        PdfReader(io.BytesIO(raw)).pages[0].extract_text().split()
                    )
                    dt = datetime.strptime(name[7:15], "%d%m%Y").date()
                    # Only accept the date when confirmed on the first page.
                    clean = re.sub(r"[^a-z0-9]", "", text[:260].lower())
                    confirmed = any(
                        re.sub(r"[^a-z0-9]", "", dt.strftime(fmt).lower()) in clean
                        for fmt in ("%B%d%Y", "%B%-d%Y", "%d%B%Y", "%-d%B%Y")
                    )
                    db.execute(
                        "insert into notices values (?,?,?)",
                        (name, dt if confirmed else None, text[:1800]),
                    )
                elif name.startswith("cm") and name.endswith(".zip"):
                    d = date.fromisoformat(p.stem[2:])
                    url = bhav(d)[1]
                    db.executemany(
                        "insert into quotes values(?,?,?,?,?,?,?,?,?)",
                        ((*row, name) for row in bars(raw, d)),
                    )
                else:
                    continue
                db.execute(
                    "insert into sources values(?,?,?,?)",
                    (
                        name,
                        url,
                        hashlib.sha256(raw).hexdigest(),
                        datetime.fromtimestamp(p.stat().st_mtime, UTC).isoformat(),
                    ),
                )
            db.commit()
            print(
                db.execute(
                    "select series,min(day),max(day),count(*) from benchmark group by series"
                ).fetchall(),
                db.execute(
                    "select count(*),count(distinct symbol),count(available_at) from events"
                ).fetchone(),
                db.execute(
                    "select count(*),count(distinct day) from quotes"
                ).fetchone(),
                flush=True,
            )
        os.replace(path, root / "nse.sqlite")


def evidence(root, day, symbol=None):
    p = Path(root) / "nse.sqlite"
    if not p.exists():
        return {}
    with closing(sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row

        def q(sql, *params):
            return [dict(x) for x in db.execute(sql, params)]

        result = {
            "benchmarks": q("select series,day,level from benchmark where day=?", day),
            "coverage": q(
                "select series,min(day) first_day,max(day) last_day,count(*) records from benchmark group by series union all select 'NSE actions · all EQ',min(ex_date),max(ex_date),count(*) from events union all select 'Bhavcopy · distinct dates',min(day),max(day),count(distinct day) from quotes"
            ),
        }
        if symbol:
            result["actions"] = q(
                "select symbol,isin,ex_date,subject,available_at,url from events join sources on file=source where symbol=? and ex_date<=? order by ex_date desc limit 12",
                symbol,
                day,
            )
        return result


def levels(root, key):
    with closing(
        sqlite3.connect(
            f"{(Path(root) / 'nse.sqlite').resolve().as_uri()}?mode=ro", uri=True
        )
    ) as db:
        return db.execute(
            "select day,level from benchmark where series=? order by day", (key,)
        ).fetchall()


def enrich(root, report):
    day = report["date"]
    result = evidence(root, day)
    if not result:
        return report
    report["nse"] = result
    result["v2"] = research_summary(root)
    with closing(
        sqlite3.connect(
            f"{(Path(root) / 'nse.sqlite').resolve().as_uri()}?mode=ro", uri=True
        )
    ) as db:
        db.row_factory = sqlite3.Row
        if report["asset"] == "nifty50":
            from .vintages import cap_weights, known, load

            snap = known(load(root), day)
            if not snap.empty:
                prices = dict(
                    db.execute(
                        "select symbol, closing from quotes where day=?", [day]
                    ).fetchall()
                )
                result["cap_estimates"] = cap_weights(snap, day, prices)
                result["released_factors"] = (
                    snap[snap.field.isin(["crop", "rainfall"])]
                    .tail(25)
                    .to_dict("records")
                )
            if not report["index"]:
                report["index"] = [
                    {"px": x["level"], "day": day, "origin": "NSE Indices"}
                    for x in result["benchmarks"]
                    if x["series"] == "pr"
                ]
            lookup = {
                r["file"]: dict(r)
                for r in db.execute(
                    "select file,announcement_date,url from notices join sources using(file)"
                )
            }
            for row in report["changes"] + report["change_log"]:
                name = re.search(r"ind_prs[\w-]+\.pdf", row.get("evidence") or "")
                if name and name[0] in lookup:
                    src = lookup[name[0]]
                    ann = src["announcement_date"]
                    row.update(
                        announcement_date=ann if ann and ann <= str(day) else None,
                        notice=src["url"],
                        available_at=None,
                    )
            if report["members"]:
                syms = [r["symbol"] for r in report["members"]]
                marks = ",".join("?" for _ in syms)
                result["actions"] = [
                    dict(x)
                    for x in db.execute(
                        f"select symbol,isin,ex_date,subject,available_at from events where symbol in ({marks}) and ex_date<=? order by ex_date desc,symbol limit 40",
                        (*syms, day),
                    )
                ]
            if "2004-01-01" <= str(day) <= "2013-12-31":
                result["archive"] = {
                    "quotes": [
                        dict(row)
                        for row in db.execute(
                            "select symbol,isin,opening,high,low,closing,volume from quotes where day=? order by symbol",
                            (day,),
                        )
                    ],
                    "previous": db.execute(
                        "select max(day) from quotes where day < ? and day >= '2004-01-01'",
                        (day,),
                    ).fetchone()[0],
                    "next": db.execute(
                        "select min(day) from quotes where day > ? and day <= '2013-12-31'",
                        (day,),
                    ).fetchone()[0],
                    "source": bhav(date.fromisoformat(str(day)))[1],
                }
            result["raw_bars"] = [
                dict(x)
                for x in db.execute(
                    "select symbol,opening,closing,volume from quotes where day=? order by symbol",
                    (day,),
                )
                if x["symbol"]
                in {m["symbol"] for m in report.get("anchors", []) + report["members"]}
            ]
    return report


def publish(root):
    """Issue new immutable daily snapshots when the store advances. Preserve all previous IDs."""
    from .market_store import assemble_scope_dataset

    with data.database() as db:
        catalog = [
            json.loads(r[0]) for r in db.execute("select meta from datasets").fetchall()
        ]
        latest = dict(
            db.execute(
                "select symbol,max(end_date) from market_bars_catalog where timeframe='1d' group by symbol"
            ).fetchall()
        )
        names = {
            x[0]
            for x in db.execute(
                "select distinct symbol from membership_intervals where universe_id='NIFTY50' and effective_to is null and is_member"
            ).fetchall()
        }
    for scope, syms in [
        ("NIFTY_50", names),
        ("SINGLE", {"NIFTY50_IDX"}),
        ("COMMODITY", {"GOLD"}),
    ]:
        end = max((str(latest.get(s) or "")[:10] for s in syms), default="")
        if not end or (scope == "NIFTY_50" and len(syms) != 50):
            continue
        if any(
            m.get("segment") == scope
            and m.get("frequency") == "1d"
            and set(m.get("symbols", [])) == syms
            and m["last"][:10] >= end
            and m["first"][:4] <= "2016"
            for m in catalog
        ):
            continue
        assemble_scope_dataset(
            scope_type=scope,
            symbols=None if scope == "NIFTY_50" else sorted(syms),
            start_date="2016-01-01",
            universe_policy="CURRENT_BASKET_EXPLORATORY"
            if scope == "NIFTY_50"
            else "AUTO",
            root=root,
        )


def calendar(root, *, symbols=False):
    """Use day after printed announcement as the conservative first usable day."""
    p = Path(root) / "nse.sqlite"
    folder = Path(root) / "focus_sources"
    if not p.exists() or not (folder / "m.csv").exists():
        return []
    with closing(sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)) as db:
        dates = {
            name: (date.fromisoformat(day), text)
            for name, day, text in db.execute(
                "select file,announcement_date,excerpt from notices where announcement_date is not null"
            )
        }
    events = {}
    mentions = {}
    with (folder / "m.csv").open() as f:
        for row in csv.DictReader(f):
            file = row["source_url"].split("/")[-1]
            if file not in dates:
                continue
            ann, text = dates[file]
            effective = date.fromisoformat(row["valid_from"])
            normalized = re.sub("[^a-z0-9]", "", text.lower())
            if (
                ann >= effective
                or not re.search(
                    r"(?<![A-Z0-9&-])" + re.escape(row["symbol"]) + r"(?![A-Z0-9&-])",
                    text,
                )
                or "nifty50" not in normalized
            ):
                continue
            if not any(
                effective.strftime(fmt).lower() in normalized
                for fmt in ("%B%d%Y", "%B%-d%Y", "%d%B%Y", "%-d%B%Y")
            ):
                continue
            mentions[effective] = set(re.findall(r"[A-Z0-9&-]+", text))
            events[effective] = {
                "event_type": "NIFTY50_REVIEW",
                "event_date": str(effective),
                "available_at": str(ann + timedelta(days=1)) + "T00:00:00+05:30",
                "source": NOTICE + file,
                "announcement_date": str(ann),
            }
    if symbols:
        for d, event in events.items():
            event["mentions"] = mentions[d]
    return [events[d] for d in sorted(events)]


def refresh_if_due(root, session):
    dest = root / "nse-evidence"
    dest.mkdir(exist_ok=True)
    path = root / "nse.sqlite"
    if path.exists():
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        ) as db:
            last = db.execute(
                "select min(d) from (select max(day) d from benchmark group by series)"
            ).fetchone()[0]
            stamp = db.execute(
                "select max(received) from sources where file like 'actions-%'"
            ).fetchone()[0]
            if (
                last
                and session
                and last >= str(session)
                and stamp
                and stamp[:10] >= str(session)
            ):
                return
    jobs = list(requests(root / "focus_sources"))
    wanted = [(name, u) for name, u in jobs if name.startswith(("ind_prs", "actions-"))]
    complete = fetch(
        root,
        [
            (name, u)
            for name, u in wanted
            if not (dest / name).exists() or name == f"actions-{date.today().year}.json"
        ],
        refresh=True,
    )
    index_download(root)
    build(root, incremental=True)
    if not complete:
        raise ValueError("NSE archive gaps")


def research_summary(root):
    path = Path(root) / "v2.sqlite"
    if not path.exists():
        return []
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        return [
            {"id": i, "state": s, "cohorts": n, "report": json.loads(r) if r else None}
            for i, s, n, r in db.execute(
                "select t.id,t.state,count(c.day),t.summary from trials t left join cohorts c on c.id=t.id group by t.id order by t.rowid desc limit 10"
            )
        ]


def backfill(root, batch=9):
    """Advance through missing PR sessions, keeping failed dates eligible for retry."""
    path = root / "nse.sqlite"
    if not path.exists() or not batch:
        return
    dest = root / "nse-evidence"
    with closing(sqlite3.connect(path)) as db:
        db.execute("create table if not exists attempts(day primary key,checked)")
        todo = db.execute(
            """select b.day from benchmark b left join attempts a on a.day=b.day
         where b.series='pr' and b.day between '2004-01-01' and '2013-12-31'
         and not exists(select 1 from quotes q where q.day=b.day)
         order by a.checked nulls first,b.day limit ?""",
            [batch],
        ).fetchall()
        tasks = [bhav(date.fromisoformat(day)) for (day,) in todo]
        if not tasks:
            return
        complete = fetch(root, tasks)
        with db:
            for (day,), (name, url) in zip(todo, tasks, strict=True):
                db.execute(
                    "insert or replace into attempts values(?,?)",
                    (day, datetime.now(UTC).isoformat()),
                )
                p = dest / name
                if not p.is_file():
                    continue
                raw = p.read_bytes()
                db.executemany(
                    "insert into quotes values(?,?,?,?,?,?,?,?,?)",
                    ((*row, name) for row in bars(raw, date.fromisoformat(day))),
                )
                db.execute(
                    "insert or replace into sources values(?,?,?,?)",
                    (
                        name,
                        url,
                        hashlib.sha256(raw).hexdigest(),
                        datetime.fromtimestamp(p.stat().st_mtime, UTC).isoformat(),
                    ),
                )
        if not complete:
            raise ValueError("Historical gaps retained for retry")


def audit(root):
    """Inspect local coverage without downloading, training, or opening a writer."""
    import duckdb

    report = {}
    with closing(
        sqlite3.connect(f"{(root / 'nse.sqlite').resolve().as_uri()}?mode=ro", uri=True)
    ) as db:
        report["benchmark_series_first_last_rows"] = db.execute(
            "select series,min(day),max(day),count(*) from benchmark group by series"
        ).fetchall()
        report["legacy_eq_rows_sessions"] = db.execute(
            "select count(*),count(distinct day) from quotes where day between '2004-01-01' and '2013-12-31'"
        ).fetchone()
        report["legacy_missing_pr_sessions"] = [
            r[0]
            for r in db.execute("""select day from benchmark b where b.series='pr'
            and day between '2004-01-01' and '2013-12-31'
            and not exists(select 1 from quotes q where q.day=b.day) order by day""")
        ]
        report["actions_first_last_rows_with_timestamp"] = db.execute(
            "select min(ex_date),max(ex_date),count(*),count(available_at) from events"
        ).fetchone()
    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as db:
        report["panel_first_last_sessions_complete_closes_complete_weights"] = (
            db.execute("""select min(day),max(day),count(*),countif(n=50 and c=50),countif(n=50 and w=50)
            from (select day,count(distinct symbol) n,count(closing) c,count(weight_pct) w from panel group by day)""").fetchone()
        )
        report["community_snapshots_first_last_dates"] = db.execute(
            "select min(anchor_day),max(anchor_day),count(distinct anchor_day) from anchor_members"
        ).fetchone()
        report["factors_first_last_rows"] = db.execute(
            """select split_part(series,'/',1),min(day),max(day),count(*) from observations where series like 'CROP/%' or series like 'RAIN%' or series in ('GOLD','BRENT_SPOT','VIX','RATIO_GOLD_BRENT') group by 1 order by 1"""
        ).fetchall()
    report["matched_review_dates"] = len(calendar(root))
    return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--audit", action="store_true")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--daily-from", type=date.fromisoformat)
    parser.add_argument("--until", type=date.fromisoformat, default=date(2013, 12, 31))
    args = parser.parse_args()
    root = Path(data.ROOT)
    if args.audit:
        print(json.dumps(audit(root), indent=2, default=str))
        raise SystemExit(0)
    if not args.offline:
        fetch(root, list(requests(root / "focus_sources")))
        index_download(root)
        if args.daily_from:
            d = args.daily_from
            if not date(2004, 1, 1) <= d <= args.until <= date(2024, 7, 5):
                parser.error("Legacy archive dates only")
            days = []
            while d <= args.until:
                if d.weekday() < 5:
                    days.append(bhav(d))
                d += timedelta(days=1)
            fetch(root, days)
    build(root)
