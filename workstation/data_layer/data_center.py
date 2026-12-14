"""Versioned local research datasets. Never write into trading feeds."""

import argparse
import hashlib
import io
import json
import os
import sqlite3
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from tempfile import NamedTemporaryFile

import httpx
import pandas as pd
from fastapi import APIRouter, HTTPException

from .. import data
from .center_sources import DATES, URLS, parse

router = APIRouter(prefix="/api/data-center")


def now():
    return datetime.now(UTC).isoformat()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def immutable(path, raw):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as fp:
        fp.write(raw)
        fp.flush()
        try:
            os.link(fp.name, path)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise ValueError("checksum conflict")


def database(root):
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "registry.sqlite", timeout=20)
    db.row_factory = sqlite3.Row
    db.executescript("""
 create table if not exists receipts(dataset_id,source_url,fetched_at,sha256,primary key(dataset_id,fetched_at));
 create table if not exists dataset_registry(
 dataset_id text primary key,category text,source_name text,licence text,source_url text,sha256 text,
 start_date date,end_date date,actual_obs integer,expected_obs integer,missing_obs integer,completeness_pct real,
 has_release_timestamp integer,identity_verified integer,quality_score real,backtest_eligible integer,
 last_updated text,relative_path text,parquet_sha256 text,policy text,
 check(backtest_eligible=0 or (coalesce(completeness_pct,0)>=98 and has_release_timestamp=1 and identity_verified=1)));
 create table if not exists audits(audited_at,dataset_id,metadata);
 create table if not exists failures(dataset_id primary key,attempted_at,reason);""")
    return db


def receive(root, k, raw, stamp):
    if not raw or len(raw) > 64000000:
        raise ValueError("empty or oversize source")
    sha = digest(raw)
    immutable(root / "bronze" / sha, raw)
    with closing(database(root)) as db, db:
        db.execute(
            "insert or ignore into receipts values(?,?,?,?)", (k, URLS[k], stamp, sha)
        )


def publish(
    root,
    db,
    k,
    cat,
    title,
    licence,
    f,
    expected,
    url,
    sha,
    stamp,
    policy="Observation dates only. Release history unknown.",
):
    if f.empty:
        raise ValueError("no observations")
    f = f.copy()
    f["day"] = pd.to_datetime(f.day, errors="raise")
    if f.day.isna().any() or (
        k in URLS
        and k not in DATES
        and k not in ("rain", "equity", "action_archive")
        and f.day.duplicated().any()
    ):
        raise ValueError("invalid dates")
    f.sort_values("day", kind="stable", inplace=True)
    if "available_at" not in f:
        f["available_at"] = pd.NaT
    # Repeat downloads are new receipts, but identical bytes keep the first ingestion clock.
    if k in URLS:
        first = db.execute(
            "select min(fetched_at) from receipts where dataset_id=? and sha256=?",
            (k, sha),
        ).fetchone()[0]
        stamp = first or stamp
    f["ingested_at"] = stamp
    f["source_sha256"] = sha
    n = len(f)
    if expected is not None and expected < n:
        raise ValueError("invalid denominator")
    pct = n * 100 / expected if expected else None
    out = io.BytesIO()
    f.to_parquet(out, index=False, compression="zstd")
    raw = out.getvalue()
    sig = digest(raw)
    path = f"silver/{cat}/{k}/{sig}.parquet"
    immutable(root / path, raw)
    row = (
        k,
        cat,
        title,
        licence,
        url,
        sha,
        str(f.day.min().date()),
        str(f.day.max().date()),
        n,
        expected,
        expected - n if expected else None,
        pct,
        int(f.available_at.notna().all()),
        0,
        None,
        0,
        stamp,
        path,
        sig,
        policy,
    )
    with db:
        db.execute(
            "insert or replace into dataset_registry values("
            + ",".join("?" * len(row))
            + ")",
            row,
        )
        db.execute(
            "insert into audits values(?,?,?)",
            (
                now(),
                k,
                json.dumps(
                    dict(
                        db.execute(
                            "select * from dataset_registry where dataset_id=?", (k,)
                        ).fetchone()
                    )
                ),
            ),
        )
        db.execute("delete from failures where dataset_id=?", (k,))


def fail(db, k, e):
    with db:
        db.execute(
            "insert or replace into failures values(?,?,?)",
            (k, now(), f"{type(e).__name__} {str(e)[:140]}"),
        )
    print(k, type(e).__name__, str(e)[:120], flush=True)


def fetch(root, k):
    with httpx.stream("GET", URLS[k], follow_redirects=True, timeout=25) as res:
        res.raise_for_status()
        raw = bytearray()
        for chunk in res.iter_bytes():
            raw.extend(chunk)
            if len(raw) > 64000000:
                raise ValueError("response too large")
        receive(root, k, bytes(raw), now())


def rebuild(root, online=False):
    from .center_local import build_local

    base = root / "data-center"
    with closing(database(base)) as db:
        errors = {}
        if online:
            with ThreadPoolExecutor(3) as ex:
                jobs = {k: ex.submit(fetch, base, k) for k in URLS}
                for i, (k, job) in enumerate(jobs.items(), 1):
                    try:
                        job.result()
                    except (
                        httpx.HTTPError,
                        OSError,
                        ValueError,
                        sqlite3.Error,
                        zipfile.BadZipFile,
                        KeyError,
                        IndexError,
                        TypeError,
                    ) as e:
                        errors[k] = e
                    print(f"Fetched or checked {i}/{len(jobs)} · {k}", flush=True)
        for i, k in enumerate(URLS, 1):
            print(f"Auditing {i}/{len(URLS)} · {k}", flush=True)
            try:
                r = db.execute(
                    "select * from receipts where dataset_id=? and source_url=? order by fetched_at desc limit 1",
                    (k, URLS[k]),
                ).fetchone()
                if not r:
                    raise ValueError("source not cached")
                raw = (base / "bronze" / r["sha256"]).read_bytes()
                if digest(raw) != r["sha256"]:
                    raise ValueError("raw hash mismatch")
                publish(
                    base, db, k, *parse(k, raw), URLS[k], r["sha256"], r["fetched_at"]
                )
            except (
                httpx.HTTPError,
                OSError,
                ValueError,
                sqlite3.Error,
                zipfile.BadZipFile,
                KeyError,
                IndexError,
                TypeError,
            ) as e:
                fail(db, k, e)
        for k, e in errors.items():
            fail(db, k, e)
        with db:
            db.execute(
                "delete from failures where dataset_id in ('macro_join','local_evidence','panel_join')"
            )
        build_local(root, base, db)


def report(root):
    path = root / "data-center" / "registry.sqlite"
    if not path.exists():
        return {"datasets": [], "failures": []}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return {
            "datasets": [
                dict(r)
                for r in db.execute(
                    "select * from dataset_registry order by category,dataset_id"
                )
            ],
            "failures": [dict(r) for r in db.execute("select * from failures")],
        }


@router.get("")
def overview():
    return report(data.ROOT)


@router.get("/{key}")
def sample(key: str):
    r = next((x for x in overview()["datasets"] if x["dataset_id"] == key), None)
    if not r:
        raise HTTPException(404, "Unknown dataset")
    raw = (data.ROOT / "data-center" / r["relative_path"]).read_bytes()
    if digest(raw) != r["parquet_sha256"]:
        raise HTTPException(409, "Checksum mismatch")
    f = pd.read_parquet(io.BytesIO(raw)).tail(10).iloc[::-1]
    return json.loads(f.to_json(orient="records", date_format="iso"))


def main():
    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--sync", action="store_true")
    mode.add_argument("--offline", action="store_true")
    args = p.parse_args()
    if args.sync or args.offline:
        rebuild(data.ROOT, args.sync)
    out = report(data.ROOT)
    for r in out["datasets"]:
        print(
            r["category"],
            r["dataset_id"],
            r["start_date"],
            r["end_date"],
            r["actual_obs"],
            "/",
            r["expected_obs"] or "?",
            r["source_name"],
        )
    print("Research only. Refresh failures:", out["failures"])


if __name__ == "__main__":
    main()
