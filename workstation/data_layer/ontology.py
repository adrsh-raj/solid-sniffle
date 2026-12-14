"""Dated market objects and their evidence. Local read model, no broker access."""

import hashlib
import os
import sqlite3
import tempfile
import threading
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
from fastapi import APIRouter, HTTPException

from .. import data
from . import issuer_ledger, nse_evidence

router = APIRouter(prefix="/api/intelligence")
IST = ZoneInfo("Asia/Kolkata")
LOCK = threading.Lock()
FACTORS = {
    "GOLD": "USD gold futures",
    "BRENT": "Brent spot",
    "USDINR": "INR per USD",
    "US10Y": "US 10-year yield",
}
INDEX = "NIFTY50_IDX"
INPUTS = (
    "focus.duckdb",
    "catalog.duckdb",
    "issuers.sqlite",
    "nse.sqlite",
    "focus_sources/m.csv",
)


def cutoff(day):
    if day > datetime.now(IST).date():
        raise HTTPException(422, "Future cutoff")
    return min(datetime.combine(day, time(16), IST), datetime.now(IST))


def signature(root):
    h = hashlib.sha256(Path(__file__).read_bytes())
    for name in INPUTS:
        p = root / name
        if p.exists():
            stat = p.stat()
            h.update(f"{name}:{stat.st_size}:{stat.st_mtime_ns}".encode())
    return h.hexdigest()


def records(db, sql, args=()):
    cursor = db.execute(sql, args)
    return [
        dict(zip([c[0] for c in cursor.description], r, strict=True))
        for r in cursor.fetchall()
    ]


def assemble(root, target, revision):
    with closing(duckdb.connect(str(target))) as db:
        db.execute("set timezone='Asia/Kolkata'")
        db.execute("set threads=2")
        db.execute("create table version as select ? revision", [revision])
        with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as f:
            intervals = f.execute("select * from members").df()
            eod = f.execute("select * from eod").df()
            source = f.execute("select sha from sources where file='m.csv'").fetchone()
        db.register("membership", intervals)
        db.register("dated", eod)
        db.execute("create table snapshots as select * from dated")
        db.execute(
            """create table nodes as select distinct symbol id,'Security' kind,symbol as label from membership"""
        )
        db.executemany(
            "insert into nodes values(?,?,?)",
            [(INDEX, "Index", "Nifty 50 price index")]
            + [
                (k, "Commodity" if k in ("GOLD", "BRENT") else "Macro", v)
                for k, v in FACTORS.items()
            ],
        )
        db.execute(
            """create table edges as select symbol src,'member_of' relation,'NIFTY50_IDX' dst,since_day::date valid_from,until_day::date valid_to,source_url,? roster_sha, null::timestamptz available_at from membership""",
            [source[0] if source else None],
        )
        db.execute("""create table events(kind varchar,record_id varchar,period date,available_at timestamptz,
            label varchar,url varchar,source_hash varchar,excerpt varchar)""")
        for event in nse_evidence.calendar(root, symbols=True):
            name = event["source"].split("/")[-1]
            with closing(
                sqlite3.connect(
                    (root / "nse.sqlite").resolve().as_uri() + "?mode=ro", uri=True
                )
            ) as evidence:
                notice = evidence.execute(
                    "select sha256,excerpt from notices join sources using(file) where file=?",
                    [name],
                ).fetchone()
            if notice:
                db.execute(
                    "insert into events values(?,?,?,?,?,?,?,?)",
                    [
                        "review",
                        name,
                        event["event_date"],
                        event["available_at"],
                        "Index review · next-day availability proxy",
                        event["source"],
                        *notice,
                    ],
                )
            for sym in event["mentions"] & set(intervals.symbol):
                db.execute(
                    "update edges set available_at=? where src=? and valid_from=? and ends_with(source_url,?)",
                    [
                        event["available_at"],
                        sym,
                        event["event_date"],
                        event["source"].split("/")[-1],
                    ],
                )
        with closing(duckdb.connect(str(root / "catalog.duckdb"), read_only=True)) as c:
            files = c.execute(
                """select symbol,instrument_id,parquet_path,content_hash,ingested_at from market_bars_catalog where timeframe='1d' and segment in ('NSE_EQ','NSE_INDEX')"""
            ).df()
            macro = c.execute(
                """select series_id,observation_date,value,unit,available_at,first_seen_at,fetched_at,vintage_id,raw_sha256,source_url,release_evidence,source_id from macro_observations where quality_disposition='VALID' and source_id in ('yahoo_gold','fred_DCOILBRENTEU','fred_DEXINUS','fred_DGS10')"""
            ).df()
        files = files[files.symbol.isin(set(intervals.symbol) | {INDEX})]
        db.register("catalog_files", files)
        db.register("macro_rows", macro)
        db.read_parquet(
            sorted(set(files.parquet_path)),
            filename=True,
            union_by_name=True,
            hive_partitioning=False,
        ).create_view("bars")
        db.execute("""create table observations as
  select b.symbol id,timezone('Asia/Kolkata',b.timestamp)::date event_day,b.close::double val,
  if(b.symbol='NIFTY50_IDX','points','INR adjusted') as unit,b.available_at::timestamptz available_at,
  f.ingested_at::timestamptz ingested_at,f.content_hash vintage,f.content_hash source_hash,
  f.parquet_path as source,b.instrument_id locator,'vendor availability' timing
  from bars b join catalog_files f on b.filename=f.parquet_path and b.symbol=f.symbol and b.instrument_id=f.instrument_id
  where isfinite(b.close) and b.close>0 and b.available_at is not null
  union all select series_id,observation_date::date,value::double,unit,available_at::timestamptz,
  greatest(first_seen_at::timestamptz,fetched_at::timestamptz),vintage_id,raw_sha256,source_url,source_id,release_evidence
  from macro_rows where available_at is not null and isfinite(value::double)""")
        if not db.execute("select count(*) from observations").fetchone()[0]:
            raise ValueError("No matching observations. Verify local parquet paths.")
        db.execute(
            "create view identities as select id,locator,min(event_day) first_observation,max(event_day) last_observation from observations where locator like 'NSE_EQ|%' group by all"
        )


def ensure(root):
    path = root / "ontology.duckdb"
    if not all((root / n).is_file() for n in INPUTS[:2]):
        raise HTTPException(409, "Initialize the focus and market catalogs first.")
    with LOCK:
        revision = signature(root)
        if path.exists():
            with closing(duckdb.connect(str(path), read_only=True)) as db:
                if db.execute("select revision from version").fetchone()[0] == revision:
                    return path
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            out = Path(tmp) / path.name
            assemble(root, out, revision)
            if signature(root) != revision:
                raise HTTPException(
                    409, "Catalog changed during build. Reopen the dossier."
                )
            os.replace(out, path)
    return path


def history(db, symbol, at, known=None, limit=252):
    return records(
        db,
        """select * from observations where id=? and event_day<=? and available_at<=?
 and (?::timestamptz is null or ingested_at<=?::timestamptz)
 qualify row_number() over(partition by event_day order by available_at desc,ingested_at desc,vintage desc)=1
 order by event_day desc limit ?""",
        [symbol, at.date(), at, known, known, limit],
    )[::-1]


def universe(db, at):
    rows = records(
        db,
        """select symbol,isin,weight_pct,available_at,source from snapshots where day=? and available_at<=? order by symbol""",
        [at.date(), at],
    )
    complete = (
        len(rows) == 50
        and len({r["symbol"] for r in rows}) == 50
        and len({r["isin"] for r in rows if r["isin"]}) == 50
    )
    return {
        "complete": complete,
        "members": rows if complete else [],
        "observed": len(rows),
    }


def dossier(root, symbol, day, knowledge=None):
    at = cutoff(day)
    known = cutoff(knowledge) if knowledge else None
    with closing(duckdb.connect(str(ensure(root)), read_only=True)) as db:
        db.execute("set timezone='Asia/Kolkata'")
        nodes = records(db, "select * from nodes order by kind,id")
        if symbol not in {n["id"] for n in nodes}:
            raise HTTPException(404, "Unknown market object")
        prices = history(db, symbol, at, known)
        snap = (
            universe(db, at)
            if not known
            else {"complete": False, "members": [], "observed": 0}
        )
        # Reconstructed memberships are a separate retrospective context, never a trading universe.
        roster = (
            []
            if known
            else records(
                db,
                """select src,relation,dst,valid_from,roster_sha,
  case when available_at<=? then source_url end source_url,
  case when available_at<=? then available_at end available_at
  from edges where valid_from<=? and (valid_to is null or valid_to>?) order by src""",
                [at, at, day, day],
            )
        )
        revision = db.execute("select revision from version").fetchone()[0]
        events = (
            records(
                db,
                "select * from events where available_at<=? order by available_at desc",
                [at],
            )
            if symbol == INDEX and not known
            else []
        )
    if not known and symbol not in FACTORS and symbol != INDEX:
        ledger = issuer_ledger.read(root, symbol, at, limit=80)
        unique = {
            (e["kind"], e["record_id"], e["available_at"]): e
            for group in ledger.values()
            for e in group
        }
        events = sorted(unique.values(), key=lambda e: e["available_at"], reverse=True)
    return {
        "symbol": symbol,
        "as_of": at,
        "knowledge": known,
        "revision": revision,
        "nodes": nodes,
        "series": prices,
        "events": events,
        "universe": snap,
        "roster": roster,
    }


@router.get("/object")
def object_view(symbol: str, as_of: date, knowledge: date | None = None):
    return dossier(Path(data.ROOT), symbol, as_of, knowledge)


if __name__ == "__main__":
    print(ensure(Path(data.ROOT)))
