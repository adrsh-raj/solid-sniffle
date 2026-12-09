"""Persistent named research workspaces & UI panel layouts in DuckDB."""
from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..data_layer.store import connect


def save_workspace(
    *,
    name: str,
    layout: dict[str, Any],
    state: dict[str, Any],
    notes: str = "",
    workspace_id: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    wid = workspace_id or uuid.uuid4().hex[:12]
    now = datetime.now(UTC).isoformat()
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO workspaces VALUES (?, ?, ?, ?, ?, ?)",
            [wid, name.strip(), json.dumps(layout), json.dumps(state), notes, now],
        )
    return {
        "workspace_id": wid,
        "name": name.strip(),
        "layout": layout,
        "state": state,
        "notes": notes,
        "updated_at": now,
    }


def list_workspaces(root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute(
            "SELECT workspace_id, name, layout_json, state_json, notes, updated_at FROM workspaces ORDER BY updated_at DESC"
        ).fetchall()
    return [
        {
            "workspace_id": r[0],
            "name": r[1],
            "layout": json.loads(r[2]) if r[2] else {},
            "state": json.loads(r[3]) if r[3] else {},
            "notes": r[4] or "",
            "updated_at": r[5],
        }
        for r in rows
    ]


def get_workspace(workspace_id: str, root: Path | None = None) -> dict[str, Any] | None:
    with connect(root) as db:
        r = db.execute(
            "SELECT workspace_id, name, layout_json, state_json, notes, updated_at FROM workspaces WHERE workspace_id=?",
            [workspace_id],
        ).fetchone()
    if not r:
        return None
    return {
        "workspace_id": r[0],
        "name": r[1],
        "layout": json.loads(r[2]) if r[2] else {},
        "state": json.loads(r[3]) if r[3] else {},
        "notes": r[4] or "",
        "updated_at": r[5],
    }


def delete_workspace(workspace_id: str, root: Path | None = None) -> bool:
    with connect(root) as db:
        exists = db.execute("SELECT count(*) FROM workspaces WHERE workspace_id=?", [workspace_id]).fetchone()[0]
        if exists:
            db.execute("DELETE FROM workspaces WHERE workspace_id=?", [workspace_id])
        return bool(exists)
