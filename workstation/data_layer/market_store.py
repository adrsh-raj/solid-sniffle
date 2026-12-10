"""Central institutional market store: canonical instrument master, equity universes, partitioned Parquet OHLCV, DuckDB catalog queries, duplicate quarantine, and cross-source reconciliation."""
from __future__ import annotations

import csv
import gzip
import json
import re
import shutil
import tempfile
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from .. import data
from .pit import resolve_membership_as_of, resolve_membership_panel
from .reference import register_instruments, register_membership_intervals
from .store import connect, digest_bytes, get_root

IST = "Asia/Kolkata"

_BANK_HINTS = {
    "HDFCBANK", "ICICIBANK", "SBIN", "AXISBANK", "KOTAKBANK", "INDUSINDBK",
    "BANKBARODA", "BANKINDIA", "PNB", "CANBK", "UNIONBANK", "FEDERALBNK",
    "IDFCFIRSTB", "AUBANK", "YESBANK", "MAHABANK", "IOB", "INDIANB",
    "BANDHANBNK", "RBLBANK", "KARURVYSYA", "CUB", "UCOBANK", "CENTRALBK", "IDBI",
}

_AUTO_ANCILLARY_HINTS = {
    "MOTHERSON", "BHARATFORG", "BOSCHLTD", "BALKRISIND", "MRF", "APOLLOTYRE",
    "EXIDEIND", "AMARAJABAT", "ARE&M", "SONACOMS", "ENDURANCE", "TIINDIA",
    "UNOMINDA", "MSUMI", "CIEINDIA", "CRAFTSMAN", "SUNDRMFAST", "SKFINDIA",
}

_LOGISTICS_HINTS = {
    "INDIGO", "CONCOR", "DELHIVERY", "GESHIP", "AEGISLOG", "BLUEDART",
    "ADANIPORTS", "GMRAIRPORT", "JSWINFRA", "GPPL", "TCIEXP", "ALLCARGO",
}

_SECTOR_INDEX_CONFIG: tuple[tuple[str, str, str], ...] = (
    ("NIFTY50_IDX", "NSE_INDEX|Nifty 50", "Benchmark"),
    ("NIFTY100_IDX", "NSE_INDEX|Nifty 100", "Benchmark"),
    ("NIFTY200_IDX", "NSE_INDEX|Nifty 200", "Benchmark"),
    ("NIFTY500_IDX", "NSE_INDEX|Nifty 500", "Benchmark"),
    ("NIFTYMID150_IDX", "NSE_INDEX|NIFTY MIDCAP 150", "Benchmark"),
    ("NIFTYSML250_IDX", "NSE_INDEX|NIFTY SMLCAP 250", "Benchmark"),
    ("NIFTYBANK_IDX", "NSE_INDEX|Nifty Bank", "Banks"),
    ("NIFTYFIN_IDX", "NSE_INDEX|Nifty Fin Service", "NBFC/Financials"),
    ("NIFTYIT_IDX", "NSE_INDEX|Nifty IT", "IT"),
    ("NIFTYPHARMA_IDX", "NSE_INDEX|Nifty Pharma", "Pharma"),
    ("NIFTYAUTO_IDX", "NSE_INDEX|Nifty Auto", "Auto"),
    ("NIFTYFMCG_IDX", "NSE_INDEX|Nifty FMCG", "FMCG"),
    ("NIFTYMETAL_IDX", "NSE_INDEX|Nifty Metal", "Metals"),
    ("NIFTYREALTY_IDX", "NSE_INDEX|Nifty Realty", "Realty"),
    ("NIFTYENERGY_IDX", "NSE_INDEX|Nifty Energy", "Power"),
    ("NIFTYOILGAS_IDX", "NSE_INDEX|NIFTY OIL AND GAS", "Oil & Gas"),
    ("NIFTYPSUBANK_IDX", "NSE_INDEX|Nifty PSU Bank", "Banks"),
    ("NIFTYCDUR_IDX", "NSE_INDEX|NIFTY CONSR DURBL", "Consumer Durables"),
    ("NIFTYCHEM_IDX", "NSE_INDEX|Nifty Chemicals", "Chemicals"),
    ("INDIA_VIX", "NSE_INDEX|India VIX", "Volatility"),
)

_ISIN_RE = re.compile(r"^IN[A-Z0-9]{9}[0-9]$")


def market_root(root: Path | None = None) -> Path:
    """Resolve partitioned market store directory (isolated under temp root during tests)."""
    resolved = Path(root) if root is not None else get_root()
    default_ws = Path("private-data/workstation").resolve()
    base = Path("private-data/market") if resolved.resolve() == default_ws else resolved / "market"
    for sub in (
        "raw/upstox",
        "raw/nse",
        "raw/macro",
        "instruments",
        "membership",
        "classifications",
        "corporate_actions",
        "calendars",
        "ohlcv",
        "derivatives",
        "fundamentals",
        "flows",
        "manifests",
        "checkpoints",
        "quality_reports",
    ):
        (base / sub).mkdir(parents=True, exist_ok=True)
    return base


def _parse_listing_date(raw_val: str | None) -> str | None:
    if not raw_val or str(raw_val).strip() in ("", "-", "NA"):
        return None
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(raw_val).strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def map_nse_industry_to_taxonomy(
    nse_industry: str, symbol: str, company_name: str = ""
) -> tuple[str, str, str]:
    """Map NSE constituent Industry label to (sector, industry, sub_industry) in QuantDesk 19-sector taxonomy."""
    sym = symbol.upper().strip()
    ind = (nse_industry or "").strip()
    low = ind.lower()
    comp_low = company_name.lower()

    if low == "financial services":
        if sym in _BANK_HINTS or "bank" in comp_low:
            return ("Banks", "Private/Public Bank", ind)
        return ("NBFC/Financials", "Financial Services", ind)
    if low == "information technology":
        return ("IT", "IT Services & Software", ind)
    if low == "healthcare":
        return ("Pharma", "Pharmaceuticals & Healthcare", ind)
    if low == "automobile and auto components":
        if sym in _AUTO_ANCILLARY_HINTS or any(k in comp_low for k in ("tyre", "motherson", "bosch", "forge", "battery", "exide")):
            return ("Auto Ancillary", "Auto Components & Tyres", ind)
        return ("Auto", "OEM Automobiles", ind)
    if low == "fast moving consumer goods":
        return ("FMCG", "Consumer Staples & FMCG", ind)
    if low == "metals & mining":
        return ("Metals", "Metals & Mining", ind)
    if low == "oil gas & consumable fuels":
        return ("Oil & Gas", "Oil, Gas & Refining", ind)
    if low == "power":
        return ("Power", "Power Generation & Transmission", ind)
    if low == "capital goods":
        return ("Capital Goods", "Industrial & Defence Equipment", ind)
    if low == "construction":
        return ("Infra", "EPC & Construction", ind)
    if low == "realty":
        return ("Realty", "Real Estate", ind)
    if low == "construction materials":
        return ("Cement", "Cement & Building Materials", ind)
    if low == "chemicals":
        return ("Chemicals", "Specialty & Agro Chemicals", ind)
    if low == "telecommunication":
        return ("Telecom", "Telecom Services & Towers", ind)
    if low in ("consumer durables", "consumer services", "textiles"):
        return ("Consumer Durables", ind or "Consumer & Retail", ind)
    if "media" in low:
        return ("Media", "Broadcasting & Media", ind)
    if low == "services":
        if sym in _LOGISTICS_HINTS or any(k in comp_low for k in ("port", "aviation", "air", "logistic", "shipping", "cargo")):
            return ("Aviation/Logistics", "Ports, Aviation & Logistics", ind)
        return ("Infra", "Infrastructure & Business Services", ind)
    if low == "general":
        return ("Capital Goods", "Diversified", ind)
    return ("Capital Goods", ind or "Unclassified", ind)


def _read_nse_constituent_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    cleaned: list[dict[str, str]] = []
    for r in rows:
        sym = (r.get("Symbol") or "").strip()
        isin = (r.get("ISIN Code") or "").strip().upper()
        if not sym or not _ISIN_RE.match(isin):
            continue
        cleaned.append(
            {
                "company_name": (r.get("Company Name") or "").strip(),
                "nse_industry": (r.get("Industry") or "").strip(),
                "symbol": sym,
                "series": (r.get("Series") or "EQ").strip(),
                "isin": isin,
            }
        )
    return cleaned


def _load_gz_or_json(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    raw = path.read_bytes()
    if path.suffix == ".gz" or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    data_obj = json.loads(raw)
    return data_obj if isinstance(data_obj, list) else []


def build_canonical_instrument_master(
    *,
    root: Path | None = None,
    include_derivatives: bool = True,
) -> dict[str, Any]:
    """Build versioned canonical instrument registry from Upstox masters + NSE EQUITY_L + index constituents."""
    mroot = market_root(root)
    raw_upx = mroot / "raw" / "upstox"
    raw_nse = mroot / "raw" / "nse"

    nse_list = _load_gz_or_json(raw_upx / "NSE.json.gz")
    mcx_list = _load_gz_or_json(raw_upx / "MCX.json.gz")
    bse_list = _load_gz_or_json(raw_upx / "BSE.json.gz")

    # Fallback check in private-data/market if test root only has inline NSE files
    if not nse_list and (Path("private-data/market/raw/upstox/NSE.json.gz")).is_file():
        nse_list = _load_gz_or_json(Path("private-data/market/raw/upstox/NSE.json.gz"))

    # Load EQUITY_L for official listing dates & face values
    eq_l: dict[str, dict[str, str]] = {}
    eq_l_path = raw_nse / "EQUITY_L.csv"
    if not eq_l_path.is_file() and Path("private-data/market/raw/nse/EQUITY_L.csv").is_file():
        eq_l_path = Path("private-data/market/raw/nse/EQUITY_L.csv")
    if eq_l_path.is_file():
        with eq_l_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                norm = {k.strip(): (v or "").strip() for k, v in row.items() if k}
                isin = norm.get("ISIN NUMBER", "").upper()
                if isin:
                    eq_l[isin] = norm

    # Universe classifications & NSE industry map (current official + historical seed)
    uni_files = {
        "NIFTY50": raw_nse / "ind_nifty50list.csv",
        "NIFTY100": raw_nse / "ind_nifty100list.csv",
        "NIFTY200": raw_nse / "ind_nifty200list.csv",
        "NIFTY500": raw_nse / "ind_nifty500list.csv",
    }
    uni_members: dict[str, list[dict[str, str]]] = {}
    isin_to_meta: dict[str, dict[str, Any]] = {}
    sym_history: dict[str, set[str]] = defaultdict(set)

    # Read seed CSV first to preserve older symbols for rename tracking (LTIM->LTM, TATAMOTORS->TMPV)
    seed_csv = Path("data/nifty200-seed.csv")
    if seed_csv.is_file():
        for row in _read_nse_constituent_csv(seed_csv):
            sym_history[row["isin"]].add(row["symbol"])
            isin_to_meta.setdefault(row["isin"], dict(row, universe_rank="MID_CAP"))

    for uid, fpath in uni_files.items():
        if not fpath.is_file() and (Path("private-data/market/raw/nse") / fpath.name).is_file():
            fpath = Path("private-data/market/raw/nse") / fpath.name
        parsed = _read_nse_constituent_csv(fpath)
        uni_members[uid] = parsed
        bucket = "LARGE_CAP" if uid in ("NIFTY50", "NIFTY100") else ("MID_CAP" if uid == "NIFTY200" else "SMALL_CAP")
        for row in parsed:
            sym_history[row["isin"]].add(row["symbol"])
            cur = isin_to_meta.get(row["isin"], {})
            cur_bucket = cur.get("universe_rank")
            # Keep smallest-cap rank specificity (LARGE > MID > SMALL)
            rank_order = {"LARGE_CAP": 1, "MID_CAP": 2, "SMALL_CAP": 3}
            chosen_bucket = bucket if rank_order.get(bucket, 9) < rank_order.get(str(cur_bucket), 9) else str(cur_bucket)
            isin_to_meta[row["isin"]] = {**row, "universe_rank": chosen_bucket}

    now_iso = datetime.now(UTC).isoformat()
    today_iso = date.today().isoformat()

    records_by_id: dict[str, dict[str, Any]] = {}

    # 1. Process Upstox NSE equities & indices (+ curated active near futures from NSE_FO, NCD_FO, MCX_FO)
    for item in nse_list:
        seg = str(item.get("segment") or "")
        ikey = str(item.get("instrument_key") or "").strip()
        sym = str(item.get("trading_symbol") or item.get("symbol") or "").strip()
        if not ikey or not sym:
            continue

        if seg == "NSE_EQ" and item.get("instrument_type") in ("EQ", "BE", "BZ", "SM", "ST", "RE", "RR", "IV", None):
            isin = str(item.get("isin") or "").strip().upper() or None
            if isin:
                sym_history[isin].add(sym)
            umeta = isin_to_meta.get(isin or "", {})
            lmeta = eq_l.get(isin or "", {})
            cname = umeta.get("company_name") or str(item.get("name") or sym)
            nse_ind = umeta.get("nse_industry") or ""
            sec, ind, sub_ind = map_nse_industry_to_taxonomy(nse_ind, sym, cname) if nse_ind else ("Capital Goods", "NSE Equity", "")
            raw_tick = float(item.get("tick_size") or 5.0)
            tick_inr = raw_tick / 100.0 if raw_tick >= 1.0 else raw_tick
            prev_syms = sorted(s for s in sym_history.get(isin or "", set()) if s != sym)
            listing_dt = _parse_listing_date(lmeta.get("DATE OF LISTING"))
            iid = ikey
            records_by_id[iid] = {
                "internal_id": iid,
                "instrument_id": iid,
                "isin": isin,
                "symbol": sym,
                "company_name": cname,
                "exchange": "NSE",
                "segment": "NSE_EQ",
                "instrument_type": str(item.get("instrument_type") or "EQ"),
                "upstox_key": ikey,
                "sector": sec,
                "industry": ind,
                "sub_industry": sub_ind,
                "market_cap_bucket": umeta.get("universe_rank") or "LISTED_OTHER",
                "tick_size": tick_inr,
                "lot_size": max(1, int(item.get("lot_size") or 1)),
                "multiplier": float(item.get("qty_multiplier") or 1.0),
                "expiry": None,
                "active": True,
                "effective_from": listing_dt or "2016-01-01",
                "effective_to": None,
                "listing_date": listing_dt,
                "previous_symbols": prev_syms,
                "source_provenance": "upstox_nse_json+nse_equity_l+nse_indices",
            }
        elif seg == "NSE_INDEX":
            idx_sector = next((s for _, k, s in _SECTOR_INDEX_CONFIG if k == ikey), "Benchmark")
            records_by_id[ikey] = {
                "internal_id": ikey,
                "instrument_id": ikey,
                "isin": None,
                "symbol": sym,
                "company_name": str(item.get("name") or sym),
                "exchange": "NSE",
                "segment": "NSE_INDEX",
                "instrument_type": "INDEX",
                "upstox_key": ikey,
                "sector": idx_sector,
                "industry": "Market Index",
                "sub_industry": idx_sector,
                "market_cap_bucket": "INDEX",
                "tick_size": 0.05,
                "lot_size": 1,
                "multiplier": 1.0,
                "expiry": None,
                "active": True,
                "effective_from": "2016-01-01",
                "effective_to": None,
                "listing_date": None,
                "previous_symbols": [],
                "source_provenance": "upstox_nse_json",
            }
        elif include_derivatives and seg in ("NSE_FO", "NCD_FO") and item.get("instrument_type") == "FUT":
            exp_ms = item.get("expiry")
            exp_iso = (
                datetime.fromtimestamp(float(exp_ms) / 1000.0, tz=UTC).date().isoformat()
                if exp_ms
                else None
            )
            records_by_id[ikey] = {
                "internal_id": ikey,
                "instrument_id": ikey,
                "isin": None,
                "symbol": sym,
                "company_name": str(item.get("name") or sym),
                "exchange": "NSE" if seg == "NSE_FO" else "NSE_CDS",
                "segment": seg,
                "instrument_type": "FUT",
                "upstox_key": ikey,
                "sector": "Derivatives" if seg == "NSE_FO" else "Currency",
                "industry": "Index/Stock Futures" if seg == "NSE_FO" else "FX Futures",
                "sub_industry": str(item.get("underlying_symbol") or item.get("name") or ""),
                "market_cap_bucket": "DERIVATIVE",
                "tick_size": float(item.get("tick_size") or 5.0) / 100.0,
                "lot_size": max(1, int(item.get("lot_size") or 1)),
                "multiplier": float(item.get("qty_multiplier") or 1.0),
                "expiry": exp_iso,
                "active": True,
                "effective_from": today_iso,
                "effective_to": exp_iso,
                "listing_date": None,
                "previous_symbols": [],
                "source_provenance": "upstox_nse_json",
            }

    if include_derivatives:
        for item in mcx_list:
            if item.get("segment") != "MCX_FO" or item.get("instrument_type") != "FUT":
                continue
            ikey = str(item.get("instrument_key") or "").strip()
            sym = str(item.get("trading_symbol") or "").strip()
            if not ikey or not sym:
                continue
            exp_ms = item.get("expiry")
            exp_iso = (
                datetime.fromtimestamp(float(exp_ms) / 1000.0, tz=UTC).date().isoformat()
                if exp_ms
                else None
            )
            records_by_id[ikey] = {
                "internal_id": ikey,
                "instrument_id": ikey,
                "isin": None,
                "symbol": sym,
                "company_name": str(item.get("name") or sym),
                "exchange": "MCX",
                "segment": "MCX_FO",
                "instrument_type": "FUT",
                "upstox_key": ikey,
                "sector": "Commodities",
                "industry": "MCX Commodity Futures",
                "sub_industry": str(item.get("underlying_symbol") or item.get("name") or ""),
                "market_cap_bucket": "COMMODITY",
                "tick_size": float(item.get("tick_size") or 1.0) / 100.0,
                "lot_size": max(1, int(item.get("lot_size") or 1)),
                "multiplier": float(item.get("qty_multiplier") or 1.0),
                "expiry": exp_iso,
                "active": True,
                "effective_from": today_iso,
                "effective_to": exp_iso,
                "listing_date": None,
                "previous_symbols": [],
                "source_provenance": "upstox_mcx_json",
            }

    # Ensure BSE reference fallback if NSE omitted anything needed
    del bse_list

    rows_list = sorted(records_by_id.values(), key=lambda r: (r["segment"], r["symbol"], r["internal_id"]))
    content_hash = digest_bytes(json.dumps(rows_list, sort_keys=True).encode())
    master_version = f"v{today_iso}-{content_hash[:8]}"

    # Save versioned Parquet + manifest in private-data/market/instruments/
    inst_df = pd.DataFrame(
        [{**r, "previous_symbols_json": json.dumps(r["previous_symbols"]), "master_version": master_version} for r in rows_list]
    )
    inst_parquet = mroot / "instruments" / f"instrument_master_{master_version}.parquet"
    if not inst_parquet.exists():
        inst_df.to_parquet(inst_parquet, index=False)
    latest_manifest = {
        "master_version": master_version,
        "content_hash": content_hash,
        "count": len(rows_list),
        "created_at": now_iso,
        "parquet_path": str(inst_parquet),
    }
    (mroot / "instruments" / "latest_manifest.json").write_text(json.dumps(latest_manifest, indent=2))

    # Write into DuckDB instrument_master & legacy compatible instruments table (prioritizing core EQ/INDEX + FUTs cleanly)
    with connect(root) as db:
        db.execute("BEGIN TRANSACTION")
        try:
            db.execute("DELETE FROM instrument_master")
            for r in rows_list:
                db.execute(
                    "INSERT INTO instrument_master VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        r["internal_id"],
                        r["isin"],
                        r["symbol"],
                        r["company_name"],
                        r["exchange"],
                        r["segment"],
                        r["instrument_type"],
                        r["upstox_key"],
                        r["sector"],
                        r["industry"],
                        r["sub_industry"],
                        r["market_cap_bucket"],
                        r["tick_size"],
                        r["lot_size"],
                        r["expiry"],
                        r["active"],
                        r["effective_from"],
                        r["effective_to"],
                        r["listing_date"],
                        json.dumps(r["previous_symbols"]),
                        r["source_provenance"],
                        master_version,
                        now_iso,
                    ],
                )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

    # Also register core equities + indices into reference `instruments` table for fast sector/scope lookups
    core_ref = [
        {
            "instrument_id": r["instrument_id"],
            "exchange": r["exchange"],
            "segment": r["segment"],
            "isin": r["isin"],
            "symbol": r["symbol"],
            "sector": r["sector"],
            "industry": r["industry"],
            "lot_size": r["lot_size"],
            "multiplier": r["multiplier"],
            "currency": "INR",
            "listing_date": r["listing_date"],
            "market_cap_bucket": r["market_cap_bucket"],
        }
        for r in rows_list
        if r["segment"] in ("NSE_EQ", "NSE_INDEX", "NCD_FO", "MCX_FO") or r["market_cap_bucket"] in ("LARGE_CAP", "MID_CAP", "SMALL_CAP")
    ]
    # Limit instruments table to NSE_INDEX + NSE_EQ + active FUTs (~10k rows is fast in DuckDB)
    register_instruments(core_ref[:15000], root=root)

    return {
        **latest_manifest,
        "segments": pd.Series([r["segment"] for r in rows_list]).value_counts().to_dict() if rows_list else {},
    }


def build_equity_universes_and_membership(*, root: Path | None = None) -> dict[str, Any]:
    """Resolve NIFTY50/100/200/500 against instrument master, store backfill membership with explicit survivorship tag."""
    mroot = market_root(root)
    raw_nse = mroot / "raw" / "nse"
    now_iso = datetime.now(UTC).isoformat()

    with connect(root) as db:
        master_rows = db.execute(
            "SELECT internal_id, isin, symbol, segment, listing_date, sector FROM instrument_master WHERE segment='NSE_EQ'"
        ).fetchall()
    by_isin = {str(r[1]).upper(): r for r in master_rows if r[1]}
    by_sym = defaultdict(list)
    for r in master_rows:
        by_sym[str(r[2]).upper()].append(r)

    reports: dict[str, Any] = {}
    all_intervals: list[dict[str, Any]] = []

    for uid, fname in (
        ("NIFTY50", "ind_nifty50list.csv"),
        ("NIFTY100", "ind_nifty100list.csv"),
        ("NIFTY200", "ind_nifty200list.csv"),
        ("NIFTY500", "ind_nifty500list.csv"),
    ):
        fpath = raw_nse / fname
        if not fpath.is_file() and (Path("private-data/market/raw/nse") / fname).is_file():
            fpath = Path("private-data/market/raw/nse") / fname
        members = _read_nse_constituent_csv(fpath)
        if not members:
            continue

        mapped: list[dict[str, Any]] = []
        unmapped: list[dict[str, Any]] = []
        ambiguous: list[dict[str, Any]] = []
        for m in members:
            isin = m["isin"]
            sym = m["symbol"]
            rec = by_isin.get(isin)
            match_via = "isin"
            if rec is None:
                cands = by_sym.get(sym.upper(), [])
                if len(cands) == 1:
                    rec = cands[0]
                    match_via = "symbol_fallback"
                elif len(cands) > 1:
                    ambiguous.append({"symbol": sym, "isin": isin, "candidates": [c[0] for c in cands]})
                    continue
            if rec is None:
                unmapped.append({"symbol": sym, "isin": isin})
                continue
            iid = str(rec[0])
            listing_dt = str(rec[4] or "2016-01-01")
            mapped.append(
                {
                    "symbol": sym,
                    "isin": isin,
                    "instrument_id": iid,
                    "sector": str(rec[5] or ""),
                    "listing_date": listing_dt,
                    "match_via": match_via,
                }
            )
            all_intervals.append(
                {
                    "universe_id": uid,
                    "instrument_id": iid,
                    "symbol": sym,
                    "effective_from": max("2016-01-01", listing_dt) if listing_dt else "2016-01-01",
                    "effective_to": None,
                    "available_at": now_iso,
                    "source": "NSE_CURRENT_CONSTITUENT_BACKFILL_SURVIVORSHIP_BIAS_PRESENT",
                    "is_member": True,
                }
            )

        rep = {
            "universe_id": uid,
            "expected": len(members),
            "mapped": len(mapped),
            "unmapped": len(unmapped),
            "ambiguous": len(ambiguous),
            "missing_history_count": 0,
            "survivorship_status": "CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT",
            "unmapped_items": unmapped,
            "ambiguous_items": ambiguous,
            "members": mapped,
            "created_at": now_iso,
        }
        reports[uid] = rep
        (mroot / "membership" / f"{uid.lower()}_mapping_report.json").write_text(json.dumps(rep, indent=2))
        with connect(root) as db:
            db.execute(
                "INSERT OR REPLACE INTO universe_mappings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    uid,
                    rep["expected"],
                    rep["mapped"],
                    rep["unmapped"],
                    rep["ambiguous"],
                    rep["missing_history_count"],
                    json.dumps(rep),
                    now_iso,
                ],
            )

    # Also register historical seed union in NIFTY200_WITH_SEED (all current NIFTY200 + exited seed members)
    seed_csv = Path("data/nifty200-seed.csv")
    if "NIFTY200" in reports:
        for m in reports["NIFTY200"]["members"]:
            all_intervals.append(
                {
                    "universe_id": "NIFTY200_WITH_SEED",
                    "instrument_id": m["instrument_id"],
                    "symbol": m["symbol"],
                    "effective_from": max("2016-01-01", m["listing_date"]) if m.get("listing_date") else "2016-01-01",
                    "effective_to": None,
                    "available_at": now_iso,
                    "source": "NSE_CURRENT_CONSTITUENT_BACKFILL_SURVIVORSHIP_BIAS_PRESENT",
                    "is_member": True,
                }
            )
    if seed_csv.is_file() and "NIFTY200" in reports:
        seed_rows = _read_nse_constituent_csv(seed_csv)
        curr_isins = {m["isin"] for m in reports["NIFTY200"]["members"]}
        added = 0
        for sr in seed_rows:
            if sr["isin"] in curr_isins:
                continue
            rec = by_isin.get(sr["isin"])
            if rec:
                added += 1
                all_intervals.append(
                    {
                        "universe_id": "NIFTY200_WITH_SEED",
                        "instrument_id": str(rec[0]),
                        "symbol": str(rec[2]),
                        "effective_from": max("2016-01-01", str(rec[4] or "2016-01-01")),
                        "effective_to": None,
                        "available_at": now_iso,
                        "source": "NSE_SEED_BACKFILL_SURVIVORSHIP_BIAS_PRESENT",
                        "is_member": True,
                    }
                )
        reports["NIFTY200_SEED_EXITED_ADDED"] = added

    if all_intervals:
        register_membership_intervals(all_intervals, root=root)
        # Update optional capability to reflect backfill caveat explicitly
        with connect(root) as db:
            cur_row = db.execute("SELECT payload_json FROM reference_configs WHERE key='optional_datasets'").fetchone()
            cur = json.loads(cur_row[0]) if cur_row and cur_row[0] else {}
            cur["constituent_history"] = {
                "available": True,
                "pit_verified": False,
                "source": "NSE_CURRENT_CONSTITUENT_BACKFILL",
                "note": "CURRENT-CONSTITUENT BACKFILL — SURVIVORSHIP BIAS PRESENT",
                "ingested_at": now_iso,
            }
            db.execute(
                "INSERT OR REPLACE INTO reference_configs VALUES ('optional_datasets', ?, ?)",
                [json.dumps(cur), now_iso],
            )
            db.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('constituent_history', 'AVAILABLE', ?, ?, '2016-01-01', ?, 'UNVERIFIED_PIT', ?)",
                [json.dumps(cur["constituent_history"]), now_iso, date.today().isoformat(), now_iso],
            )
    return reports


def quarantine_and_save_market_bars(
    bars: pd.DataFrame,
    *,
    exchange: str,
    segment: str,
    timeframe: str,
    adjustment: str,
    source: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate, detect/quarantine same-date duplicate anomalies, write yearly partitioned Parquet, and index in DuckDB."""
    if bars.empty:
        return {"rows_saved": 0, "quarantined": 0, "years": []}
    mroot = market_root(root)
    now_iso = datetime.now(UTC).isoformat()
    df = bars.copy()
    ts = pd.to_datetime(df["timestamp"], errors="raise")
    df["timestamp"] = ts.dt.tz_localize(IST) if ts.dt.tz is None else ts.dt.tz_convert(IST)
    df["symbol"] = df["symbol"].astype(str).str.strip()
    if "instrument_id" not in df.columns:
        df["instrument_id"] = df["symbol"]
    if "available_at" not in df.columns:
        df["available_at"] = df["timestamp"]
    else:
        av = pd.to_datetime(df["available_at"], errors="raise")
        df["available_at"] = av.dt.tz_localize(IST) if av.dt.tz is None else av.dt.tz_convert(IST)
    if "oi" not in df.columns:
        df["oi"] = np.nan

    # Basic numeric sanity
    for col in ("open", "high", "low", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
    bad_mask = (
        df["open"].isna()
        | df["high"].isna()
        | df["low"].isna()
        | df["close"].isna()
        | (df["low"] <= 0)
        | (df["high"] < df[["open", "close"]].max(axis=1) - 1e-6)
        | (df["low"] > df[["open", "close"]].min(axis=1) + 1e-6)
        | (df["volume"] < 0)
    )
    quarantined_records: list[dict[str, Any]] = []
    if bad_mask.any():
        for _, bad in df.loc[bad_mask].iterrows():
            quarantined_records.append(
                {
                    "issue_type": "invalid_ohlc_or_negative",
                    "instrument_id": str(bad["instrument_id"]),
                    "symbol": str(bad["symbol"]),
                    "timestamp": str(bad["timestamp"]),
                    "raw": bad.to_dict(),
                    "resolution": "quarantined_and_excluded",
                    "action": "Dropped corrupted bar prior to Parquet snapshot",
                }
            )
        df = df.loc[~bad_mask].copy()

    # For daily/weekly/monthly bars, deduplicate same calendar date (e.g. Upstox 09:15 vs 00:00 on NSE_INDEX)
    if timeframe in ("1d", "1wk", "1mo"):
        df["_bar_date"] = df["timestamp"].dt.strftime("%Y-%m-%d")
        df["_is_midnight"] = df["timestamp"].dt.strftime("%H:%M:%S") == "00:00:00"
        df = df.sort_values(["instrument_id", "_bar_date", "_is_midnight", "timestamp"], ascending=[True, True, False, False])
        dup_rows = df[df.duplicated(subset=["instrument_id", "_bar_date"], keep="first")]
        if not dup_rows.empty:
            for _, dr in dup_rows.iterrows():
                quarantined_records.append(
                    {
                        "issue_type": "upstox_duplicate_session_timestamp",
                        "instrument_id": str(dr["instrument_id"]),
                        "symbol": str(dr["symbol"]),
                        "timestamp": str(dr["timestamp"]),
                        "raw": dr.drop(labels=["_bar_date", "_is_midnight"]).to_dict(),
                        "resolution": "quarantined_secondary_timestamp",
                        "action": "Retained canonical 00:00 settlement bar for daily date",
                    }
                )
            df = df.drop_duplicates(subset=["instrument_id", "_bar_date"], keep="first")
        df["timestamp"] = pd.to_datetime(df["_bar_date"]).dt.tz_localize(IST)
        df = df.drop(columns=["_bar_date", "_is_midnight"])
    else:
        dup_mask = df.duplicated(subset=["instrument_id", "timestamp"], keep="first")
        if dup_mask.any():
            for _, dr in df.loc[dup_mask].iterrows():
                quarantined_records.append(
                    {
                        "issue_type": "duplicate_intraday_timestamp",
                        "instrument_id": str(dr["instrument_id"]),
                        "symbol": str(dr["symbol"]),
                        "timestamp": str(dr["timestamp"]),
                        "raw": dr.to_dict(),
                        "resolution": "deduplicated_exact_key",
                        "action": "Retained first occurrence on chunk overlap",
                    }
                )
            df = df.loc[~dup_mask].copy()

    df["year"] = df["timestamp"].dt.year.astype(int)
    df = df.sort_values(["symbol", "timestamp"]).reset_index(drop=True)

    saved_years: list[int] = []
    catalog_entries: list[list[Any]] = []
    tf_dir_name = {"1d": "day", "1h": "1h", "15m": "15m", "5m": "5m", "1m": "1m", "1wk": "week"}.get(timeframe, timeframe)
    base_tf_dir = mroot / "ohlcv" / f"exchange={exchange}" / f"segment={segment}" / f"timeframe={tf_dir_name}"

    cols_order = ["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at", "source"]
    df["source"] = source

    for yr, yr_df in df.groupby("year", sort=True):
        yr_int = int(yr)
        part_dir = base_tf_dir / f"year={yr_int}"
        part_dir.mkdir(parents=True, exist_ok=True)
        part_file = part_dir / "data.parquet"

        incoming = yr_df[cols_order].copy()
        if part_file.exists():
            existing = pd.read_parquet(part_file)
            merged = pd.concat([existing, incoming], ignore_index=True)
            merged["timestamp"] = pd.to_datetime(merged["timestamp"])
            merged = merged.sort_values(["instrument_id", "timestamp", "available_at"]).drop_duplicates(
                subset=["instrument_id", "timestamp"], keep="last"
            )
            merged = merged.sort_values(["symbol", "timestamp"]).reset_index(drop=True)
        else:
            merged = incoming.sort_values(["symbol", "timestamp"]).reset_index(drop=True)

        with tempfile.NamedTemporaryFile(dir=part_dir, suffix=".parquet", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            merged.to_parquet(tmp_path, index=False)
            tmp_path.replace(part_file)
        finally:
            tmp_path.unlink(missing_ok=True)

        saved_years.append(yr_int)
        for iid, grp in merged.groupby("instrument_id", sort=False):
            sym_val = str(grp["symbol"].iloc[0])
            start_d = str(pd.to_datetime(grp["timestamp"]).min().date())
            end_d = str(pd.to_datetime(grp["timestamp"]).max().date())
            h_val = digest_bytes(f"{iid}|{timeframe}|{yr_int}|{len(grp)}|{start_d}|{end_d}".encode())
            catalog_entries.append(
                [
                    str(iid),
                    sym_val,
                    exchange,
                    segment,
                    timeframe,
                    yr_int,
                    start_d,
                    end_d,
                    len(grp),
                    adjustment,
                    str(part_file),
                    h_val,
                    source,
                    now_iso,
                ]
            )

    with connect(root) as db:
        db.execute("BEGIN TRANSACTION")
        try:
            for row in catalog_entries:
                db.execute(
                    "INSERT OR REPLACE INTO market_bars_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
            for q in quarantined_records[:500]:
                qid = digest_bytes(
                    f"{q['issue_type']}|{q['instrument_id']}|{q['timestamp']}|{timeframe}".encode()
                )[:24]
                db.execute(
                    "INSERT OR REPLACE INTO data_quarantine VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        qid,
                        f"market:{timeframe}",
                        q["instrument_id"],
                        q["symbol"],
                        q["timestamp"],
                        timeframe,
                        q["issue_type"],
                        json.dumps(q["raw"], default=str),
                        q["resolution"],
                        q["action"],
                        source,
                        now_iso,
                    ],
                )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

    return {
        "rows_saved": len(df),
        "quarantined": len(quarantined_records),
        "years": saved_years,
    }


def query_market_ohlcv(
    *,
    symbols: list[str] | None = None,
    instrument_ids: list[str] | None = None,
    timeframe: str = "1d",
    start_date: str | None = None,
    end_date: str | None = None,
    root: Path | None = None,
) -> pd.DataFrame:
    """Lazy DuckDB Parquet scan across central market partitions for selected symbols/dates/timeframe."""
    mroot = market_root(root)
    tf_dir_name = {"1d": "day", "1h": "1h", "15m": "15m", "5m": "5m", "1m": "1m", "1wk": "week"}.get(timeframe, timeframe)
    with connect(root) as db:
        where = ["timeframe = ?"]
        params: list[Any] = [timeframe]
        if start_date:
            where.append("year >= ?")
            params.append(int(start_date[:4]))
        if end_date:
            where.append("year <= ?")
            params.append(int(end_date[:4]))
        if symbols:
            ph = ",".join(["?"] * len(symbols))
            where.append(f"symbol IN ({ph})")
            params.extend(symbols)
        if instrument_ids:
            ph = ",".join(["?"] * len(instrument_ids))
            where.append(f"instrument_id IN ({ph})")
            params.extend(instrument_ids)
        paths = [
            r[0]
            for r in db.execute(
                f"SELECT DISTINCT parquet_path FROM market_bars_catalog WHERE {' AND '.join(where)}",
                params,
            ).fetchall()
            if r[0] and Path(r[0]).is_file()
        ]
    if not paths:
        # Fallback glob if catalog missed partition
        paths = sorted(
            str(p) for p in mroot.glob(f"ohlcv/exchange=*/**/timeframe={tf_dir_name}/year=*/data.parquet")
        )
        if not paths:
            paths = sorted(str(p) for p in mroot.glob(f"ohlcv/exchange=*/timeframe={tf_dir_name}/year=*/data.parquet"))
    if not paths:
        return pd.DataFrame(columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])

    clauses = ["1=1"]
    qparams: list[Any] = []
    if symbols:
        ph = ",".join(["?"] * len(symbols))
        clauses.append(f"symbol IN ({ph})")
        qparams.extend(symbols)
    if instrument_ids:
        ph = ",".join(["?"] * len(instrument_ids))
        clauses.append(f"instrument_id IN ({ph})")
        qparams.extend(instrument_ids)
    if start_date:
        clauses.append("CAST(timestamp AS DATE) >= CAST(? AS DATE)")
        qparams.append(start_date[:10])
    if end_date:
        clauses.append("CAST(timestamp AS DATE) <= CAST(? AS DATE)")
        qparams.append(end_date[:10])

    # DuckDB parquet scan directly with predicate pushdown
    con = duckdb.connect(":memory:")
    try:
        df = con.execute(
            f"SELECT instrument_id, symbol, timestamp, open, high, low, close, volume, oi, available_at "
            f"FROM read_parquet(?) WHERE {' AND '.join(clauses)} ORDER BY symbol, timestamp",
            [paths, *qparams],
        ).df()
    finally:
        con.close()
    if not df.empty:
        ts = pd.to_datetime(df["timestamp"])
        df["timestamp"] = ts.dt.tz_localize(IST) if ts.dt.tz is None else ts.dt.tz_convert(IST)
    return df


def assemble_scope_dataset(
    *,
    scope_type: str,
    timeframe: str = "1d",
    start_date: str | None = None,
    end_date: str | None = None,
    symbols: list[str] | None = None,
    sectors: list[str] | None = None,
    industries: list[str] | None = None,
    universe_id: str | None = None,
    universe_policy: str = "AUTO",
    allow_pre_entry_warmup: bool = False,
    expected_count: int | None = None,
    warmup_bars: int = 0,
    min_bars_per_symbol: int = 5,
    root: Path | None = None,
) -> dict[str, Any]:
    """Resolve a multi-level research scope against DuckDB catalog and register an immutable research snapshot."""
    target_root = Path(root) if root is not None else get_root()
    with connect(target_root) as db:
        master_rows = db.execute(
            "SELECT internal_id, symbol, sector, industry, segment, market_cap_bucket, listing_date, effective_to, active FROM instrument_master"
        ).fetchall()
        iv_rows = [
            {
                "universe_id": r[0],
                "instrument_id": r[1],
                "symbol": r[2],
                "effective_from": r[3],
                "effective_to": r[4],
                "available_at": r[5],
                "source": r[6],
                "is_member": r[7],
            }
            for r in db.execute(
                "SELECT universe_id, instrument_id, symbol, effective_from, effective_to, available_at, source, is_member FROM membership_intervals"
            ).fetchall()
        ]
        ca_rows = db.execute(
            "SELECT instrument_id, symbol, ex_date, action_type, cash_per_old, supported, unsupported_reason, source FROM corporate_actions"
        ).fetchall()
        cat_rows = db.execute(
            "SELECT DISTINCT instrument_id, symbol, segment, adjustment FROM market_bars_catalog WHERE timeframe=?",
            [timeframe],
        ).fetchall()

    by_id = {str(r[0]): r for r in master_rows}
    by_sym: dict[str, tuple[Any, ...]] = {}
    for r in master_rows:
        if r[4] in ("NSE_EQ", "NSE_INDEX"):
            by_sym.setdefault(str(r[1]), r)
        elif str(r[1]) not in by_sym:
            by_sym[str(r[1])] = r

    cat_by_id = {str(r[0]): r for r in cat_rows}
    cat_by_sym = {str(r[1]): r for r in cat_rows}
    surv_warnings: list[str] = []
    warmup_warnings: list[str] = []

    target_iids: list[str] = []
    target_syms: list[str] = []
    effective_policy = str(universe_policy or "AUTO").upper()
    exploratory_only = False
    pit_verified = True
    coverage_status = "DIRECT_SCOPE"
    mem_rev = "direct"
    pit_rows_for_panel: list[dict[str, Any]] = []
    uid_resolved: str | None = None
    partial_roster_dates: list[str] = []
    missing_departing_members: list[dict[str, Any]] = []
    unresolved_delistings: list[dict[str, Any]] = []

    sc = scope_type.upper()
    if sc == "SINGLE":
        req_syms = symbols or ["INFY"]
        for s in req_syms:
            m = by_id.get(s) or by_sym.get(s)
            if m:
                target_iids.append(str(m[0]))
                target_syms.append(str(m[1]))
            else:
                target_syms.append(s)
    elif sc in ("CUSTOM_BASKET", "BUSINESS_GROUP"):
        for s in (symbols or []):
            m = by_id.get(s) or by_sym.get(s)
            if m:
                target_iids.append(str(m[0]))
                target_syms.append(str(m[1]))
            else:
                target_syms.append(s)
    elif sc == "SECTOR":
        wanted = {s.lower() for s in (sectors or [])}
        # Only equities (or indices if none) in requested sectors that exist in market catalog
        cands = [r for r in master_rows if str(r[2]).lower() in wanted and r[4] == "NSE_EQ" and str(r[0]) in cat_by_id]
        if not cands:
            cands = [r for r in master_rows if str(r[2]).lower() in wanted and str(r[0]) in cat_by_id]
        target_iids = [str(r[0]) for r in cands]
        target_syms = [str(r[1]) for r in cands]
    elif sc == "INDUSTRY":
        wanted = {i.lower() for i in (industries or [])}
        cands = [r for r in master_rows if wanted & {str(r[3]).lower()} and r[4] == "NSE_EQ" and str(r[0]) in cat_by_id]
        if not cands:
            # Partial match fallback on industry substring
            cands = [r for r in master_rows if any(w in str(r[3]).lower() for w in wanted) and r[4] == "NSE_EQ" and str(r[0]) in cat_by_id]
        target_iids = [str(r[0]) for r in cands]
        target_syms = [str(r[1]) for r in cands]
    elif sc in ("NIFTY_50", "NIFTY_100", "NIFTY_200", "NIFTY_500", "INDEX_UNIVERSE"):
        uid_map = {"NIFTY_50": "NIFTY50", "NIFTY_100": "NIFTY100", "NIFTY_200": "NIFTY200", "NIFTY_500": "NIFTY500"}
        uid = universe_id or uid_map.get(sc, "NIFTY200")
        uid_resolved = uid
        uid_ivs = [r for r in iv_rows if r.get("universe_id") == uid]
        pit_rows_for_panel = [
            r
            for r in uid_ivs
            if not any(k in str(r.get("source", "")).upper() for k in ("SURVIVORSHIP", "BACKFILL", "UNDATED", "UNKNOWN"))
        ]
        bf_rows = [
            r
            for r in uid_ivs
            if any(k in str(r.get("source", "")).upper() for k in ("SURVIVORSHIP", "BACKFILL", "UNDATED", "UNKNOWN"))
        ]
        as_of_end = f"{end_date[:10]}T23:59:59+05:30" if end_date else datetime.now(UTC).isoformat()

        if effective_policy == "CURRENT_BASKET_EXPLORATORY":
            exploratory_only = True
            pit_verified = False
            coverage_status = "BACKFILL_UNVERIFIED"
            pit = resolve_membership_as_of(bf_rows or pit_rows_for_panel, as_of_end, universe_id=uid)
            surv_warnings.append(
                pit.get("survivorship_warning")
                or f"CURRENT_BASKET_EXPLORATORY: {uid} retrospective current basket does not establish historical eligibility."
            )
            for mem in pit.get("members", []):
                target_iids.append(str(mem["instrument_id"]))
                target_syms.append(str(mem["symbol"]))
        elif pit_rows_for_panel:
            effective_policy = "HISTORICAL_PIT"
            start_bound = start_date[:10] if start_date else "0000-01-01"
            end_bound = end_date[:10] if end_date else "9999-12-31"
            for r in pit_rows_for_panel:
                ef = str(r.get("effective_from") or "")[:10]
                et = str(r.get("effective_to") or "")[:10] if r.get("effective_to") else None
                if ef <= end_bound and (et is None or et >= start_bound):
                    target_iids.append(str(r["instrument_id"]))
                    target_syms.append(str(r["symbol"]))
            if not target_iids:
                raise ValueError(
                    f"MISSING_COVERAGE: Zero eligible historical constituents for {uid} overlapping {start_bound}..{end_bound}."
                )
        else:
            if effective_policy == "HISTORICAL_PIT":
                raise ValueError(
                    f"NEEDS DATA: Historical PIT membership intervals missing for {uid}; cannot run HISTORICAL_PIT scope."
                )
            if bf_rows:
                effective_policy = "CURRENT_BASKET_EXPLORATORY"
                exploratory_only = True
                pit_verified = False
                coverage_status = "BACKFILL_UNVERIFIED"
                mem_rev = "exploratory_backfill"
                pit = resolve_membership_as_of(bf_rows, datetime.now(UTC).isoformat(), universe_id=uid)
                if pit.get("survivorship_warning"):
                    surv_warnings.append(pit["survivorship_warning"])
                for mem in pit.get("members", []):
                    target_iids.append(str(mem["instrument_id"]))
                    target_syms.append(str(mem["symbol"]))
            else:
                raise ValueError(f"MISSING_COVERAGE: Zero membership intervals available for {uid}.")
    elif sc == "INDEX":
        if symbols:
            for s in symbols:
                c = cat_by_id.get(s) or cat_by_sym.get(s)
                if c:
                    target_iids.append(str(c[0]))
                    target_syms.append(str(c[1]))
        else:
            cands = [r for r in cat_rows if r[2] == "NSE_INDEX"]
            target_iids = [str(r[0]) for r in cands]
            target_syms = [str(r[1]) for r in cands]
    elif sc == "COMMODITY":
        cands = [r for r in cat_rows if "MCX" in str(r[2]) or str(r[1]) in ("GOLD", "SILVER", "BRENT")]
        if symbols:
            cands = [r for r in cands if r[1] in symbols or r[0] in symbols]
        target_iids = [str(r[0]) for r in cands]
        target_syms = [str(r[1]) for r in cands]
    elif sc == "CURRENCY":
        cands = [r for r in cat_rows if "NCD" in str(r[2]) or "USDINR" in str(r[1]) or "DXY" in str(r[1])]
        if symbols:
            cands = [r for r in cands if r[1] in symbols or r[0] in symbols]
        target_iids = [str(r[0]) for r in cands]
        target_syms = [str(r[1]) for r in cands]
    elif sc == "CROSS_ASSET":
        cands = [r for r in cat_rows if r[2] in ("NSE_INDEX", "MACRO", "MCX_FO", "NCD_FO")]
        if symbols:
            cands = [r for r in cands if r[1] in symbols or r[0] in symbols]
        target_iids = [str(r[0]) for r in cands]
        target_syms = [str(r[1]) for r in cands]
    else:
        raise ValueError(f"Unsupported scope_type: {scope_type}")

    # Deduplicate cleanly while keeping order
    target_iids = list(dict.fromkeys(target_iids))
    target_syms = list(dict.fromkeys(target_syms))
    if not target_iids and not target_syms:
        raise ValueError(f"No instruments matched scope {scope_type} in market store")

    raw_df = query_market_ohlcv(
        instrument_ids=target_iids if target_iids else None,
        symbols=None if target_iids else target_syms,
        timeframe=timeframe,
        start_date=start_date,
        end_date=end_date,
        root=target_root,
    )
    if raw_df.empty:
        raise ValueError(
            f"Zero {timeframe} bars present in central market store for scope {scope_type} "
            f"({start_date or 'min'}..{end_date or 'max'}). Download or adjust timeframe first."
        )

    # Apply separated eligibility layer per bar date when resolving historical PIT index membership
    raw_df = raw_df.copy()
    ts_parsed = pd.to_datetime(raw_df["timestamp"])
    ts_ist = ts_parsed.dt.tz_localize(IST) if ts_parsed.dt.tz is None else ts_parsed.dt.tz_convert(IST)
    raw_df["_bar_day"] = ts_ist.dt.strftime("%Y-%m-%d")
    has_delisting_recovery = False

    if effective_policy == "HISTORICAL_PIT" and uid_resolved is not None and pit_rows_for_panel:
        bar_dates = sorted(raw_df["_bar_day"].unique().tolist())
        panel = resolve_membership_panel(
            pit_rows_for_panel,
            bar_dates,
            universe_id=uid_resolved,
            expected_count=expected_count,
        )
        mem_rev = str(panel.get("membership_revision") or "pit")
        coverage_status = str(panel.get("coverage_status") or "VERIFIED_PIT")
        partial_roster_dates = list(panel.get("partial_roster_dates") or [])
        if not panel.get("pit_verified"):
            pit_verified = False
            if panel.get("survivorship_warning"):
                surv_warnings.append(str(panel["survivorship_warning"]))

        union_active_iids = panel.get("union_iids") or []
        if not union_active_iids:
            raise ValueError(
                f"MISSING_COVERAGE: Zero eligible historical constituents for {uid_resolved} across {bar_dates[0]}..{bar_dates[-1]}."
            )

        present_iids = set(raw_df["instrument_id"].astype(str).unique())
        for iid in union_active_iids:
            if iid not in present_iids:
                pit_verified = False
                missing_departing_members.append({"instrument_id": iid, "reason": "missing_historical_bars_for_member"})
        if missing_departing_members:
            surv_warnings.append(
                f"MISSING DEPARTING/HISTORICAL MEMBERS ({len(missing_departing_members)}): "
                + ", ".join(m["instrument_id"] for m in missing_departing_members[:5])
            )

        # Check terminal corporate actions (delisting/merger/bankruptcy/suspension) for active members whose prices stop early
        ca_by_iid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for ca_iid, ca_sym, ca_ex, ca_type, ca_cash, ca_sup, ca_unsup, ca_src in ca_rows:
            if str(ca_type or "").upper() in ("DELISTING", "MERGER", "BANKRUPTCY", "SUSPENSION"):
                ca_by_iid[str(ca_iid)].append({
                    "ex_date": str(ca_ex)[:10],
                    "action_type": str(ca_type).upper(),
                    "cash_per_old": ca_cash,
                    "supported": bool(ca_sup),
                    "reason": ca_unsup,
                })

        daily_members = panel["daily_members"]
        first_act = panel["first_active_date"]
        last_act = panel["last_active_date"]
        bar_days_set_by_iid = {
            str(iid): sorted(grp["_bar_day"].unique().tolist())
            for iid, grp in raw_df.groupby("instrument_id")
        }
        delist_recovery_by_row: dict[tuple[str, str], tuple[float, str]] = {}
        global_last_day = bar_dates[-1]

        for iid in union_active_iids:
            if iid not in bar_days_set_by_iid:
                continue
            iid_days = bar_days_set_by_iid[iid]
            last_bar_d = iid_days[-1]
            expected_end_d = last_act.get(iid, last_bar_d)
            m_info = by_id.get(iid)
            m_inactive = bool(m_info and m_info[8] is False)
            # Check if bars stopped while still in universe OR instrument exited before end of window with zero post-exit bars
            stopped_prematurely = last_bar_d < expected_end_d or (last_bar_d < global_last_day and last_bar_d <= expected_end_d)
            ca_list = ca_by_iid.get(iid, [])
            if stopped_prematurely or ca_list:
                term_match = next(
                    (
                        c
                        for c in ca_list
                        if c["ex_date"] >= last_bar_d
                        and c["supported"]
                        and c["cash_per_old"] is not None
                        and np.isfinite(float(c["cash_per_old"]))
                        and float(c["cash_per_old"]) >= 0.0
                    ),
                    None,
                )
                if term_match is not None:
                    delist_recovery_by_row[(iid, last_bar_d)] = (
                        float(term_match["cash_per_old"]),
                        f"delisted_terminal_recovery_{term_match['action_type'].lower()}",
                    )
                elif stopped_prematurely or ca_list:
                    pit_verified = False
                    unresolved_delistings.append({
                        "instrument_id": iid,
                        "last_bar_date": last_bar_d,
                        "expected_active_until": expected_end_d,
                        "reason": "unresolved_delisting_or_suspension_price",
                    })

        if unresolved_delistings:
            surv_warnings.append(
                f"UNRESOLVED DELISTING/SUSPENSION PRICES ({len(unresolved_delistings)}): "
                + ", ".join(f"{u['instrument_id']}@{u['last_bar_date']}" for u in unresolved_delistings[:5])
            )

        in_u_list: list[bool] = []
        elig_r_list: list[str] = []
        delist_rec_list: list[float] = []
        for iid_v, day_v in zip(raw_df["instrument_id"].astype(str), raw_df["_bar_day"]):
            rec_info = delist_recovery_by_row.get((iid_v, day_v))
            if rec_info is not None:
                has_delisting_recovery = True
                delist_rec_list.append(rec_info[0])
                in_u_list.append(iid_v in daily_members.get(day_v, set()))
                elig_r_list.append(rec_info[1])
                continue
            delist_rec_list.append(np.nan)
            is_mem = iid_v in daily_members.get(day_v, set())
            in_u_list.append(is_mem)
            if is_mem:
                elig_r_list.append("pit_member")
            elif day_v < first_act.get(iid_v, "9999-12-31"):
                elig_r_list.append("pre_entry")
            elif day_v > last_act.get(iid_v, "0000-01-01"):
                elig_r_list.append("removed_after_exit")
            else:
                elig_r_list.append("non_member")

        raw_df["in_universe"] = in_u_list
        raw_df["eligibility_reason"] = elig_r_list
        if has_delisting_recovery:
            raw_df["delisting_recovery"] = delist_rec_list
        if not allow_pre_entry_warmup:
            raw_df = raw_df[raw_df["eligibility_reason"] != "pre_entry"].copy()
        if raw_df.empty or int(raw_df["in_universe"].sum()) == 0:
            raise ValueError("MISSING_COVERAGE: Zero in-universe observations remain after membership masking.")
    else:
        raw_df["in_universe"] = True
        raw_df["eligibility_reason"] = "current_basket_exploratory" if exploratory_only else "direct_scope"

    raw_df = raw_df.drop(columns=["_bar_day"], errors="ignore")

    counts = raw_df.groupby("symbol").size().to_dict()
    req_min = max(min_bars_per_symbol, warmup_bars if warmup_bars > 0 else 1)
    eligible_syms = sorted(s for s, c in counts.items() if int(c) >= min_bars_per_symbol)
    excluded_short = [{"symbol": s, "bars": int(c), "reason": f"< min_bars ({min_bars_per_symbol})"} for s, c in counts.items() if int(c) < min_bars_per_symbol]
    missing_from_store = [{"symbol": s, "bars": 0, "reason": f"no {timeframe} bars ingested"} for s in target_syms if s not in counts]
    below_warmup = [s for s in eligible_syms if int(counts[s]) < req_min]
    if below_warmup and warmup_bars > 0:
        warmup_warnings.append(f"{len(below_warmup)} eligible symbols have < warmup ({warmup_bars} bars) and may emit leading NaNs.")

    filt_df = raw_df[raw_df["symbol"].isin(eligible_syms)].copy()
    if filt_df.empty:
        raise ValueError(f"All matched symbols have < {min_bars_per_symbol} bars in {timeframe} store")

    # Detect price adjustment basis cleanly from catalog (Upstox EQ is vendor-adjusted; raw indices/FUT are raw)
    adjs = {str(cat_by_id.get(iid, ("", "", "", "vendor-adjusted"))[3]) for iid in filt_df["instrument_id"].unique()}
    adj_label = "raw" if adjs == {"raw"} else "vendor-adjusted"

    # Common date coverage diagnostics
    sym_date_sets = filt_df.groupby("symbol")["timestamp"].agg(lambda x: set(pd.to_datetime(x).dt.strftime("%Y-%m-%d")))
    common_dates = set.intersection(*sym_date_sets.tolist()) if not sym_date_sets.empty else set()
    min_d = str(pd.to_datetime(filt_df["timestamp"]).min().date())
    max_d = str(pd.to_datetime(filt_df["timestamp"]).max().date())

    label_scope = universe_id or (",".join(sectors) if sectors else None) or (",".join(industries) if industries else None) or (target_syms[0] if len(target_syms) == 1 else scope_type)
    ds_name = f"Market · {sc} ({label_scope}) · {timeframe} · {min_d}..{max_d}"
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
            "available_at",
            "in_universe",
            "eligibility_reason",
        )
    }
    if "oi" in filt_df.columns and filt_df["oi"].notna().any():
        mapping["oi"] = "oi"
    if has_delisting_recovery and "delisting_recovery" in filt_df.columns:
        mapping["delisting_recovery"] = "delisting_recovery"

    surv_warn_str = " | ".join(dict.fromkeys(w for w in surv_warnings if w)) if surv_warnings else None
    quality_overrides: dict[str, Any] = {
        "scope_type": sc,
        "membership_policy": effective_policy,
        "membership_revision": mem_rev,
        "pit_verified": pit_verified,
        "coverage_status": coverage_status,
        "exploratory_only": exploratory_only,
        "allow_pre_entry_warmup": allow_pre_entry_warmup,
        "missing_departing_members": missing_departing_members,
        "unresolved_delistings": unresolved_delistings,
        "partial_roster_dates": partial_roster_dates,
        "warmup_warnings": warmup_warnings,
    }
    if surv_warn_str:
        quality_overrides["survivorship_warning"] = surv_warn_str

    meta = data.snapshot(
        filt_df,
        mapping,
        ds_name,
        adj_label,
        synthetic=False,
        provider="upstox_market_store",
        segment=sc,
        frequency=timeframe,
        deduplicate_identical=True,
        scope_identity={
            "scope_type": sc,
            "universe_policy": effective_policy,
            "membership_revision": mem_rev,
            "allow_pre_entry_warmup": allow_pre_entry_warmup,
        },
        quality_overrides=quality_overrides,
    )

    est_mb = round(float(filt_df.memory_usage(deep=True).sum()) / (1024 * 1024), 2)
    all_warnings = list(dict.fromkeys(surv_warnings + warmup_warnings))
    return {
        "dataset": meta,
        "scope_type": sc,
        "timeframe": timeframe,
        "membership_policy": effective_policy,
        "membership_revision": mem_rev,
        "pit_verified": pit_verified,
        "exploratory_only": exploratory_only,
        "selected_instrument_count": len(target_syms),
        "eligible_instrument_count": len(eligible_syms),
        "excluded_instruments": excluded_short + missing_from_store,
        "missing_departing_members": missing_departing_members,
        "unresolved_delistings": unresolved_delistings,
        "available_date_range": [min_d, max_d],
        "common_date_count": len(common_dates),
        "common_date_range": [min(common_dates), max(common_dates)] if common_dates else [],
        "warmup_bars_requested": warmup_bars,
        "estimated_rows": len(filt_df),
        "estimated_memory_mb": est_mb,
        "warnings": all_warnings,
        "survivorship_warnings": surv_warnings,
        "warmup_warnings": warmup_warnings,
    }


def get_market_summary(*, root: Path | None = None) -> dict[str, Any]:
    mroot = market_root(root)
    total_bytes = sum(p.stat().st_size for p in mroot.rglob("*") if p.is_file())
    disk_usage = shutil.disk_usage(mroot)
    with connect(root) as db:
        master_cnt = int(db.execute("SELECT count(*) FROM instrument_master").fetchone()[0])
        seg_counts = db.execute("SELECT segment, count(*) FROM instrument_master GROUP BY segment").fetchall()
        tf_stats = db.execute(
            """
            SELECT timeframe, count(DISTINCT instrument_id) AS syms, sum(row_count) AS bars,
                   min(start_date), max(end_date)
            FROM market_bars_catalog GROUP BY timeframe ORDER BY timeframe
            """
        ).fetchall()
        quarantine_cnt = int(db.execute("SELECT count(*) FROM data_quarantine").fetchone()[0])
        recon_rows = db.execute("SELECT status, count(*) FROM data_reconciliation_log GROUP BY status").fetchall()
        macro_cnt = int(
            db.execute(
                """
                SELECT count(DISTINCT series_id) FROM (
                    SELECT series_id FROM macro_series
                    UNION ALL
                    SELECT series_id FROM macro_observations WHERE quality_disposition != 'QUARANTINED'
                )
                """
            ).fetchone()[0]
        )
        fii_cash_daily_cnt = int(
            db.execute(
                """
                SELECT count(DISTINCT session_date) FROM fii_dii_cash_flows
                WHERE frequency = 'daily' AND quality_disposition NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
                  AND net_cr IS NOT NULL AND available_at IS NOT NULL AND available_at != ''
                  AND release_evidence != 'unverified_release_time'
                """
            ).fetchone()[0]
        )
        fii_legacy_cash_cnt = int(
            db.execute(
                """
                SELECT count(DISTINCT date) FROM fii_dii_flows
                WHERE coalesce(source, '') NOT IN ('', 'nse_fao_participant_oi')
                  AND fii_net_cr IS NOT NULL AND available_at IS NOT NULL AND available_at != ''
                """
            ).fetchone()[0]
        )
        fii_cnt = fii_cash_daily_cnt + fii_legacy_cash_cnt
        fii_monthly_cnt = int(
            db.execute("SELECT count(DISTINCT session_date) FROM fii_dii_cash_flows WHERE frequency = 'monthly'").fetchone()[0]
        )
        part_oi_cnt = int(
            db.execute("SELECT count(DISTINCT session_date) FROM fno_participant_positions").fetchone()[0]
        )
        fno_cnt = int(db.execute("SELECT count(*) FROM fno_bhav_oi").fetchone()[0])
        deliv_cnt = int(db.execute("SELECT count(*) FROM delivery_daily").fetchone()[0])
        idx_val_cnt = int(db.execute("SELECT count(*) FROM index_valuations").fetchone()[0])
        cals = db.execute(
            "SELECT calendar_id, coverage_start, coverage_end, verification_status, length(sessions_json) FROM calendar_registry ORDER BY coverage_start"
        ).fetchall()
    return {
        "market_root": str(mroot),
        "disk_used_mb": round(total_bytes / (1024 * 1024), 2),
        "disk_free_gb": round(disk_usage.free / (1024**3), 2),
        "instrument_master_count": master_cnt,
        "segments": {r[0]: int(r[1]) for r in seg_counts},
        "timeframes": [
            {
                "timeframe": r[0],
                "instruments": int(r[1]),
                "bars": int(r[2] or 0),
                "start_date": r[3],
                "end_date": r[4],
            }
            for r in tf_stats
        ],
        "quarantined_anomalies": quarantine_cnt,
        "reconciliation_summary": {r[0]: int(r[1]) for r in recon_rows},
        "auxiliary_counts": {
            "macro_series": macro_cnt,
            "fii_dii_days": fii_cnt,
            "fii_dii_cash_days": fii_cnt,
            "fii_dii_monthly_months": fii_monthly_cnt,
            "participant_oi_days": part_oi_cnt,
            "fno_bhav_rows": fno_cnt,
            "delivery_rows": deliv_cnt,
            "index_valuation_rows": idx_val_cnt,
        },
        "calendars_registered": [
            {"calendar_id": c[0], "start": c[1], "end": c[2], "status": c[3]}
            for c in cals
        ],
    }


def get_market_coverage_matrix(
    *,
    timeframe: str = "1d",
    universe_id: str | None = None,
    sector: str | None = None,
    filter_issue: str | None = None,
    limit: int = 300,
    root: Path | None = None,
) -> dict[str, Any]:
    """Return instrument x year coverage matrix plus anomaly/stale/incomplete flags for Data Control Centre."""
    with connect(root) as db:
        cat_rows = db.execute(
            """
            SELECT c.instrument_id, c.symbol, c.segment, c.year, c.row_count, c.start_date, c.end_date, c.adjustment,
                   m.sector, m.industry, m.market_cap_bucket, m.listing_date
            FROM market_bars_catalog c
            LEFT JOIN instrument_master m ON c.instrument_id = m.internal_id
            WHERE c.timeframe = ?
            ORDER BY c.symbol, c.year
            """,
            [timeframe],
        ).fetchall()
        mem_syms: set[str] | None = None
        if universe_id:
            mem_syms = {
                str(r[0])
                for r in db.execute(
                    "SELECT DISTINCT symbol FROM membership_intervals WHERE universe_id=? AND is_member=TRUE",
                    [universe_id],
                ).fetchall()
            }
        q_syms = {
            str(r[0])
            for r in db.execute("SELECT DISTINCT symbol FROM data_quarantine").fetchall()
        }
        ca_syms = {
            str(r[0])
            for r in db.execute("SELECT DISTINCT symbol FROM corporate_actions").fetchall()
        }

    years_set: set[int] = set()
    by_inst: dict[str, dict[str, Any]] = {}
    today_d = date.today()
    for iid, sym, seg, yr, rcnt, sd, ed, adj, sec, ind, mcap, ldate in cat_rows:
        sym_s = str(sym)
        if mem_syms is not None and sym_s not in mem_syms:
            continue
        if sector and str(sec or "").lower() != sector.lower():
            continue
        yr_i = int(yr)
        years_set.add(yr_i)
        entry = by_inst.setdefault(
            str(iid),
            {
                "instrument_id": str(iid),
                "symbol": sym_s,
                "segment": str(seg),
                "sector": str(sec or ""),
                "industry": str(ind or ""),
                "market_cap_bucket": str(mcap or ""),
                "listing_date": ldate,
                "adjustment": str(adj),
                "start_date": str(sd),
                "end_date": str(ed),
                "total_bars": 0,
                "years": {},
                "has_quarantine": sym_s in q_syms,
                "has_verified_ca": sym_s in ca_syms,
            },
        )
        entry["years"][str(yr_i)] = int(rcnt)
        entry["total_bars"] += int(rcnt)
        entry["start_date"] = min(entry["start_date"], str(sd))
        entry["end_date"] = max(entry["end_date"], str(ed))

    years = sorted(years_set)
    rows: list[dict[str, Any]] = []
    for entry in by_inst.values():
        end_d = date.fromisoformat(entry["end_date"][:10])
        stale = (today_d - end_d).days > 14
        exp_start = max("2016-01-01", str(entry["listing_date"] or "2016-01-01"))
        incomplete = entry["start_date"] > exp_start[:4] + "-02-01" and entry["segment"] == "NSE_EQ" and int(entry["total_bars"]) < 240
        has_gap = len(entry["years"]) < len(years) and entry["listing_date"] and entry["listing_date"] < "2016-01-01"
        flags = []
        if has_gap:
            flags.append("missing_data")
        if stale:
            flags.append("stale_data")
        if not entry["has_verified_ca"] and entry["segment"] == "NSE_EQ":
            flags.append("unverified_actions")
        if incomplete:
            flags.append("incomplete_history")
        if entry["has_quarantine"]:
            flags.append("quarantined_dups")
        entry["flags"] = flags
        if filter_issue and filter_issue not in flags:
            continue
        flat = {
            "symbol": entry["symbol"],
            "segment": entry["segment"],
            "sector": entry["sector"],
            "total_bars": entry["total_bars"],
            "range": f"{entry['start_date']}..{entry['end_date']}",
            **{f"Y{y}": entry["years"].get(str(y), 0) for y in years},
            "flags": ",".join(flags) or "ok",
        }
        rows.append(flat)

    rows.sort(key=lambda r: r["symbol"])
    return {
        "timeframe": timeframe,
        "years": years,
        "total_instruments": len(rows),
        "rows": rows[:limit],
    }
