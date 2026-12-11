"""Tests for Ask QuantDesk read-only router, Tool A coverage, Tool B Nifty event study, Qwen grounding, and F8 UI."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from workstation import api as ws_api
from workstation import data as ws_data
from workstation.data_layer import ask_quantdesk as ask_mod
from workstation.data_layer import calendar as ws_cal
from workstation.data_layer import downloader as ws_dl
from workstation.data_layer import store
from workstation.data_layer.market_store import quarantine_and_save_market_bars

ROOT_DIR = Path(__file__).resolve().parents[2]
BROWSER_PATH = shutil.which("google-chrome") or shutil.which("chromium")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _insert_cash(
    db,
    *,
    session_date: str,
    venue_scope: str = "NSE_ONLY",
    category: str = "FII",
    net_cr: float | None,
    frequency: str = "daily",
    source: str = "nse_official_fiidii_api",
    provisional_status: str = "provisional",
    published_at: str | None = None,
    available_at: str | None = "2026-12-10T18:30:00+05:30",
    vintage_id: str = "v1",
    quality_disposition: str = "VALID",
) -> None:
    db.execute(
        """
        INSERT INTO fii_dii_cash_flows
        (session_date, venue_scope, investor_category, gross_buy_cr, gross_sell_cr, net_cr,
         currency, scale, frequency, provisional_status, source, release_evidence,
         published_at, first_seen_at, fetched_at, available_at, raw_sha256, vintage_id, quality_disposition)
        VALUES (?, ?, ?, ?, ?, ?, 'INR', 'crore', ?, ?, ?, 'test_evidence',
                ?, '2026-12-10T18:30:00+05:30', ?, ?, 'sha', ?, ?)
        """,
        [
            session_date,
            venue_scope,
            category,
            1000.0 if net_cr is not None else None,
            1000.0 - float(net_cr) if net_cr is not None else None,
            net_cr,
            frequency,
            provisional_status,
            source,
            published_at,
            available_at or "2026-12-10T18:30:00+05:30",
            available_at,
            vintage_id,
            quality_disposition,
        ],
    )


def _save_nifty50_bars(root: Path, closes_by_date: dict[str, float]) -> None:
    rows = []
    for d_str, px in sorted(closes_by_date.items()):
        ts = pd.Timestamp(f"{d_str}T00:00:00+05:30")
        rows.append([
            ask_mod.NIFTY50_INDEX_INSTRUMENT_ID,
            ask_mod.NIFTY50_INDEX_SYMBOL,
            ts,
            px,
            px * 1.005,
            px * 0.995,
            px,
            0,
            0,
            pd.Timestamp(f"{d_str}T15:35:00+05:30"),
        ])
    df = pd.DataFrame(
        rows,
        columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"],
    )
    quarantine_and_save_market_bars(
        df,
        exchange="NSE",
        segment="NSE_INDEX",
        timeframe="1d",
        adjustment="raw",
        source="upstox_test_fixture",
        root=root,
    )


class AskQuantDeskTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._prev_env = os.environ.get("QUANTDESK_HOME")
        self._prev_disable = os.environ.get("QUANTDESK_DISABLE_CATCHUP")
        self._prev_ollama = os.environ.get("QUANTDESK_OLLAMA_URL")
        os.environ["QUANTDESK_HOME"] = str(self.root)
        os.environ["QUANTDESK_DISABLE_CATCHUP"] = "1"
        self._prev_ws_root = ws_data.ROOT
        ws_data.ROOT = self.root
        with store.connect(self.root):
            pass

    def tearDown(self) -> None:
        ws_data.ROOT = self._prev_ws_root
        for key, val in (
            ("QUANTDESK_HOME", self._prev_env),
            ("QUANTDESK_DISABLE_CATCHUP", self._prev_disable),
            ("QUANTDESK_OLLAMA_URL", self._prev_ollama),
        ):
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        self._tmp.cleanup()

    def test_coverage_same_date_multi_source_and_separate_sync_metadata(self) -> None:
        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-10", venue_scope="NSE_ONLY", category="FII", net_cr=4985.56, source="nse_official_fiidii_api", vintage_id="v1")
            _insert_cash(db, session_date="2026-12-10", venue_scope="NSE_BSE_MSEI", category="FPI", net_cr=5100.0, source="cdsl_fpi_daily", vintage_id="v2")
            _insert_cash(db, session_date="2026-11-01", venue_scope="MONEYCONTROL", category="FII", net_cr=-100.0, frequency="monthly", quality_disposition="REFERENCE_ONLY", vintage_id="v3")
            _insert_cash(db, session_date="2026-12-09", venue_scope="NSE_ONLY", category="DII", net_cr=3000.0, vintage_id="v4")
            db.execute(
                """
                INSERT INTO feed_sync_state (feed_key, source_key, instrument_id, timeframe, frequency, last_success_at, latest_actual_obs, status, updated_at)
                VALUES ('cash_fii_dii', 'nse_cash_activity', '__FEED__', '1d', 'daily', '2026-12-11T09:15:00+05:30', '2026-12-10', 'OK', '2026-12-11T09:15:00+05:30')
                """
            )

        res = ask_mod.ask_quantdesk("How much daily FII cash-flow history do I have?", root=self.root)
        self.assertEqual(res["intent"], "daily_fii_coverage")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["result"]["distinct_dates_count"], 1)
        self.assertEqual(res["result"]["latest_trading_date"], "2026-12-10")
        self.assertEqual(res["last_successful_sync_ist"], "2026-12-11T09:15:00+05:30")
        self.assertNotEqual(res["result"]["latest_trading_date"], res["queried_at_ist"][:10]) if res["queried_at_ist"][:10] != "2026-12-10" else None
        self.assertEqual(len(res["result"]["latest_date_sources"]), 2)

    def test_intent_router_english_hinglish_and_unsupported(self) -> None:
        cov_queries = [
            "How much daily FII cash-flow history do I have?",
            "FII data kab tak hai?",
            "Daily FII ki kitni dates hain aur latest source kya hai?",
        ]
        for q in cov_queries:
            self.assertEqual(ask_mod.classify_ask_question(q)["intent"], "daily_fii_coverage", q)

        event_queries = [
            "After FII net selling, how often did Nifty 50 fall the next trading day?",
            "FII selling ke baad next trading day Nifty kitni baar gira?",
            "What percentage of FII selling days were followed by a Nifty decline?",
        ]
        for q in event_queries:
            self.assertEqual(ask_mod.classify_ask_question(q)["intent"], "nifty_decline_after_fii_selling", q)

        unsupported_queries = [
            "FII",
            "Show monthly DII inflows",
            "What happened to Bank Nifty?",
            "What about five days later?",
            "After FII net selling, what happened to Nifty 50 5 days later?",
            "After FII net buying, did Nifty rise?",
            "Show FII futures OI changes",
        ]
        for q in unsupported_queries:
            routed = ask_mod.classify_ask_question(q)
            self.assertEqual(routed["intent"], "unsupported", q)
            self.assertGreaterEqual(len(routed["supported_examples"]), 2)
            self.assertNotIn("two verified ask quantdesk research tools", routed["reason"].lower())
            self.assertTrue(routed.get("supported_capabilities"))

        with TestClient(ws_api.app) as client:
            r_empty = client.post("/api/market/ask", json={"question": "   "})
            self.assertEqual(r_empty.status_code, 422)
            r_bank = client.post("/api/market/ask", json={"question": "What happened to Bank Nifty?"})
            self.assertEqual(r_bank.status_code, 200)
            body = r_bank.json()
            self.assertEqual(body["intent"], "unsupported")
            self.assertEqual(body["status"], "unsupported")
            self.assertIsNone(body["result"])
            self.assertGreaterEqual(len(body["supported_examples"]), 2)

    def test_event_study_three_matched_days_one_decline_one_flat_one_rise(self) -> None:
        with store.connect(self.root) as db:
            # 3 selling days + 1 buying day (ignored in selling denominator)
            _insert_cash(db, session_date="2026-12-01", net_cr=-500.0)
            _insert_cash(db, session_date="2026-12-03", net_cr=-250.0)
            _insert_cash(db, session_date="2026-12-07", net_cr=-100.0)
            _insert_cash(db, session_date="2026-12-09", net_cr=1200.0)  # net buying -> excluded from selling days

        _save_nifty50_bars(
            self.root,
            {
                "2026-12-01": 24000.0,
                "2026-12-02": 23900.0,  # decline
                "2026-12-03": 24100.0,
                "2026-12-04": 24100.0,  # flat (stays in denominator, not a decline)
                "2026-12-07": 24200.0,
                "2026-12-08": 24350.0,  # rise
                "2026-12-09": 24400.0,
                "2026-12-10": 24300.0,
            },
        )

        res = ask_mod.ask_quantdesk(
            "After FII net selling, how often did Nifty 50 fall the next trading day?",
            root=self.root,
        )
        self.assertEqual(res["status"], "ok")
        r = res["result"]
        self.assertEqual(r["venue_used"], "NSE_ONLY")
        self.assertEqual(r["total_eligible_cash_sessions"], 4)
        self.assertEqual(r["total_selling_days"], 3)
        self.assertEqual(r["matched_selling_days"], 3)
        self.assertEqual(r["decline_count"], 1)
        self.assertEqual(r["flat_count"], 1)
        self.assertEqual(r["rise_count"], 1)
        self.assertEqual(r["unmatched_selling_days"], 0)
        self.assertEqual(r["outcome_fraction"], "1/3")
        self.assertAlmostEqual(r["observed_decline_rate_pct"], 33.33, places=2)
        self.assertFalse(r["single_observation_warning"])

    def test_weekend_and_exchange_holiday_next_session(self) -> None:
        # 2026-04-30 is Thursday; 2026-05-01 (Maharashtra Day) is an NSE holiday in NSE_EQUITY_2026_V1 -> next session is 2026-05-04 (Mon).
        # 2026-12-04 is Friday -> next session is 2026-12-07 (Mon) across weekend.
        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-04-30", net_cr=-800.0)
            _insert_cash(db, session_date="2026-12-04", net_cr=-400.0)
        _save_nifty50_bars(
            self.root,
            {
                "2026-04-30": 23000.0,
                "2026-05-01": 99999.0,  # bogus bar on holiday should NOT be matched as t+1
                "2026-05-04": 22850.0,  # next valid NSE session after holiday + weekend -> decline
                "2026-12-04": 24500.0,
                "2026-12-07": 24600.0,  # Mon -> rise
            },
        )
        res = ask_mod.ask_quantdesk("FII selling ke baad next trading day Nifty kitni baar gira?", root=self.root)
        self.assertEqual(res["status"], "ok")
        r = res["result"]
        self.assertEqual(r["matched_selling_days"], 2)
        self.assertEqual(r["decline_count"], 1)
        self.assertAlmostEqual(r["observed_decline_rate_pct"], 50.0, places=2)
        pairs = {p["selling_session"]: p["next_session"] for p in r["sample_pairs_preview"]}
        self.assertEqual(pairs["2026-04-30"], "2026-05-04")
        self.assertEqual(pairs["2026-12-04"], "2026-12-07")

        # Also test a custom registered calendar adding a special holiday (2026-12-07 closed -> next session 2026-12-08)
        ws_cal.register_calendar(
            calendar_id="NSE_CUSTOM_DEC_2026",
            exchange="NSE",
            market_segment="CM",
            sessions=["2026-12-04", "2026-12-08"],
            coverage_start="2026-12-01",
            coverage_end="2026-12-31",
            source_reference="custom_test_cal",
            verification_status="VERIFIED",
            root=self.root,
        )
        _save_nifty50_bars(
            self.root,
            {
                "2026-12-04": 24500.0,
                "2026-12-07": 24600.0,
                "2026-12-08": 24400.0,  # decline on actual t+1 (2026-12-08)
            },
        )
        res2 = ask_mod.ask_quantdesk("FII selling ke baad next trading day Nifty kitni baar gira?", root=self.root)
        p2 = {p["selling_session"]: p["next_session"] for p in res2["result"]["sample_pairs_preview"]}
        self.assertEqual(p2["2026-12-04"], "2026-12-08")
        self.assertEqual(res2["result"]["matched_selling_days"], 2)
        self.assertEqual(res2["result"]["decline_count"], 2)

    def test_missing_next_session_close_never_jumps_to_later_bar(self) -> None:
        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-07", net_cr=-600.0)
        # 2026-12-08 (t+1) is MISSING; 2026-12-09 (t+2) exists -> MUST remain unmatched!
        _save_nifty50_bars(
            self.root,
            {
                "2026-12-07": 24200.0,
                "2026-12-09": 23800.0,
            },
        )
        res = ask_mod.ask_quantdesk(
            "What percentage of FII selling days were followed by a Nifty decline?",
            root=self.root,
        )
        self.assertEqual(res["status"], "insufficient_data")
        r = res["result"]
        self.assertEqual(r["total_selling_days"], 1)
        self.assertEqual(r["matched_selling_days"], 0)
        self.assertEqual(r["unmatched_selling_days"], 1)
        self.assertEqual(r["unmatched_reasons"], {"missing_next_session_close": 1})
        self.assertIsNone(r["observed_decline_rate_pct"])
        self.assertEqual(r["zero_match_reason"], "selling_days_missing_prices_or_calendar")

    def test_zero_selling_days_zero_matched_and_single_observation(self) -> None:
        # 1) Zero selling days (only positive buying row)
        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-10", net_cr=4985.56)
        r_no_sell = ask_mod.ask_quantdesk("After FII net selling, how often did Nifty 50 fall the next trading day?", root=self.root)
        self.assertEqual(r_no_sell["status"], "insufficient_data")
        self.assertEqual(r_no_sell["result"]["zero_match_reason"], "no_selling_days")
        self.assertIsNone(r_no_sell["result"]["observed_decline_rate_pct"])

        # 2) Selling day exists, equity basket bar exists (RELIANCE) but Nifty 50 Index missing -> NOT substituted!
        eq_df = pd.DataFrame(
            [
                ["NSE_EQ|INE002A01018", "RELIANCE", pd.Timestamp("2026-12-08T00:00:00+05:30"), 1200.0, 1210.0, 1190.0, 1205.0, 1000, 0, pd.Timestamp("2026-12-08T16:00:00+05:30")],
                ["NSE_EQ|INE002A01018", "RELIANCE", pd.Timestamp("2026-12-09T00:00:00+05:30"), 1205.0, 1205.0, 1180.0, 1185.0, 1000, 0, pd.Timestamp("2026-12-09T16:00:00+05:30")],
            ],
            columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi", "available_at"],
        )
        quarantine_and_save_market_bars(eq_df, exchange="NSE", segment="NSE_EQ", timeframe="1d", adjustment="raw", source="upstox_eq", root=self.root)
        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-08", net_cr=-900.0)
        r_no_idx = ask_mod.ask_quantdesk("After FII net selling, how often did Nifty 50 fall the next trading day?", root=self.root)
        self.assertEqual(r_no_idx["status"], "insufficient_data")
        self.assertFalse(r_no_idx["result"]["index_series"]["available"])
        self.assertEqual(r_no_idx["result"]["zero_match_reason"], "selling_days_missing_prices_or_calendar")
        self.assertIn("NSE_INDEX|Nifty 50", r_no_idx["answer"])

        # 3) Exactly 1 matched selling day -> labeled single observation with fraction visible (both 1/1 and 0/1)
        _save_nifty50_bars(self.root, {"2026-12-08": 24500.0, "2026-12-09": 24420.0})
        r_one = ask_mod.ask_quantdesk("After FII net selling, how often did Nifty 50 fall the next trading day?", root=self.root)
        self.assertEqual(r_one["status"], "ok")
        self.assertTrue(r_one["result"]["single_observation_warning"])
        self.assertEqual(r_one["result"]["outcome_fraction"], "1/1")
        self.assertAlmostEqual(r_one["result"]["observed_decline_rate_pct"], 100.0)
        self.assertIn("Single observation", r_one["answer"])
        self.assertIn("1/1", r_one["answer"])

        # Same single selling session where Nifty rose -> 0/1 (0.00%) labeled single observation
        _save_nifty50_bars(self.root, {"2026-12-08": 24500.0, "2026-12-09": 24610.0})
        r_zero_of_one = ask_mod.ask_quantdesk("After FII net selling, how often did Nifty 50 fall the next trading day?", root=self.root)
        self.assertEqual(r_zero_of_one["status"], "ok")
        self.assertTrue(r_zero_of_one["result"]["single_observation_warning"])
        self.assertEqual(r_zero_of_one["result"]["outcome_fraction"], "0/1")
        self.assertAlmostEqual(r_zero_of_one["result"]["observed_decline_rate_pct"], 0.0)
        self.assertIn("0/1", r_zero_of_one["answer"])

    def test_mixed_venues_monthly_exclusion_and_revision_vs_conflict(self) -> None:
        with store.connect(self.root) as db:
            # Date 1 (2026-12-01): NSE_ONLY revised final supersedes provisional -> resolved selling day (decline)
            _insert_cash(db, session_date="2026-12-01", venue_scope="NSE_ONLY", net_cr=200.0, provisional_status="provisional", published_at="2026-12-01T18:30:00+05:30", vintage_id="v_prov")
            _insert_cash(db, session_date="2026-12-01", venue_scope="NSE_ONLY", net_cr=-350.0, provisional_status="final", published_at="2026-12-02T09:00:00+05:30", vintage_id="v_fin")
            # Different venue on another day must NOT be mixed into NSE_ONLY denominator!
            _insert_cash(db, session_date="2026-12-03", venue_scope="NSE_BSE_MSEI_COMBINED", net_cr=-700.0, vintage_id="v_comb")
            # Monthly REFERENCE_ONLY & QUARANTINED rows must be excluded
            _insert_cash(db, session_date="2026-12-04", venue_scope="NSE_ONLY", net_cr=-900.0, frequency="monthly", quality_disposition="REFERENCE_ONLY", vintage_id="v_mon")
            _insert_cash(db, session_date="2026-12-04", venue_scope="NSE_ONLY", net_cr=-900.0, frequency="daily", quality_disposition="QUARANTINED", vintage_id="v_quar")
            # Date 2 (2026-12-07): Unresolvable conflicting tie (same finality & same timestamp, differing net_cr) -> excluded & surfaced!
            _insert_cash(db, session_date="2026-12-07", venue_scope="NSE_ONLY", net_cr=-100.0, source="src_a", published_at="2026-12-07T18:30:00+05:30", vintage_id="va")
            _insert_cash(db, session_date="2026-12-07", venue_scope="NSE_ONLY", net_cr=-450.0, source="src_b", published_at="2026-12-07T18:30:00+05:30", vintage_id="vb")

        _save_nifty50_bars(
            self.root,
            {
                "2026-12-01": 24000.0,
                "2026-12-02": 23900.0,
                "2026-12-03": 24100.0,
                "2026-12-04": 24000.0,
                "2026-12-07": 24200.0,
                "2026-12-08": 24050.0,
            },
        )
        res = ask_mod.ask_quantdesk("After FII net selling, how often did Nifty 50 fall the next trading day?", root=self.root)
        r = res["result"]
        self.assertEqual(r["venue_used"], "NSE_ONLY")
        self.assertEqual(r["revision_winners_resolved"], 1)
        self.assertEqual(r["conflicted_excluded_sessions"], 1)
        self.assertEqual(r["conflicts"][0]["session_date"], "2026-12-07")
        self.assertEqual(r["matched_selling_days"], 1)
        self.assertEqual(r["decline_count"], 1)

    def test_qwen_guards_future_claim_invented_1pct_wrong_rate_and_offline(self) -> None:
        # Pre-compute date relationship 2026-12-10 vs as-of 2026-12-11
        rel = ask_mod.describe_date_relation("2026-12-10", datetime.fromisoformat("2026-12-11T18:30:00+05:30"))
        self.assertEqual(rel["days_before_as_of"], 1)
        self.assertIn("historical observation", rel["temporal_relation"])

        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-01", net_cr=-500.0)
            _insert_cash(db, session_date="2026-12-03", net_cr=-250.0)
            _insert_cash(db, session_date="2026-12-07", net_cr=-100.0)
        _save_nifty50_bars(
            self.root,
            {
                "2026-12-01": 24000.0,
                "2026-12-02": 23900.0,
                "2026-12-03": 24100.0,
                "2026-12-04": 24100.0,
                "2026-12-07": 24200.0,
                "2026-12-08": 24300.0,
            },
        )

        orig_post = httpx.Client.post
        with TestClient(ws_api.app) as client:
            ask_resp = client.post(
                "/api/market/ask",
                json={"question": "After FII net selling, how often did Nifty 50 fall the next trading day?"},
            ).json()
            self.assertEqual(ask_resp["result"]["outcome_fraction"], "1/3")
            rid = ask_resp["result_id"]

            # 1) Mock Qwen claiming a future date -> rejected to Database summary.
            cov_ask = client.post("/api/market/ask", json={"question": "How much daily FII cash-flow history do I have?"}).json()
            cov_ask["date_context"] = {"as_of_date_ist": "2026-12-11", "observation_date": "2026-12-10", "days_before_as_of": 1, "temporal_relation": "historical observation (1 day before as-of date 2026-12-11)"}

            def fake_future(self_c, url, *args, **kwargs):
                if not str(url).endswith("/api/chat"):
                    return orig_post(self_c, url, *args, **kwargs)
                return httpx.Response(200, json={"message": {"content": "The date 2026-12-10 is a future date from nse_official_fiidii_api."}, "done_reason": "stop"}, request=httpx.Request("POST", url))

            with patch.object(httpx.Client, "post", new=fake_future):
                r_fut = ask_mod.explain_ask_result_with_qwen(cov_ask)
            self.assertFalse(r_fut["used_qwen"])
            self.assertEqual(r_fut["status"], "contradiction")
            self.assertEqual(r_fut["fallback_label"], "Database summary.")

            # 2) Mock Qwen inventing a 1% decline threshold -> rejected to Database summary.
            def fake_1pct(self_c, url, *args, **kwargs):
                if not str(url).endswith("/api/chat"):
                    return orig_post(self_c, url, *args, **kwargs)
                return httpx.Response(200, json={"message": {"content": "Nifty 50 fell at least 1% on 1/3 (33.33%) selling days."}, "done_reason": "stop"}, request=httpx.Request("POST", url))

            with patch.object(httpx.Client, "post", new=fake_1pct):
                r_1p = client.post("/api/market/ask/explain", json={"result_id": rid}).json()["explanation"]
            self.assertFalse(r_1p["used_qwen"])
            self.assertEqual(r_1p["status"], "contradiction")
            self.assertEqual(r_1p["fallback_label"], "Database summary.")
            self.assertIn("1/3", r_1p["fallback_text"])

            # 3) Mock Qwen contradicting percentage (66.67% instead of 33.33%) -> rejected
            def fake_wrong_pct(self_c, url, *args, **kwargs):
                if not str(url).endswith("/api/chat"):
                    return orig_post(self_c, url, *args, **kwargs)
                return httpx.Response(200, json={"message": {"content": "Nifty 50 declined 66.67% of the time across 3 matched days."}, "done_reason": "stop"}, request=httpx.Request("POST", url))

            with patch.object(httpx.Client, "post", new=fake_wrong_pct):
                r_wp = client.post("/api/market/ask/explain", json={"result_id": rid}).json()["explanation"]
            self.assertFalse(r_wp["used_qwen"])
            self.assertEqual(r_wp["status"], "contradiction")
            self.assertEqual(r_wp["fallback_label"], "Database summary.")

            # 4) Valid grounded Qwen mock -> used_qwen=True, status="ok"
            def fake_good(self_c, url, *args, **kwargs):
                if not str(url).endswith("/api/chat"):
                    return orig_post(self_c, url, *args, **kwargs)
                return httpx.Response(
                    200,
                    json={"message": {"content": "Across 3 matched FII net-selling days under NSE_ONLY, Nifty 50 fell the next session 1/3 times (33.33%)."}, "done_reason": "stop", "prompt_eval_count": 150, "eval_count": 30},
                    request=httpx.Request("POST", url),
                )

            with patch.object(httpx.Client, "post", new=fake_good):
                r_ok = client.post("/api/market/ask/explain", json={"result_id": rid}).json()["explanation"]
            self.assertTrue(r_ok["used_qwen"])
            self.assertEqual(r_ok["status"], "ok")
            self.assertIn("33.33%", r_ok["text"])

            # 5) Ollama unavailable -> falls back cleanly to Database summary.
            def fake_down(self_c, url, *args, **kwargs):
                if not str(url).endswith("/api/chat"):
                    return orig_post(self_c, url, *args, **kwargs)
                raise httpx.ConnectError("offline")

            with patch.object(httpx.Client, "post", new=fake_down):
                r_off = client.post("/api/market/ask/explain", json={"result_id": rid}).json()["explanation"]
            self.assertFalse(r_off["used_qwen"])
            self.assertEqual(r_off["status"], "unavailable")
            self.assertEqual(r_off["fallback_label"], "Database summary.")

    def test_ask_quantdesk_f8_browser_and_stale_response_guard(self) -> None:
        if not BROWSER_PATH:
            self.skipTest("No Chrome/Chromium browser executable found")

        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-01", net_cr=-500.0)
            _insert_cash(db, session_date="2026-12-03", net_cr=-250.0)
            _insert_cash(db, session_date="2026-12-07", net_cr=-100.0)
        _save_nifty50_bars(
            self.root,
            {
                "2026-12-01": 24000.0,
                "2026-12-02": 23900.0,
                "2026-12-03": 24100.0,
                "2026-12-04": 24100.0,
                "2026-12-07": 24200.0,
                "2026-12-08": 24350.0,
            },
        )

        port = _free_port()
        dead_ollama_port = _free_port()
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "workstation.api:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(ROOT_DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={
                **os.environ,
                "QUANTDESK_HOME": str(self.root),
                "QUANTDESK_DISABLE_CATCHUP": "1",
                "QUANTDESK_OLLAMA_URL": f"http://127.0.0.1:{dead_ollama_port}",
            },
        )
        try:
            for _ in range(40):
                try:
                    if httpx.get(f"http://127.0.0.1:{port}/api/capabilities", timeout=2.0).status_code == 200:
                        break
                except Exception:
                    pass
                time.sleep(0.25)

            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=BROWSER_PATH, headless=True, args=["--no-sandbox"])
                page = browser.new_page(viewport={"width": 1440, "height": 1000})
                page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
                page.get_by_role("tab", name="Research").click()
                page.get_by_test_id("f8-ask-quantdesk-card").wait_for(state="visible", timeout=15000)
                self.assertEqual(page.locator(".pane-left").count(), 0)
                self.assertEqual(page.locator(".pane-right").count(), 0)
                self.assertEqual(page.locator(".bottom-console").count(), 0)

                # Empty input rejected visibly
                page.get_by_test_id("ask-quantdesk-submit").click()
                self.assertIn("Please enter a question", page.get_by_test_id("ask-quantdesk-error").inner_text())

                # Example 1 click
                page.get_by_test_id("ask-example-coverage").click()
                page.get_by_test_id("ask-direct-answer").wait_for(state="visible", timeout=10000)
                self.assertIn("3 distinct daily FII/FPI cash trading dates", page.get_by_test_id("ask-direct-answer").inner_text())

                # Hinglish typed + Enter submit for Tool B
                inp = page.get_by_test_id("ask-quantdesk-input")
                inp.fill("FII selling ke baad next trading day Nifty kitni baar gira?")
                inp.press("Enter")
                page.wait_for_function(
                    "document.querySelector('[data-testid=\"ask-sample-size\"]')?.textContent?.includes('1/3 (33.33%)')",
                    timeout=10000,
                )
                page.locator('[data-testid="ask-how-calculated"] summary').click()
                calc_txt = page.get_by_test_id("ask-how-calculated").inner_text()
                self.assertIn("NSE_INDEX|Nifty 50", calc_txt)
                self.assertIn("Matched: 3", calc_txt)

                # Offline Ollama -> Explain with Qwen falls back to Database summary. & never labels Qwen-generated
                page.get_by_test_id("ask-qwen-explain-btn").click()
                page.get_by_test_id("ask-fallback-summary").wait_for(state="visible", timeout=10000)
                self.assertIn("Database summary.", page.get_by_test_id("ask-fallback-summary").inner_text())
                self.assertEqual(page.get_by_test_id("ask-qwen-text").count(), 0)

                # Stale response race guard: delay Question 1 response 1200ms while immediately submitting Question 2
                def intercept_ask(route):
                    req_body = json.loads(route.request.post_data or "{}")
                    if "history" in req_body.get("question", "").lower():
                        time.sleep(1.2)
                    route.continue_()

                page.route("**/api/market/ask", intercept_ask)
                inp.fill("How much daily FII cash-flow history do I have?")
                page.get_by_test_id("ask-quantdesk-submit").click()
                page.wait_for_timeout(150)
                # Submit second question naturally while first request is still in-flight
                page.get_by_test_id("ask-example-nifty-decline").click()
                page.get_by_test_id("ask-direct-answer").wait_for(state="visible", timeout=10000)
                page.wait_for_timeout(1600)
                final_answer = page.get_by_test_id("ask-direct-answer").inner_text()
                self.assertIn("1/3", final_answer)
                self.assertNotIn("3 distinct daily", final_answer)
                page.unroute("**/api/market/ask")
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=15)

    def test_nsdl_fpi_parser_sign_units_and_idempotent_two_run_import_with_fallback(self) -> None:
        # Preserve existing NSE_ONLY history (0 matched selling days)
        with store.connect(self.root) as db:
            _insert_cash(db, session_date="2026-12-10", venue_scope="NSE_ONLY", category="FII", net_cr=4985.56)

        nsdl_html_run1 = """
        <html><body>
        <table><tr><td>To Date :</td></tr></table>
        <table>
          <tr><th>Reporting Date</th><th>Debt/Equity</th><th>Investment Route</th><th>Gross Purchases(Rs Crore)</th><th>Gross Sales(Rs Crore)</th><th>Net Investment (Rs Crore)</th></tr>
          <tr><td>05-Oct-2026</td><td>Equity</td><td>Stock Exchange</td><td>14,998.02</td><td>17,148.62</td><td>(2150.60)</td></tr>
          <tr><td>Primary market &amp; others</td><td>723.00</td><td>0.00</td><td>723.00</td></tr>
          <tr><td>Debt-FAR</td><td>Stock Exchange</td><td>100.00</td><td>200.00</td><td>(100.00)</td></tr>
          <tr><td>14-Oct-2026</td><td>Equity</td><td>Stock Exchange</td><td>15,969.92</td><td>14,321.12</td><td>1648.80</td></tr>
          <tr><td>15-Oct-2026</td><td>Equity</td><td>Stock Exchange</td><td>13,919.63</td><td>16,976.76</td><td>(3057.13)</td></tr>
        </table>
        <table>
          <tr><th>Reporting Date</th><th>Derivatives</th><th>No. of Contracts</th><th>Amount in Crore</th></tr>
          <tr><td>05-Oct-2026</td><td>Index Futures</td><td>1000</td><td>100.00</td></tr>
        </table>
        <input type="hidden" name="__VIEWSTATE" value="run1_token" />
        </body></html>
        """
        nsdl_html_run2 = nsdl_html_run1.replace("run1_token", "run2_different_viewstate_token")

        res1 = ws_dl.sync_nsdl_fpi_daily_archive("30-Oct-2026", html_override=nsdl_html_run1, root=self.root)
        self.assertEqual(res1["status"], "OK")
        self.assertEqual(res1["rows_parsed"], 3)
        self.assertEqual(res1["inserted"], 3)
        self.assertEqual(res1["nse_only_rows_preserved"], 1)
        self.assertEqual(res1["nsdl_fpi_daily_rows_total"], 3)
        self.assertEqual(res1["selling_days_parsed"], 2)

        # Run second time with altered ViewState -> ZERO duplicate observations added!
        res2 = ws_dl.sync_nsdl_fpi_daily_archive("30-Oct-2026", html_override=nsdl_html_run2, root=self.root)
        self.assertEqual(res2["status"], "OK")
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["skipped_existing"], 3)
        self.assertEqual(res2["nsdl_fpi_daily_rows_total"], 3)
        self.assertEqual(res2["nse_only_rows_preserved"], 1)

        with store.connect(self.root) as db:
            # Verify derivatives OI and Debt rows did NOT enter fii_dii_cash_flows
            self.assertEqual(int(db.execute("SELECT count(*) FROM fii_dii_cash_flows").fetchone()[0]), 4)

        _save_nifty50_bars(
            self.root,
            {
                "2026-10-05": 22555.75,
                "2026-10-06": 22776.10,  # rise after 2026-10-05 selling
                "2026-10-14": 22622.70,
                "2026-10-15": 22997.35,
                "2026-10-16": 22900.00,  # decline after 2026-10-15 selling
            },
        )

        # Tool A counts all 4 distinct daily dates (1 NSE_ONLY + 3 NSDL_FPI)
        cov = ask_mod.ask_quantdesk("How much daily FII cash-flow history do I have?", root=self.root)
        self.assertEqual(cov["result"]["distinct_dates_count"], 4)
        self.assertEqual(cov["result"]["latest_trading_date"], "2026-12-10")

        # Tool B falls back cleanly to single coherent NSDL_FPI because NSE_ONLY has 0 matched selling days
        ev = ask_mod.ask_quantdesk("After FII net selling, how often did Nifty 50 fall the next trading day?", root=self.root)
        self.assertEqual(ev["status"], "ok")
        self.assertEqual(ev["result"]["venue_used"], "NSDL_FPI")
        self.assertTrue(ev["result"]["venue_fallback_used"])
        self.assertEqual(ev["result"]["matched_selling_days"], 2)
        self.assertEqual(ev["result"]["decline_count"], 1)
        self.assertEqual(ev["result"]["outcome_fraction"], "1/2")
        self.assertAlmostEqual(ev["result"]["observed_decline_rate_pct"], 50.0, places=2)

