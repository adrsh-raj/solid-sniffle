"""Locked final holdout registry persisted in DuckDB across restarts & workspaces."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from ..data_layer.store import connect


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def ensure_holdout_registered(
    dataset_id: str,
    bars: pd.DataFrame | None = None,
    *,
    holdout_fraction: float = 0.20,
    root: Path | None = None,
) -> dict[str, Any]:
    """Ensure dataset has an immutable locked chronological holdout cutoff recorded in DuckDB."""
    with connect(root) as db:
        row = db.execute(
            """
            SELECT dataset_id, cutoff_date, holdout_fraction, locked, unlock_count,
                   last_unlocked_at, last_unlocked_by, last_reason, created_at
            FROM holdout_registry WHERE dataset_id = ?
            """,
            [dataset_id],
        ).fetchone()
        if row:
            return {
                "dataset_id": row[0],
                "cutoff_date": row[1],
                "holdout_fraction": row[2],
                "locked": bool(row[3]),
                "unlock_count": int(row[4]),
                "holdout_used_badge": f"HOLDOUT USED {int(row[4])} TIMES" if int(row[4]) > 0 else "HOLDOUT LOCKED",
                "last_unlocked_at": row[5],
                "last_unlocked_by": row[6],
                "last_reason": row[7],
                "created_at": row[8],
            }

        if bars is None or bars.empty or "timestamp" not in bars.columns:
            raise ValueError("Cannot initialize holdout cutoff without bars timestamps")
        dates = sorted(pd.to_datetime(bars["timestamp"]).unique())
        cut_idx = max(1, min(len(dates) - 1, int(len(dates) * (1.0 - holdout_fraction))))
        cutoff_iso = pd.Timestamp(dates[cut_idx]).isoformat()
        now = _now_iso()
        db.execute(
            "INSERT INTO holdout_registry VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [dataset_id, cutoff_iso, float(holdout_fraction), True, 0, None, None, None, now],
        )
        return {
            "dataset_id": dataset_id,
            "cutoff_date": cutoff_iso,
            "holdout_fraction": float(holdout_fraction),
            "locked": True,
            "unlock_count": 0,
            "holdout_used_badge": "HOLDOUT LOCKED",
            "last_unlocked_at": None,
            "last_unlocked_by": None,
            "last_reason": None,
            "created_at": now,
        }


def get_holdout_status(dataset_id: str, root: Path | None = None) -> dict[str, Any]:
    with connect(root) as db:
        row = db.execute(
            """
            SELECT dataset_id, cutoff_date, holdout_fraction, locked, unlock_count,
                   last_unlocked_at, last_unlocked_by, last_reason, created_at
            FROM holdout_registry WHERE dataset_id = ?
            """,
            [dataset_id],
        ).fetchone()
    if not row:
        return {
            "dataset_id": dataset_id,
            "registered": False,
            "locked": True,
            "unlock_count": 0,
            "holdout_used_badge": "HOLDOUT LOCKED (UNINITIALIZED)",
        }
    return {
        "dataset_id": row[0],
        "registered": True,
        "cutoff_date": row[1],
        "holdout_fraction": row[2],
        "locked": bool(row[3]),
        "unlock_count": int(row[4]),
        "holdout_used_badge": f"HOLDOUT USED {int(row[4])} TIMES" if int(row[4]) > 0 else "HOLDOUT LOCKED",
        "last_unlocked_at": row[5],
        "last_unlocked_by": row[6],
        "last_reason": row[7],
        "created_at": row[8],
    }


def unlock_holdout(
    dataset_id: str,
    *,
    reviewer: str,
    reason: str,
    bars: pd.DataFrame | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Explicit logged action unlocking holdout and incrementing contamination counter."""
    if not reason or len(reason.strip()) < 5:
        raise ValueError("Holdout unlock requires a non-empty justification (>= 5 chars)")
    ensure_holdout_registered(dataset_id, bars=bars, root=root)
    now = _now_iso()
    with connect(root) as db:
        db.execute(
            """
            UPDATE holdout_registry
            SET locked = FALSE,
                unlock_count = unlock_count + 1,
                last_unlocked_at = ?,
                last_unlocked_by = ?,
                last_reason = ?
            WHERE dataset_id = ?
            """,
            [now, reviewer, reason.strip(), dataset_id],
        )
        db.execute(
            "INSERT INTO audit_log(event_type, payload_json, created_at) VALUES (?, ?, ?)",
            [
                "HOLDOUT_UNLOCK",
                json.dumps({"dataset_id": dataset_id, "reviewer": reviewer, "reason": reason.strip()}),
                now,
            ],
        )
    return get_holdout_status(dataset_id, root=root)


def slice_excluding_holdout(
    dataset_id: str,
    bars: pd.DataFrame,
    *,
    include_holdout: bool = False,
    root: Path | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Enforce holdout access gate: block holdout dates unless explicitly unlocked in DB."""
    status = ensure_holdout_registered(dataset_id, bars=bars, root=root)
    cutoff = pd.Timestamp(status["cutoff_date"])
    ts = pd.to_datetime(bars["timestamp"])

    if include_holdout:
        if status["locked"]:
            raise ValueError(
                f"HOLDOUT LOCKED for dataset {dataset_id} (cutoff={status['cutoff_date']}). "
                "Unlock explicitly via POST /api/validation/holdout/unlock with reviewer & justification before testing."
            )
        return bars.copy(), status

    dev_bars = bars.loc[ts < cutoff].copy().reset_index(drop=True)
    return dev_bars, status
