"""Canonical IST bars, immutable snapshots and local research catalog."""
from __future__ import annotations

import io
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .data_layer.pit import query_bars_as_of
from .data_layer.quality import CORE_FIELDS, OPTIONAL_FIELDS, validate_and_inspect_bars
from .data_layer.store import (
    connect,
    current_code_version,
    digest_bytes,
    get_root,
    save_raw_receipt,
    write_partitioned_snapshot,
)

ROOT = Path(os.getenv("QUANTDESK_HOME", "private-data/workstation"))
FIELDS = CORE_FIELDS
OPTIONAL = OPTIONAL_FIELDS


def digest(value: bytes) -> str:
    return digest_bytes(value)


def database():
    return connect(ROOT)


def read_upload(name: str, raw: bytes) -> pd.DataFrame:
    buf = io.BytesIO(raw)
    if name.lower().endswith(".csv"):
        return pd.read_csv(buf)
    if name.lower().endswith(".parquet"):
        return pd.read_parquet(buf)
    raise ValueError("Choose a CSV or Parquet file")


def snapshot(
    frame: pd.DataFrame,
    mapping: dict[str, str],
    name: str,
    adjustment: str,
    synthetic: bool = False,
    sessions: pd.DataFrame | None = None,
    *,
    provider: str = "upload",
    segment: str = "NSE_EQ",
    frequency: str = "1d",
    calendar_id: str | None = None,
    require_verified_calendar: bool = False,
    deduplicate_identical: bool = False,
    raw_sha256: str | None = None,
    scope_identity: dict[str, Any] | None = None,
    quality_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bars, quality, has_actions, has_unsupported_actions, unsupported_reasons = validate_and_inspect_bars(
        frame,
        mapping,
        adjustment,
        sessions=sessions,
        calendar_id=calendar_id,
        require_verified_calendar=require_verified_calendar,
        root=ROOT,
        deduplicate_identical=deduplicate_identical,
    )
    if quality_overrides:
        quality = {**quality, **quality_overrides}
    encoded = bars.to_csv(
        index=False, float_format="%.17g", lineterminator="\n"
    ).encode()
    identity: list[Any] = [adjustment, synthetic, digest(encoded)]
    if quality.get("calendar_hash"):
        identity.append(quality["calendar_hash"])
    if scope_identity:
        identity.append(json.dumps(scope_identity, sort_keys=True))
    key = digest(json.dumps(identity).encode())

    part_date = str(bars.timestamp.min().date()) if not bars.empty else "empty"
    paths = write_partitioned_snapshot(
        bars,
        key,
        provider=provider,
        segment=segment,
        partition_date=part_date,
        root=ROOT,
    )

    inst_ids = (
        sorted(bars["instrument_id"].astype(str).unique().tolist())
        if "instrument_id" in bars
        else sorted(bars["symbol"].astype(str).unique().tolist())
    )
    meta = {
        "id": key,
        "name": name,
        "provider": provider,
        "segment": segment,
        "kind": "synthetic" if synthetic else "historical",
        "rows": len(bars),
        "symbols": sorted(bars.symbol.unique()),
        "instrument_ids": inst_ids,
        "first": str(bars.timestamp.min()),
        "last": str(bars.timestamp.max()),
        "frequency": frequency,
        "price_basis": adjustment,
        "currency": "INR",
        "timezone": "Asia/Kolkata",
        "synthetic": synthetic,
        "adjustment": adjustment,
        "has_actions": has_actions,
        "has_unsupported_actions": has_unsupported_actions,
        "unsupported_action_reasons": unsupported_reasons,
        "has_oi": "oi" in bars and bool(bars["oi"].notna().any()),
        "has_delivery_pct": "delivery_pct" in bars and bool(bars["delivery_pct"].notna().any()),
        "calendar_id": quality.get("calendar_id"),
        "calendar_hash": quality.get("calendar_hash"),
        "scope_identity": scope_identity or {},
        "raw_sha256": raw_sha256,
        "parquet_path": paths["partition_path"],
        "code_version": current_code_version(),
        "created_at": datetime.now(UTC).isoformat(),
        "quality": quality,
    }
    with database() as db:
        db.execute(
            "INSERT INTO datasets VALUES (?,?) ON CONFLICT DO NOTHING",
            [key, json.dumps(meta)],
        )
        return json.loads(
            db.execute("SELECT meta FROM datasets WHERE id=?", [key]).fetchone()[0]
        )


def load_bars_as_of(
    dataset_id: str,
    decision_time: str | None = None,
    *,
    requested_end: str | None = None,
    symbol: str | None = None,
) -> pd.DataFrame:
    root = get_root()
    with connect(root) as db:
        row = db.execute("SELECT meta FROM datasets WHERE id=?", [dataset_id]).fetchone()
        if not row:
            raise KeyError(f"Dataset absent: {dataset_id}")
        meta = json.loads(row[0])
    parquet_file = Path(meta.get("parquet_path") or (root / f"{dataset_id}.parquet"))
    if not parquet_file.exists():
        parquet_file = root / f"{dataset_id}.parquet"
    filters = [("symbol", "=", symbol)] if symbol is not None else None
    bars = pd.read_parquet(parquet_file, filters=filters)
    if decision_time is not None:
        bars = query_bars_as_of(
            bars,
            decision_time,
            requested_end=requested_end,
            ingested_at=meta.get("created_at"),
        )
    return bars


def seed() -> dict[str, Any]:
    rng = np.random.default_rng(314159)
    dates = pd.bdate_range("2024-01-01", periods=180)
    prices = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.018, len(dates))))
    opens = np.r_[100.0, prices[:-1]] * np.exp(rng.normal(0, 0.004, len(dates)))
    frame = pd.DataFrame(
        {
            "timestamp": dates,
            "symbol": "DEMO",
            "open": opens,
            "close": prices,
            "high": np.maximum(opens, prices) * 1.006,
            "low": np.minimum(opens, prices) * 0.994,
            "volume": rng.integers(10000, 50000, len(dates)),
        }
    )
    return snapshot(
        frame,
        {k: k for k in FIELDS},
        "SYNTHETIC · Demo · seed 314159",
        "raw",
        True,
        provider="synthetic",
    )


__all__ = [
    "FIELDS",
    "OPTIONAL",
    "ROOT",
    "database",
    "digest",
    "load_bars_as_of",
    "read_upload",
    "save_raw_receipt",
    "seed",
    "snapshot",
]
