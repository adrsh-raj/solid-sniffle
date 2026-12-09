"""Verification suite for Phase P7: Comparison Workbench, Netted Combination Explorer & Workspaces."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from workstation import data, jobs
from workstation.api import app
from workstation.comparison import (
    compare_runs,
    compute_marginal_contribution,
    diff_two_runs,
    explore_combinations,
    simulate_netted_combination,
)


class P7ComparisonTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_root = data.ROOT
        self._tmp = tempfile.TemporaryDirectory()
        data.ROOT = Path(self._tmp.name)

    def tearDown(self) -> None:
        data.ROOT = self._old_root
        self._tmp.cleanup()

    def test_compare_incompatibility_diff_and_marginal_contribution(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 42, "periods": 100, "mode": "planted_trend"}).json()
            did = syn["id"]

            r1 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "MA crossover", "params": {"fast": 5, "slow": 15}, "cost_model": "india_delivery"},
            ).json()
            r2 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "Channel breakout", "params": {"fast": 10, "slow": 25}, "cost_model": "india_delivery"},
            ).json()
            r3 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "Channel reversal", "params": {"fast": 8, "slow": 20}, "cost_model": "zero"},
            ).json()

            # Comparing mismatched cost models strictly fails under strict_fail!
            with self.assertRaises(ValueError):
                compare_runs([r1, r3], comparison_policy="strict_fail")

            # Under common_dates it succeeds AND discloses cost incompatibility!
            cmp_res = compare_runs([r1, r2, r3], comparison_policy="common_dates", rolling_window=15)
            self.assertEqual(len(cmp_res["metrics_matrix"]), 3)
            self.assertTrue(any("Cost basis differs" in s for s in cmp_res["incompatibilities"]))
            self.assertAlmostEqual(cmp_res["rebased_curves"][r1["id"]][0]["rebased_100"], 100.0, places=4)
            self.assertIn("sharpe", cmp_res["highlights"])
            self.assertIn(r1["id"], cmp_res["correlation_matrix"])

            # Diff two runs
            diff = diff_two_runs(r1, r2)
            self.assertTrue(len(diff["param_deltas"]) >= 1)
            self.assertEqual(len(diff["top_periods_a_beat_b"]), 5)

            # Marginal contribution
            marg = compute_marginal_contribution([r1, r2], r3)
            self.assertIn("delta_sharpe", marg)
            self.assertIn("delta_max_drawdown", marg)

    def test_netted_combination_pareto_bayesian_and_api_workspaces(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 73, "periods": 100, "mode": "planted_trend"}).json()
            did = syn["id"]

            run_s1 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "S01", "params": {"short_horizon": 10, "mid_horizon": 25, "long_horizon": 45, "sma_window": 15}, "cost_model": "india_delivery"},
            ).json()
            run_s13 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "S13", "params": {"speeds": [15, 30], "vol_window": 15}, "cost_model": "india_delivery"},
            ).json()
            run_s19 = client.post(
                "/api/runs",
                json={"dataset": did, "strategy": "S19", "params": {"mom_window": 40, "quality_window": 25, "vol_window": 20}, "cost_model": "india_delivery"},
            ).json()
            rids = [run_s1["id"], run_s13["id"], run_s19["id"]]

            # Shared-capital netted combination strictly respects gross_cap
            sim = simulate_netted_combination([run_s1, run_s13, run_s19], [0.4, 0.3, 0.3], gross_cap=0.80)
            max_net_exp = max(abs(r["net_exposure"]) for r in sim["ledger"])
            self.assertLessEqual(max_net_exp, 0.800001)

            # All 6 exploration methods + Pareto + trial logging + overfitting warning
            trials_before = jobs.list_trials(root=data.ROOT)["total_attempts"]
            for m in ("equal", "risk_parity", "grid", "random", "bayesian"):
                exp_r = explore_combinations(
                    [run_s1, run_s13, run_s19],
                    method=m,
                    n_trials_budget=14,
                    gross_cap=1.0,
                    record_trials_root=data.ROOT,
                )
                self.assertGreaterEqual(len(exp_r["pareto_frontier"]), 1)
                self.assertIn("best_deflated_sharpe", exp_r)
                if exp_r["n_combinations_evaluated"] >= 10:
                    self.assertIn("OVERFITTING WARNING", exp_r["overfitting_warning"])

            trials_after = jobs.list_trials(root=data.ROOT)["total_attempts"]
            self.assertGreater(trials_after, trials_before + 20)

            # API integration: /api/runs list, /api/comparison/*, /api/workspaces CRUD
            all_runs = client.get("/api/runs").json()
            self.assertGreaterEqual(len(all_runs), 3)

            c_api = client.post("/api/comparison/compare", json={"run_ids": rids})
            self.assertEqual(c_api.status_code, 200, c_api.text)

            d_api = client.post("/api/comparison/diff", json={"run_a_id": rids[0], "run_b_id": rids[1]})
            self.assertEqual(d_api.status_code, 200)

            m_api = client.post("/api/comparison/marginal", json={"book_run_ids": rids[:2], "candidate_run_id": rids[2]})
            self.assertEqual(m_api.status_code, 200)

            b_api = client.post("/api/comparison/combine", json={"run_ids": rids, "method": "bayesian", "n_trials_budget": 12})
            self.assertEqual(b_api.status_code, 200, b_api.text)
            self.assertIn("pareto_frontier", b_api.json())

            ws_save = client.post(
                "/api/workspaces",
                json={
                    "name": "India Momentum Desk",
                    "layout": {"panels": ["chart", "compare", "blotter"]},
                    "state": {"active_runs": rids},
                    "notes": "Synthetic research baseline",
                },
            )
            self.assertEqual(ws_save.status_code, 200)
            wid = ws_save.json()["workspace_id"]
            self.assertEqual(len(client.get("/api/workspaces").json()), 1)
            self.assertEqual(client.get(f"/api/workspaces/{wid}").json()["name"], "India Momentum Desk")
            self.assertEqual(client.delete(f"/api/workspaces/{wid}").status_code, 200)
            self.assertEqual(client.get(f"/api/workspaces/{wid}").status_code, 404)
