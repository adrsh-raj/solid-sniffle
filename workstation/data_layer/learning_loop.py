"""Feedback corrections, review gate, leakage-safe training export, reproducible eval baseline, and 4-event learning ledger."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

from .ask_quantdesk import validate_entity_attribution
from .research_catalog import build_workspace_catalog
from .research_statistics import compare_series
from .store import connect, get_root

ALLOWED_FEEDBACK_CATEGORIES = (
    "series_selection",
    "tool_args",
    "insufficient_data",
    "entity_role",
    "grounded_hypothesis",
)


def _normalize_duplicate_group(text: str) -> str:
    """Group near-duplicate paraphrases cleanly so training and held-out splits never share paraphrases."""
    toks = re.findall(r"[a-z0-9]{3,}", str(text or "").lower())
    stop = {
        "the", "and", "for", "with", "between", "kya", "hai", "aur", "ke", "beech", "mein",
        "check", "karo", "relation", "could", "there", "also", "role", "what", "how", "does",
    }
    core = sorted({t for t in toks if t not in stop})[:6]
    key = "|".join(core) if core else "misc"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def _default_split_for_group(dup_group: str, category: str) -> str:
    """Deterministically assign ~25% of paraphrase groups to held_out (keeping near-duplicates together)."""
    h = int(hashlib.sha256(f"{dup_group}:{category}".encode("utf-8")).hexdigest()[:8], 16)
    return "held_out" if (h % 4 == 0) else "train"


def record_learning_event(
    event_type: str,
    details: dict[str, Any],
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    resolved_root = Path(root) if root is not None else get_root()
    ev = {
        "event_id": f"le_{uuid.uuid4().hex[:12]}",
        "event_type": event_type,
        "details": details,
        "created_at": datetime.now(UTC).isoformat(),
    }

    def _ins(conn: duckdb.DuckDBPyConnection) -> None:
        conn.execute(
            "INSERT INTO learning_events VALUES (?, ?, ?, ?)",
            [ev["event_id"], event_type, json.dumps(details, default=str), ev["created_at"]],
        )

    if db is not None:
        _ins(db)
    else:
        with connect(resolved_root) as conn:
            _ins(conn)
    return ev


def submit_feedback(
    *,
    run_id: str,
    disputed_claim: str,
    expected_correction: str,
    evidence_ref: str = "",
    category: str = "entity_role",
    question: str = "",
    model_version: str = "qwen3:4b",
    force_split: str | None = None,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Capture user correction in `pending_review` state. Never auto-approves or updates weights."""
    resolved_root = Path(root) if root is not None else get_root()
    cat = category if category in ALLOWED_FEEDBACK_CATEGORIES else "grounded_hypothesis"
    claim_s = str(disputed_claim or "").strip()
    corr_s = str(expected_correction or "").strip()
    if not claim_s or not corr_s:
        raise ValueError("Both disputed_claim and expected_correction are required.")

    dup_group = _normalize_duplicate_group(question or claim_s)
    split = force_split if force_split in ("train", "held_out") else _default_split_for_group(dup_group, cat)
    fid = f"fb_{uuid.uuid4().hex[:12]}"
    now_iso = datetime.now(UTC).isoformat()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        # Keep existing paraphrase group split consistent across duplicate/near-duplicate submissions
        existing = conn.execute(
            "SELECT split FROM research_feedback WHERE duplicate_group = ? LIMIT 1",
            [dup_group],
        ).fetchone()
        eff_split = str(existing[0]) if existing and force_split is None else split
        conn.execute(
            """
            INSERT INTO research_feedback VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                fid,
                run_id,
                claim_s,
                corr_s,
                str(evidence_ref or ""),
                cat,
                str(question or ""),
                str(model_version or "qwen3:4b"),
                "pending_review",
                None,
                None,
                eff_split,
                dup_group,
                now_iso,
                None,
            ],
        )
        return {
            "feedback_id": fid,
            "run_id": run_id,
            "disputed_claim": claim_s,
            "expected_correction": corr_s,
            "evidence_ref": str(evidence_ref or ""),
            "category": cat,
            "question": str(question or ""),
            "model_version": str(model_version or "qwen3:4b"),
            "review_state": "pending_review",
            "split": eff_split,
            "duplicate_group": dup_group,
            "submitted_at": now_iso,
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)


def review_feedback(
    feedback_id: str,
    decision: str,
    *,
    reviewer_role: str = "analyst",
    review_notes: str = "",
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Explicit human/analyst review gate. Rejects model self-approval cleanly."""
    resolved_root = Path(root) if root is not None else get_root()
    dec = decision.strip().lower()
    if dec not in ("approved", "rejected"):
        raise ValueError("decision must be 'approved' or 'rejected'")
    rev_clean = str(reviewer_role or "").strip().lower()
    if not rev_clean or any(tok in rev_clean for tok in ("model", "qwen", "llm", "ollama", "auto_self")):
        raise PermissionError("Model/LLM cannot approve its own correction; an explicit analyst/human reviewer is required.")

    now_iso = datetime.now(UTC).isoformat()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT feedback_id, run_id, disputed_claim, expected_correction, evidence_ref,
                   category, question, model_version, split, duplicate_group
            FROM research_feedback
            WHERE feedback_id = ?
            """,
            [feedback_id],
        ).fetchone()
        if not row:
            raise KeyError(f"Feedback ID {feedback_id} not found")
        conn.execute(
            """
            UPDATE research_feedback
            SET review_state = ?, reviewer_role = ?, review_notes = ?, reviewed_at = ?
            WHERE feedback_id = ?
            """,
            [dec, rev_clean, str(review_notes or ""), now_iso, feedback_id],
        )
        ex_id: str | None = None
        if dec == "approved":
            ex_id = f"ex_{uuid.uuid4().hex[:12]}"
            ideal = {
                "category": row[5],
                "target_correction": row[3],
                "avoid_claim": row[2],
                "evidence_ref": row[4],
                "rule": "Use explicit entity roles and verified series units/timing only.",
            }
            conn.execute(
                """
                INSERT OR REPLACE INTO training_examples VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ex_id,
                    feedback_id,
                    row[5],
                    row[6] or row[2],
                    json.dumps(ideal),
                    row[4],
                    row[8],
                    row[9],
                    rev_clean,
                    0,
                    now_iso,
                    None,
                ],
            )
        record_learning_event(
            "correction_reviewed",
            {"feedback_id": feedback_id, "decision": dec, "reviewer_role": rev_clean, "split": row[8]},
            db=conn,
            root=resolved_root,
        )
        return {
            "feedback_id": feedback_id,
            "review_state": dec,
            "reviewer_role": rev_clean,
            "split": row[8],
            "training_example_id": ex_id,
            "reviewed_at": now_iso,
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)


def export_approved_training_examples(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Export strictly `approved` AND `split='train'` training examples into private-data JSONL (never held_out or pending)."""
    resolved_root = Path(root) if root is not None else get_root()
    exp_dir = resolved_root / "learning_exports"
    exp_dir.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.now(UTC).isoformat()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        counts_row = conn.execute(
            """
            SELECT
              SUM(CASE WHEN review_state = 'pending_review' THEN 1 ELSE 0 END),
              SUM(CASE WHEN review_state = 'rejected' THEN 1 ELSE 0 END),
              SUM(CASE WHEN review_state = 'approved' AND split = 'held_out' THEN 1 ELSE 0 END)
            FROM research_feedback
            """
        ).fetchone()
        excl_pending = int(counts_row[0] or 0) if counts_row else 0
        excl_rejected = int(counts_row[1] or 0) if counts_row else 0
        excl_held_out = int(counts_row[2] or 0) if counts_row else 0

        rows = conn.execute(
            """
            SELECT e.example_id, e.feedback_id, e.category, e.prompt, e.ideal_response_json,
                   e.evidence_ref, e.split, e.duplicate_group, e.approved_by
            FROM training_examples e
            INNER JOIN research_feedback f ON e.feedback_id = f.feedback_id
            WHERE f.review_state = 'approved' AND e.split = 'train'
            ORDER BY e.created_at ASC
            """
        ).fetchall()

        records: list[dict[str, Any]] = []
        seen_ids: list[str] = []
        for r in rows:
            seen_ids.append(r[0])
            records.append({
                "example_id": r[0],
                "feedback_id": r[1],
                "category": r[2],
                "prompt": r[3],
                "ideal_response": json.loads(r[4]) if r[4] else {},
                "evidence_ref": r[5],
                "split": r[6],
                "duplicate_group": r[7],
                "approved_by": r[8],
            })

        export_id = f"exp_{uuid.uuid4().hex[:10]}"
        out_path = exp_dir / f"{export_id}_approved_train.jsonl"
        body = "\n".join(json.dumps(rec, ensure_ascii=False) for rec in records) + ("\n" if records else "")
        out_path.write_text(body, encoding="utf-8")
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()

        for ex_id in seen_ids:
            conn.execute(
                "UPDATE training_examples SET exported_count = COALESCE(exported_count, 0) + 1, last_exported_at = ? WHERE example_id = ?",
                [now_iso, ex_id],
            )
        record_learning_event(
            "training_example_exported",
            {
                "export_id": export_id,
                "exported_count": len(records),
                "excluded_pending": excl_pending,
                "excluded_rejected": excl_rejected,
                "excluded_held_out": excl_held_out,
                "sha256": sha,
            },
            db=conn,
            root=resolved_root,
        )
        return {
            "export_id": export_id,
            "exported_count": len(records),
            "excluded_pending": excl_pending,
            "excluded_rejected": excl_rejected,
            "excluded_held_out": excl_held_out,
            "file_path": str(out_path),
            "sha256": sha,
            "records": records,
            "model_weights_updated": False,
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)


def evaluate_learning_baseline(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Run reproducible held-out baseline evaluation across target reasoning/validation categories."""
    from .research_explorer import resolve_research_plan, explore_research_question

    resolved_root = Path(root) if root is not None else get_root()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        cat = build_workspace_catalog(db=conn, root=resolved_root)
        cases = [
            {
                "id": "cat_flagship_fpi_comm_fx",
                "category": "series_selection",
                "split": "held_out",
                "question": "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
                "check": lambda: (
                    "FPI_CASH_DAILY_NSDL" in resolve_research_plan(
                        "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
                        cat,
                    )["selected_series"]
                    and "BRENT_ICE_CONT" in resolve_research_plan(
                        "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
                        cat,
                    )["selected_series"]
                    and "GOLD_COMEX_USD" in resolve_research_plan(
                        "FII selling aur commodities ke beech koi relation hai? Crude aur gold check karo. Rupee ka bhi role ho sakta hai?",
                        cat,
                    )["selected_series"]
                ),
            },
            {
                "id": "cat_second_pair_crude_fx",
                "category": "tool_args",
                "split": "held_out",
                "question": "What is the relationship between Brent crude oil and USD/INR exchange rate?",
                "check": lambda: (
                    resolve_research_plan(
                        "What is the relationship between Brent crude oil and USD/INR exchange rate?",
                        cat,
                    )["pair_mode"] is True
                ),
            },
            {
                "id": "entity_role_reject_nifty_selling",
                "category": "entity_role",
                "split": "held_out",
                "question": "Detect Nifty 50 assigned selling role",
                "check": lambda: validate_entity_attribution(
                    "NSE_INDEX|Nifty 50 had 14 selling days between Oct 1 and Oct 30."
                ) is not None and validate_entity_attribution(
                    "FPIs had 14 net-outflow days while Nifty 50 supplied the index return."
                ) is None,
            },
            {
                "id": "insufficient_data_unsupported_bitcoin",
                "category": "insufficient_data",
                "split": "held_out",
                "question": "Does Bitcoin correlate with FPI flows?",
                "check": lambda: explore_research_question(
                    "Does Bitcoin correlate with FPI flows?", db=conn, root=resolved_root
                )["status"] in ("unsupported", "insufficient_data"),
            },
            {
                "id": "grounded_untested_hypothesis_edge",
                "category": "grounded_hypothesis",
                "split": "held_out",
                "question": "Check FPI flows, Brent crude, Gold, USD/INR hypotheses",
                "check": lambda: any(
                    e.get("status") == "untested"
                    for e in explore_research_question(
                        "FII selling aur commodities ke beech relation check karo, crude gold aur rupee",
                        db=conn,
                        root=resolved_root,
                    ).get("graph", {}).get("edges", [])
                ),
            },
        ]

        failure_counts: dict[str, int] = {k: 0 for k in ALLOWED_FEEDBACK_CATEGORIES}
        results: list[dict[str, Any]] = []
        passed = 0
        for c in cases:
            ok = False
            err = None
            try:
                ok = bool(c["check"]())
            except Exception as exc:
                ok = False
                err = f"{type(exc).__name__}: {exc}"
            if ok:
                passed += 1
            else:
                failure_counts[c["category"]] = failure_counts.get(c["category"], 0) + 1
            results.append({"id": c["id"], "category": c["category"], "split": c["split"], "passed": ok, "error": err})

        eval_id = f"eval_{uuid.uuid4().hex[:10]}"
        now_iso = datetime.now(UTC).isoformat()
        metrics = {
            "pass_rate_pct": round(100.0 * passed / len(cases), 2),
            "cases": results,
            "model_weights_updated": False,
        }
        conn.execute(
            "INSERT INTO eval_baselines VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                eval_id,
                "quantdesk_research_held_out_v1",
                "deterministic_plan_validator+qwen3:4b_guarded",
                len(cases),
                passed,
                json.dumps(failure_counts),
                json.dumps(metrics),
                "held_out",
                now_iso,
            ],
        )
        return {
            "eval_id": eval_id,
            "suite_name": "quantdesk_research_held_out_v1",
            "total_cases": len(cases),
            "passed_cases": passed,
            "pass_rate_pct": metrics["pass_rate_pct"],
            "failure_counts_by_category": failure_counts,
            "cases": results,
            "model_weights_updated": False,
            "created_at": now_iso,
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)


def get_learning_status(
    *,
    db: duckdb.DuckDBPyConnection | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Return explicit 4-event learning ledger: knowledge_refreshed, correction_reviewed, training_example_exported, model_weights_updated."""
    resolved_root = Path(root) if root is not None else get_root()

    def _run(conn: duckdb.DuckDBPyConnection) -> dict[str, Any]:
        fb_rows = conn.execute(
            """
            SELECT feedback_id, run_id, disputed_claim, expected_correction, evidence_ref,
                   category, question, review_state, reviewer_role, split, submitted_at, reviewed_at
            FROM research_feedback
            ORDER BY submitted_at DESC
            LIMIT 30
            """
        ).fetchall()
        cols = (
            "feedback_id", "run_id", "disputed_claim", "expected_correction", "evidence_ref",
            "category", "question", "review_state", "reviewer_role", "split", "submitted_at", "reviewed_at",
        )
        feedback_items = [dict(zip(cols, r)) for r in fb_rows]

        ev_rows = conn.execute(
            "SELECT event_type, COUNT(*), MAX(created_at) FROM learning_events GROUP BY event_type"
        ).fetchall()
        ev_map = {str(r[0]): {"count": int(r[1]), "last_at": r[2]} for r in ev_rows}

        # Check live catalog & feed freshness without conflating it with weight training
        sched_ok = conn.execute(
            "SELECT MAX(last_success_at) FROM feed_sync_state WHERE status IN ('OK', 'PARTIAL')"
        ).fetchone()
        latest_obs_at = sched_ok[0] if sched_ok else None
        runs_cnt = int(conn.execute("SELECT COUNT(*) FROM research_runs").fetchone()[0] or 0)
        ex_cnt = int(conn.execute("SELECT COUNT(*) FROM training_examples").fetchone()[0] or 0)
        last_eval = conn.execute(
            "SELECT eval_id, passed_cases, total_cases, failure_counts_json, created_at FROM eval_baselines ORDER BY created_at DESC LIMIT 1"
        ).fetchone()

        return {
            "four_distinct_events": {
                "knowledge_refreshed": {
                    "occurred": bool(latest_obs_at),
                    "latest_feed_success_at": latest_obs_at,
                    "indexed_research_runs": runs_cnt,
                    "note": "New workspace observations are immediately queried by the next run without retraining weights.",
                },
                "correction_reviewed": {
                    "occurred": "correction_reviewed" in ev_map,
                    "count": ev_map.get("correction_reviewed", {}).get("count", 0),
                    "last_at": ev_map.get("correction_reviewed", {}).get("last_at"),
                },
                "training_example_exported": {
                    "occurred": "training_example_exported" in ev_map,
                    "count": ev_map.get("training_example_exported", {}).get("count", 0),
                    "last_at": ev_map.get("training_example_exported", {}).get("last_at"),
                    "approved_examples_total": ex_cnt,
                },
                "model_weights_updated": {
                    "occurred": "model_weights_updated" in ev_map,
                    "count": ev_map.get("model_weights_updated", {}).get("count", 0),
                    "last_at": ev_map.get("model_weights_updated", {}).get("last_at"),
                    "note": "Offline LoRA adapter promotion only via workstation/scripts/eval_candidate_adapter.py after held-out evaluation.",
                },
            },
            "feedback_items": feedback_items,
            "latest_baseline_eval": (
                {
                    "eval_id": last_eval[0],
                    "passed_cases": int(last_eval[1]),
                    "total_cases": int(last_eval[2]),
                    "failure_counts": json.loads(last_eval[3]) if last_eval[3] else {},
                    "created_at": last_eval[4],
                }
                if last_eval
                else None
            ),
        }

    if db is not None:
        return _run(db)
    with connect(resolved_root) as conn:
        return _run(conn)
