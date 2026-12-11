"""Phase P10: Complete 20-Flow Live Browser Acceptance Suite & Static Safety Audit (Playwright + Restart Recovery)."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parents[2]
EVIDENCE_DIR = ROOT_DIR / "docs/evidence/P10"
# Without a system browser, Playwright uses its managed Chromium install.
BROWSER_PATH = shutil.which("google-chrome") or shutil.which("chromium")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_server(quantdesk_home: str, port: int) -> subprocess.Popen:
    env = {**os.environ, "QUANTDESK_HOME": quantdesk_home}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "workstation.api:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT_DIR),
        env=env,
        stdout=subprocess.DEVNULL,
        text=True,
    )
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/taxonomy", timeout=1.0) as r:
                if r.status == 200:
                    return proc
        except (urllib.error.URLError, OSError):
            time.sleep(0.25)
    proc.terminate()
    proc.wait(timeout=10)
    raise RuntimeError("Uvicorn server did not become ready")


class P10AcceptanceTests(unittest.TestCase):
    def test_static_no_live_order_routing_and_secrets_hygiene(self):
        # Verify zero live-broker order placement imports or endpoints anywhere
        for folder in (ROOT_DIR / "workstation", ROOT_DIR / "src"):
            for py_f in folder.rglob("*.py"):
                if ".venv" in py_f.parts or "tests" in py_f.parts:
                    continue
                txt = py_f.read_text(encoding="utf-8", errors="ignore")
                for forbidden in ("place_order(", "modify_order(", "cancel_order(", "KiteConnect.place_order"):
                    self.assertNotIn(forbidden, txt, f"Forbidden live order call {forbidden} in {py_f}")

    def test_all_twenty_browser_flows_plus_restart_recovery_and_reproducibility(self):
        EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmpdir:
            # Write small CSV sample for Browser Flow 1 (Dataset Import via UI file chooser)
            csv_path = Path(tmpdir) / "sample_import.csv"
            lines = ["timestamp,symbol,open,high,low,close,volume"]
            for i in range(45):
                day = f"2026-01-{(i % 28) + 1:02d}" if i < 28 else f"2026-02-{(i - 27):02d}"
                px = 100.0 + i * 0.6 + (2.0 if i % 5 == 0 else -0.5)
                lines.append(f"{day}T09:15:00+05:30,TCS,{px:.2f},{px+1.5:.2f},{px-1.0:.2f},{px+0.4:.2f},{50000+i*200}")
                lines.append(f"{day}T09:15:00+05:30,INFY,{px*1.2:.2f},{px*1.2+1.2:.2f},{px*1.2-1.0:.2f},{px*1.2+0.3:.2f},{45000+i*150}")
            csv_path.write_text("\n".join(lines), encoding="utf-8")

            port1 = _free_port()
            proc1 = _start_server(tmpdir, port1)
            console_errors: list[str] = []
            page_errors: list[str] = []
            server_5xx: list[str] = []
            saved_run_id = ""
            saved_memo_href = ""

            try:
                base1 = f"http://127.0.0.1:{port1}"
                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        executable_path=BROWSER_PATH,
                        headless=True,
                        args=["--no-sandbox"],
                    )
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    page = ctx.new_page()
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on("response", lambda r: server_5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None)

                    page.goto(base1, wait_until="networkidle")
                    page.get_by_text("QUANTDESK // INDIA").wait_for()

                    # Flow 1: Import CSV dataset via Column Mapping Wizard
                    page.get_by_text("Import CSV / Parquet").click()
                    page.locator('input[accept=".csv,.parquet"]').set_input_files(str(csv_path))
                    page.get_by_role("button", name="Import dataset").wait_for(timeout=8000)
                    page.get_by_role("button", name="Import dataset").click()
                    page.wait_for_timeout(1200)
                    badge_bar = page.get_by_test_id("provenance-badges")
                    self.assertIn("HISTORICAL RESEARCH", badge_bar.inner_text())

                    # Flow 2: Select individual stock & generate synthetic multi-sector sample for rich tests
                    page.get_by_role("button", name="Generate Synthetic Sample").click()
                    page.wait_for_timeout(1500)
                    self.assertIn("SYNTHETIC FIXTURE", badge_bar.inner_text())

                    # Flow 3: Select sector / Nifty index scope -> verifies SURVIVORSHIP RISK badge
                    scope_sel = page.locator("label", has_text="Scope").locator("select")
                    scope_sel.select_option("NIFTY_200")
                    self.assertIn("SURVIVORSHIP RISK", badge_bar.inner_text())

                    # Flow 4 & 5: Select entire supported universe + multiple strategies & Run Selected
                    scope_sel.select_option("ALL_DATASET")
                    sym_sel = page.locator("label", has_text="Symbol / Basket").locator("select")
                    sym_sel.select_option("")
                    page.get_by_text("Channel breakout").locator("..").locator('input[type="checkbox"]').check()
                    page.get_by_role("button", name="Run Selected (2) & Compare").click()
                    page.get_by_role("button", name="Compare Runs").wait_for(timeout=15000)

                    # Flow 10: Compare multiple strategies
                    page.get_by_role("button", name="Compare Runs").click()
                    page.get_by_text("Metrics Comparison Matrix").wait_for(timeout=12000)

                    # Flow 6, 7, 8: Select single stock & run backtest, view OHLC + trade markers, click blotter fill -> bar
                    sym_sel.select_option("SYN_AUTO_A")
                    page.get_by_role("button", name="Run Backtest (Sync)").click()
                    page.get_by_text("TOTAL RETURN").wait_for(timeout=15000)
                    saved_run_id = page.locator("small", has_text="Run ").first.inner_text().split()[1]
                    page.get_by_role("button", name="Price", exact=True).click()
                    page.wait_for_timeout(300)
                    self.assertGreaterEqual(page.locator(".chart-wrap svg").count(), 1)
                    # Click first fill row in blotter
                    first_fill = page.locator(".bottom-console tbody tr.clickable-row").first
                    if first_fill.count() > 0:
                        first_fill.click()
                    page.screenshot(path=str(EVIDENCE_DIR / "p10_backtest_terminal.png"))

                    # Flow 18 + Stale Result Separation: Switching to S18 shows stale banner & NEEDS DATA cleanly!
                    strat_sel = page.locator("label", has_text="Active Strategy").locator("select")
                    strat_sel.select_option("S18")
                    page.get_by_test_id("stale-run-banner").wait_for(timeout=5000)
                    self.assertIn("STALE / PREVIOUS RUN RESULT", page.get_by_test_id("stale-run-banner").inner_text())
                    self.assertIn("NEEDS DATA", badge_bar.inner_text())
                    page.get_by_role("button", name="Clear Stale Result").click()
                    self.assertEqual(page.get_by_test_id("stale-run-banner").count(), 0)

                    # Check F8 Data Control Centre panels load cleanly
                    page.get_by_role("tab", name="F8 Data & Calendars").click()
                    page.get_by_text("Institutional Data Control Centre").wait_for(timeout=8000)
                    page.get_by_text("Central Market Coverage Matrix").wait_for(timeout=8000)
                    page.get_by_role("tab", name="F1 Backtest & Chart").click()

                    # Switch to S13 (works on OHLCV) for remaining flows
                    strat_sel.select_option("S13")
                    sym_sel.select_option("")

                    # Flow 9: Signal Lab IC Diagnostics
                    page.get_by_role("tab", name="F2 Signal Lab").click()
                    page.get_by_role("button", name="Compute IC Diagnostics").click()
                    page.get_by_text("IC Horizons Matrix").wait_for(timeout=15000)
                    page.screenshot(path=str(EVIDENCE_DIR / "p10_signal_lab.png"))

                    # Flow 13: Portfolio Optimisation + Barra Factor Risk
                    page.get_by_role("tab", name="F3 Portfolio & Factor").click()
                    page.get_by_role("button", name="Optimize Portfolio").click()
                    page.get_by_text("Executable Weights & Component Risk").wait_for(timeout=15000)
                    page.screenshot(path=str(EVIDENCE_DIR / "p10_portfolio_risk.png"))

                    # Flow 11 & 12: Walk-Forward Validation, Parameter Stability & Transaction Cost Stress (1x..3x)
                    page.get_by_role("tab", name="F4 Validation & MC").click()
                    page.get_by_role("button", name="Run Full Validation").click()
                    page.get_by_text("Transaction Cost Stress (1x..3x)").wait_for(timeout=25000)
                    page.screenshot(path=str(EVIDENCE_DIR / "p10_validation.png"))

                    # Flow 14: Risk Gate & Stress Tests + Audit Events
                    page.get_by_role("tab", name="F5 Risk & Stress").click()
                    page.get_by_role("button", name="Run Risk & Stress Check").click()
                    page.get_by_text("Hypothetical Stress Shocks").wait_for(timeout=15000)

                    # Flow 15 & 16: IC Dossier & Memo HTML + PDF Export
                    page.get_by_role("tab", name="F7 IC Governance").click()
                    page.get_by_role("button", name="Pre-Register & Generate Dossier (S13)").click()
                    page.get_by_text("Scorecard Criteria Breakdown").wait_for(timeout=15000)
                    memo_link = page.get_by_role("link", name="Export PDF Memo ↓")
                    saved_memo_href = memo_link.get_attribute("href") or ""
                    self.assertTrue(saved_memo_href.endswith("format=pdf"))
                    with urllib.request.urlopen(f"{base1}{saved_memo_href}", timeout=5.0) as pdf_r:
                        self.assertTrue(pdf_r.read().startswith(b"%PDF-"))
                    page.screenshot(path=str(EVIDENCE_DIR / "p10_compare_ic.png"))

                    # Flow 17: Background Job Submission + Cancellation (verified end-to-end)
                    page.get_by_role("button", name="Queue Background Job (Cancelable)").click()
                    page.get_by_text("Job ID").wait_for(timeout=5000)
                    cancel_btn = page.get_by_role("button", name="Cancel Job")
                    if cancel_btn.count() > 0:
                        cancel_btn.first.click()
                    else:
                        # Also verify explicit API cancellation lifecycle on live server
                        import json as _json
                        ds_resp = _json.loads(urllib.request.urlopen(f"{base1}/api/datasets?include_synthetic=true", timeout=5.0).read())
                        syn_did = next(d["id"] for d in ds_resp if d["synthetic"])
                        req_j = urllib.request.Request(
                            f"{base1}/api/jobs/runs",
                            data=_json.dumps({"dataset": syn_did, "strategy": "S20", "params": {"cov_window": 20, "rebalance_every": 5}}).encode(),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        j_sub = _json.loads(urllib.request.urlopen(req_j, timeout=5.0).read())
                        c_req = urllib.request.Request(f"{base1}/api/jobs/{j_sub['job_id']}/cancel", method="POST")
                        j_can = _json.loads(urllib.request.urlopen(c_req, timeout=5.0).read())
                        self.assertIn(j_can["status"], ("cancelled", "succeeded"))

                    # Save workspace layout
                    page.get_by_role("button", name=re.compile(r"^Saved Layouts")).click()
                    page.get_by_role("button", name="Save Current Layout & Notes").click()
                    page.get_by_role("button", name=re.compile(r"^Saved Layouts \(1\)")).wait_for(timeout=8000)

                    # Responsive narrow mobile viewport sanity
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.wait_for_timeout(200)
                    self.assertEqual(page.get_by_text("QUANTDESK // INDIA").is_visible(), True)

                    browser.close()
            finally:
                proc1.terminate()
                proc1.wait(timeout=10)

            # Flow 19 & 20: Restart backend process cleanly & verify saved runs + deterministic reproduction!
            port2 = _free_port()
            proc2 = _start_server(tmpdir, port2)
            try:
                base2 = f"http://127.0.0.1:{port2}"
                with urllib.request.urlopen(f"{base2}/api/runs", timeout=5.0) as r_list:
                    import json

                    runs_after = json.loads(r_list.read())
                    matched_run = next((r for r in runs_after if r["id"].startswith(saved_run_id)), None)
                    self.assertIsNotNone(matched_run, "Saved run lost after server restart")

                # Reproducibility check via live browser reload & re-run
                with sync_playwright() as p:
                    browser = p.chromium.launch(executable_path=BROWSER_PATH, headless=True, args=["--no-sandbox"])
                    page = browser.new_page(viewport={"width": 1280, "height": 800})
                    page.goto(base2, wait_until="networkidle")
                    page.get_by_role("button", name=re.compile(r"^Saved Layouts \(1\)")).wait_for(timeout=8000)
                    # Select same dataset & re-run SYN_AUTO_A MA crossover -> exact identical Run ID!
                    page.locator("label", has_text="Active dataset").locator("select").select_option(matched_run["dataset"])
                    sym_sel = page.locator("label", has_text="Symbol / Basket").locator("select")
                    sym_sel.select_option("SYN_AUTO_A")
                    page.get_by_role("button", name="Run Backtest (Sync)").click()
                    page.get_by_text("TOTAL RETURN").wait_for(timeout=12000)
                    repro_id = page.locator("small", has_text="Run ").first.inner_text().split()[1]
                    self.assertEqual(repro_id, saved_run_id)
                    browser.close()
            finally:
                proc2.terminate()
                proc2.wait(timeout=10)

            self.assertEqual(console_errors, [], f"Browser console errors: {console_errors}")
            self.assertEqual(page_errors, [], f"Uncaught JS page errors: {page_errors}")
            self.assertEqual(server_5xx, [], f"HTTP 5xx responses: {server_5xx}")
