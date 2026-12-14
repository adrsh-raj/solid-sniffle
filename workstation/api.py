from __future__ import annotations

import hashlib
import json
import math
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal

import numpy as np
import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import Field, ValidationError, model_validator

from . import data, jobs
from .comparison import (
    CombinationMethod,
    ComparisonPolicy,
    compare_runs,
    compute_marginal_contribution,
    delete_workspace,
    diff_two_runs,
    explore_combinations,
    get_workspace,
    list_workspaces,
    save_workspace,
)
from .data_layer.calendar import (
    CalendarState,
    import_authoritative_calendar,
    list_calendars,
    sync_nse_holiday_master,
)
from .data_layer.market_routes import (
    load_auxiliary_optional_data,
)
from .data_layer.market_routes import (
    router as market_router,
)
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
from .data_layer.store import connect, current_code_version, get_data_revision_token
from .data_layer.synthetic import SyntheticMode, generate_synthetic_dataset
from .engine.basket import aggregate
from .engine.capacity import analyze_capacity
from .engine.costs import (
    CostMode,
    CostScheduleName,
    SlippageModelName,
    get_effective_schedules,
    register_fee_schedule,
)
from .engine.metrics import compute_metrics
from .engine.replay import run
from .ic import (
    amend_preregistration,
    build_and_save_dossier,
    create_journal_entry,
    create_preregistration,
    evaluate_incubation_and_kill_criteria,
    export_ic_memo_html,
    export_ic_memo_pdf,
    get_dossier,
    ic_meeting_view,
    list_dossiers,
    list_ic_decisions,
    list_model_risk_register,
    list_preregistrations,
    record_ic_decision,
    record_paper_observation,
    search_journal,
    submit_post_mortem,
    upsert_model_risk,
)
from .portfolio import (
    OptimizerName,
    PortfolioConstraints,
    build_factor_risk_model,
    decompose_portfolio_risk,
    optimize_portfolio,
)
from .research_lab.combine import CombineMethod, combine_signals_walk_forward
from .research_lab.diagnostics import compute_signal_diagnostics, orthogonalise_signal
from .research_lab.runner import extract_strategy_signal_frame
from .research_lab.signals import (
    ForwardReturnBasis,
    PreprocessStep,
    apply_signal_pipeline,
)
from .risk import (
    RiskEngine,
    RiskLimits,
    ablate_risk_layers,
    compute_tail_risk,
    evaluate_stress_scenarios,
)
from .schemas import (
    FeeScheduleEntry,
    FiniteFloat,
    LinkageEdge,
    NonNegativeFloat,
    PartialFillPolicy,
    PositiveFloat,
    ScopeSelection,
    ShortLegPolicy,
    StrictModel,
    TaxonomySector,
)
from .signals.registry import STRATEGY_REGISTRY, get_strategy_plugin, list_strategies
from .strategies.ma import MovingAverage, Parameters
from .upstox_feed import router as upstox_router
from .validation import (
    break_down_regimes,
    combinatorial_purged_cv,
    deflated_sharpe_ratio,
    effective_independent_trials,
    ensure_holdout_registered,
    generate_validation_warnings,
    minimum_track_record_length,
    parameter_stability_scan,
    probabilistic_sharpe_ratio,
    probability_of_backtest_overfitting,
    run_cost_and_delay_stress,
    run_monte_carlo,
    run_placebo_tests,
    slice_excluding_holdout,
    unlock_holdout,
    walk_forward_validation,
)

lock = threading.RLock()
HERE = Path(__file__).parent
VERSION = hashlib.sha256(
    b"".join(
        (HERE / name).read_bytes()
        for name in (
            "engine/replay.py",
            "engine/basket.py",
            "engine/kernel.py",
            "engine/delivery.py",
            "engine/costs.py",
            "engine/metrics.py",
            "engine/capacity.py",
            "engine/parity.py",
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
    from .data_layer.scheduler import maybe_schedule_startup_catchup

    maybe_schedule_startup_catchup(data.ROOT)
    yield


app = FastAPI(title="QuantDesk research workstation", version="0.2.0", lifespan=lifespan)
app.include_router(upstox_router)
app.include_router(market_router)
from .discovery import router as discovery_router
app.include_router(discovery_router)
from .portfolio_replay import router as portfolio_router
app.include_router(portfolio_router)
from .data_layer.focus import router as focus_router
app.include_router(focus_router)
from .data_layer.investigations import router as intelligence_router
app.include_router(intelligence_router)
from .data_layer.data_center import router as center_router
app.include_router(center_router)
from .data_layer.constituents import router as timelines_router
app.include_router(timelines_router)


@app.exception_handler(ValueError)
async def invalid(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=422)


@app.exception_handler(ValidationError)
async def invalid_model(request, exc: ValidationError):
    return JSONResponse({"detail": str(exc)}, status_code=422)


class RunRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    symbol: str | None = None
    strategy: str = "MA crossover"
    adjusted: bool = False
    mode: Literal["event", "vectorised"] = "vectorised"
    params: dict[str, Any] = Field(default_factory=lambda: Parameters().model_dump())
    capital: PositiveFloat = Field(100000.0, le=1e12)
    seed: int | None = None
    cost_model: str = "zero"
    cost_mode: CostMode | None = None
    require_verified_calendar: bool = False
    slippage_model: SlippageModelName = "none"
    slippage_bps: NonNegativeFloat = 0.0
    impact_bps: NonNegativeFloat = 0.0
    cost_stress: PositiveFloat = 1.0
    participation_cap: FiniteFloat = Field(1.0, gt=0.0, le=1.0)
    delay_bars: int = Field(0, ge=0, le=20)
    partial_fill_policy: PartialFillPolicy = "limit_to_participation"
    short_leg_policy: ShortLegPolicy = "LONG_ONLY"
    lot_size: int = Field(1, ge=1)
    multiplier: PositiveFloat = 1.0
    has_futures_chain: bool = False
    include_analytics: bool = False
    respect_holdout: bool = False
    include_holdout: bool = False
    optional_data: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_strategy_and_params(self) -> RunRequest:
        sid = self.strategy.strip()
        if sid in ("MA crossover", "Channel breakout", "Channel reversal"):
            Parameters(**(self.params or {}))
        elif sid.upper() in STRATEGY_REGISTRY:
            plug = get_strategy_plugin(sid)
            plug.params_schema(**(self.params or {}))
        else:
            raise ValueError(f"Unknown strategy: {self.strategy}")
        return self


class CapacityRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    symbol: str
    strategy: Literal["MA crossover", "Channel breakout", "Channel reversal"] = "MA crossover"
    adjusted: bool = False
    mode: Literal["event", "vectorised"] = "vectorised"
    params: Parameters = Field(default_factory=Parameters)
    aum_levels: list[PositiveFloat] | None = None
    cost_model: CostScheduleName = "india_delivery"
    slippage_model: SlippageModelName = "sqrt_impact"
    slippage_bps: NonNegativeFloat = 0.0
    impact_bps: NonNegativeFloat = 25.0
    participation_cap: FiniteFloat = Field(0.05, gt=0.0, le=1.0)
    cost_stress: PositiveFloat = 1.0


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


@app.get("/api/strategies")
def list_all_strategies(
    dataset_id: Annotated[str | None, Query()] = None,
    symbol: Annotated[str | None, Query()] = None,
    position_mode: Annotated[ShortLegPolicy, Query()] = "LONG_ONLY",
):
    bars_sample = None
    meta: dict[str, Any] = {"synthetic": True}
    sector_map: dict[str, str] = {}
    if dataset_id:
        meta, bars_sample, sector_map = _load_dataset_bars_and_sectors(
            dataset_id, columns=["timestamp", "symbol", "instrument_id", "oi", "sector", "in_universe"]
        )
        if symbol and bars_sample is not None and not bars_sample.empty:
            bars_sample = bars_sample[bars_sample["symbol"].astype(str) == symbol].reset_index(drop=True)
    opt = load_auxiliary_optional_data(
        bars_sample if bars_sample is not None else pd.DataFrame(),
        is_synthetic=bool(meta.get("synthetic", True)),
        base_sector_map=sector_map,
        check_only=True,
    )
    return {
        "strategies": list_strategies(bars_sample, opt, position_mode=position_mode),
        "baseline_strategies": ["MA crossover", "Channel breakout", "Channel reversal"],
        "data_revision": get_data_revision_token(data.ROOT),
    }


@app.get("/api/strategies/{strategy_id}")
def strategy_detail(strategy_id: str):
    plug = get_strategy_plugin(strategy_id)
    return plug.metadata()


@app.get("/api/startup")
def startup_status():
    return getattr(app.state, "startup_status", {"warnings": []})


def visible_dataset(meta, allowed):
    if allowed is None:
        return True
    symbols = meta.get("symbols") or []
    return bool(symbols) and not meta.get("synthetic") and all(
        s in allowed or s.startswith(("GOLD FUT ", "GOLDM FUT ")) for s in symbols
    )


@app.get("/api/datasets")
def datasets(include_synthetic: bool = Query(False)):
    with lock, data.database() as db:
        if include_synthetic:
            rows = db.execute("SELECT meta FROM datasets").fetchall()
        else:
            rows = db.execute(
                "SELECT meta FROM datasets WHERE json_extract_string(meta, '$.synthetic') = 'false'"
            ).fetchall()
    parsed = [json.loads(x[0]) for x in rows]
    allowed = getattr(app.state, "focus_symbols", None)
    parsed = [m for m in parsed if visible_dataset(m, allowed)]
    parsed.sort(
        key=lambda m: (
            not bool(m.get("synthetic")),
            str(m.get("frequency") or "1d") == "1d",
            bool(allowed and m.get("segment")=="NIFTY_50" and len(m.get("symbols",[]))==50),
            len(m.get("symbols") or []),
            int(m.get("rows") or 0),
            str(m.get("id") or ""),
        ),
        reverse=True,
    )
    return parsed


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
    require_verified_calendar: Annotated[bool, Form()] = False,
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
            require_verified_calendar=require_verified_calendar,
            deduplicate_identical=deduplicate_identical,
            raw_sha256=receipt["sha256"],
        )


@app.get("/api/calendars")
def calendars():
    live_sync = None
    with connect(data.ROOT) as db:
        row = db.execute(
            "SELECT payload_json FROM reference_configs WHERE key='upstox_holidays_live'"
        ).fetchone()
        if row and row[0]:
            parsed = json.loads(row[0])
            live_sync = {
                "ingested_at": parsed.get("ingested_at"),
                "sha256": parsed.get("sha256"),
                "event_count": parsed.get("event_count"),
                "timings_date": parsed.get("timings_date"),
                "source": parsed.get("source"),
            }
    return {
        "calendars": [
            {
                "calendar_id": cal["calendar_id"],
                "exchange": cal["exchange"],
                "market_segment": cal.get("market_segment", "CM"),
                "timezone": cal.get("timezone", "Asia/Kolkata"),
                "coverage_start": cal["coverage_start"],
                "coverage_end": cal["coverage_end"],
                "session_count": len(cal["sessions"]),
                "holiday_count": len(cal["holidays"]),
                "special_sessions": cal["special_sessions"],
                "source": cal["source"],
                "source_reference": cal.get("source_reference", cal["source"]),
                "retrieved_at": cal.get("retrieved_at"),
                "verification_status": cal.get("verification_status", "VERIFIED"),
                "version_hash": cal["version_hash"],
                "content_hash": cal.get("content_hash", cal["version_hash"]),
            }
            for cal in list_calendars(data.ROOT)
        ],
        "states": ["VERIFIED", "PARTIAL", "UNVERIFIED", "OUTSIDE_COVERAGE"],
        "upstox_live_sync": live_sync,
    }


@app.post("/api/calendars/import")
def import_calendar_endpoint(
    file: Annotated[UploadFile, File()],
    calendar_id: Annotated[str, Form()],
    exchange: Annotated[str, Form()] = "NSE",
    market_segment: Annotated[str, Form()] = "CM",
    source_reference: Annotated[str, Form()] = "authoritative-exchange-file",
    coverage_start: Annotated[str | None, Form()] = None,
    coverage_end: Annotated[str | None, Form()] = None,
    verification_status: Annotated[CalendarState, Form()] = "VERIFIED",
):
    raw = file.file.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024:
        raise HTTPException(413, "16 MiB calendar limit")
    with lock:
        return import_authoritative_calendar(
            raw,
            file.filename or "calendar.csv",
            calendar_id=calendar_id,
            exchange=exchange,
            market_segment=market_segment,
            source_reference=source_reference,
            coverage_start=coverage_start,
            coverage_end=coverage_end,
            verification_status=verification_status,
            root=data.ROOT,
        )


@app.post("/api/calendars/nse-sync")
def nse_calendar_sync():
    with lock:
        return sync_nse_holiday_master(root=data.ROOT)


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


@app.get("/api/cost-models")
def cost_models():
    schedules = get_effective_schedules(data.ROOT)
    return {
        "cost_modes": [
            "VERIFIED_HISTORICAL",
            "USER_CONFIGURED",
            "ILLUSTRATIVE",
        ],
        "schedules": [
            {"id": name, **schedule}
            for name, schedule in schedules.items()
        ],
    }


@app.post("/api/cost-models/register")
def register_cost_model(entry: FeeScheduleEntry):
    if entry.verification_status == "VERIFIED" or entry.cost_mode == "VERIFIED_HISTORICAL":
        raise ValueError("Manual tariffs cannot establish historical verification. Submit dated evidence for source review.")
    if entry.schedule_id == "india_delivery":
        raise ValueError("Use a separate ID for user-configured delivery charges.")
    if set(entry.gst_taxable_components) - {"brokerage","exchange","sebi","dp"}:
        raise ValueError("Unsupported GST component")
    with lock:
        return register_fee_schedule(entry.model_dump(), root=data.ROOT)


@app.post("/api/capacity")
def capacity_endpoint(req: CapacityRequest):
    with lock, data.database() as db:
        meta_row = db.execute("SELECT meta FROM datasets WHERE id=?", [req.dataset]).fetchone()
        if not meta_row:
            raise HTTPException(404, "Dataset absent")
        meta = json.loads(meta_row[0])
        if req.adjusted and meta.get("has_unsupported_actions"):
            raise ValueError(
                "; ".join(meta.get("unsupported_action_reasons") or ["Unsupported corporate actions present"])
            )
        if req.adjusted and not meta.get("has_actions"):
            raise ValueError("Map action columns on a raw dataset first")
        parquet_file = Path(meta.get("parquet_path") or (data.ROOT / (req.dataset + ".parquet")))
        if not parquet_file.exists():
            parquet_file = data.ROOT / (req.dataset + ".parquet")
        bars = pd.read_parquet(parquet_file, filters=[("symbol", "=", req.symbol)])
        if bars.empty:
            raise ValueError("Symbol absent from dataset")
    report = analyze_capacity(
        bars,
        req.params,
        aum_levels=req.aum_levels,
        strategy=req.strategy,
        mode=req.mode,
        adjusted=req.adjusted,
        cost_model=req.cost_model,
        slippage_model=req.slippage_model,
        slippage_bps=req.slippage_bps,
        impact_bps=req.impact_bps,
        participation_cap=req.participation_cap,
        cost_stress=req.cost_stress,
    )
    return {"dataset": req.dataset, "symbol": req.symbol, "synthetic": meta["synthetic"], **report}


def _run_kwargs(req: RunRequest) -> dict[str, Any]:
    if (
        req.cost_model == "zero"
        and req.cost_mode is None
        and req.slippage_model == "none"
        and req.slippage_bps == 0.0
        and req.impact_bps == 0.0
        and req.cost_stress == 1.0
        and req.participation_cap == 1.0
        and req.delay_bars == 0
        and req.partial_fill_policy == "limit_to_participation"
        and req.short_leg_policy == "LONG_ONLY"
        and req.lot_size == 1
        and req.multiplier == 1.0
        and not req.has_futures_chain
        and not req.include_analytics
    ):
        return {}
    return {
        "cost_model": req.cost_model,
        "cost_mode": req.cost_mode,
        "slippage_model": req.slippage_model,
        "slippage_bps": req.slippage_bps,
        "impact_bps": req.impact_bps,
        "cost_stress": req.cost_stress,
        "participation_cap": req.participation_cap,
        "delay_bars": req.delay_bars,
        "partial_fill_policy": req.partial_fill_policy,
        "short_leg_policy": req.short_leg_policy,
        "lot_size": req.lot_size,
        "multiplier": req.multiplier,
        "has_futures_chain": req.has_futures_chain,
        "include_detailed_metrics": req.include_analytics,
    }


def _sanitize_json_numbers(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _sanitize_json_numbers(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_numbers(v) for v in value]
    if hasattr(value, "isoformat") and callable(value.isoformat):
        return value.isoformat()
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _execute_run(req: RunRequest, cancel_event: threading.Event | None = None) -> dict[str, Any]:
    schedules = get_effective_schedules(data.ROOT)
    if req.cost_model == "india_delivery" and req.cost_mode == "VERIFIED_HISTORICAL":
        from .engine.delivery import schedules as dated_schedules, equity_snapshot
        schedules[req.cost_model] = {**schedules[req.cost_model], "version": ",".join(s["version"] for s in dated_schedules())}
    if req.cost_model not in schedules:
        raise ValueError(f"Unknown cost schedule: {req.cost_model}")
    dumped = req.model_dump()
    if req.strategy in ("MA crossover", "Channel breakout", "Channel reversal"):
        normalized_params = Parameters(**(req.params or {})).model_dump()
        dumped["params"] = normalized_params
    data_rev = get_data_revision_token(data.ROOT)
    config = {
        **dumped,
        "engine": VERSION,
        "costs": schedules[req.cost_model]["version"],
        "execution": "next_open",
        "data_revision": data_rev,
    }
    key = data.digest(json.dumps(config, sort_keys=True).encode())
    attempt_id = uuid.uuid4().hex
    code_ver = current_code_version()
    extra_kwargs = _run_kwargs(req)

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
                if req.cost_model == "india_delivery" and req.cost_mode == "VERIFIED_HISTORICAL" and (not equity_snapshot(meta) or meta.get("synthetic")):
                    raise ValueError("Verified delivery requires historical NSE equity")
                cal_state = str((meta.get("quality") or {}).get("calendar_state") or "UNVERIFIED")
                if req.require_verified_calendar and cal_state != "VERIFIED":
                    raise ValueError(
                        f"Verified calendar required for acceptance, but dataset calendar state is {cal_state}: "
                        f"{(meta.get('quality') or {}).get('calendar_warning') or 'unverified calendar coverage'}"
                    )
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
                if req.respect_holdout:
                    bars, _ = slice_excluding_holdout(
                        req.dataset,
                        bars,
                        include_holdout=req.include_holdout,
                        root=data.ROOT,
                    )
                if bars.empty:
                    raise ValueError("Symbol absent from dataset")
                ds_qual = meta.get("quality") or {}
                if str(ds_qual.get("coverage_status") or "") == "MISSING_COVERAGE" or (
                    "in_universe" in bars.columns and int(bars["in_universe"].fillna(True).sum()) == 0
                ):
                    raise ValueError(
                        "MISSING_COVERAGE: Dataset contains zero eligible in-universe observations for requested period."
                    )
                bars = bars.sort_values(["timestamp", "symbol"]).reset_index(drop=True)
                if req.adjusted and not meta.get("has_actions"):
                    raise ValueError("Map action columns on a raw dataset first")
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Cancelled during data load")

                is_s_plugin = req.strategy.strip().upper() in STRATEGY_REGISTRY
                plugin_targets_by_sym: dict[str, pd.Series] = {}
                plugin_diag: dict[str, Any] = {}
                if is_s_plugin:
                    plug = get_strategy_plugin(req.strategy)
                    aux_opt = load_auxiliary_optional_data(
                        bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map={str(r[0]): str(r[1]) for r in db.execute("SELECT symbol, sector FROM instruments").fetchall() if r[1]}
                    )
                    opt = {
                        **aux_opt,
                        "has_futures_chain": bool(req.has_futures_chain or aux_opt.get("has_futures_chain")),
                        **(req.optional_data or {}),
                    }
                    sig_res = plug.transform(
                        bars,
                        params=req.params or {},
                        optional_data=opt,
                        position_mode=req.short_leg_policy,
                    )
                    if not sig_res["available"]:
                        rsn = sig_res.get("status_reason") or ""
                        raise ValueError(
                            f"{sig_res['data_status']} | {rsn}" if rsn else str(sig_res["data_status"])
                        )
                    sf = sig_res["signals"]
                    plugin_diag = _sanitize_json_numbers(
                        {
                            "strategy_id": sig_res["strategy_id"],
                            "variant": sig_res["variant"],
                            "data_status": sig_res["data_status"],
                            **sig_res["diagnostics"],
                        }
                    )
                    is_overlay = sig_res["output_type"] == "overlay"
                    for sym_k, s_part in sf.groupby("symbol", sort=False):
                        s_sorted = s_part.sort_values("timestamp")
                        raw_sc = s_sorted["normalised_score"].astype(float)
                        if is_overlay:
                            tgt_vals = raw_sc.apply(lambda v: 1 if pd.notna(v) and v >= 0.5 else 0)
                        else:
                            tgt_vals = raw_sc.apply(lambda v: 1 if pd.notna(v) and v > 0.05 else (-1 if pd.notna(v) and v < -0.05 else 0))
                        plugin_targets_by_sym[str(sym_k)] = tgt_vals.reset_index(drop=True)

                run_param_obj = (
                    Parameters() if is_s_plugin else Parameters(**(req.params or {}))
                )
                run_strat_name = "MA crossover" if is_s_plugin else req.strategy

                if req.symbol is not None:
                    sym_kwargs = dict(extra_kwargs)
                    if is_s_plugin:
                        sym_kwargs["custom_targets"] = plugin_targets_by_sym[req.symbol]
                    result = run(
                        bars, run_param_obj, req.capital, req.mode, req.adjusted, run_strat_name, **sym_kwargs
                    )
                else:
                    allocation = req.capital / bars.symbol.nunique()
                    members, details = [], []
                    db.execute("BEGIN TRANSACTION")
                    try:
                        for symbol, part in bars.groupby("symbol"):
                            if cancel_event and cancel_event.is_set():
                                raise InterruptedError("Cancelled during basket replay")
                            part_sorted = part.sort_values("timestamp").reset_index(drop=True)
                            member_config = dict(config, symbol=symbol, capital=allocation)
                            member_key = data.digest(
                                json.dumps(member_config, sort_keys=True).encode()
                            )
                            sym_kwargs = dict(extra_kwargs)
                            if is_s_plugin:
                                sym_kwargs["custom_targets"] = plugin_targets_by_sym[str(symbol)]
                            member = run(
                                part_sorted,
                                run_param_obj,
                                allocation,
                                req.mode,
                                req.adjusted,
                                run_strat_name,
                                **sym_kwargs,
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
                            _record_run_summary(db, member_key, member)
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
                        if req.cost_model=="india_delivery" and req.cost_mode=="VERIFIED_HISTORICAL":
                            result["cost_attribution"]={
                                "schedule_version":config["costs"],
                                "cost_mode":req.cost_mode,
                                "promotable_as_verified_net":bool(members) and all(m.get("cost_attribution",{}).get("promotable_as_verified_net") for m in members)
                            }
                        if req.include_analytics and result.get("ledger"):
                            all_fills = sorted(
                                [f for m in members for f in (m.get("fills") or [])],
                                key=lambda x: (str(x.get("timestamp", "")), str(x.get("symbol", ""))),
                            )
                            result["analytics"] = compute_metrics(result["ledger"], all_fills, req.capital)
                        db.execute("COMMIT")
                    except Exception:
                        db.execute("ROLLBACK")
                        raise
                if is_s_plugin:
                    result["strategy_diagnostics"] = plugin_diag
                if cancel_event and cancel_event.is_set():
                    raise InterruptedError("Cancelled before publishing run")
                sched_info = schedules[req.cost_model]
                eff_cost_mode = req.cost_mode or sched_info.get("default_cost_mode", "ILLUSTRATIVE")
                cost_attr = result.get("cost_attribution") or {}
                cal_qual = meta.get("quality") or {}
                cal_state = str(cal_qual.get("calendar_state") or "UNVERIFIED")
                cal_ok = bool(cal_qual.get("calendar_verified_for_acceptance", False))
                promotable_cost = bool(cost_attr.get("promotable_as_verified_net", False))
                surv_warn = cal_qual.get("survivorship_warning") or ""
                mem_policy = cal_qual.get("membership_policy")
                mem_rev = cal_qual.get("membership_revision")
                pit_mem_ok = bool(cal_qual.get("pit_verified", True))
                exp_only = bool(cal_qual.get("exploratory_only", False))
                miss_departing = list(cal_qual.get("missing_departing_members") or [])
                unres_delist = list(cal_qual.get("unresolved_delistings") or [])
                partial_dates = list(cal_qual.get("partial_roster_dates") or [])
                warmup_warns = list(cal_qual.get("warmup_warnings") or [])
                badges: list[str] = [
                    "SYNTHETIC FIXTURE" if meta["synthetic"] else "HISTORICAL RESEARCH",
                ]
                if eff_cost_mode != "VERIFIED_HISTORICAL" or not promotable_cost:
                    badges.append("ILLUSTRATIVE COSTS" if eff_cost_mode == "ILLUSTRATIVE" else f"COST MODE: {eff_cost_mode}")
                if cal_state != "VERIFIED":
                    badges.append(f"CALENDAR: {cal_state}")
                if exp_only:
                    badges.append("EXPLORATORY BASKET")
                if surv_warn:
                    badges.append("SURVIVORSHIP RISK")
                if unres_delist:
                    badges.append("UNRESOLVED DELISTING")
                if miss_departing or partial_dates or not pit_mem_ok:
                    badges.append("UNVERIFIED MEMBERSHIP")
                promotable_net = (
                    promotable_cost
                    and cal_ok
                    and (not meta["synthetic"])
                    and (not surv_warn)
                    and pit_mem_ok
                    and (not exp_only)
                    and (not miss_departing)
                    and (not unres_delist)
                    and (not partial_dates)
                )
                result.update(
                    id=key,
                    config=config,
                    synthetic=meta["synthetic"],
                    provenance={
                        "calendar_state": cal_state,
                        "calendar_verified_for_acceptance": cal_ok,
                        "cost_mode": eff_cost_mode,
                        "promotable_as_verified_net": promotable_net,
                        "survivorship_warning": surv_warn,
                        "data_revision": data_rev,
                        "membership_policy": mem_policy,
                        "membership_revision": mem_rev,
                        "pit_verified": pit_mem_ok,
                        "exploratory_only": exp_only,
                        "missing_departing_members": miss_departing,
                        "unresolved_delistings": unres_delist,
                        "partial_roster_dates": partial_dates,
                        "warmup_warnings": warmup_warns,
                        "cash_unit": "INR crore",
                        "derivatives_oi_unit": "contracts",
                        "badges": list(dict.fromkeys(badges)),
                    },
                )
                result = _sanitize_json_numbers(result)
                db.execute(
                    "INSERT INTO runs VALUES (?,?) ON CONFLICT DO NOTHING",
                    [key, json.dumps(result, allow_nan=False)],
                )
                _record_run_summary(db, key, result)
        jobs.record_trial(
            attempt_id=attempt_id,
            config_id=key,
            run_id=key,
            dataset_id=req.dataset,
            strategy_id=req.strategy,
            status="succeeded",
            seed=req.seed,
            code_version=code_ver,
            params=dumped["params"],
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
            params=dumped["params"],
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
            params=dumped["params"],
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


class SignalDiagnosticsRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    strategy: str = "MA crossover"
    params: dict[str, Any] = Field(default_factory=dict)
    symbol: str | None = None
    preprocessing: list[PreprocessStep] = Field(default_factory=list)
    horizons: list[int] = Field(default_factory=lambda: [1, 2, 5, 10, 20])
    forward_return_basis: ForwardReturnBasis = "next_open_to_close"
    n_quantiles: int = Field(5, ge=2, le=10)
    assumed_cost_bps: NonNegativeFloat = 15.0


class OrthogonaliseRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    target_strategy: str = "MA crossover"
    factor_strategies: list[str] = Field(default_factory=lambda: ["cross_sectional_momentum", "trailing_volatility"])
    horizon: int = Field(5, ge=1, le=60)
    params: dict[str, Any] = Field(default_factory=dict)


class SignalCombineRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    strategies: list[str] = Field(default_factory=lambda: ["MA crossover", "Channel breakout"])
    method: CombineMethod = "ic_weighted"
    horizon: int = Field(5, ge=1, le=60)
    min_train_dates: int = Field(25, ge=5, le=500)
    forward_return_basis: ForwardReturnBasis = "next_open_to_close"
    params: dict[str, Any] = Field(default_factory=dict)


def _load_dataset_bars_and_sectors(
    dataset_id: str,
    symbol: str | None = None,
    columns: list[str] | None = None,
) -> tuple[dict[str, Any], pd.DataFrame, dict[str, str]]:
    import pyarrow.parquet as pq

    with lock, data.database() as db:
        meta_row = db.execute("SELECT meta FROM datasets WHERE id=?", [dataset_id]).fetchone()
        if not meta_row:
            raise HTTPException(404, "Dataset absent")
        meta = json.loads(meta_row[0])
        parquet_file = Path(meta.get("parquet_path") or (data.ROOT / (dataset_id + ".parquet")))
        if not parquet_file.exists():
            parquet_file = data.ROOT / (dataset_id + ".parquet")
        use_cols = None
        if columns is not None:
            avail_names = set(pq.read_schema(parquet_file).names)
            use_cols = [c for c in columns if c in avail_names] or None
        bars = pd.read_parquet(
            parquet_file,
            columns=use_cols,
            filters=[("symbol", "=", symbol)] if symbol is not None else None,
        )
        if bars.empty:
            raise ValueError("Dataset or selected symbol has zero bars")
        inst_rows = db.execute("SELECT symbol, sector FROM instruments").fetchall()
        sector_map = {str(r[0]): str(r[1]) for r in inst_rows if r[1]}
    return meta, bars, sector_map


@app.post("/api/research/diagnostics")
def research_signal_diagnostics(req: SignalDiagnosticsRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset, symbol=req.symbol)
    opt = load_auxiliary_optional_data(bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
    raw_sf = extract_strategy_signal_frame(
        bars,
        req.strategy,
        dataset_hash=meta["id"],
        params=req.params,
        sector_map=opt["sector_map"],
        optional_data=opt,
    )
    proc_sf = apply_signal_pipeline(raw_sf, req.preprocessing)
    diag = compute_signal_diagnostics(
        proc_sf,
        bars,
        horizons=tuple(int(h) for h in req.horizons),
        forward_return_basis=req.forward_return_basis,
        n_quantiles=req.n_quantiles,
        assumed_cost_bps=req.assumed_cost_bps,
    )
    return {
        "dataset": req.dataset,
        "strategy": req.strategy,
        "synthetic": meta["synthetic"],
        "preprocessing": req.preprocessing,
        "diagnostics": diag,
    }


@app.post("/api/research/orthogonalise")
def research_orthogonalise(req: OrthogonaliseRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    opt = load_auxiliary_optional_data(bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
    target_sf = extract_strategy_signal_frame(
        bars, req.target_strategy, dataset_hash=meta["id"], params=req.params, sector_map=opt["sector_map"], optional_data=opt
    )
    factors = {
        f: extract_strategy_signal_frame(
            bars, f, dataset_hash=meta["id"], params=req.params, sector_map=opt["sector_map"], optional_data=opt
        )
        for f in req.factor_strategies
    }
    res = orthogonalise_signal(target_sf, factors, bars, horizon=req.horizon)
    return {
        "dataset": req.dataset,
        "target_strategy": req.target_strategy,
        "horizon": res["horizon"],
        "factors": res["factors"],
        "raw_ic": res["raw_ic"],
        "residual_ic": res["residual_ic"],
        "mean_factor_r2": res["mean_factor_r2"],
        "correlation_matrix": res["correlation_matrix"],
    }


@app.post("/api/research/combine")
def research_combine(req: SignalCombineRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    opt = load_auxiliary_optional_data(bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
    sigs = {
        s: extract_strategy_signal_frame(
            bars, s, dataset_hash=meta["id"], params=req.params, sector_map=opt["sector_map"], optional_data=opt
        )
        for s in req.strategies
    }
    res = combine_signals_walk_forward(
        sigs,
        bars,
        method=req.method,
        horizon=req.horizon,
        min_train_dates=req.min_train_dates,
        forward_return_basis=req.forward_return_basis,
    )
    return {
        "dataset": req.dataset,
        "method": res["method"],
        "horizon": res["horizon"],
        "signals": res["signals"],
        "evaluated_dates": res["evaluated_dates"],
        "weight_history": res["weight_history"][-25:],
        "oos_diagnostics": res["oos_diagnostics"],
    }


class PortfolioOptimizeRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    method: OptimizerName = "shrinkage_mvo"
    strategy: str = "S19"
    params: dict[str, Any] = Field(default_factory=dict)
    signals: dict[str, float] | None = None
    expected_returns: dict[str, float] | None = None
    matured_ic: float | None = 0.06
    constraints: PortfolioConstraints = Field(default_factory=PortfolioConstraints)
    prev_weights: dict[str, float] = Field(default_factory=dict)
    lot_sizes: dict[str, int] = Field(default_factory=dict)
    asset_cost_bps: dict[str, float] = Field(default_factory=dict)


class FactorModelRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    weights: dict[str, float] = Field(default_factory=dict)
    benchmark_weights: dict[str, float] | None = None
    lookback_days: int = Field(60, ge=25, le=252)


class RiskEvaluateRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    proposed_weights: dict[str, float]
    capital: PositiveFloat = 100000.0
    drawdown: NonNegativeFloat = 0.0
    daily_return: FiniteFloat = 0.0
    weekly_return: FiniteFloat = 0.0
    monthly_return: FiniteFloat = 0.0
    short_leg_policy: ShortLegPolicy = "LONG_ONLY"
    limits: RiskLimits = Field(default_factory=RiskLimits)
    borrow_verified: dict[str, bool] = Field(default_factory=dict)


@app.post("/api/portfolio/optimize")
def portfolio_optimize_endpoint(req: PortfolioOptimizeRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    bars["timestamp"] = pd.to_datetime(bars["timestamp"])
    piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
    piv_v = bars.pivot_table(index="timestamp", columns="symbol", values="volume").sort_index()
    syms = sorted(piv_c.columns.tolist())
    rets = piv_c.pct_change(fill_method=None).dropna(how="all").fillna(0.0).to_numpy(dtype=float)

    sig_map = req.signals
    if sig_map is None:
        opt = load_auxiliary_optional_data(bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
        sf = extract_strategy_signal_frame(
            bars, req.strategy, dataset_hash=meta["id"], params=req.params, sector_map=opt["sector_map"], optional_data=opt
        )
        latest_ts = sf["timestamp"].max()
        last_sf = sf[sf["timestamp"] == latest_ts]
        sig_map = {
            str(r["symbol"]): float(r["normalised_score"])
            for _, r in last_sf.iterrows()
            if pd.notna(r["normalised_score"])
        }

    prices = {s: float(piv_c[s].dropna().iloc[-1]) for s in syms if not piv_c[s].dropna().empty}
    adv_inr = {
        s: float((piv_c[s] * piv_v[s]).tail(20).mean())
        for s in syms
        if not piv_v[s].dropna().empty
    }
    mkt_r = np.mean(rets, axis=1)
    var_m = float(np.var(mkt_r, ddof=1)) if len(mkt_r) > 2 else 1.0
    betas = {
        s: float(np.cov(rets[:, i], mkt_r, ddof=1)[0, 1] / var_m) if var_m > 1e-12 else 1.0
        for i, s in enumerate(syms)
    }

    opt_res = optimize_portfolio(
        rets,
        syms,
        method=req.method,
        expected_returns=req.expected_returns,
        signals=sig_map,
        matured_ic=req.matured_ic,
        constraints=req.constraints,
        sector_map=sector_map,
        adv_inr=adv_inr,
        prices=prices,
        lot_sizes=req.lot_sizes,
        prev_weights=req.prev_weights,
        betas=betas,
        asset_cost_bps=req.asset_cost_bps,
    )
    rm = build_factor_risk_model(bars, sector_map=sector_map, lookback_days=min(60, len(piv_c)))
    decomp = decompose_portfolio_risk(opt_res["executable_weights"], rm)
    return _sanitize_json_numbers({
        "dataset": req.dataset,
        "synthetic": meta["synthetic"],
        **opt_res,
        "risk_decomposition": decomp,
        "disabled_factors": rm["disabled_factors"],
    })


@app.post("/api/risk/factor-model")
def factor_model_endpoint(req: FactorModelRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    rm = build_factor_risk_model(bars, sector_map=sector_map, lookback_days=req.lookback_days)
    syms = rm["symbols"]
    w = req.weights or {s: 1.0 / len(syms) for s in syms}
    decomp = decompose_portfolio_risk(w, rm, benchmark_weights=req.benchmark_weights)
    return _sanitize_json_numbers({
        "dataset": req.dataset,
        "synthetic": meta["synthetic"],
        "symbols": syms,
        "factor_names": rm["factor_names"],
        "disabled_factors": rm["disabled_factors"],
        "psd_verified": rm["psd_verified"],
        "min_eigenvalue": rm["min_eigenvalue"],
        "decomposition": decomp,
    })


@app.post("/api/risk/evaluate")
def risk_evaluate_endpoint(req: RiskEvaluateRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    bars["timestamp"] = pd.to_datetime(bars["timestamp"])
    piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
    piv_v = bars.pivot_table(index="timestamp", columns="symbol", values="volume").sort_index()
    syms = sorted(piv_c.columns.tolist())
    rets_df = piv_c.pct_change(fill_method=None).dropna(how="all").fillna(0.0)
    adv_inr = {s: float((piv_c[s] * piv_v[s]).tail(20).mean()) for s in syms if not piv_v[s].dropna().empty}
    mkt_r = rets_df.mean(axis=1).to_numpy(dtype=float)
    var_m = float(np.var(mkt_r, ddof=1)) if len(mkt_r) > 2 else 1.0
    betas = {
        s: float(np.cov(rets_df[s].to_numpy(dtype=float), mkt_r, ddof=1)[0, 1] / var_m) if var_m > 1e-12 else 1.0
        for s in syms
    }
    cov_mat = rets_df[syms].cov().to_numpy(dtype=float)

    rm = build_factor_risk_model(bars, sector_map=sector_map, lookback_days=min(60, len(piv_c)))
    B = np.asarray(rm["B"], dtype=float)
    f_exp = {
        rm_sym: {fn: float(B[idx, k]) for k, fn in enumerate(rm["factor_names"])}
        for idx, rm_sym in enumerate(rm["symbols"])
    }

    eng = RiskEngine(req.limits)
    gate_res = eng.evaluate_targets(
        req.proposed_weights,
        timestamp=str(piv_c.index[-1]),
        capital=req.capital,
        drawdown=req.drawdown,
        daily_return=req.daily_return,
        weekly_return=req.weekly_return,
        monthly_return=req.monthly_return,
        sector_map=sector_map,
        adv_inr=adv_inr,
        betas=betas,
        factor_exposures=f_exp,
        cov_matrix=cov_mat,
        symbols_order=syms,
        short_leg_policy=req.short_leg_policy,
        borrow_verified=req.borrow_verified,
    )
    app_w = gate_res["approved_weights"]
    port_rets = (rets_df[syms] * np.array([app_w.get(s, 0.0) for s in syms])).sum(axis=1).to_numpy(dtype=float)
    tail = compute_tail_risk(port_rets)
    stress = evaluate_stress_scenarios(
        weights=app_w,
        capital=req.capital,
        sector_map=sector_map,
        betas=betas,
        adv_inr=adv_inr,
        cov_matrix=cov_mat,
        symbols=syms,
        bars=bars,
    )
    return _sanitize_json_numbers({
        "dataset": req.dataset,
        "synthetic": meta["synthetic"],
        "gate": gate_res,
        "tail_risk": tail,
        "stress_scenarios": stress,
    })


@app.post("/api/risk/layer-ablation")
def risk_layer_ablation_endpoint(req: RiskEvaluateRequest):
    _, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    bars["timestamp"] = pd.to_datetime(bars["timestamp"])
    piv_c = bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
    piv_v = bars.pivot_table(index="timestamp", columns="symbol", values="volume").sort_index()
    syms = sorted(piv_c.columns.tolist())
    rets_df = piv_c.pct_change(fill_method=None).dropna(how="all").fillna(0.0)
    adv_inr = {s: float((piv_c[s] * piv_v[s]).tail(20).mean()) for s in syms if not piv_v[s].dropna().empty}
    mkt_r = rets_df.mean(axis=1).to_numpy(dtype=float)
    var_m = float(np.var(mkt_r, ddof=1)) if len(mkt_r) > 2 else 1.0
    betas = {
        s: float(np.cov(rets_df[s].to_numpy(dtype=float), mkt_r, ddof=1)[0, 1] / var_m) if var_m > 1e-12 else 1.0
        for s in syms
    }
    cov_mat = rets_df[syms].cov().to_numpy(dtype=float)
    ablation = ablate_risk_layers(
        req.proposed_weights,
        limits=req.limits,
        timestamp=str(piv_c.index[-1]),
        capital=req.capital,
        drawdown=req.drawdown,
        daily_return=req.daily_return,
        weekly_return=req.weekly_return,
        monthly_return=req.monthly_return,
        sector_map=sector_map,
        adv_inr=adv_inr,
        betas=betas,
        cov_matrix=cov_mat,
        symbols_order=syms,
        short_leg_policy=req.short_leg_policy,
        borrow_verified=req.borrow_verified,
    )
    return _sanitize_json_numbers({"dataset": req.dataset, "ablation": ablation})


class ValidationRunRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    strategy: str = "MA crossover"
    symbol: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    candidate_params: list[dict[str, Any]] | None = None
    capital: PositiveFloat = 100000.0
    cost_model: str = "india_delivery"
    include_holdout: bool = False
    n_mc_sims: int = Field(200, ge=25, le=1000)
    seed: int = 42


class WalkForwardRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    strategy: str = "MA crossover"
    symbol: str | None = None
    param_grid: list[dict[str, Any]] = Field(
        default_factory=lambda: [{"fast": 5, "slow": 15}, {"fast": 10, "slow": 30}]
    )
    window_type: Literal["rolling", "anchored"] = "rolling"
    train_bars: int = Field(45, ge=15, le=500)
    test_bars: int = Field(15, ge=5, le=200)
    step_bars: int = Field(15, ge=5, le=200)
    cost_model: str = "india_delivery"
    include_holdout: bool = False


class StabilityScanRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    strategy: str = "MA crossover"
    symbol: str | None = None
    param_x: str = "fast"
    x_values: list[Any] = Field(default_factory=lambda: [5, 8, 12])
    param_y: str = "slow"
    y_values: list[Any] = Field(default_factory=lambda: [20, 30, 40])
    base_params: dict[str, Any] = Field(default_factory=dict)
    cost_model: str = "india_delivery"
    include_holdout: bool = False


class CPCVRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    strategy: str = "S19"
    params: dict[str, Any] = Field(default_factory=dict)
    n_groups: int = Field(6, ge=4, le=10)
    k_test: int = Field(2, ge=1, le=4)
    label_horizon: int = Field(5, ge=1, le=30)
    embargo_bars: int = Field(5, ge=0, le=30)
    include_holdout: bool = False


class HoldoutUnlockRequest(StrictModel):
    dataset: str = Field(pattern="^[0-9a-f]{64}$")
    reviewer: str = Field(min_length=2)
    reason: str = Field(min_length=5)


def _eval_strategy_slice_for_validation(
    bars_slice: pd.DataFrame,
    strategy_id: str,
    params: dict[str, Any],
    *,
    sector_map: dict[str, str],
    optional_data: dict[str, Any] | None = None,
    cost_model: str = "india_delivery",
    cost_stress: float = 1.0,
    delay_bars: int = 0,
    capital: float = 100000.0,
) -> dict[str, Any]:
    bars_sorted = bars_slice.sort_values(["timestamp", "symbol"]).reset_index(drop=True)
    is_s_plugin = strategy_id.strip().upper() in STRATEGY_REGISTRY
    targets_by_sym: dict[str, pd.Series] = {}
    if is_s_plugin:
        plug = get_strategy_plugin(strategy_id)
        opt = optional_data if optional_data is not None else {"sector_map": sector_map, "linkage_graph": get_linkage_graph(data.ROOT)}
        sig_res = plug.transform(bars_sorted, params=params, optional_data=opt)
        if not sig_res["available"]:
            raise ValueError(sig_res["data_status"])
        sf = sig_res["signals"]
        is_ov = sig_res["output_type"] == "overlay"
        for sym_k, s_part in sf.groupby("symbol", sort=False):
            sc = s_part.sort_values("timestamp")["normalised_score"].astype(float)
            if is_ov:
                tgt = sc.apply(lambda v: 1 if pd.notna(v) and v >= 0.5 else 0)
            else:
                tgt = sc.apply(lambda v: 1 if pd.notna(v) and v > 0.05 else (-1 if pd.notna(v) and v < -0.05 else 0))
            targets_by_sym[str(sym_k)] = tgt.reset_index(drop=True)
    run_param = Parameters() if is_s_plugin else Parameters(**(params or {}))
    run_strat = "MA crossover" if is_s_plugin else strategy_id
    members = []
    n_syms = max(1, bars_sorted["symbol"].nunique())
    alloc = capital / n_syms
    for sym_k, part in bars_sorted.groupby("symbol"):
        kw: dict[str, Any] = {"cost_model": cost_model, "cost_stress": cost_stress, "delay_bars": delay_bars}
        if is_s_plugin:
            kw["custom_targets"] = targets_by_sym[str(sym_k)]
        members.append(run(part.sort_values("timestamp").reset_index(drop=True), run_param, alloc, "vectorised", False, run_strat, **kw))
    return members[0] if len(members) == 1 else aggregate(members, capital)


@app.get("/api/validation/holdout/{dataset_id}")
def holdout_status_endpoint(dataset_id: str):
    meta, bars, _ = _load_dataset_bars_and_sectors(dataset_id)
    return ensure_holdout_registered(meta["id"], bars=bars, root=data.ROOT)


@app.post("/api/validation/holdout/unlock")
def holdout_unlock_endpoint(req: HoldoutUnlockRequest):
    _, bars, _ = _load_dataset_bars_and_sectors(req.dataset)
    return unlock_holdout(req.dataset, reviewer=req.reviewer, reason=req.reason, bars=bars, root=data.ROOT)


@app.get("/api/validation/reports")
def list_validation_reports(dataset_id: str | None = None):
    with lock, data.database() as db:
        if dataset_id:
            rows = db.execute(
                "SELECT report_json FROM validation_reports WHERE dataset_id=? ORDER BY created_at DESC",
                [dataset_id],
            ).fetchall()
        else:
            rows = db.execute("SELECT report_json FROM validation_reports ORDER BY created_at DESC LIMIT 50").fetchall()
    return [json.loads(r[0]) for r in rows]


@app.post("/api/validation/walk-forward")
def validation_walk_forward_endpoint(req: WalkForwardRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset, symbol=req.symbol)
    dev_bars, holdout_status = slice_excluding_holdout(
        req.dataset, bars, include_holdout=req.include_holdout, root=data.ROOT
    )
    opt = load_auxiliary_optional_data(dev_bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
    wf = walk_forward_validation(
        dev_bars,
        lambda sl, p: _eval_strategy_slice_for_validation(
            sl, req.strategy, p, sector_map=opt["sector_map"], optional_data=opt, cost_model=req.cost_model
        ),
        param_grid=req.param_grid,
        window_type=req.window_type,
        train_bars=req.train_bars,
        test_bars=req.test_bars,
        step_bars=req.step_bars,
        strategy_id=req.strategy,
        dataset_id=req.dataset,
        record_trials_root=data.ROOT,
    )
    return _sanitize_json_numbers({
        "dataset": req.dataset,
        "strategy": req.strategy,
        "holdout": holdout_status,
        "walk_forward": wf,
    })


@app.post("/api/validation/stability")
def validation_stability_endpoint(req: StabilityScanRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset, symbol=req.symbol)
    dev_bars, holdout_status = slice_excluding_holdout(
        req.dataset, bars, include_holdout=req.include_holdout, root=data.ROOT
    )
    opt = load_auxiliary_optional_data(dev_bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
    scan = parameter_stability_scan(
        lambda p: _eval_strategy_slice_for_validation(
            dev_bars, req.strategy, p, sector_map=opt["sector_map"], optional_data=opt, cost_model=req.cost_model
        ),
        param_x_name=req.param_x,
        param_x_values=req.x_values,
        param_y_name=req.param_y,
        param_y_values=req.y_values,
        base_params=req.base_params,
        strategy_id=req.strategy,
        dataset_id=req.dataset,
        record_trials_root=data.ROOT,
    )
    return _sanitize_json_numbers({"dataset": req.dataset, "holdout": holdout_status, **scan})


@app.post("/api/validation/cpcv")
def validation_cpcv_endpoint(req: CPCVRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset)
    dev_bars, holdout_status = slice_excluding_holdout(
        req.dataset, bars, include_holdout=req.include_holdout, root=data.ROOT
    )
    opt = load_auxiliary_optional_data(dev_bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)
    sf = extract_strategy_signal_frame(
        dev_bars, req.strategy, dataset_hash=meta["id"], params=req.params, sector_map=opt["sector_map"], optional_data=opt
    )
    piv_c = dev_bars.pivot_table(index="timestamp", columns="symbol", values="close").sort_index()
    piv_o = dev_bars.pivot_table(index="timestamp", columns="symbol", values="open").sort_index()
    nxt_r = (piv_c.shift(-1) / piv_o.shift(-1) - 1.0).mean(axis=1).fillna(0.0)
    piv_s = sf.pivot_table(index="timestamp", columns="symbol", values="normalised_score").reindex(piv_c.index).fillna(0.0)
    feat = np.column_stack([piv_s.mean(axis=1).to_numpy(dtype=float), piv_s.std(axis=1).fillna(0.0).to_numpy(dtype=float)])
    cpcv = combinatorial_purged_cv(
        feat[:-1],
        nxt_r.to_numpy(dtype=float)[:-1],
        n_groups=req.n_groups,
        k_test=req.k_test,
        label_horizon=req.label_horizon,
        embargo_bars=req.embargo_bars,
    )
    return _sanitize_json_numbers({"dataset": req.dataset, "holdout": holdout_status, "cpcv": cpcv})


@app.post("/api/validation/run")
def validation_run_endpoint(req: ValidationRunRequest):
    meta, bars, sector_map = _load_dataset_bars_and_sectors(req.dataset, symbol=req.symbol)
    dev_bars, holdout_status = slice_excluding_holdout(
        req.dataset, bars, include_holdout=req.include_holdout, root=data.ROOT
    )
    opt = load_auxiliary_optional_data(dev_bars, is_synthetic=bool(meta.get("synthetic", False)), base_sector_map=sector_map)

    base_res = _eval_strategy_slice_for_validation(
        dev_bars, req.strategy, req.params, sector_map=opt["sector_map"], optional_data=opt, cost_model=req.cost_model, capital=req.capital
    )
    eq = np.asarray([float(x["equity"]) for x in base_res["ledger"]], dtype=float)
    rets = np.diff(eq) / eq[:-1] if len(eq) >= 2 else np.array([0.0])

    trial_stats = jobs.list_trials(limit=200, root=data.ROOT)
    raw_trials = max(1, int(trial_stats["total_attempts"]) + 1)
    distinct_trials = max(1, int(trial_stats["effective_distinct_configs"]) + 1)

    pbo_res: dict[str, Any] | None = None
    cand_mat: np.ndarray | None = None
    if req.candidate_params and len(req.candidate_params) >= 2:
        cand_cols: list[np.ndarray] = []
        for cp_dict in req.candidate_params:
            jobs.record_trial(
                config_id=f"pbo_{req.strategy}_{hash(frozenset(cp_dict.items()))}",
                run_id=None,
                dataset_id=req.dataset,
                strategy_id=req.strategy,
                status="succeeded",
                params=cp_dict,
                root=data.ROOT,
            )
            cr = _eval_strategy_slice_for_validation(
                dev_bars, req.strategy, cp_dict, sector_map=sector_map, cost_model=req.cost_model, capital=req.capital
            )
            c_eq = np.asarray([float(x["equity"]) for x in cr["ledger"]], dtype=float)
            cand_cols.append(np.diff(c_eq) / c_eq[:-1])
        cand_mat = np.column_stack(cand_cols)
        pbo_res = probability_of_backtest_overfitting(cand_mat)

    eff_trials = effective_independent_trials(cand_mat, raw_trials=distinct_trials)
    psr_res = probabilistic_sharpe_ratio(rets, benchmark_sr_per_bar=0.0)
    dsr_res = deflated_sharpe_ratio(rets, n_trials=raw_trials, effective_trials=eff_trials)
    mintrl_res = minimum_track_record_length(rets, benchmark_sr_per_bar=0.0)
    mc_res = run_monte_carlo(rets, capital=req.capital, n_sims=req.n_mc_sims, seed=req.seed)
    stress_res = run_cost_and_delay_stress(
        lambda cm, dl: _eval_strategy_slice_for_validation(
            dev_bars,
            req.strategy,
            req.params,
            sector_map=sector_map,
            cost_model=req.cost_model,
            cost_stress=cm,
            delay_bars=dl,
            capital=req.capital,
        )
    )
    regime_res = break_down_regimes(base_res["ledger"])
    placebo_res = (
        run_placebo_tests(dev_bars, req.strategy, params=req.params, sector_map=sector_map, seed=req.seed)
        if req.strategy.strip().upper() in STRATEGY_REGISTRY
        else {"available": False, "reason": "placebo_sector_applicable_to_S01_S20_plugins"}
    )

    c2x = next((r["total_return"] for r in stress_res["cost_stress"] if abs(r["cost_multiplier"] - 2.0) < 1e-6), None)
    d1 = next((r["total_return"] for r in stress_res["delay_stress"] if r["delay_bars"] == 1), None)
    cal_state = str((meta.get("quality") or {}).get("calendar_state") or "UNVERIFIED")
    sched_info = get_effective_schedules(data.ROOT).get(req.cost_model, {})
    eff_cost_mode = str(sched_info.get("default_cost_mode") or "ILLUSTRATIVE")
    warnings = generate_validation_warnings(
        n_trials=raw_trials,
        trade_count=int(base_res.get("fill_count", len(base_res.get("fills", []))) // 2),
        dsr=dsr_res.get("dsr"),
        pbo=pbo_res.get("pbo") if pbo_res else None,
        cost_stress_2x_return=c2x,
        delay_1_return=d1,
        holdout_unlock_count=int(holdout_status.get("unlock_count", 0)),
        synthetic=bool(meta["synthetic"]),
        cost_mode=eff_cost_mode,
        calendar_state=cal_state,
        regime_buckets=regime_res.get("regime_buckets"),
    )

    rep_id = uuid.uuid4().hex[:16]
    payload = _sanitize_json_numbers({
        "report_id": rep_id,
        "dataset": req.dataset,
        "strategy": req.strategy,
        "synthetic": meta["synthetic"],
        "holdout": holdout_status,
        "trial_count": raw_trials,
        "effective_trials": eff_trials,
        "psr": psr_res,
        "dsr": dsr_res,
        "min_trl": mintrl_res,
        "pbo": pbo_res,
        "monte_carlo": mc_res,
        "cost_and_delay_stress": stress_res,
        "regime_breakdown": regime_res,
        "placebos": placebo_res,
        "warnings": warnings,
    })
    with lock, data.database() as db:
        db.execute(
            "INSERT INTO validation_reports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                rep_id,
                None,
                req.dataset,
                req.strategy,
                raw_trials,
                float(eff_trials),
                psr_res.get("psr"),
                dsr_res.get("dsr"),
                pbo_res.get("pbo") if pbo_res else None,
                int(holdout_status.get("unlock_count", 0)),
                json.dumps(payload, allow_nan=False),
                datetime.now(UTC).isoformat(),
            ],
        )
    return payload


def _load_runs_by_ids(run_ids: list[str]) -> list[dict[str, Any]]:
    with lock, data.database() as db:
        out: list[dict[str, Any]] = []
        for rid in run_ids:
            row = db.execute("SELECT result FROM runs WHERE id=?", [rid]).fetchone()
            if not row:
                raise HTTPException(404, f"Run absent: {rid}")
            out.append(json.loads(row[0]))
        return out


class CompareRunsRequest(StrictModel):
    run_ids: list[str] = Field(min_length=2, max_length=25)
    comparison_policy: ComparisonPolicy = "common_dates"
    rolling_window: int = Field(20, ge=5, le=120)
    benchmark_run_id: str | None = None


class DiffRunsRequest(StrictModel):
    run_a_id: str
    run_b_id: str


class MarginalContributionRequest(StrictModel):
    book_run_ids: list[str] = Field(min_length=1, max_length=25)
    candidate_run_id: str


class CombineRunsRequest(StrictModel):
    run_ids: list[str] = Field(min_length=2, max_length=25)
    method: CombinationMethod = "equal"
    custom_weights: list[float] | None = None
    n_trials_budget: int = Field(24, ge=4, le=200)
    gross_cap: PositiveFloat = 1.0
    turnover_cost_bps: NonNegativeFloat = 15.0
    seed: int = 42


class WorkspaceSaveRequest(StrictModel):
    workspace_id: str | None = None
    name: str = Field(min_length=1, max_length=120)
    layout: dict[str, Any] = Field(default_factory=dict)
    state: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""


def _ensure_run_summaries(db: Any) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS run_summaries (id VARCHAR PRIMARY KEY, is_member BOOLEAN, summary_json VARCHAR)"
    )
    missing = db.execute(
        "SELECT r.id, r.result FROM runs r LEFT JOIN run_summaries s ON r.id = s.id WHERE s.id IS NULL"
    ).fetchall()
    for rid, r_json in missing:
        obj = json.loads(r_json)
        cfg = obj.get("config") or {}
        is_member = cfg.get("symbol") is not None
        summary = {
            "id": rid,
            "strategy": cfg.get("strategy"),
            "symbol": cfg.get("symbol"),
            "dataset": cfg.get("dataset"),
            "cost_model": cfg.get("cost_model"),
            "synthetic": obj.get("synthetic", False),
            "superseded": bool(obj.get("superseded", False)),
            "superseded_reason": obj.get("superseded_reason"),
            "data_revision": cfg.get("data_revision") or (obj.get("provenance") or {}).get("data_revision"),
            "metrics": obj.get("metrics") or {},
            "provenance": obj.get("provenance") or {},
        }
        db.execute(
            "INSERT OR IGNORE INTO run_summaries VALUES (?, ?, ?)",
            [rid, is_member, json.dumps(summary, allow_nan=False)],
        )


def _record_run_summary(db: Any, rid: str, obj: dict[str, Any]) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS run_summaries (id VARCHAR PRIMARY KEY, is_member BOOLEAN, summary_json VARCHAR)"
    )
    cfg = obj.get("config") or {}
    is_member = cfg.get("symbol") is not None
    summary = {
        "id": rid,
        "strategy": cfg.get("strategy"),
        "symbol": cfg.get("symbol"),
        "dataset": cfg.get("dataset"),
        "cost_model": cfg.get("cost_model"),
        "synthetic": obj.get("synthetic", False),
        "superseded": bool(obj.get("superseded", False)),
        "superseded_reason": obj.get("superseded_reason"),
        "data_revision": cfg.get("data_revision") or (obj.get("provenance") or {}).get("data_revision"),
        "metrics": obj.get("metrics") or {},
        "provenance": obj.get("provenance") or {},
    }
    db.execute(
        "INSERT OR REPLACE INTO run_summaries VALUES (?, ?, ?)",
        [rid, is_member, json.dumps(summary, allow_nan=False)],
    )


@app.get("/api/runs")
def list_saved_runs():
    with lock, data.database() as db:
        _ensure_run_summaries(db)
        rows = db.execute(
            "SELECT summary_json FROM run_summaries ORDER BY is_member ASC, id ASC"
        ).fetchall()
    return [json.loads(r[0]) for r in rows]


@app.post("/api/comparison/compare")
def compare_runs_endpoint(req: CompareRunsRequest):
    runs = _load_runs_by_ids(req.run_ids)
    return _sanitize_json_numbers(
        compare_runs(
            runs,
            comparison_policy=req.comparison_policy,
            rolling_window=req.rolling_window,
            benchmark_run_id=req.benchmark_run_id,
        )
    )


@app.post("/api/comparison/diff")
def diff_runs_endpoint(req: DiffRunsRequest):
    runs = _load_runs_by_ids([req.run_a_id, req.run_b_id])
    return _sanitize_json_numbers(diff_two_runs(runs[0], runs[1]))


@app.post("/api/comparison/marginal")
def marginal_contribution_endpoint(req: MarginalContributionRequest):
    book = _load_runs_by_ids(req.book_run_ids)
    cand = _load_runs_by_ids([req.candidate_run_id])[0]
    return _sanitize_json_numbers(compute_marginal_contribution(book, cand))


@app.post("/api/comparison/combine")
def combine_runs_endpoint(req: CombineRunsRequest):
    runs = _load_runs_by_ids(req.run_ids)
    dataset_id = str((runs[0].get("config") or {}).get("dataset") or "")
    return _sanitize_json_numbers(
        explore_combinations(
            runs,
            method=req.method,
            custom_weights=req.custom_weights,
            n_trials_budget=req.n_trials_budget,
            gross_cap=req.gross_cap,
            turnover_cost_bps=req.turnover_cost_bps,
            seed=req.seed,
            dataset_id=dataset_id,
            record_trials_root=data.ROOT,
        )
    )


@app.get("/api/workspaces")
def list_workspaces_endpoint():
    return list_workspaces(root=data.ROOT)


@app.post("/api/workspaces")
def save_workspace_endpoint(req: WorkspaceSaveRequest):
    return save_workspace(
        name=req.name,
        layout=req.layout,
        state=req.state,
        notes=req.notes,
        workspace_id=req.workspace_id,
        root=data.ROOT,
    )


@app.get("/api/workspaces/{workspace_id}")
def get_workspace_endpoint(workspace_id: str):
    ws = get_workspace(workspace_id, root=data.ROOT)
    if not ws:
        raise HTTPException(404, "Workspace absent")
    return ws


@app.delete("/api/workspaces/{workspace_id}")
def delete_workspace_endpoint(workspace_id: str):
    if not delete_workspace(workspace_id, root=data.ROOT):
        raise HTTPException(404, "Workspace absent")
    return {"deleted": workspace_id}


class PreRegistrationRequest(StrictModel):
    strategy_id: str
    dataset_id: str = Field(pattern="^[0-9a-f]{64}$")
    hypothesis: str = Field(min_length=10)
    success_criteria: dict[str, Any] = Field(default_factory=dict)
    planned_trials: int = Field(ge=1)


class PreRegAmendRequest(StrictModel):
    new_hypothesis: str | None = None
    new_success_criteria: dict[str, Any] | None = None
    new_planned_trials: int | None = None
    reason: str = Field(min_length=5)


class DossierCreateRequest(StrictModel):
    strategy_id: str
    run_id: str | None = None
    validation_report_id: str | None = None
    prereg_id: str | None = None
    icir: float | None = None
    capacity_score: float | None = None
    diversification_corr: float | None = None
    custom_weights: dict[str, float] | None = None
    hypothesis_override: str | None = None
    rationale_override: str | None = None
    kill_criteria: dict[str, float] | None = None


class ICDecisionRequest(StrictModel):
    dossier_id: str
    target_stage: Literal["RESEARCH", "INCUBATION", "PILOT", "SCALED", "RETIRED"]
    verdict: Literal["APPROVE", "CONDITIONAL", "REJECT", "RETIRE"]
    reviewer_role: Literal["Researcher", "Risk", "PM"]
    reviewer: str = Field(min_length=2)
    notes: str = Field(min_length=3)


class PaperObservationRequest(StrictModel):
    strategy_id: str
    obs_date: str
    realized_return: FiniteFloat
    realized_ic: FiniteFloat | None = None
    predicted_return: FiniteFloat = 0.0
    source: str = "paper_forward_ledger"


class PostMortemRequest(StrictModel):
    root_cause: str = Field(min_length=5)
    lessons_learned: str = Field(min_length=5)
    reviewer: str = Field(min_length=2)


class JournalEntryRequest(StrictModel):
    title: str = Field(min_length=3)
    body: str = Field(min_length=3)
    strategy_id: str = ""
    run_ids: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class ModelRiskRequest(StrictModel):
    model_id: str
    owner: str
    version: str
    assumptions: str
    limitations: str
    status: str = "ACTIVE"


@app.post("/api/ic/preregistrations")
def create_prereg_endpoint(req: PreRegistrationRequest):
    return create_preregistration(
        strategy_id=req.strategy_id,
        dataset_id=req.dataset_id,
        hypothesis=req.hypothesis,
        success_criteria=req.success_criteria,
        planned_trials=req.planned_trials,
        root=data.ROOT,
    )


@app.post("/api/ic/preregistrations/{prereg_id}/amend")
def amend_prereg_endpoint(prereg_id: str, req: PreRegAmendRequest):
    try:
        return amend_preregistration(
            prereg_id,
            new_hypothesis=req.new_hypothesis,
            new_success_criteria=req.new_success_criteria,
            new_planned_trials=req.new_planned_trials,
            reason=req.reason,
            root=data.ROOT,
        )
    except KeyError:
        raise HTTPException(404, "Pre-registration absent") from None


@app.get("/api/ic/preregistrations")
def list_prereg_endpoint(strategy_id: str | None = None):
    return list_preregistrations(strategy_id=strategy_id, root=data.ROOT)


@app.post("/api/ic/dossiers")
def create_dossier_endpoint(req: DossierCreateRequest):
    return _sanitize_json_numbers(
        build_and_save_dossier(
            strategy_id=req.strategy_id,
            run_id=req.run_id,
            validation_report_id=req.validation_report_id,
            prereg_id=req.prereg_id,
            icir=req.icir,
            capacity_score=req.capacity_score,
            diversification_corr=req.diversification_corr,
            custom_weights=req.custom_weights,
            hypothesis_override=req.hypothesis_override,
            rationale_override=req.rationale_override,
            kill_criteria=req.kill_criteria,
            root=data.ROOT,
        )
    )


@app.get("/api/ic/dossiers")
def list_dossiers_endpoint():
    return list_dossiers(root=data.ROOT)


@app.get("/api/ic/dossiers/{dossier_id}")
def get_dossier_endpoint(dossier_id: str):
    d = get_dossier(dossier_id, root=data.ROOT)
    if not d:
        raise HTTPException(404, "Dossier absent")
    return d


@app.post("/api/ic/decisions")
def record_ic_decision_endpoint(req: ICDecisionRequest):
    return record_ic_decision(
        dossier_id=req.dossier_id,
        target_stage=req.target_stage,
        verdict=req.verdict,
        reviewer_role=req.reviewer_role,
        reviewer=req.reviewer,
        notes=req.notes,
        root=data.ROOT,
    )


@app.get("/api/ic/decisions")
def list_ic_decisions_endpoint(dossier_id: str | None = None):
    return list_ic_decisions(dossier_id=dossier_id, root=data.ROOT)


@app.post("/api/ic/incubation/observe")
def observe_incubation_endpoint(req: PaperObservationRequest):
    return record_paper_observation(
        strategy_id=req.strategy_id,
        obs_date=req.obs_date,
        realized_return=req.realized_return,
        realized_ic=req.realized_ic,
        predicted_return=req.predicted_return,
        source=req.source,
        root=data.ROOT,
    )


@app.get("/api/ic/incubation/{strategy_id}")
def evaluate_incubation_endpoint(strategy_id: str):
    return _sanitize_json_numbers(evaluate_incubation_and_kill_criteria(strategy_id=strategy_id, root=data.ROOT))


@app.post("/api/ic/dossiers/{dossier_id}/post-mortem")
def submit_post_mortem_endpoint(dossier_id: str, req: PostMortemRequest):
    return submit_post_mortem(
        dossier_id=dossier_id,
        root_cause=req.root_cause,
        lessons_learned=req.lessons_learned,
        reviewer=req.reviewer,
        root=data.ROOT,
    )


@app.post("/api/ic/journal")
def create_journal_endpoint(req: JournalEntryRequest):
    return create_journal_entry(
        title=req.title,
        body=req.body,
        strategy_id=req.strategy_id,
        run_ids=req.run_ids,
        tags=req.tags,
        root=data.ROOT,
    )


@app.get("/api/ic/journal")
def search_journal_endpoint(q: str = "", strategy_id: str | None = None):
    return search_journal(query=q, strategy_id=strategy_id, root=data.ROOT)


@app.post("/api/ic/model-risk")
def upsert_model_risk_endpoint(req: ModelRiskRequest):
    return upsert_model_risk(
        model_id=req.model_id,
        owner=req.owner,
        version=req.version,
        assumptions=req.assumptions,
        limitations=req.limitations,
        status=req.status,
        root=data.ROOT,
    )


@app.get("/api/ic/model-risk")
def list_model_risk_endpoint():
    return list_model_risk_register(root=data.ROOT)


@app.get("/api/ic/meeting")
def ic_meeting_endpoint(book_run_ids: Annotated[list[str] | None, Query()] = None):
    return _sanitize_json_numbers(ic_meeting_view(book_run_ids=book_run_ids, root=data.ROOT))


@app.get("/api/ic/dossiers/{dossier_id}/memo")
def export_ic_memo_endpoint(
    dossier_id: str,
    fmt: Annotated[Literal["html", "pdf"], Query(alias="format")] = "html",
):
    dos = get_dossier(dossier_id, root=data.ROOT)
    if not dos:
        raise HTTPException(404, "Dossier absent")
    decs = list_ic_decisions(dossier_id=dossier_id, root=data.ROOT)
    if fmt == "pdf":
        pdf_bytes = export_ic_memo_pdf(dos, decs)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="ic_memo_{dossier_id}.pdf"'},
        )
    html_str = export_ic_memo_html(dos, decs)
    return Response(content=html_str, media_type="text/html")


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
