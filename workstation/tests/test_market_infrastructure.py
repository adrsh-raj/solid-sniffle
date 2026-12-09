"""Tests for central market store, instrument master, resumable downloader, quarantine, capability resolver, and scope assembly."""
from __future__ import annotations

import csv
import gzip
import json
import tempfile
import unittest
from pathlib import Path

import httpx
import pandas as pd
from fastapi.testclient import TestClient

from src.quantdesk.data import credentials
from workstation import data
from workstation.api import app
from workstation.data_layer.downloader import (
    build_date_chunks,
    start_bulk_download_job,
)
from workstation.data_layer.market_store import (
    assemble_scope_dataset,
    build_canonical_instrument_master,
    build_equity_universes_and_membership,
    get_market_coverage_matrix,
    get_market_summary,
    quarantine_and_save_market_bars,
)
from workstation.signals.registry import get_strategy_plugin


class MarketInfrastructureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def _seed_mini_masters_and_bars(self) -> Path:
        root = Path(self.tmp.name)
        raw_upx = root / "market" / "raw" / "upstox"
        raw_nse = root / "market" / "raw" / "nse"
        raw_upx.mkdir(parents=True, exist_ok=True)
        raw_nse.mkdir(parents=True, exist_ok=True)

        nse_master = [
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE009A01021",
                "isin": "INE009A01021",
                "trading_symbol": "INFY",
                "name": "INFOSYS LIMITED",
                "lot_size": 1,
                "tick_size": 10.0,
            },
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE467B01029",
                "isin": "INE467B01029",
                "trading_symbol": "TCS",
                "name": "TATA CONSULTANCY SERVICES",
                "lot_size": 1,
                "tick_size": 10.0,
            },
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE040A01034",
                "isin": "INE040A01034",
                "trading_symbol": "HDFCBANK",
                "name": "HDFC BANK LIMITED",
                "lot_size": 1,
                "tick_size": 10.0,
            },
            {
                "segment": "NSE_EQ",
                "instrument_type": "EQ",
                "instrument_key": "NSE_EQ|INE214T01019",
                "isin": "INE214T01019",
                "trading_symbol": "LTM",
                "name": "LTIMINDTREE LIMITED",
                "lot_size": 1,
                "tick_size": 10.0,
            },
            {
                "segment": "NSE_INDEX",
                "instrument_type": "INDEX",
                "instrument_key": "NSE_INDEX|Nifty 50",
                "trading_symbol": "NIFTY",
                "name": "Nifty 50",
            },
        ]
        (raw_upx / "NSE.json.gz").write_bytes(gzip.compress(json.dumps(nse_master).encode()))
        (raw_upx / "MCX.json.gz").write_bytes(gzip.compress(b"[]"))
        (raw_upx / "BSE.json.gz").write_bytes(gzip.compress(b"[]"))

        with (raw_nse / "EQUITY_L.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["SYMBOL", "NAME OF COMPANY", " SERIES", " DATE OF LISTING", " PAID UP VALUE", " MARKET LOT", " ISIN NUMBER", " FACE VALUE"])
            w.writerow(["INFY", "Infosys Limited", "EQ", "08-FEB-1995", "5", "1", "INE009A01021", "5"])
            w.writerow(["TCS", "TCS Limited", "EQ", "25-AUG-2004", "1", "1", "INE467B01029", "1"])
            w.writerow(["HDFCBANK", "HDFC Bank Ltd", "EQ", "08-NOV-1995", "1", "1", "INE040A01034", "1"])
            w.writerow(["LTM", "LTIMindtree", "EQ", "21-JUL-2016", "1", "1", "INE214T01019", "1"])

        with (raw_nse / "ind_nifty200list.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Company Name", "Industry", "Symbol", "Series", "ISIN Code"])
            w.writerow(["Infosys Ltd.", "Information Technology", "INFY", "EQ", "INE009A01021"])
            w.writerow(["TCS Ltd.", "Information Technology", "TCS", "EQ", "INE467B01029"])
            w.writerow(["HDFC Bank Ltd.", "Financial Services", "HDFCBANK", "EQ", "INE040A01034"])
            w.writerow(["LTM Ltd.", "Information Technology", "LTM", "EQ", "INE214T01019"])

        build_canonical_instrument_master(root=root, include_derivatives=False)
        build_equity_universes_and_membership(root=root)

        dates = pd.bdate_range("2025-01-01", periods=80, tz="Asia/Kolkata")
        rows = []
        for idx, (iid, sym, base) in enumerate([
            ("NSE_EQ|INE009A01021", "INFY", 1500.0),
            ("NSE_EQ|INE467B01029", "TCS", 3600.0),
            ("NSE_EQ|INE040A01034", "HDFCBANK", 1700.0),
            ("NSE_EQ|INE214T01019", "LTM", 5100.0),
        ]):
            for t, dt in enumerate(dates):
                px = base * (1.0 + 0.0012 * t + 0.003 * ((t + idx) % 4 - 1.5))
                rows.append([iid, sym, dt, px * 0.995, px * 1.01, px * 0.99, px, 100000 + t * 500, 0.0, dt + pd.Timedelta(hours=16)])
        bars_df = pd.DataFrame(rows, columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"])
        quarantine_and_save_market_bars(
            bars_df,
            exchange="NSE",
            segment="NSE_EQ",
            timeframe="1d",
            adjustment="vendor-adjusted",
            source="test_seed",
            root=root,
        )
        return root

    def test_instrument_master_renames_universes_and_scope_assembly(self):
        root = self._seed_mini_masters_and_bars()
        with data.database() as db:
            ltm_row = db.execute("SELECT previous_symbols_json, sector, listing_date FROM instrument_master WHERE symbol='LTM'").fetchone()
            bk_row = db.execute("SELECT sector FROM instrument_master WHERE symbol='HDFCBANK'").fetchone()
        self.assertIsNotNone(ltm_row)
        self.assertIn("LTIM", json.loads(ltm_row[0]))
        self.assertEqual(ltm_row[1], "IT")
        self.assertEqual(ltm_row[2], "2016-07-21")
        self.assertEqual(bk_row[0], "Banks")

        # Scope assembly: Sector IT should return INFY, LTM, TCS (NOT HDFCBANK)
        it_asm = assemble_scope_dataset(scope_type="SECTOR", sectors=["IT"], timeframe="1d", root=root)
        self.assertEqual(sorted(it_asm["dataset"]["symbols"]), ["INFY", "LTM", "TCS"])
        self.assertEqual(it_asm["dataset"]["adjustment"], "vendor-adjusted")

        # Nifty 200 backfill emits explicit SURVIVORSHIP BIAS PRESENT warning
        n200_asm = assemble_scope_dataset(scope_type="NIFTY_200", timeframe="1d", root=root)
        self.assertEqual(len(n200_asm["dataset"]["symbols"]), 4)
        self.assertTrue(any("SURVIVORSHIP" in w for w in n200_asm["warnings"]))

    def test_duplicate_quarantine_and_chunking_and_auth_halt(self):
        root = Path(self.tmp.name)
        # Verify timeframe chunking caps strictly within Upstox limits
        d_chunks = build_date_chunks(pd.Timestamp("2016-01-01").date(), pd.Timestamp("2026-12-08").date(), "1d")
        self.assertTrue(all((e - s).days < 3650 for s, e in d_chunks))
        m_chunks = build_date_chunks(pd.Timestamp("2026-01-01").date(), pd.Timestamp("2026-12-08").date(), "5m")
        self.assertTrue(all((e - s).days < 30 for s, e in m_chunks))
        h_chunks = build_date_chunks(pd.Timestamp("2026-01-01").date(), pd.Timestamp("2026-12-08").date(), "1h")
        self.assertTrue(all((e - s).days < 90 for s, e in h_chunks))

        # Quarantine same-date Upstox 09:15 vs 00:00 duplicate anomaly explicitly
        dup_df = pd.DataFrame([
            ["NSE_INDEX|Nifty 200", "NIFTY200_IDX", "2017-01-02T09:15:00+05:30", 4371.9, 4373.75, 4337.05, 4364.85, 0, 0],
            ["NSE_INDEX|Nifty 200", "NIFTY200_IDX", "2017-01-02T00:00:00+05:30", 4371.89, 4373.75, 4337.05, 4364.80, 0, 0],
        ], columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi"])
        res = quarantine_and_save_market_bars(
            dup_df, exchange="NSE", segment="NSE_INDEX", timeframe="1d", adjustment="raw", source="upstox_dup_test", root=root
        )
        self.assertEqual(res["quarantined"], 1)
        summary = get_market_summary(root=root)
        self.assertEqual(summary["quarantined_anomalies"], 1)
        cov = get_market_coverage_matrix(timeframe="1d", root=root)
        self.assertEqual(cov["rows"][0]["Y2017"], 1)

        # Auth error (401) must halt immediately rather than continuing authenticated loop
        self._seed_mini_masters_and_bars()
        orig_tok = credentials.access_token
        credentials.access_token = lambda: "dummy_test_token_only"
        import workstation.data_layer.downloader as dl_mod
        orig_dl_tok = dl_mod.access_token
        dl_mod.access_token = lambda: "dummy_test_token_only"
        calls = {"n": 0}
        orig_client = httpx.Client

        class MockClient:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def get(self, url, **kw):
                calls["n"] += 1
                return httpx.Response(401, json={"status": "error", "errors": [{"errorCode": "UDAPI1000", "message": "Invalid token"}]}, request=httpx.Request("GET", url))

        dl_mod.httpx.Client = MockClient
        try:
            job = start_bulk_download_job(universe="CUSTOM", symbols=["INFY", "TCS"], timeframe="1d", start_date="2025-01-01", end_date="2025-01-10", background=False, root=root)
            self.assertEqual(job["status"], "paused_auth")
            self.assertEqual(calls["n"], 1)  # Halted after very first 401 without hammering remaining symbols!
        finally:
            dl_mod.httpx.Client = orig_client
            dl_mod.access_token = orig_dl_tok
            credentials.access_token = orig_tok

    def test_download_429_retry_and_checkpoint_resume(self):
        root = self._seed_mini_masters_and_bars()
        orig_tok = credentials.access_token
        credentials.access_token = lambda: "dummy_test_token_only"
        import workstation.data_layer.downloader as dl_mod
        orig_dl_tok = dl_mod.access_token
        dl_mod.access_token = lambda: "dummy_test_token_only"
        calls: list[str] = []
        orig_client = httpx.Client

        class FlakyClient:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def get(self, url, **kw):
                calls.append(url)
                if len(calls) == 1:
                    return httpx.Response(429, headers={"Retry-After": "0"}, request=httpx.Request("GET", url))
                if "INE467B01029" in url and len(calls) <= 5:
                    return httpx.Response(503, text="upstream transient", request=httpx.Request("GET", url))
                candles = [["2025-03-03T00:00:00+05:30", 1500.0, 1515.0, 1495.0, 1510.0, 120000, 0]]
                return httpx.Response(200, json={"status": "success", "data": {"candles": candles}}, request=httpx.Request("GET", url))

        dl_mod.httpx.Client = FlakyClient
        try:
            # First run succeeds on INFY after 429 retry, fails on TCS after exhausting 503 retries
            job = start_bulk_download_job(universe="CUSTOM", symbols=["INFY", "TCS"], timeframe="1d", start_date="2025-03-01", end_date="2025-03-05", background=False, root=root)
            self.assertEqual(job["status"], "completed_with_errors")
            self.assertEqual(job["completed_instruments"], 1)
            self.assertEqual(job["failed_instruments"], 1)

            # Retry failed executes ONLY TCS and succeeds cleanly via persistent checkpoint
            import time as _t

            from workstation.data_layer.downloader import (
                control_download_job,
                get_download_job,
            )
            calls_before_retry = len(calls)
            control_download_job(job["job_id"], "retry_failed", root=root)
            for _ in range(30):
                cur = get_download_job(job["job_id"], root=root)
                if cur["status"] == "succeeded":
                    break
                _t.sleep(0.05)
            self.assertEqual(cur["status"], "succeeded")
            self.assertEqual(cur["completed_instruments"], 2)
            # Only 1 additional call for TCS (INFY already checkpointed!)
            self.assertEqual(len(calls) - calls_before_retry, 1)
        finally:
            dl_mod.httpx.Client = orig_client
            dl_mod.access_token = orig_dl_tok
            credentials.access_token = orig_tok

    def test_strategy_capability_states_and_api_dataset_priority(self):
        root = self._seed_mini_masters_and_bars()
        s19 = get_strategy_plugin("S19")
        s10 = get_strategy_plugin("S10")

        # 1. Single symbol -> INSUFFICIENT_INSTRUMENTS on S19
        one_sym = pd.DataFrame({
            "timestamp": pd.bdate_range("2025-01-01", periods=50, tz="Asia/Kolkata"),
            "symbol": "INFY",
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "volume": 10000,
        })
        st1 = s19.check_data_availability(one_sym)
        self.assertEqual(st1["readiness_state"], "INSUFFICIENT_INSTRUMENTS")
        self.assertFalse(st1["available"])

        # 2. Multi symbol but only 12 bars -> INSUFFICIENT_HISTORY (warmup=40)
        short_multi = pd.DataFrame({
            "timestamp": list(pd.bdate_range("2025-01-01", periods=12, tz="Asia/Kolkata")) * 2,
            "symbol": ["INFY"] * 12 + ["TCS"] * 12,
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "volume": 10000,
        })
        st2 = s19.check_data_availability(short_multi)
        self.assertEqual(st2["readiness_state"], "INSUFFICIENT_HISTORY")

        # 3. INTRADAY position_mode on daily bars -> UNSUPPORTED_TIMEFRAME
        st3 = s10.check_data_availability(one_sym, position_mode="INTRADAY")
        self.assertEqual(st3["readiness_state"], "UNSUPPORTED_TIMEFRAME")

        # 4. API endpoints + multi-symbol real daily priority ahead of synthetic/single-stock
        with TestClient(app) as client:
            client.post("/api/datasets/synthetic", json={"seed": 7, "periods": 90, "mode": "planted_trend"})
            asm = client.post("/api/market/assemble", json={"scope_type": "SECTOR", "sectors": ["IT"], "timeframe": "1d"}).json()
            self.assertEqual(sorted(asm["dataset"]["symbols"]), ["INFY", "LTM", "TCS"])

            ds_list = client.get("/api/datasets?include_synthetic=true").json()
            self.assertFalse(ds_list[0]["synthetic"])
            self.assertGreaterEqual(len(ds_list[0]["symbols"]), 3)

            sum_res = client.get("/api/market/summary").json()
            self.assertEqual(sum_res["instrument_master_count"], 5)
            opt_res = client.get("/api/market/optional-schemas").json()
            self.assertTrue(any(s["dataset_key"] == "results_calendar" for s in opt_res["schemas"]))
            del root
