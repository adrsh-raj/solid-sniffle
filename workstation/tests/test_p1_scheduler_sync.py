"""Regression tests for multi-feed scheduler, per-instrument/timeframe/source sync, duplicate-free reruns, missed-slot catchup, token expiry, and F8 endpoints."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import zipfile
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pandas as pd
from fastapi.testclient import TestClient

from workstation import api as ws_api
from workstation import data as ws_data
from workstation.data_layer import downloader, reference_bundle, scheduler, store
from workstation.data_layer.flows import ingest_fii_dii_cash_report
from workstation.data_layer.market_store import quarantine_and_save_market_bars

IST = ZoneInfo("Asia/Kolkata")


def _sample_nse_bytes() -> tuple[bytes, bytes, bytes, bytes]:
    sec_csv = (
        "SYMBOL, SERIES, DATE1, PREV_CLOSE, OPEN_PRICE, HIGH_PRICE, LOW_PRICE, LAST_PRICE, CLOSE_PRICE, AVG_PRICE, TTL_TRD_QNTY, TURNOVER_LACS, NO_OF_TRADES, DELIV_QTY, DELIV_PER\n"
        "INFY, EQ, 10-Dec-2026, 1900, 1910, 1925, 1895, 1918, 1920, 1912, 5000000, 95000, 120000, 2600000, 52.00\n"
    ).encode()
    poi_csv = (
        "\"Participant wise Open Interest\",,,,,,,,,,,,,,\n"
        "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short,Option Index Call Long,Option Index Put Long,Option Index Call Short,Option Index Put Short,Option Stock Call Long,Option Stock Put Long,Option Stock Call Short,Option Stock Put Short,Total Long Contracts,Total Short Contracts\n"
        "Client,10,10,10,10,0,0,0,0,0,0,0,0,20,20\n"
        "DII,50,20,300,100,0,0,0,0,0,0,0,0,350,120\n"
        "FII,120,40,400,200,0,0,0,0,0,0,0,0,520,240\n"
    ).encode()
    fo_inner = (
        "FinInstrmTp,TckrSymb,XpryDt,OpnPric,HghPric,LwPric,ClsPric,SttlmPric,TtlTradgVol,OpnIntrst,ChngInOpnIntrst,NewBrdLotQty,UndrlygPric\n"
        "STF,INFY,2026-12-31,1915,1930,1900,1924,1924,25000,900000,15000,300,1920\n"
    ).encode()
    fo_buf = io.BytesIO()
    with zipfile.ZipFile(fo_buf, "w") as zf:
        zf.writestr("BhavCopy_NSE_FO.csv", fo_inner)
    ind_csv = (
        "Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value,Points Change,Change(%),Volume,Turnover (Rs. Cr.),P/E,P/B,Div Yield\n"
        "Nifty 50,10-12-2026,25891.15,26008.25,25704.4,25719.45,-243.9,-0.94,306414268,28167.27,20.95,3.16,1.33\n"
        "Nifty 500,10-12-2026,23000,23100,22900,22950,-100,-0.43,100000,50000,22.10,3.40,1.10\n"
    ).encode()
    return sec_csv, poi_csv, fo_buf.getvalue(), ind_csv


class P1SchedulerSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_env = os.environ.get("QUANTDESK_HOME")
        self._prev_disable = os.environ.get("QUANTDESK_DISABLE_CATCHUP")
        os.environ["QUANTDESK_HOME"] = str(self.root)
        os.environ["QUANTDESK_DISABLE_CATCHUP"] = "1"
        self._prev_ws_root = ws_data.ROOT
        ws_data.ROOT = self.root
        with store.connect(self.root) as db:
            db.execute(
                "INSERT OR REPLACE INTO instrument_master VALUES ('NSE_EQ|INFY', 'INE009A01021', 'INFY', 'Infosys Ltd', 'NSE', 'NSE_EQ', 'EQ', 'NSE_EQ|INFY', 'IT', 'IT', 'IT', 'LARGE_CAP', 0.05, 1, NULL, true, '2016-01-01', NULL, '1995-01-01', '[]', 'test', 'v1', '2026-01-01T00:00:00Z')"
            )
            db.execute(
                "INSERT OR REPLACE INTO instrument_master VALUES ('NSE_EQ|TCS', 'INE467B01029', 'TCS', 'TCS Ltd', 'NSE', 'NSE_EQ', 'EQ', 'NSE_EQ|TCS', 'IT', 'IT', 'IT', 'LARGE_CAP', 0.05, 1, NULL, true, '2016-01-01', NULL, '2004-01-01', '[]', 'test', 'v1', '2026-01-01T00:00:00Z')"
            )

    def tearDown(self) -> None:
        ws_data.ROOT = self._prev_ws_root
        if self._prev_env is None:
            os.environ.pop("QUANTDESK_HOME", None)
        else:
            os.environ["QUANTDESK_HOME"] = self._prev_env
        if self._prev_disable is None:
            os.environ.pop("QUANTDESK_DISABLE_CATCHUP", None)
        else:
            os.environ["QUANTDESK_DISABLE_CATCHUP"] = self._prev_disable
        self._tmp.cleanup()

    def test_schema_007_and_per_instrument_gap_catchup_without_global_max_hiding(self) -> None:
        # Check migration 007 tables applied cleanly
        with store.connect(self.root) as db:
            migs = {r[0] for r in db.execute("SELECT version FROM schema_migrations").fetchall()}
            self.assertIn("007_feed_scheduler_state", migs)

        # INFY 1d is nearly current (2026-12-09), while TCS 1d lags way back (2026-12-02).
        # Global max(end_date) would look like 2026-12-09 and skip TCS's 2026-12-03..2026-12-08 gap!
        infy_bars = pd.DataFrame([
            ["NSE_EQ|INFY", "INFY", "2026-12-08T00:00:00+05:30", 1900.0, 1910.0, 1890.0, 1905.0, 1000.0, 0.0, "2026-12-08T15:35:00+05:30"],
            ["NSE_EQ|INFY", "INFY", "2026-12-09T00:00:00+05:30", 1905.0, 1915.0, 1895.0, 1910.0, 1000.0, 0.0, "2026-12-09T15:35:00+05:30"],
        ], columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
        tcs_bars = pd.DataFrame([
            ["NSE_EQ|TCS", "TCS", "2026-12-02T00:00:00+05:30", 4000.0, 4020.0, 3980.0, 4010.0, 500.0, 0.0, "2026-12-02T15:35:00+05:30"],
        ], columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
        infy_15m = pd.DataFrame([
            ["NSE_EQ|INFY", "INFY", "2026-12-03T15:15:00+05:30", 1880.0, 1885.0, 1875.0, 1882.0, 100.0, 0.0, "2026-12-03T15:15:00+05:30"],
        ], columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
        quarantine_and_save_market_bars(infy_bars, exchange="NSE", segment="NSE_EQ", timeframe="1d", adjustment="vendor-adjusted", source="seed", root=self.root)
        quarantine_and_save_market_bars(tcs_bars, exchange="NSE", segment="NSE_EQ", timeframe="1d", adjustment="vendor-adjusted", source="seed", root=self.root)
        quarantine_and_save_market_bars(infy_15m, exchange="NSE", segment="NSE_EQ", timeframe="15m", adjustment="vendor-adjusted", source="seed", root=self.root)

        recorded_calls: list[tuple[str, str, str, str]] = []

        def fake_fetch(client, limiter, tok, iid, tf, c_s, c_e, *, raw_dir, bypass_cache=False):
            recorded_calls.append((iid, tf, c_s.isoformat(), c_e.isoformat()))
            if iid == "NSE_EQ|TCS" and tf == "1d":
                return ("DOWNLOADED", [
                    ["2026-12-04T00:00:00+05:30", 4010, 4030, 4000, 4025, 600, 0],
                    ["2026-12-10T00:00:00+05:30", 4050, 4070, 4040, 4060, 700, 0],
                ], "sha1", 100, "")
            if iid == "NSE_EQ|INFY" and tf == "1d":
                return ("DOWNLOADED", [
                    ["2026-12-09T00:00:00+05:30", 1905, 1915, 1895, 1910, 1000, 0],
                    ["2026-12-10T00:00:00+05:30", 1910, 1925, 1900, 1920, 1100, 0],
                ], "sha2", 100, "")
            return ("DOWNLOADED", [
                ["2026-12-10T15:15:00+05:30", 1920, 1924, 1918, 1921, 50, 0],
            ], "sha3", 50, "")

        targets = [
            {"instrument_id": "NSE_EQ|INFY", "symbol": "INFY", "exchange": "NSE", "segment": "NSE_EQ", "adjustment": "vendor-adjusted", "timeframe": "1d"},
            {"instrument_id": "NSE_EQ|TCS", "symbol": "TCS", "exchange": "NSE", "segment": "NSE_EQ", "adjustment": "vendor-adjusted", "timeframe": "1d"},
            {"instrument_id": "NSE_EQ|INFY", "symbol": "INFY", "exchange": "NSE", "segment": "NSE_EQ", "adjustment": "vendor-adjusted", "timeframe": "15m"},
        ]

        with (
            patch.object(downloader, "access_token", return_value="dummy-valid-token"),
            patch.object(downloader, "_fetch_upstox_chunk", side_effect=fake_fetch),
        ):
            r1 = downloader.sync_upstox_per_instrument_incremental(
                targets_override=targets, target_end="2026-12-10", root=self.root
            )
            # Run identically a second time: must add 0 new rows and 0 duplicates
            r2 = downloader.sync_upstox_per_instrument_incremental(
                targets_override=targets, target_end="2026-12-10", root=self.root
            )

        self.assertEqual(r1["status"], "OK")
        self.assertEqual(r1["rows_added"], 4)  # INFY +1 (Dec10), TCS +2 (Dec04, Dec10), INFY 15m +1 (Dec10)
        # Verify TCS started from 2026-11-30 (its own Dec 2 - 2d), NOT from INFY's Dec 7!
        tcs_calls = [c for c in recorded_calls if c[0] == "NSE_EQ|TCS"]
        self.assertEqual(tcs_calls[0][2], "2026-11-30")
        self.assertEqual(r2["rows_added"], 0)

        with store.connect(self.root) as db:
            cat_rows = {
                (r[0], r[1]): (r[2], int(r[3]))
                for r in db.execute(
                    "SELECT instrument_id, timeframe, max(end_date), sum(row_count) FROM market_bars_catalog GROUP BY instrument_id, timeframe"
                ).fetchall()
            }
        self.assertEqual(cat_rows[("NSE_EQ|INFY", "1d")], ("2026-12-10", 3))
        self.assertEqual(cat_rows[("NSE_EQ|TCS", "1d")], ("2026-12-10", 3))
        self.assertEqual(cat_rows[("NSE_EQ|INFY", "15m")], ("2026-12-10", 2))

    def test_token_expiry_surfaces_cleanly_while_preserving_working_feeds(self) -> None:
        infy_bars = pd.DataFrame([
            ["NSE_EQ|INFY", "INFY", "2026-12-08T00:00:00+05:30", 1900.0, 1910.0, 1890.0, 1905.0, 1000.0, 0.0, "2026-12-08T15:35:00+05:30"],
        ], columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
        quarantine_and_save_market_bars(infy_bars, exchange="NSE", segment="NSE_EQ", timeframe="1d", adjustment="vendor-adjusted", source="seed", root=self.root)

        # Simulate initial success on daily_prices, then expired token (empty or HTTP 401)
        with (
            patch.object(downloader, "access_token", return_value=""),
            patch.object(scheduler, "sync_upstox_per_instrument_incremental", wraps=downloader.sync_upstox_per_instrument_incremental),
        ):
            summary = scheduler.run_scheduled_sync(
                trigger_kind="timer",
                feed_keys=["daily_prices", "membership"],
                root=self.root,
            )

        self.assertEqual(summary["feeds"]["daily_prices"]["status"], "TOKEN_EXPIRED")
        self.assertEqual(summary["feeds"]["daily_prices"]["failure_kind"], "token_expired")
        status_view = {f["feed_key"]: f for f in scheduler.get_scheduler_status(root=self.root)["feeds"]}
        self.assertEqual(status_view["daily_prices"]["status"], "TOKEN_EXPIRED")
        self.assertEqual(status_view["daily_prices"]["latest_actual_observation"], "2026-12-08")
        self.assertEqual(status_view["membership"]["status"], "NEEDS DATA")

    def test_duplicate_free_rerun_and_monthly_never_repeated_into_daily(self) -> None:
        # Insert monthly Moneycontrol secondary aggregate -> MUST stay REFERENCE_ONLY monthly and NEVER satisfy daily cash!
        ingest_fii_dii_cash_report(
            [
                {
                    "session_date": "2026-11-01",
                    "venue_scope": "MONEYCONTROL_SECONDARY",
                    "investor_category": "FII",
                    "gross_buy_cr": 1000.0,
                    "gross_sell_cr": 1200.0,
                    "net_cr": -200.0,
                    "frequency": "monthly",
                    "source": "moneycontrol_monthly_cash",
                    "quality_disposition": "REFERENCE_ONLY",
                }
            ],
            root=self.root,
        )

        sec_b, poi_b, fo_b, ind_b = _sample_nse_bytes()
        yahoo_call_count = 0

        def fake_get(self_client, url, *args, **kwargs):
            nonlocal yahoo_call_count
            req = httpx.Request("GET", url)
            if "fredgraph.csv?id=INDIRLTLT01STM" in url:
                return httpx.Response(200, content=b"observation_date,INDIRLTLT01STM\n2026-09-01,7.06\n2026-10-01,7.38\n", headers={"content-type": "text/csv"}, request=req)
            if "fredgraph.csv?id=IRSTCI01INM156N" in url:
                return httpx.Response(200, content=b"observation_date,IRSTCI01INM156N\n2026-10-01,5.25\n", headers={"content-type": "text/csv"}, request=req)
            if "fredgraph.csv?id=" in url:
                return httpx.Response(200, content=b"observation_date,VAL\n2026-12-04,84.50\n", headers={"content-type": "text/csv"}, request=req)
            if "query1.finance.yahoo.com" in url:
                yahoo_call_count += 1
                # Different regularMarketTime on second run changes raw_sha256 -> must STILL deduplicate!
                mkt_ts = 1765382400 + (yahoo_call_count * 300)
                payload = json.dumps({
                    "chart": {
                        "result": [{
                            "meta": {"regularMarketTime": mkt_ts},
                            "timestamp": [1765296000, 1765382400],  # 2025/2026 settled timestamps -> let's use 2026-12-09/10 epoch!
                            "indicators": {"quote": [{"open": [2600, 2610], "high": [2620, 2630], "low": [2590, 2600], "close": [2615, 2625], "volume": [100, 200]}]},
                        }]
                    }
                }).encode()
                return httpx.Response(200, content=payload, request=req)
            if "stats.bis.org" in url:
                return httpx.Response(
                    200,
                    content=b"TIME_PERIOD,OBS_VALUE,COMPILATION\n2026-10-18,NaN,Weekend\n2026-10-19,5.25,RBI repo overnight rate\n",
                    headers={"content-type": "text/csv"},
                    request=req,
                )
            if "ind_close_all_10122026" in url:
                return httpx.Response(200, content=ind_b, request=req)
            if "sec_bhavdata_full_10122026" in url:
                return httpx.Response(200, content=sec_b, request=req)
            if "fao_participant_oi_10122026" in url:
                return httpx.Response(200, content=poi_b, request=req)
            if "BhavCopy_NSE_FO_0_0_0_20261210" in url:
                return httpx.Response(200, content=fo_b, request=req)
            if "fiidiiTradeReact" in url or "reports/fii-dii" in url:
                # Simulate NSE blocking daily JSON so NEEDS DATA must be preserved even though Moneycontrol monthly exists!
                return httpx.Response(403, content=b"Forbidden", request=req)
            return httpx.Response(404, content=b"", request=req)

        fixed_now = datetime(2026, 12, 11, 10, 30, 0, tzinfo=IST)
        # Ensure Yahoo epochs represent 2026-12-09 and 2026-12-10 EST settled
        ts_09 = int(datetime(2026, 12, 9, 10, 0, tzinfo=ZoneInfo("America/New_York")).timestamp())
        ts_10 = int(datetime(2026, 12, 10, 10, 0, tzinfo=ZoneInfo("America/New_York")).timestamp())
        orig_fake_get = fake_get

        def fake_get_exact(self_client, url, *args, **kwargs):
            nonlocal yahoo_call_count
            if "query1.finance.yahoo.com" in url:
                yahoo_call_count += 1
                mkt_ts = int(fixed_now.timestamp()) + yahoo_call_count * 120
                payload = json.dumps({
                    "chart": {
                        "result": [{
                            "meta": {"regularMarketTime": mkt_ts},
                            "timestamp": [ts_09, ts_10],
                            "indicators": {"quote": [{"open": [2600, 2610], "high": [2620, 2630], "low": [2590, 2600], "close": [2615, 2625], "volume": [100, 200]}]},
                        }]
                    }
                }).encode()
                return httpx.Response(200, content=payload, request=httpx.Request("GET", url))
            return orig_fake_get(self_client, url, *args, **kwargs)

        with patch.object(httpx.Client, "get", new=fake_get_exact):
            res1 = scheduler.run_scheduled_sync(
                trigger_kind="timer",
                feed_keys=["cash_fii_dii", "futures_oi", "delivery", "macro", "rates", "bonds", "valuations", "membership"],
                root=self.root,
            )
            with store.connect(self.root) as db:
                counts_after_1 = {
                    t: int(db.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
                    for t in ("macro_observations", "macro_series", "index_valuations", "delivery_daily", "fno_participant_positions", "fno_bhav_oi", "fii_dii_cash_flows")
                }
            res2 = scheduler.run_scheduled_sync(
                trigger_kind="timer",
                feed_keys=["cash_fii_dii", "futures_oi", "delivery", "macro", "rates", "bonds", "valuations", "membership"],
                root=self.root,
            )
            with store.connect(self.root) as db:
                counts_after_2 = {
                    t: int(db.execute(f"SELECT count(*) FROM {t}").fetchone()[0])
                    for t in ("macro_observations", "macro_series", "index_valuations", "delivery_daily", "fno_participant_positions", "fno_bhav_oi", "fii_dii_cash_flows")
                }
                daily_cash_rows = int(db.execute("SELECT count(*) FROM fii_dii_cash_flows WHERE frequency='daily'").fetchone()[0])

        self.assertEqual(counts_after_1, counts_after_2)
        self.assertEqual(daily_cash_rows, 0)  # Monthly Moneycontrol MUST NOT populate daily cash rows!
        self.assertEqual(counts_after_1["index_valuations"], 2)  # Nifty 50 + Nifty 500 on 2026-12-10
        self.assertEqual(res1["feeds"]["cash_fii_dii"]["status"], "NEEDS_DATA")
        self.assertEqual(res2["feeds"]["valuations"]["inserted"], 0)
        self.assertEqual(res2["feeds"]["rates"]["oecd_call_rate"]["inserted"], 0)
        self.assertEqual(res2["feeds"]["rates"]["bis_policy_rate"]["inserted"], 0)
        self.assertEqual(res2["feeds"]["bonds"]["bond_yield"]["inserted"], 0)

    def test_missed_slot_recovery_and_api_scheduler_status_endpoints(self) -> None:
        # Insert an old finished scheduler run 3 days before fixed Monday/Friday check -> recover_missed_runs triggers!
        with store.connect(self.root) as db:
            db.execute(
                "INSERT INTO scheduler_runs VALUES ('old1', 'timer', '2026-12-08T18:45:00+05:30', '2026-12-08T18:46:00+05:30', 'OK', 10, 8, 0, 0, '{}')"
            )
        ref_now = datetime(2026, 12, 11, 10, 30, 0, tzinfo=IST)
        with patch.object(scheduler, "run_scheduled_sync", return_value={"status": "OK", "missed_recovered": 2, "feeds": {}}) as m_sync:
            rec = scheduler.recover_missed_runs(now_ist=ref_now, root=self.root)
        self.assertTrue(rec["recovered"])
        self.assertEqual(len(rec["missed_slots"]), 2)  # 2026-12-09 18:45 IST, 2026-12-10 18:45 IST
        m_sync.assert_called_once()

        # Verify FastAPI GET /api/market/scheduler-status lists all 10 configured feeds cleanly
        with TestClient(ws_api.app) as client:
            r = client.get("/api/market/scheduler-status")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            keys = {f["feed_key"] for f in body["feeds"]}
            self.assertEqual(
                keys,
                {
                    "daily_prices",
                    "intraday_bars",
                    "cash_fii_dii",
                    "futures_oi",
                    "delivery",
                    "macro",
                    "rates",
                    "bonds",
                    "valuations",
                    "membership",
                },
            )
            self.assertIn("+05:30", body["next_scheduled_run_ist"])
            for f in body["feeds"]:
                self.assertIn("source", f)
                self.assertIn("frequency", f)
                self.assertIn("next_run_ist", f)
                self.assertIn("status", f)


if __name__ == "__main__":
    unittest.main()
