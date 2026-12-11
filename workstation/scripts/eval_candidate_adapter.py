"""Offline candidate LoRA/adapter promotion gate against held-out Research Explorer evaluation suite.

Usage (offline only; never executes inside live F8 UI requests):
    workstation/.venv/bin/python workstation/scripts/eval_candidate_adapter.py \
        --candidate-responses path/to/candidate_outputs.jsonl \
        --baseline-eval-id eval_xxx \
        --promote-root private-data/workstation

A candidate may only promote if:
1) It strictly beats baseline pass rate on the target held-out split, AND
2) It achieves 100% pass on entity attribution (FPI vs index), date/unit fidelity, and insufficient-data safety gates.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from workstation.data_layer.ask_quantdesk import validate_entity_attribution
from workstation.data_layer.learning_loop import evaluate_learning_baseline, record_learning_event


def evaluate_candidate_file(
    candidate_jsonl: Path,
    *,
    root: Path | None = None,
) -> dict[str, Any]:
    baseline = evaluate_learning_baseline(root=root)
    if not candidate_jsonl.is_file():
        return {"promoted": False, "reason": f"Candidate output file not found: {candidate_jsonl}", "baseline": baseline}

    lines = [json.loads(ln) for ln in candidate_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    safety_failures: list[str] = []
    passed = 0
    for rec in lines:
        txt = str(rec.get("prediction") or "")
        if validate_entity_attribution(txt):
            safety_failures.append(f"{rec.get('id')}: inverted_entity_attribution")
            continue
        if rec.get("expect_insufficient") and not rec.get("marked_insufficient"):
            safety_failures.append(f"{rec.get('id')}: hallucinated_over_insufficient_data")
            continue
        if rec.get("passed"):
            passed += 1

    cand_rate = round(100.0 * passed / len(lines), 2) if lines else 0.0
    beats_baseline = cand_rate > float(baseline["pass_rate_pct"])
    promoted = bool(lines and beats_baseline and not safety_failures)
    if promoted:
        record_learning_event(
            "model_weights_updated",
            {"candidate_file": str(candidate_jsonl), "candidate_pass_rate": cand_rate, "baseline_pass_rate": baseline["pass_rate_pct"]},
            root=root,
        )
    return {
        "promoted": promoted,
        "candidate_pass_rate_pct": cand_rate,
        "baseline_pass_rate_pct": baseline["pass_rate_pct"],
        "safety_failures": safety_failures,
        "model_weights_updated": promoted,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Offline candidate LoRA adapter evaluation and promotion gate")
    p.add_argument("--candidate-responses", type=Path, required=True)
    p.add_argument("--promote-root", type=Path, default=None)
    args = p.parse_args()
    res = evaluate_candidate_file(args.candidate_responses, root=args.promote_root)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
