"""Historical reference bundle validator, staging importer, provenance tracker, and F8 data inventory."""
from __future__ import annotations

import calendar as py_calendar
import csv
import hashlib
import io
import json
import math
import zipfile
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .flows import rebuild_auxiliary_capabilities
from .store import connect, get_root, record_data_revision

_ALLOWED_FREQUENCIES = {"daily", "monthly", "annual", "sampled trading dates"}
_ALLOWED_UNITS = {"percent", "INR crore", "times", "USD", "INR per USD", "contracts", "index"}

_SERIES_ATTRIBUTION: dict[str, tuple[str, str]] = {
    "BIS_IN_POLICY_RATE": (
        "Bank for International Settlements (BIS) WS_CBPOL D.IN",
        "Instrument varies by regime: 1946-01-01 to 2001-04-02 = Bank Rate; from 2001-04-03 = RBI official repo overnight rate. Pre-2001 values are NOT repo rate.",
    ),
    "INDIRLTLT01STM": (
        "OECD via FRED (INDIRLTLT01STM)",
        "Monthly 10-year India government bond yield (% p.a.); yield level is NOT a bond price or total return.",
    ),
    "IRSTCI01INM156N": (
        "OECD via FRED (IRSTCI01INM156N)",
        "Monthly India overnight call money / interbank rate (% p.a.).",
    ),
}

_INDEX_SERIES_PREFIXES = (
    ("NIFTY_MIDCAP_150_", "NIFTY MIDCAP 150"),
    ("NIFTY_SMALLCAP_250_", "NIFTY SMALLCAP 250"),
    ("NIFTY_500_", "NIFTY 500"),
    ("NIFTY_200_", "NIFTY 200"),
    ("NIFTY_100_", "NIFTY 100"),
    ("NIFTY_50_", "NIFTY 50"),
    ("NIFTY_BANK_", "NIFTY BANK"),
)


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _month_bounds(obs_date_str: str) -> tuple[str, str]:
    d = date.fromisoformat(obs_date_str)
    last_dom = py_calendar.monthrange(d.year, d.month)[1]
    return f"{d.year:04d}-{d.month:02d}-01", f"{d.year:04d}-{d.month:02d}-{last_dom:02d}"


def _series_meta(series_id: str, frequency: str, unit: str) -> tuple[str, str, str]:
    if series_id in _SERIES_ATTRIBUTION:
        attr, note = _SERIES_ATTRIBUTION[series_id]
        return attr, note, "REFERENCE_ONLY"
    if series_id.startswith("CASH_"):
        return (
            "Moneycontrol (secondary monthly FII/DII aggregate)",
            "Secondary monthly cash activity total in INR crore (month labelled by first day). Reconciled buy-sell=net internally, NOT primary daily NSE proof; excluded from daily S18.",
            "REFERENCE_ONLY",
        )
    if series_id.startswith("NIFTY_"):
        return (
            "NSE Indices (sampled month-end close reports)",
            "Index-level multiple/yield (P/E & P/B in times, Div Yield in %); sampled end-of-month dates only; index multiples cannot supply single-stock P/E.",
            "REFERENCE_ONLY",
        )
    if series_id.startswith("wb_"):
        return (
            "World Bank WDI (CC-BY-4.0 attribution)",
            "Annual macro indicator (retains genuine negative & zero values); suitability limited to long-horizon context, never interpolated daily for backtests.",
            "REFERENCE_ONLY",
        )
    return (f"Reference pack ({frequency}, {unit})", "Staged reference series (publication timestamps unverified).", "REFERENCE_ONLY")


def validate_and_parse_bundle(
    bundle_source: bytes | Path | str,
    *,
    bundle_name: str = "QuantDesk_India_Historical_Reference.zip",
    strict_coverage: bool = True,
) -> dict[str, Any]:
    """Validate checksum, unique keys, finiteness, dates, units/frequencies, sources, and coverage.csv."""
    if isinstance(bundle_source, (bytes, bytearray)):
        buf = io.BytesIO(bytes(bundle_source))
        zf_ctx = zipfile.ZipFile(buf, "r")
    else:
        p = Path(bundle_source)
        if not p.exists():
            raise FileNotFoundError(f"Reference bundle not found: {p}")
        zf_ctx = zipfile.ZipFile(p, "r")

    with zf_ctx as zf:
        names = set(zf.namelist())
        for req_name in ("manifest.json", "observations.csv", "coverage.csv"):
            if req_name not in names:
                raise ValueError(f"Reference bundle missing required member: {req_name}")
        manifest_bytes = zf.read("manifest.json")
        obs_bytes = zf.read("observations.csv")
        cov_bytes = zf.read("coverage.csv")
        readme_text = zf.read("README.txt").decode("utf-8", errors="replace") if "README.txt" in names else ""

    manifest = json.loads(manifest_bytes.decode("utf-8"))
    obs_sha = _sha256(obs_bytes)
    expected_sha = str(manifest.get("observations_sha256") or "")
    if expected_sha and obs_sha != expected_sha:
        raise ValueError(f"observations.csv SHA-256 mismatch: expected {expected_sha}, got {obs_sha}")

    manifest_sha = _sha256(manifest_bytes)
    sources_map: dict[str, Any] = dict(manifest.get("sources") or {})
    if not sources_map:
        raise ValueError("manifest.json contains no source metadata")

    snapshot_date = str(manifest.get("snapshot_date") or datetime.now(UTC).date().isoformat())[:10]
    upper_bound_date = max(snapshot_date, datetime.now(UTC).date().isoformat())

    obs_reader = csv.DictReader(io.StringIO(obs_bytes.decode("utf-8")))
    req_obs_cols = {"series_id", "observation_date", "value", "unit", "frequency", "source_id"}
    if not obs_reader.fieldnames or not req_obs_cols.issubset(set(obs_reader.fieldnames)):
        raise ValueError(f"observations.csv missing required columns: {sorted(req_obs_cols)}")

    seen_keys: set[tuple[str, str]] = set()
    valid_rows: list[dict[str, Any]] = []
    quarantined_rows: list[dict[str, Any]] = []
    unit_by_series: dict[str, set[str]] = defaultdict(set)
    freq_by_series: dict[str, set[str]] = defaultdict(set)

    for raw_r in obs_reader:
        sid = str(raw_r.get("series_id") or "").strip()
        obs_d = str(raw_r.get("observation_date") or "").strip()
        val_raw = str(raw_r.get("value") or "").strip()
        unit = str(raw_r.get("unit") or "").strip()
        freq = str(raw_r.get("frequency") or "").strip()
        src_id = str(raw_r.get("source_id") or "").strip()

        key = (sid, obs_d)
        if key in seen_keys:
            raise ValueError(f"Duplicate (series_id, observation_date) in single-vintage bundle: {sid} @ {obs_d}")
        seen_keys.add(key)

        if not sid:
            quarantined_rows.append({**raw_r, "rejection_reason": "missing_series_id", "value_num": None})
            continue

        if src_id not in sources_map:
            raise ValueError(f"Unresolved source_id '{src_id}' in observations.csv (absent from manifest.json)")

        try:
            d_obj = date.fromisoformat(obs_d)
            if d_obj < date(1940, 1, 1) or obs_d > upper_bound_date:
                raise ValueError("date_out_of_bounds")
        except ValueError:
            quarantined_rows.append({**raw_r, "rejection_reason": f"invalid_or_out_of_bounds_date:{obs_d}", "value_num": None})
            continue

        try:
            val_f = float(val_raw)
            if not math.isfinite(val_f):
                raise ValueError("non_finite")
        except (TypeError, ValueError):
            quarantined_rows.append({**raw_r, "rejection_reason": f"non_finite_value:{val_raw}", "value_num": None})
            continue

        if unit not in _ALLOWED_UNITS or freq not in _ALLOWED_FREQUENCIES:
            quarantined_rows.append({**raw_r, "rejection_reason": f"undeclared_unit_or_freq:{unit}/{freq}", "value_num": val_f})
            continue

        # Enforce consistent declared unit and frequency per series within the bundle
        if unit_by_series[sid] and unit not in unit_by_series[sid]:
            quarantined_rows.append({**raw_r, "rejection_reason": f"conflicting_unit:{unit}", "value_num": val_f})
            continue
        if freq_by_series[sid] and freq not in freq_by_series[sid]:
            quarantined_rows.append({**raw_r, "rejection_reason": f"conflicting_freq:{freq}", "value_num": val_f})
            continue
        unit_by_series[sid].add(unit)
        freq_by_series[sid].add(freq)

        src_meta = sources_map[src_id]
        valid_rows.append({
            "series_id": sid,
            "observation_date": obs_d,
            "value": val_f,
            "unit": unit,
            "frequency": freq,
            "source_id": src_id,
            "source_url": str(src_meta.get("url") or ""),
            "raw_sha256": str(src_meta.get("raw_sha256") or obs_sha),
        })

    # Recompute exact coverage from valid rows and compare to coverage.csv
    recomputed: dict[str, dict[str, Any]] = {}
    for r in valid_rows:
        sid = r["series_id"]
        d = r["observation_date"]
        cur = recomputed.get(sid)
        if cur is None:
            recomputed[sid] = {"series_id": sid, "start": d, "end": d, "rows": 1}
        else:
            cur["start"] = min(cur["start"], d)
            cur["end"] = max(cur["end"], d)
            cur["rows"] += 1

    cov_reader = csv.DictReader(io.StringIO(cov_bytes.decode("utf-8")))
    declared_cov: dict[str, dict[str, Any]] = {}
    for cr in cov_reader:
        sid = str(cr.get("series_id") or "").strip()
        declared_cov[sid] = {
            "series_id": sid,
            "start": str(cr.get("start") or "").strip(),
            "end": str(cr.get("end") or "").strip(),
            "rows": int(cr.get("rows") or 0),
        }

    coverage_diffs: list[dict[str, Any]] = []
    for sid in sorted(set(recomputed) | set(declared_cov)):
        r_c = recomputed.get(sid)
        d_c = declared_cov.get(sid)
        if r_c != d_c:
            coverage_diffs.append({"series_id": sid, "recomputed": r_c, "declared": d_c})
    coverage_match = len(coverage_diffs) == 0
    if strict_coverage and not coverage_match:
        raise ValueError(f"coverage.csv mismatch against valid observations: {coverage_diffs[:3]}")

    # Reconcile monthly CASH_* arithmetic (buy - sell == net) per month and category
    cash_by_month: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
    cash_meta_by_month: dict[tuple[str, str], dict[str, Any]] = {}
    for r in valid_rows:
        sid = r["series_id"]
        if sid.startswith("CASH_"):
            parts = sid.split("_")
            if len(parts) == 3:
                _, cat, side = parts
                cash_by_month[(r["observation_date"], cat)][side] = r["value"]
                cash_meta_by_month.setdefault((r["observation_date"], cat), r)

    cash_reconcile_failures: list[dict[str, Any]] = []
    for (obs_d, cat), vals in sorted(cash_by_month.items()):
        if not {"BUY", "SELL", "NET"}.issubset(vals.keys()):
            cash_reconcile_failures.append({"observation_date": obs_d, "category": cat, "reason": "incomplete_buy_sell_net"})
        elif abs((vals["BUY"] - vals["SELL"]) - vals["NET"]) > 0.06:
            cash_reconcile_failures.append({
                "observation_date": obs_d,
                "category": cat,
                "buy": vals["BUY"],
                "sell": vals["SELL"],
                "net": vals["NET"],
                "reason": "arithmetic_net_mismatch",
            })

    return {
        "bundle_id": obs_sha,
        "bundle_name": bundle_name,
        "snapshot_date": snapshot_date,
        "observations_sha256": obs_sha,
        "manifest_sha256": manifest_sha,
        "usage_policy": str(manifest.get("usage") or "REFERENCE_ONLY"),
        "readme_excerpt": readme_text[:800],
        "manifest": manifest,
        "coverage_match": coverage_match,
        "coverage_diffs": coverage_diffs,
        "recomputed_coverage": recomputed,
        "valid_rows": valid_rows,
        "quarantined_rows": quarantined_rows,
        "cash_reconcile_failures": cash_reconcile_failures,
        "cash_by_month": cash_by_month,
        "cash_meta_by_month": cash_meta_by_month,
    }


def _map_index_valuation_key(series_id: str) -> tuple[str, str] | None:
    for pref, idx_name in _INDEX_SERIES_PREFIXES:
        if series_id.startswith(pref):
            metric = series_id[len(pref) :]
            if metric in ("PE", "PB", "DIV_YIELD"):
                return idx_name, metric
    return None


def import_reference_bundle(
    bundle_source: bytes | Path | str,
    *,
    bundle_name: str = "QuantDesk_India_Historical_Reference.zip",
    strict_coverage: bool = True,
    root: Path | None = None,
) -> dict[str, Any]:
    """Validate, stage, and atomically import the historical reference bundle as REFERENCE_ONLY data."""
    parsed = validate_and_parse_bundle(
        bundle_source, bundle_name=bundle_name, strict_coverage=strict_coverage
    )
    bundle_id = parsed["bundle_id"]
    now_iso = datetime.now(UTC).isoformat()
    vintage_id = f"ref_{parsed['snapshot_date']}_{bundle_id[:12]}"
    valid_rows = parsed["valid_rows"]
    quarantined = parsed["quarantined_rows"]

    with connect(root) as db:
        existing = db.execute(
            "SELECT bundle_id, total_rows, valid_rows, rejected_rows, imported_at FROM reference_bundle_imports WHERE bundle_id = ?",
            [bundle_id],
        ).fetchone()
        if existing:
            return {
                "status": "already_imported",
                "bundle_id": bundle_id,
                "bundle_name": bundle_name,
                "snapshot_date": parsed["snapshot_date"],
                "observations_sha256": parsed["observations_sha256"],
                "coverage_match": parsed["coverage_match"],
                "total_rows": int(existing[1]),
                "valid_rows": int(existing[2]),
                "rejected_rows": int(existing[3]),
                "cash_months_imported": 0,
                "index_valuation_rows_imported": 0,
                "macro_rows_imported": 0,
                "imported_at": existing[4],
                "series_count": len(parsed["recomputed_coverage"]),
            }

        db.execute("BEGIN TRANSACTION")
        try:
            db.execute(
                "INSERT INTO reference_bundle_imports VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    bundle_id,
                    bundle_name,
                    parsed["snapshot_date"],
                    parsed["observations_sha256"],
                    parsed["manifest_sha256"],
                    bool(parsed["coverage_match"]),
                    len(valid_rows) + len(quarantined),
                    len(valid_rows),
                    len(quarantined),
                    parsed["usage_policy"],
                    json.dumps(parsed["manifest"]),
                    json.dumps({"coverage": list(parsed["recomputed_coverage"].values()), "diffs": parsed["coverage_diffs"]}),
                    now_iso,
                ],
            )

            # Stage valid + quarantined rows cleanly
            staged_tuples = [
                (
                    bundle_id,
                    r["series_id"],
                    r["observation_date"],
                    r["value"],
                    r["unit"],
                    r["frequency"],
                    r["source_id"],
                    r["source_url"],
                    r["raw_sha256"],
                    "VALID",
                    None,
                    now_iso,
                )
                for r in valid_rows
            ] + [
                (
                    bundle_id,
                    str(q.get("series_id") or "INVALID"),
                    str(q.get("observation_date") or ""),
                    q.get("value_num"),
                    str(q.get("unit") or ""),
                    str(q.get("frequency") or ""),
                    str(q.get("source_id") or ""),
                    "",
                    parsed["observations_sha256"],
                    "QUARANTINED",
                    str(q.get("rejection_reason") or "rejected"),
                    now_iso,
                )
                for q in quarantined
            ]
            if staged_tuples:
                db.executemany(
                    "INSERT OR IGNORE INTO staged_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    staged_tuples,
                )

            # Partition valid rows into typed domain tables keeping REFERENCE_ONLY disposition
            macro_tuples: list[tuple[Any, ...]] = []
            idx_bucket: dict[tuple[str, str], dict[str, Any]] = {}

            for r in valid_rows:
                sid = r["series_id"]
                obs_d = r["observation_date"]
                freq = r["frequency"]
                unit = r["unit"]
                if sid.startswith("CASH_"):
                    continue
                idx_pair = _map_index_valuation_key(sid)
                if idx_pair is not None:
                    idx_name, metric = idx_pair
                    b = idx_bucket.setdefault(
                        (idx_name, obs_d),
                        {
                            "pe": None,
                            "pb": None,
                            "div_yield": None,
                            "frequency": freq,
                            "source_id": r["source_id"],
                            "source_url": r["source_url"],
                            "raw_sha256": r["raw_sha256"],
                        },
                    )
                    if metric == "PE":
                        b["pe"] = r["value"]
                    elif metric == "PB":
                        b["pb"] = r["value"]
                    elif metric == "DIV_YIELD":
                        b["div_yield"] = r["value"]
                    continue

                attr, note, disp = _series_meta(sid, freq, unit)
                if freq == "monthly":
                    p_start, p_end = _month_bounds(obs_d)
                elif freq == "annual":
                    yr = obs_d[:4]
                    p_start, p_end = f"{yr}-01-01", f"{yr}-12-31"
                else:
                    p_start, p_end = obs_d, obs_d
                nom_curr = "INR" if unit == "INR crore" else ("USD" if sid == "wb_FI.RES.TOTL.CD" else "")
                macro_tuples.append((
                    sid,
                    obs_d,
                    p_start,
                    p_end,
                    obs_d,
                    r["value"],
                    unit,
                    freq,
                    nom_curr,
                    "final",
                    attr,
                    r["source_id"],
                    r["source_url"],
                    "INDIA" if sid.startswith(("BIS_", "IND", "IRS")) else "GLOBAL",
                    None,  # published_at unverified for reference pack
                    now_iso,
                    now_iso,
                    None,  # available_at kept NULL so unverified historical timestamps never leak into PIT replays!
                    vintage_id,
                    r["raw_sha256"],
                    "unverified_release_time",
                    disp,
                    note,
                ))

            if macro_tuples:
                db.executemany(
                    "INSERT OR IGNORE INTO macro_observations VALUES (" + ",".join(["?"] * 23) + ")",
                    macro_tuples,
                )

            # Monthly Moneycontrol cash flows (stored explicitly as monthly secondary REFERENCE_ONLY)
            bad_cash_keys = {(f["observation_date"], f["category"]) for f in parsed["cash_reconcile_failures"]}
            cash_tuples: list[tuple[Any, ...]] = []
            for (obs_d, cat), vals in sorted(parsed["cash_by_month"].items()):
                if (obs_d, cat) in bad_cash_keys:
                    continue
                rm = parsed["cash_meta_by_month"][(obs_d, cat)]
                cash_tuples.append((
                    obs_d,
                    "MONEYCONTROL_SECONDARY",
                    cat,
                    vals["BUY"],
                    vals["SELL"],
                    vals["NET"],
                    "INR",
                    "crore",
                    "monthly",
                    "provisional",
                    "Moneycontrol (monthly reference)",
                    "unverified_release_time",
                    None,  # published_at unverified
                    now_iso,
                    now_iso,
                    None,  # available_at unverified -> excluded from daily S18!
                    rm["raw_sha256"],
                    vintage_id,
                    "REFERENCE_ONLY",
                ))
            if cash_tuples:
                db.executemany(
                    "INSERT OR IGNORE INTO fii_dii_cash_flows VALUES (" + ",".join(["?"] * 19) + ")",
                    cash_tuples,
                )

            idx_tuples = [
                (
                    idx_name,
                    sess_d,
                    b["pe"],
                    b["pb"],
                    b["div_yield"],
                    b["frequency"],
                    "NSE Indices (sampled reference)",
                    b["source_id"],
                    b["source_url"],
                    None,
                    now_iso,
                    now_iso,
                    None,
                    vintage_id,
                    b["raw_sha256"],
                    "REFERENCE_ONLY",
                    "NSE Indices sampled close report; P/E & P/B in times, Div Yield in %; index multiples do not supply company P/E.",
                )
                for (idx_name, sess_d), b in sorted(idx_bucket.items())
            ]
            if idx_tuples:
                db.executemany(
                    "INSERT OR IGNORE INTO index_valuations VALUES (" + ",".join(["?"] * 17) + ")",
                    idx_tuples,
                )

            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise

    with connect(root) as db:
        caps = rebuild_auxiliary_capabilities(db=db, root=root)
    record_data_revision(
        "reference_bundle",
        "import",
        {
            "bundle_id": bundle_id,
            "valid_rows": len(valid_rows),
            "rejected_rows": len(quarantined),
            "macro_rows": len(macro_tuples),
            "cash_rows": len(cash_tuples),
            "index_val_rows": len(idx_tuples),
        },
        root=root,
    )
    return {
        "status": "imported",
        "bundle_id": bundle_id,
        "bundle_name": bundle_name,
        "snapshot_date": parsed["snapshot_date"],
        "observations_sha256": parsed["observations_sha256"],
        "coverage_match": parsed["coverage_match"],
        "total_rows": len(valid_rows) + len(quarantined),
        "valid_rows": len(valid_rows),
        "rejected_rows": len(quarantined),
        "cash_reconcile_failures": parsed["cash_reconcile_failures"],
        "macro_rows_imported": len(macro_tuples),
        "cash_months_imported": len(cash_tuples),
        "index_valuation_rows_imported": len(idx_tuples),
        "series_count": len(parsed["recomputed_coverage"]),
        "capabilities": caps,
        "imported_at": now_iso,
    }


def _row_matches_year(min_d: str | None, max_d: str | None, year: int | None) -> bool:
    if year is None:
        return True
    if not min_d or not max_d:
        return False
    return int(str(min_d)[:4]) <= year <= int(str(max_d)[:4])


def get_data_inventory(
    *,
    source_filter: str | None = None,
    series_filter: str | None = None,
    year_filter: int | None = None,
    quality_filter: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Answer 'mere paas kya data hai?' across OHLCV, macro, flows, derivatives OI, valuations, calendars & bundles."""
    series_rows: list[dict[str, Any]] = []
    bundles: list[dict[str, Any]] = []
    caps: dict[str, dict[str, Any]] = {}

    with connect(root) as db:
        for dk, st, pjson, avail, cstart, cend, vstat, upd in db.execute(
            "SELECT dataset_key, status, provenance_json, available_at, coverage_start, coverage_end, verification_status, updated_at FROM dataset_capabilities"
        ).fetchall():
            caps[str(dk)] = {
                "dataset_key": str(dk),
                "status": str(st),
                "verification_status": str(vstat or st),
                "coverage_start": cstart,
                "coverage_end": cend,
                "updated_at": upd,
                "provenance": json.loads(pjson) if pjson else {},
            }

        # 1. Price store segments (Upstox OHLCV)
        for seg, tf, syms_cnt, rows_cnt, min_d, max_d, last_ing in db.execute(
            """
            SELECT segment, timeframe, count(DISTINCT instrument_id), coalesce(sum(row_count), 0),
                   min(start_date), max(end_date), max(ingested_at)
            FROM market_bars_catalog
            GROUP BY segment, timeframe
            ORDER BY segment, timeframe
            """
        ).fetchall():
            series_rows.append({
                "series_id": f"UPSTOX_{seg}_{tf.upper()}",
                "source": "Upstox v2/v3",
                "source_key": "upstox_market",
                "category": "Market Prices (OHLCV)",
                "frequency": str(tf),
                "units": "INR (vendor-adjusted EQ / raw IDX)" if "EQ" in str(seg) else "points / INR",
                "min_date": min_d,
                "max_date": max_d,
                "valid_count": int(rows_cnt or 0),
                "rejected_count": 0,
                "symbol_count": int(syms_cnt or 0),
                "last_refresh": last_ing,
                "latest_observation": max_d,
                "latest_publication": last_ing,
                "gaps": "See quarantine table" if seg == "NSE_EQ" else "Check session audit",
                "vintage_id": "upstox_catalog",
                "quality_disposition": "VALID",
                "pit_status": "EOD / Bar Timestamp Verified" if tf == "1d" else "Bar Timestamped",
                "consuming_strategies": "S01-S20 OHLCV backbone",
                "notes": f"{int(syms_cnt or 0)} distinct instruments stored in Parquet catalog.",
            })

        # 2. Daily Macro from legacy macro_series (only when not already migrated into typed macro_observations)
        typed_macro_sids = {
            str(r[0])
            for r in db.execute(
                "SELECT DISTINCT series_id FROM macro_observations WHERE quality_disposition != 'REFERENCE_ONLY'"
            ).fetchall()
        }
        for sid, src, rows_cnt, min_d, max_d, max_av in db.execute(
            """
            SELECT series_id, max(source), count(*), min(date), max(date), max(available_at)
            FROM macro_series
            GROUP BY series_id
            ORDER BY series_id
            """
        ).fetchall():
            if str(sid) in typed_macro_sids:
                continue
            unit_lbl = "percent" if "10Y" in str(sid).upper() else ("INR/USD" if sid == "USDINR" else "price / index")
            series_rows.append({
                "series_id": str(sid),
                "source": str(src or "FRED/Yahoo"),
                "source_key": "macro_fred_yahoo",
                "category": "Cross-Asset / Daily Macro",
                "frequency": "daily",
                "units": unit_lbl,
                "min_date": min_d,
                "max_date": max_d,
                "valid_count": int(rows_cnt or 0),
                "rejected_count": 0,
                "last_refresh": max_av,
                "latest_observation": max_d,
                "latest_publication": max_av,
                "gaps": "Market holidays excluded",
                "vintage_id": "live_macro_sync",
                "quality_disposition": "VALID",
                "pit_status": "PIT Verified (settlement tz -> IST)" if max_av and "T18:00:00" not in str(max_av) else "Needs Legacy TZ Repair",
                "consuming_strategies": "S17, S02",
                "notes": f"Source={src}; available_at preserved per release.",
            })

        # 3. Typed Macro Observations (BIS / OECD / FRED / World Bank)
        for sid, src, src_id, freq, unit, disp, v_id, rows_cnt, min_d, max_d, max_av, max_fetch, note in db.execute(
            """
            SELECT series_id, max(source), max(source_id), max(frequency), max(unit), max(quality_disposition),
                   max(vintage_id), count(*), min(observation_date), max(observation_date),
                   max(available_at), max(fetched_at), max(regime_notes)
            FROM macro_observations
            GROUP BY series_id, quality_disposition
            ORDER BY series_id
            """
        ).fetchall():
            # Rejection count if staged
            rej_cnt = int(
                db.execute(
                    "SELECT count(*) FROM staged_observations WHERE series_id = ? AND validation_status != 'VALID'",
                    [sid],
                ).fetchone()[0]
                or 0
            )
            src_key = (
                "bis_policy_rate"
                if sid == "BIS_IN_POLICY_RATE"
                else ("fred_oecd_india_rates" if sid in ("INDIRLTLT01STM", "IRSTCI01INM156N") else ("world_bank_annual" if str(sid).startswith("wb_") else "macro_fred_yahoo"))
            )
            cons = "Macro Regime Context (reference only)" if disp == "REFERENCE_ONLY" else "S17, S02"
            series_rows.append({
                "series_id": str(sid),
                "source": str(src),
                "source_key": src_key,
                "category": "India Rates & Macro",
                "frequency": str(freq),
                "units": str(unit),
                "min_date": min_d,
                "max_date": max_d,
                "valid_count": int(rows_cnt or 0),
                "rejected_count": rej_cnt,
                "last_refresh": max_fetch,
                "latest_observation": max_d,
                "latest_publication": max_av or "Unverified (Reference Only)",
                "gaps": "Official provider sampling",
                "vintage_id": str(v_id or ""),
                "quality_disposition": str(disp or "REFERENCE_ONLY"),
                "pit_status": "Verified PIT" if max_av else "REFERENCE_ONLY (release time unverified)",
                "consuming_strategies": cons,
                "notes": str(note or ""),
            })

        # 4. FII/DII Cash Flows (strictly grouped by frequency + venue_scope + quality_disposition)
        for freq, scope, src, disp, v_id, rows_cnt, min_d, max_d, max_av, max_fetch in db.execute(
            """
            SELECT frequency, venue_scope, max(source), quality_disposition, max(vintage_id),
                   count(*), min(session_date), max(session_date), max(available_at), max(fetched_at)
            FROM fii_dii_cash_flows
            GROUP BY frequency, venue_scope, quality_disposition
            ORDER BY frequency, venue_scope
            """
        ).fetchall():
            is_daily_valid = str(freq).lower() == "daily" and str(disp) != "REFERENCE_ONLY"
            series_rows.append({
                "series_id": f"FII_DII_CASH_{str(freq).upper()}_{scope}",
                "source": str(src),
                "source_key": "nse_cash_activity" if is_daily_valid else "moneycontrol_monthly_cash",
                "category": "FII/DII Cash Activity (INR crore)",
                "frequency": str(freq),
                "units": "INR crore",
                "min_date": min_d,
                "max_date": max_d,
                "valid_count": int(rows_cnt or 0),
                "rejected_count": 0,
                "last_refresh": max_fetch,
                "latest_observation": max_d,
                "latest_publication": max_av or "Unverified (Monthly Reference Only)",
                "gaps": "2 rows per period (FII + DII)" if is_daily_valid else "Monthly sum labelled 1st of month",
                "vintage_id": str(v_id or ""),
                "quality_disposition": str(disp or "VALID"),
                "pit_status": "Verified EOD Cash Release" if is_daily_valid and max_av else "REFERENCE_ONLY (Excluded from daily S18)",
                "consuming_strategies": "S18 (daily only)" if is_daily_valid else "Macro Context Only (NOT S18)",
                "notes": "Daily cash flows with buy/sell/net in INR crore." if is_daily_valid else "Secondary monthly cash aggregates; cannot substitute for daily S18 inputs.",
            })

        # 5. Participant Derivatives Positions (contracts)
        part_agg = db.execute(
            """
            SELECT count(*), min(session_date), max(session_date), max(available_at), max(fetched_at), max(source), max(vintage_id)
            FROM fno_participant_positions
            """
        ).fetchone()
        if part_agg and int(part_agg[0] or 0) > 0:
            series_rows.append({
                "series_id": "FNO_PARTICIPANT_OI",
                "source": str(part_agg[5] or "NSE NSCCL"),
                "source_key": "nse_fao_participant_oi",
                "category": "Derivatives Positioning",
                "frequency": "daily",
                "units": "contracts (positions outstanding)",
                "min_date": part_agg[1],
                "max_date": part_agg[2],
                "valid_count": int(part_agg[0] or 0),
                "rejected_count": 0,
                "last_refresh": part_agg[4],
                "latest_observation": part_agg[2],
                "latest_publication": part_agg[3],
                "gaps": "Strictly contracts, separated from INR crore cash",
                "vintage_id": str(part_agg[6] or ""),
                "quality_disposition": "VALID",
                "pit_status": "Verified EOD Positioning (18:30 IST)",
                "consuming_strategies": "Derivatives OI Context (NOT S18 Cash)",
                "notes": "Preserves long_contracts, short_contracts, net_contracts per participant & instrument category.",
            })

        # 6. Index Valuations (Nifty P/E, P/B, Div Yield)
        for idx_name, freq, disp, v_id, rows_cnt, min_d, max_d, max_av, max_fetch, note in db.execute(
            """
            SELECT index_name, max(frequency), max(quality_disposition), max(vintage_id),
                   count(*), min(session_date), max(session_date), max(available_at), max(fetched_at), max(methodology_notes)
            FROM index_valuations
            GROUP BY index_name, quality_disposition
            ORDER BY index_name
            """
        ).fetchall():
            series_rows.append({
                "series_id": f"{idx_name.replace(' ', '_')}_VALUATIONS",
                "source": "NSE Indices",
                "source_key": "nse_index_valuations",
                "category": "Index Valuations (P/E, P/B, DivYield)",
                "frequency": str(freq),
                "units": "P/E & P/B (times) | DivYield (%)",
                "min_date": min_d,
                "max_date": max_d,
                "valid_count": int(rows_cnt or 0),
                "rejected_count": 0,
                "last_refresh": max_fetch,
                "latest_observation": max_d,
                "latest_publication": max_av or "Sampled Dates (Reference)",
                "gaps": "Sampled end-of-month close dates" if freq == "sampled trading dates" else "Daily NSE close reports",
                "vintage_id": str(v_id or ""),
                "quality_disposition": str(disp or "REFERENCE_ONLY"),
                "pit_status": "Verified EOD" if disp == "VALID" and max_av else "REFERENCE_ONLY (sampled dates)",
                "consuming_strategies": "Index Valuation Context (cannot supply stock P/E)",
                "notes": str(note or ""),
            })

        # 7. FNO BhavCopy & Delivery Daily
        fo_agg = db.execute("SELECT count(*), min(date), max(date), max(available_at) FROM fno_bhav_oi").fetchone()
        if fo_agg and int(fo_agg[0] or 0) > 0:
            series_rows.append({
                "series_id": "NSE_FO_BHAVCOPY_OI",
                "source": "NSE UDiFF FO BhavCopy",
                "source_key": "nse_fo_bhavcopy",
                "category": "Derivatives Chain OI",
                "frequency": "daily",
                "units": "contracts / price",
                "min_date": fo_agg[1],
                "max_date": fo_agg[2],
                "valid_count": int(fo_agg[0] or 0),
                "rejected_count": 0,
                "last_refresh": fo_agg[3],
                "latest_observation": fo_agg[2],
                "latest_publication": fo_agg[3],
                "gaps": "Trailing archived sessions only",
                "vintage_id": "nse_fo_udiff",
                "quality_disposition": "VALID",
                "pit_status": "Verified EOD Settlement",
                "consuming_strategies": "S14 (futures contracts only)",
                "notes": "Contract-level FO open interest & expiry; cash tickers cannot borrow FO OI.",
            })

        deliv_agg = db.execute("SELECT count(*), min(date), max(date), max(available_at) FROM delivery_daily").fetchone()
        if deliv_agg and int(deliv_agg[0] or 0) > 0:
            series_rows.append({
                "series_id": "NSE_SEC_DELIVERY_DAILY",
                "source": "NSE Security-wise Archives",
                "source_key": "nse_delivery_daily",
                "category": "Cash Delivery Volume",
                "frequency": "daily",
                "units": "percent / qty",
                "min_date": deliv_agg[1],
                "max_date": deliv_agg[2],
                "valid_count": int(deliv_agg[0] or 0),
                "rejected_count": 0,
                "last_refresh": deliv_agg[3],
                "latest_observation": deliv_agg[2],
                "latest_publication": deliv_agg[3],
                "gaps": "Archived session days only",
                "vintage_id": "nse_sec_bhav",
                "quality_disposition": "VALID",
                "pit_status": "Verified EOD Archive",
                "consuming_strategies": "S11 (delivery reversal)",
                "notes": "NSE EQ delivery % per symbol/date.",
            })

        for b_row in db.execute(
            "SELECT bundle_id, bundle_name, snapshot_date, observations_sha256, coverage_match, total_rows, valid_rows, rejected_rows, imported_at FROM reference_bundle_imports ORDER BY imported_at DESC"
        ).fetchall():
            bundles.append({
                "bundle_id": b_row[0],
                "bundle_name": b_row[1],
                "snapshot_date": b_row[2],
                "observations_sha256": b_row[3],
                "coverage_match": bool(b_row[4]),
                "total_rows": int(b_row[5]),
                "valid_rows": int(b_row[6]),
                "rejected_rows": int(b_row[7]),
                "imported_at": b_row[8],
            })

    # Apply filters for F8 table cleanly
    filtered_series = []
    for row in series_rows:
        if source_filter and source_filter.lower() not in f"{row['source']} {row['source_key']}".lower():
            continue
        if series_filter and series_filter.lower() not in row["series_id"].lower():
            continue
        if quality_filter and quality_filter.upper() != str(row["quality_disposition"]).upper():
            continue
        if not _row_matches_year(row.get("min_date"), row.get("max_date"), year_filter):
            continue
        filtered_series.append(row)

    # Independent per-source summary cards (so one source success never paints unrelated sources green!)
    source_catalog = [
        ("upstox_market", "Upstox OHLCV Equities & Indices", "VERIFIED_IF_PRESENT"),
        ("macro_fred_yahoo", "Daily Macro & Cross-Asset (FRED / Yahoo)", "VERIFIED_IF_PRESENT"),
        ("nse_cash_activity", "NSE Official FII/DII Daily Cash (INR Cr)", "REQUIRES_DAILY_CASH"),
        ("nse_fao_participant_oi", "NSE F&O Participant OI (Contracts)", "DERIVATIVES_ONLY"),
        ("nse_fo_bhavcopy", "NSE UDiFF F&O BhavCopy OI", "VERIFIED_IF_PRESENT"),
        ("nse_delivery_daily", "NSE Security Delivery Daily", "VERIFIED_IF_PRESENT"),
        ("bis_policy_rate", "BIS India Policy Rate (WS_CBPOL D.IN)", "REFERENCE_PACK"),
        ("fred_oecd_india_rates", "OECD/FRED India Yield & Call Money", "REFERENCE_PACK"),
        ("moneycontrol_monthly_cash", "Moneycontrol Monthly Cash (Reference Only)", "REFERENCE_PACK"),
        ("nse_index_valuations", "NSE Indices P/E, P/B, DivYield", "REFERENCE_PACK"),
        ("world_bank_annual", "World Bank India Annual Macro (WDI)", "REFERENCE_PACK"),
    ]
    sources_summary: list[dict[str, Any]] = []
    for s_key, s_label, s_kind in source_catalog:
        matching = [r for r in series_rows if r["source_key"] == s_key]
        if not matching:
            st_lbl = "NEEDS DATA"
            tot_valid = 0
            min_d, max_d, last_r = None, None, None
        else:
            tot_valid = sum(r["valid_count"] for r in matching)
            mins = [r["min_date"] for r in matching if r.get("min_date")]
            maxs = [r["max_date"] for r in matching if r.get("max_date")]
            rems = [r["last_refresh"] for r in matching if r.get("last_refresh")]
            min_d = min(mins) if mins else None
            max_d = max(maxs) if maxs else None
            last_r = max(rems) if rems else None
            has_valid = any(r["quality_disposition"] == "VALID" for r in matching)
            if has_valid:
                st_lbl = "VERIFIED" if s_key != "nse_fao_participant_oi" else "VERIFIED_CONTRACTS"
            else:
                st_lbl = "REFERENCE_ONLY"
        sources_summary.append({
            "source_key": s_key,
            "label": s_label,
            "kind": s_kind,
            "status": st_lbl,
            "series_count": len(matching),
            "total_rows": tot_valid,
            "min_date": min_d,
            "max_date": max_d,
            "last_refresh": last_r,
            "can_refresh": s_key in (
                "upstox_market",
                "macro_fred_yahoo",
                "nse_cash_activity",
                "nse_fao_participant_oi",
                "nse_fo_bhavcopy",
                "nse_delivery_daily",
                "fred_oecd_india_rates",
                "bis_policy_rate",
                "nse_index_valuations",
            ),
        })

    return {
        "series": filtered_series,
        "total_series_count": len(series_rows),
        "sources": sources_summary,
        "bundles": bundles,
        "capabilities": caps,
        "fii_dii_unit_integrity": {
            "daily_cash_rows": sum(r["valid_count"] for r in series_rows if r["source_key"] == "nse_cash_activity"),
            "monthly_reference_rows": sum(r["valid_count"] for r in series_rows if r["source_key"] == "moneycontrol_monthly_cash"),
            "derivatives_contract_rows": sum(r["valid_count"] for r in series_rows if r["source_key"] == "nse_fao_participant_oi"),
            "cash_unit": "INR crore",
            "derivatives_unit": "contracts",
        },
    }


def get_series_samples(
    series_id: str,
    *,
    year: int | None = None,
    limit: int = 25,
    root: Path | None = None,
) -> dict[str, Any]:
    """Return concrete sample observations for inspect/audit views in F8 Data & Calendars."""
    lim = max(1, min(int(limit), 200))
    sid = series_id.strip()
    yr_str = str(year) if year is not None else None
    rows: list[dict[str, Any]] = []

    with connect(root) as db:
        if sid.startswith("NIFTY_") and sid.endswith("_VALUATIONS") or sid.startswith("NIFTY ") or sid.endswith(("_PE", "_PB", "_DIV_YIELD")):
            idx_name = sid.replace("_VALUATIONS", "").replace("_", " ")
            if idx_name.endswith((" PE", " PB", " DIV YIELD")):
                pair = _map_index_valuation_key(sid)
                if pair:
                    idx_name = pair[0]
            where_y = "AND session_date LIKE ?" if yr_str else ""
            params = [idx_name] + ([f"{yr_str}-%"] if yr_str else []) + [lim]
            for r in db.execute(
                f"SELECT session_date, pe, pb, div_yield, frequency, source, vintage_id, quality_disposition FROM index_valuations WHERE index_name = ? {where_y} ORDER BY session_date DESC LIMIT ?",
                params,
            ).fetchall():
                rows.append({
                    "date": r[0],
                    "pe_times": r[1],
                    "pb_times": r[2],
                    "div_yield_pct": r[3],
                    "frequency": r[4],
                    "source": r[5],
                    "vintage_id": r[6],
                    "quality_disposition": r[7],
                })
        elif sid.startswith("FII_DII_CASH") or sid.startswith("CASH_"):
            where_parts = []
            params: list[Any] = []
            if "MONTHLY" in sid or sid.startswith("CASH_"):
                where_parts.append("frequency = 'monthly'")
            elif "DAILY" in sid:
                where_parts.append("frequency = 'daily'")
            if yr_str:
                where_parts.append("session_date LIKE ?")
                params.append(f"{yr_str}-%")
            where_sql = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
            for r in db.execute(
                f"SELECT session_date, venue_scope, investor_category, gross_buy_cr, gross_sell_cr, net_cr, frequency, source, quality_disposition, available_at FROM fii_dii_cash_flows {where_sql} ORDER BY session_date DESC, investor_category LIMIT ?",
                [*params, lim],
            ).fetchall():
                rows.append({
                    "date": r[0],
                    "venue_scope": r[1],
                    "investor_category": r[2],
                    "gross_buy_cr": r[3],
                    "gross_sell_cr": r[4],
                    "net_cr": r[5],
                    "frequency": r[6],
                    "source": r[7],
                    "quality_disposition": r[8],
                    "available_at": r[9],
                })
        elif sid == "FNO_PARTICIPANT_OI":
            where_y = "WHERE session_date LIKE ?" if yr_str else ""
            params = ([f"{yr_str}-%"] if yr_str else []) + [lim]
            for r in db.execute(
                f"SELECT session_date, participant, instrument_category, long_contracts, short_contracts, net_contracts, unit, available_at, source FROM fno_participant_positions {where_y} ORDER BY session_date DESC, participant LIMIT ?",
                params,
            ).fetchall():
                rows.append({
                    "date": r[0],
                    "participant": r[1],
                    "instrument_category": r[2],
                    "long_contracts": r[3],
                    "short_contracts": r[4],
                    "net_contracts": r[5],
                    "unit": r[6],
                    "available_at": r[7],
                    "source": r[8],
                })
        else:
            where_y = "AND observation_date LIKE ?" if yr_str else ""
            params = [sid] + ([f"{yr_str}-%"] if yr_str else []) + [lim]
            obs_rows = db.execute(
                f"SELECT observation_date, value, unit, frequency, source, vintage_id, available_at, quality_disposition, regime_notes FROM macro_observations WHERE series_id = ? {where_y} ORDER BY observation_date DESC LIMIT ?",
                params,
            ).fetchall()
            if obs_rows:
                for r in obs_rows:
                    v_clean = r[1] if (r[1] is not None and math.isfinite(float(r[1]))) else None
                    rows.append({
                        "date": r[0],
                        "value": v_clean,
                        "unit": r[2],
                        "frequency": r[3],
                        "source": r[4],
                        "vintage_id": r[5],
                        "available_at": r[6],
                        "quality_disposition": r[7],
                        "notes": r[8],
                    })
            else:
                where_ym = "AND date LIKE ?" if yr_str else ""
                m_params = [sid] + ([f"{yr_str}-%"] if yr_str else []) + [lim]
                for r in db.execute(
                    f"SELECT date, value, available_at, source FROM macro_series WHERE series_id = ? {where_ym} ORDER BY date DESC LIMIT ?",
                    m_params,
                ).fetchall():
                    rows.append({
                        "date": r[0],
                        "value": r[1],
                        "unit": "series_native",
                        "frequency": "daily",
                        "source": r[3],
                        "vintage_id": "live_macro_sync",
                        "available_at": r[2],
                        "quality_disposition": "VALID",
                    })
    return {"series_id": sid, "year": year, "count": len(rows), "samples": rows}


def fetch_incremental_fred_india_macro(
    *,
    series_filter: tuple[str, ...] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Incrementally fetch OECD/FRED Indian rates CSVs with content-type, empty-body, and atomic partial checks."""
    import httpx

    targets = [
        ("INDIRLTLT01STM", "https://fred.stlouisfed.org/graph/fredgraph.csv?id=INDIRLTLT01STM", "OECD via FRED (INDIRLTLT01STM)", "percent", "monthly", "Yield (% p.a.); NOT total return."),
        ("IRSTCI01INM156N", "https://fred.stlouisfed.org/graph/fredgraph.csv?id=IRSTCI01INM156N", "OECD via FRED (IRSTCI01INM156N)", "percent", "monthly", "Overnight call money rate (% p.a.)."),
    ]
    if series_filter:
        fset = {s.upper() for s in series_filter}
        targets = [t for t in targets if t[0].upper() in fset]

    now_iso = datetime.now(UTC).isoformat()
    results: dict[str, Any] = {}
    succeeded = 0
    failed = 0

    for sid, url, src_name, unit, freq, note in targets:
        try:
            with httpx.Client(timeout=20.0, follow_redirects=True) as client:
                resp = client.get(url)
            if resp.status_code != 200 or not resp.content.strip():
                raise ValueError(f"HTTP {resp.status_code} or empty payload from {url}")
            ctype = str(resp.headers.get("content-type", "")).lower()
            if "html" in ctype:
                raise ValueError(f"Unexpected HTML content-type from {url}: {ctype}")
            raw_sha = _sha256(resp.content)
            text = resp.text
            reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames or len(reader.fieldnames) < 2:
                raise ValueError(f"Malformed CSV schema from {url}")
            d_col, v_col = reader.fieldnames[0], reader.fieldnames[1]
            batch: list[tuple[Any, ...]] = []
            valid_c, rej_c = 0, 0
            latest_obs = ""
            for row in reader:
                obs_d = str(row.get(d_col) or "").strip()
                val_s = str(row.get(v_col) or "").strip()
                if not obs_d or val_s in ("", "."):
                    rej_c += 1
                    continue
                try:
                    date.fromisoformat(obs_d)
                    val_f = float(val_s)
                    if not math.isfinite(val_f):
                        raise ValueError("non_finite")
                except ValueError:
                    rej_c += 1
                    continue
                p_s, p_e = _month_bounds(obs_d)
                if obs_d > latest_obs:
                    latest_obs = obs_d
                batch.append((
                    sid, obs_d, p_s, p_e, obs_d, val_f, unit, freq, "", "final",
                    src_name, sid, url, "INDIA", None, now_iso, now_iso, None,
                    f"fred_live_{now_iso[:10]}_{raw_sha[:10]}", raw_sha,
                    "unverified_release_time", "REFERENCE_ONLY", note,
                ))
                valid_c += 1
            if not batch:
                raise ValueError(f"Zero usable numeric rows in {url}")
            inserted_c = 0
            with connect(root) as db:
                db.execute("BEGIN TRANSACTION")
                try:
                    existing_vals = {
                        str(r[0]): float(r[1])
                        for r in db.execute(
                            "SELECT observation_date, value FROM macro_observations WHERE series_id = ? ORDER BY fetched_at ASC",
                            [sid],
                        ).fetchall()
                        if r[1] is not None
                    }
                    new_batch = [
                        b for b in batch
                        if b[1] not in existing_vals or abs(existing_vals[b[1]] - float(b[5])) > 1e-9
                    ]
                    if new_batch:
                        db.executemany(
                            "INSERT OR IGNORE INTO macro_observations VALUES (" + ",".join(["?"] * 23) + ")",
                            new_batch,
                        )
                        inserted_c = len(new_batch)
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise
            results[sid] = {
                "status": "ok",
                "valid": valid_c,
                "inserted": inserted_c,
                "rejected": rej_c,
                "latest_observation": latest_obs or None,
                "raw_sha256": raw_sha,
            }
            succeeded += 1
        except Exception as exc:
            results[sid] = {"status": "failed", "error": str(exc), "retryable": True}
            failed += 1

    if succeeded > 0:
        record_data_revision("fred_oecd_india_rates", "incremental_fetch", results, root=root)
    overall = "ok" if failed == 0 else ("partial" if succeeded > 0 else "failed")
    return {"status": overall, "succeeded": succeeded, "failed": failed, "series": results}
