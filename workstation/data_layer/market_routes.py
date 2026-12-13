"""FastAPI endpoints for the Institutional Data Control Centre, Universe Assembler, and Resumable Acquisition Jobs."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Literal

import subprocess

import httpx
import pandas as pd
from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from .. import data
from .ask_quantdesk import (
    ask_quantdesk,
    explain_ask_result_with_qwen,
    resolve_cached_ask_result,
)
from .company_research import (
    fetch_company_latest_filing,
    get_company_price_history,
    get_supported_research_capabilities,
    resolve_company_query,
)
from .learning_loop import (
    evaluate_learning_baseline,
    export_approved_training_examples,
    get_learning_status,
    review_feedback,
    submit_feedback,
)
from .research_catalog import (
    get_source_record,
    inspect_coverage,
    search_catalog,
)
from .research_explorer import explore_research_question
from .research_statistics import compare_series, run_event_study
from .web_evidence import find_online_evidence, get_tavily_status, list_cached_web_evidence
from .downloader import (
    control_download_job,
    get_download_job,
    list_download_jobs,
    start_bulk_download_job,
)
from .filing_reader import explain_evidence, filing_summary
from .web_evidence import search_tavily_with_diagnostics
from .flows import (
    explain_fii_cash_coverage_with_qwen,
    get_fii_cash_coverage,
)
from .market_store import (
    assemble_scope_dataset,
    get_market_coverage_matrix,
    get_market_summary,
    market_root,
)
from .reference import get_linkage_graph
from .reference_bundle import (
    get_data_inventory,
    get_series_samples,
    import_reference_bundle,
)
from .scheduler import (
    get_scheduler_status,
    run_scheduled_sync,
)

router = APIRouter(prefix="/api")

_OPTIONAL_SCHEMA_GUIDES: list[dict[str, Any]] = [
    {
        "dataset_key": "results_calendar",
        "affected_strategies": ["S16"],
        "required_fields": ["symbol", "announcement_ts", "eps_actual", "eps_consensus"],
        "optional_fields": ["sector", "revenue_actual", "revenue_consensus"],
        "supported_formats": ["CSV", "Parquet"],
        "external_sources": ["Bloomberg/FactSet/BSE Corporate Announcements + I/B/E/S Consensus Archive"],
        "notes": "Upstox provides trailing period statements without consensus EPS surprises or statutory release timestamps.",
    },
    {
        "dataset_key": "event_calendar",
        "affected_strategies": ["S15", "S11"],
        "required_fields": ["date", "event_type"],
        "optional_fields": ["symbol", "description", "is_scheduled"],
        "supported_formats": ["CSV", "Parquet", "JSON"],
        "external_sources": ["NSE Expiry / RBI Policy / Union Budget / Index Rebalance Timestamped Calendar"],
        "notes": "Requires verified historical announcement & expiry event timestamps prior to each trade decision.",
    },
    {
        "dataset_key": "fundamentals",
        "affected_strategies": ["S19 (true quality variant)"],
        "required_fields": ["symbol", "available_at", "roe", "debt_equity", "eps", "pit_filing_timestamp_verified"],
        "optional_fields": ["book_value", "market_cap"],
        "supported_formats": ["CSV", "Parquet"],
        "external_sources": ["NSE XBRL Statutory Filings / CMIE Prowess"],
        "notes": "Upstox /v2/fundamentals returns period labels without statutory filing timestamps (unverified PIT); S19 uses Technical Quality fallback unless PIT-verified.",
    },
    {
        "dataset_key": "fno_chain",
        "affected_strategies": ["S14", "S03/S04/S06/S11/S19 FUTURES mode"],
        "required_fields": ["date", "symbol", "expiry", "oi", "chg_oi", "lot_size", "spot_close"],
        "optional_fields": ["settle_pr", "contracts"],
        "supported_formats": ["DuckDB (fno_bhav_oi)", "NSE UDiFF FO BhavCopy ZIP/CSV"],
        "external_sources": ["NSE Historical F&O BhavCopy (nsearchives.nseindia.com) or Upstox Plus Expired F&O"],
        "notes": "Upstox expired F&O returns 401 UDAPI1149 without Plus; recent NSE UDiFF F&O BhavCopy sessions are supported via Data Control Centre.",
    },
    {
        "dataset_key": "macro",
        "affected_strategies": ["S17", "S02"],
        "required_fields": ["date/timestamp", "available_at", "USDINR", "BRENT", "US10Y", "DXY", "GOLD"],
        "optional_fields": ["SILVER", "DXY_BROAD"],
        "supported_formats": ["DuckDB (macro_series)", "FRED CSV", "CSV/Parquet"],
        "external_sources": ["FRED (DEXINUS/DCOILBRENTEU/DGS10/DTWEXBGS) + Yahoo (GC=F/SI=F/DX-Y.NYB)"],
        "notes": "Synced 2016–2026 via FRED & Yahoo with post-release timestamps.",
    },
    {
        "dataset_key": "fii_dii",
        "affected_strategies": ["S18"],
        "required_fields": ["session_date", "venue_scope", "investor_category", "gross_buy_cr", "gross_sell_cr", "net_cr", "frequency", "provisional_status", "available_at", "raw_sha256"],
        "optional_fields": ["published_at", "release_evidence"],
        "supported_formats": ["DuckDB (fii_dii_cash_flows)", "NSE Cash Activity CSV", "NSDL FPI CSV"],
        "external_sources": ["NSE Official FII/DII Cash Market Activity / Combined NSE+BSE+MSEI / NSDL FPI Daily Flows"],
        "notes": "Requires daily INR crore cash flows with EOD release evidence (never derivatives contracts or monthly aggregates).",
    },
    {
        "dataset_key": "fno_participant_oi",
        "affected_strategies": ["Derivatives Positioning Context"],
        "required_fields": ["session_date", "participant", "instrument_category", "long_contracts", "short_contracts", "net_contracts", "available_at"],
        "optional_fields": ["metric_kind", "vintage_id", "raw_sha256"],
        "supported_formats": ["DuckDB (fno_participant_positions)", "NSE fao_participant_oi CSV"],
        "external_sources": ["NSE NSCCL fao_participant_oi_<DDMMYYYY>.csv"],
        "notes": "Contract-denominated participant derivatives OI; strictly separated from cash INR crore flows.",
    },
    {
        "dataset_key": "delivery_pct",
        "affected_strategies": ["S11 (full variant)"],
        "required_fields": ["date", "symbol", "deliv_per", "deliv_qty", "available_at"],
        "optional_fields": ["ttl_trd_qty"],
        "supported_formats": ["DuckDB (delivery_daily)", "NSE sec_bhavdata_full CSV"],
        "external_sources": ["NSE Security-wise Archives sec_bhavdata_full_<DDMMYYYY>.csv"],
        "notes": "S11 falls back to explicitly labelled reduced-feature liquidity reversal when absent.",
    },
]


def load_auxiliary_optional_data(
    bars: pd.DataFrame,
    *,
    is_synthetic: bool,
    base_sector_map: dict[str, str] | None = None,
    check_only: bool = False,
) -> dict[str, Any]:
    """Attach genuine auxiliary datasets from DuckDB for real-market research (never polluting synthetic tests)."""
    opt: dict[str, Any] = {
        "sector_map": dict(base_sector_map or {}),
        "linkage_graph": get_linkage_graph(data.ROOT),
    }
    with data.database() as db:
        # Enrich sector map from canonical instrument_master
        im_rows = db.execute("SELECT symbol, sector FROM instrument_master WHERE sector IS NOT NULL AND sector != ''").fetchall()
        for sym, sec in im_rows:
            opt["sector_map"].setdefault(str(sym), str(sec))

        if is_synthetic:
            return opt

        # 1. Macro observations in long format preserving per-series, per-vintage available_at (NEVER inventing 18:00 IST)
        m_obs = db.execute(
            """
            SELECT observation_date, series_id, value, available_at, unit, frequency, vintage_id, source, quality_disposition
            FROM macro_observations
            WHERE quality_disposition NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
              AND available_at IS NOT NULL AND available_at != ''
              AND value IS NOT NULL
            ORDER BY observation_date, available_at
            """
        ).fetchall()
        m_legacy = db.execute(
            """
            SELECT date, series_id, value, available_at, 'unknown' AS unit, 'daily' AS frequency, 'legacy' AS vintage_id, source, 'VALID' AS quality_disposition
            FROM macro_series
            WHERE available_at IS NOT NULL AND available_at != '' AND value IS NOT NULL
            ORDER BY date
            """
        ).fetchall()
        m_all = list(m_obs) if m_obs else []
        if m_legacy:
            obs_keys = {(str(r[1]), str(r[0])) for r in m_all}
            for lr in m_legacy:
                if (str(lr[1]), str(lr[0])) not in obs_keys:
                    m_all.append(lr)
        if m_all:
            mdf = pd.DataFrame(
                m_all,
                columns=["timestamp", "series_id", "value", "available_at", "unit", "frequency", "vintage_id", "source", "quality_disposition"],
            )
            opt["macro"] = mdf

        # 2. FII/DII daily cash flows (INR crore only; never participant OI contracts or monthly aggregates!)
        c_rows = db.execute(
            """
            SELECT session_date, venue_scope, investor_category, gross_buy_cr, gross_sell_cr, net_cr,
                   frequency, provisional_status, source, release_evidence, available_at
            FROM fii_dii_cash_flows
            WHERE frequency = 'daily'
              AND quality_disposition NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
              AND net_cr IS NOT NULL
              AND available_at IS NOT NULL AND available_at != ''
              AND release_evidence != 'unverified_release_time'
            ORDER BY session_date, available_at
            """
        ).fetchall()
        if c_rows:
            cdf = pd.DataFrame(
                c_rows,
                columns=[
                    "date", "venue_scope", "investor_category", "gross_buy_cr", "gross_sell_cr",
                    "net_cr", "frequency", "provisional_status", "source", "release_evidence", "available_at",
                ],
            )
            # Keep single coherent venue scope (prefer NSE_ONLY, then NSE_BSE_MSEI_COMBINED, then NSDL_FPI)
            preferred_venues = ("NSE_ONLY", "NSE_BSE_MSEI_COMBINED", "NSDL_FPI")
            chosen_venue = next((v for v in preferred_venues if v in set(cdf["venue_scope"])), str(cdf["venue_scope"].iloc[0]))
            cdf = cdf[cdf["venue_scope"] == chosen_venue].copy()
            piv_f = cdf.pivot_table(index="date", columns="investor_category", values="net_cr", aggfunc="last")
            # Combine per-date metadata conservatively: max available_at across categories on that date
            meta_by_dt = (
                cdf.groupby("date", as_index=True)
                .agg(
                    available_at=("available_at", "max"),
                    venue_scope=("venue_scope", "first"),
                    frequency=("frequency", "first"),
                    provisional_status=("provisional_status", "first"),
                    source=("source", "first"),
                    release_evidence=("release_evidence", "first"),
                )
            )
            fii_series = piv_f["FII"] if "FII" in piv_f.columns else (piv_f["FPI"] if "FPI" in piv_f.columns else pd.Series(float("nan"), index=piv_f.index))
            dii_series = piv_f["DII"] if "DII" in piv_f.columns else pd.Series(float("nan"), index=piv_f.index)
            daily_cash_df = meta_by_dt.copy()
            daily_cash_df["fii_net_cr"] = fii_series
            daily_cash_df["dii_net_cr"] = dii_series
            daily_cash_df["unit"] = "INR crore"
            daily_cash_df = daily_cash_df.reset_index().sort_values("date").reset_index(drop=True)
            opt["fii_dii"] = daily_cash_df
        else:
            # Check legacy fii_dii_flows ONLY for genuine non-derivatives cash rows
            leg_rows = db.execute(
                """
                SELECT date, available_at, fii_net_cr, dii_net_cr, source
                FROM fii_dii_flows
                WHERE coalesce(source, '') NOT IN ('', 'nse_fao_participant_oi')
                  AND fii_net_cr IS NOT NULL
                  AND available_at IS NOT NULL AND available_at != ''
                ORDER BY date
                """
            ).fetchall()
            if leg_rows:
                ldf = pd.DataFrame(leg_rows, columns=["date", "available_at", "fii_net_cr", "dii_net_cr", "source"])
                ldf["frequency"] = "daily"
                ldf["unit"] = "INR crore"
                ldf["release_evidence"] = "legacy_cash_row"
                opt["fii_dii"] = ldf

        # Keep participant derivatives positions and secondary monthly cash separately (never as daily S18 cash)
        part_rows = db.execute(
            """
            SELECT session_date, participant, instrument_category, metric_kind, long_contracts, short_contracts, net_contracts, unit, available_at, source
            FROM fno_participant_positions
            ORDER BY session_date
            """
        ).fetchall()
        if part_rows and not check_only:
            opt["fno_participant_positions"] = pd.DataFrame(
                part_rows,
                columns=["session_date", "participant", "instrument_category", "metric_kind", "long_contracts", "short_contracts", "net_contracts", "unit", "available_at", "source"],
            )

        # 3. NSE FO BhavCopy OI & chain — ONLY attach futures chain when bars actually represent derivatives/futures (not cash equity!)
        has_deriv_bars = False
        if bars is not None and not bars.empty:
            iids = bars["instrument_id"].astype(str) if "instrument_id" in bars.columns else pd.Series("", index=bars.index)
            has_deriv_bars = bool(
                iids.str.startswith(("NSE_FO|", "MCX_FO|", "NCD_FO|")).any()
                or ("oi" in bars.columns and float(bars["oi"].fillna(0).abs().sum()) > 0.0)
            )
        if has_deriv_bars:
            fo_rows = db.execute(
                "SELECT date, symbol, instrument_type, expiry, close, settle_pr, oi, chg_oi, lot_size, spot_close, available_at FROM fno_bhav_oi WHERE oi IS NOT NULL AND oi > 0 ORDER BY date"
            ).fetchall()
            if fo_rows:
                opt["fno_chain"] = pd.DataFrame(
                    fo_rows,
                    columns=["date", "symbol", "instrument_type", "expiry", "close", "settle_pr", "oi", "chg_oi", "lot_size", "spot_close", "available_at"],
                )
                opt["has_futures_chain"] = True

        # 4. Delivery % (optional for S11 execution; skip heavy 176k-row load during capability checks)
        if not check_only and not bars.empty:
            syms = sorted(bars["symbol"].astype(str).unique().tolist())
            if len(syms) <= 250:
                ph = ",".join(["?"] * len(syms))
                d_rows = db.execute(
                    f"SELECT date, symbol, deliv_per, deliv_qty, available_at FROM delivery_daily WHERE symbol IN ({ph}) ORDER BY date",
                    syms,
                ).fetchall()
                if d_rows:
                    opt["delivery_pct"] = pd.DataFrame(d_rows, columns=["date", "symbol", "deliv_per", "deliv_qty", "available_at"])

        # 5. India VIX from market store if present
        vix_paths = [
            r[0]
            for r in db.execute(
                "SELECT DISTINCT parquet_path FROM market_bars_catalog WHERE symbol='INDIA_VIX' AND timeframe='1d'"
            ).fetchall()
            if r[0]
        ]
        if vix_paths and not check_only:
            parts = []
            for vp in vix_paths:
                try:
                    df_v = pd.read_parquet(vp, filters=[("symbol", "=", "INDIA_VIX")])
                    if not df_v.empty:
                        parts.append(df_v[["timestamp", "close", "available_at"]])
                except OSError:
                    continue
            if parts:
                opt["india_vix"] = pd.concat(parts, ignore_index=True).sort_values("timestamp")
    if not bars.empty and "timestamp" in bars and "symbol" in bars and ("NIFTY50_IDX" in set(bars.symbol) or ("instrument_id" in bars and bars.instrument_id.astype(str).str.startswith("NSE_EQ|").all())):
        from .nse_evidence import calendar
        dates = pd.to_datetime(bars.timestamp, utc=True).dt.tz_convert("Asia/Kolkata")
        first, last = str(dates.min().date()), str(dates.max().date())
        reviews = [e for e in calendar(data.ROOT) if first <= e["event_date"] <= last]
        if reviews:
            opt["event_calendar"] = reviews
    return opt


class ScopeAssembleRequest(BaseModel):
    scope_type: Literal[
        "SINGLE",
        "CUSTOM_BASKET",
        "SECTOR",
        "INDUSTRY",
        "BUSINESS_GROUP",
        "NIFTY_50",
        "NIFTY_100",
        "NIFTY_200",
        "NIFTY_500",
        "INDEX_UNIVERSE",
        "INDEX",
        "COMMODITY",
        "CURRENCY",
        "CROSS_ASSET",
    ]
    timeframe: Literal["1d", "1h", "15m", "5m", "1m", "1wk"] = "1d"
    start_date: str | None = "2016-01-01"
    end_date: str | None = None
    symbols: list[str] | None = None
    sectors: list[str] | None = None
    industries: list[str] | None = None
    universe_id: str | None = None
    universe_policy: Literal["AUTO", "HISTORICAL_PIT", "CURRENT_BASKET_EXPLORATORY"] = "AUTO"
    allow_pre_entry_warmup: bool = False
    expected_count: int | None = None
    warmup_bars: int = Field(0, ge=0, le=500)


class DownloadJobRequest(BaseModel):
    universe: str = "NIFTY200"
    timeframe: Literal["1d", "1wk", "1h", "30m", "15m", "5m", "1m"] = "1d"
    start_date: str = "2016-01-01"
    end_date: str | None = None
    symbols: list[str] | None = None
    background: bool = True


class DownloadControlRequest(BaseModel):
    action: Literal["pause", "resume", "cancel", "retry_failed"]


@router.get("/market/summary")
def market_summary_endpoint():
    return get_market_summary(root=data.ROOT)


@router.get("/market/coverage")
def market_coverage_endpoint(
    timeframe: str = Query("1d"),
    universe_id: str | None = Query(None),
    sector: str | None = Query(None),
    filter_issue: str | None = Query(None),
    limit: int = Query(300, ge=1, le=1000),
):
    return get_market_coverage_matrix(
        timeframe=timeframe,
        universe_id=universe_id or None,
        sector=sector or None,
        filter_issue=filter_issue or None,
        limit=limit,
        root=data.ROOT,
    )


@router.get("/market/quarantine")
def market_quarantine_endpoint(limit: int = Query(100, ge=1, le=500)):
    with data.database() as db:
        rows = db.execute(
            "SELECT quarantine_id, dataset_key, instrument_id, symbol, timestamp, timeframe, issue_type, resolution, corrective_action, source, detected_at FROM data_quarantine ORDER BY detected_at DESC LIMIT ?",
            [limit],
        ).fetchall()
        cols = [d[0] for d in db.description]
    return {"items": [dict(zip(cols, r)) for r in rows]}


@router.get("/market/reconciliation")
def market_reconciliation_endpoint(limit: int = Query(100, ge=1, le=500)):
    with data.database() as db:
        rows = db.execute(
            "SELECT recon_id, recon_date, symbol, primary_source, primary_close, reference_source, reference_close, abs_diff, pct_diff, status, checked_at FROM data_reconciliation_log ORDER BY recon_date DESC, symbol LIMIT ?",
            [limit],
        ).fetchall()
        cols = [d[0] for d in db.description]
    return {"items": [dict(zip(cols, r)) for r in rows]}


@router.get("/market/universes")
def market_universes_endpoint():
    with data.database() as db:
        u_rows = db.execute(
            "SELECT universe_id, expected_count, mapped_count, unmapped_count, ambiguous_count, report_json, created_at FROM universe_mappings ORDER BY expected_count"
        ).fetchall()
        sectors = [r[0] for r in db.execute("SELECT DISTINCT sector FROM instrument_master WHERE sector != '' ORDER BY sector").fetchall()]
        industries = [r[0] for r in db.execute("SELECT DISTINCT industry FROM instrument_master WHERE industry != '' ORDER BY industry").fetchall()]
    universes = []
    for uid, exp, mpp, unm, amb, rep_json, cat in u_rows:
        rep = json.loads(rep_json) if rep_json else {}
        universes.append({
            "universe_id": uid,
            "expected": exp,
            "mapped": mpp,
            "unmapped": unm,
            "ambiguous": amb,
            "survivorship_status": rep.get("survivorship_status"),
            "created_at": cat,
        })
    return {"universes": universes, "sectors": sectors, "industries": industries}


@router.get("/market/instruments")
def market_instruments_endpoint(
    q: str = Query(""),
    segment: str | None = Query(None),
    sector: str | None = Query(None),
    limit: int = Query(250, ge=1, le=2000),
):
    where = ["1=1"]
    params: list[Any] = []
    if q.strip():
        where.append("(UPPER(symbol) LIKE ? OR UPPER(company_name) LIKE ? OR UPPER(COALESCE(isin,'')) LIKE ?)")
        pat = f"%{q.strip().upper()}%"
        params.extend([pat, pat, pat])
    if segment:
        where.append("segment = ?")
        params.append(segment)
    if sector:
        where.append("sector = ?")
        params.append(sector)
    with data.database() as db:
        rows = db.execute(
            f"""
            SELECT internal_id, isin, symbol, company_name, exchange, segment, sector, industry, market_cap_bucket, lot_size, tick_size, listing_date, previous_symbols_json
            FROM instrument_master
            WHERE {' AND '.join(where)}
            ORDER BY CASE WHEN market_cap_bucket='LARGE_CAP' THEN 1 WHEN market_cap_bucket='MID_CAP' THEN 2 WHEN market_cap_bucket='SMALL_CAP' THEN 3 ELSE 4 END, symbol
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
        cols = [d[0] for d in db.description]
    return {"instruments": [dict(zip(cols, r)) for r in rows]}


@router.get("/market/optional-schemas")
def optional_schemas_endpoint():
    with data.database() as db:
        caps = {r[0]: r[1] for r in db.execute("SELECT dataset_key, status FROM dataset_capabilities").fetchall()}
    out = []
    for item in _OPTIONAL_SCHEMA_GUIDES:
        out.append({**item, "status": caps.get(item["dataset_key"], "NEEDS DATA")})
    return {"schemas": out}


@router.post("/market/assemble")
def assemble_market_scope_endpoint(req: ScopeAssembleRequest):
    return assemble_scope_dataset(
        scope_type=req.scope_type,
        timeframe=req.timeframe,
        start_date=req.start_date,
        end_date=req.end_date,
        symbols=req.symbols,
        sectors=req.sectors,
        industries=req.industries,
        universe_id=req.universe_id,
        universe_policy=req.universe_policy,
        allow_pre_entry_warmup=req.allow_pre_entry_warmup,
        expected_count=req.expected_count,
        warmup_bars=req.warmup_bars,
        root=data.ROOT,
    )


@router.get("/data/jobs")
def list_data_download_jobs():
    return {"jobs": list_download_jobs(root=data.ROOT)}


@router.post("/data/jobs")
def start_data_download_job(req: DownloadJobRequest):
    return start_bulk_download_job(
        universe=req.universe,
        timeframe=req.timeframe,
        start_date=req.start_date,
        end_date=req.end_date,
        symbols=req.symbols,
        background=req.background,
        root=data.ROOT,
    )


@router.get("/data/jobs/{job_id}")
def get_data_download_job(job_id: str):
    try:
        return get_download_job(job_id, root=data.ROOT)
    except KeyError:
        raise HTTPException(404, f"Download job absent: {job_id}") from None


@router.post("/data/jobs/{job_id}/control")
def control_data_download_job(job_id: str, req: DownloadControlRequest):
    try:
        return control_download_job(job_id, req.action, root=data.ROOT)
    except KeyError:
        raise HTTPException(404, f"Download job absent: {job_id}") from None


class SchedulerRunRequest(BaseModel):
    feed_keys: list[str] | None = None
    trigger_kind: str = "manual"
    lookback_sessions: int = Field(10, ge=1, le=90)
    background: bool = False


@router.post("/data/incremental-update")
def incremental_update_endpoint():
    """Run per-(instrument, timeframe, source) incremental sync across configured feeds (replaces global max lookup)."""
    return run_scheduled_sync(trigger_kind="api_incremental", root=data.ROOT)


@router.get("/market/scheduler-status")
def market_scheduler_status_endpoint():
    return get_scheduler_status(root=data.ROOT)


@router.post("/market/scheduler/run")
def market_scheduler_run_endpoint(req: SchedulerRunRequest | None = None):
    body = req or SchedulerRunRequest()
    if body.background:
        threading.Thread(
            target=run_scheduled_sync,
            kwargs={
                "trigger_kind": body.trigger_kind,
                "feed_keys": body.feed_keys,
                "lookback_sessions": body.lookback_sessions,
                "root": data.ROOT,
            },
            daemon=True,
        ).start()
        return {"status": "started", "feed_keys": body.feed_keys}
    return run_scheduled_sync(
        trigger_kind=body.trigger_kind,
        feed_keys=body.feed_keys,
        lookback_sessions=body.lookback_sessions,
        root=data.ROOT,
    )


@router.get("/market/data-inventory")
def market_data_inventory_endpoint(
    source: str | None = Query(None),
    series_id: str | None = Query(None),
    year: int | None = Query(None, ge=1900, le=2100),
    quality_disposition: str | None = Query(None),
):
    return get_data_inventory(
        source_filter=source or None,
        series_filter=series_id or None,
        year_filter=year,
        quality_filter=quality_disposition or None,
        root=data.ROOT,
    )


@router.get("/market/fii-cash-coverage")
def market_fii_cash_coverage_endpoint():
    """Read-only verified daily FII/FPI cash coverage directly from the running backend DuckDB helper."""
    with data.database() as db:
        return get_fii_cash_coverage(db=db)


@router.post("/market/fii-cash-coverage/explain")
def market_fii_cash_coverage_explain_endpoint():
    """Freshly summarize ONLY the verified coverage result via local Ollama qwen3:4b (never persisted or authoritative)."""
    with data.database() as db:
        coverage = get_fii_cash_coverage(db=db)
    explanation = explain_fii_cash_coverage_with_qwen(coverage)
    return {
        "coverage": coverage,
        "explanation": explanation,
    }


class AskQuantDeskRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)
    variant_overrides: dict[str, str] | None = None
    lag_days: int = Field(0, ge=0, le=5)
    alignment: Literal["same_calendar_date", "strict_prior_available"] = "same_calendar_date"
    use_qwen_planner: bool = False
    instrument_id: str | None = None
    include_filing: bool = False


class CompanyFilingRequest(BaseModel):
    instrument_id: str = Field(..., min_length=1, max_length=120)
    query_hint: str | None = None
    prefer_annual_report: bool = False
    use_tavily: bool = True


class AskQuantDeskExplainRequest(BaseModel):
    result_id: str | None = None
    ask_result: dict[str, Any] | None = None


class ResearchCompareRequest(BaseModel):
    x_series_id: str
    y_series_id: str
    control_series_id: str | None = None
    lag_days: int = Field(0, ge=0, le=5)
    alignment: Literal["same_calendar_date", "strict_prior_available"] = "same_calendar_date"


class ResearchEventStudyRequest(BaseModel):
    trigger_series_id: str
    target_series_id: str
    condition: Literal["negative", "positive"] = "negative"
    threshold: float = 0.0
    horizon_lag: int = Field(0, ge=0, le=5)


class ResearchCoverageRequest(BaseModel):
    series_ids: list[str] = Field(..., min_length=1, max_length=12)
    start_date: str | None = None
    end_date: str | None = None


class FindEvidenceRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=300)
    direct_urls: list[str] | None = None
    use_tavily_if_configured: bool = True


class ResearchFeedbackRequest(BaseModel):
    run_id: str = Field(..., min_length=1, max_length=64)
    disputed_claim: str = Field(..., min_length=1, max_length=600)
    expected_correction: str = Field(..., min_length=1, max_length=600)
    evidence_ref: str = ""
    category: Literal["series_selection", "tool_args", "insufficient_data", "entity_role", "grounded_hypothesis"] = "entity_role"
    question: str = ""
    model_version: str = "qwen3:4b"


class ReviewFeedbackRequest(BaseModel):
    decision: Literal["approved", "rejected"]
    reviewer_role: str = Field(..., min_length=1, max_length=64)
    review_notes: str = ""


@router.post("/market/ask")
def market_ask_quantdesk_endpoint(req: AskQuantDeskRequest):
    """Read-only intent-routed research Q&A (coverage, FII/Nifty event study, Research Explorer, and company lookup)."""
    q = req.question.strip()
    if not q:
        raise HTTPException(422, "Question cannot be empty.")
    try:
        with data.database() as db:
            return ask_quantdesk(
                q,
                variant_overrides=req.variant_overrides,
                lag_days=req.lag_days,
                alignment=req.alignment,
                use_qwen_planner=req.use_qwen_planner,
                instrument_id=req.instrument_id,
                include_filing=req.include_filing,
                db=db,
                root=data.ROOT,
            )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/ask/explain")
def market_ask_quantdesk_explain_endpoint(req: AskQuantDeskExplainRequest):
    """Explain an exact displayed Ask QuantDesk result with local Ollama qwen3:4b (DuckDB remains closed)."""
    resolved = resolve_cached_ask_result(req.result_id, req.ask_result)
    if resolved is None:
        raise HTTPException(404, "Verified Ask QuantDesk result not found or expired; submit Ask again.")
    explanation = explain_ask_result_with_qwen(resolved)
    return {
        "result_id": resolved.get("result_id"),
        "evidence_sha256": resolved.get("evidence_sha256"),
        "explanation": explanation,
    }


@router.get("/market/research/catalog")
def market_research_catalog_endpoint(q: str = Query(""), research_only: bool = Query(False)):
    with data.database() as db:
        return {"series": search_catalog(q, research_only=research_only, db=db, root=data.ROOT)}


@router.post("/market/research/coverage")
def market_research_coverage_endpoint(req: ResearchCoverageRequest):
    try:
        with data.database() as db:
            return inspect_coverage(req.series_ids, start_date=req.start_date, end_date=req.end_date, db=db, root=data.ROOT)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/research/compare")
def market_research_compare_endpoint(req: ResearchCompareRequest):
    try:
        with data.database() as db:
            return compare_series(
                req.x_series_id,
                req.y_series_id,
                control_series_id=req.control_series_id,
                lag_days=req.lag_days,
                alignment=req.alignment,
                db=db,
                root=data.ROOT,
            )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/research/event-study")
def market_research_event_study_endpoint(req: ResearchEventStudyRequest):
    try:
        with data.database() as db:
            return run_event_study(
                req.trigger_series_id,
                req.target_series_id,
                condition=req.condition,
                threshold=req.threshold,
                horizon_lag=req.horizon_lag,
                db=db,
                root=data.ROOT,
            )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/market/research/source-record")
def market_research_source_record_endpoint(series_id: str = Query(...), date: str = Query(...)):
    try:
        with data.database() as db:
            return get_source_record(series_id, date, db=db, root=data.ROOT)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/research/explore")
def market_research_explore_endpoint(req: AskQuantDeskRequest):
    q = req.question.strip()
    if not q:
        raise HTTPException(422, "Question cannot be empty.")
    try:
        with data.database() as db:
            return explore_research_question(
                q,
                variant_overrides=req.variant_overrides,
                lag_days=req.lag_days,
                alignment=req.alignment,
                use_qwen_planner=req.use_qwen_planner,
                db=db,
                root=data.ROOT,
            )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/research/find-evidence")
def market_research_find_evidence_endpoint(req: FindEvidenceRequest):
    from .intelligence import overview
    return overview(find_online_evidence(
        req.query,
        direct_urls=req.direct_urls,
        use_tavily_if_configured=req.use_tavily_if_configured,
        root=data.ROOT,
    ))


@router.get("/market/research/tavily-status")
def market_research_tavily_status_endpoint():
    """Inspect running backend environment for TAVILY_API_KEY presence without logging or returning secrets."""
    return get_tavily_status()


@router.get("/market/research/capabilities")
def market_research_capabilities_endpoint():
    """Return dynamic research capabilities and suggested examples grounded in current workspace datasets."""
    with data.database() as db:
        caps = get_supported_research_capabilities(db=db, root=data.ROOT)
    return {
        "capabilities": caps,
        "examples": [c["example_question"] for c in caps if c.get("example_question")],
        "tavily_status": get_tavily_status(),
    }


@router.get("/market/research/company-resolve")
def market_research_company_resolve_endpoint(
    q: str = Query(..., min_length=1, max_length=200),
    instrument_id: str | None = Query(None),
    limit: int = Query(8, ge=1, le=20),
):
    with data.database() as db:
        return resolve_company_query(q, instrument_id=instrument_id, limit=limit, db=db, root=data.ROOT)


@router.get("/market/research/company-price-history")
def market_research_company_price_history_endpoint(
    instrument_id: str = Query(..., min_length=1, max_length=120),
    timeframe: str = Query("1d"),
    max_points: int = Query(260, ge=20, le=2000),
):
    with data.database() as db:
        return get_company_price_history(instrument_id, timeframe=timeframe, max_points=max_points, db=db, root=data.ROOT)


@router.post("/market/research/company-filing")
def market_research_company_filing_endpoint(req: CompanyFilingRequest):
    return fetch_company_latest_filing(
        req.instrument_id,
        query_hint=req.query_hint,
        prefer_annual_report=req.prefer_annual_report,
        use_tavily=req.use_tavily,
        root=data.ROOT,
    )


@router.get("/market/research/evidence-cache")
def market_research_evidence_cache_endpoint(limit: int = Query(20, ge=1, le=100)):
    with data.database() as db:
        return {"items": list_cached_web_evidence(limit=limit, db=db, root=data.ROOT)}


@router.get("/market/research/learning")
def market_research_learning_status_endpoint():
    with data.database() as db:
        return get_learning_status(db=db, root=data.ROOT)


@router.post("/market/research/learning/feedback")
def market_research_submit_feedback_endpoint(req: ResearchFeedbackRequest):
    try:
        with data.database() as db:
            return submit_feedback(
                run_id=req.run_id,
                disputed_claim=req.disputed_claim,
                expected_correction=req.expected_correction,
                evidence_ref=req.evidence_ref,
                category=req.category,
                question=req.question,
                model_version=req.model_version,
                db=db,
                root=data.ROOT,
            )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/research/learning/feedback/{feedback_id}/review")
def market_research_review_feedback_endpoint(feedback_id: str, req: ReviewFeedbackRequest):
    try:
        with data.database() as db:
            return review_feedback(
                feedback_id,
                req.decision,
                reviewer_role=req.reviewer_role,
                review_notes=req.review_notes,
                db=db,
                root=data.ROOT,
            )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from None
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/market/research/learning/export")
def market_research_export_training_endpoint():
    with data.database() as db:
        return export_approved_training_examples(db=db, root=data.ROOT)


@router.post("/market/research/learning/eval-baseline")
def market_research_eval_baseline_endpoint():
    with data.database() as db:
        return evaluate_learning_baseline(db=db, root=data.ROOT)


@router.get("/market/series-samples")
def market_series_samples_endpoint(
    series_id: str = Query(...),
    year: int | None = Query(None, ge=1900, le=2100),
    limit: int = Query(25, ge=1, le=200),
):
    return get_series_samples(series_id, year=year, limit=limit, root=data.ROOT)


@router.post("/market/import-reference-bundle")
async def import_reference_bundle_endpoint(
    file: UploadFile | None = File(None),
    bundle_name: str | None = Form(None),
):
    m_pack_dir = market_root(data.ROOT) / "raw" / "reference_pack"
    ws_pack_dir = Path(data.ROOT) / "market" / "raw" / "reference_pack"
    if file is not None:
        raw_bytes = await file.read()
        if not raw_bytes:
            raise HTTPException(422, "Uploaded ZIP is empty")
        safe_name = Path(file.filename or "QuantDesk_India_Historical_Reference.zip").name
        m_pack_dir.mkdir(parents=True, exist_ok=True)
        (m_pack_dir / safe_name).write_bytes(raw_bytes)
        source: bytes | Path = raw_bytes
        eff_name = safe_name
    else:
        req_name = Path(bundle_name or "QuantDesk_India_Historical_Reference.zip").name
        found: Path | None = None
        for d in (m_pack_dir, ws_pack_dir):
            candidate = (d / req_name).resolve()
            if candidate.is_relative_to(d.resolve()) and candidate.is_file():
                found = candidate
                break
        if found is None:
            raise HTTPException(404, f"Reference bundle not found in workspace: {req_name}. Upload a ZIP file first.")
        source = found
        eff_name = req_name

    try:
        res = import_reference_bundle(source, bundle_name=eff_name, root=data.ROOT)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return res


@router.post("/market/sources/{source_key}/refresh")
def refresh_market_source_endpoint(source_key: str):
    key = source_key.strip().lower()
    src_to_feeds: dict[str, list[str]] = {
        "upstox_market": ["daily_prices", "intraday_bars"],
        "upstox_daily": ["daily_prices"],
        "upstox_intraday": ["intraday_bars"],
        "macro_fred_yahoo": ["macro"],
        "nse_cash_activity": ["cash_fii_dii"],
        "nse_fao_participant_oi": ["futures_oi"],
        "nse_fo_bhavcopy": ["futures_oi"],
        "nse_futures_oi": ["futures_oi"],
        "nse_delivery_daily": ["delivery"],
        "fred_oecd_india_rates": ["rates", "bonds"],
        "fred_oecd_india_bonds": ["bonds"],
        "bis_policy_rate": ["rates"],
        "india_policy_call_rates": ["rates"],
        "nse_index_valuations": ["valuations"],
        "nifty_membership_pit": ["membership"],
    }
    feed_keys = src_to_feeds.get(key)
    if not feed_keys:
        raise HTTPException(400, f"Per-source refresh not supported for '{source_key}'; import official ZIP/CSV instead.")
    res = run_scheduled_sync(trigger_kind="source_refresh", feed_keys=feed_keys, root=data.ROOT)
    primary = (res.get("feeds") or {}).get(feed_keys[0], {})
    return {
        "source_key": key,
        "status": str(primary.get("status") or res.get("status") or "ok").lower(),
        "error": primary.get("error"),
        "result": res,
    }

class FilingActionRequest(BaseModel):
    action: Literal["summary", "search"]
    url: str = Field(max_length=2048)
    query: str = Field(default="", max_length=400)


@router.post("/market/research/filing-action")
def market_filing_action(req: FilingActionRequest):
    if req.action == "search":
        from .intelligence import overview
        report = overview(find_online_evidence(req.query, root=data.ROOT))
        return {**report,"leads":report["sources"],"message":report["notice"]}
    try:
        return filing_summary(req.url)
    except (httpx.HTTPError, ValueError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=502, detail=str(exc) or type(exc).__name__) from exc

class PlotExplanationRequest(BaseModel):
    result_id: str
    target: str


@router.post("/market/research/explain-plot")
def explain_selected_plot(req: PlotExplanationRequest):
    result = resolve_cached_ask_result(req.result_id)
    if not result:
        raise HTTPException(404, "Research result expired. Run the question again.")
    plot = result.get("charts", {}).get("scatter_by_target", {}).get(req.target)
    if not plot or not plot.get("points"):
        raise HTTPException(422, "No matched plot observations for this pair.")
    dates = sorted(str(p["date"]) for p in plot["points"])
    evidence = {
        "axes": [plot["x_label"], plot["y_label"]],
        "date_range": [dates[0], dates[-1]], "matched": len(dates),
        "lag": result.get("lag_days"), "alignment": result.get("alignment"),
        "analysis": result["target_analyses"][req.target],
    }
    instruction = "Explain both axes, the observed association and sample limitations in simple Hinglish."
    if result.get("intent") == "equity_pair":
        instruction = ("Give a concise analyst brief in Hinglish covering relative price performance, drawdown, "
                       "volatility, co-movement, and financial results and valuation where available. "
                       "Compare earnings only for identical quarters. State missing evidence. Do not infer causation.")
        # Keep recent reporting periods from both issuers within the local model's context.
        analysis = dict(evidence["analysis"])
        from datetime import datetime
        def period_order(period):
            try:
                return datetime.strptime(period, "%b %Y")
            except ValueError:
                return datetime.min
        analysis["financials"] = {
            symbol: {**facts, "quarterly_inr_crore": dict(sorted(facts["quarterly_inr_crore"].items(),
                      key=lambda item: period_order(item[0]), reverse=True)[:5])}
            for symbol, facts in analysis.get("financials", {}).items()
        }
        evidence["analysis"] = analysis
    try:
        summary = explain_evidence(instruction + " Use only the supplied evidence.", json.dumps(evidence, default=str)[:9000])
    except (httpx.HTTPError, ValueError) as exc:
        return {"summary": result.get("answer"), "coverage": f"Database summary · Qwen unavailable ({type(exc).__name__}).", "used_qwen": False}
    return {"summary": summary, "coverage": "Generated by Qwen from this result.", "used_qwen": True}
