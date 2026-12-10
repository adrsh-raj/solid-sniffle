"""Browser-level verification suite for Phase P9: Institutional Terminal UI (Playwright Chrome)."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT_DIR = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class P9TerminalUITests(unittest.TestCase):
    def test_terminal_ui_renders_executes_commands_and_switches_panels(self):
        dist_html = ROOT_DIR / "workstation/frontend/dist/index.html"
        self.assertTrue(dist_html.is_file(), "Frontend dist/index.html missing; run npm run build first")

        port = _free_port()
        with tempfile.TemporaryDirectory() as tmpdir:
            env = {**os.environ, "QUANTDESK_HOME": tmpdir}
            proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "workstation.api:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=str(ROOT_DIR),
                env=env,
                stdout=subprocess.DEVNULL,
                text=True,
            )
            try:
                base_url = f"http://127.0.0.1:{port}"
                # Wait for health / root readiness
                import urllib.error
                import urllib.request

                ready = False
                for _ in range(40):
                    try:
                        with urllib.request.urlopen(f"{base_url}/api/taxonomy", timeout=1.0) as r:
                            if r.status == 200:
                                ready = True
                                break
                    except (urllib.error.URLError, OSError):
                        time.sleep(0.25)
                self.assertTrue(ready, "Uvicorn terminal backend failed to become ready in time")

                console_errors: list[str] = []
                page_errors: list[str] = []
                server_5xx: list[str] = []

                with sync_playwright() as p:
                    browser = p.chromium.launch(
                        executable_path=shutil.which("google-chrome") or shutil.which("chromium"),
                        headless=True,
                        args=["--no-sandbox"],
                    )
                    page = browser.new_page(viewport={"width": 1440, "height": 900})
                    page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on("response", lambda resp: server_5xx.append(f"{resp.status} {resp.url}") if resp.status >= 500 else None)

                    page.goto(base_url, wait_until="networkidle")
                    page.get_by_text("QUANTDESK // INDIA").wait_for()
                    badge_bar = page.get_by_test_id("provenance-badges")
                    self.assertIn("PAPER ONLY", badge_bar.inner_text())
                    self.assertIn("ILLUSTRATIVE COSTS", badge_bar.inner_text())
                    self.assertIn("HOLDOUT LOCKED", badge_bar.inner_text())

                    # Toggle Lakh/Crore mode
                    page.get_by_role("button", name="₹ L/Cr OFF").click()
                    page.get_by_role("button", name="₹ L/Cr ON").wait_for()

                    # Generate Synthetic sample dataset
                    page.get_by_role("button", name="Generate Synthetic Sample").click()
                    page.wait_for_timeout(1200)
                    self.assertIn("SYNTHETIC FIXTURE", badge_bar.inner_text())

                    # Execute command bar backtest `BT MA`
                    cmd_input = page.get_by_label("Command bar")
                    cmd_input.fill("BT MA")
                    cmd_input.press("Enter")
                    page.get_by_text("TOTAL RETURN").wait_for(timeout=15000)
                    self.assertGreaterEqual(page.locator(".chart-wrap svg").count(), 1)

                    # Execute IC S19 command & verify Signal Lab chart renders
                    cmd_input.fill("IC S19")
                    cmd_input.press("Enter")
                    page.get_by_text("IC Horizons Matrix").wait_for(timeout=15000)

                    # Switch through Function Key tabs F3..F8
                    for tab_label in (
                        "F3 Portfolio & Factor",
                        "F4 Validation & MC",
                        "F5 Risk & Stress",
                        "F6 Compare & Combine",
                        "F7 IC Governance",
                        "F8 Data & Calendars",
                    ):
                        page.get_by_role("tab", name=tab_label).click()
                        page.wait_for_timeout(150)

                    # Save Workspace Layout in bottom drawer & verify recovery after reload
                    page.get_by_role("button", name="Saved Layouts (0)").click()
                    page.get_by_role("button", name="Save Current Layout & Notes").click()
                    page.get_by_role("button", name="Saved Layouts (1)").wait_for(timeout=8000)

                    page.reload(wait_until="networkidle")
                    page.get_by_role("button", name="Saved Layouts (1)").wait_for(timeout=8000)

                    browser.close()

                self.assertEqual(console_errors, [], f"Console errors: {console_errors}")
                self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
                self.assertEqual(server_5xx, [], f"HTTP 5xx errors: {server_5xx}")
            finally:
                proc.terminate()
                proc.wait(timeout=10)
