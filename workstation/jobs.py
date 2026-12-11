"""Durable background job queue and persistent trial registry backed by DuckDB."""
from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .data_layer.store import connect

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="quantdesk-job")
_CANCEL_LOCK = threading.Lock()
_JOBS_DB_LOCK = threading.Lock()
_CANCEL_EVENTS: dict[str, threading.Event] = {}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def record_trial(
    *,
    attempt_id: str | None = None,
    config_id: str,
    run_id: str | None,
    dataset_id: str,
    strategy_id: str,
    status: str,
    seed: int | None = None,
    code_version: str = "",
    params: dict[str, Any] | None = None,
    error: str | None = None,
    root: Path | None = None,
) -> str:
    aid = attempt_id or uuid.uuid4().hex
    now = _now_iso()
    with _JOBS_DB_LOCK, connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO trial_registry VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                aid,
                config_id,
                run_id,
                dataset_id,
                strategy_id,
                status,
                seed,
                code_version,
                json.dumps(params or {}, sort_keys=True),
                error,
                now,
                now if status in ("succeeded", "failed", "cancelled") else None,
            ],
        )
        if status == "succeeded" and run_id:
            db.execute("INSERT INTO trials(run_id) VALUES (?)", [run_id])
    return aid


def list_trials(limit: int = 100, root: Path | None = None) -> dict[str, Any]:
    with connect(root) as db:
        rows = db.execute(
            """
            SELECT attempt_id, config_id, run_id, dataset_id, strategy_id, status, seed, code_version, params_json, error, created_at, finished_at
            FROM trial_registry
            ORDER BY created_at DESC
            LIMIT ?
            """,
            [limit],
        ).fetchall()
        total_attempts = db.execute("SELECT count(*) FROM trial_registry").fetchone()[0]
        distinct_configs = db.execute("SELECT count(DISTINCT config_id) FROM trial_registry").fetchone()[0]
    items = [
        {
            "attempt_id": r[0],
            "config_id": r[1],
            "run_id": r[2],
            "dataset_id": r[3],
            "strategy_id": r[4],
            "status": r[5],
            "seed": r[6],
            "code_version": r[7],
            "params": json.loads(r[8]) if r[8] else {},
            "error": r[9],
            "created_at": r[10],
            "finished_at": r[11],
        }
        for r in rows
    ]
    return {
        "total_attempts": total_attempts,
        "effective_distinct_configs": distinct_configs,
        "items": items,
    }


def recover_interrupted_jobs(root: Path | None = None) -> int:
    """Mark leftover queued/running jobs from an earlier terminated process as failed."""
    now = _now_iso()
    with _JOBS_DB_LOCK, connect(root) as db:
        count = db.execute(
            "SELECT count(*) FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchone()[0]
        if count:
            db.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    error = 'Interrupted by process restart',
                    message = 'Job interrupted before completion',
                    updated_at = ?
                WHERE status IN ('queued', 'running')
                """,
                [now],
            )
        return int(count)


def _update_job(
    job_id: str,
    *,
    status: str | None = None,
    progress: float | None = None,
    message: str | None = None,
    result_id: str | None = None,
    error: str | None = None,
    root: Path | None = None,
) -> None:
    now = _now_iso()
    with _JOBS_DB_LOCK, connect(root) as db:
        row = db.execute(
            "SELECT status, progress, message, result_id, error FROM jobs WHERE job_id=?",
            [job_id],
        ).fetchone()
        if not row:
            return
        cur_status, cur_prog, cur_msg, cur_res, cur_err = row
        # Cancelled jobs stay cancelled; never overwrite with success.
        if cur_status == "cancelled" and status == "succeeded":
            return
        db.execute(
            """
            UPDATE jobs
            SET status = ?, progress = ?, message = ?, result_id = ?, error = ?, updated_at = ?
            WHERE job_id = ?
            """,
            [
                status if status is not None else cur_status,
                progress if progress is not None else cur_prog,
                message if message is not None else cur_msg,
                result_id if result_id is not None else cur_res,
                error if error is not None else cur_err,
                now,
                job_id,
            ],
        )


def submit_job(
    kind: str,
    payload: dict[str, Any],
    worker_fn: Callable[[dict[str, Any], threading.Event, Callable[[float, str], None]], dict[str, Any]],
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex
    now = _now_iso()
    cancel_event = threading.Event()
    with _CANCEL_LOCK:
        _CANCEL_EVENTS[job_id] = cancel_event

    with _JOBS_DB_LOCK, connect(root) as db:
        db.execute(
            "INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [job_id, kind, "queued", 0.0, "Queued", json.dumps(payload), None, None, now, now],
        )

    def _runner() -> None:
        try:
            if cancel_event.is_set():
                _update_job(job_id, status="cancelled", message="Cancelled before start", root=root)
                return
            _update_job(job_id, status="running", progress=0.1, message="Running", root=root)

            def report_progress(prog: float, msg: str) -> None:
                if cancel_event.is_set():
                    raise InterruptedError("Job cancelled")
                _update_job(job_id, progress=min(max(prog, 0.0), 0.99), message=msg, root=root)

            result = worker_fn(payload, cancel_event, report_progress)
            if cancel_event.is_set():
                _update_job(job_id, status="cancelled", message="Cancelled", result_id=None, root=root)
                return
            _update_job(
                job_id,
                status="succeeded",
                progress=1.0,
                message="Completed",
                result_id=str(result.get("id", "")) or None,
                root=root,
            )
        except InterruptedError:
            _update_job(job_id, status="cancelled", message="Cancelled", result_id=None, root=root)
        except Exception as exc:  # noqa: BLE001
            _update_job(job_id, status="failed", message="Failed", error=str(exc), root=root)
        finally:
            with _CANCEL_LOCK:
                _CANCEL_EVENTS.pop(job_id, None)

    _EXECUTOR.submit(_runner)
    return get_job(job_id, root=root) or {"job_id": job_id, "status": "queued"}


def cancel_job(job_id: str, root: Path | None = None) -> dict[str, Any]:
    with _CANCEL_LOCK:
        ev = _CANCEL_EVENTS.get(job_id)
        if ev is not None:
            ev.set()
    with _JOBS_DB_LOCK, connect(root) as db:
        row = db.execute("SELECT status FROM jobs WHERE job_id=?", [job_id]).fetchone()
        if not row:
            raise KeyError(f"Unknown job: {job_id}")
        if row[0] in ("queued", "running"):
            db.execute(
                "UPDATE jobs SET status='cancelled', message='Cancellation requested', result_id=NULL, updated_at=? WHERE job_id=?",
                [_now_iso(), job_id],
            )
    return get_job(job_id, root=root) or {"job_id": job_id, "status": "cancelled"}


def get_job(job_id: str, root: Path | None = None) -> dict[str, Any] | None:
    with connect(root) as db:
        row = db.execute(
            "SELECT job_id, kind, status, progress, message, result_id, error, created_at, updated_at FROM jobs WHERE job_id=?",
            [job_id],
        ).fetchone()
    if not row:
        return None
    return {
        "job_id": row[0],
        "kind": row[1],
        "status": row[2],
        "progress": row[3],
        "message": row[4],
        "result_id": row[5],
        "error": row[6],
        "created_at": row[7],
        "updated_at": row[8],
    }


def list_jobs(limit: int = 50, root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute(
            "SELECT job_id, kind, status, progress, message, result_id, error, created_at, updated_at FROM jobs ORDER BY created_at DESC LIMIT ?",
            [limit],
        ).fetchall()
    return [
        {
            "job_id": r[0],
            "kind": r[1],
            "status": r[2],
            "progress": r[3],
            "message": r[4],
            "result_id": r[5],
            "error": r[6],
            "created_at": r[7],
            "updated_at": r[8],
        }
        for r in rows
    ]
