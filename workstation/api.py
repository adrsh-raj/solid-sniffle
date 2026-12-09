import hashlib
import json
import threading
from typing import Literal
from contextlib import asynccontextmanager
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import data
from .upstox_feed import router as upstox_router
from .engine.replay import run
from .engine.basket import aggregate
from .strategies.ma import MovingAverage, Parameters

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
    yield


app = FastAPI(title="QuantDesk research workstation", lifespan=lifespan)


app.include_router(upstox_router)


@app.exception_handler(ValueError)
async def invalid(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=422)


class RunRequest(BaseModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    symbol: str | None = None
    strategy: Literal["MA crossover", "Channel breakout", "Channel reversal"] = (
        "MA crossover"
    )
    adjusted: bool = False
    mode: Literal["event", "vectorised"] = "vectorised"
    params: Parameters = Field(default_factory=Parameters)
    capital: float = Field(100000, gt=0, le=1e12, allow_inf_nan=False)


@app.get("/api/strategy")
def strategy():
    return dict(
        name=MovingAverage.name,
        parameters=Parameters.model_json_schema(),
        version=VERSION,
    )


@app.get("/api/datasets")
def datasets():
    with lock, data.database() as db:
        return [
            json.loads(x[0])
            for x in db.execute(
                "SELECT meta FROM datasets WHERE json_extract_string(meta, '$.synthetic') = 'false' ORDER BY id"
            ).fetchall()
        ]


def upload(file):
    raw = file.file.read(64 * 1024 * 1024 + 1)
    if len(raw) > 64 * 1024 * 1024:
        raise HTTPException(413, "64 MiB import limit")
    return data.read_upload(file.filename or "", raw)


@app.post("/api/preview")
def preview(file: UploadFile = File()):
    frame = upload(file)
    return dict(
        columns=list(frame.columns),
        sample=json.loads(frame.head(4).to_json(orient="records", date_format="iso")),
    )


@app.post("/api/datasets")
def ingest(
    file: UploadFile = File(),
    mapping: str = Form(),
    adjustment: str = Form("unknown"),
    synthetic: bool = Form(False),
    calendar: UploadFile | None = File(None),
):
    fields = json.loads(mapping)
    if not isinstance(fields, dict) or not all(
        isinstance(v, str) for v in fields.values()
    ):
        raise ValueError("Invalid column mapping")
    frame = upload(file)
    sessions = upload(calendar) if calendar else None
    with lock:
        return data.snapshot(
            frame, fields, file.filename, adjustment, synthetic, sessions
        )


@app.post("/api/runs")
def simulate(req: RunRequest):
    config = dict(
        **req.model_dump(),
        engine=VERSION,
        costs="zero",
        execution="next_open",
    )
    key = data.digest(json.dumps(config, sort_keys=True).encode())
    with lock, data.database() as db:
        row = db.execute("SELECT result FROM runs WHERE id=?", [key]).fetchone()
        if row:
            result = json.loads(row[0])
        else:
            meta = db.execute(
                "SELECT meta FROM datasets WHERE id=?", [req.dataset]
            ).fetchone()
            if not meta:
                raise HTTPException(404, "Dataset absent")
            bars = pd.read_parquet(
                data.ROOT / (req.dataset + ".parquet"),
                filters=[("symbol", "=", req.symbol)]
                if req.symbol is not None
                else None,
            )
            if bars.empty:
                raise ValueError("Symbol absent from dataset")
            if req.adjusted and not json.loads(meta[0]).get("has_actions"):
                raise ValueError("Map action columns on a raw dataset first")
            if req.symbol is not None:
                result = run(
                    bars, req.params, req.capital, req.mode, req.adjusted, req.strategy
                )
            else:
                allocation = req.capital / bars.symbol.nunique()
                members, details = [], []
                db.execute("BEGIN TRANSACTION")
                for symbol, part in bars.groupby("symbol"):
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
                        synthetic=json.loads(meta[0])["synthetic"],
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
            result.update(
                id=key, config=config, synthetic=json.loads(meta[0])["synthetic"]
            )
            db.execute(
                "INSERT INTO runs VALUES (?,?)",
                [key, json.dumps(result, allow_nan=False)],
            )
            if req.symbol is None:
                db.execute("COMMIT")
        db.execute("INSERT INTO trials(run_id) VALUES (?)", [key])
        result["trial_count"] = db.execute("SELECT count(*) FROM trials").fetchone()[0]
        return result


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
