"""Tests for read-only Daily FII Cash Coverage SQL query, API routes, Qwen Ollama integration, and F8 UI resilience."""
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
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from workstation import api as ws_api
from workstation import data as ws_data
from workstation.data_layer import flows, store

ROOT_DIR = Path(__file__).resolve().parents[2]
BROWSER_PATH = shutil.which("google-chrome") or shutil.which("chromium")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _insert_cash_row(
    db,
    *,
    session_date: str,
    venue_scope: str,
    category: str,
    net_cr: float | None,
    frequency: str,
    source: str,
    quality_disposition: str = "VALID",
    vintage_id: str = "v1",
) -> None:
    db.execute(
        """
        INSERT INTO fii_dii_cash_flows
        (session_date, venue_scope, investor_category, gross_buy_cr, gross_sell_cr, net_cr,
         currency, scale, frequency, provisional_status, source, release_evidence,
         published_at, first_seen_at, fetched_at, available_at, raw_sha256, vintage_id, quality_disposition)
        VALUES (?, ?, ?, ?, ?, ?, 'INR', 'crore', ?, 'provisional', ?, 'test_evidence',
                NULL, '2026-12-10T18:30:00+05:30', '2026-12-10T18:30:00+05:30', '2026-12-10T18:30:00+05:30', 'sha', ?, ?)
        """,
        [
            session_date,
            venue_scope,
            category,
            100.0 if net_cr is not None else None,
            50.0 if net_cr is not None else None,
            net_cr,
            frequency,
            source,
            vintage_id,
            quality_disposition,
        ],
    )


class DailyFiiCoverageQwenTests(unittest.TestCase):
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

    def test_empty_fii_cash_coverage_returns_zero_and_null(self) -> None:
        cov = flows.get_fii_cash_coverage(root=self.root)
        self.assertEqual(cov["distinct_dates_count"], 0)
        self.assertIsNone(cov["latest_trading_date"])
        self.assertEqual(cov["latest_date_sources"], [])
        self.assertIn("+05:30", cov["queried_at_ist"])

        with TestClient(ws_api.app) as client:
            r = client.get("/api/market/fii-cash-coverage")
            self.assertEqual(r.status_code, 200)
            body = r.json()
            self.assertEqual(body["distinct_dates_count"], 0)
            self.assertIsNone(body["latest_trading_date"])
            self.assertEqual(body["latest_date_sources"], [])

    def test_two_sources_same_date_count_stays_one_and_exclusions_work(self) -> None:
        with store.connect(self.root) as db:
            # Two valid daily FII/FPI records on 2026-12-10 from different source/venue pairs -> MUST count as 1 date!
            _insert_cash_row(
                db,
                session_date="2026-12-10",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=4985.56,
                frequency="daily",
                source="nse_official_fiidii_api",
                quality_disposition="VALID",
                vintage_id="v1",
            )
            _insert_cash_row(
                db,
                session_date="2026-12-10",
                venue_scope="NSE_BSE_MSEI",
                category="FPI",
                net_cr=5120.10,
                frequency="daily",
                source="cdsl_fpi_daily",
                quality_disposition="VALID",
                vintage_id="v2",
            )
            # Rows that MUST BE EXCLUDED:
            # 1) DII daily on different date
            _insert_cash_row(
                db,
                session_date="2026-12-11",
                venue_scope="NSE_ONLY",
                category="DII",
                net_cr=3944.39,
                frequency="daily",
                source="nse_official_fiidii_api",
            )
            # 2) Monthly FII rows (even if VALID or REFERENCE_ONLY)
            _insert_cash_row(
                db,
                session_date="2026-11-01",
                venue_scope="MONEYCONTROL_SECONDARY",
                category="FII",
                net_cr=-2500.0,
                frequency="monthly",
                source="Moneycontrol (monthly reference)",
                quality_disposition="REFERENCE_ONLY",
            )
            # 3) Daily REFERENCE_ONLY
            _insert_cash_row(
                db,
                session_date="2026-12-09",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=100.0,
                frequency="daily",
                source="unverified_feed",
                quality_disposition="REFERENCE_ONLY",
            )
            # 4) Daily QUARANTINED
            _insert_cash_row(
                db,
                session_date="2026-12-08",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=200.0,
                frequency="daily",
                source="bad_feed",
                quality_disposition="QUARANTINED",
            )
            # 5) Null net_cr
            _insert_cash_row(
                db,
                session_date="2026-12-07",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=None,
                frequency="daily",
                source="incomplete_feed",
                quality_disposition="VALID",
            )
            # 6) Empty session_date
            _insert_cash_row(
                db,
                session_date="  ",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=12.0,
                frequency="daily",
                source="blank_date_feed",
                quality_disposition="VALID",
            )

        with TestClient(ws_api.app) as client:
            r = client.get("/api/market/fii-cash-coverage")
            self.assertEqual(r.status_code, 200)
            cov = r.json()

        self.assertEqual(cov["distinct_dates_count"], 1)
        self.assertEqual(cov["latest_trading_date"], "2026-12-10")
        self.assertEqual(
            cov["latest_date_sources"],
            [
                {"source": "cdsl_fpi_daily", "venue_scope": "NSE_BSE_MSEI"},
                {"source": "nse_official_fiidii_api", "venue_scope": "NSE_ONLY"},
            ],
        )

    def test_qwen_explain_payload_freshness_error_resilience_and_no_db_write(self) -> None:
        with store.connect(self.root) as db:
            _insert_cash_row(
                db,
                session_date="2026-12-10",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=4985.56,
                frequency="daily",
                source="nse_official_fiidii_api",
            )

        captured_posts: list[dict] = []
        orig_post = httpx.Client.post

        def fake_post_valid(self_client, url, *args, **kwargs):
            if not str(url).endswith("/api/chat"):
                return orig_post(self_client, url, *args, **kwargs)
            captured_posts.append({"url": str(url), "json": kwargs.get("json"), "timeout": self_client.timeout})
            return httpx.Response(
                200,
                json={
                    "message": {
                        "role": "assistant",
                        "content": " The metadata shows 1 date.\n</think>\n\nThere is 1 distinct daily FII trading date (2026-12-10), sourced from nse_official_fiidii_api (NSE_ONLY).",
                    },
                    "done": True,
                    "done_reason": "stop",
                    "prompt_eval_count": 145,
                    "eval_count": 32,
                },
                request=httpx.Request("POST", url),
            )

        with (
            patch.object(httpx.Client, "post", new=fake_post_valid),
            TestClient(ws_api.app) as client,
        ):
            r1 = client.post("/api/market/fii-cash-coverage/explain")
            r2 = client.post("/api/market/fii-cash-coverage/explain")

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(len(captured_posts), 2)  # Fresh request every time, zero caching
        req_json = captured_posts[0]["json"]
        self.assertTrue(captured_posts[0]["url"].endswith("/api/chat"))
        self.assertEqual(req_json["model"], "qwen3:4b")
        self.assertIs(req_json["think"], False)
        self.assertIs(req_json["stream"], False)
        self.assertLessEqual(int(req_json["options"]["num_predict"]), 200)
        self.assertEqual(req_json["messages"][-1]["role"], "assistant")
        # Ensure user prompt carries ONLY the verified coverage JSON fields
        user_msg = req_json["messages"][1]["content"]
        self.assertIn("2026-12-10", user_msg)
        self.assertIn("nse_official_fiidii_api", user_msg)
        self.assertNotIn("SELECT ", user_msg)

        b1 = r1.json()
        self.assertEqual(b1["coverage"]["distinct_dates_count"], 1)
        self.assertEqual(b1["coverage"]["latest_trading_date"], "2026-12-10")
        self.assertEqual(b1["explanation"]["status"], "ok")
        self.assertEqual(b1["explanation"]["prompt_eval_count"], 145)
        self.assertEqual(b1["explanation"]["eval_count"], 32)
        self.assertEqual(b1["explanation"]["done_reason"], "stop")
        self.assertIsNone(b1["explanation"]["fallback_label"])
        self.assertIs(b1["explanation"]["persisted"], False)
        self.assertIsNone(b1["explanation"]["mismatch_warning"])

        # Model hallucinating wrong count/date -> mismatch warning raised, card coverage UNTOUCHED, nothing written to DB
        def fake_post_wrong_nums(self_client, url, *args, **kwargs):
            if not str(url).endswith("/api/chat"):
                return orig_post(self_client, url, *args, **kwargs)
            return httpx.Response(
                200,
                json={
                    "message": {
                        "role": "assistant",
                        "content": "Total 25 trading dates hain aur latest date 2024-01-01 hai.",
                    },
                    "done": True,
                    "done_reason": "stop",
                },
                request=httpx.Request("POST", url),
            )

        with (
            patch.object(httpx.Client, "post", new=fake_post_wrong_nums),
            TestClient(ws_api.app) as client,
        ):
            rw = client.post("/api/market/fii-cash-coverage/explain").json()
        self.assertEqual(rw["coverage"]["distinct_dates_count"], 1)
        self.assertEqual(rw["coverage"]["latest_trading_date"], "2026-12-10")
        self.assertIsNotNone(rw["explanation"]["mismatch_warning"])

        # Ollama down / timeout -> coverage card STILL returns authoritative data cleanly
        def fake_post_timeout(self_client, url, *args, **kwargs):
            if not str(url).endswith("/api/chat"):
                return orig_post(self_client, url, *args, **kwargs)
            raise httpx.ReadTimeout("timed out")

        def fake_post_down(self_client, url, *args, **kwargs):
            if not str(url).endswith("/api/chat"):
                return orig_post(self_client, url, *args, **kwargs)
            raise httpx.ConnectError("connection refused")

        with TestClient(ws_api.app) as client:
            with patch.object(httpx.Client, "post", new=fake_post_timeout):
                rt = client.post("/api/market/fii-cash-coverage/explain").json()
            self.assertEqual(rt["coverage"]["distinct_dates_count"], 1)
            self.assertEqual(rt["explanation"]["status"], "timeout")
            self.assertEqual(rt["explanation"]["fallback_label"], "Database summary.")
            self.assertIn("2026-12-10", rt["explanation"]["fallback_text"])

            with patch.object(httpx.Client, "post", new=fake_post_down):
                rd = client.post("/api/market/fii-cash-coverage/explain").json()
            self.assertEqual(rd["coverage"]["distinct_dates_count"], 1)
            self.assertEqual(rd["explanation"]["status"], "unavailable")
            self.assertEqual(rd["explanation"]["fallback_label"], "Database summary.")
            self.assertIn("nse_official_fiidii_api", rd["explanation"]["fallback_text"])

        # Verify ZERO model outputs written to DuckDB audit_log, research_journal, or cash table
        with store.connect(self.root) as db:
            self.assertEqual(int(db.execute("SELECT count(*) FROM audit_log").fetchone()[0]), 0)
            self.assertEqual(int(db.execute("SELECT count(*) FROM research_journal").fetchone()[0]), 0)
            self.assertEqual(int(db.execute("SELECT count(*) FROM fii_dii_cash_flows").fetchone()[0]), 1)

    def test_f8_ui_card_and_qwen_offline_graceful_fallback_in_browser(self) -> None:
        with store.connect(self.root) as db:
            _insert_cash_row(
                db,
                session_date="2026-12-10",
                venue_scope="NSE_ONLY",
                category="FII",
                net_cr=4985.56,
                frequency="daily",
                source="nse_official_fiidii_api",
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
                page.get_by_role("tab", name="F8 Data & Calendars").click()
                page.get_by_test_id("f8-daily-fii-coverage-card").wait_for(state="visible", timeout=15000)
                page.wait_for_function(
                    "document.querySelector('[data-testid=\"fii-cov-latest-date\"]')?.textContent?.includes('2026-12-10')",
                    timeout=10000,
                )
                self.assertEqual(page.get_by_test_id("fii-cov-count").inner_text().strip(), "1")
                self.assertEqual(page.get_by_test_id("fii-cov-latest-date").inner_text().strip(), "2026-12-10")
                self.assertIn("nse_official_fiidii_api (NSE_ONLY)", page.get_by_test_id("fii-cov-sources").inner_text())
                self.assertIn("+05:30", page.get_by_test_id("fii-cov-queried-at").inner_text())

                page.get_by_test_id("qwen-explain-btn").click()
                page.get_by_test_id("qwen-explain-box").wait_for(state="visible", timeout=10000)
                self.assertEqual(page.get_by_test_id("fii-cov-count").inner_text().strip(), "1")
                self.assertEqual(page.get_by_test_id("fii-cov-latest-date").inner_text().strip(), "2026-12-10")
                self.assertIn("UNAVAILABLE", page.get_by_test_id("qwen-explain-box").inner_text())
                self.assertIn("Database summary.", page.get_by_test_id("qwen-fallback-summary").inner_text())
                browser.close()
        finally:
            proc.terminate()
            proc.wait(timeout=15)


if __name__ == "__main__":
    unittest.main()
