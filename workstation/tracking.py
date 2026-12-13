"""Opt-in, separate forward observation ledger for completed assumed-cost runs."""

import hashlib
import json
from pathlib import Path

import pandas as pd

from . import data
from . import discovery as d
from .data_layer.daily import clock, journal


def signature():
    return hashlib.sha256(
        b"".join(
            Path(p).read_bytes()
            for p in [
                __file__,
                d.__file__,
                Path(__file__).parent / "engine" / "delivery.py",
                Path(__file__).parent / "engine" / "costs.py",
                Path(__file__).parent / "opportunities.py",
            ]
        )
    ).hexdigest()


def enroll(parent):
    with d.ledger() as db:
        run = d.job(db, parent)
    cfg = d.Scan(**run["config"])
    if (
        run["state"] != "complete"
        or not cfg.follow
        or cfg.mode != "assumed_current"
        or not cfg.constituents
    ):
        raise ValueError("Requires a completed assumed-cost basket with follow enabled")
    with data.database() as db:
        ids, _ = d.roster(db, cfg.constituents, cfg.roster_at)
        meta = json.loads(
            db.execute(
                "SELECT meta FROM datasets WHERE id=?", [cfg.dataset]
            ).fetchone()[0]
        )
    # Keep the entire original holdout outside the observed stream.
    last = pd.Timestamp(meta["last"]).date().isoformat()
    after = max(last, clock().date().isoformat())
    child = "follow-" + parent
    # Never re-train or perform a parameter sweep in the daily timer.
    follower = cfg.model_copy(
        update={
            "engines": [e for e in cfg.engines if e != "ML ranking"],
            "combinations": "single",
            "follow": False,
        }
    )
    with d.ledger() as db:
        existing = db.execute("SELECT state FROM scans WHERE id=?", [child]).fetchone()
        if existing and existing[0] != "observing":
            raise ValueError("Closed observation series cannot be restarted.")
        db.execute(
            "INSERT OR IGNORE INTO followers VALUES(?,?,?,?,?,?)",
            [
                parent,
                child,
                after,
                json.dumps(ids),
                last,
                "Waiting for new observed sessions",
            ],
        )
        db.execute(
            "INSERT OR IGNORE INTO scans(id,config,state,done,total,revision,message) VALUES(?,?,'observing',0,0,?,?)",
            [
                child,
                follower.model_dump_json(),
                signature(),
                "Daily follow · waiting for fresh data",
            ],
        )
    return child


def update_all(root, day):
    if (
        Path(root).resolve() != Path(data.ROOT).resolve()
        or not (Path(root) / "discovery.sqlite").exists()
    ):
        return
    with d.ledger() as db:
        rows = db.execute("SELECT * FROM followers").fetchall()
    for row in rows:
        try:
            advance(root, row, day)
        except Exception as exc:  # noqa: BLE001 - isolate follower from completed jobs
            with d.ledger() as db:
                msg = "Daily follow paused · " + str(exc)[:160]
                db.execute(
                    "UPDATE followers SET note=? WHERE parent=?", [msg, row["parent"]]
                )
                db.execute("UPDATE scans SET message=? WHERE id=?", [msg, row["child"]])


def advance(root, row, day):
    child = row["child"]
    ids = json.loads(row["roster"])
    with d.ledger() as db:
        info = d.job(db, child)
    if info["revision"] != signature():
        raise ValueError(
            "Code changed. Start a separate trial before tracking with new logic."
        )
    cfg = d.Scan(**info["config"])
    with data.database() as db:
        meta = json.loads(
            db.execute(
                "SELECT meta FROM datasets WHERE id=?", [cfg.dataset]
            ).fetchone()[0]
        )
    last = pd.Timestamp(meta["last"]).date().isoformat()
    with journal(root) as db:
        rows = db.execute(
            "SELECT * FROM prices WHERE day>? AND day<=? ORDER BY day", [last, day]
        ).fetchall()
        factors = db.execute("SELECT * FROM factors WHERE day=?", [day]).fetchall()
    if not rows:
        return
    frame = pd.DataFrame([dict(r) for r in rows if ids.get(r["iid"]) == r["symbol"]])
    if frame.empty:
        return
    frame = frame.rename(columns={"opening": "open", "closing": "close"})
    for key in ("open", "close", "volume"):
        frame[key] = pd.to_numeric(frame[key], errors="coerce")
    frame = frame[
        (frame.open > 0)
        & (frame.close > 0)
        & (frame.volume > 0)
        & (frame[["open", "close", "volume"]] < float("inf")).all(axis=1)
    ]
    if frame.empty:
        return
    prices = frame.pivot(index="day", columns="symbol", values="close").sort_index()
    bars = frame.set_index(["day", "symbol"])
    features = pd.DataFrame(
        [
            {
                "symbol": v["symbol"],
                "known": pd.Timestamp(v["received"]),
                "sector": v["sector"],
                "fundamental": v["margin"],
                "macro": None
                if v["flow"] is None
                else (1 if v["flow"] > 0 else -1 if v["flow"] < 0 else 0),
            }
            for v in factors
            if ids.get(v["iid"]) == v["symbol"]
        ]
    )
    fee = d.AssumedDelivery(cfg.slip_bps)
    for i, session in enumerate(prices.index):
        if session <= row["last_day"]:
            continue
        with d.ledger() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT last_day FROM followers WHERE child=?", [child]
            ).fetchone()
            if previous is None:
                return
            if previous[0] >= session:
                continue
            # Step numbers are persisted independently of later provider corrections.
            step = d.job(db, child)["done"]
            now = clock()
            current = session == day == now.date().isoformat() and now.hour >= 16
            eligible = current and session > row["after_day"] and i >= cfg.lookback
            if eligible:
                window = prices.iloc[i - cfg.lookback : i + 1]
                # A daily report is written after close using only evidence already received.
                note = d.step_day(
                    db,
                    child,
                    step,
                    session,
                    window,
                    bars,
                    set(ids.values()),
                    features,
                    cfg,
                    fee,
                    decision_at=pd.Timestamp(now),
                )
            else:
                d.settle(db, child, step, session, bars, cfg, fee)
                note = "Collecting fresh lookback or missed close · no retrospective signal"
            message = f"{session} · daily observation · assumed fees · {note}"
            db.execute(
                "UPDATE scans SET done=done+1,total=total+1,message=? WHERE id=?",
                [message, child],
            )
            db.execute(
                "UPDATE followers SET last_day=?,note=? WHERE child=?",
                [session, message, child],
            )
