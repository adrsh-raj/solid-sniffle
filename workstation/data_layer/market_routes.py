"""FastAPI endpoints for the Institutional Data Control Centre, Universe Assembler, and Resumable Acquisition Jobs."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .. import data
from .downloader import (
    control_download_job,
    get_download_job,
    list_download_jobs,
    start_bulk_download_job,
    sync_macro_and_cross_asset_series,
    sync_nse_aux_archives_and_reconcile,
)
from .market_store import (
    assemble_scope_dataset,
    get_market_coverage_matrix,
    get_market_summary,
)
from .reference import get_linkage_graph

IST = ZoneInfo("Asia/Kolkata")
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
        "required_fields": ["date", "available_at", "fii_net_cr", "dii_net_cr"],
        "optional_fields": ["fii_fut_idx_long", "fii_fut_idx_short"],
        "supported_formats": ["DuckDB (fii_dii_flows)", "NSE Participant OI CSV", "CSV/Parquet"],
        "external_sources": ["NSE fao_participant_oi / NSDL FPI Daily Flows Archive"],
        "notes": "Requires EOD release timestamps (>= 18:00 IST) so signals never leak into earlier intraday closes.",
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

        # 1. Macro series pivoted wide with available_at
        m_rows = db.execute("SELECT date, series_id, value, available_at FROM macro_series ORDER BY date").fetchall()
        if m_rows:
            mdf = pd.DataFrame(m_rows, columns=["timestamp", "series_id", "value", "available_at"])
            piv = mdf.pivot_table(index="timestamp", columns="series_id", values="value", aggfunc="last").sort_index()
            piv["timestamp"] = pd.to_datetime(piv.index).tz_localize(IST)
            piv["available_at"] = piv["timestamp"] + pd.Timedelta(hours=18)
            opt["macro"] = piv.reset_index(drop=True)

        # 2. FII/DII participant flows (available EOD)
        f_rows = db.execute(
            "SELECT date, available_at, fii_net_cr, dii_net_cr, fii_fut_idx_long, fii_fut_idx_short FROM fii_dii_flows ORDER BY date"
        ).fetchall()
        if f_rows:
            opt["fii_dii"] = pd.DataFrame(
                f_rows, columns=["date", "available_at", "fii_net_cr", "dii_net_cr", "fii_fut_idx_long", "fii_fut_idx_short"]
            )

        # 3. NSE FO BhavCopy OI & chain
        fo_rows = db.execute(
            "SELECT date, symbol, instrument_type, expiry, close, settle_pr, oi, chg_oi, lot_size, spot_close, available_at FROM fno_bhav_oi ORDER BY date"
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


@router.post("/data/incremental-update")
def incremental_update_endpoint():
    """Update INDICES_ALL + NIFTY200 + Macro + NSE Aux from last cached date through yesterday IST."""
    yesterday = (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    with data.database() as db:
        r = db.execute("SELECT max(end_date) FROM market_bars_catalog WHERE timeframe='1d'").fetchone()
    last_d = str(r[0] or "2026-12-01")[:10]
    from_d = (datetime.strptime(last_d, "%Y-%m-%d").date() - timedelta(days=3)).isoformat()

    j_idx = start_bulk_download_job(universe="INDICES_ALL", timeframe="1d", start_date=from_d, end_date=yesterday, background=True, root=data.ROOT)
    j_n200 = start_bulk_download_job(universe="NIFTY200", timeframe="1d", start_date=from_d, end_date=yesterday, background=True, root=data.ROOT)

    def _bg_aux() -> None:
        try:
            sync_macro_and_cross_asset_series(root=data.ROOT)
            sync_nse_aux_archives_and_reconcile(root=data.ROOT)
        except (OSError, ValueError, RuntimeError) as exc:
            with data.database() as db:
                db.execute(
                    "INSERT INTO audit_log (event_type, payload_json, created_at) VALUES ('incremental_aux_error', ?, ?)",
                    [json.dumps({"error": str(exc)}), datetime.now(IST).isoformat()],
                )

    threading.Thread(target=_bg_aux, daemon=True).start()
    return {"status": "started", "from_date": from_d, "to_date": yesterday, "jobs": [j_idx, j_n200]}
