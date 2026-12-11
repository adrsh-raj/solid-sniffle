"""Typed FII/DII cash flows, participant derivatives positions, and P0.1 safe migration."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import duckdb
import httpx

from .store import connect, digest_bytes, get_root, record_data_revision

IST = ZoneInfo("Asia/Kolkata")

_PARTICIPANT_CATEGORY_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("FUTURE_INDEX", "Future Index Long", "Future Index Short"),
    ("FUTURE_STOCK", "Future Stock Long", "Future Stock Short"),
    ("OPTION_INDEX_CALL", "Option Index Call Long", "Option Index Call Short"),
    ("OPTION_INDEX_PUT", "Option Index Put Long", "Option Index Put Short"),
    ("OPTION_STOCK_CALL", "Option Stock Call Long", "Option Stock Call Short"),
    ("OPTION_STOCK_PUT", "Option Stock Put Long", "Option Stock Put Short"),
    ("TOTAL_CONTRACTS", "Total Long Contracts", "Total Short Contracts"),
)


def _market_raw_nse_dir(root: Path | None = None) -> Path:
    resolved = Path(root) if root is not None else get_root()
    default_ws = Path("private-data/workstation").resolve()
    base = Path("private-data/market") if resolved.resolve() == default_ws else resolved / "market"
    return base / "raw" / "nse"


def _parse_optional_finite_float(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", "")
    if not s or s.upper() in ("-", "NA", "N/A", "NULL", "NONE", "NAN"):
        return None
    val = float(s)
    if not (val == val and abs(val) != float("inf")):
        raise ValueError(f"Non-finite numeric value: {raw!r}")
    return val


def parse_nse_fao_participant_oi(
    raw_bytes: bytes,
    session_date: str,
    *,
    available_at: str | None = None,
    fetched_at: str | None = None,
    published_at: str | None = None,
    source: str = "nse_fao_participant_oi",
    vintage_id: str | None = None,
) -> list[dict[str, Any]]:
    """Parse NSE fao_participant_oi CSV strictly into typed contract positions (nulls preserved, missing FII/DII rejected)."""
    raw_sha = digest_bytes(raw_bytes)
    now_iso = fetched_at or datetime.now(UTC).isoformat()
    first_seen = now_iso
    eff_avail = available_at or published_at or first_seen
    eff_vintage = vintage_id or raw_sha[:16]

    text = raw_bytes.decode("utf-8-sig", errors="replace")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        raise ValueError(f"fao_participant_oi report for {session_date} has insufficient rows")

    hdr_idx = next((idx for idx, ln in enumerate(lines) if "Client Type" in ln), None)
    if hdr_idx is None:
        raise ValueError(f"fao_participant_oi report for {session_date} missing required 'Client Type' column")

    reader = csv.DictReader(io.StringIO("\n".join(lines[hdr_idx:])))
    if not reader.fieldnames:
        raise ValueError(f"fao_participant_oi report for {session_date} has empty header")
    cols = {c.strip() for c in reader.fieldnames if c}

    # Validate required columns and paired long/short columns
    if "Future Index Long" not in cols or "Future Index Short" not in cols:
        raise ValueError(
            f"fao_participant_oi report for {session_date} missing required Future Index Long/Short columns"
        )
    has_stk_l = "Future Stock Long" in cols
    has_stk_s = "Future Stock Short" in cols
    if has_stk_l != has_stk_s:
        raise ValueError(f"fao_participant_oi report for {session_date} missing paired Future Stock Long/Short column")

    active_pairs = [
        (cat, l_col, s_col)
        for cat, l_col, s_col in _PARTICIPANT_CATEGORY_PAIRS
        if l_col in cols or s_col in cols
    ]
    for cat, l_col, s_col in active_pairs:
        if l_col not in cols or s_col not in cols:
            raise ValueError(f"fao_participant_oi report for {session_date} missing paired column for {cat}")

    seen_participants: set[str] = set()
    records: list[dict[str, Any]] = []
    for raw_row in reader:
        clean = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k}
        participant = clean.get("Client Type", "").upper()
        if not participant:
            continue
        if participant in seen_participants:
            raise ValueError(f"Duplicate participant {participant} in fao_participant_oi for {session_date}")
        seen_participants.add(participant)

        for cat, l_col, s_col in active_pairs:
            long_val = _parse_optional_finite_float(clean.get(l_col))
            short_val = _parse_optional_finite_float(clean.get(s_col))
            net_val = (long_val - short_val) if (long_val is not None and short_val is not None) else None
            records.append({
                "session_date": session_date[:10],
                "participant": participant,
                "instrument_category": cat,
                "metric_kind": "OI_OUTSTANDING",
                "long_contracts": long_val,
                "short_contracts": short_val,
                "net_contracts": net_val,
                "unit": "contracts",
                "vintage_id": eff_vintage,
                "source": source,
                "published_at": published_at,
                "first_seen_at": first_seen,
                "fetched_at": now_iso,
                "available_at": eff_avail,
                "raw_sha256": raw_sha,
            })

    if "FII" not in seen_participants or "DII" not in seen_participants:
        missing_parts = [p for p in ("FII", "DII") if p not in seen_participants]
        raise ValueError(
            f"fao_participant_oi report for {session_date} missing required participant row(s): {', '.join(missing_parts)}"
        )
    return records


def upsert_participant_positions(
    records: list[dict[str, Any]],
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> int:
    if not records:
        return 0

    def _write(conn: duckdb.DuckDBPyConnection) -> int:
        for r in records:
            conn.execute(
                """
                INSERT OR REPLACE INTO fno_participant_positions
                (session_date, participant, instrument_category, metric_kind, long_contracts, short_contracts,
                 net_contracts, unit, vintage_id, source, published_at, first_seen_at, fetched_at, available_at, raw_sha256)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    str(r["session_date"])[:10],
                    str(r["participant"]).upper(),
                    str(r["instrument_category"]).upper(),
                    str(r.get("metric_kind") or "OI_OUTSTANDING").upper(),
                    r.get("long_contracts"),
                    r.get("short_contracts"),
                    r.get("net_contracts"),
                    str(r.get("unit") or "contracts"),
                    str(r.get("vintage_id") or "default"),
                    str(r["source"]),
                    r.get("published_at"),
                    r.get("first_seen_at"),
                    r.get("fetched_at"),
                    r.get("available_at"),
                    r.get("raw_sha256"),
                ],
            )
        return len(records)

    if db is not None:
        return _write(db)
    with connect(root) as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            cnt = _write(conn)
            conn.execute("COMMIT")
            return cnt
        except Exception:
            conn.execute("ROLLBACK")
            raise


def ingest_fii_dii_cash_report(
    rows: list[dict[str, Any]],
    *,
    require_both_fii_dii: bool = False,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate and store typed FII/DII/FPI cash-market activity in INR crore."""
    if not rows:
        raise ValueError("Cash report cannot be empty")
    now_iso = datetime.now(UTC).isoformat()
    seen_keys: set[tuple[str, str, str, str]] = set()
    cats_by_date_venue: dict[tuple[str, str], set[str]] = {}
    cleaned: list[dict[str, Any]] = []

    for row in rows:
        dt_raw = row.get("session_date") or row.get("date")
        if not dt_raw:
            raise ValueError("Cash report row missing required session_date")
        s_date = date.fromisoformat(str(dt_raw)[:10]).isoformat()
        venue = str(row.get("venue_scope") or "").strip().upper()
        if not venue:
            raise ValueError(f"Cash report row on {s_date} missing venue_scope")
        cat = str(row.get("investor_category") or row.get("category") or "").strip().upper()
        if cat not in ("FII", "DII", "FPI"):
            raise ValueError(f"Unsupported cash investor_category {cat!r} on {s_date}")
        freq = str(row.get("frequency") or "daily").strip().lower()
        source = str(row.get("source") or "").strip()
        if not source:
            raise ValueError(f"Cash report row on {s_date} missing source")

        dup_key = (s_date, venue, cat, freq)
        if dup_key in seen_keys:
            raise ValueError(f"Duplicate cash observation in report: {dup_key}")
        seen_keys.add(dup_key)
        cats_by_date_venue.setdefault((s_date, venue), set()).add(cat)

        gross_buy = _parse_optional_finite_float(row.get("gross_buy_cr"))
        gross_sell = _parse_optional_finite_float(row.get("gross_sell_cr"))
        net_val = _parse_optional_finite_float(row.get("net_cr"))
        if gross_buy is not None and gross_buy < 0:
            raise ValueError(f"Negative gross_buy_cr on {s_date}: {gross_buy}")
        if gross_sell is not None and gross_sell < 0:
            raise ValueError(f"Negative gross_sell_cr on {s_date}: {gross_sell}")
        if gross_buy is not None and gross_sell is not None:
            computed_net = round(gross_buy - gross_sell, 6)
            if net_val is None:
                net_val = computed_net
            elif abs(computed_net - net_val) > 0.1:
                raise ValueError(
                    f"Cash buy-sell reconciliation mismatch on {s_date} ({cat}, {venue}): "
                    f"{gross_buy} - {gross_sell} = {computed_net} != {net_val}"
                )

        currency = str(row.get("currency") or "INR").upper()
        scale = str(row.get("scale") or "crore").lower()
        if currency != "INR" or scale != "crore":
            raise ValueError(f"Cash flow unit mismatch on {s_date}: currency={currency}, scale={scale}")

        prov_status = str(row.get("provisional_status") or ("provisional" if "NSE" in venue else "unknown")).lower()
        rel_ev = str(row.get("release_evidence") or ("unverified_release_time" if not row.get("published_at") and not row.get("available_at") else "documented_release")).strip()
        raw_sha = str(row.get("raw_sha256") or hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest())
        fetched = str(row.get("fetched_at") or now_iso)
        first_seen = str(row.get("first_seen_at") or fetched)
        published = row.get("published_at")
        avail = row.get("available_at") or published
        vintage = str(row.get("vintage_id") or raw_sha[:16])
        disp = str(row.get("quality_disposition") or ("REFERENCE_ONLY" if freq == "monthly" or rel_ev == "unverified_release_time" else "VALID")).upper()

        cleaned.append({
            "session_date": s_date,
            "venue_scope": venue,
            "investor_category": cat,
            "gross_buy_cr": gross_buy,
            "gross_sell_cr": gross_sell,
            "net_cr": net_val,
            "currency": currency,
            "scale": scale,
            "frequency": freq,
            "provisional_status": prov_status,
            "source": source,
            "release_evidence": rel_ev,
            "published_at": published,
            "first_seen_at": first_seen,
            "fetched_at": fetched,
            "available_at": avail,
            "raw_sha256": raw_sha,
            "vintage_id": vintage,
            "quality_disposition": disp,
        })

    if require_both_fii_dii:
        for (s_date, venue), cats in cats_by_date_venue.items():
            if venue != "NSDL_FPI" and ({"FII", "DII"} - cats):
                raise ValueError(f"Cash report on {s_date} ({venue}) missing required FII/DII category")

    def _write(conn: duckdb.DuckDBPyConnection) -> int:
        for r in cleaned:
            conn.execute(
                """
                INSERT OR REPLACE INTO fii_dii_cash_flows
                (session_date, venue_scope, investor_category, gross_buy_cr, gross_sell_cr, net_cr,
                 currency, scale, frequency, provisional_status, source, release_evidence,
                 published_at, first_seen_at, fetched_at, available_at, raw_sha256, vintage_id, quality_disposition)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    r["session_date"], r["venue_scope"], r["investor_category"],
                    r["gross_buy_cr"], r["gross_sell_cr"], r["net_cr"],
                    r["currency"], r["scale"], r["frequency"], r["provisional_status"],
                    r["source"], r["release_evidence"], r["published_at"],
                    r["first_seen_at"], r["fetched_at"], r["available_at"],
                    r["raw_sha256"], r["vintage_id"], r["quality_disposition"],
                ],
            )
        return len(cleaned)

    if db is not None:
        saved = _write(db)
    else:
        with connect(root) as conn:
            conn.execute("BEGIN TRANSACTION")
            try:
                saved = _write(conn)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        rebuild_auxiliary_capabilities(root=root)
        record_data_revision("fii_dii_cash", "ingest", {"rows": saved}, root=root)
    return {"rows_saved": saved, "dates": sorted({r["session_date"] for r in cleaned})}


def parse_fii_dii_cash_csv(
    raw_bytes: bytes,
    *,
    venue_scope: str,
    source: str,
    frequency: str = "daily",
    provisional_status: str = "provisional",
    release_evidence: str = "exchange_official_report",
    published_at: str | None = None,
    available_at: str | None = None,
    require_both_fii_dii: bool = True,
) -> list[dict[str, Any]]:
    """Parse a CSV cash-market FII/DII report into normalized rows."""
    raw_sha = digest_bytes(raw_bytes)
    now_iso = datetime.now(UTC).isoformat()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("Empty cash report CSV")
    cols = {c.strip().lower(): c for c in reader.fieldnames if c}

    date_col = next((cols[k] for k in ("session_date", "date", "trade_date") if k in cols), None)
    cat_col = next((cols[k] for k in ("investor_category", "category", "client_type") if k in cols), None)
    buy_col = next((cols[k] for k in ("gross_buy_cr", "buy_value", "buy", "buys") if k in cols), None)
    sell_col = next((cols[k] for k in ("gross_sell_cr", "sell_value", "sell", "sells") if k in cols), None)
    net_col = next((cols[k] for k in ("net_cr", "net_value", "net") if k in cols), None)
    if not date_col or not cat_col or (not net_col and not (buy_col and sell_col)):
        raise ValueError("Cash report CSV missing required date/category/buy-sell-or-net columns")

    out: list[dict[str, Any]] = []
    for raw_r in reader:
        dt_val = (raw_r.get(date_col) or "").strip()
        cat_val = (raw_r.get(cat_col) or "").strip().upper()
        if not dt_val and not cat_val:
            continue
        row_dict: dict[str, Any] = {
            "session_date": dt_val,
            "venue_scope": venue_scope,
            "investor_category": cat_val,
            "gross_buy_cr": raw_r.get(buy_col) if buy_col else None,
            "gross_sell_cr": raw_r.get(sell_col) if sell_col else None,
            "net_cr": raw_r.get(net_col) if net_col else None,
            "frequency": frequency,
            "provisional_status": provisional_status,
            "source": source,
            "release_evidence": release_evidence,
            "published_at": published_at or raw_r.get(cols["published_at"]) if "published_at" in cols else published_at,
            "available_at": available_at or (raw_r.get(cols["available_at"]) if "available_at" in cols else None),
            "fetched_at": now_iso,
            "raw_sha256": raw_sha,
        }
        out.append(row_dict)
    if require_both_fii_dii:
        cats = {r["investor_category"] for r in out}
        if venue_scope != "NSDL_FPI" and ({"FII", "DII"} - cats):
            raise ValueError("Cash report CSV missing required FII/DII category")
    return out


def rebuild_auxiliary_capabilities(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Recompute dataset_capabilities and reference_configs['optional_datasets'] from real table contents."""
    now_iso = datetime.now(UTC).isoformat()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        cur_row = conn.execute("SELECT payload_json FROM reference_configs WHERE key='optional_datasets'").fetchone()
        cur = json.loads(cur_row[0]) if cur_row and cur_row[0] else {}

        # 1. Daily FII/DII Cash flows usable by S18
        daily_cash = conn.execute(
            """
            SELECT session_date, venue_scope, investor_category, provisional_status, source, available_at
            FROM fii_dii_cash_flows
            WHERE frequency = 'daily'
              AND quality_disposition NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
              AND net_cr IS NOT NULL
              AND available_at IS NOT NULL AND available_at != ''
              AND release_evidence != 'unverified_release_time'
            ORDER BY session_date
            """
        ).fetchall()
        legacy_cash = conn.execute(
            """
            SELECT date, source, available_at
            FROM fii_dii_flows
            WHERE coalesce(source, '') != 'nse_fao_participant_oi'
              AND coalesce(source, '') != ''
              AND fii_net_cr IS NOT NULL
              AND available_at IS NOT NULL AND available_at != ''
            ORDER BY date
            """
        ).fetchall()
        monthly_cash_cnt = int(
            conn.execute("SELECT count(DISTINCT session_date) FROM fii_dii_cash_flows WHERE frequency = 'monthly'").fetchone()[0]
        )
        part_oi_rows = conn.execute(
            "SELECT count(DISTINCT session_date), min(session_date), max(session_date) FROM fno_participant_positions"
        ).fetchone()
        part_oi_days = int(part_oi_rows[0] or 0) if part_oi_rows else 0

        daily_dates = sorted({str(r[0])[:10] for r in daily_cash} | {str(r[0])[:10] for r in legacy_cash})
        if daily_dates:
            venues = sorted({str(r[1]) for r in daily_cash} | ({"LEGACY_CASH"} if legacy_cash else set()))
            provs = {str(r[3]) for r in daily_cash}
            ver_status = "PROVISIONAL" if "provisional" in provs and "final" not in provs else "VERIFIED"
            info_fii = {
                "available": True,
                "unit": "INR crore",
                "frequency": "daily",
                "venues": venues,
                "daily_sessions": len(daily_dates),
                "monthly_secondary_months": monthly_cash_cnt,
                "start": daily_dates[0],
                "end": daily_dates[-1],
                "ingested_at": now_iso,
            }
            cur["fii_dii"] = info_fii
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fii_dii', 'AVAILABLE', ?, ?, ?, ?, ?, ?)",
                [json.dumps(info_fii), now_iso, daily_dates[0], daily_dates[-1], ver_status, now_iso],
            )
        else:
            note_parts = ["Daily INR crore FII/DII cash series missing or lacks usable publication evidence."]
            if part_oi_days > 0:
                note_parts.append(f"NSE participant derivatives OI present ({part_oi_days} sessions, unit=contracts) in fno_participant_positions; cannot supply cash S18.")
            if monthly_cash_cnt > 0:
                note_parts.append(f"Secondary monthly cash reference present ({monthly_cash_cnt} months, REFERENCE_ONLY); cannot populate daily S18.")
            info_fii = {
                "available": False,
                "unit": "INR crore",
                "frequency": "daily",
                "daily_sessions": 0,
                "monthly_secondary_months": monthly_cash_cnt,
                "participant_oi_sessions": part_oi_days,
                "note": " ".join(note_parts),
                "updated_at": now_iso,
            }
            cur.pop("fii_dii", None)
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fii_dii', 'NEEDS DATA', ?, NULL, NULL, NULL, 'NEEDS_DATA', ?)",
                [json.dumps(info_fii), now_iso],
            )

        # 2. Participant derivatives OI capability (separate from cash!)
        if part_oi_days > 0:
            info_poi = {
                "available": True,
                "unit": "contracts",
                "frequency": "daily",
                "source": "nse_fao_participant_oi",
                "sessions": part_oi_days,
                "start": str(part_oi_rows[1]),
                "end": str(part_oi_rows[2]),
                "ingested_at": now_iso,
            }
            cur["fno_participant_oi"] = info_poi
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fno_participant_oi', 'AVAILABLE', ?, ?, ?, ?, 'VERIFIED', ?)",
                [json.dumps(info_poi), now_iso, str(part_oi_rows[1]), str(part_oi_rows[2]), now_iso],
            )
        else:
            cur.pop("fno_participant_oi", None)
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fno_participant_oi', 'NEEDS DATA', '{}', NULL, NULL, NULL, 'NEEDS_DATA', ?)",
                [now_iso],
            )

        # 3. F&O BhavCopy OI
        fo_stats = conn.execute(
            "SELECT count(*), min(date), max(date) FROM fno_bhav_oi WHERE oi IS NOT NULL AND oi > 0"
        ).fetchone()
        if fo_stats and int(fo_stats[0] or 0) > 0:
            info_fo = {
                "available": True,
                "source": "NSE UDiFF F&O BhavCopy (futures OI, chg_in_oi, settlement, underlying spot)",
                "start": str(fo_stats[1]),
                "end": str(fo_stats[2]),
                "rows": int(fo_stats[0]),
                "ingested_at": now_iso,
            }
            cur["fno_chain"] = info_fo
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fno_chain', 'AVAILABLE', ?, ?, ?, ?, 'VERIFIED', ?)",
                [json.dumps(info_fo), now_iso, str(fo_stats[1]), str(fo_stats[2]), now_iso],
            )
        else:
            cur.pop("fno_chain", None)
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fno_chain', 'NEEDS DATA', '{}', NULL, NULL, NULL, 'NEEDS_DATA', ?)",
                [now_iso],
            )

        # 4. Index Valuations (sampled reference vs daily official)
        val_stats = conn.execute(
            "SELECT count(*), min(session_date), max(session_date), max(quality_disposition) FROM index_valuations"
        ).fetchone()
        if val_stats and int(val_stats[0] or 0) > 0:
            disp_v = str(val_stats[3] or "REFERENCE_ONLY")
            info_val = {
                "available": disp_v == "VALID",
                "reference_only": disp_v != "VALID",
                "rows": int(val_stats[0]),
                "start": str(val_stats[1]),
                "end": str(val_stats[2]),
                "units": "P/E & P/B (times), DivYield (%)",
                "ingested_at": now_iso,
            }
            cur["index_valuations"] = info_val
            st_lbl = "AVAILABLE" if disp_v == "VALID" else "REFERENCE_ONLY"
            conn.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('index_valuations', ?, ?, NULL, ?, ?, ?, ?)",
                [st_lbl, json.dumps(info_val), str(val_stats[1]), str(val_stats[2]), st_lbl, now_iso],
            )

        conn.execute(
            "INSERT OR REPLACE INTO reference_configs VALUES ('optional_datasets', ?, ?)",
            [json.dumps(cur), now_iso],
        )
        return {
            "fii_dii_daily_sessions": len(daily_dates),
            "fno_participant_oi_sessions": part_oi_days,
            "index_valuation_rows": int(val_stats[0] or 0) if val_stats else 0,
        }

    if db is not None:
        return _run(db)
    with connect(root) as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            res = _run(conn)
            conn.execute("COMMIT")
            return res
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _audit_and_mark_superseded_runs(
    conn: duckdb.DuckDBPyConnection,
    *,
    reason: str,
    affected_strategies: tuple[str, ...] = ("S18",),
    now_iso: str,
) -> dict[str, Any]:
    """Mark historical runs/dossiers/validation reports relying on affected inputs superseded without deleting."""
    affected_run_ids: list[str] = []
    rows = conn.execute("SELECT id, result FROM runs").fetchall()
    for rid, res_json in rows:
        obj = json.loads(res_json)
        cfg = obj.get("config") or {}
        strat = str(cfg.get("strategy") or "")
        if strat in affected_strategies:
            affected_run_ids.append(rid)
            if not obj.get("superseded"):
                obj["superseded"] = True
                obj["superseded_reason"] = reason
                obj["superseded_at"] = now_iso
                prov = obj.setdefault("provenance", {})
                prov["superseded"] = True
                prov["superseded_reason"] = reason
                badges = list(prov.get("badges") or [])
                if "SUPERSEDED" not in badges:
                    badges.append("SUPERSEDED")
                prov["badges"] = badges
                conn.execute("UPDATE runs SET result = ? WHERE id = ?", [json.dumps(obj, allow_nan=False), rid])

    has_summaries = bool(
        conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE lower(table_name) = 'run_summaries'"
        ).fetchone()[0]
    )
    sum_rows = conn.execute("SELECT id, summary_json FROM run_summaries").fetchall() if has_summaries else []
    for rid, s_json in sum_rows:
        s_obj = json.loads(s_json)
        if str(s_obj.get("strategy") or "") in affected_strategies or rid in affected_run_ids:
            if not s_obj.get("superseded"):
                s_obj["superseded"] = True
                s_obj["superseded_reason"] = reason
                s_obj["superseded_at"] = now_iso
                prov = s_obj.setdefault("provenance", {})
                prov["superseded"] = True
                badges = list(prov.get("badges") or [])
                if "SUPERSEDED" not in badges:
                    badges.append("SUPERSEDED")
                prov["badges"] = badges
                conn.execute("UPDATE run_summaries SET summary_json = ? WHERE id = ?", [json.dumps(s_obj, allow_nan=False), rid])

    # Audit validation_reports and dossiers referencing affected strategies or runs
    flagged_reports: list[str] = []
    for rep_id, run_id, strat_id, rep_json in conn.execute(
        "SELECT report_id, run_id, strategy_id, report_json FROM validation_reports"
    ).fetchall():
        if str(strat_id or "") in affected_strategies or (run_id and run_id in affected_run_ids):
            flagged_reports.append(rep_id)
            r_obj = json.loads(rep_json)
            if not r_obj.get("superseded"):
                r_obj["superseded"] = True
                r_obj["superseded_reason"] = reason
                conn.execute("UPDATE validation_reports SET report_json = ? WHERE report_id = ?", [json.dumps(r_obj), rep_id])

    flagged_dossiers: list[str] = []
    for dos_id, strat_id, run_id, p_json in conn.execute(
        "SELECT dossier_id, strategy_id, run_id, payload_json FROM dossiers"
    ).fetchall():
        if str(strat_id or "") in affected_strategies or (run_id and run_id in affected_run_ids):
            flagged_dossiers.append(dos_id)
            d_obj = json.loads(p_json)
            if not d_obj.get("superseded"):
                d_obj["superseded"] = True
                d_obj["superseded_reason"] = reason
                conn.execute("UPDATE dossiers SET payload_json = ? WHERE dossier_id = ?", [json.dumps(d_obj), dos_id])

    return {
        "runs_marked_superseded": len(affected_run_ids),
        "run_ids": affected_run_ids,
        "validation_reports_flagged": flagged_reports,
        "dossiers_flagged": flagged_dossiers,
    }


def migrate_legacy_fii_dii_flows(
    *,
    dry_run: bool = False,
    root: Path | None = None,
) -> dict[str, Any]:
    """Idempotently migrate nse_fao_participant_oi legacy rows out of fii_dii_flows into fno_participant_positions.

    - Only positively identified source='nse_fao_participant_oi' rows are migrated and deleted from fii_dii_flows.
    - Legitimate cash rows (even sharing a date) are preserved.
    - Original contract counts are recovered from cached raw fao_participant_oi CSV files when present.
    - Stale dataset_capabilities & reference_configs are rebuilt, and affected historical S18 runs are marked superseded.
    """
    now_iso = datetime.now(UTC).isoformat()
    raw_nse = _market_raw_nse_dir(root)

    with connect(root) as conn:
        legacy_rows = conn.execute(
            """
            SELECT date, fii_net_cr, dii_net_cr, fii_fut_idx_long, fii_fut_idx_short,
                   fii_fut_stk_long, fii_fut_stk_short, available_at, source
            FROM fii_dii_flows
            ORDER BY date
            """
        ).fetchall()
        before_legacy_count = len(legacy_rows)
        before_part_count = int(conn.execute("SELECT count(*) FROM fno_participant_positions").fetchone()[0])

        to_migrate: list[tuple[Any, ...]] = []
        preserved_cash: list[dict[str, Any]] = []
        ambiguous_rows: list[dict[str, Any]] = []

        for r in legacy_rows:
            src = str(r[8] or "").strip()
            if src == "nse_fao_participant_oi":
                to_migrate.append(r)
            elif src:
                preserved_cash.append({"date": r[0], "source": src, "fii_net_cr": r[1], "dii_net_cr": r[2]})
            else:
                ambiguous_rows.append({"date": r[0], "source": r[8], "fii_net_cr": r[1], "dii_net_cr": r[2], "reason": "missing_source"})

        recovered_records: list[dict[str, Any]] = []
        raw_csv_recovered_dates = 0
        fallback_recovered_dates = 0

        for r in to_migrate:
            d_str = str(r[0])[:10]
            avail = str(r[7]) if r[7] else None
            ddmmyyyy = date.fromisoformat(d_str).strftime("%d%m%Y")
            raw_p = raw_nse / f"fao_participant_oi_{ddmmyyyy}.csv"
            if raw_p.is_file():
                try:
                    parsed = parse_nse_fao_participant_oi(
                        raw_p.read_bytes(),
                        d_str,
                        available_at=avail,
                        fetched_at=now_iso,
                        source="nse_fao_participant_oi",
                        vintage_id="migrated_raw_csv",
                    )
                    recovered_records.extend(parsed)
                    raw_csv_recovered_dates += 1
                    continue
                except ValueError as exc:
                    ambiguous_rows.append({"date": d_str, "source": "nse_fao_participant_oi", "reason": f"raw_csv_parse_failed:{exc}"})

            # Fallback recovery from legacy columns without fabricating split DII longs/shorts
            f_idx_l, f_idx_s, f_stk_l, f_stk_s = r[3], r[4], r[5], r[6]
            fallback_recovered_dates += 1
            for cat, l_v, s_v in (
                ("FUTURE_INDEX", f_idx_l, f_idx_s),
                ("FUTURE_STOCK", f_stk_l, f_stk_s),
            ):
                net_v = (float(l_v) - float(s_v)) if (l_v is not None and s_v is not None) else None
                recovered_records.append({
                    "session_date": d_str,
                    "participant": "FII",
                    "instrument_category": cat,
                    "metric_kind": "OI_OUTSTANDING",
                    "long_contracts": float(l_v) if l_v is not None else None,
                    "short_contracts": float(s_v) if s_v is not None else None,
                    "net_contracts": net_v,
                    "unit": "contracts",
                    "vintage_id": "migrated_legacy_cols",
                    "source": "nse_fao_participant_oi",
                    "published_at": None,
                    "first_seen_at": avail or now_iso,
                    "fetched_at": now_iso,
                    "available_at": avail,
                    "raw_sha256": None,
                })
            # DII long/short were combined into dii_net_cr in legacy table; preserve net without inventing longs/shorts
            dii_net = float(r[2]) if r[2] is not None else None
            recovered_records.append({
                "session_date": d_str,
                "participant": "DII",
                "instrument_category": "FUTURES_COMBINED",
                "metric_kind": "OI_OUTSTANDING",
                "long_contracts": None,
                "short_contracts": None,
                "net_contracts": dii_net,
                "unit": "contracts",
                "vintage_id": "migrated_legacy_cols",
                "source": "nse_fao_participant_oi",
                "published_at": None,
                "first_seen_at": avail or now_iso,
                "fetched_at": now_iso,
                "available_at": avail,
                "raw_sha256": None,
            })

        if dry_run:
            s18_runs_count = sum(
                1
                for (_, sj) in conn.execute("SELECT id, summary_json FROM run_summaries").fetchall()
                if json.loads(sj).get("strategy") == "S18" and not json.loads(sj).get("superseded")
            )
            return {
                "dry_run": True,
                "before_fii_dii_flows_count": before_legacy_count,
                "before_fno_participant_positions_count": before_part_count,
                "to_migrate_dates": len(to_migrate),
                "raw_csv_recovered_dates": raw_csv_recovered_dates,
                "fallback_recovered_dates": fallback_recovered_dates,
                "recovered_position_rows": len(recovered_records),
                "preserved_cash_rows": len(preserved_cash),
                "ambiguous_rows": ambiguous_rows,
                "s18_runs_to_mark_superseded": s18_runs_count,
            }

        conn.execute("BEGIN TRANSACTION")
        try:
            if recovered_records:
                upsert_participant_positions(recovered_records, db=conn)
            if to_migrate:
                conn.execute("DELETE FROM fii_dii_flows WHERE source = 'nse_fao_participant_oi'")
            cap_res = rebuild_auxiliary_capabilities(db=conn, root=root)
            audit_res = _audit_and_mark_superseded_runs(
                conn,
                reason="P0.1 repair: legacy fii_dii_flows contained nse_fao_participant_oi derivatives contracts instead of INR crore cash flows",
                affected_strategies=("S18",),
                now_iso=now_iso,
            )
            after_legacy_count = int(conn.execute("SELECT count(*) FROM fii_dii_flows").fetchone()[0])
            after_part_count = int(conn.execute("SELECT count(*) FROM fno_participant_positions").fetchone()[0])

            report = {
                "dry_run": False,
                "before_fii_dii_flows_count": before_legacy_count,
                "after_fii_dii_flows_count": after_legacy_count,
                "before_fno_participant_positions_count": before_part_count,
                "after_fno_participant_positions_count": after_part_count,
                "migrated_dates": len(to_migrate),
                "raw_csv_recovered_dates": raw_csv_recovered_dates,
                "fallback_recovered_dates": fallback_recovered_dates,
                "recovered_position_rows": len(recovered_records),
                "preserved_cash_rows": len(preserved_cash),
                "ambiguous_rows": ambiguous_rows,
                "capabilities": cap_res,
                "superseded_audit": audit_res,
            }
            conn.execute(
                "INSERT INTO audit_log (event_type, payload_json, created_at) VALUES ('p0_1_fii_dii_migration', ?, ?)",
                [json.dumps(report), now_iso],
            )
            if to_migrate or audit_res["runs_marked_superseded"] > 0:
                rev_id = "p0_1_fii_dii_repair"
                conn.execute(
                    "INSERT OR IGNORE INTO data_revisions VALUES (?, 'fii_dii', 'p0_1_migration', ?, ?)",
                    [rev_id, json.dumps({"migrated_dates": len(to_migrate)}), now_iso],
                )
            conn.execute("COMMIT")
            return report
        except Exception:
            conn.execute("ROLLBACK")
            raise


_DATE_TOKEN_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_TIME_TOKEN_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:[+-]\d{2}:\d{2})?(?:\s*(?:AM|PM|am|pm))?\b|\b\d{1,2}\s*(?:AM|PM|am|pm)\b")
_INT_TOKEN_RE = re.compile(r"\b\d+\b")


def get_fii_cash_coverage(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Read-only summary of verified daily FII/FPI cash coverage (excluding REFERENCE_ONLY, QUARANTINED, and monthly rows)."""
    queried_at_ist = datetime.now(IST).isoformat(timespec="seconds")

    def _query(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        agg = conn.execute(
            """
            SELECT count(DISTINCT substr(trim(session_date), 1, 10)) AS distinct_dates_count,
                   max(substr(trim(session_date), 1, 10)) AS latest_trading_date
            FROM fii_dii_cash_flows
            WHERE lower(trim(coalesce(frequency, ''))) = 'daily'
              AND upper(trim(coalesce(investor_category, ''))) IN ('FII', 'FPI')
              AND net_cr IS NOT NULL
              AND NOT isnan(net_cr)
              AND NOT isinf(net_cr)
              AND session_date IS NOT NULL
              AND trim(session_date) != ''
              AND upper(trim(coalesce(quality_disposition, ''))) NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
            """
        ).fetchone()
        cnt = int(agg[0] or 0) if agg else 0
        latest_d = str(agg[1])[:10] if agg and agg[1] and cnt > 0 else None
        sources: list[dict[str, str]] = []
        if latest_d:
            src_rows = conn.execute(
                """
                SELECT DISTINCT
                    coalesce(nullif(trim(source), ''), 'unknown') AS source,
                    coalesce(nullif(trim(venue_scope), ''), 'UNKNOWN') AS venue_scope
                FROM fii_dii_cash_flows
                WHERE substr(trim(session_date), 1, 10) = ?
                  AND lower(trim(coalesce(frequency, ''))) = 'daily'
                  AND upper(trim(coalesce(investor_category, ''))) IN ('FII', 'FPI')
                  AND net_cr IS NOT NULL
                  AND NOT isnan(net_cr)
                  AND NOT isinf(net_cr)
                  AND upper(trim(coalesce(quality_disposition, ''))) NOT IN ('REFERENCE_ONLY', 'QUARANTINED')
                ORDER BY source ASC, venue_scope ASC
                """,
                [latest_d],
            ).fetchall()
            sources = [{"source": str(r[0]), "venue_scope": str(r[1])} for r in src_rows]
        return {
            "distinct_dates_count": cnt,
            "latest_trading_date": latest_d,
            "latest_date_sources": sources,
            "queried_at_ist": queried_at_ist,
        }

    if db is not None:
        return _query(db)
    with connect(root) as conn:
        return _query(conn)


def _strip_qwen_reasoning(raw_text: str) -> tuple[str, bool]:
    txt = str(raw_text or "").strip()
    if "</think>" in txt:
        txt = txt.rsplit("</think>", 1)[1].strip()
        stripped = True
    elif "<think>" in txt:
        txt = txt.replace("<think>", "").strip()
        stripped = True
    else:
        stripped = False
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    return " ".join(lines).strip(), stripped


def format_database_summary(coverage: dict[str, Any]) -> str:
    """Build deterministic one-sentence plain English summary directly from verified SQL metrics."""
    cnt = int(coverage.get("distinct_dates_count") or 0)
    latest_d = coverage.get("latest_trading_date")
    sources = coverage.get("latest_date_sources") or []
    if cnt <= 0 or not latest_d:
        return "No verified daily FII/FPI cash records are present in the database (0 distinct trading dates)."
    src_str = ", ".join(f"{s.get('source', 'unknown')} ({s.get('venue_scope', 'UNKNOWN')})" for s in sources) or "unknown source"
    date_word = "date" if cnt == 1 else "dates"
    return f"Verified SQL records show {cnt} distinct daily FII/FPI cash trading {date_word}, latest {latest_d} from {src_str}."


def _detect_coverage_mismatch(text: str, coverage: dict[str, Any]) -> str | None:
    if not text:
        return None
    allowed_dates = {
        d for d in (coverage.get("latest_trading_date"), str(coverage.get("queried_at_ist") or "")[:10]) if d
    }
    found_dates = set(_DATE_TOKEN_RE.findall(text))
    unexpected_dates = sorted(found_dates - allowed_dates)
    if unexpected_dates:
        return f"Model cited date(s) {unexpected_dates} outside verified SQL coverage ({sorted(allowed_dates)}); card values remain authoritative."

    allowed_ints: set[int] = {int(coverage.get("distinct_dates_count") or 0)}
    for d_str in allowed_dates:
        for part in d_str.split("-"):
            if part.isdigit():
                allowed_ints.add(int(part))
    q_ist = str(coverage.get("queried_at_ist") or "")
    for tok in re.findall(r"\d+", q_ist):
        allowed_ints.add(int(tok))

    scrubbed = _DATE_TOKEN_RE.sub(" ", _TIME_TOKEN_RE.sub(" ", text))
    scrubbed = re.sub(r"\b(?:1|one|2|two)\s+(?:line|sentence)s?\b", " ", scrubbed, flags=re.IGNORECASE)
    nums = [int(tok) for tok in _INT_TOKEN_RE.findall(scrubbed)]
    unexpected_nums = [n for n in nums if n not in allowed_ints]
    if unexpected_nums:
        return f"Model cited numeric value(s) {unexpected_nums} differing from verified SQL coverage; card values remain authoritative."
    return None


def explain_fii_cash_coverage_with_qwen(
    coverage: dict[str, Any],
    *,
    ollama_base_url: str | None = None,
    model: str = "qwen3:4b",
    timeout_sec: float | None = None,
    max_tokens: int = 160,
) -> dict[str, Any]:
    """Send ONLY verified read-only FII cash coverage metrics to fresh local Ollama /api/chat. Never writes to DB."""
    base = (ollama_base_url or os.environ.get("QUANTDESK_OLLAMA_URL") or "http://127.0.0.1:11434").rstrip("/")
    eff_timeout = float(timeout_sec if timeout_sec is not None else os.environ.get("QUANTDESK_OLLAMA_TIMEOUT", "25.0"))
    facts = {
        "distinct_dates_count": coverage.get("distinct_dates_count", 0),
        "latest_trading_date": coverage.get("latest_trading_date"),
        "latest_date_sources": coverage.get("latest_date_sources", []),
        "queried_at_ist": coverage.get("queried_at_ist"),
    }
    db_fallback = format_database_summary(facts)
    assistant_prefix = "The database shows"
    payload = {
        "model": model,
        "think": False,
        "stream": False,
        "options": {"num_predict": int(max_tokens), "temperature": 0.0},
        "messages": [
            {
                "role": "system",
                "content": "Summarize the JSON in one plain English sentence mentioning date count, latest date, and source.",
            },
            {
                "role": "user",
                "content": json.dumps(facts, ensure_ascii=False),
            },
            {
                "role": "assistant",
                "content": f"<think>\n\n</think>\n\n{assistant_prefix}",
            },
        ],
    }

    t0 = time.monotonic()

    def _err_resp(
        status: str,
        error_msg: str,
        *,
        text: str | None = None,
        prompt_eval: int | None = None,
        eval_cnt: int | None = None,
        done_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "model": model,
            "text": text,
            "error": error_msg,
            "fallback_label": "Database summary.",
            "fallback_text": db_fallback,
            "fresh": True,
            "persisted": False,
            "duration_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "prompt_eval_count": prompt_eval,
            "eval_count": eval_cnt,
            "done_reason": done_reason,
            "mismatch_warning": None,
        }

    try:
        with httpx.Client(timeout=httpx.Timeout(eff_timeout, connect=3.0)) as client:
            resp = client.post(f"{base}/api/chat", json=payload)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if resp.status_code != 200:
            return _err_resp("error", f"Ollama returned HTTP {resp.status_code}")

        body = resp.json()
        raw_content = str(((body.get("message") or {}).get("content")) or "")
        done_reason = body.get("done_reason")
        prompt_eval = body.get("prompt_eval_count")
        eval_cnt = body.get("eval_count")
        clean_text, had_think_tag = _strip_qwen_reasoning(raw_content)
        truncated_cot = (done_reason == "length") and not had_think_tag and raw_content.lstrip().startswith(("Okay,", "We are ", "Let's ", "First,", "Wait,", "The metadata"))
        if clean_text and not had_think_tag and not truncated_cot and (clean_text[0].islower() or re.match(r"^\d+\s+distinct\b", clean_text)):
            clean_text = f"{assistant_prefix} {clean_text}"
        if not clean_text or truncated_cot:
            msg = (
                "Model hit output limit before finishing final plain English sentence (Ollama qwen3:4b template emitted reasoning despite think=false); showing Database summary."
                if truncated_cot
                else "Ollama returned empty explanation text; showing Database summary."
            )
            return _err_resp(
                "incomplete" if truncated_cot else "error",
                msg,
                text=clean_text or None,
                prompt_eval=prompt_eval,
                eval_cnt=eval_cnt,
                done_reason=done_reason,
            )

        mismatch = _detect_coverage_mismatch(clean_text, facts)
        return {
            "status": "ok",
            "model": model,
            "text": clean_text,
            "error": None,
            "fallback_label": None,
            "fallback_text": None,
            "fresh": True,
            "persisted": False,
            "duration_ms": elapsed_ms,
            "prompt_eval_count": prompt_eval,
            "eval_count": eval_cnt,
            "done_reason": done_reason,
            "mismatch_warning": mismatch,
        }
    except httpx.TimeoutException as exc:
        return _err_resp(
            "timeout",
            f"Ollama timeout after {eff_timeout:.0f}s ({type(exc).__name__}); showing Database summary.",
        )
    except (httpx.TransportError, ValueError) as exc:
        return _err_resp(
            "unavailable",
            f"Local Ollama unavailable: {type(exc).__name__}; showing Database summary.",
        )
