"""Verification suite for Phase P8: Investment Committee Governance, Scorecard Gates & Memo Exports."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.ic import (
    amend_preregistration,
    build_and_save_dossier,
    compute_scorecard,
    create_preregistration,
    record_ic_decision,
)


class P8ICGovernanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_root = data.ROOT
        self._tmp = tempfile.TemporaryDirectory()
        data.ROOT = Path(self._tmp.name)

    def tearDown(self) -> None:
        data.ROOT = self._old_root
        self._tmp.cleanup()

    def test_preregistration_scorecard_missing_zero_and_hard_blocks(self):
        # Missing evidence NEVER translates into a passing default -> exact 0.0 points
        sc_empty = compute_scorecard(
            has_economic_rationale=False,
            synthetic=False,
            calendar_verified=True,
            cost_promotable=True,
        )
        self.assertEqual(sc_empty["breakdown"]["signal_quality_icir"]["weighted_points"], 0.0)
        self.assertEqual(sc_empty["breakdown"]["deflated_sharpe"]["weighted_points"], 0.0)
        self.assertIn("signal_quality_icir", sc_empty["missing_evidence"])
        self.assertFalse(sc_empty["promotion_eligible"])

        # Synthetic run with strong numbers still has SYNTHETIC hard block & cannot promote
        sc_syn = compute_scorecard(
            icir=0.95,
            oos_consistency=0.85,
            dsr=0.98,
            max_drawdown=0.05,
            cost_stress_2x_return=0.10,
            capacity_score=0.90,
            diversification_corr=0.10,
            param_count=2,
            has_economic_rationale=True,
            synthetic=True,
            calendar_verified=True,
            cost_promotable=True,
        )
        self.assertGreater(sc_syn["total_score"], 80.0)
        self.assertFalse(sc_syn["promotion_eligible"])
        self.assertTrue(any("SYNTHETIC" in b for b in sc_syn["hard_blocks"]))

        # Immutable pre-registration + permanent deviation tracking on amend
        pr = create_preregistration(
            strategy_id="S03",
            dataset_id="a" * 64,
            hypothesis="Sector residuals revert at 3d horizon when half-life < 15.",
            success_criteria={"min_dsr": 0.85, "max_dd": 0.12},
            planned_trials=10,
            root=data.ROOT,
        )
        orig_hash = pr["lock_hash"]
        amended = amend_preregistration(
            pr["prereg_id"],
            new_planned_trials=40,
            reason="Expanded grid search parameters mid-research",
            root=data.ROOT,
        )
        self.assertEqual(amended["original_lock_hash"], orig_hash)
        self.assertTrue(amended["hash_broken"])
        self.assertEqual(len(amended["deviations"]), 1)

        # Clean real-market dossier promotes STRICTLY sequentially RESEARCH -> INCUBATION -> PILOT -> SCALED
        dos = build_and_save_dossier(
            strategy_id="S03",
            icir=0.80,
            capacity_score=0.85,
            diversification_corr=0.20,
            root=data.ROOT,
        )
        # Artificially clear dataset flags on a test dossier record with clean real evidence
        with data.database() as db:
            import json
            raw = json.loads(db.execute("SELECT payload_json FROM dossiers WHERE dossier_id=?", [dos["dossier_id"]]).fetchone()[0])
            raw["scorecard"] = compute_scorecard(
                icir=0.80,
                oos_consistency=0.85,
                dsr=0.95,
                max_drawdown=0.08,
                cost_stress_2x_return=0.08,
                capacity_score=0.85,
                diversification_corr=0.15,
                param_count=3,
                has_economic_rationale=True,
                synthetic=False,
                calendar_verified=True,
                cost_promotable=True,
            )
            db.execute("UPDATE dossiers SET payload_json=? WHERE dossier_id=?", [json.dumps(raw), dos["dossier_id"]])

        # Skipping stage RESEARCH -> PILOT must fail
        with self.assertRaises(ValueError):
            record_ic_decision(
                dossier_id=dos["dossier_id"],
                target_stage="PILOT",
                verdict="APPROVE",
                reviewer_role="PM",
                reviewer="PM_1",
                notes="Attempt skip stage",
                root=data.ROOT,
            )
        # Sequential INCUBATION succeeds (PAPER ONLY)
        d_inc = record_ic_decision(
            dossier_id=dos["dossier_id"],
            target_stage="INCUBATION",
            verdict="APPROVE",
            reviewer_role="Risk",
            reviewer="RISK_1",
            notes="Verified paper incubation criteria satisfied",
            root=data.ROOT,
        )
        self.assertEqual(d_inc["to_stage"], "INCUBATION")
        self.assertTrue(d_inc["paper_only"])

    def test_p8_api_end_to_end_blocking_incubation_journal_meeting_and_pdf_html_memos(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 55, "periods": 95, "mode": "planted_trend"}).json()
            did = syn["id"]

            r1 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "S13", "params": {"speeds": [15, 30], "vol_window": 15}, "cost_model": "india_delivery"},
            ).json()
            r2 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "S19", "params": {"mom_window": 40, "quality_window": 25, "vol_window": 20}, "cost_model": "india_delivery"},
            ).json()
            val = client.post(
                "/api/validation/run",
                json={"dataset": did, "strategy": "S13", "params": {"speeds": [15, 30], "vol_window": 15}, "n_mc_sims": 50},
            ).json()

            pr = client.post(
                "/api/ic/preregistrations",
                json={
                    "strategy_id": "S13",
                    "dataset_id": did,
                    "hypothesis": "Multi-speed vol-scaled trend profits on persistent trends.",
                    "success_criteria": {"min_dsr": 0.70},
                    "planned_trials": 8,
                },
            ).json()

            dos = client.post(
                "/api/ic/dossiers",
                json={
                    "strategy_id": "S13",
                    "run_id": r1["id"],
                    "validation_report_id": val["report_id"],
                    "prereg_id": pr["prereg_id"],
                    "icir": 0.75,
                    "capacity_score": 0.80,
                },
            )
            self.assertEqual(dos.status_code, 200, dos.text)
            dos_id = dos.json()["dossier_id"]

            # Synthetic dossier MUST be blocked from APPROVE promotion!
            blocked_dec = client.post(
                "/api/ic/decisions",
                json={
                    "dossier_id": dos_id,
                    "target_stage": "INCUBATION",
                    "verdict": "APPROVE",
                    "reviewer_role": "PM",
                    "reviewer": "PM_A",
                    "notes": "Approve test",
                },
            )
            self.assertEqual(blocked_dec.status_code, 422)
            self.assertIn("PROMOTION BLOCKED", blocked_dec.json()["detail"])

            # CONDITIONAL / REJECT decision is permitted for audit log
            cond_dec = client.post(
                "/api/ic/decisions",
                json={
                    "dossier_id": dos_id,
                    "target_stage": "RESEARCH",
                    "verdict": "CONDITIONAL",
                    "reviewer_role": "Risk",
                    "reviewer": "RISK_A",
                    "notes": "Synthetic validation only; requires real NSE verified run",
                },
            )
            self.assertEqual(cond_dec.status_code, 200)

            # Historical replay rejected cleanly as forward observation
            bad_obs = client.post(
                "/api/ic/incubation/observe",
                json={"strategy_id": "S13", "obs_date": "2026-06-01", "realized_return": 0.01, "source": "historical_replay"},
            )
            self.assertEqual(bad_obs.status_code, 422)

            # Genuine deteriorating forward paper observations trigger Kill Criteria flags
            for d_idx, (ret_v, ic_v) in enumerate([(-0.04, -0.05), (-0.06, -0.08), (-0.07, -0.10)]):
                obs = client.post(
                    "/api/ic/incubation/observe",
                    json={"strategy_id": "S13", "obs_date": f"2026-06-0{d_idx + 1}", "realized_return": ret_v, "realized_ic": ic_v},
                )
                self.assertEqual(obs.status_code, 200)
            mon = client.get("/api/ic/incubation/S13").json()
            self.assertTrue(mon["recommend_retirement"])
            self.assertTrue(any("KILL_DRAWDOWN_BREACH" in f for f in mon["flags"]))

            # Post-mortem retires dossier + appends searchable research journal
            pm = client.post(
                f"/api/ic/dossiers/{dos_id}/post-mortem",
                json={"root_cause": "Drawdown exceeded 15% threshold during volatility spike", "lessons_learned": "Tighten vol floor", "reviewer": "RISK_A"},
            )
            self.assertEqual(pm.status_code, 200)
            self.assertEqual(client.get(f"/api/ic/dossiers/{dos_id}").json()["stage"], "RETIRED")
            j_hits = client.get("/api/ic/journal?q=Drawdown").json()
            self.assertGreaterEqual(len(j_hits), 1)

            # Model risk register & IC Meeting ranking + marginal book delta
            mr = client.post(
                "/api/ic/model-risk",
                json={"model_id": "S13_v1", "owner": "QuantTeam", "version": "1.0.0", "assumptions": "Trend persistence", "limitations": "Whip-saw loss"},
            )
            self.assertEqual(mr.status_code, 200)
            self.assertGreaterEqual(len(client.get("/api/ic/model-risk").json()), 1)

            mtg = client.get(f"/api/ic/meeting?book_run_ids={r2['id']}").json()
            self.assertEqual(len(mtg["ranked_candidates"]), 1)
            self.assertIsNotNone(mtg["ranked_candidates"][0]["marginal_impact"])

            # Self-contained HTML & binary PDF memo exports
            html_resp = client.get(f"/api/ic/dossiers/{dos_id}/memo?format=html")
            self.assertEqual(html_resp.status_code, 200)
            self.assertIn("PAPER ONLY", html_resp.text)

            pdf_resp = client.get(f"/api/ic/dossiers/{dos_id}/memo?format=pdf")
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertTrue(pdf_resp.content.startswith(b"%PDF-"))
