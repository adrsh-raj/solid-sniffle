"""Indian market taxonomy, economic linkage graph, instrument registry, scope resolution, and data capability matrix."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .pit import resolve_membership_as_of
from .store import connect

DEFAULT_TAXONOMY: list[dict[str, Any]] = [
    {"sector": "Banks", "industries": ["Private Sector Bank", "Public Sector Bank", "Small Finance Bank"]},
    {"sector": "NBFC/Financials", "industries": ["NBFC", "Housing Finance", "Asset Management", "Insurance", "Exchange & Brokers"]},
    {"sector": "IT", "industries": ["IT Services", "Software Products", "BPO & Engineering R&D"]},
    {"sector": "Pharma", "industries": ["Pharmaceuticals", "Biotechnology", "Healthcare & Diagnostics"]},
    {"sector": "Auto", "industries": ["Passenger Vehicles", "Commercial Vehicles", "Two & Three Wheelers", "Tractors"]},
    {"sector": "Auto Ancillary", "industries": ["Tyres & Rubber", "Auto Components", "Batteries"]},
    {"sector": "FMCG", "industries": ["Personal Care", "Food & Beverages", "Tobacco & Staples"]},
    {"sector": "Metals", "industries": ["Ferrous Metals", "Non-Ferrous Metals", "Mining"]},
    {"sector": "Oil & Gas", "industries": ["Oil Exploration", "Refining & Marketing", "Gas Transmission & Distribution"]},
    {"sector": "Power", "industries": ["Power Generation", "Power Transmission", "Renewables"]},
    {"sector": "Capital Goods", "industries": ["Heavy Electricals", "Industrial Machinery", "Defence & Aerospace"]},
    {"sector": "Infra", "industries": ["EPC & Construction", "Ports & Airports", "Roads & Highways"]},
    {"sector": "Realty", "industries": ["Residential Real Estate", "Commercial REIT & Development"]},
    {"sector": "Cement", "industries": ["Cement & Building Materials"]},
    {"sector": "Chemicals", "industries": ["Specialty Chemicals", "Agrochemicals", "Petrochemicals"]},
    {"sector": "Telecom", "industries": ["Telecom Services", "Telecom Infrastructure"]},
    {"sector": "Consumer Durables", "industries": ["Electrical Appliances", "Jewellery & Watches", "Footwear & Retail"]},
    {"sector": "Media", "industries": ["Broadcasting & Entertainment", "Digital Media"]},
    {"sector": "Aviation/Logistics", "industries": ["Airlines", "Logistics & Freight", "Shipping"]},
]

DEFAULT_LINKAGE_GRAPH: list[dict[str, Any]] = [
    {
        "source": "CRUDE_OIL",
        "target": "Oil & Gas",
        "sign": -1,
        "rationale": "Higher crude compresses OMC marketing margins when retail fuel prices are sticky",
        "effective_from": "2020-01-01",
    },
    {
        "source": "CRUDE_OIL",
        "target": "Aviation/Logistics",
        "sign": -1,
        "rationale": "ATF fuel is the largest operating cost for airlines and freight carriers",
        "effective_from": "2020-01-01",
    },
    {
        "source": "CRUDE_OIL",
        "target": "Chemicals",
        "sign": -1,
        "rationale": "Crude derivatives drive petrochemical, paint, and tyre feedstock costs",
        "effective_from": "2020-01-01",
    },
    {
        "source": "CRUDE_OIL",
        "target": "Auto Ancillary",
        "sign": -1,
        "rationale": "Synthetic rubber and crude-linked inputs affect tyre margins",
        "effective_from": "2020-01-01",
    },
    {
        "source": "METALS_INDEX",
        "target": "Capital Goods",
        "sign": -1,
        "rationale": "Steel and copper input inflation pressures fixed-price industrial contracts",
        "effective_from": "2020-01-01",
    },
    {
        "source": "METALS_INDEX",
        "target": "Auto",
        "sign": -1,
        "rationale": "Flat steel and aluminium costs compress OEM vehicle gross margins",
        "effective_from": "2020-01-01",
    },
    {
        "source": "USDINR",
        "target": "IT",
        "sign": 1,
        "rationale": "INR depreciation boosts USD-denominated export realizations for IT services",
        "effective_from": "2020-01-01",
    },
    {
        "source": "USDINR",
        "target": "Pharma",
        "sign": 1,
        "rationale": "US generics exporters benefit from weaker INR on net foreign receipts",
        "effective_from": "2020-01-01",
    },
    {
        "source": "IN10Y_YIELD",
        "target": "Banks",
        "sign": -1,
        "rationale": "Sharp sovereign yield spikes create MTM treasury losses and funding pressure",
        "effective_from": "2020-01-01",
    },
    {
        "source": "IN10Y_YIELD",
        "target": "NBFC/Financials",
        "sign": -1,
        "rationale": "Wholesale-funded NBFCs face higher borrowing spreads when yields rise",
        "effective_from": "2020-01-01",
    },
    {
        "source": "IN10Y_YIELD",
        "target": "Realty",
        "sign": -1,
        "rationale": "Higher mortgage and developer borrowing rates dampen housing demand",
        "effective_from": "2020-01-01",
    },
]

OPTIONAL_CAPABILITY_KEYS: dict[str, list[str]] = {
    "fundamentals": ["roe", "debt_equity", "eps", "available_at"],
    "results_calendar": ["symbol", "announcement_ts", "eps_actual", "eps_consensus"],
    "fii_dii": ["session_date", "venue_scope", "investor_category", "gross_buy_cr", "gross_sell_cr", "net_cr", "available_at"],
    "fno_participant_oi": ["session_date", "participant", "instrument_category", "long_contracts", "short_contracts", "net_contracts", "available_at"],
    "india_vix": ["timestamp", "close"],
    "macro": ["USDINR", "BRENT", "US10Y", "DXY", "GOLD"],
    "index_valuations": ["index_name", "session_date", "pe", "pb", "div_yield"],
    "fno_chain": ["symbol", "expiry", "lot_size", "oi", "spot_close"],
    "constituent_history": ["universe_id", "instrument_id", "effective_from", "available_at"],
    "corporate_actions": ["instrument_id", "ex_date", "shares_per_old", "cash_per_old", "available_at"],
}


def get_taxonomy(root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        row = db.execute("SELECT payload_json FROM reference_configs WHERE key='taxonomy'").fetchone()
    return json.loads(row[0]) if row else [dict(item) for item in DEFAULT_TAXONOMY]


def save_taxonomy(sectors: list[dict[str, Any]], root: Path | None = None) -> list[dict[str, Any]]:
    if not sectors:
        raise ValueError("Taxonomy cannot be empty")
    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for entry in sectors:
        name = str(entry.get("sector", "")).strip()
        if not name or name in seen:
            raise ValueError(f"Invalid or duplicate sector name: {name!r}")
        seen.add(name)
        industries = [str(i).strip() for i in entry.get("industries", []) if str(i).strip()]
        cleaned.append({"sector": name, "industries": industries})
    now = datetime.now(UTC).isoformat()
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES ('taxonomy', ?, ?)",
            [json.dumps(cleaned), now],
        )
    return cleaned


def get_linkage_graph(root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        row = db.execute("SELECT payload_json FROM reference_configs WHERE key='linkage_graph'").fetchone()
    return json.loads(row[0]) if row else [dict(item) for item in DEFAULT_LINKAGE_GRAPH]


def save_linkage_graph(edges: list[dict[str, Any]], root: Path | None = None) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for edge in edges:
        src = str(edge.get("source", "")).strip()
        tgt = str(edge.get("target", "")).strip()
        sign = int(edge.get("sign", 1))
        rationale = str(edge.get("rationale", "")).strip()
        eff = str(edge.get("effective_from", "2020-01-01")).strip()
        if not src or not tgt or sign not in (-1, 1) or not rationale:
            raise ValueError(f"Invalid linkage edge: {edge!r}")
        cleaned.append({
            "source": src,
            "target": tgt,
            "sign": sign,
            "rationale": rationale,
            "effective_from": eff,
        })
    now = datetime.now(UTC).isoformat()
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES ('linkage_graph', ?, ?)",
            [json.dumps(cleaned), now],
        )
    return cleaned


def register_instruments(instruments: list[dict[str, Any]], root: Path | None = None) -> int:
    if not instruments:
        return 0
    with connect(root) as db:
        db.execute("BEGIN TRANSACTION")
        try:
            for item in instruments:
                iid = str(item["instrument_id"])
                db.execute(
                    "INSERT OR REPLACE INTO instruments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        iid,
                        str(item.get("exchange", "NSE")),
                        str(item.get("segment", "NSE_EQ")),
                        item.get("isin"),
                        str(item["symbol"]),
                        str(item.get("sector", "")),
                        str(item.get("industry", "")),
                        int(item.get("lot_size", 1)),
                        float(item.get("multiplier", 1.0)),
                        str(item.get("currency", "INR")),
                        json.dumps(item, default=str),
                    ],
                )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(instruments)


def list_instruments(root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute("SELECT meta FROM instruments ORDER BY symbol, instrument_id").fetchall()
    return [json.loads(r[0]) for r in rows]


def register_membership_intervals(intervals: list[dict[str, Any]], root: Path | None = None) -> int:
    if not intervals:
        return 0
    with connect(root) as db:
        db.execute("BEGIN TRANSACTION")
        try:
            for iv in intervals:
                db.execute(
                    "INSERT OR REPLACE INTO membership_intervals VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        str(iv["universe_id"]),
                        str(iv["instrument_id"]),
                        str(iv["symbol"]),
                        str(iv["effective_from"])[:10],
                        str(iv["effective_to"])[:10] if iv.get("effective_to") else None,
                        str(iv["available_at"]),
                        str(iv.get("source", "declared")),
                        bool(iv.get("is_member", True)),
                    ],
                )
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return len(intervals)


def resolve_scope(
    *,
    scope_type: str,
    as_of: datetime | str,
    symbols: list[str] | None = None,
    sectors: list[str] | None = None,
    industries: list[str] | None = None,
    universe_id: str | None = None,
    group_members: list[str] | None = None,
    tradeable_only: bool = True,
    root: Path | None = None,
) -> dict[str, Any]:
    """Resolve instruments for a requested research scope at a specific historical decision time."""
    with connect(root) as db:
        inst_rows = [json.loads(r[0]) for r in db.execute("SELECT meta FROM instruments").fetchall()]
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

    by_id = {str(i["instrument_id"]): i for i in inst_rows}
    by_sym = {str(i["symbol"]): i for i in inst_rows}
    warnings: list[str] = []

    def is_tradeable(inst: dict[str, Any]) -> bool:
        return inst.get("segment") != "NSE_INDEX"

    resolved: list[dict[str, Any]] = []
    if scope_type == "SINGLE":
        targets = symbols or []
        for s in targets:
            inst = by_id.get(s) or by_sym.get(s) or {"instrument_id": s, "symbol": s, "segment": "NSE_EQ"}
            if tradeable_only and not is_tradeable(inst):
                warnings.append(f"Skipped non-tradeable index {s}; select a proxy/constituent basket.")
                continue
            resolved.append(inst)
    elif scope_type == "CUSTOM_BASKET":
        for s in (symbols or []):
            inst = by_id.get(s) or by_sym.get(s) or {"instrument_id": s, "symbol": s, "segment": "NSE_EQ"}
            if tradeable_only and not is_tradeable(inst):
                continue
            resolved.append(inst)
    elif scope_type == "INDUSTRY":
        wanted = set(industries or [])
        resolved = [i for i in inst_rows if i.get("industry") in wanted and (not tradeable_only or is_tradeable(i))]
    elif scope_type == "SECTOR":
        wanted = set(sectors or [])
        resolved = [i for i in inst_rows if i.get("sector") in wanted and (not tradeable_only or is_tradeable(i))]
    elif scope_type == "BUSINESS_GROUP":
        wanted = set(group_members or symbols or [])
        for s in wanted:
            inst = by_id.get(s) or by_sym.get(s) or {"instrument_id": s, "symbol": s, "segment": "NSE_EQ"}
            if not tradeable_only or is_tradeable(inst):
                resolved.append(inst)
    elif scope_type == "INDEX_UNIVERSE":
        pit = resolve_membership_as_of(
            iv_rows,
            as_of,
            universe_id=universe_id or "NIFTY200",
            current_snapshot_fallback=[i["instrument_id"] for i in inst_rows if is_tradeable(i)] if not iv_rows else None,
        )
        if pit["survivorship_warning"]:
            warnings.append(pit["survivorship_warning"])
        for m in pit["members"]:
            inst = by_id.get(m["instrument_id"]) or by_sym.get(m["symbol"]) or {
                "instrument_id": m["instrument_id"],
                "symbol": m["symbol"],
                "segment": "NSE_EQ",
            }
            if not tradeable_only or is_tradeable(inst):
                resolved.append(inst)
    elif scope_type == "CROSS_ASSET":
        for inst in inst_rows:
            if (not symbols or inst["symbol"] in symbols or inst["instrument_id"] in symbols) and (
                not tradeable_only or is_tradeable(inst)
            ):
                resolved.append(inst)
    else:
        raise ValueError(f"Unknown scope_type: {scope_type}")

    # Deduplicate deterministically
    deduped = list({str(r["instrument_id"]): r for r in resolved}.values())
    deduped.sort(key=lambda r: (str(r.get("symbol", "")), str(r["instrument_id"])))
    return {
        "scope_type": scope_type,
        "as_of": str(as_of),
        "instruments": deduped,
        "warnings": warnings,
    }


def compute_capability_matrix(
    dataset_meta: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
) -> list[dict[str, Any]]:
    """Return explicit AVAILABLE vs NEEDS DATA statuses across optional institutional datasets."""
    with connect(root) as db:
        has_membership = db.execute("SELECT count(*) FROM membership_intervals").fetchone()[0] > 0
        has_actions_table = db.execute("SELECT count(*) FROM corporate_actions").fetchone()[0] > 0
        daily_cash_rows = db.execute(
            """
            SELECT count(*), min(session_date), max(session_date)
            FROM fii_dii_cash_flows
            WHERE frequency = 'daily'
              AND quality_disposition NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
              AND net_cr IS NOT NULL
              AND available_at IS NOT NULL AND available_at != ''
              AND release_evidence != 'unverified_release_time'
            """
        ).fetchone()
        legacy_cash_rows = db.execute(
            """
            SELECT count(*), min(date), max(date)
            FROM fii_dii_flows
            WHERE coalesce(source, '') NOT IN ('', 'nse_fao_participant_oi')
              AND fii_net_cr IS NOT NULL
              AND available_at IS NOT NULL AND available_at != ''
            """
        ).fetchone()
        part_oi_stats = db.execute(
            "SELECT count(DISTINCT session_date), min(session_date), max(session_date) FROM fno_participant_positions"
        ).fetchone()
        val_stats = db.execute(
            "SELECT count(*), min(session_date), max(session_date) FROM index_valuations"
        ).fetchone()
        custom_avail_row = db.execute(
            "SELECT payload_json FROM reference_configs WHERE key='optional_datasets'"
        ).fetchone()
        cap_rows = db.execute(
            "SELECT dataset_key, status, provenance_json, available_at, coverage_start, coverage_end, verification_status FROM dataset_capabilities"
        ).fetchall()
    custom_avail = json.loads(custom_avail_row[0]) if custom_avail_row else {}
    cap_table = {
        r[0]: {
            "status": r[1],
            "provenance": json.loads(r[2]) if r[2] else {},
            "available_at": r[3],
            "coverage_start": r[4],
            "coverage_end": r[5],
            "verification_status": r[6],
        }
        for r in cap_rows
    }

    has_dataset_actions = bool(dataset_meta and dataset_meta.get("has_actions"))
    has_oi = bool(dataset_meta and dataset_meta.get("has_oi"))
    has_delivery = bool(dataset_meta and dataset_meta.get("has_delivery_pct"))
    has_daily_cash = bool((daily_cash_rows and int(daily_cash_rows[0] or 0) > 0) or (legacy_cash_rows and int(legacy_cash_rows[0] or 0) > 0))
    has_part_oi = bool(part_oi_stats and int(part_oi_stats[0] or 0) > 0)
    has_index_vals = bool(val_stats and int(val_stats[0] or 0) > 0)

    matrix: list[dict[str, Any]] = []
    for key, required_fields in OPTIONAL_CAPABILITY_KEYS.items():
        reg_entry = cap_table.get(key, {})
        detail = custom_avail.get(key)
        detail_avail = bool(detail.get("available", True)) if isinstance(detail, dict) else bool(detail)
        reg_status = str(reg_entry.get("status") or "")

        if key == "constituent_history":
            avail = has_membership or detail_avail
        elif key == "corporate_actions":
            avail = has_actions_table or has_dataset_actions or detail_avail
        elif key == "fii_dii":
            avail = has_daily_cash
        elif key == "fno_participant_oi":
            avail = has_part_oi
        elif key == "index_valuations":
            avail = has_index_vals
        elif key == "fno_chain":
            avail = has_oi and (detail_avail if detail is not None else False) and reg_status != "NEEDS DATA"
        else:
            avail = detail_avail and reg_status != "NEEDS DATA"

        prov = reg_entry.get("provenance") or (detail if isinstance(detail, dict) else {})
        if avail:
            extra_msg = ""
            if isinstance(detail, dict):
                src = detail.get("source")
                pit_flag = detail.get("pit_filing_timestamp_verified")
                note = detail.get("note")
                parts = [p for p in (f"source={src}" if src else None, note) if p]
                if pit_flag is False:
                    parts.append("pit_filing_timestamp_verified=False")
                if parts:
                    extra_msg = " (" + "; ".join(parts) + ")"
            verif = reg_entry.get("verification_status") or (
                "UNVERIFIED_PIT"
                if isinstance(detail, dict) and detail.get("pit_filing_timestamp_verified") is False
                else "VERIFIED"
            )
            cov_s = reg_entry.get("coverage_start") or (detail.get("start") if isinstance(detail, dict) else None)
            cov_e = reg_entry.get("coverage_end") or (detail.get("end") if isinstance(detail, dict) else None)
            if key == "fno_participant_oi" and part_oi_stats and not cov_s:
                cov_s, cov_e = str(part_oi_stats[1]), str(part_oi_stats[2])
            if key == "index_valuations" and val_stats and not cov_s:
                cov_s, cov_e = str(val_stats[1]), str(val_stats[2])
                verif = reg_entry.get("verification_status") or "REFERENCE_ONLY"
            matrix.append({
                "dataset_key": key,
                "status": "AVAILABLE",
                "missing_fields": [],
                "missing_dates": [],
                "verification_status": verif,
                "provenance": prov,
                "available_at": reg_entry.get("available_at") or (detail.get("ingested_at") if isinstance(detail, dict) else None),
                "coverage_start": cov_s,
                "coverage_end": cov_e,
                "message": f"{key} loaded and ready.{extra_msg}",
            })
        else:
            extra = ""
            if key == "fno_chain" and not has_oi:
                extra = " (open interest / futures chain not present)"
            elif key == "fii_dii" and isinstance(prov, dict) and prov.get("note"):
                extra = f" ({prov['note']})"
            elif key == "corporate_actions" and not has_delivery:
                extra = " (upload raw OHLC with share_multiplier & dividend or corporate_actions table)"
            matrix.append({
                "dataset_key": key,
                "status": "NEEDS DATA",
                "missing_fields": required_fields,
                "missing_dates": ["all"],
                "verification_status": "UNVERIFIED",
                "provenance": prov,
                "available_at": None,
                "coverage_start": None,
                "coverage_end": None,
                "message": f"NEEDS DATA: {key}{extra}",
            })
    return matrix
