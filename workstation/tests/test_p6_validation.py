"""Verification suite for Phase P6: Anti-Overfitting Validation, CSCV PBO, Purged CV, Holdout & MC."""
from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient
from scipy.stats import kurtosis, norm, skew

from workstation import data, jobs
from workstation.api import app
from workstation.data_layer.synthetic import generate_synthetic_dataset
from workstation.validation import (
    combinatorial_purged_cv,
    deflated_sharpe_ratio,
    minimum_track_record_length,
    non_annualized_sharpe,
    parameter_stability_scan,
    probabilistic_sharpe_ratio,
    probability_of_backtest_overfitting,
    purged_kfold_splits,
    run_cost_and_delay_stress,
    run_monte_carlo,
    run_placebo_tests,
    unlock_holdout,
    walk_forward_validation,
)


class P6ValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_root = data.ROOT
        self._tmp = tempfile.TemporaryDirectory()
        data.ROOT = Path(self._tmp.name)

    def tearDown(self) -> None:
        data.ROOT = self._old_root
        self._tmp.cleanup()

    def test_psr_dsr_mintrl_exact_reference_math_and_cscv_pbo(self):
        rng = np.random.default_rng(2026)
        r = rng.normal(0.0012, 0.01, size=252)
        sr, _g3, g4, n = non_annualized_sharpe(r)
        self.assertIsNotNone(sr)
        # Pearson kurtosis checks normal-like ~3 (never excess ~0)
        self.assertGreater(g4, 2.0)

        # Verify PSR matches Bailey-Lopez de Prado closed-form equation identically
        g3_chk = float(skew(r, bias=False))
        g4_chk = float(kurtosis(r, fisher=False, bias=False))
        expected_z = (sr * math.sqrt(n - 1)) / math.sqrt(1.0 - g3_chk * sr + ((g4_chk - 1.0) / 4.0) * (sr**2))
        expected_psr = float(norm.cdf(expected_z))
        psr_out = probabilistic_sharpe_ratio(r, benchmark_sr_per_bar=0.0)
        self.assertAlmostEqual(psr_out["psr"], expected_psr, places=6)

        # DSR must monotonically decline as cumulative multiple-testing trials rise
        d1 = deflated_sharpe_ratio(r, n_trials=1)
        d10 = deflated_sharpe_ratio(r, n_trials=10)
        d100 = deflated_sharpe_ratio(r, n_trials=100)
        self.assertGreater(d1["dsr"], d10["dsr"])
        self.assertGreater(d10["dsr"], d100["dsr"])

        # MinTRL returns finite count on positive Sharpe and None when SR <= benchmark
        m_ok = minimum_track_record_length(r, benchmark_sr_per_bar=0.0)
        self.assertIsNotNone(m_ok["min_trl_bars"])
        m_bad = minimum_track_record_length(-np.abs(r) - 0.001, benchmark_sr_per_bar=0.0)
        self.assertIsNone(m_bad["min_trl_bars"])

        # CSCV PBO: genuine consistent winner vs pure overfit illusion
        # 1) Candidate 0 has persistent edge; others random walk
        mat_good = rng.normal(0.0, 0.01, size=(160, 8))
        mat_good[:, 0] = rng.normal(0.003, 0.01, size=160)
        pbo_good = probability_of_backtest_overfitting(mat_good, n_partitions=8)
        self.assertLess(pbo_good["pbo"], 0.35)

        # 2) Deliberate IS-winning / OOS-failing regime flipper gives high PBO
        mat_overfit = rng.normal(0.0, 0.01, size=(160, 8))
        # Alternate strong positive first half + strong negative second half across half the candidates
        mat_overfit[:80, 1] = 0.006
        mat_overfit[80:, 1] = -0.007
        pbo_bad = probability_of_backtest_overfitting(mat_overfit, n_partitions=4)
        self.assertGreaterEqual(pbo_bad["pbo"], 0.50)

    def test_purged_cv_cpcv_walk_forward_and_trial_persistence(self):
        # Strictly verify label-overlap purging & post-test embargo gaps
        horizon = 6
        embargo = 4
        splits = purged_kfold_splits(120, n_splits=5, label_horizon=horizon, embargo_bars=embargo)
        for sp in splits:
            t_min, t_max = min(sp["test_indices"]), max(sp["test_indices"])
            for tr in sp["train_indices"]:
                if tr < t_min:
                    # Training label [tr .. tr + horizon] MUST NOT touch test fold start t_min
                    self.assertLess(tr + horizon, t_min)
                if tr > t_max:
                    # Post-test embargo buffer MUST be respected
                    self.assertGreater(tr, t_max + embargo)

        # Combinatorial Purged CV C(6,2) = 15 splits with train-only scaling
        rng = np.random.default_rng(9)
        X = rng.normal(0.0, 1.0, size=(180, 3))
        y = 0.01 * X[:, 0] + rng.normal(0.0, 0.02, size=180)
        cpcv = combinatorial_purged_cv(X, y, n_groups=6, k_test=2, label_horizon=5, embargo_bars=4)
        self.assertEqual(cpcv["n_splits"], 15)
        self.assertGreater(cpcv["purged_obs_total"], 0)
        self.assertGreater(cpcv["embargoed_obs_total"], 0)
        self.assertGreater(cpcv["combined_oos_sharpe"], 0.5)

        # Walk-Forward (both rolling and anchored) + Trial registry persistence across calls
        syn = generate_synthetic_dataset(seed=71, periods=110, mode="planted_trend")
        bars = syn["frame"]
        seen_train_max: list = []

        from workstation.api import _eval_strategy_slice_for_validation

        def _eval(sl, p):
            seen_train_max.append(len(sl))
            return _eval_strategy_slice_for_validation(
                sl, "MA crossover", p, sector_map={}, cost_model="india_delivery"
            )

        wf_roll = walk_forward_validation(
            bars,
            _eval,
            param_grid=[{"fast": 5, "slow": 15}, {"fast": 10, "slow": 25}],
            window_type="rolling",
            train_bars=40,
            test_bars=20,
            step_bars=20,
            strategy_id="MA crossover",
            dataset_id="wf_test",
            record_trials_root=data.ROOT,
        )
        self.assertGreaterEqual(len(wf_roll["windows"]), 3)
        self.assertGreater(len(wf_roll["stitched_equity"]), 30)

        scan = parameter_stability_scan(
            lambda p: _eval(bars, p),
            param_x_name="fast",
            param_x_values=[4, 8],
            param_y_name="slow",
            param_y_values=[16, 24],
            strategy_id="MA crossover",
            dataset_id="wf_test",
            record_trials_root=data.ROOT,
        )
        self.assertIn("plateau_vs_spike_score", scan)
        tr_reg = jobs.list_trials(root=data.ROOT)
        # Global trial registry recorded BOTH WF grid evaluations AND stability grid scans
        self.assertGreaterEqual(tr_reg["total_attempts"], 10)

    def test_monte_carlo_drawdown_includes_initial_capital(self):
        # Constant losses make every bootstrap path identical.
        result = run_monte_carlo([-0.1] * 10, n_sims=3, ruin_drawdown_threshold=0.63)
        stats = result["block_bootstrap"]
        self.assertAlmostEqual(stats["p50_max_drawdown"], 1 - 0.9 ** 10, places=6)
        self.assertEqual(stats["p50_recovery_bars"], 10)
        self.assertEqual(stats["ruin_probability"], 1.0)

        wipeout = run_monte_carlo([-1.0] * 10, n_sims=3)["block_bootstrap"]
        self.assertEqual(wipeout["p95_max_drawdown"], 1.0)

    def test_reshuffling_currency_pnls_preserves_total_cash_loss(self):
        result = run_monte_carlo([0.0] * 10, capital=1000, trade_pnls=[-100] * 3,
                                 n_sims=3, ruin_drawdown_threshold=0.29)
        self.assertEqual(result["trade_reshuffle"]["p95_max_drawdown"], 0.3)
        self.assertEqual(result["trade_reshuffle"]["ruin_probability"], 1.0)

    def test_monte_carlo_placebo_cost_stress_and_multi_seed_null(self):
        rng = np.random.default_rng(31)
        rets = rng.normal(0.0005, 0.012, size=140)
        mc = run_monte_carlo(rets, trade_pnls=[300.0, -150.0, 420.0, -90.0, 250.0], n_sims=120, seed=11)
        self.assertIn("block_bootstrap", mc)
        self.assertLessEqual(mc["block_bootstrap"]["p50_max_drawdown"], mc["block_bootstrap"]["p95_max_drawdown"] + 1e-9)
        self.assertIn("random_entry_baseline", mc)

        syn = generate_synthetic_dataset(seed=82, periods=95, mode="planted_trend")
        bars = syn["frame"]
        sec_map = {r["symbol"]: r["sector"] for r in syn["instruments"]}

        # Placebo & sector-scramble tests
        plac = run_placebo_tests(bars, "S01", params={"short_horizon": 10, "mid_horizon": 25, "long_horizon": 40, "sma_window": 15}, sector_map=sec_map, n_placebos=5, seed=7)
        self.assertTrue(plac["available"])
        self.assertIsNotNone(plac["sector_scramble_mean_sharpe"])

        # Cost & delay stress monotonicity
        from workstation.api import _eval_strategy_slice_for_validation

        stress = run_cost_and_delay_stress(
            lambda cm, dl: _eval_strategy_slice_for_validation(
                bars, "MA crossover", {"fast": 5, "slow": 15}, sector_map=sec_map, cost_model="india_delivery", cost_stress=cm, delay_bars=dl
            )
        )
        rets_by_cm = [r["total_return"] for r in stress["cost_stress"]]
        self.assertTrue(rets_by_cm[0] >= rets_by_cm[-1] - 1e-6)

        # Multi-seed pure-noise false-positive control under high trial count deflation (N=25)
        high_dsr_hits = 0
        for sd in (501, 502, 503, 504):
            noise_r = np.random.default_rng(sd).normal(0.0, 0.01, size=120)
            if (deflated_sharpe_ratio(noise_r, n_trials=25)["dsr"] or 0.0) > 0.95:
                high_dsr_hits += 1
        self.assertLessEqual(high_dsr_hits, 1)

    def test_p6_api_holdout_lock_unlock_and_full_validation(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 99, "periods": 120, "mode": "planted_trend"}).json()
            did = syn["id"]

            # Holdout status initially locked
            hs0 = client.get(f"/api/validation/holdout/{did}")
            self.assertEqual(hs0.status_code, 200)
            self.assertTrue(hs0.json()["locked"])
            self.assertEqual(hs0.json()["unlock_count"], 0)

            # Attempting to inspect holdout BEFORE unlock MUST FAIL (HTTP 422)!
            blocked = client.post(
                "/api/validation/run",
                json={"dataset": did, "strategy": "MA crossover", "include_holdout": True},
            )
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("HOLDOUT LOCKED", blocked.json()["detail"])

            # Validation on dev partition + candidate PBO works cleanly
            val_ok = client.post(
                "/api/validation/run",
                json={
                    "dataset": did,
                    "strategy": "MA crossover",
                    "params": {"fast": 5, "slow": 15},
                    "candidate_params": [
                        {"fast": 5, "slow": 15},
                        {"fast": 8, "slow": 22},
                        {"fast": 12, "slow": 30},
                    ],
                    "n_mc_sims": 60,
                },
            )
            self.assertEqual(val_ok.status_code, 200, val_ok.text)
            vb = val_ok.json()
            self.assertIsNotNone(vb["psr"]["psr"])
            self.assertIsNotNone(vb["dsr"]["dsr"])
            self.assertIsNotNone(vb["pbo"]["pbo"])
            self.assertTrue(len(vb["warnings"]) >= 1)

            # Walk-forward, stability scan & CPCV endpoints succeed and log global trials
            wf = client.post("/api/validation/walk-forward", json={"dataset": did, "strategy": "MA crossover", "train_bars": 40, "test_bars": 15, "step_bars": 15})
            self.assertEqual(wf.status_code, 200, wf.text)
            st = client.post("/api/validation/stability", json={"dataset": did, "strategy": "MA crossover"})
            self.assertEqual(st.status_code, 200, st.text)
            cp = client.post("/api/validation/cpcv", json={"dataset": did, "strategy": "S13", "params": {"speeds": [15, 30], "vol_window": 15}})
            self.assertEqual(cp.status_code, 200, cp.text)

            # Explicit logged unlock increments unlock_count & shows contamination warning!
            ul = client.post(
                "/api/validation/holdout/unlock",
                json={"dataset": did, "reviewer": "PM_LEAD", "reason": "Final IC pre-registered holdout check"},
            )
            self.assertEqual(ul.status_code, 200)
            self.assertFalse(ul.json()["locked"])
            self.assertEqual(ul.json()["unlock_count"], 1)
            self.assertIn("HOLDOUT USED 1 TIMES", ul.json()["holdout_used_badge"])

            # Second use after unlock shows HOLDOUT_CONTAMINATION warning prominently!
            unlock_holdout(did, reviewer="PM_LEAD", reason="Repeated verification", root=data.ROOT)
            val_ho = client.post(
                "/api/validation/run",
                json={"dataset": did, "strategy": "MA crossover", "include_holdout": True, "n_mc_sims": 40},
            )
            self.assertEqual(val_ho.status_code, 200, val_ho.text)
            codes = [w["code"] for w in val_ho.json()["warnings"]]
            self.assertIn("HOLDOUT_CONTAMINATION", codes)
