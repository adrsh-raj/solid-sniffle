"""Comprehensive verification suite for Phase P5: Portfolio Construction, Factor Risk, Attribution & Risk Engine."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.data_layer.synthetic import generate_synthetic_dataset
from workstation.portfolio import (
    PortfolioConstraints,
    build_factor_risk_model,
    compute_attribution,
    decompose_portfolio_risk,
    optimize_portfolio,
)
from workstation.risk import (
    RiskEngine,
    RiskLimits,
    ablate_risk_layers,
    compute_position_sizes,
    compute_tail_risk,
    evaluate_stress_scenarios,
)


class P5PortfolioRiskTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_root = data.ROOT
        self._tmp = tempfile.TemporaryDirectory()
        data.ROOT = Path(self._tmp.name)

    def tearDown(self) -> None:
        data.ROOT = self._old_root
        self._tmp.cleanup()

    def test_all_seven_optimizers_constraints_shadow_prices_lot_rounding_and_fallback(self):
        rng = np.random.default_rng(17)
        syms = ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF"]
        sector_map = {"AAA": "Banks", "BBB": "Banks", "CCC": "IT", "DDD": "IT", "EEE": "Auto", "FFF": "Pharma"}
        T = 80
        base = rng.normal(0.0005, 0.012, size=(T, 1))
        vols = np.array([0.008, 0.012, 0.015, 0.020, 0.025, 0.030])
        rets = base + rng.normal(0.0, 1.0, size=(T, 6)) * vols[None, :]
        signals = {"AAA": 1.6, "BBB": 1.1, "CCC": 0.8, "DDD": -0.3, "EEE": 0.5, "FFF": 0.2}
        prices = {"AAA": 250.0, "BBB": 400.0, "CCC": 600.0, "DDD": 300.0, "EEE": 150.0, "FFF": 500.0}
        lot_sizes = {"AAA": 10, "BBB": 5, "CCC": 5, "DDD": 10, "EEE": 10, "FFF": 5}
        adv_inr = {s: 5_000_000.0 for s in syms}

        cons = PortfolioConstraints(
            per_name_cap=0.30,
            sector_cap=0.45,
            gross_cap=0.95,
            net_min=0.50,
            net_max=0.95,
            capital=200_000.0,
            liquidity_pct_adv=0.20,
            min_cash_weight=0.05,
        )

        outputs = {}
        for method in ("equal", "inverse_vol", "erc", "hrp", "shrinkage_mvo", "black_litterman", "cost_aware"):
            res = optimize_portfolio(
                rets,
                syms,
                method=method,
                signals=signals,
                matured_ic=0.08,
                constraints=cons,
                sector_map=sector_map,
                adv_inr=adv_inr,
                prices=prices,
                lot_sizes=lot_sizes,
            )
            self.assertTrue(res["feasible"], f"{method} unexpectedly infeasible: {res}")
            self.assertEqual(res["constraint_residuals"]["per_name_max_violation"], 0.0)
            self.assertEqual(res["constraint_residuals"]["sector_cap_max_violation"], 0.0)
            self.assertLessEqual(res["gross_exposure"], cons.gross_cap + 1e-4)
            # Lot-size multiple check on final executable shares
            for s in syms:
                self.assertEqual(res["executable_shares"][s] % lot_sizes[s], 0)
            outputs[method] = res

        # Shrinkage MVO / BL / Cost-aware return non-empty dual shadow prices on binding constraints
        self.assertTrue(len(outputs["shrinkage_mvo"]["shadow_prices"]) >= 1)
        # Cost-aware with heavy prev-weight deviation cost yields strictly lower or equal turnover vs free MVO
        prev = {"AAA": 0.0, "BBB": 0.30, "CCC": 0.30, "DDD": 0.0, "EEE": 0.30, "FFF": 0.0}
        free_mvo = optimize_portfolio(
            rets, syms, method="shrinkage_mvo", expected_returns={s: 0.02 for s in syms},
            constraints=cons, sector_map=sector_map, adv_inr=adv_inr, prices=prices, prev_weights=prev,
        )
        heavy_cost = optimize_portfolio(
            rets, syms, method="cost_aware", expected_returns={s: 0.02 for s in syms},
            constraints=cons, sector_map=sector_map, adv_inr=adv_inr, prices=prices, prev_weights=prev,
            asset_cost_bps={s: 800.0 for s in syms},
        )
        self.assertLessEqual(heavy_cost["turnover"], free_mvo["turnover"] + 1e-4)

        # Infeasible constraints must trigger safe cash-hold fallback rather than illegal weights
        bad_cons = PortfolioConstraints(per_name_cap=0.10, sector_cap=0.15, net_min=0.95, net_max=1.0, capital=100_000.0)
        infeas = optimize_portfolio(rets, syms, method="shrinkage_mvo", signals=signals, constraints=bad_cons, sector_map=sector_map)
        self.assertFalse(infeas["feasible"])
        self.assertEqual(infeas["solver_status"], "infeasible_held_cash")
        self.assertEqual(infeas["cash_weight"], 1.0)

    def test_barra_factor_risk_model_reconciliation_and_attribution(self):
        syn = generate_synthetic_dataset(seed=52, periods=90, mode="planted_trend")
        bars = syn["frame"]
        sec_map = {r["symbol"]: r["sector"] for r in syn["instruments"]}
        rm = build_factor_risk_model(bars, sector_map=sec_map, lookback_days=50)
        self.assertTrue(rm["psd_verified"])
        self.assertIn("size", rm["disabled_factors"])
        self.assertIn("value", rm["disabled_factors"])
        self.assertIn("quality", rm["disabled_factors"])

        syms = rm["symbols"]
        w = {s: (0.25 if i % 2 == 0 else 0.08) for i, s in enumerate(syms)}
        wb = {s: 1.0 / len(syms) for s in syms}
        decomp = decompose_portfolio_risk(w, rm, benchmark_weights=wb)
        self.assertLess(decomp["variance_reconciliation_diff"], 1e-9)
        self.assertLess(decomp["component_sum_reconciliation_diff"], 1e-9)
        self.assertGreater(decomp["effective_number_of_bets"], 1.0)

        # Verify optional size/value/quality activate ONLY when provided
        mcaps = {s: float((i + 1) * 1e10) for i, s in enumerate(syms)}
        fvals = {s: {"value": float(i + 1), "quality": float(10 - i)} for i, s in enumerate(syms)}
        rm_full = build_factor_risk_model(
            bars, sector_map=sec_map, market_caps=mcaps, fundamentals=fvals, lookback_days=50
        )
        self.assertEqual(rm_full["disabled_factors"], {})
        self.assertIn("size", rm_full["factor_names"])

        # Attribution reconciles exactly
        last_f = rm["factor_returns_history"][-1]
        B = np.asarray(rm["B"], dtype=float)
        asset_r = {s: float((B @ np.asarray(last_f))[i] + rm["specific_residuals_history"][-1][i]) for i, s in enumerate(syms)}
        attr = compute_attribution(
            portfolio_weights=w,
            benchmark_weights=wb,
            asset_returns=asset_r,
            sector_map=sec_map,
            risk_model=rm,
            realized_factor_returns=last_f,
            transaction_cost_inr=120.0,
            slippage_inr=30.0,
            capital=100_000.0,
        )
        self.assertTrue(attr["brinson_totals"]["sum_reconciles_to_active"])
        self.assertLess(attr["factor_reconciliation_diff"], 1e-9)
        self.assertAlmostEqual(
            attr["net_return"], attr["gross_return"] - (120.0 + 30.0) / 100_000.0, places=6
        )

    def test_independent_risk_engine_sizing_tail_stress_and_ablation(self):
        rng = np.random.default_rng(77)
        syms = ["BANK_A", "BANK_B", "IT_A", "IT_B"]
        sec_map = {"BANK_A": "Banks", "BANK_B": "Banks", "IT_A": "IT", "IT_B": "IT"}
        hist_r = rng.normal(0.0004, 0.015, size=(120, 4))

        for m in ("fixed_fractional", "ewma_vol", "garch_vol", "fractional_kelly"):
            sz = compute_position_sizes(syms, method=m, returns_history=hist_r, signals={s: 1.0 for s in syms})
            self.assertEqual(set(sz.keys()), set(syms))
            self.assertTrue(all(abs(v) > 0.0 for v in sz.values()))

        # RiskEngine blocks unborrowed overnight cash shorts and tracks drawdown hysteresis
        limits = RiskLimits(per_position_cap=0.30, sector_cap=0.45, gross_cap=0.90, hysteresis_recovery=0.03)
        eng = RiskEngine(limits)
        res1 = eng.evaluate_targets(
            {"BANK_A": 0.45, "BANK_B": 0.35, "IT_A": -0.25, "IT_B": 0.25},
            timestamp="2025-05-01T15:30:00+05:30",
            drawdown=0.06,
            sector_map=sec_map,
            short_leg_policy="LONG_ONLY",
        )
        self.assertEqual(res1["approved_weights"]["IT_A"], 0.0)
        self.assertIn("IT_A", res1["rejected_symbols"])
        self.assertEqual(res1["budget_multiplier"], 0.75)
        self.assertTrue(any(ev["rule"] == "drawdown_ladder" for ev in res1["risk_events"]))

        # Partial DD improvement inside hysteresis band keeps 0.75 multiplier (no ping-pong)
        res2 = eng.evaluate_targets({"BANK_A": 0.2, "IT_B": 0.2}, timestamp="2025-05-02T15:30:00+05:30", drawdown=0.035)
        self.assertEqual(res2["budget_multiplier"], 0.75)
        # Deeper recovery below (0.05 - 0.03 = 0.02) restores multiplier to 1.0
        res3 = eng.evaluate_targets({"BANK_A": 0.2, "IT_B": 0.2}, timestamp="2025-05-05T15:30:00+05:30", drawdown=0.01)
        self.assertEqual(res3["budget_multiplier"], 1.0)

        # Layer ablation quantifies control impact
        ab = ablate_risk_layers(
            {"BANK_A": 0.50, "BANK_B": 0.40, "IT_A": 0.30, "IT_B": 0.20},
            limits=limits,
            timestamp="2025-05-06T15:30:00+05:30",
            drawdown=0.11,
            sector_map=sec_map,
        )
        self.assertGreater(ab["ALL_LAYERS_OFF"]["gross_approved"], ab["ALL_LAYERS_ON"]["gross_approved"])
        self.assertGreater(ab["WITHOUT_drawdown_ladder"]["gross_delta_vs_all_on"], 0.0)

        # Tail risk: full sample fits EVT vs tiny sample (< 15 exceedances) marks EVT None cleanly
        tail_ok = compute_tail_risk(rng.standard_t(df=4, size=250) * 0.012)
        self.assertIsNotNone(tail_ok["historical"]["var"])
        self.assertIsNotNone(tail_ok["cornish_fisher"]["cvar_es"])
        self.assertIsNotNone(tail_ok["evt"]["var"])

        tail_short = compute_tail_risk(hist_r[:30, 0])
        self.assertIsNone(tail_short["evt"])
        self.assertEqual(tail_short["evt_undefined_reason"], "insufficient_tail_exceedances_min_15")

        # Stress tests
        syn = generate_synthetic_dataset(seed=88, periods=60, mode="planted_trend")
        stress = evaluate_stress_scenarios(
            weights={"BANK_A": 0.35, "BANK_B": 0.25, "IT_A": 0.20, "IT_B": 0.20},
            sector_map=sec_map,
            cov_matrix=np.cov(hist_r.T),
            symbols=syms,
            bars=syn["frame"],
        )
        self.assertEqual(len(stress["historical_scenarios"]), 6)
        self.assertTrue(any(h["status"] == "HISTORICAL_DATES_MISSING_FROM_DATASET" for h in stress["historical_scenarios"]))
        self.assertEqual(len(stress["hypothetical_scenarios"]), 6)

    def test_p5_api_endpoints_integration(self):
        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 41, "periods": 90, "mode": "planted_trend"}).json()
            did = syn["id"]

            r_opt = client.post(
                "/api/portfolio/optimize",
                json={
                    "dataset": did,
                    "method": "cost_aware",
                    "strategy": "S19",
                    "params": {"mom_window": 40, "quality_window": 25, "vol_window": 20},
                },
            )
            self.assertEqual(r_opt.status_code, 200, r_opt.text)
            opt_body = r_opt.json()
            self.assertIn("executable_weights", opt_body)
            self.assertIn("risk_decomposition", opt_body)
            self.assertLess(opt_body["risk_decomposition"]["component_sum_reconciliation_diff"], 1e-8)

            r_fm = client.post("/api/risk/factor-model", json={"dataset": did})
            self.assertEqual(r_fm.status_code, 200, r_fm.text)
            self.assertTrue(r_fm.json()["psd_verified"])

            r_ev = client.post(
                "/api/risk/evaluate",
                json={
                    "dataset": did,
                    "proposed_weights": {"SYN_BANK_A": 0.45, "SYN_IT_A": -0.25, "SYN_AUTO_A": 0.30},
                    "drawdown": 0.11,
                },
            )
            self.assertEqual(r_ev.status_code, 200, r_ev.text)
            ev_body = r_ev.json()
            self.assertIn("SYN_IT_A", ev_body["gate"]["rejected_symbols"])
            self.assertIn("hypothetical_scenarios", ev_body["stress_scenarios"])

            r_ab = client.post(
                "/api/risk/layer-ablation",
                json={
                    "dataset": did,
                    "proposed_weights": {"SYN_BANK_A": 0.45, "SYN_IT_A": 0.35},
                    "drawdown": 0.08,
                },
            )
            self.assertEqual(r_ab.status_code, 200, r_ab.text)
            self.assertIn("ALL_LAYERS_ON", r_ab.json()["ablation"])
