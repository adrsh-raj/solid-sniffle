from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.engine.capacity import analyze_capacity, days_to_liquidate
from workstation.engine.costs import IndiaCostModel
from workstation.engine.kernel import execute_single_symbol
from workstation.engine.metrics import compute_metrics
from workstation.engine.parity import check_full_parity, detect_lookahead
from workstation.strategies.ma import Parameters


class P2EngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.original_root)
        self.bars = pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-05", periods=8, tz="Asia/Kolkata"),
                "symbol": ["INFY"] * 8,
                "open": [100.0, 102.0, 104.0, 106.0, 101.0, 99.0, 100.0, 105.0],
                "high": [103.0, 105.0, 107.0, 108.0, 103.0, 101.0, 103.0, 107.0],
                "low": [99.0, 101.0, 103.0, 100.0, 98.0, 97.0, 99.0, 104.0],
                "close": [101.0, 104.0, 106.0, 102.0, 99.0, 98.0, 102.0, 106.0],
                "volume": [100, 100, 100, 100, 100, 100, 100, 100],
            }
        )

    def test_hand_calculated_ledger_and_accounting_invariants(self):
        # Hand-check partial fill + lot rounding + delay_bars
        bars = pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-05", periods=5, tz="Asia/Kolkata"),
                "symbol": ["TCS"] * 5,
                "open": [10.0, 10.0, 10.0, 12.0, 15.0],
                "high": [10.0, 11.0, 12.0, 15.0, 16.0],
                "low": [10.0, 10.0, 10.0, 12.0, 15.0],
                "close": [10.0, 11.0, 11.5, 14.0, 16.0],
                "volume": [50, 50, 6, 50, 50],
            }
        )
        # Signal True on bar 1 (fast=1, slow=2), fill at bar 2 open=10.
        # Bar 2 volume=6 * participation_cap=0.5 => max 3 shares; lot_size=2 => 2 shares filled!
        res = execute_single_symbol(
            bars,
            Parameters(fast=1, slow=2),
            capital=100.0,
            participation_cap=0.5,
            lot_size=2,
            partial_fill_policy="limit_to_participation",
        )
        self.assertEqual(res["fills"][0]["quantity"], 2)
        self.assertGreater(res["fills"][0]["residual_qty"], 0)
        self.assertEqual(res["ledger"][2]["shares"], 2)
        self.assertEqual(res["ledger"][2]["cash"], 80.0)
        self.assertEqual(res["ledger"][2]["nav"], 80.0 + 2 * 11.5)
        self.assertTrue(all(row["reconciled"] for row in res["ledger"]))

        # Drop policy skips partial fill on bar 2 entirely
        dropped = execute_single_symbol(
            bars.iloc[:3],
            Parameters(fast=1, slow=2),
            capital=100.0,
            participation_cap=0.5,
            lot_size=2,
            partial_fill_policy="drop",
        )
        self.assertEqual(len(dropped["fills"]), 0)
        self.assertTrue(any(e["verdict"] == "REJECTED" for e in dropped["risk_events"]))

        # Carry next bar carries unfilled residual to bar 3
        carried = execute_single_symbol(
            bars,
            Parameters(fast=1, slow=2),
            capital=100.0,
            participation_cap=0.5,
            lot_size=2,
            partial_fill_policy="carry_next_bar",
        )
        self.assertGreaterEqual(len(carried["fills"]), 2)
        self.assertEqual(carried["fills"][0]["fill_bar"], 2)
        self.assertEqual(carried["fills"][1]["fill_bar"], 3)

        # delay_bars=1 shifts fill from bar 2 to bar 3
        delayed = execute_single_symbol(
            bars,
            Parameters(fast=1, slow=2),
            capital=100.0,
            delay_bars=1,
        )
        self.assertEqual(delayed["fills"][0]["fill_bar"], 3)

    def test_full_event_vectorised_parity(self):
        bars = self.bars.copy()
        bars["share_multiplier"] = [1.0, 1.0, 1.0, 2.0, 1.0, 1.0, 1.0, 1.0]
        bars["dividend"] = [0.0, 0.0, 0.0, 1.5, 0.0, 0.0, 0.0, 0.0]
        for strat in ("MA crossover", "Channel breakout", "Channel reversal"):
            rep = check_full_parity(
                bars,
                Parameters(fast=1, slow=2),
                capital=10000.0,
                strategy=strat,
                adjusted=True,
                cost_model="india_delivery",
                slippage_model="sqrt_impact",
                impact_bps=10.0,
                participation_cap=0.5,
            )
            self.assertTrue(rep["parity_ok"], f"{strat} parity mismatch: {rep['mismatches']}")

    def test_lookahead_detector_and_negative_control(self):
        # Causal strategy passes
        causal = detect_lookahead(
            self.bars,
            lambda df: execute_single_symbol(
                df, Parameters(fast=1, slow=3), capital=10000.0, cost_model="india_delivery"
            ),
            check_cutoff=4,
        )
        self.assertTrue(causal["causal"], causal["violations"])

        # Deliberately leaky negative control (uses full-series future max) MUST be caught
        def leaky_runner(df: pd.DataFrame):
            leaky_sig = df["close"] < df["close"].iloc[-1]
            return execute_single_symbol(
                df, Parameters(fast=1, slow=2), capital=10000.0, custom_targets=leaky_sig
            )

        leaky = detect_lookahead(self.bars, leaky_runner, check_cutoff=4)
        self.assertFalse(leaky["causal"])
        self.assertTrue(len(leaky["violations"]) > 0)

    def test_india_cost_model_slippage_and_stress(self):
        delivery = IndiaCostModel("india_delivery", slippage_model="fixed_bps", slippage_bps=10.0)
        self.assertEqual(delivery.basis, "illustrative")
        buy_cost = delivery.estimate_cost(side="BUY", quantity=100, price=100.0)
        sell_cost = delivery.estimate_cost(side="SELL", quantity=100, price=100.0)
        # Buy pays stamp + no DP; sell pays DP + no stamp
        self.assertGreater(buy_cost["breakdown"]["stamp"], 0.0)
        self.assertEqual(buy_cost["breakdown"]["dp"], 0.0)
        self.assertEqual(sell_cost["breakdown"]["stamp"], 0.0)
        self.assertGreater(sell_cost["breakdown"]["dp"], 0.0)
        # GST is strictly 18% on brokerage + exchange + sebi (not STT or stamp)
        taxable = buy_cost["breakdown"]["brokerage"] + buy_cost["breakdown"]["exchange"] + buy_cost["breakdown"]["sebi"]
        self.assertAlmostEqual(buy_cost["breakdown"]["gst"], round(taxable * 0.18, 2), places=2)

        # Cost stress 2x doubles variable costs + slippage
        stressed = IndiaCostModel("india_delivery", slippage_model="fixed_bps", slippage_bps=10.0, cost_stress=2.0)
        buy_stressed = stressed.estimate_cost(side="BUY", quantity=100, price=100.0)
        self.assertAlmostEqual(buy_stressed["slippage_cost"], 2.0 * buy_cost["slippage_cost"], places=2)
        self.assertGreater(buy_stressed["total_cost"], buy_cost["total_cost"])

        # Half-spread slippage requires bid/ask
        hs = IndiaCostModel("zero", slippage_model="half_spread")
        with self.assertRaisesRegex(ValueError, "bid and ask"):
            hs.estimate_cost(side="BUY", quantity=10, price=100.0)
        hs_ok = hs.estimate_cost(side="BUY", quantity=10, price=100.0, bid=99.5, ask=100.5)
        self.assertAlmostEqual(hs_ok["slippage_cost"], 5.0, places=2)

        # Vol-scaled and sqrt-impact slippage
        vs = IndiaCostModel("zero", slippage_model="volatility_scaled", slippage_bps=15.0)
        self.assertGreater(vs.estimate_cost(side="BUY", quantity=10, price=100.0, volatility=0.03)["slippage_cost"], 0.0)
        sq = IndiaCostModel("zero", slippage_model="sqrt_impact", impact_bps=20.0)
        c_small = sq.estimate_cost(side="BUY", quantity=100, price=100.0, adv=10000.0)["slippage_cost"]
        c_large = sq.estimate_cost(side="BUY", quantity=400, price=100.0, adv=10000.0)["slippage_cost"]
        # 4x quantity doubles sqrt(q/adv), so per-unit slippage doubles and total slippage is 8x
        self.assertAlmostEqual(c_large / 400.0, 2.0 * (c_small / 100.0), places=4)
        self.assertAlmostEqual(c_large, 8.0 * c_small, places=2)

    def test_short_leg_policy_and_corp_actions(self):
        short_targets = pd.Series([-1, -1, -1, 0, 0, 0, 0, 0])
        # LONG_ONLY blocks short entry cleanly
        long_only = execute_single_symbol(
            self.bars,
            Parameters(fast=1, slow=2),
            capital=10000.0,
            short_leg_policy="LONG_ONLY",
            custom_targets=short_targets,
        )
        self.assertEqual(len(long_only["fills"]), 0)
        self.assertTrue(any(e["rule"] == "short_leg_policy" and e["verdict"] == "REJECTED" for e in long_only["risk_events"]))

        # INTRADAY rejects daily bars
        with self.assertRaisesRegex(ValueError, "intraday_bars"):
            execute_single_symbol(self.bars, Parameters(fast=1, slow=2), capital=10000.0, short_leg_policy="INTRADAY")

        # INTRADAY allows short on intraday bars and squares off before end of day
        intraday_bars = pd.DataFrame({
            "timestamp": pd.to_datetime([
                "2026-01-05 09:30:00+05:30",
                "2026-01-05 11:30:00+05:30",
                "2026-01-05 15:15:00+05:30",
                "2026-01-06 09:30:00+05:30",
            ]),
            "symbol": ["INFY"] * 4,
            "open": [100.0, 100.0, 95.0, 96.0],
            "high": [101.0, 100.0, 96.0, 97.0],
            "low": [99.0, 95.0, 94.0, 95.0],
            "close": [100.0, 96.0, 94.0, 96.0],
            "volume": [1000] * 4,
        })
        intra_res = execute_single_symbol(
            intraday_bars,
            Parameters(fast=1, slow=2),
            capital=10000.0,
            short_leg_policy="INTRADAY",
            custom_targets=pd.Series([-1, -1, 0, 0]),
        )
        self.assertEqual(intra_res["ledger"][2]["shares"], 0)  # squared off on 2026-01-05 close
        self.assertTrue(any(f.get("square_off") for f in intra_res["fills"]))

        # FUTURES rejects missing chain unless declared
        with self.assertRaisesRegex(ValueError, "fno_chain"):
            execute_single_symbol(self.bars, Parameters(fast=1, slow=2), capital=10000.0, short_leg_policy="FUTURES")

        fut_res = execute_single_symbol(
            self.bars,
            Parameters(fast=1, slow=2),
            capital=100000.0,
            short_leg_policy="FUTURES",
            has_futures_chain=True,
            lot_size=25,
            cost_model="india_futures",
            custom_targets=short_targets,
        )
        self.assertTrue(len(fut_res["fills"]) >= 1)
        self.assertEqual(fut_res["fills"][0]["quantity"] % 25, 0)

    def test_capacity_curve_and_liquidation_days(self):
        self.assertAlmostEqual(days_to_liquidate(100, 1000.0, 0.10), 1.0)
        self.assertIsNone(days_to_liquidate(100, 0.0, 0.10))

        # Larger synthetic series with trades
        rng = np.random.default_rng(7)
        n = 60
        closes = 100.0 * np.exp(np.cumsum(rng.normal(0.002, 0.015, n)))
        opens = np.r_[100.0, closes[:-1]]
        df = pd.DataFrame({
            "timestamp": pd.bdate_range("2026-01-01", periods=n, tz="Asia/Kolkata"),
            "symbol": ["CAPTEST"] * n,
            "open": opens,
            "high": np.maximum(opens, closes) * 1.01,
            "low": np.minimum(opens, closes) * 0.99,
            "close": closes,
            "volume": [10000] * n,
        })
        cap = analyze_capacity(
            df,
            Parameters(fast=2, slow=5),
            aum_levels=[100_000.0, 5_000_000.0, 50_000_000.0],
            impact_bps=50.0,
            participation_cap=0.10,
        )
        self.assertEqual(len(cap["curve"]), 3)
        self.assertLess(cap["curve"][-1]["fill_rate"], cap["curve"][0]["fill_rate"] + 1e-9)

    def test_metrics_against_hand_calculated_values(self):
        # Equities [100, 110, 99, 118.8] -> returns [+0.10, -0.10, +0.20]
        ledger = [
            {"bar": 0, "timestamp": "2026-01-05T00:00:00+05:30", "open": 100.0, "high": 100.0, "low": 99.0, "close": 100.0, "shares": 1, "equity": 100.0, "drawdown": 0.0},
            {"bar": 1, "timestamp": "2026-01-06T00:00:00+05:30", "open": 100.0, "high": 112.0, "low": 95.0, "close": 110.0, "shares": 1, "equity": 110.0, "drawdown": 0.0},
            {"bar": 2, "timestamp": "2026-01-07T00:00:00+05:30", "open": 110.0, "high": 110.0, "low": 98.0, "close": 99.0, "shares": 1, "equity": 99.0, "drawdown": 0.10},
            {"bar": 3, "timestamp": "2026-01-08T00:00:00+05:30", "open": 99.0, "high": 120.0, "low": 99.0, "close": 118.8, "shares": 0, "equity": 118.8, "drawdown": 0.0},
        ]
        fills = [
            {"id": 1, "signal_bar": 0, "fill_bar": 1, "timestamp": "2026-01-06T00:00:00+05:30", "symbol": "X", "side": "BUY", "quantity": 1, "price": 100.0, "execution_price": 100.0, "total_cost": 1.0, "slippage_cost": 0.0},
            {"id": 2, "signal_bar": 2, "fill_bar": 3, "timestamp": "2026-01-08T00:00:00+05:30", "symbol": "X", "side": "SELL", "quantity": 1, "price": 119.8, "execution_price": 119.8, "total_cost": 1.0, "slippage_cost": 0.0},
        ]
        m = compute_metrics(ledger, fills, capital=100.0, benchmark_returns=[0.05, -0.05, 0.10])
        self.assertAlmostEqual(m["summary"]["total_return"], 0.188, places=6)
        self.assertAlmostEqual(m["summary"]["max_drawdown"], 0.10, places=6)
        self.assertAlmostEqual(m["summary"]["net_pnl"], 18.8, places=6)
        self.assertAlmostEqual(m["summary"]["gross_pnl"], 20.8, places=6)
        self.assertEqual(m["summary"]["trade_count"], 1)
        self.assertAlmostEqual(m["trades"][0]["mae_pct"], -0.05, places=4)
        self.assertAlmostEqual(m["trades"][0]["mfe_pct"], 0.20, places=4)
        self.assertAlmostEqual(m["detailed"]["beta"]["value"], 2.0, places=4)

        # Flat equity -> zero variance => sharpe is None with explicit reason (never NaN)
        flat_ledger = [
            {"bar": i, "timestamp": f"2026-01-0{i+5}T00:00:00+05:30", "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "shares": 0, "equity": 100.0, "drawdown": 0.0}
            for i in range(4)
        ]
        flat_m = compute_metrics(flat_ledger, [], capital=100.0)
        self.assertIsNone(flat_m["detailed"]["sharpe"]["value"])
        self.assertEqual(flat_m["detailed"]["sharpe"]["undefined_reason"], "zero_return_variance")

    def test_p2_api_runs_costs_capacity_and_cache(self):
        with TestClient(app) as client:
            scheds = client.get("/api/cost-models")
            self.assertEqual(scheds.status_code, 200)
            self.assertIn("india_delivery", [s["id"] for s in scheds.json()["schedules"]])

            syn = client.post("/api/datasets/synthetic", json={"seed": 7, "periods": 60, "mode": "planted_trend"}).json()
            r0 = client.post(
                "/api/runs",
                json={
                    "dataset": syn["id"],
                    "symbol": "SYN_BANK_A",
                    "params": {"fast": 2, "slow": 5},
                    "capital": 100000,
                    "cost_model": "india_delivery",
                    "slippage_model": "sqrt_impact",
                    "impact_bps": 15.0,
                    "include_analytics": True,
                },
            )
            self.assertEqual(r0.status_code, 200, r0.text)
            body0 = r0.json()
            self.assertIn("cost_attribution", body0)
            self.assertIn("analytics", body0)

            r_stress = client.post(
                "/api/runs",
                json={
                    "dataset": syn["id"],
                    "symbol": "SYN_BANK_A",
                    "params": {"fast": 2, "slow": 5},
                    "capital": 100000,
                    "cost_model": "india_delivery",
                    "slippage_model": "sqrt_impact",
                    "impact_bps": 15.0,
                    "cost_stress": 2.0,
                    "include_analytics": True,
                },
            )
            self.assertEqual(r_stress.status_code, 200)
            self.assertNotEqual(body0["id"], r_stress.json()["id"])

            cap = client.post(
                "/api/capacity",
                json={
                    "dataset": syn["id"],
                    "symbol": "SYN_BANK_A",
                    "params": {"fast": 2, "slow": 5},
                    "aum_levels": [100000, 1000000, 10000000],
                },
            )
            self.assertEqual(cap.status_code, 200, cap.text)
            self.assertEqual(len(cap.json()["curve"]), 3)

    def test_no_live_order_placement_code(self):
        root = Path(__file__).resolve().parents[2]
        forbidden = re.compile(
            r"(place_order|kite\.place_order|/v2/order/place|/v3/order/place|orders/regular)",
            re.IGNORECASE,
        )
        violations: list[str] = []
        for folder in (root / "src", root / "workstation"):
            for path in folder.rglob("*.py"):
                if "tests" in path.parts or ".venv" in path.parts:
                    continue
                text = path.read_text(encoding="utf-8", errors="ignore")
                if forbidden.search(text):
                    violations.append(str(path))
        self.assertEqual(violations, [], f"Forbidden live order patterns found: {violations}")
