"""Persistent Investment Committee governance engine backed by DuckDB."""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np

from ..comparison import compute_marginal_contribution
from ..data_layer.store import connect, current_code_version
from ..signals.registry import STRATEGY_REGISTRY, get_strategy_plugin

PaperStage = Literal["RESEARCH", "INCUBATION", "PILOT", "SCALED", "RETIRED"]
PAPER_STAGES: tuple[str, ...] = ("RESEARCH", "INCUBATION", "PILOT", "SCALED")

DEFAULT_SCORECARD_WEIGHTS: dict[str, float] = {
    "signal_quality_icir": 12.0,
    "oos_consistency": 12.0,
    "deflated_sharpe": 12.0,
    "drawdown_behaviour": 10.0,
    "cost_robustness": 10.0,
    "capacity": 10.0,
    "diversification_vs_book": 10.0,
    "simplicity": 8.0,
    "economic_plausibility": 8.0,
    "data_quality": 8.0,
}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def create_preregistration(
    *,
    strategy_id: str,
    dataset_id: str,
    hypothesis: str,
    success_criteria: dict[str, Any],
    planned_trials: int,
    root: Path | None = None,
) -> dict[str, Any]:
    if not hypothesis or len(hypothesis.strip()) < 10:
        raise ValueError("Pre-registration requires an explicit economic hypothesis (>= 10 chars)")
    if planned_trials < 1:
        raise ValueError("planned_trials must be >= 1")
    pid = uuid.uuid4().hex[:14]
    locked_at = _now_iso()
    canonical = {
        "strategy_id": strategy_id,
        "dataset_id": dataset_id,
        "hypothesis": hypothesis.strip(),
        "success_criteria": success_criteria,
        "planned_trials": int(planned_trials),
    }
    lock_hash = _sha256_canonical(canonical)
    with connect(root) as db:
        db.execute(
            "INSERT INTO preregistrations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                pid,
                strategy_id,
                dataset_id,
                hypothesis.strip(),
                json.dumps(success_criteria, sort_keys=True),
                int(planned_trials),
                lock_hash,
                locked_at,
                json.dumps([]),
            ],
        )
    return {
        "prereg_id": pid,
        **canonical,
        "lock_hash": lock_hash,
        "locked_at": locked_at,
        "deviations": [],
    }


def amend_preregistration(
    prereg_id: str,
    *,
    new_hypothesis: str | None = None,
    new_success_criteria: dict[str, Any] | None = None,
    new_planned_trials: int | None = None,
    reason: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Amend mutable fields while preserving immutable original lock_hash and logging full deviation audit."""
    if not reason or len(reason.strip()) < 5:
        raise ValueError("Deviation amendment requires explicit justification (>= 5 chars)")
    with connect(root) as db:
        row = db.execute(
            """
            SELECT prereg_id, strategy_id, dataset_id, hypothesis, success_criteria_json,
                   planned_trials, lock_hash, locked_at, deviations_json
            FROM preregistrations WHERE prereg_id = ?
            """,
            [prereg_id],
        ).fetchone()
        if not row:
            raise KeyError(f"Pre-registration absent: {prereg_id}")
        old_hyp = row[3]
        old_crit = json.loads(row[4]) if row[4] else {}
        old_trials = int(row[5])
        lock_hash = row[6]
        deviations = json.loads(row[8]) if row[8] else []

        upd_hyp = new_hypothesis.strip() if new_hypothesis else old_hyp
        upd_crit = new_success_criteria if new_success_criteria is not None else old_crit
        upd_trials = int(new_planned_trials) if new_planned_trials is not None else old_trials

        deviations.append({
            "timestamp": _now_iso(),
            "reason": reason.strip(),
            "old_hypothesis": old_hyp,
            "new_hypothesis": upd_hyp,
            "old_success_criteria": old_crit,
            "new_success_criteria": upd_crit,
            "old_planned_trials": old_trials,
            "new_planned_trials": upd_trials,
        })
        db.execute(
            """
            UPDATE preregistrations
            SET hypothesis = ?, success_criteria_json = ?, planned_trials = ?, deviations_json = ?
            WHERE prereg_id = ?
            """,
            [upd_hyp, json.dumps(upd_crit, sort_keys=True), upd_trials, json.dumps(deviations), prereg_id],
        )
        return {
            "prereg_id": row[0],
            "strategy_id": row[1],
            "dataset_id": row[2],
            "hypothesis": upd_hyp,
            "success_criteria": upd_crit,
            "planned_trials": upd_trials,
            "original_lock_hash": lock_hash,
            "hash_broken": True,
            "locked_at": row[7],
            "deviations": deviations,
        }


def list_preregistrations(strategy_id: str | None = None, root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        if strategy_id:
            rows = db.execute(
                "SELECT prereg_id, strategy_id, dataset_id, hypothesis, success_criteria_json, planned_trials, lock_hash, locked_at, deviations_json FROM preregistrations WHERE strategy_id=? ORDER BY locked_at DESC",
                [strategy_id],
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT prereg_id, strategy_id, dataset_id, hypothesis, success_criteria_json, planned_trials, lock_hash, locked_at, deviations_json FROM preregistrations ORDER BY locked_at DESC"
            ).fetchall()
    return [
        {
            "prereg_id": r[0],
            "strategy_id": r[1],
            "dataset_id": r[2],
            "hypothesis": r[3],
            "success_criteria": json.loads(r[4]) if r[4] else {},
            "planned_trials": int(r[5]),
            "lock_hash": r[6],
            "locked_at": r[7],
            "deviations": json.loads(r[8]) if r[8] else [],
        }
        for r in rows
    ]


def compute_scorecard(
    *,
    icir: float | None = None,
    oos_consistency: float | None = None,
    dsr: float | None = None,
    max_drawdown: float | None = None,
    cost_stress_2x_return: float | None = None,
    capacity_score: float | None = None,
    diversification_corr: float | None = None,
    param_count: int | None = None,
    has_economic_rationale: bool = False,
    synthetic: bool = False,
    calendar_verified: bool = False,
    cost_promotable: bool = False,
    holdout_unlock_count: int = 0,
    lookahead_clean: bool = True,
    pbo: float | None = None,
    prereg_deviations_count: int = 0,
    membership_verified: bool = True,
    exploratory_only: bool = False,
    survivorship_warning: str | None = None,
    missing_departing_count: int = 0,
    unresolved_delisting_count: int = 0,
    partial_roster: bool = False,
    custom_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute 0-100 IC scorecard with strict 0.0 for missing evidence & non-overridable hard integrity blocks."""
    weights = dict(DEFAULT_SCORECARD_WEIGHTS)
    if custom_weights:
        for k, v in custom_weights.items():
            if k in weights and float(v) >= 0.0:
                weights[k] = float(v)
        tot_w = sum(weights.values())
        if tot_w > 0:
            weights = {k: (v / tot_w) * 100.0 for k, v in weights.items()}

    missing_evidence: list[str] = []
    ratios: dict[str, float] = {}

    if icir is None or not math.isfinite(icir):
        ratios["signal_quality_icir"] = 0.0
        missing_evidence.append("signal_quality_icir")
    else:
        ratios["signal_quality_icir"] = float(np.clip(icir / 1.0, 0.0, 1.0))

    if oos_consistency is None or not math.isfinite(oos_consistency):
        ratios["oos_consistency"] = 0.0
        missing_evidence.append("oos_consistency")
    else:
        ratios["oos_consistency"] = float(np.clip(oos_consistency, 0.0, 1.0))

    if dsr is None or not math.isfinite(dsr):
        ratios["deflated_sharpe"] = 0.0
        missing_evidence.append("deflated_sharpe")
    else:
        ratios["deflated_sharpe"] = float(np.clip(dsr, 0.0, 1.0))

    if max_drawdown is None or not math.isfinite(max_drawdown):
        ratios["drawdown_behaviour"] = 0.0
        missing_evidence.append("drawdown_behaviour")
    else:
        ratios["drawdown_behaviour"] = float(np.clip(1.0 - max_drawdown / 0.30, 0.0, 1.0))

    if cost_stress_2x_return is None or not math.isfinite(cost_stress_2x_return):
        ratios["cost_robustness"] = 0.0
        missing_evidence.append("cost_robustness")
    else:
        ratios["cost_robustness"] = float(np.clip((cost_stress_2x_return + 0.02) / 0.12, 0.0, 1.0))

    if capacity_score is None or not math.isfinite(capacity_score):
        ratios["capacity"] = 0.0
        missing_evidence.append("capacity")
    else:
        ratios["capacity"] = float(np.clip(capacity_score, 0.0, 1.0))

    if diversification_corr is None or not math.isfinite(diversification_corr):
        ratios["diversification_vs_book"] = 0.0
        missing_evidence.append("diversification_vs_book")
    else:
        ratios["diversification_vs_book"] = float(np.clip(1.0 - max(0.0, diversification_corr), 0.0, 1.0))

    if param_count is None:
        ratios["simplicity"] = 0.0
        missing_evidence.append("simplicity")
    else:
        ratios["simplicity"] = float(np.clip(1.0 - max(0, param_count - 2) / 10.0, 0.0, 1.0))

    ratios["economic_plausibility"] = 1.0 if has_economic_rationale else 0.0
    if not has_economic_rationale:
        missing_evidence.append("economic_plausibility")

    dq = 0.0 if synthetic else (0.5 + (0.25 if calendar_verified else 0.0) + (0.25 if cost_promotable else 0.0))
    ratios["data_quality"] = float(dq)

    breakdown = {
        k: {
            "weight": round(weights[k], 2),
            "normalized_score": round(ratios[k], 4),
            "weighted_points": round(weights[k] * ratios[k], 2),
        }
        for k in weights
    }
    total_score = round(sum(row["weighted_points"] for row in breakdown.values()), 2)

    hard_blocks: list[str] = []
    if synthetic:
        hard_blocks.append("SYNTHETIC_DATASET_CANNOT_PROMOTE_TO_REAL_PAPER_TRADING")
    if not lookahead_clean:
        hard_blocks.append("LOOKAHEAD_OR_LEAKAGE_DETECTED")
    if holdout_unlock_count > 1:
        hard_blocks.append(f"HOLDOUT_CONTAMINATION_USED_{holdout_unlock_count}_TIMES")
    if not calendar_verified:
        hard_blocks.append("UNVERIFIED_TRADING_CALENDAR")
    if not cost_promotable:
        hard_blocks.append("ILLUSTRATIVE_OR_UNVERIFIED_COSTS")
    if pbo is not None and pbo > 0.50:
        hard_blocks.append(f"EXCESSIVE_PBO_{pbo:.2f}")
    if prereg_deviations_count > 0:
        hard_blocks.append(f"PREREGISTRATION_DEVIATIONS_{prereg_deviations_count}")
    if exploratory_only or (not membership_verified) or survivorship_warning:
        hard_blocks.append("UNVERIFIED_OR_EXPLORATORY_MEMBERSHIP")
    if partial_roster:
        hard_blocks.append("PARTIAL_UNIVERSE_ROSTER")
    if missing_departing_count > 0:
        hard_blocks.append(f"MISSING_DEPARTING_CONSTITUENTS_{missing_departing_count}")
    if unresolved_delisting_count > 0:
        hard_blocks.append(f"UNRESOLVED_DELISTING_PRICES_{unresolved_delisting_count}")

    return {
        "total_score": total_score,
        "max_score": 100.0,
        "breakdown": breakdown,
        "missing_evidence": missing_evidence,
        "hard_blocks": hard_blocks,
        "promotion_eligible": len(hard_blocks) == 0 and total_score >= 60.0,
    }


def build_and_save_dossier(
    *,
    strategy_id: str,
    run_id: str | None = None,
    validation_report_id: str | None = None,
    prereg_id: str | None = None,
    icir: float | None = None,
    capacity_score: float | None = None,
    diversification_corr: float | None = None,
    custom_weights: dict[str, float] | None = None,
    hypothesis_override: str | None = None,
    rationale_override: str | None = None,
    kill_criteria: dict[str, float] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Assemble and persist an auditable Strategy Dossier linked to actual runs, validation & pre-reg."""
    sid_up = strategy_id.strip().upper()
    if sid_up in STRATEGY_REGISTRY:
        meta = get_strategy_plugin(sid_up).metadata()
        version = meta["version"]
        default_hyp = meta["hypothesis"]
        default_rat = meta["economic_rationale"]
        failure_modes = meta["failure_conditions"]
        param_count = len((meta.get("parameter_schema") or {}).get("properties", {}))
    else:
        version = "1.0.0"
        default_hyp = f"Technical trend/channel rule: {strategy_id}"
        default_rat = "Standard price trend capture baseline."
        failure_modes = "Sideways whip-saw and transaction-cost drag."
        param_count = 3

    run_obj: dict[str, Any] | None = None
    val_obj: dict[str, Any] | None = None
    prereg_obj: dict[str, Any] | None = None

    with connect(root) as db:
        if run_id:
            r_row = db.execute("SELECT result FROM runs WHERE id=?", [run_id]).fetchone()
            if not r_row:
                raise HTTPException_or_ValueError(f"Run absent: {run_id}")
            run_obj = json.loads(r_row[0])
        if validation_report_id:
            v_row = db.execute("SELECT report_json FROM validation_reports WHERE report_id=?", [validation_report_id]).fetchone()
            if not v_row:
                raise ValueError(f"Validation report absent: {validation_report_id}")
            val_obj = json.loads(v_row[0])
        if prereg_id:
            p_row = db.execute(
                "SELECT prereg_id, strategy_id, dataset_id, hypothesis, success_criteria_json, planned_trials, lock_hash, locked_at, deviations_json FROM preregistrations WHERE prereg_id=?",
                [prereg_id],
            ).fetchone()
            if not p_row:
                raise ValueError(f"Pre-registration absent: {prereg_id}")
            prereg_obj = {
                "prereg_id": p_row[0],
                "hypothesis": p_row[3],
                "planned_trials": int(p_row[5]),
                "lock_hash": p_row[6],
                "deviations": json.loads(p_row[8]) if p_row[8] else [],
            }

    prov = (run_obj or {}).get("provenance") or {}
    synthetic = bool((run_obj or {}).get("synthetic", (val_obj or {}).get("synthetic", False)))
    cal_verified = bool(prov.get("calendar_verified_for_acceptance", False))
    cost_promotable = bool(prov.get("promotable_as_verified_net", False))
    m = (run_obj or {}).get("metrics") or {}
    max_dd = m.get("max_drawdown")

    dsr = ((val_obj or {}).get("dsr") or {}).get("dsr")
    pbo = ((val_obj or {}).get("pbo") or {}).get("pbo") if (val_obj or {}).get("pbo") else None
    holdout_uses = int(((val_obj or {}).get("holdout") or {}).get("unlock_count", 0))
    c_stress = ((val_obj or {}).get("cost_and_delay_stress") or {}).get("cost_stress") or []
    c2x = next((row.get("total_return") for row in c_stress if abs(float(row.get("cost_multiplier", 0)) - 2.0) < 1e-6), None)
    reg_b = ((val_obj or {}).get("regime_breakdown") or {}).get("regime_buckets") or {}
    oos_cons = (
        float(np.mean([1.0 if (v.get("cum_return", 0.0) or 0.0) > 0.0 else 0.0 for v in reg_b.values()]))
        if reg_b
        else None
    )

    scorecard = compute_scorecard(
        icir=icir,
        oos_consistency=oos_cons,
        dsr=dsr,
        max_drawdown=max_dd,
        cost_stress_2x_return=c2x,
        capacity_score=capacity_score,
        diversification_corr=diversification_corr,
        param_count=param_count,
        has_economic_rationale=True,
        synthetic=synthetic,
        calendar_verified=cal_verified,
        cost_promotable=cost_promotable,
        holdout_unlock_count=holdout_uses,
        pbo=pbo,
        prereg_deviations_count=len((prereg_obj or {}).get("deviations") or []),
        membership_verified=bool(prov.get("pit_verified", True)),
        exploratory_only=bool(prov.get("exploratory_only", False) or prov.get("membership_policy") == "CURRENT_BASKET_EXPLORATORY"),
        survivorship_warning=prov.get("survivorship_warning"),
        missing_departing_count=len(prov.get("missing_departing_members") or []),
        unresolved_delisting_count=len(prov.get("unresolved_delistings") or []),
        partial_roster=bool(prov.get("partial_roster_dates")),
        custom_weights=custom_weights,
    )

    dossier_id = uuid.uuid4().hex[:14]
    now = _now_iso()
    artifact_hashes = {
        "code_version": current_code_version(),
        "run_id": run_id or "",
        "dataset_id": ((run_obj or {}).get("config") or {}).get("dataset", (val_obj or {}).get("dataset", "")),
        "validation_report_id": validation_report_id or "",
        "prereg_lock_hash": (prereg_obj or {}).get("lock_hash", ""),
    }

    payload = {
        "dossier_id": dossier_id,
        "strategy_id": strategy_id,
        "strategy_version": version,
        "paper_only": True,
        "stage": "RESEARCH",
        "hypothesis": hypothesis_override or default_hyp,
        "economic_rationale": rationale_override or default_rat,
        "failure_modes": failure_modes,
        "kill_criteria": kill_criteria or {"max_drawdown": 0.15, "min_realized_ic": 0.0, "max_tracking_error_z": 2.5},
        "run_ids": [run_id] if run_id else [],
        "run_metrics": m,
        "validation_summary": {
            "report_id": validation_report_id,
            "trial_count": (val_obj or {}).get("trial_count"),
            "dsr": dsr,
            "pbo": pbo,
            "holdout_unlock_count": holdout_uses,
            "warnings": (val_obj or {}).get("warnings") or [],
        },
        "preregistration": prereg_obj,
        "artifact_hashes": artifact_hashes,
        "provenance_summary": {
            "data_revision": prov.get("data_revision"),
            "membership_policy": prov.get("membership_policy"),
            "membership_revision": prov.get("membership_revision"),
            "pit_verified": bool(prov.get("pit_verified", True)),
            "exploratory_only": bool(prov.get("exploratory_only", False)),
            "survivorship_warning": prov.get("survivorship_warning"),
            "cash_unit": prov.get("cash_unit", "INR crore"),
            "derivatives_oi_unit": prov.get("derivatives_oi_unit", "contracts"),
            "cost_mode": prov.get("cost_mode"),
            "calendar_state": prov.get("calendar_state"),
        },
        "scorecard": scorecard,
        "synthetic": synthetic,
        "updated_at": now,
    }
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO dossiers VALUES (?, ?, ?, ?, ?, ?, ?)",
            [dossier_id, strategy_id, version, "RESEARCH", run_id, json.dumps(payload), now],
        )
    return payload


def HTTPException_or_ValueError(msg: str) -> ValueError:
    return ValueError(msg)


def get_dossier(dossier_id: str, root: Path | None = None) -> dict[str, Any] | None:
    with connect(root) as db:
        row = db.execute("SELECT payload_json FROM dossiers WHERE dossier_id=?", [dossier_id]).fetchone()
    return json.loads(row[0]) if row else None


def list_dossiers(root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute("SELECT payload_json FROM dossiers ORDER BY updated_at DESC").fetchall()
    return [json.loads(r[0]) for r in rows]


def record_ic_decision(
    *,
    dossier_id: str,
    target_stage: Literal["RESEARCH", "INCUBATION", "PILOT", "SCALED", "RETIRED"],
    verdict: Literal["APPROVE", "CONDITIONAL", "REJECT", "RETIRE"],
    reviewer_role: Literal["Researcher", "Risk", "PM"],
    reviewer: str,
    notes: str,
    root: Path | None = None,
) -> dict[str, Any]:
    """Enforce sequential PAPER-ONLY promotion gates, blocking APPROVE when hard integrity blocks exist."""
    dos = get_dossier(dossier_id, root=root)
    if not dos:
        raise ValueError(f"Dossier absent: {dossier_id}")
    cur_stage = str(dos["stage"])
    hard_blocks = list((dos.get("scorecard") or {}).get("hard_blocks") or [])
    score_tot = float((dos.get("scorecard") or {}).get("total_score") or 0.0)

    if verdict == "APPROVE" and target_stage != cur_stage:
        if target_stage not in PAPER_STAGES:
            raise ValueError(f"Invalid target promotion stage: {target_stage}")
        if cur_stage == "RETIRED":
            raise ValueError("Retired strategy cannot be promoted; create a new research revision")
        cur_idx = PAPER_STAGES.index(cur_stage)
        tgt_idx = PAPER_STAGES.index(target_stage)
        if tgt_idx != cur_idx + 1:
            raise ValueError(f"Sequential gate policy: cannot jump directly from {cur_stage} to {target_stage}")
        if hard_blocks:
            raise ValueError(
                f"PROMOTION BLOCKED due to integrity/evidence failures: {'; '.join(hard_blocks)}"
            )
        if score_tot < 55.0:
            raise ValueError(f"PROMOTION BLOCKED: scorecard total {score_tot} < minimum threshold 55.0")

    did = uuid.uuid4().hex[:14]
    now = _now_iso()
    new_stage = (
        "RETIRED"
        if verdict == "RETIRE" or target_stage == "RETIRED"
        else (target_stage if verdict == "APPROVE" else cur_stage)
    )
    dos["stage"] = new_stage
    dos["updated_at"] = now
    ev_refs = list((dos.get("artifact_hashes") or {}).values())

    with connect(root) as db:
        db.execute(
            "INSERT INTO ic_decisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                did,
                dossier_id,
                dos["strategy_id"],
                cur_stage,
                new_stage,
                verdict,
                reviewer_role,
                notes,
                json.dumps(ev_refs),
                score_tot,
                json.dumps(hard_blocks),
                now,
            ],
        )
        db.execute(
            "UPDATE dossiers SET stage = ?, payload_json = ?, updated_at = ? WHERE dossier_id = ?",
            [new_stage, json.dumps(dos), now, dossier_id],
        )
    return {
        "decision_id": did,
        "dossier_id": dossier_id,
        "strategy_id": dos["strategy_id"],
        "from_stage": cur_stage,
        "to_stage": new_stage,
        "paper_only": True,
        "verdict": verdict,
        "reviewer_role": reviewer_role,
        "reviewer": reviewer,
        "notes": notes,
        "score_total": score_tot,
        "hard_blocks": hard_blocks,
        "created_at": now,
    }


def list_ic_decisions(dossier_id: str | None = None, root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        if dossier_id:
            rows = db.execute(
                "SELECT decision_id, dossier_id, strategy_id, from_stage, to_stage, verdict, reviewer_role, notes, evidence_refs_json, score_total, hard_blocks_json, created_at FROM ic_decisions WHERE dossier_id=? ORDER BY created_at DESC",
                [dossier_id],
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT decision_id, dossier_id, strategy_id, from_stage, to_stage, verdict, reviewer_role, notes, evidence_refs_json, score_total, hard_blocks_json, created_at FROM ic_decisions ORDER BY created_at DESC"
            ).fetchall()
    return [
        {
            "decision_id": r[0],
            "dossier_id": r[1],
            "strategy_id": r[2],
            "from_stage": r[3],
            "to_stage": r[4],
            "verdict": r[5],
            "reviewer_role": r[6],
            "notes": r[7],
            "evidence_refs": json.loads(r[8]) if r[8] else [],
            "score_total": r[9],
            "hard_blocks": json.loads(r[10]) if r[10] else [],
            "created_at": r[11],
        }
        for r in rows
    ]


def record_paper_observation(
    *,
    strategy_id: str,
    obs_date: str,
    realized_return: float,
    realized_ic: float | None = None,
    predicted_return: float = 0.0,
    source: str = "paper_forward_ledger",
    root: Path | None = None,
) -> dict[str, Any]:
    """Record forward-only incubation observation; explicitly reject historical replay masquerading as forward."""
    if source.strip().lower() in ("historical_replay", "backtest", "in_sample"):
        raise ValueError("Incubation monitor requires independent forward paper observations, never historical replay")
    oid = uuid.uuid4().hex[:14]
    now = _now_iso()
    with connect(root) as db:
        db.execute(
            "INSERT INTO paper_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [oid, strategy_id, obs_date, float(realized_return), realized_ic, float(predicted_return), source, now],
        )
    return {
        "obs_id": oid,
        "strategy_id": strategy_id,
        "obs_date": obs_date,
        "realized_return": float(realized_return),
        "realized_ic": realized_ic,
        "predicted_return": float(predicted_return),
        "source": source,
        "created_at": now,
    }


def evaluate_incubation_and_kill_criteria(
    *,
    strategy_id: str,
    expected_daily_return: float = 0.0005,
    expected_daily_vol: float = 0.012,
    max_drawdown_kill: float = 0.15,
    min_ic_kill: float = 0.0,
    root: Path | None = None,
) -> dict[str, Any]:
    """Check forward tracking error against backtest band & auto-trigger Kill Criteria flags."""
    with connect(root) as db:
        rows = db.execute(
            "SELECT obs_date, realized_return, realized_ic, predicted_return FROM paper_observations WHERE strategy_id=? ORDER BY obs_date ASC",
            [strategy_id],
        ).fetchall()
    if not rows:
        return {
            "strategy_id": strategy_id,
            "observations": 0,
            "status": "NO_FORWARD_PAPER_OBSERVATIONS",
            "flags": [],
            "recommend_retirement": False,
        }
    rets = np.array([float(r[1]) for r in rows], dtype=float)
    ics = [float(r[2]) for r in rows if r[2] is not None]
    eq = np.cumprod(1.0 + rets)
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    dd = float(np.max(1.0 - eq / peak))
    realized_mean = float(np.mean(rets))
    se_band = max(expected_daily_vol / math.sqrt(max(len(rets), 1)), 1e-6)
    z_drift = (realized_mean - expected_daily_return) / se_band
    mean_ic = float(np.mean(ics)) if ics else None

    flags: list[str] = []
    if dd > max_drawdown_kill:
        flags.append(f"KILL_DRAWDOWN_BREACH:{dd:.2%}>{max_drawdown_kill:.2%}")
    if z_drift < -2.0:
        flags.append(f"DECAY_DRIFT_OUTSIDE_BACKTEST_BAND:z={z_drift:.2f}")
    if mean_ic is not None and mean_ic < min_ic_kill:
        flags.append(f"KILL_IC_DECAY:{mean_ic:.4f}<{min_ic_kill:.4f}")

    return {
        "strategy_id": strategy_id,
        "observations": len(rows),
        "cum_paper_return": round(float(eq[-1] - 1.0), 6),
        "paper_max_drawdown": round(dd, 6),
        "mean_realized_ic": round(mean_ic, 6) if mean_ic is not None else None,
        "tracking_drift_z": round(z_drift, 4),
        "flags": flags,
        "recommend_retirement": len(flags) > 0,
    }


def submit_post_mortem(
    *,
    dossier_id: str,
    root_cause: str,
    lessons_learned: str,
    reviewer: str,
    root: Path | None = None,
) -> dict[str, Any]:
    dec = record_ic_decision(
        dossier_id=dossier_id,
        target_stage="RETIRED",
        verdict="RETIRE",
        reviewer_role="Risk",
        reviewer=reviewer,
        notes=f"POST-MORTEM ROOT CAUSE: {root_cause} | LESSONS: {lessons_learned}",
        root=root,
    )
    journal = create_journal_entry(
        title=f"Post-Mortem: {dec['strategy_id']} Retired",
        body=f"Root Cause: {root_cause}\nLessons Learned: {lessons_learned}",
        strategy_id=dec["strategy_id"],
        run_ids=[],
        tags=["post_mortem", "retired"],
        root=root,
    )
    return {"decision": dec, "journal_entry": journal}


def create_journal_entry(
    *,
    title: str,
    body: str,
    strategy_id: str = "",
    run_ids: list[str] | None = None,
    tags: list[str] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    eid = uuid.uuid4().hex[:14]
    now = _now_iso()
    with connect(root) as db:
        db.execute(
            "INSERT INTO research_journal VALUES (?, ?, ?, ?, ?, ?, ?)",
            [eid, title.strip(), body.strip(), strategy_id, json.dumps(run_ids or []), json.dumps(tags or []), now],
        )
    return {
        "entry_id": eid,
        "title": title.strip(),
        "body": body.strip(),
        "strategy_id": strategy_id,
        "run_ids": run_ids or [],
        "tags": tags or [],
        "created_at": now,
    }


def search_journal(query: str = "", strategy_id: str | None = None, root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute(
            "SELECT entry_id, title, body, strategy_id, run_ids_json, tags_json, created_at FROM research_journal ORDER BY created_at DESC"
        ).fetchall()
    q = query.strip().lower()
    out = []
    for r in rows:
        if strategy_id and r[3] != strategy_id:
            continue
        if q and q not in f"{r[1]} {r[2]} {r[3]} {r[5]}".lower():
            continue
        out.append({
            "entry_id": r[0],
            "title": r[1],
            "body": r[2],
            "strategy_id": r[3],
            "run_ids": json.loads(r[4]) if r[4] else [],
            "tags": json.loads(r[5]) if r[5] else [],
            "created_at": r[6],
        })
    return out


def upsert_model_risk(
    *,
    model_id: str,
    owner: str,
    version: str,
    assumptions: str,
    limitations: str,
    status: str = "ACTIVE",
    root: Path | None = None,
) -> dict[str, Any]:
    now = _now_iso()
    with connect(root) as db:
        db.execute(
            "INSERT OR REPLACE INTO model_risk_register VALUES (?, ?, ?, ?, ?, ?, ?)",
            [model_id, owner, version, assumptions, limitations, now, status],
        )
    return {
        "model_id": model_id,
        "owner": owner,
        "version": version,
        "assumptions": assumptions,
        "limitations": limitations,
        "last_validated_at": now,
        "status": status,
    }


def list_model_risk_register(root: Path | None = None) -> list[dict[str, Any]]:
    with connect(root) as db:
        rows = db.execute(
            "SELECT model_id, owner, version, assumptions, limitations, last_validated_at, status FROM model_risk_register ORDER BY model_id"
        ).fetchall()
    return [
        {
            "model_id": r[0],
            "owner": r[1],
            "version": r[2],
            "assumptions": r[3],
            "limitations": r[4],
            "last_validated_at": r[5],
            "status": r[6],
        }
        for r in rows
    ]


def ic_meeting_view(
    *,
    book_run_ids: list[str] | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Consolidated IC Meeting ranking by scorecard + marginal portfolio impact if added to existing book."""
    dossiers = list_dossiers(root=root)
    book_runs: list[dict[str, Any]] = []
    with connect(root) as db:
        if book_run_ids:
            for rid in book_run_ids:
                row = db.execute("SELECT result FROM runs WHERE id=?", [rid]).fetchone()
                if row:
                    book_runs.append(json.loads(row[0]))

    ranked = []
    for d in dossiers:
        marg = None
        if book_runs and d.get("run_ids"):
            with connect(root) as db:
                cr = db.execute("SELECT result FROM runs WHERE id=?", [d["run_ids"][0]]).fetchone()
            if cr:
                try:
                    marg = compute_marginal_contribution(book_runs, json.loads(cr[0]))
                except ValueError:
                    marg = None
        ranked.append({
            "dossier_id": d["dossier_id"],
            "strategy_id": d["strategy_id"],
            "stage": d["stage"],
            "paper_only": True,
            "score_total": (d.get("scorecard") or {}).get("total_score", 0.0),
            "hard_blocks": (d.get("scorecard") or {}).get("hard_blocks") or [],
            "promotion_eligible": (d.get("scorecard") or {}).get("promotion_eligible", False),
            "marginal_impact": {
                "delta_sharpe": marg["delta_sharpe"],
                "delta_max_drawdown": marg["delta_max_drawdown"],
            }
            if marg
            else None,
            "synthetic": d.get("synthetic", False),
        })
    ranked.sort(key=lambda x: x["score_total"], reverse=True)
    return {"ranked_candidates": ranked, "book_size": len(book_runs), "paper_only": True}
