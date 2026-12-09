from __future__ import annotations

import hashlib
import json
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from . import data, jobs
from .data_layer.calendar import BUILTIN_CALENDARS
from .data_layer.reference import (
    compute_capability_matrix,
    get_linkage_graph,
    get_taxonomy,
    register_instruments,
    register_membership_intervals,
    resolve_scope,
    save_linkage_graph,
    save_taxonomy,
)
from .data_layer.store import connect, current_code_version
from .data_layer.synthetic import SyntheticMode, generate_synthetic_dataset
from .engine.basket import aggregate
from .engine.replay import run
from .schemas import (
    LinkageEdge,
    PositiveFloat,
    ScopeSelection,
    StrictModel,
    TaxonomySector,
)
from .strategies.ma import MovingAverage, Parameters
from .upstox_feed import router as upstox_router

lock = threading.RLock()
HERE = Path(__file__).parent
VERSION = hashlib.sha256(
    b"".join(
        (HERE / name).read_bytes()
        for name in (
            "engine/replay.py",
            "engine/basket.py",
            "strategies/ma.py",
            "strategies/channel.py",
        )
    )
).hexdigest()


@asynccontextmanager
async def lifespan(app):
    with data.database():
        pass
    jobs.recover_interrupted_jobs(data.ROOT)
    yield


app = FastAPI(title="QuantDesk research workstation", version="0.2.0", lifespan=lifespan)
app.include_router(upstox_router)


@app.exception_handler(ValueError)
async def invalid(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=422)


class RunRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    symbol: str | None = None
    strategy: Literal["MA crossover", "Channel breakout", "Channel reversal"] = "MA crossover"
    adjusted: bool = False
    mode: Literal["event", "vectorised"] = "vectorised"
    params: Parameters = Field(default_factory=Parameters)
    capital: PositiveFloat = Field(100000.0, le=1e12)
    seed: int | None = None


class SyntheticRequest(StrictModel):
    seed: int = 314159
    periods: int = Field(180, ge=10, le=2500)
    start_date: str = "2024-01-01"
    mode: SyntheticMode = "planted_trend"
    symbols: list[str] | None = None
    include_corporate_actions: bool = True
    include_membership_changes: bool = True


@app.get("/api/strategy")
def strategy():
    return {
        "name": MovingAverage.name,
        "parameters": Parameters.model_json_schema(),
        "version": VERSION,
    }


@app.get("/api/datasets")
def datasets(include_synthetic: bool = Query(False)):
    with lock, data.database() as db:
        if include_synthetic:
            rows = db.execute("SELECT meta FROM datasets ORDER BY id").fetchall()
        else:
            rows = db.execute(
                "SELECT meta FROM datasets WHERE json_extract_string(meta, '$.synthetic') = 'false' ORDER BY id"
            ).fetchall()
        return [json.loads(x[0]) for x in rows]


@app.get("/api/datasets/{key}/quality")
def dataset_quality(key: str):
    with lock, data.database() as db:
        row = db.execute("SELECT meta FROM datasets WHERE id=?", [key]).fetchone()
        if not row:
            raise HTTPException(404, "Dataset absent")
        return json.loads(row[0])


@app.get("/api/datasets/{key}/as-of")
def dataset_as_of(
    key: str,
    decision_time: str = Query(...),
    requested_end: str | None = Query(None),
    symbol: str | None = Query(None),
):
    try:
        frame = data.load_bars_as_of(
            key,
            decision_time,
            requested_end=requested_end,
            symbol=symbol,
        )
    except KeyError:
        raise HTTPException(404, "Dataset absent") from None
    records = json.loads(frame.to_json(orient="records", date_format="iso"))
    return {"dataset": key, "decision_time": decision_time, "rows": len(records), "bars": records}


@app.post("/api/datasets/synthetic")
def create_synthetic(req: SyntheticRequest):
    bundle = generate_synthetic_dataset(
        seed=req.seed,
        periods=req.periods,
        start_date=req.start_date,
        mode=req.mode,
        symbols=req.symbols,
        include_corporate_actions=req.include_corporate_actions,
        include_membership_changes=req.include_membership_changes,
    )
    frame = bundle["frame"]
    mapping = {
        k: k
        for k in (
            "timestamp",
            "symbol",
            "instrument_id",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "share_multiplier",
            "dividend",
            "available_at",
        )
    }
    with lock:
        meta = data.snapshot(
            frame,
            mapping,
            bundle["name"],
            bundle["adjustment"],
            synthetic=True,
            provider="synthetic",
            segment="NSE_EQ",
        )
        register_instruments(bundle["instruments"], root=data.ROOT)
        register_membership_intervals(bundle["membership_intervals"], root=data.ROOT)
        with connect(data.ROOT) as db:
            for act in bundle["corporate_actions"]:
                db.execute(
                    "INSERT OR REPLACE INTO corporate_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        act["instrument_id"],
                        act["symbol"],
                        act["ex_date"],
                        act["available_at"],
                        act["action_type"],
                        act["shares_per_old"],
                        act["cash_per_old"],
                        act["supported"],
                        act["unsupported_reason"],
                        act["source"],
                    ],
                )
        return meta


def upload(file):
    raw = file.file.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise HTTPException(413, "64 MiB import limit")
    return raw, data.read_upload(file.filename or "", raw)


@app.post("/api/preview")
def preview(file: Annotated[UploadFile, File()]):
    _, frame = upload(file)
    return {
        "columns": list(frame.columns),
        "sample": json.loads(frame.head(4).to_json(orient="records", date_format="iso")),
    }


@app.post("/api/datasets")
def ingest(
    file: Annotated[UploadFile, File()],
    mapping: Annotated[str, Form()],
    adjustment: Annotated[str, Form()] = "unknown",
    synthetic: Annotated[bool, Form()] = False,
    calendar: Annotated[UploadFile | None, File()] = None,
    calendar_id: Annotated[str | None, Form()] = None,
    deduplicate_identical: Annotated[bool, Form()] = False,
    provider: Annotated[str, Form()] = "upload",
    segment: Annotated[str, Form()] = "NSE_EQ",
):
    fields = json.loads(mapping)
    if not isinstance(fields, dict) or not all(
        isinstance(v, str) for v in fields.values()
    ):
        raise ValueError("Invalid column mapping")
    raw_bytes, frame = upload(file)
    sessions = upload(calendar)[1] if calendar else None
    with lock:
        receipt = data.save_raw_receipt(
            raw_bytes, file.filename or "upload", provider=provider, segment=segment, root=data.ROOT
        )
        return data.snapshot(
            frame,
            fields,
            file.filename or "upload",
            adjustment,
            synthetic,
            sessions,
            provider=provider,
            segment=segment,
            calendar_id=calendar_id,
            deduplicate_identical=deduplicate_identical,
            raw_sha256=receipt["sha256"],
        )


@app.get("/api/calendars")
def calendars():
    return {
        "calendars": [
            {
                "calendar_id": cid,
                "exchange": cal["exchange"],
                "coverage_start": cal["coverage_start"],
                "coverage_end": cal["coverage_end"],
                "session_count": len(cal["sessions"]),
                "holiday_count": len(cal["holidays"]),
                "special_sessions": cal["special_sessions"],
                "source": cal["source"],
                "version_hash": cal["version_hash"],
            }
            for cid, cal in BUILTIN_CALENDARS.items()
        ]
    }


@app.get("/api/taxonomy")
def read_taxonomy():
    return {"sectors": get_taxonomy(data.ROOT)}


@app.put("/api/taxonomy")
def update_taxonomy(sectors: list[TaxonomySector]):
    return {"sectors": save_taxonomy([s.model_dump() for s in sectors], data.ROOT)}


@app.get("/api/linkage-graph")
def read_linkage_graph():
    return {"edges": get_linkage_graph(data.ROOT)}


@app.put("/api/linkage-graph")
def update_linkage_graph(edges: list[LinkageEdge]):
    return {"edges": save_linkage_graph([e.model_dump(mode="json") for e in edges], data.ROOT)}


@app.post("/api/scope/resolve")
def resolve_research_scope(req: ScopeSelection):
    as_of = req.as_of.isoformat() if req.as_of else datetime.now(UTC).isoformat()
    return resolve_scope(
        scope_type=req.scope_type,
        as_of=as_of,
        symbols=req.symbols,
        sectors=req.sectors,
        industries=req.industries,
        universe_id=req.universe_id,
        group_members=req.symbols if req.scope_type == "BUSINESS_GROUP" else None,
        tradeable_only=req.tradeable_only,
        root=data.ROOT,
    )


@app.get("/api/capabilities")
def capabilities(dataset_id: str | None = Query(None)):
    meta = None
    if dataset_id:
        with lock, data.database() as db:
            row = db.execute("SELECT meta FROM datasets WHERE id=?", [dataset_id]).fetchone()
            if not row:
                raise HTTPException(404, "Dataset absent")
            meta = json.loads(row[0])
    return {"capabilities": compute_capability_matrix(meta, root=data.ROOT)}


def _execute_run(req: RunRequest, cancel_event: threading.Event | None = None) -> dict[str, Any]:
    config = dict(
        **req.model_dump(),
        engine=VERSION,
        costs="zero",
        execution="next_open",
    )
    key = data.digest(json.dumps(config, sort_keys=True).encode())
    attempt_id = uuid.uuid4().hex
    code_ver = current_code_version()

    try:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("Cancelled before execution")
        with lock, data.database() as db:
            row = db.execute("SELECT result FROM runs WHERE id=?", [key]).fetchone()
            if row:
                result = json.loads(row[0])
            else:
                meta_row = db.execute(
                    "SELECT meta FROM datasets WHERE id=?", [req.dataset]
                ).fetchone()
                if not meta_row:
                    raise HTTPException(404, "Dataset absent")
                meta = json.loads(meta_row[0])
                if req.adjusted and meta.get("has_unsupported_actions"):
                    raise ValueError(
                        "; ".join(meta.get("unsupported_action_reasons") or ["Unsupported corporate actions present"])
                    )
                parquet_file = Path(meta.get("parquet_path") or (data.ROOT / (req.dataset + ".parquet")))
                if not parquet_file.exists():
                    parquet_file = data.ROOT / (req.dataset + ".parquet")
                bars = pd.read_parquet(
                    parquet_file,
                    filters=[("symbol", "=", req.symbol)] if req.symbol is not None else None,
                )
                if bars.empty:
                    raise ValueError("Symbol absent from dataset")
                if req.adjusted and not meta.get("has_actions"):
                    raise ValueError("Map action columns on a raw dataset first")
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Cancelled during data load")
                if req.symbol is not None:
                    result = run(
                        bars, req.params, req.capital, req.mode, req.adjusted, req.strategy
                    )
                else:
                    allocation = req.capital / bars.symbol.nunique()
                    members, details = [], []
                    db.execute("BEGIN TRANSACTION")
                    try:
                        for symbol, part in bars.groupby("symbol"):
                            if cancel_event and cancel_event.is_set():
                                raise InterruptedError("Cancelled during basket replay")
                            member_config = dict(config, symbol=symbol, capital=allocation)
                            member_key = data.digest(
                                json.dumps(member_config, sort_keys=True).encode()
                            )
                            member = run(
                                part.reset_index(drop=True),
                                req.params,
                                allocation,
                                req.mode,
                                req.adjusted,
                                req.strategy,
                            )
                            member.update(
                                id=member_key,
                                config=member_config,
                                synthetic=meta["synthetic"],
                            )
                            db.execute(
                                "INSERT INTO runs VALUES (?,?) ON CONFLICT DO NOTHING",
                                [member_key, json.dumps(member, allow_nan=False)],
                            )
                            members.append(member)
                            details.append(
                                dict(
                                    symbol=symbol,
                                    id=member_key,
                                    bars=len(part),
                                    fills=len(member["fills"]),
                                    **member["metrics"],
                                )
                            )
                        result = aggregate(members, req.capital)
                        result["members"] = details
                        db.execute("COMMIT")
                    except Exception:
                        db.execute("ROLLBACK")
                        raise
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Cancelled before publishing run")
                result.update(
                    id=key, config=config, synthetic=meta["synthetic"]
                )
                db.execute(
                    "INSERT INTO runs VALUES (?,?) ON CONFLICT DO NOTHING",
                    [key, json.dumps(result, allow_nan=False)],
                )
        jobs.record_trial(
            attempt_id=attempt_id,
            config_id=key,
            run_id=key,
            dataset_id=req.dataset,
            strategy_id=req.strategy,
            status="succeeded",
            seed=req.seed,
            code_version=code_ver,
            params=req.params.model_dump(),
            root=data.ROOT,
        )
        with lock, data.database() as db:
            result["trial_count"] = db.execute("SELECT count(*) FROM trials").fetchone()[0]
        return result
    except InterruptedError as exc:
        jobs.record_trial(
            attempt_id=attempt_id,
            config_id=key,
            run_id=None,
            dataset_id=req.dataset,
            strategy_id=req.strategy,
            status="cancelled",
            seed=req.seed,
            code_version=code_ver,
            params=req.params.model_dump(),
            error=str(exc),
            root=data.ROOT,
        )
        raise
    except Exception as exc:
        jobs.record_trial(
            attempt_id=attempt_id,
            config_id=key,
            run_id=None,
            dataset_id=req.dataset,
            strategy_id=req.strategy,
            status="failed",
            seed=req.seed,
            code_version=code_ver,
            params=req.params.model_dump(),
            error=str(exc),
            root=data.ROOT,
        )
        raise


@app.post("/api/runs")
def simulate(req: RunRequest):
    return _execute_run(req)


@app.post("/api/jobs/runs")
def enqueue_run_job(req: RunRequest):
    def _worker(payload: dict[str, Any], cancel_event: threading.Event, report_progress):
        report_progress(0.25, "Loading dataset & validating parameters")
        parsed = RunRequest(**payload)
        report_progress(0.6, "Executing backtest")
        return _execute_run(parsed, cancel_event=cancel_event)

    return jobs.submit_job("backtest_run", req.model_dump(), _worker, root=data.ROOT)


@app.get("/api/jobs")
def get_jobs():
    return {"jobs": jobs.list_jobs(root=data.ROOT)}


@app.get("/api/jobs/{job_id}")
def get_job_status(job_id: str):
    job = jobs.get_job(job_id, root=data.ROOT)
    if not job:
        raise HTTPException(404, "Job absent")
    return job


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job_endpoint(job_id: str):
    try:
        return jobs.cancel_job(job_id, root=data.ROOT)
    except KeyError:
        raise HTTPException(404, "Job absent") from None


@app.get("/api/trials")
def get_trials():
    return jobs.list_trials(root=data.ROOT)


@app.get("/api/runs/{key}")
def result(key: str):
    with lock, data.database() as db:
        row = db.execute("SELECT result FROM runs WHERE id=?", [key]).fetchone()
        if not row:
            raise HTTPException(404, "Run absent")
        return json.loads(row[0])


if (HERE / "frontend/dist").is_dir():
    app.mount(
        "/", StaticFiles(directory=HERE / "frontend/dist", html=True), name="terminal"
    )
