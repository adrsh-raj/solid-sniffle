from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from workstation import data, upstox_feed
from workstation.api import app
from workstation.data_layer.store import connect
from workstation.data_layer.upstox_institutional import (
    calibrate_upstox_charges,
    probe_upstox_expired_fno,
    quote_upstox_charges,
    sync_upstox_corporate_actions,
    sync_upstox_fundamentals,
    sync_upstox_holidays,
    sync_upstox_intraday,
    sync_upstox_vix,
)
from workstation.engine.costs import IndiaCostModel


def _mock_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == "/v2/market/holidays":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "date": "2026-01-26",
                            "description": "Republic Day",
                            "holiday_type": "TRADING_HOLIDAY",
                            "closed_exchanges": ["NSE", "NFO"],
                        }
                    ],
                },
            )
        if path.startswith("/v2/market/timings/"):
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [{"exchange": "NSE", "start_time": 1796787900000, "end_time": 1796810400000}],
                },
            )
        if path == "/v2/charges/brokerage":
            prod = params["product"]
            side = params["transaction_type"]
            qty = int(params["quantity"])
            px = float(params["price"])
            tok = params["instrument_token"]
            notional = qty * px
            if tok.startswith("NSE_FO"):
                brok = 20.0
                stt = 0.0 if side == "BUY" else round(notional * 0.0005, 2)
                stamp = round(notional * 0.00002, 2) if side == "BUY" else 0.0
                txn = round(notional * 0.0000183, 2)
                sebi = round(notional * 0.000001, 2)
                gst = round((brok + txn + sebi) * 0.18, 2)
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "charges": {
                                "total": round(brok + gst + stt + stamp + txn + sebi, 2),
                                "brokerage": brok,
                                "taxes": {"gst": gst, "stt": stt, "stamp_duty": stamp},
                                "otherTaxes": {"transaction": txn, "clearing": 0.0, "ipft": 0.0, "sebi_turnover": sebi},
                                "dpPlan": None,
                            }
                        },
                    },
                )
            if prod == "D":
                brok = min(round(notional * 0.025, 2), 20.0)
                stt = round(notional * 0.001, 2)
                stamp = round(notional * 0.00015, 2) if side == "BUY" else 0.0
                dp = {"name": "DP4A", "min_expense": 20.0}
            else:
                brok = min(round(notional * 0.0006, 2), 20.0)
                stt = 0.0 if side == "BUY" else round(notional * 0.00025, 2)
                stamp = round(notional * 0.00003, 2) if side == "BUY" else 0.0
                dp = {"name": "DP4A", "min_expense": 20.0}
            txn = round(notional * 0.00003073, 2)
            sebi = round(notional * 0.000001, 2)
            gst = round((brok + txn + sebi) * 0.18, 2)
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "charges": {
                            "total": round(brok + gst + stt + stamp + txn + sebi, 2),
                            "brokerage": brok,
                            "taxes": {"gst": gst, "stt": stt, "stamp_duty": stamp},
                            "otherTaxes": {"transaction": txn, "clearing": 0.0, "ipft": 0.0, "sebi_turnover": sebi},
                            "dpPlan": dp,
                        }
                    },
                },
            )
        if "India%20VIX" in request.url.raw_path.decode() or "India VIX" in path:
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "candles": [
                            ["2026-12-08T00:00:00+05:30", 14.96, 15.10, 14.01, 14.43, 0, 0],
                            ["2026-12-07T00:00:00+05:30", 15.06, 15.72, 14.00, 14.96, 0, 0],
                        ]
                    },
                },
            )
        if "/minutes/" in path:
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "candles": [
                            ["2026-12-08T15:25:00+05:30", 1234.5, 1237.9, 1233.8, 1236.0, 272392, 0],
                            ["2026-12-08T15:20:00+05:30", 1237.9, 1238.3, 1233.4, 1234.7, 357952, 0],
                        ]
                    },
                },
            )
        if path.endswith("/corporate-actions"):
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        {
                            "name": "Dividend",
                            "expiry_date": "03 Nov 2026",
                            "amount": 26.0,
                            "ratio": None,
                            "event_details": [
                                {"name": "Announcement date", "value": "23 Oct 2026"},
                                {"name": "Ex dividend date", "value": "03 Nov 2026"},
                            ],
                        },
                        {
                            "name": "Rights",
                            "expiry_date": "15 Nov 2026",
                            "amount": 0.0,
                            "ratio": "1:5",
                            "event_details": [{"name": "Announcement date", "value": "01 Nov 2026"}],
                        },
                    ],
                },
            )
        if "/v2/fundamentals/" in path:
            return httpx.Response(200, json={"status": "success", "data": {"mock": path}})
        if path == "/v2/expired-instruments/expiries":
            return httpx.Response(
                401,
                json={"status": "error", "errors": [{"errorCode": "UDAPI1149", "message": "Plus required"}]},
            )
        return httpx.Response(404, json={"status": "error"})

    return httpx.Client(transport=httpx.MockTransport(handler))


class UpstoxInstitutionalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.original_root)

    def test_holidays_charges_vix_corp_actions_fundamentals_intraday_and_expired_probe(self):
        with (
            patch("workstation.data_layer.upstox_institutional.access_token", return_value="MOCK_SECRET_TOKEN"),
            _mock_client() as client,
        ):
            hol = sync_upstox_holidays(target_date="2026-12-09", root=data.ROOT, http_client=client)
            self.assertEqual(hol["event_count"], 1)
            self.assertEqual(len(hol["timings"]), 1)

            q = quote_upstox_charges(
                instrument_token="NSE_EQ|INE009A01021",
                quantity=100,
                product="D",
                transaction_type="BUY",
                price=1500.0,
                http_client=client,
            )
            self.assertEqual(q["brokerage"], 20.0)

            cal = calibrate_upstox_charges(
                equity_token="NSE_EQ|INE009A01021",
                futures_token="NSE_FO|59150",
                futures_lot=1150,
                root=data.ROOT,
                http_client=client,
            )
            scheds = cal["schedules"]
            self.assertAlmostEqual(scheds["upstox_delivery"]["stt_buy_bps"], 10.0, places=3)
            self.assertAlmostEqual(scheds["upstox_delivery"]["dp_sell_inr"], 23.60, places=2)
            self.assertAlmostEqual(scheds["upstox_intraday"]["brokerage_bps"], 6.0, places=3)
            self.assertAlmostEqual(scheds["upstox_futures"]["stt_sell_bps"], 5.0, places=3)

            model = IndiaCostModel("upstox_delivery", root=data.ROOT)
            est = model.estimate_cost(side="BUY", quantity=100, price=1500.0)
            self.assertEqual(est["breakdown"]["brokerage"], 20.0)
            self.assertEqual(est["breakdown"]["stt"], 150.0)
            self.assertEqual(est["breakdown"]["stamp"], 22.5)

            vix = sync_upstox_vix(start=date(2026, 12, 1), end=date(2026, 12, 8), root=data.ROOT, http_client=client)
            self.assertEqual(vix["rows"], 2)
            self.assertEqual(vix["dataset"]["provider"], "upstox")

            ca = sync_upstox_corporate_actions(isin="INE009A01021", symbol="INFY", root=data.ROOT, http_client=client)
            self.assertEqual(ca["count"], 2)
            rights_row = next(a for a in ca["actions"] if a["action_type"] == "rights")
            self.assertFalse(rights_row["supported"])

            fund = sync_upstox_fundamentals(isin="INE009A01021", root=data.ROOT, http_client=client)
            self.assertFalse(fund["pit_filing_timestamp_verified"])

            intra = sync_upstox_intraday(
                instrument_key="NSE_EQ|INE009A01021",
                symbol="INFY",
                interval_minutes=5,
                start=date(2026, 12, 8),
                end=date(2026, 12, 8),
                root=data.ROOT,
                http_client=client,
            )
            self.assertEqual(intra["dataset"]["frequency"], "5m")
            self.assertEqual(intra["rows"], 2)

            exp = probe_upstox_expired_fno(http_client=client)
            self.assertEqual(exp["status"], "NEEDS DATA")
            self.assertIn("UDAPI1149", exp["message"])

            with connect(data.ROOT) as db:
                row = db.execute("SELECT count(*) FROM corporate_actions").fetchone()
                self.assertEqual(row[0], 2)

        with TestClient(app) as api_client:
            caps = {c["dataset_key"]: c for c in api_client.get("/api/capabilities").json()["capabilities"]}
            self.assertEqual(caps["india_vix"]["status"], "AVAILABLE")
            self.assertEqual(caps["corporate_actions"]["status"], "AVAILABLE")
            self.assertEqual(caps["fundamentals"]["status"], "AVAILABLE")
            self.assertIn("pit_filing_timestamp_verified=False", caps["fundamentals"]["message"])
            self.assertEqual(caps["fii_dii"]["status"], "NEEDS DATA")

            run_res = api_client.post(
                "/api/runs",
                json={
                    "dataset": intra["dataset"]["id"],
                    "symbol": "INFY",
                    "params": {"fast": 1, "slow": 2},
                    "capital": 100000,
                    "cost_model": "upstox_intraday",
                    "short_leg_policy": "INTRADAY",
                },
            )
            self.assertEqual(run_res.status_code, 200, run_res.text)

            cals = api_client.get("/api/calendars").json()
            self.assertIsNotNone(cals["upstox_live_sync"])

            with patch.object(upstox_feed, "probe_upstox_expired_fno", return_value={"status": "NEEDS DATA"}):
                self.assertEqual(api_client.get("/api/upstox/expired-fno/status").json()["status"], "NEEDS DATA")

    def test_token_redacted_in_errors(self):
        secret = "UPSTOX_PRIVATE_XYZ_987"
        with (
            patch("workstation.data_layer.upstox_institutional.access_token", return_value=secret),
            patch("httpx.Client.get", side_effect=httpx.ConnectError(f"auth failed with {secret}")),
        ):
            with self.assertRaises(ValueError) as ctx:
                sync_upstox_holidays(root=data.ROOT)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertIn("[REDACTED]", str(ctx.exception))
