from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st

from workstation import data
from workstation.api import app
from workstation.data_layer.calendar import (
    evaluate_sessions_against_calendar,
    import_authoritative_calendar,
    list_calendars,
)
from workstation.data_layer.reference import compute_capability_matrix
from workstation.data_layer.store import connect
from workstation.data_layer.upstox_institutional import (
    resolve_isin_to_instrument_key,
    sync_upstox_instrument_master,
    sync_upstox_intraday,
)
from workstation.engine.costs import IndiaCostModel, register_fee_schedule
from workstation.engine.kernel import execute_single_symbol
from workstation.engine.parity import check_full_parity
from workstation.strategies.ma import Parameters


class P1P2RemediationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_multi_year_calendar_registry_states_and_blocking(self):
        # Register 2025 NSE CM calendar via authoritative CSV import
        dates_2025 = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", "2025-12-31") if d.strftime("%Y-%m-%d") != "2025-01-26"]
        csv_bytes = ("session_date,holiday_classification\n" + "\n".join(f"{d},REGULAR_SESSION" for d in dates_2025)).encode()
        imported = import_authoritative_calendar(
            csv_bytes,
            "nse_2025.csv",
            calendar_id="NSE_CM_2025_VERIFIED",
            exchange="NSE",
            market_segment="CM",
            source_reference="NSE-Circular-2025",
            coverage_start="2025-01-01",
            coverage_end="2025-12-31",
            root=data.ROOT,
        )
        self.assertEqual(imported["verification_status"], "VERIFIED")
        self.assertEqual(imported["timezone"], "Asia/Kolkata")
        self.assertTrue(imported["content_hash"])

        # Add a holiday explicitly and verify multi-year span 2025-12-29 .. 2026-01-09 matches VERIFIED across both years
        bars_span = pd.DataFrame({
            "timestamp": pd.date_range("2025-12-29", "2026-01-09", freq="B", tz="Asia/Kolkata"),
            "symbol": "INFY",
            "open": 1500.0,
            "high": 1510.0,
            "low": 1495.0,
            "close": 1505.0,
            "volume": 10000.0,
        })
        span_res = evaluate_sessions_against_calendar(bars_span, root=data.ROOT)
        self.assertEqual(span_res["calendar_state"], "VERIFIED")
        self.assertTrue(span_res["calendar_verified_for_acceptance"])

        # Partial coverage: 2024 + 2025 bars -> PARTIAL (never silently VERIFIED!)
        bars_partial = pd.DataFrame({
            "timestamp": pd.to_datetime(["2024-12-30", "2025-01-02"]).tz_localize("Asia/Kolkata"),
            "symbol": "INFY",
            "open": 1500.0,
            "high": 1510.0,
            "low": 1495.0,
            "close": 1505.0,
            "volume": 10000.0,
        })
        part_res = evaluate_sessions_against_calendar(bars_partial, root=data.ROOT)
        self.assertEqual(part_res["calendar_state"], "PARTIAL")
        self.assertFalse(part_res["calendar_verified_for_acceptance"])
        with self.assertRaisesRegex(ValueError, "partially covered"):
            evaluate_sessions_against_calendar(bars_partial, require_verified_calendar=True, root=data.ROOT)

        # OUTSIDE_COVERAGE for 2022 bars against NSE_EQUITY_2026_V1
        bars_old = bars_partial.assign(timestamp=pd.to_datetime(["2022-01-03", "2022-01-04"]).tz_localize("Asia/Kolkata"))
        out_res = evaluate_sessions_against_calendar(bars_old, calendar_id="NSE_EQUITY_2026_V1", root=data.ROOT)
        self.assertEqual(out_res["calendar_state"], "OUTSIDE_COVERAGE")
        self.assertFalse(out_res["calendar_verified_for_acceptance"])

        # UNVERIFIED when no calendar covers 2022
        unver_res = evaluate_sessions_against_calendar(bars_old, root=data.ROOT)
        self.assertEqual(unver_res["calendar_state"], "UNVERIFIED")
        self.assertFalse(unver_res["calendar_verified_for_acceptance"])

        # API /api/runs enforces require_verified_calendar blocking on unverified dataset
        with TestClient(app) as client:
            cals = client.get("/api/calendars").json()
            self.assertIn("VERIFIED", cals["states"])
            self.assertTrue(any(c["calendar_id"] == "NSE_CM_2025_VERIFIED" for c in list_calendars(data.ROOT)))
            syn = client.post("/api/datasets/synthetic", json={"seed": 11, "periods": 40, "start_date": "2022-01-03"}).json()
            blocked = client.post(
                "/api/runs",
                json={
                    "dataset": syn["id"],
                    "symbol": "SYN_BANK_A",
                    "params": {"fast": 2, "slow": 5},
                    "require_verified_calendar": True,
                },
            )
            self.assertEqual(blocked.status_code, 422)
            self.assertIn("UNVERIFIED", blocked.json()["detail"])

    def test_hand_calculated_india_cost_components_and_modes(self):
        # Register a VERIFIED_HISTORICAL 2025 schedule and verify every single component to the paisa
        register_fee_schedule(
            {
                "schedule_id": "nse_verified_2025",
                "version": "nse-eq-2025-verified",
                "exchange": "NSE",
                "segment": "NSE_EQ",
                "classification": "delivery",
                "effective_from": "2025-01-01",
                "effective_to": "2025-12-31",
                "cost_mode": "VERIFIED_HISTORICAL",
                "source_reference": "NSE/SEBI 2025 statutory tariff + flat INR 20 broker",
                "verification_status": "VERIFIED",
                "brokerage_bps": 100.0,
                "brokerage_max_inr": 20.0,
                "stt_buy_bps": 10.0,
                "stt_sell_bps": 10.0,
                "exchange_txn_bps": 0.297,
                "sebi_bps": 0.01,
                "stamp_buy_bps": 1.5,
                "gst_rate": 0.18,
                "dp_sell_inr": 15.93,
                "borrow_daily_bps": 5.0,
            },
            root=data.ROOT,
        )
        m = IndiaCostModel("nse_verified_2025", cost_mode="VERIFIED_HISTORICAL", root=data.ROOT)
        # Hand calculation for BUY qty=100, px=1000 => notional = 100,000.00 INR
        # brokerage = min(1000, 20) = 20.00
        # stt = 100,000 * 10/10000 = 100.00
        # exchange = 100,000 * 0.297/10000 = 2.97
        # sebi = 100,000 * 0.01/10000 = 0.10
        # stamp = 100,000 * 1.5/10000 = 15.00
        # gst = round((20.00 + 2.97 + 0.10) * 0.18, 2) = round(4.1526, 2) = 4.15
        # dp = 0.00
        buy = m.estimate_cost(side="BUY", quantity=100, price=1000.0, trade_date="2025-06-15")
        self.assertEqual(buy["cost_mode"], "VERIFIED_HISTORICAL")
        self.assertTrue(buy["promotable_as_verified_net"])
        self.assertEqual(buy["brokerage_charges"], 20.00)
        self.assertEqual(buy["breakdown"]["stt"], 100.00)
        self.assertEqual(buy["breakdown"]["exchange"], 2.97)
        self.assertEqual(buy["breakdown"]["sebi"], 0.10)
        self.assertEqual(buy["breakdown"]["stamp"], 15.00)
        self.assertEqual(buy["breakdown"]["gst"], 4.15)
        self.assertEqual(buy["breakdown"]["dp"], 0.00)
        self.assertAlmostEqual(buy["statutory_and_exchange_charges"], 122.22, places=2)
        self.assertAlmostEqual(buy["total_cost"], 142.22, places=2)

        # Retroactive check: querying 2024 trade date under VERIFIED_HISTORICAL MUST fail!
        with self.assertRaisesRegex(ValueError, "Retroactive fee application rejected"):
            m.estimate_cost(side="BUY", quantity=100, price=1000.0, trade_date="2024-06-15")

        # Illustrative schedule cannot run as VERIFIED_HISTORICAL
        with self.assertRaisesRegex(ValueError, "cannot run under VERIFIED_HISTORICAL"):
            IndiaCostModel("india_delivery", cost_mode="VERIFIED_HISTORICAL", root=data.ROOT)

        # Options classification hand calculation
        opt = IndiaCostModel("india_options", root=data.ROOT)
        # BUY 100 @ 100 => notional = 10,000; brok=20.00, stt=0, stamp=0.30, exch=35.03, sebi=0.01, gst=round((20+35.03+0.01)*0.18, 2)=9.91
        opt_buy = opt.estimate_cost(side="BUY", quantity=100, price=100.0, trade_date="2025-06-15")
        self.assertEqual(opt_buy["cost_mode"], "ILLUSTRATIVE")
        self.assertFalse(opt_buy["promotable_as_verified_net"])
        self.assertEqual(opt_buy["breakdown"]["brokerage"], 20.0)
        self.assertEqual(opt_buy["breakdown"]["stt"], 0.0)
        self.assertEqual(opt_buy["breakdown"]["stamp"], 0.30)
        self.assertEqual(opt_buy["breakdown"]["exchange"], 35.03)
        self.assertEqual(opt_buy["breakdown"]["gst"], 9.91)

        # Short borrow carry fee test via kernel
        bars = pd.DataFrame({
            "timestamp": pd.date_range("2025-06-02", periods=4, tz="Asia/Kolkata"),
            "symbol": ["FUTSYM"] * 4,
            "open": [100.0] * 4,
            "high": [101.0] * 4,
            "low": [99.0] * 4,
            "close": [100.0] * 4,
            "volume": [10000.0] * 4,
        })
        short_res = execute_single_symbol(
            bars,
            Parameters(fast=1, slow=2),
            capital=100000.0,
            short_leg_policy="FUTURES",
            has_futures_chain=True,
            cost_model="nse_verified_2025",
            cost_mode="VERIFIED_HISTORICAL",
            custom_targets=pd.Series([-1, -1, -1, 0]),
        )
        self.assertGreater(short_res["cost_attribution"]["borrow_charges"], 0.0)
        self.assertTrue(all(r["reconciled"] for r in short_res["ledger"]))

    def test_upstox_chunking_auth_fail_fast_and_isin_master(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if "UNAUTHORIZED" in request.url.path:
                return httpx.Response(401, json={"status": "error"})
            parts = request.url.path.split("/")
            end_d = parts[-2]
            start_d = parts[-1]
            candles = [[f"{start_d}T09:15:00+05:30", 100.0, 101.0, 99.0, 100.5, 500, 0]]
            if start_d != end_d:
                candles.append([f"{end_d}T15:25:00+05:30", 101.0, 102.0, 100.0, 101.5, 600, 0])
            return httpx.Response(200, json={"status": "success", "data": {"candles": candles}})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch.dict("os.environ", {"UPSTOX_ACCESS_TOKEN": "tok-test-123"}):
            # 45 days at 5m MUST chunk into 2 calls (<= 30 days each)
            res = sync_upstox_intraday(
                instrument_key="NSE_EQ|INE009A01021",
                symbol="INFY",
                interval_minutes=5,
                start=date(2026, 1, 1),
                end=date(2026, 2, 14),
                root=data.ROOT,
                http_client=client,
            )
            self.assertGreaterEqual(len(calls), 2)
            self.assertGreaterEqual(res["rows"], 3)

            # 401 auth failure fails fast on 1 attempt without retry
            calls.clear()
            with self.assertRaisesRegex(ValueError, "HTTP 401"):
                sync_upstox_intraday(
                    instrument_key="NSE_EQ|UNAUTHORIZED",
                    symbol="BAD",
                    interval_minutes=5,
                    start=date(2026, 1, 1),
                    end=date(2026, 1, 2),
                    root=data.ROOT,
                    http_client=client,
                )
            self.assertEqual(len(calls), 1)

        # Instrument master sync + ISIN resolution + capability matrix DuckDB registration
        sync_upstox_instrument_master(
            records=[
                {"instrument_key": "NSE_EQ|INE009A01021", "trading_symbol": "INFY", "segment": "NSE_EQ", "exchange": "NSE", "lot_size": 1},
            ],
            root=data.ROOT,
        )
        self.assertEqual(resolve_isin_to_instrument_key("INE009A01021", root=data.ROOT), "NSE_EQ|INE009A01021")
        caps = compute_capability_matrix(root=data.ROOT)
        intra_row = [c for c in caps if c["dataset_key"] == "india_vix"]
        self.assertEqual(intra_row[0]["status"], "NEEDS DATA")
        with connect(data.ROOT) as db:
            db_caps = db.execute("SELECT dataset_key, status FROM dataset_capabilities WHERE dataset_key='intraday_bars'").fetchall()
            self.assertEqual(db_caps[0], ("intraday_bars", "AVAILABLE"))

    @given(
        closes=st.lists(st.floats(min_value=50.0, max_value=500.0, allow_nan=False, allow_infinity=False), min_size=12, max_size=25),
        fast=st.integers(min_value=1, max_value=3),
        slow=st.integers(min_value=4, max_value=7),
    )
    @settings(max_examples=12, deadline=None)
    def test_hypothesis_accounting_and_parity_invariants(self, closes, fast, slow):
        n = len(closes)
        bars = pd.DataFrame({
            "timestamp": pd.date_range("2026-12-10", periods=n, tz="Asia/Kolkata"),
            "symbol": ["HYP"] * n,
            "open": [round(float(c), 2) for c in closes],
            "high": [round(float(c) * 1.02, 2) for c in closes],
            "low": [round(float(c) * 0.98, 2) for c in closes],
            "close": [round(float(c), 2) for c in closes],
            "volume": [10000.0] * n,
        })
        rep = check_full_parity(
            bars,
            Parameters(fast=fast, slow=slow),
            capital=50000.0,
            strategy="MA crossover",
            cost_model="upstox_delivery",
            slippage_model="fixed_bps",
            slippage_bps=5.0,
            participation_cap=0.5,
        )
        self.assertTrue(rep["parity_ok"], rep["mismatches"])
        # Verify cash + assets - liabilities == nav to exact paisa on every bar
        res = execute_single_symbol(
            bars, Parameters(fast=fast, slow=slow), capital=50000.0, cost_model="upstox_delivery"
        )
        for row in res["ledger"]:
            expected = Decimal(str(row["cash"])) + Decimal(str(row["assets_value"])) - Decimal(str(row["liabilities"]))
            self.assertLessEqual(abs(expected - Decimal(str(row["nav"]))), Decimal("0.01"))
