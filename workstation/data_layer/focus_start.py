"""Launch the two-asset research view after a serialized, foreground refresh."""

import csv
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from zoneinfo import ZoneInfo

import duckdb
import httpx

from . import focus
from .downloader import access_token, sync_upstox_per_instrument_incremental
from .focus_extra import EXTRAS

GOLD_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/GC%3DF?range=1y&interval=1d"
)
IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")


def atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(content)
    os.replace(tmp.name, path)


def archive(root):
    dest = root / "archive" / "saved-datasets"
    dest.mkdir(parents=True, exist_ok=True)
    with closing(duckdb.connect(str(root / "catalog.duckdb"), read_only=True)) as db:
        names = {
            key: json.loads(meta).get("name")
            for key, meta in db.execute("select id,meta from datasets").fetchall()
        }
    records = []
    for p in sorted(root.glob("*.parquet")):
        label = names.get(p.stem) or "Unregistered dataset"
        slug = re.sub("[^a-z0-9]+", "-", label.lower()).strip("-")[:110]
        content = p.read_bytes()
        sha = hashlib.sha256(content).hexdigest()
        target = dest / f"{slug}--{p.stem[:12]}--{sha[:12]}.parquet"
        if not target.exists():
            atomic(target, content)
        if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise ValueError("Archive checksum mismatch")
        records.append(
            {"name": label, "file": target.name, "original": p.name, "sha256": sha}
        )
    atomic(
        dest / "inventory.json",
        json.dumps(records, indent=2, ensure_ascii=False).encode(),
    )
    return len(records)


def targets(root, folder):
    today = datetime.now(IST).date().isoformat()
    with (folder / "m.csv").open() as f:
        symbols = {
            r["symbol"]
            for r in csv.DictReader(f)
            if r["index_name"] == "Nifty 50"
            and r["valid_from"] <= today
            and (not r["valid_to"] or today < r["valid_to"])
        }
    with closing(duckdb.connect(str(root / "catalog.duckdb"), read_only=True)) as db:
        pairs = db.execute(
            """select symbol,internal_id from instrument_master where active and segment='NSE_EQ' and symbol in (select unnest(?)) order by symbol""",
            [sorted(symbols)],
        ).fetchall()
    if len(symbols) != 50 or len(pairs) != 50 or {r[0] for r in pairs} != symbols:
        raise ValueError("Check Nifty 50 symbol mapping")
    return [
        {
            "symbol": "NIFTY50_IDX",
            "instrument_id": "NSE_INDEX|Nifty 50",
            "segment": "NSE_INDEX",
            "timeframe": "1d",
            "adjustment": "raw",
        }
    ] + [
        {
            "symbol": s,
            "instrument_id": i,
            "segment": "NSE_EQ",
            "timeframe": "1d",
            "adjustment": "vendor-adjusted",
        }
        for s, i in pairs
    ]


def gold(client, folder):
    r = client.get(GOLD_URL, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    chart = r.json()["chart"]["result"][0]
    if chart["meta"]["symbol"] != "GC=F" or chart["meta"]["currency"] != "USD":
        raise ValueError("Unexpected gold instrument")
    now = datetime.now(UTC)
    path = folder / "gold_updates.csv"
    prices = {}
    if path.exists():
        with path.open() as f:
            prices = {
                row["day"]: (row["price"], row["received"]) for row in csv.DictReader(f)
            }
    valid = 0
    for stamp, px in zip(
        chart["timestamp"], chart["indicators"]["quote"][0]["close"], strict=True
    ):
        day = datetime.fromtimestamp(stamp, NY)
        if (
            not px
            or not math.isfinite(px)
            or px <= 0
            or day.replace(hour=17, minute=0, second=0) >= now
        ):
            continue
        valid += 1
        prices.setdefault(day.date().isoformat(), (px, now.isoformat()))
    if not valid:
        raise ValueError("No closed gold quotes")
    atomic(
        path,
        (
            "day,price,received\n"
            + "".join(f"{d},{p},{t}\n" for d, (p, t) in sorted(prices.items()))
        ).encode(),
    )


def refresh(root):
    folder = root / "focus_sources"
    warnings = []

    def step(label, action):
        print(label, flush=True)
        try:
            return action()
        except (
            ValueError,
            KeyError,
            TypeError,
            IndexError,
            RuntimeError,
            OSError,
            ImportError,
            httpx.HTTPError,
            duckdb.Error,
            sqlite3.Error,
        ) as exc:
            warnings.append(f"{label} · {type(exc).__name__}")
            print(warnings[-1], flush=True)

    from .issuer_ledger import update_daily
    step("NSE issuer disclosures",lambda:update_daily(root))
    print("[1/4] Checking saved datasets", flush=True)
    print(archive(root), "named copies verified", flush=True)
    if not (folder / "m.csv").exists():
        with tempfile.TemporaryDirectory(dir=root) as td:
            focus.refresh(Path(td))
            shutil.copytree(td, folder, dirs_exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as td:
        stage = Path(td)
        shutil.copytree(folder, stage, dirs_exist_ok=True)
        transport = step(
            "Connecting to public feeds",
            lambda: httpx.Client(timeout=18, follow_redirects=True),
        )
        with transport or nullcontext() as client:

            def roster():
                import io

                import pandas as pd

                r = client.get(focus.url("m.csv"))
                r.raise_for_status()
                df = pd.read_csv(io.BytesIO(r.content))
                members = df[df.index_name == "Nifty 50"]
                if len(members) < len(pd.read_csv(folder / "m.csv")):
                    raise ValueError("Short membership archive")
                members.to_csv(stage / "m.csv", index=False)
                try:
                    targets(root, stage)
                except Exception:
                    shutil.copy(folder / "m.csv", stage)
                    raise

            if client:
                step("[2/4] Nifty 50 membership", roster)

            if client and not (stage / "weights.csv").exists():

                def weights():
                    from .focus_extra import anchors

                    r = client.get(EXTRAS["weights.csv"])
                    r.raise_for_status()
                    (stage / "weights.csv").write_bytes(r.content)
                    try:
                        anchors(stage)
                    except Exception:
                        (stage / "weights.csv").unlink()
                        raise

                step("Nifty 50 historical percentages", weights)

            def equity():
                instruments = targets(root, stage)
                if not access_token():
                    warnings.append(
                        "Upstox token unavailable · using saved Nifty prices"
                    )
                    return
                now = datetime.now(IST)
                end = now.date() - timedelta(days=int(now.hour < 16))
                while end.weekday() > 4:
                    end -= timedelta(days=1)
                res = sync_upstox_per_instrument_incremental(
                    targets_override=instruments,
                    root=root,
                    target_end=end.isoformat(),
                    startup=True,
                )
                print("Upstox", res["status"], "added", res["rows_added"], flush=True)
                if res["status"] != "OK" or res["instruments_failed"]:
                    warnings.append("Upstox · " + res["status"])

            step("Nifty 50 index and member closes", equity)
            if client:

                def update(name):
                    import io

                    import pandas as pd

                    r = client.get(EXTRAS[name] if name in EXTRAS else focus.url(name))
                    r.raise_for_status()
                    new = pd.read_csv(io.BytesIO(r.content))
                    if (folder / name).exists():
                        old = pd.read_csv(folder / name)
                        if list(new.columns) != list(old.columns) or not set(
                            old.iloc[:, 0]
                        ).issubset(new.iloc[:, 0]):
                            raise ValueError("Incomplete time series")
                    (stage / name).write_bytes(r.content)

                with ThreadPoolExecutor(max_workers=4) as pool:
                    jobs = [
                        pool.submit(
                            step, "[3/4] COMEX gold", lambda: gold(client, stage)
                        )
                    ]
                    for key in ("real.csv", "vix.csv", "brent.csv"):
                        jobs.append(
                            pool.submit(step, key, lambda name=key: update(name))
                        )
                    for job in jobs:
                        job.result()
        print("[4/4] Building and validating focus.duckdb", flush=True)
        try:
            catalog = (root / "catalog.duckdb").stat()
            stamp = root / "focus-inputs.sha256"
            dbpath = root / "focus.duckdb"
            digest = hashlib.sha256(f"{catalog.st_size}-{catalog.st_mtime_ns}".encode())
            for path in sorted(stage.iterdir()) + [
                Path(__file__),
                Path(focus.__file__),
                Path(__file__).with_name("focus_extra.py"),
            ]:
                if path.is_file():
                    digest.update(path.name.encode())
                    digest.update(hashlib.sha256(path.read_bytes()).digest())

            def signature():
                return f"{digest.hexdigest()} {dbpath.stat().st_mtime_ns}"

            if dbpath.exists() and stamp.exists() and stamp.read_text() == signature():
                print("Inputs unchanged · reusing validated database", flush=True)
            else:
                focus.build(root, stage)
                atomic(stamp, signature().encode())
        except Exception as exc:
            if not (root / "focus.duckdb").exists():
                raise
            warnings.append(
                "Rebuild failed · "
                + type(exc).__name__
                + " · previous database retained"
            )
        else:
            for name in (
                "gold_updates.csv",
                "weights.csv",
                "m.csv",
                "real.csv",
                "vix.csv",
                "brent.csv",
            ):
                if (stage / name).exists():
                    os.replace(stage / name, folder / name)
    with closing(duckdb.connect(str(root / "focus.duckdb"), read_only=True)) as db:
        index, count = db.execute(
            "select max(day),count(closing) from panel where day=(select max(day) from idx)"
        ).fetchone()
        latest = db.execute(
            "select max(day) from observations where series='GOLD'"
        ).fetchone()[0]
        if count != 50:
            warnings.append(f"{count}/50 closes on latest index day")
    from .nse_evidence import backfill, publish, refresh_if_due

    step(
        "NSE Indices and corporate action archive", lambda: refresh_if_due(root, index)
    )
    step("Resuming legacy NSE daily files", lambda: backfill(root))
    step("Publishing daily datasets to terminal", lambda: publish(root))
    status = {
        "checked": datetime.now(IST).isoformat(timespec="seconds"),
        "nifty": str(index),
        "gold": str(latest),
        "closes": count,
        "warnings": warnings,
    }
    print(json.dumps(status, indent=2, ensure_ascii=False), flush=True)
    return status


def application(status):
    """Keep all terminal routes. Scope only the saved dataset picker."""
    from ..api import app

    with closing(
        duckdb.connect(str(Path(focus.data.ROOT) / "focus.duckdb"), read_only=True)
    ) as db:
        symbols = {
            row[0]
            for row in db.execute(
                "select distinct symbol from members union select distinct symbol from eod"
            ).fetchall()
        }
    app.state.focus_symbols = symbols | {
        "NIFTY50_IDX",
        "NIFTY50",
        "NIFTY 50",
        "GOLD",
        "GC=F",
        "GOLDBEES",
    }
    app.state.startup_status = status
    return app


def main():
    import time

    import uvicorn

    root = Path(focus.data.ROOT)
    if not (root / "catalog.duckdb").is_file():
        raise SystemExit(
            "Missing local market catalog. Restore the workstation data directory first."
        )
    port = int(os.getenv("PORT", "8767"))
    with (root / "focus-start.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("QuantDesk is already updating or open.")
        status = refresh(root)
        server = uvicorn.Server(
            uvicorn.Config(application(status), host="127.0.0.1", port=port)
        )

        def launch():
            while not server.started:
                time.sleep(0.2)
            webbrowser.open(f"http://127.0.0.1:{port}/")

        if os.getenv("QUANTDESK_OPEN_BROWSER", "1") == "1":
            Thread(target=launch, daemon=True).start()
        server.run()


if __name__ == "__main__":
    main()
