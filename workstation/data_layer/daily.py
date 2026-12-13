"""End-of-day evidence journal. Network failures never manufacture observations."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from .equity_brief import financial_evidence
from .intelligence import overview
from .market_store import query_market_ohlcv
from .quant_tools import fiscal
from .research_catalog import load_series_observations
from .store import connect, get_root
from .upstox_institutional import (
    sync_upstox_corporate_actions,
    sync_upstox_fundamentals,
)
from .web_evidence import find_online_evidence, get_tavily_status

IST = ZoneInfo("Asia/Kolkata")


def clock():
    return datetime.now(IST)


@contextmanager
def journal(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "daily.sqlite", timeout=30)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks(day TEXT,kind TEXT,subject TEXT,status TEXT,attempts INTEGER,updated TEXT,detail TEXT,PRIMARY KEY(day,kind,subject));
        CREATE TABLE IF NOT EXISTS evidence(hash TEXT PRIMARY KEY,kind TEXT,subject TEXT,received TEXT,payload TEXT);
        CREATE TABLE IF NOT EXISTS observations(day TEXT,kind TEXT,subject TEXT,hash TEXT,received TEXT,PRIMARY KEY(day,kind,subject,hash));
        CREATE TABLE IF NOT EXISTS prices(day TEXT,iid TEXT,symbol TEXT,opening REAL,closing REAL,volume REAL,received TEXT,PRIMARY KEY(day,iid));
        CREATE TABLE IF NOT EXISTS factors(day TEXT,iid TEXT,symbol TEXT,sector TEXT,margin REAL,flow REAL,received TEXT,PRIMARY KEY(day,iid));
        """)
        with db:
            yield db
    finally:
        db.close()


def save(db, day, kind, subject, payload):
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, default=str, allow_nan=False
    )
    key = hashlib.sha256((kind + "\0" + subject + "\0" + raw).encode()).hexdigest()
    now = clock().isoformat()
    db.execute(
        "INSERT OR IGNORE INTO evidence VALUES (?,?,?,?,?)",
        [key, kind, subject, now, raw],
    )
    db.execute(
        "INSERT OR IGNORE INTO observations VALUES (?,?,?,?,?)",
        [day, kind, subject, key, now],
    )
    return key


def universe(root):
    with connect(root) as db:
        rows = db.execute("""SELECT internal_id,symbol,isin,sector FROM instrument_master
            WHERE active AND segment='NSE_EQ' AND (symbol IN ('MARKSANS','CIPLA','SUNPHARMA')
            OR internal_id IN (SELECT instrument_id FROM membership_intervals WHERE universe_id='NIFTY200'
            AND is_member AND effective_to IS NULL)) ORDER BY symbol""").fetchall()
    return [r for r in rows if r[2] and r[0].startswith("NSE_EQ|")]


def snapshot(root, stocks, day):
    now = clock()
    with journal(root) as db:
        latest = db.execute("SELECT max(day) FROM prices").fetchone()[0]
    first = (now - timedelta(days=10)).date().isoformat()
    if latest:
        first = min(first, latest)
    frame = query_market_ohlcv(
        instrument_ids=[s[0] for s in stocks], start_date=first, end_date=day, root=root
    )
    if frame.empty:
        raise ValueError("No recent bars")
    frame = frame.copy()
    frame["day"] = (
        pd.to_datetime(frame.timestamp, utc=True)
        .dt.tz_convert(IST)
        .dt.strftime("%Y-%m-%d")
    )
    available = pd.to_datetime(
        frame.available_at, utc=True, errors="coerce"
    ).dt.tz_convert(IST)
    valid = (available <= now) & (
        available >= pd.to_datetime(frame.day + " 15:30").dt.tz_localize(IST)
    )
    frame = frame[valid & (frame.day <= day)]
    if frame.empty or frame.duplicated(["day", "instrument_id"]).any():
        raise ValueError("Missing or ambiguous closing bars")
    flow = None
    try:
        obs = load_series_observations(
            "FII_CASH_DAILY_NSE", start_date=first, end_date=day, root=root
        )["observations"]
        if obs and obs[-1]["date"] == day:
            flow = obs[-1]["level"]
    except (ValueError, KeyError):
        pass
    features = []
    with connect(root) as conn:
        for iid, symbol, isin, sector in stocks:
            f = financial_evidence(conn, root, isin)
            history = fiscal(f["quarterly_inr_crore"], annual=f["annual"])
            margin = next(
                (
                    v["margin_pct"]
                    for v in reversed(history)
                    if v.get("margin_pct") is not None
                ),
                None,
            )
            features.append(
                (day, iid, symbol, sector, margin, flow, clock().isoformat())
            )
    with journal(root) as db:
        db.executemany(
            "INSERT OR IGNORE INTO prices VALUES (?,?,?,?,?,?,?)",
            [
                (
                    r.day,
                    r.instrument_id,
                    r.symbol,
                    r.open,
                    r.close,
                    r.volume,
                    now.isoformat(),
                )
                for r in frame.itertuples()
            ],
        )
        if now.hour >= 16 and day in set(frame.day):
            db.executemany(
                "INSERT OR IGNORE INTO factors VALUES (?,?,?,?,?,?,?)", features
            )
    return {
        "latest": frame.day.max(),
        "today": int((frame.day == day).sum()),
        "universe": len(stocks),
        "flow_available": flow is not None,
    }


def collect(root=None):
    root = Path(root or get_root())
    root.mkdir(parents=True, exist_ok=True)
    with (root / "daily.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy"}
        return collect_locked(root)


def collect_locked(root):
    day = clock().date().isoformat()
    stocks = universe(root)
    if not stocks:
        return {"status": "missing Nifty membership or instrument master"}
    batch = max(1, min(50, int(os.getenv("QUANTDESK_COMPANIES_PER_DAY", "10"))))
    budget = max(0, min(batch, int(os.getenv("QUANTDESK_WEB_PER_DAY", "2"))))
    # Resume the same batch after interruptions, without charging for another search.
    with journal(root) as db:
        selected = db.execute(
            "SELECT payload FROM evidence WHERE kind='batch' AND subject=?", [day]
        ).fetchone()
        if selected:
            selection = json.loads(selected[0])
        else:
            seen = dict(
                db.execute(
                    "SELECT subject,max(day) FROM tasks WHERE kind='fundamentals' GROUP BY subject"
                )
            )
            selection = sorted(
                stocks,
                key=lambda s: (
                    seen.get(s[0], ""),
                    s[1] not in ("MARKSANS", "CIPLA", "SUNPHARMA"),
                    s[1],
                ),
            )[:batch]
            save(db, day, "batch", day, selection)

    def task(kind, subject, fn, *, once=False):
        with journal(root) as db:
            row = db.execute(
                "SELECT status,attempts FROM tasks WHERE day=? AND kind=? AND subject=?",
                [day, kind, subject],
            ).fetchone()
            if row and (row[0] == "ok" or once or row[1] >= 3):
                return
            db.execute(
                "INSERT OR REPLACE INTO tasks VALUES (?,?,?,?,?,?,?)",
                [
                    day,
                    kind,
                    subject,
                    "running",
                    row[1] + 1 if row else 1,
                    clock().isoformat(),
                    None,
                ],
            )
        try:
            result = fn()
            with journal(root) as db:
                key = save(db, day, kind, subject, result)
            status = "ok"
            if kind == "web" and not result.get("overview"):
                status = "sources_only" if result.get("sources") else "unavailable"
            if kind == "bars":
                if result["latest"] != day:
                    status = "stale"
                elif result.get("today") != result.get("universe"):
                    status = "partial"
        except Exception as exc:  # noqa: BLE001 - isolate feeds and never print provider credentials
            status, key = "failed", type(exc).__name__
        with journal(root) as db:
            db.execute(
                "UPDATE tasks SET status=?,detail=?,updated=? WHERE day=? AND kind=? AND subject=?",
                [status, key, clock().isoformat(), day, kind, subject],
            )

    for iid, symbol, isin, _ in selection:
        task(
            "fundamentals",
            iid,
            lambda isin=isin: sync_upstox_fundamentals(
                isin=isin, root=root, require_statements=True
            ),
        )
        task(
            "actions",
            iid,
            lambda isin=isin, symbol=symbol: sync_upstox_corporate_actions(
                isin=isin, symbol=symbol, root=root
            ),
        )
    task("bars", "NIFTY200", lambda: snapshot(root, stocks, day))
    from ..tracking import update_all

    update_all(root, day)
    with journal(root) as db:
        queue = db.execute(
            "SELECT payload FROM evidence WHERE kind='web_batch' AND subject=?", [day]
        ).fetchone()
        if queue:
            targets = json.loads(queue[0])
        else:
            seen = dict(
                db.execute(
                    "SELECT subject,max(day) FROM tasks WHERE kind='web' GROUP BY subject"
                )
            )
            targets = sorted(
                stocks,
                key=lambda s: (
                    seen.get(s[0], ""),
                    s[1] not in ("MARKSANS", "CIPLA", "SUNPHARMA"),
                    s[1],
                ),
            )[:budget]
            save(db, day, "web_batch", day, targets)
    for iid, symbol, _, _ in targets:
        task(
            "web", iid, lambda symbol=symbol: research_web(symbol, day, root), once=True
        )
    return status_report(root)


def research_web(symbol, day, root):
    query = f"{symbol} NSE company results filings announcements expansion as of {day}"
    report = overview(find_online_evidence(query, root=root))
    return {
        **{
            k: report.get(k)
            for k in (
                "query",
                "queried_at",
                "sources",
                "overview",
                "notice",
                "comparisons",
            )
        },
        "tavily": (report.get("tavily_outcome") or {}).get("outcome"),
        "passages": [
            {
                k: i.get(k)
                for k in (
                    "url",
                    "raw_sha256",
                    "passage_excerpt",
                    "published_at",
                    "page_or_table_ref",
                )
            }
            for i in report.get("items", [])
            if i.get("source_verified")
        ],
    }


def status_report(root):
    with journal(root) as db:
        day = db.execute("SELECT max(day) FROM tasks").fetchone()[0]
        rows = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM tasks WHERE day=? ORDER BY kind,subject", [day]
            )
        ]
        prices = db.execute("SELECT max(day),count(*) FROM prices").fetchone()
        return {
            "day": day,
            "status": ("local_only" if prices[1] else "empty")
            if not rows
            else "ok"
            if all(r["status"] == "ok" for r in rows)
            else "partial",
            "tasks": rows,
            "latest_price": prices[0],
            "archived_bars": prices[1],
            "tavily_configured": get_tavily_status()["configured"],
        }


def main():
    parser = argparse.ArgumentParser(description="QuantDesk daily journal")
    parser.add_argument("action", choices=["run", "status", "reports", "import-local"])
    args = parser.parse_args()
    root = get_root()
    if args.action == "run":
        from .scheduler import _try_api_scheduler_call, run_scheduled_sync

        try:
            out = run_scheduled_sync(trigger_kind="daily", root=root)
        except Exception as exc:
            if "lock" not in str(exc).lower():
                raise
            out = _try_api_scheduler_call(
                "POST", "/api/market/scheduler/run", json_body={"trigger_kind": "daily"}
            )
            if out is None:
                raise
        out = {k: v for k, v in out.items() if k != "feeds"}
        out["journal"] = status_report(root)
    elif args.action == "import-local":
        stocks = universe(root)
        if not stocks:
            parser.error("No active constituents")
        out = snapshot(root, stocks, clock().date().isoformat())
    elif args.action == "reports":
        with journal(root) as db:
            out = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT payload FROM evidence WHERE kind='web' ORDER BY received DESC LIMIT 20"
                )
            ]
    else:
        out = status_report(root)
    print(json.dumps(out, indent=2, default=str, ensure_ascii=False))


if __name__ == "__main__":
    main()
