"""Workspace-backed read-only research catalog, provenance inspector, and multi-series coverage engine."""
from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb

from .calendar import BUILTIN_CALENDARS
from .store import connect, get_root

IST = ZoneInfo("Asia/Kolkata")

_BASELINE_SERIES_META: tuple[dict[str, Any], ...] = (
    {
        "series_id": "FPI_CASH_DAILY_NSDL",
        "name": "NSDL FPI Daily Equity Cash Flows (Stock Exchange)",
        "aliases": ["nsdl fpi", "fpi flows", "fpi selling", "fii outflows", "fii selling", "nsdl cash", "foreign flows"],
        "domain": "capital_flows",
        "table": "fii_dii_cash_flows",
        "source": "nsdl_fpi_daily_archive",
        "source_url": "https://www.fpi.nsdl.co.in/web/Reports/Archive.aspx",
        "unit": "INR crore",
        "currency": "INR",
        "frequency": "daily",
        "venue": "NSDL_FPI",
        "instrument_type": "cash_flow_aggregate",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Negative net_cr (< 0) = FPI net selling / net outflow; positive net_cr = net inflow.",
        "value_kind": "flow",
        "distinction_note": (
            "Custodian-confirmed all-India Equity Stock Exchange flows by NSDL Reporting Date "
            "(covers trades on/up to previous trading day(s)). Distinct from NSE-only provisional flows, "
            "monthly REFERENCE_ONLY flows, and F&O OI in contracts."
        ),
        "default_priority": 90,
        "research_eligible": True,
    },
    {
        "series_id": "FII_CASH_DAILY_NSE",
        "name": "NSE-Only FII/FPI Daily Provisional Cash Flows",
        "aliases": ["nse fii", "nse daily cash", "nse provisional fii", "fii cash nse"],
        "domain": "capital_flows",
        "table": "fii_dii_cash_flows",
        "source": "nse_official_fiidii_api",
        "source_url": "https://www.nseindia.com/reports/fii-dii",
        "unit": "INR crore",
        "currency": "INR",
        "frequency": "daily",
        "venue": "NSE_ONLY",
        "instrument_type": "cash_flow_aggregate",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Negative net_cr (< 0) = FII/FPI net selling / net outflow; positive net_cr = net inflow.",
        "value_kind": "flow",
        "distinction_note": (
            "NSE-only exchange provisional cash trades (published post-close ~18:30 IST on session date). "
            "Kept separate from NSDL_FPI cross-exchange custodian reports and monthly REFERENCE_ONLY series."
        ),
        "default_priority": 95,
        "research_eligible": True,
    },
    {
        "series_id": "DII_CASH_DAILY_NSE",
        "name": "NSE-Only DII Daily Provisional Cash Flows",
        "aliases": ["dii", "domestic institutional", "dii flows"],
        "domain": "capital_flows",
        "table": "fii_dii_cash_flows",
        "source": "nse_official_fiidii_api",
        "source_url": "https://www.nseindia.com/reports/fii-dii",
        "unit": "INR crore",
        "currency": "INR",
        "frequency": "daily",
        "venue": "NSE_ONLY",
        "instrument_type": "cash_flow_aggregate",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Negative net_cr (< 0) = DII net outflow.",
        "value_kind": "flow",
        "distinction_note": "Domestic institutional equity flows on NSE only; separate participant group from FII/FPI.",
        "default_priority": 70,
        "research_eligible": True,
    },
    {
        "series_id": "FII_CASH_MONTHLY_REF",
        "name": "Monthly FII Cash Flows (Reference-Only Secondary)",
        "aliases": ["monthly fii", "moneycontrol fii monthly", "monthly cash flows"],
        "domain": "capital_flows",
        "table": "fii_dii_cash_flows",
        "source": "moneycontrol_fii_dii_monthly_secondary",
        "source_url": None,
        "unit": "INR crore",
        "currency": "INR",
        "frequency": "monthly",
        "venue": "MONEYCONTROL_SECONDARY",
        "instrument_type": "monthly_reference_aggregate",
        "calendar": "MONTH_END",
        "sign_convention": "Monthly INR crore aggregate; REFERENCE_ONLY (excluded from daily signals).",
        "value_kind": "flow",
        "distinction_note": "Monthly secondary aggregate marked REFERENCE_ONLY; never mixed into daily flow regressions.",
        "default_priority": 10,
        "research_eligible": False,
    },
    {
        "series_id": "FII_PARTICIPANT_OI",
        "name": "NSE F&O FII Participant Net OI (Contracts)",
        "aliases": ["fii oi", "participant oi", "derivatives oi", "fii futures oi"],
        "domain": "derivatives_oi",
        "table": "fno_participant_positions",
        "source": "nse_fao_participant_oi",
        "source_url": "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_<DDMMYYYY>.csv",
        "unit": "contracts",
        "currency": "N/A",
        "frequency": "daily",
        "venue": "NSE_FNO",
        "instrument_type": "derivatives_open_interest",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Long minus short open-interest contracts (NOT INR crore cash flow).",
        "value_kind": "level",
        "distinction_note": "Derivatives open interest in contracts (Index Futures summary); strictly distinct from cash INR crore.",
        "default_priority": 60,
        "research_eligible": True,
    },
    {
        "series_id": "BRENT_ICE_CONT",
        "name": "ICE Brent Crude Continuous Futures (USD/bbl)",
        "aliases": ["brent", "crude", "crude oil", "oil", "brent crude", "bz=f", "petroleum"],
        "domain": "commodity",
        "table": "macro_observations",
        "source": "Yahoo Finance ICE Brent Crude Continuous",
        "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/BZ=F",
        "unit": "USD per bbl",
        "currency": "USD",
        "frequency": "daily",
        "venue": "ICE_FUTURES",
        "instrument_type": "continuous_futures",
        "calendar": "ICE_BRENT",
        "roll_method": "Yahoo continuous front-month splice (BZ=F unadjusted discrete contract roll)",
        "sign_convention": "Price in USD/bbl; return = 100 * (Close[t] / Close[t-1] - 1).",
        "value_kind": "price_return",
        "distinction_note": (
            "ICE Brent front-month continuous futures (USD/bbl, US/ICE close ~02:30 IST next calendar day). "
            "Distinct from FRED EIA Brent Spot and single-expiry MCX INR Crude Oil futures."
        ),
        "default_priority": 95,
        "research_eligible": True,
    },
    {
        "series_id": "BRENT_EIA_SPOT",
        "name": "US EIA Europe Brent Crude Spot FOB (USD/bbl)",
        "aliases": ["eia brent", "fred brent", "brent spot", "dcoilbrenteu"],
        "domain": "commodity",
        "table": "macro_observations",
        "source": "FRED U.S. EIA Brent Crude",
        "source_url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DCOILBRENTEU&cosd=2016-01-01",
        "unit": "USD per bbl",
        "currency": "USD",
        "frequency": "daily",
        "venue": "US_EIA_FRED",
        "instrument_type": "physical_spot_benchmark",
        "calendar": "US_EIA_FRED",
        "roll_method": "Spot benchmark (no futures roll)",
        "sign_convention": "USD/bbl physical spot; FRED releases with +1d lag.",
        "value_kind": "price_return",
        "distinction_note": "EIA physical Brent spot price via FRED (distinct from ICE Brent continuous futures).",
        "default_priority": 75,
        "research_eligible": True,
    },
    {
        "series_id": "CRUDEOIL_MCX_FUT",
        "name": "MCX Crude Oil Dec-2026 Futures (INR/bbl)",
        "aliases": ["mcx crude", "mcx crude oil", "crudeoil fut", "indian crude"],
        "domain": "commodity",
        "table": "market_bars_catalog",
        "instrument_id": "MCX_FO|576264",
        "source": "upstox_v3_historical",
        "source_url": None,
        "unit": "INR per bbl",
        "currency": "INR",
        "frequency": "daily",
        "venue": "MCX",
        "instrument_type": "single_expiry_future",
        "calendar": "MCX_COMMODITY",
        "roll_method": "Single expiry contract (CRUDEOIL FUT 18 DEC 26, lot=100; NOT rolled continuous)",
        "sign_convention": "INR per barrel (tracks WTI parity + USD/INR on MCX session).",
        "value_kind": "price_return",
        "distinction_note": (
            "MCX Dec-2026 single-expiry crude futures (tracks WTI in INR, lot 100). Importer timestamps close "
            "at 15:35 IST default (actual MCX session runs until 23:30/23:55 IST; exact intraday close timing treated cautiously)."
        ),
        "default_priority": 65,
        "research_eligible": True,
    },
    {
        "series_id": "GOLD_COMEX_USD",
        "name": "COMEX Gold Continuous Futures (USD/toz)",
        "aliases": ["gold", "sona", "comex gold", "usd gold", "gc=f", "gold futures"],
        "domain": "commodity",
        "table": "macro_observations",
        "source": "Yahoo Finance COMEX Gold Continuous",
        "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/GC=F",
        "unit": "USD per toz",
        "currency": "USD",
        "frequency": "daily",
        "venue": "COMEX",
        "instrument_type": "continuous_futures",
        "calendar": "COMEX_GOLD",
        "roll_method": "Yahoo continuous front-month COMEX splice (GC=F)",
        "sign_convention": "USD per troy ounce (~02:30 IST next-day settlement).",
        "value_kind": "price_return",
        "distinction_note": (
            "COMEX USD gold continuous futures (default benchmark). Distinct from USD/INR-converted INR gold "
            "and MCX single-expiry INR gold futures (per 10g)."
        ),
        "default_priority": 95,
        "research_eligible": True,
    },
    {
        "series_id": "GOLD_INR_COMPUTED",
        "name": "Derived Gold Price in INR (COMEX USD × USD/INR)",
        "aliases": ["gold inr", "inr gold", "gold rupee", "sona inr"],
        "domain": "commodity",
        "table": "derived",
        "source": "Derived: GOLD_COMEX_USD * USDINR_YAHOO_SPOT",
        "source_url": None,
        "unit": "INR per toz",
        "currency": "INR",
        "frequency": "daily",
        "venue": "COMPUTED_FX_ADJUSTED",
        "instrument_type": "derived_fx_adjusted_series",
        "calendar": "COMEX_GOLD_X_FX",
        "roll_method": "Derived product of COMEX front-month USD gold and Yahoo USD/INR close (excludes Indian import duty/local premium)",
        "sign_convention": "INR per troy ounce = Gold(USD/toz) * USDINR(INR/USD).",
        "value_kind": "price_return",
        "distinction_note": "FX-translated INR gold benchmark separating USD price moves from rupee depreciation; excludes customs duty/MCX basis.",
        "default_priority": 80,
        "research_eligible": True,
    },
    {
        "series_id": "GOLD_MCX_FUT",
        "name": "MCX Gold Feb-2027 Futures (INR/10g)",
        "aliases": ["mcx gold", "gold fut", "mcx gold inr"],
        "domain": "commodity",
        "table": "market_bars_catalog",
        "instrument_id": "MCX_FO|559933",
        "source": "upstox_v3_historical",
        "source_url": None,
        "unit": "INR per 10g",
        "currency": "INR",
        "frequency": "daily",
        "venue": "MCX",
        "instrument_type": "single_expiry_future",
        "calendar": "MCX_COMMODITY",
        "roll_method": "Single expiry contract (GOLD FUT 05 FEB 27, lot=1; NOT rolled continuous)",
        "sign_convention": "INR per 10 grams on MCX.",
        "value_kind": "price_return",
        "distinction_note": (
            "MCX Feb-2027 single-expiry INR gold futures (INR/10g). Distinct from COMEX USD/toz and reflects Indian import parity + FX. "
            "Importer bar available_at=15:35 IST default rather than MCX 23:30/23:55 IST close."
        ),
        "default_priority": 70,
        "research_eligible": True,
    },
    {
        "series_id": "SILVER_COMEX_USD",
        "name": "COMEX Silver Continuous Futures (USD/toz)",
        "aliases": ["silver", "chandi", "si=f", "comex silver"],
        "domain": "commodity",
        "table": "macro_observations",
        "source": "Yahoo Finance COMEX Silver Continuous",
        "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/SI=F",
        "unit": "USD per toz",
        "currency": "USD",
        "frequency": "daily",
        "venue": "COMEX",
        "instrument_type": "continuous_futures",
        "calendar": "COMEX_SILVER",
        "roll_method": "Yahoo continuous front-month COMEX splice (SI=F)",
        "sign_convention": "USD per troy ounce (~02:30 IST next day).",
        "value_kind": "price_return",
        "distinction_note": "COMEX USD silver continuous futures (~02:30 IST next day close).",
        "default_priority": 75,
        "research_eligible": True,
    },
    {
        "series_id": "USDINR_YAHOO_SPOT",
        "name": "USD/INR Exchange Rate Spot (INR per 1 USD)",
        "aliases": ["usdinr", "usd/inr", "rupee", "inr", "fx", "currency", "exchange rate", "rupaya", "dollar rupee"],
        "domain": "fx",
        "table": "macro_observations",
        "source": "Yahoo Finance USD/INR Spot Rate",
        "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/INR=X",
        "unit": "INR per USD",
        "currency": "INR",
        "frequency": "daily",
        "venue": "FX_GLOBAL",
        "instrument_type": "fx_spot",
        "calendar": "FX_LONDON",
        "quote_direction": "INR per 1 USD (positive return = USD strengthens / INR weakens)",
        "sign_convention": "Positive % change = INR depreciation against USD; negative % change = INR appreciation.",
        "value_kind": "price_return",
        "distinction_note": "Explicit quote direction INR per 1 USD. Distinct from Federal Reserve H.10 noon buying rate (USDINR_FRED_H10).",
        "default_priority": 95,
        "research_eligible": True,
    },
    {
        "series_id": "USDINR_FRED_H10",
        "name": "Federal Reserve H.10 INR per 1 USD",
        "aliases": ["fred usdinr", "dexinus", "fed h10 usdinr"],
        "domain": "fx",
        "table": "macro_observations",
        "source": "FRED Federal Reserve Board H.10",
        "source_url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXINUS&cosd=2016-01-01",
        "unit": "INR per USD",
        "currency": "INR",
        "frequency": "daily",
        "venue": "US_FED_H10",
        "instrument_type": "central_bank_fx_reference",
        "calendar": "US_FED_H10",
        "quote_direction": "INR per 1 USD (higher = INR weaker vs USD; +1d Fed publication lag)",
        "sign_convention": "Positive % change = USD appreciation / INR depreciation.",
        "value_kind": "price_return",
        "distinction_note": "US Federal Reserve H.10 certified NY noon rate published via FRED with +1d lag.",
        "default_priority": 70,
        "research_eligible": True,
    },
    {
        "series_id": "DXY_ICE",
        "name": "ICE US Dollar Index (DXY)",
        "aliases": ["dxy", "dollar index", "usd index"],
        "domain": "fx",
        "table": "macro_observations",
        "source": "Yahoo Finance ICE US Dollar Index",
        "source_url": "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB",
        "unit": "index",
        "currency": "USD",
        "frequency": "daily",
        "venue": "ICE",
        "instrument_type": "fx_basket_index",
        "calendar": "ICE_DXY",
        "sign_convention": "Higher = stronger USD vs major FX basket.",
        "value_kind": "price_return",
        "distinction_note": "ICE DXY tradeable index (EUR-heavy basket), distinct from Fed Trade-Weighted Broad Dollar Index.",
        "default_priority": 80,
        "research_eligible": True,
    },
    {
        "series_id": "US10Y_FRED",
        "name": "US 10-Year Treasury Yield (% p.a.)",
        "aliases": ["us10y", "us 10y", "treasury yield", "bond yield", "rates"],
        "domain": "rates",
        "table": "macro_observations",
        "source": "FRED U.S. 10Y Treasury Yield",
        "source_url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10&cosd=2016-01-01",
        "unit": "percent",
        "currency": "USD",
        "frequency": "daily",
        "venue": "US_FED_H15",
        "instrument_type": "government_bond_yield",
        "calendar": "US_FED_H15",
        "sign_convention": "Yield level in % p.a.; daily change measured in percentage points or relative change.",
        "value_kind": "rate_change",
        "distinction_note": "Daily US Treasury constant-maturity yield (+1d Fed H.15 schedule).",
        "default_priority": 75,
        "research_eligible": True,
    },
    {
        "series_id": "NIFTY50_INDEX",
        "name": "Nifty 50 Benchmark Index (NSE_INDEX|Nifty 50)",
        "aliases": ["nifty", "nifty 50", "nifty50", "index", "equity index"],
        "domain": "equity_index",
        "table": "market_bars_catalog",
        "instrument_id": "NSE_INDEX|Nifty 50",
        "source": "upstox_v3_historical+upstox_v3_incremental",
        "source_url": None,
        "unit": "index points",
        "currency": "INR",
        "frequency": "daily",
        "venue": "NSE",
        "instrument_type": "benchmark_index_level",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Index level close; next-session return = 100 * (Close[t+1] / Close[t] - 1).",
        "value_kind": "price_return",
        "distinction_note": "NSE_INDEX|Nifty 50 index level series — strictly distinct from equity constituent basket (which has UNVERIFIED_PIT survivorship bias).",
        "default_priority": 95,
        "research_eligible": True,
    },
    {
        "series_id": "NIFTY_BANK_INDEX",
        "name": "Nifty Bank Index (NSE_INDEX|Nifty Bank)",
        "aliases": ["bank nifty", "nifty bank", "banknifty"],
        "domain": "equity_index",
        "table": "market_bars_catalog",
        "instrument_id": "NSE_INDEX|Nifty Bank",
        "source": "upstox_v3_historical+upstox_v3_incremental",
        "source_url": None,
        "unit": "index points",
        "currency": "INR",
        "frequency": "daily",
        "venue": "NSE",
        "instrument_type": "sector_index_level",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Index close points.",
        "value_kind": "price_return",
        "distinction_note": "Nifty Bank sectoral index close (never substituted for Nifty 50).",
        "default_priority": 75,
        "research_eligible": True,
    },
    {
        "series_id": "NIFTY_CONSTITUENTS_BASKET",
        "name": "NSE Current Constituent Stock Basket (Survivorship Warning)",
        "aliases": ["constituent basket", "nifty basket", "stocks basket"],
        "domain": "equity_universe",
        "table": "membership_intervals",
        "source": "NSE_CURRENT_CONSTITUENT_BACKFILL",
        "source_url": None,
        "unit": "membership intervals",
        "currency": "INR",
        "frequency": "event",
        "venue": "NSE_EQ",
        "instrument_type": "equity_constituent_universe",
        "calendar": "NSE_EQUITY",
        "sign_convention": "Constituent membership table (UNVERIFIED_PIT survivorship bias present).",
        "value_kind": "membership",
        "distinction_note": "Backfilled current constituents ONLY (UNVERIFIED_PIT). Never used in place of Nifty 50 Index close.",
        "default_priority": 5,
        "research_eligible": False,
    },
)


def _format_ts(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    return s if s else None


def _safe_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _calendar_sessions_for_range(start_d: str, end_d: str) -> list[str]:
    sessions: list[str] = []
    s_yr = int(start_d[:4])
    e_yr = int(end_d[:4])
    for yr in range(s_yr, e_yr + 1):
        cal = BUILTIN_CALENDARS.get(f"NSE_EQUITY_{yr}_V1")
        if cal and cal.get("sessions"):
            sessions.extend(str(x)[:10] for x in cal["sessions"])
    dedup = sorted(set(s for s in sessions if start_d <= s <= end_d))
    if dedup:
        return dedup
    # Fallback weekday calendar only if year outside builtin 2016..2026 range
    cur = date.fromisoformat(start_d[:10])
    end_obj = date.fromisoformat(end_d[:10])
    out: list[str] = []
    while cur <= end_obj:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _macro_source_filter(series_id: str) -> tuple[str, tuple[str, ...]]:
    mapping = {
        "BRENT_ICE_CONT": ("BRENT", ("yahoo_brent", "repaired_brent")),
        "BRENT_EIA_SPOT": ("BRENT", ("fred_DCOILBRENTEU",)),
        "GOLD_COMEX_USD": ("GOLD", ("yahoo_gold", "repaired_gold")),
        "SILVER_COMEX_USD": ("SILVER", ("yahoo_silver", "repaired_silver")),
        "USDINR_YAHOO_SPOT": ("USDINR", ("yahoo_usdinr", "repaired_usdinr")),
        "USDINR_FRED_H10": ("USDINR", ("fred_DEXINUS",)),
        "DXY_ICE": ("DXY", ("yahoo_dxy", "repaired_dxy")),
        "US10Y_FRED": ("US10Y", ("fred_DGS10",)),
    }
    if series_id not in mapping:
        raise ValueError(f"Unknown macro series_id: {series_id}")
    return mapping[series_id]


def _pick_prefer_macro_rows(rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    """Deduplicate identical observation_date rows when multiple vintages/repairs exist for the same publisher."""
    by_date: dict[str, dict[str, Any]] = {}
    for r in rows:
        obs_d = str(r[0])[:10]
        val = _safe_float(r[1])
        if val is None:
            continue
        item = {
            "date": obs_d,
            "value": val,
            "unit": r[2],
            "nominal_currency": r[3] or "USD",
            "source": r[4],
            "source_id": r[5],
            "source_url": r[6],
            "calendar": r[7],
            "published_at": _format_ts(r[8]),
            "available_at": _format_ts(r[9]),
            "fetched_at": _format_ts(r[10]),
            "vintage_id": r[11],
            "raw_sha256": r[12],
            "quality_disposition": r[13] or "VALID",
        }
        prev = by_date.get(obs_d)
        if prev is None:
            by_date[obs_d] = item
        else:
            # Prefer non-repaired fresh yahoo_* row if later fetched_at, else latest fetched_at
            prev_rank = (0 if str(prev["source_id"]).startswith("repaired_") else 1, str(prev.get("fetched_at") or ""))
            cur_rank = (0 if str(item["source_id"]).startswith("repaired_") else 1, str(item.get("fetched_at") or ""))
            if cur_rank > prev_rank:
                by_date[obs_d] = item
    return [by_date[k] for k in sorted(by_date)]


def build_workspace_catalog(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Inspect real database tables and build structured workspace series catalog with explicit distinctions."""
    resolved_root = Path(root) if root is not None else get_root()

    def _collect(conn: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
        catalog: list[dict[str, Any]] = []

        # Inspect revisions & capabilities safely
        cap_status: dict[str, str] = {}
        try:
            for k, vs in conn.execute("SELECT dataset_key, verification_status FROM dataset_capabilities").fetchall():
                cap_status[str(k)] = str(vs or "UNKNOWN")
        except duckdb.Error:
            pass
        rev_count = 0
        try:
            rev_count = int(conn.execute("SELECT COUNT(*) FROM data_revisions").fetchone()[0] or 0)
        except duckdb.Error:
            rev_count = 0

        for base in _BASELINE_SERIES_META:
            entry = dict(base)
            sid = entry["series_id"]
            cov_start: str | None = None
            cov_end: str | None = None
            obs_cnt = 0
            obs_time = "Unknown"
            pub_time = "Unknown"
            ing_time: str | None = None
            q_status = "UNAVAILABLE"
            rev_info = f"Tracked in data_revisions ({rev_count} workspace revisions logged)"

            try:
                if sid in ("FPI_CASH_DAILY_NSDL", "FII_CASH_DAILY_NSE", "DII_CASH_DAILY_NSE", "FII_CASH_MONTHLY_REF"):
                    venue_filter = entry["venue"]
                    if sid == "FII_CASH_MONTHLY_REF":
                        row = conn.execute(
                            """
                            SELECT COUNT(DISTINCT session_date), MIN(session_date), MAX(session_date),
                                   MAX(published_at), MAX(fetched_at)
                            FROM fii_dii_cash_flows
                            WHERE venue_scope = 'MONEYCONTROL_SECONDARY' AND lower(frequency) = 'monthly'
                            """
                        ).fetchone()
                        q_status = "REFERENCE_ONLY" if row and row[0] else "MISSING"
                        obs_time = "Month-start bucket"
                        pub_time = "Unknown / secondary scrape"
                    elif sid == "DII_CASH_DAILY_NSE":
                        row = conn.execute(
                            """
                            SELECT COUNT(DISTINCT session_date), MIN(session_date), MAX(session_date),
                                   MAX(published_at), MAX(fetched_at)
                            FROM fii_dii_cash_flows
                            WHERE venue_scope = 'NSE_ONLY' AND upper(investor_category) = 'DII'
                              AND lower(frequency) = 'daily'
                              AND coalesce(quality_disposition, 'VALID') NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
                            """
                        ).fetchone()
                        q_status = "VERIFIED" if row and row[0] else "MISSING"
                        obs_time = "15:30 IST NSE cash close"
                        pub_time = "~18:30 IST same trading day (provisional)"
                    else:
                        row = conn.execute(
                            """
                            SELECT COUNT(DISTINCT session_date), MIN(session_date), MAX(session_date),
                                   MAX(published_at), MAX(fetched_at)
                            FROM fii_dii_cash_flows
                            WHERE venue_scope = ?
                              AND upper(investor_category) IN ('FII', 'FPI', 'FII/FPI')
                              AND lower(frequency) = 'daily'
                              AND coalesce(quality_disposition, 'VALID') NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
                            """,
                            [venue_filter],
                        ).fetchone()
                        q_status = "VERIFIED" if row and row[0] else "MISSING"
                        if sid == "FPI_CASH_DAILY_NSDL":
                            obs_time = "NSDL Reporting Date (custodian-confirmed T-1 underlying trades)"
                            pub_time = "After depository settlement (~18:30 IST Reporting Date)"
                        else:
                            obs_time = "15:30 IST NSE cash close"
                            pub_time = "~18:30 IST same trading day (provisional)"
                    if row and row[0]:
                        obs_cnt, cov_start, cov_end = int(row[0]), row[1], row[2]
                        ing_time = _format_ts(row[4])

                elif sid == "FII_PARTICIPANT_OI":
                    row = conn.execute(
                        """
                        SELECT COUNT(DISTINCT session_date), MIN(session_date), MAX(session_date),
                               MAX(published_at), MAX(fetched_at)
                        FROM fno_participant_positions
                        WHERE upper(participant) = 'FII'
                        """
                    ).fetchone()
                    if row and row[0]:
                        obs_cnt, cov_start, cov_end = int(row[0]), row[1], row[2]
                        ing_time = _format_ts(row[4])
                        q_status = "VERIFIED"
                        obs_time = "15:30 IST NSE F&O close"
                        pub_time = _format_ts(row[3]) or "~18:30 IST same trading day"

                elif sid in (
                    "BRENT_ICE_CONT",
                    "BRENT_EIA_SPOT",
                    "GOLD_COMEX_USD",
                    "SILVER_COMEX_USD",
                    "USDINR_YAHOO_SPOT",
                    "USDINR_FRED_H10",
                    "DXY_ICE",
                    "US10Y_FRED",
                ):
                    raw_sid, src_ids = _macro_source_filter(sid)
                    ph = ",".join("?" for _ in src_ids)
                    row = conn.execute(
                        f"""
                        SELECT COUNT(DISTINCT observation_date), MIN(observation_date), MAX(observation_date),
                               MAX(published_at), MAX(fetched_at), MAX(quality_disposition)
                        FROM macro_observations
                        WHERE series_id = ? AND source_id IN ({ph})
                          AND coalesce(quality_disposition, 'VALID') NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
                        """,
                        [raw_sid, *src_ids],
                    ).fetchone()
                    if row and row[0]:
                        obs_cnt, cov_start, cov_end = int(row[0]), row[1], row[2]
                        ing_time = _format_ts(row[4])
                        q_status = cap_status.get("macro", "VERIFIED")
                        pub_ts = _format_ts(row[3]) or "Unknown"
                        obs_time = f"{entry['calendar']} session close"
                        pub_time = f"{pub_ts} ({entry['calendar']})"

                elif sid == "GOLD_INR_COMPUTED":
                    row = conn.execute(
                        """
                        SELECT COUNT(*), MIN(g.observation_date), MAX(g.observation_date), MAX(g.max_fetched_at)
                        FROM (
                            SELECT observation_date, MAX(fetched_at) AS max_fetched_at
                            FROM macro_observations
                            WHERE series_id = 'GOLD' AND source_id IN ('yahoo_gold', 'repaired_gold')
                              AND coalesce(quality_disposition, 'VALID') = 'VALID'
                            GROUP BY observation_date
                        ) g
                        INNER JOIN (
                            SELECT DISTINCT observation_date
                            FROM macro_observations
                            WHERE series_id = 'USDINR' AND source_id IN ('yahoo_usdinr', 'repaired_usdinr')
                              AND coalesce(quality_disposition, 'VALID') = 'VALID'
                        ) f ON g.observation_date = f.observation_date
                        """
                    ).fetchone()
                    if row and row[0]:
                        obs_cnt, cov_start, cov_end = int(row[0]), row[1], row[2]
                        ing_time = _format_ts(row[3])
                        q_status = "VERIFIED_DERIVED"
                        obs_time = "COMEX 17:00 NY & FX_LONDON daily close"
                        pub_time = "~05:29 IST next calendar day (requires both GOLD_COMEX_USD and USDINR_YAHOO_SPOT)"

                elif sid in ("CRUDEOIL_MCX_FUT", "GOLD_MCX_FUT", "NIFTY50_INDEX", "NIFTY_BANK_INDEX"):
                    iid = entry["instrument_id"]
                    row = conn.execute(
                        """
                        SELECT COALESCE(SUM(row_count), 0), MIN(start_date), MAX(end_date), MAX(ingested_at)
                        FROM market_bars_catalog
                        WHERE instrument_id = ? AND timeframe = '1d'
                        """,
                        [iid],
                    ).fetchone()
                    if row and row[0]:
                        obs_cnt, cov_start, cov_end = int(row[0]), row[1], row[2]
                        ing_time = _format_ts(row[3])
                        q_status = "VERIFIED" if sid.startswith("NIFTY") else "VERIFIED_SINGLE_EXPIRY"
                        if sid.startswith("NIFTY"):
                            obs_time = "15:30 IST NSE cash close"
                            pub_time = "~15:35 IST same trading day"
                        else:
                            obs_time = "MCX daily close (evening session)"
                            pub_time = "Unknown exact intraday settlement (Parquet default stamped 15:35 IST)"

                elif sid == "NIFTY_CONSTITUENTS_BASKET":
                    row = conn.execute(
                        "SELECT COUNT(*), MIN(effective_from), MAX(effective_to) FROM membership_intervals"
                    ).fetchone()
                    obs_cnt = int(row[0] or 0) if row else 0
                    cov_start = row[1] if row else None
                    cov_end = row[2] if row else None
                    q_status = cap_status.get("constituent_history", "UNVERIFIED_PIT")
                    obs_time = "Unknown"
                    pub_time = "Unknown"
            except duckdb.Error:
                q_status = "UNAVAILABLE"

            entry.update({
                "coverage_start": cov_start,
                "coverage_end": cov_end,
                "observation_count": obs_cnt,
                "quality_status": q_status,
                "observation_time": obs_time,
                "publication_time": pub_time,
                "ingestion_time": ing_time or "Unknown",
                "revision_info": rev_info,
            })
            catalog.append(entry)

        return catalog

    if db is not None:
        return _collect(db)
    with connect(resolved_root) as conn:
        return _collect(conn)


def search_catalog(
    query: str = "",
    *,
    research_only: bool = False,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Search workspace catalog by ID, name, alias, domain, venue, currency, or source."""
    cat = build_workspace_catalog(db=db, root=root)
    if research_only:
        cat = [c for c in cat if c.get("research_eligible")]
    q = str(query or "").strip().lower()
    if not q:
        return cat
    tokens = [t for t in q.replace("/", " ").replace("-", " ").split() if len(t) >= 2]
    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in cat:
        hay = " ".join([
            str(entry.get("series_id") or ""),
            str(entry.get("name") or ""),
            " ".join(entry.get("aliases") or []),
            str(entry.get("domain") or ""),
            str(entry.get("venue") or ""),
            str(entry.get("currency") or ""),
            str(entry.get("source") or ""),
        ]).lower()
        hits = sum(1 for tok in tokens if tok in hay)
        if q in hay:
            hits += 3
        if hits > 0:
            scored.append((hits * 100 + int(entry.get("default_priority") or 0), entry))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in scored]


def load_series_observations(
    series_id: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Load deduplicated, quality-filtered daily observations with return calculation and provenance."""
    resolved_root = Path(root) if root is not None else get_root()

    def _load(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        cat = {c["series_id"]: c for c in build_workspace_catalog(db=conn, root=resolved_root)}
        meta = cat.get(series_id)
        if meta is None:
            raise ValueError(f"Unknown series_id `{series_id}` not found in workspace catalog.")

        rows: list[dict[str, Any]] = []
        if series_id in ("FPI_CASH_DAILY_NSDL", "FII_CASH_DAILY_NSE", "DII_CASH_DAILY_NSE"):
            venue = meta["venue"]
            cats = ("DII",) if series_id == "DII_CASH_DAILY_NSE" else ("FII", "FPI", "FII/FPI")
            ph = ",".join("?" for _ in cats)
            where = [
                "venue_scope = ?",
                f"upper(coalesce(investor_category, '')) IN ({ph})",
                "lower(coalesce(frequency, '')) = 'daily'",
                "coalesce(quality_disposition, 'VALID') NOT IN ('REFERENCE_ONLY', 'QUARANTINED')",
                "net_cr IS NOT NULL AND isfinite(net_cr)",
            ]
            params: list[Any] = [venue, *cats]
            if start_date:
                where.append("substr(trim(session_date), 1, 10) >= ?")
                params.append(start_date[:10])
            if end_date:
                where.append("substr(trim(session_date), 1, 10) <= ?")
                params.append(end_date[:10])
            raw = conn.execute(
                f"""
                SELECT substr(trim(session_date), 1, 10) AS sd, net_cr, gross_buy_cr, gross_sell_cr,
                       source, release_evidence, published_at, available_at, fetched_at,
                       vintage_id, raw_sha256, provisional_status, quality_disposition, investor_category
                FROM fii_dii_cash_flows
                WHERE {' AND '.join(where)}
                ORDER BY sd ASC, fetched_at DESC
                """,
                params,
            ).fetchall()
            # Rank revisions per date (final > revised > provisional) cleanly
            fin_rank = {"final": 4, "revised": 3, "provisional": 2}
            by_d: dict[str, dict[str, Any]] = {}
            for r in raw:
                sd = str(r[0])
                net_v = _safe_float(r[1])
                if net_v is None:
                    continue
                rk = (fin_rank.get(str(r[11] or "").lower(), 1), str(r[6] or r[7] or r[8] or ""))
                cur = {
                    "date": sd,
                    "value": round(net_v, 4),
                    "level": round(net_v, 4),
                    "return_pct": None,
                    "gross_buy_cr": _safe_float(r[2]),
                    "gross_sell_cr": _safe_float(r[3]),
                    "unit": "INR crore",
                    "currency": "INR",
                    "venue": venue,
                    "source": r[4],
                    "source_url": meta.get("source_url"),
                    "published_at": _format_ts(r[6]),
                    "available_at": _format_ts(r[7]),
                    "fetched_at": _format_ts(r[8]),
                    "publication_date_known": bool(_format_ts(r[6]) or _format_ts(r[7])),
                    "vintage_id": r[9],
                    "raw_sha256": r[10],
                    "provisional_status": r[11],
                    "quality_status": r[12] or "VALID",
                    "investor_category": r[13],
                    "_rk": rk,
                }
                prev = by_d.get(sd)
                if prev is None or cur["_rk"] > prev["_rk"]:
                    by_d[sd] = cur
            rows = [{k: v for k, v in by_d[k].items() if k != "_rk"} for k in sorted(by_d)]

        elif series_id == "FII_PARTICIPANT_OI":
            where = ["upper(participant) = 'FII'"]
            params = []
            if start_date:
                where.append("substr(trim(session_date), 1, 10) >= ?")
                params.append(start_date[:10])
            if end_date:
                where.append("substr(trim(session_date), 1, 10) <= ?")
                params.append(end_date[:10])
            raw = conn.execute(
                f"""
                SELECT substr(trim(session_date), 1, 10) AS sd, SUM(net_contracts), source,
                       MAX(published_at), MAX(available_at), MAX(fetched_at), MAX(raw_sha256)
                FROM fno_participant_positions
                WHERE {' AND '.join(where)} AND instrument_category = 'Index Futures'
                GROUP BY sd, source
                ORDER BY sd ASC
                """,
                params,
            ).fetchall()
            for r in raw:
                val = _safe_float(r[1])
                if val is not None:
                    rows.append({
                        "date": str(r[0]),
                        "value": val,
                        "level": val,
                        "return_pct": None,
                        "unit": "contracts",
                        "currency": "N/A",
                        "venue": "NSE_FNO",
                        "source": r[2],
                        "source_url": meta.get("source_url"),
                        "published_at": _format_ts(r[3]),
                        "available_at": _format_ts(r[4]),
                        "fetched_at": _format_ts(r[5]),
                        "publication_date_known": bool(_format_ts(r[3]) or _format_ts(r[4])),
                        "raw_sha256": r[6],
                        "quality_status": "VERIFIED",
                    })

        elif series_id == "GOLD_INR_COMPUTED":
            g_res = load_series_observations("GOLD_COMEX_USD", start_date=start_date, end_date=end_date, db=conn, root=resolved_root)
            f_res = load_series_observations("USDINR_YAHOO_SPOT", start_date=start_date, end_date=end_date, db=conn, root=resolved_root)
            g_map = {r["date"]: r for r in g_res["observations"]}
            f_map = {r["date"]: r for r in f_res["observations"]}
            common = sorted(set(g_map) & set(f_map))
            prev_lvl: float | None = None
            for d_str in common:
                g_row = g_map[d_str]
                f_row = f_map[d_str]
                lvl = round(float(g_row["level"]) * float(f_row["level"]), 4)
                ret = round(100.0 * (lvl / prev_lvl - 1.0), 6) if (prev_lvl is not None and prev_lvl > 0) else None
                prev_lvl = lvl
                avail_max = max(
                    [x for x in (g_row.get("available_at"), f_row.get("available_at")) if x],
                    default=None,
                )
                rows.append({
                    "date": d_str,
                    "value": ret if ret is not None else 0.0,
                    "level": lvl,
                    "return_pct": ret,
                    "unit": "INR per toz",
                    "currency": "INR",
                    "venue": "COMPUTED_FX_ADJUSTED",
                    "source": "Derived: GOLD_COMEX_USD * USDINR_YAHOO_SPOT",
                    "source_url": None,
                    "published_at": avail_max,
                    "available_at": avail_max,
                    "fetched_at": g_row.get("fetched_at"),
                    "publication_date_known": bool(avail_max),
                    "quality_status": "VERIFIED_DERIVED",
                    "derived_components": {"gold_usd": g_row["level"], "usdinr": f_row["level"]},
                })

        elif meta["table"] == "macro_observations":
            raw_sid, src_ids = _macro_source_filter(series_id)
            ph = ",".join("?" for _ in src_ids)
            where = [
                "series_id = ?",
                f"source_id IN ({ph})",
                "coalesce(quality_disposition, 'VALID') NOT IN ('REFERENCE_ONLY', 'QUARANTINED')",
                "value IS NOT NULL AND isfinite(value)",
            ]
            params = [raw_sid, *src_ids]
            if start_date:
                # Include a couple extra prior days before start_date so first return is accurate if trimmed later
                where.append("observation_date >= ?")
                params.append((date.fromisoformat(start_date[:10]) - timedelta(days=10)).isoformat())
            if end_date:
                where.append("observation_date <= ?")
                params.append(end_date[:10])
            raw = conn.execute(
                f"""
                SELECT observation_date, value, unit, nominal_currency, source, source_id, source_url,
                       calendar, published_at, available_at, fetched_at, vintage_id, raw_sha256, quality_disposition
                FROM macro_observations
                WHERE {' AND '.join(where)}
                ORDER BY observation_date ASC
                """,
                params,
            ).fetchall()
            picked = _pick_prefer_macro_rows(raw)
            prev_lvl = None
            is_rate = meta["value_kind"] == "rate_change"
            for item in picked:
                lvl = float(item["value"])
                if is_rate:
                    chg = round(lvl - prev_lvl, 6) if prev_lvl is not None else None
                else:
                    chg = round(100.0 * (lvl / prev_lvl - 1.0), 6) if (prev_lvl is not None and prev_lvl > 0) else None
                prev_lvl = lvl
                if start_date and item["date"] < start_date[:10]:
                    continue
                rows.append({
                    "date": item["date"],
                    "value": chg if chg is not None else lvl,
                    "level": lvl,
                    "return_pct": chg,
                    "unit": item["unit"] or meta["unit"],
                    "currency": item["nominal_currency"] or meta["currency"],
                    "venue": meta["venue"],
                    "source": item["source"],
                    "source_id": item["source_id"],
                    "source_url": item["source_url"],
                    "calendar": item["calendar"],
                    "published_at": item["published_at"],
                    "available_at": item["available_at"],
                    "fetched_at": item["fetched_at"],
                    "publication_date_known": bool(item["published_at"] or item["available_at"]),
                    "vintage_id": item["vintage_id"],
                    "raw_sha256": item["raw_sha256"],
                    "quality_status": item["quality_disposition"],
                })

        elif meta["table"] == "market_bars_catalog":
            iid = meta["instrument_id"]
            pq_rows = conn.execute(
                "SELECT DISTINCT parquet_path, source, ingested_at FROM market_bars_catalog WHERE instrument_id = ? AND timeframe = '1d' ORDER BY year",
                [iid],
            ).fetchall()
            paths = [str(r[0]) for r in pq_rows if r[0] and Path(r[0]).is_file()]
            src_label = pq_rows[-1][1] if pq_rows else meta["source"]
            ing_ts = _format_ts(pq_rows[-1][2]) if pq_rows else None
            if paths:
                ph = ",".join("?" for _ in paths)
                bar_rows = conn.execute(
                    f"""
                    SELECT substr(CAST(timestamp AS VARCHAR), 1, 10) AS dt,
                           close, available_at, source
                    FROM read_parquet([{ph}], union_by_name=true)
                    WHERE close IS NOT NULL AND isfinite(close) AND close > 0
                    ORDER BY timestamp ASC
                    """,
                    paths,
                ).fetchall()
                by_d_bar: dict[str, tuple[float, str | None, str | None]] = {}
                for b in bar_rows:
                    dt_s = str(b[0])[:10]
                    c_v = _safe_float(b[1])
                    if c_v is not None:
                        by_d_bar[dt_s] = (c_v, _format_ts(b[2]), str(b[3] or src_label))
                prev_lvl = None
                for dt_s in sorted(by_d_bar):
                    if end_date and dt_s > end_date[:10]:
                        continue
                    c_v, av_ts, b_src = by_d_bar[dt_s]
                    ret = round(100.0 * (c_v / prev_lvl - 1.0), 6) if (prev_lvl is not None and prev_lvl > 0) else None
                    prev_lvl = c_v
                    if start_date and dt_s < start_date[:10]:
                        continue
                    is_mcx = meta["venue"] == "MCX"
                    rows.append({
                        "date": dt_s,
                        "value": ret if ret is not None else c_v,
                        "level": c_v,
                        "return_pct": ret,
                        "unit": meta["unit"],
                        "currency": meta["currency"],
                        "venue": meta["venue"],
                        "source": b_src or src_label,
                        "source_url": None,
                        "published_at": None if is_mcx else av_ts,
                        "available_at": None if is_mcx else av_ts,
                        "fetched_at": ing_ts,
                        "publication_date_known": False if is_mcx else bool(av_ts),
                        "quality_status": meta["quality_status"],
                        "raw_available_at_note": f"Parquet stamp={av_ts}" if is_mcx else None,
                    })

        return {"meta": meta, "observations": rows}

    if db is not None:
        return _load(db)
    with connect(resolved_root) as conn:
        return _load(conn)


def inspect_coverage(
    series_ids: list[str],
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Inspect real usable dates, pairwise/joint overlaps, missing NSE calendar sessions, and monthly counts."""
    resolved_root = Path(root) if root is not None else get_root()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        loaded = {sid: load_series_observations(sid, start_date=start_date, end_date=end_date, db=conn, root=resolved_root) for sid in series_ids}
        per_series: list[dict[str, Any]] = []
        date_sets: dict[str, set[str]] = {}
        all_dates: set[str] = set()
        for sid in series_ids:
            obs = loaded[sid]["observations"]
            meta = loaded[sid]["meta"]
            dates = sorted(o["date"] for o in obs)
            date_sets[sid] = set(dates)
            all_dates.update(dates)
            # Monthly event / observation breakdown (discloses zero-observation or zero-selling months cleanly)
            monthly: dict[str, dict[str, int]] = {}
            for o in obs:
                ym = o["date"][:7]
                m = monthly.setdefault(ym, {"observations": 0, "negative_flow_days": 0})
                m["observations"] += 1
                if meta["value_kind"] == "flow" and float(o["level"]) < 0:
                    m["negative_flow_days"] += 1
            per_series.append({
                "series_id": sid,
                "name": meta["name"],
                "venue": meta["venue"],
                "unit": meta["unit"],
                "currency": meta["currency"],
                "frequency": meta["frequency"],
                "usable_dates": len(dates),
                "date_min": dates[0] if dates else None,
                "date_max": dates[-1] if dates else None,
                "quality_status": meta["quality_status"],
                "publication_date_known": all(o.get("publication_date_known") for o in obs) if obs else False,
                "monthly_breakdown": monthly,
                "distinction_note": meta.get("distinction_note"),
            })

        joint_dates = sorted(set.intersection(*date_sets.values())) if date_sets else []
        pairwise: dict[str, dict[str, Any]] = {}
        for i in range(len(series_ids)):
            for j in range(i + 1, len(series_ids)):
                a, b = series_ids[i], series_ids[j]
                ov = sorted(date_sets[a] & date_sets[b])
                pairwise[f"{a}__{b}"] = {
                    "series_a": a,
                    "series_b": b,
                    "overlap_dates": len(ov),
                    "date_min": ov[0] if ov else None,
                    "date_max": ov[-1] if ov else None,
                }

        missing_from_nse_cal: dict[str, Any] = {}
        if joint_dates:
            cal_s = _calendar_sessions_for_range(joint_dates[0], joint_dates[-1])
            joint_set = set(joint_dates)
            missing_joint = [d for d in cal_s if d not in joint_set]
            missing_from_nse_cal = {
                "range": f"{joint_dates[0]} to {joint_dates[-1]}",
                "nse_sessions_in_range": len(cal_s),
                "joint_common_dates": len(joint_dates),
                "missing_session_count": len(missing_joint),
                "missing_sessions_preview": missing_joint[:20],
            }
        elif all_dates:
            mn, mx = min(all_dates), max(all_dates)
            cal_s = _calendar_sessions_for_range(mn, mx)
            missing_from_nse_cal = {
                "range": f"{mn} to {mx}",
                "nse_sessions_in_range": len(cal_s),
                "joint_common_dates": 0,
                "missing_session_count": len(cal_s),
                "missing_sessions_preview": cal_s[:20],
            }

        return {
            "series": per_series,
            "joint_overlap_count": len(joint_dates),
            "joint_overlap_range": f"{joint_dates[0]} to {joint_dates[-1]}" if joint_dates else None,
            "joint_dates_preview": joint_dates[:30],
            "pairwise_overlaps": pairwise,
            "calendar_gap_summary": missing_from_nse_cal,
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)


def get_source_record(
    series_id: str,
    obs_date: str,
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Return full provenance and raw observation fields for a clicked chart point or table row."""
    resolved_root = Path(root) if root is not None else get_root()
    target_d = str(obs_date)[:10]

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        res = load_series_observations(series_id, start_date=target_d, end_date=target_d, db=conn, root=resolved_root)
        # Re-load with minor lookback so return_pct on target_d uses prior observation accurately
        prev_lookback = (date.fromisoformat(target_d) - timedelta(days=14)).isoformat()
        full = load_series_observations(series_id, start_date=prev_lookback, end_date=target_d, db=conn, root=resolved_root)
        match = next((o for o in full["observations"] if o["date"] == target_d), None)
        if match is None and res["observations"]:
            match = res["observations"][0]
        return {
            "found": match is not None,
            "series_meta": res["meta"],
            "observation": match,
            "queried_at_ist": datetime.now(IST).isoformat(timespec="seconds"),
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)
