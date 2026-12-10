"""P1 tests: Historical Reference Bundle validator, atomic staged import, provenance, and F8 inventory API."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.data_layer.reference_bundle import (
    fetch_incremental_fred_india_macro,
    get_data_inventory,
    get_series_samples,
    import_reference_bundle,
    validate_and_parse_bundle,
)
from workstation.data_layer.store import connect


def _build_mini_bundle_zip(
    *,
    obs_rows: list[dict[str, str]] | None = None,
    override_sha: str | None = None,
    drop_source_key: str | None = None,
    tamper_cov_rows: dict[str, int] | None = None,
) -> bytes:
    if obs_rows is None:
        obs_rows = [
            {"series_id": "BIS_IN_POLICY_RATE", "observation_date": "2000-01-03", "value": "8.0", "unit": "percent", "frequency": "daily", "source_id": "bis"},
            {"series_id": "BIS_IN_POLICY_RATE", "observation_date": "2025-12-05", "value": "5.25", "unit": "percent", "frequency": "daily", "source_id": "bis"},
            {"series_id": "INDIRLTLT01STM", "observation_date": "2025-11-01", "value": "6.72", "unit": "percent", "frequency": "monthly", "source_id": "INDIRLTLT01STM"},
            {"series_id": "IRSTCI01INM156N", "observation_date": "2025-11-01", "value": "5.95", "unit": "percent", "frequency": "monthly", "source_id": "IRSTCI01INM156N"},
            {"series_id": "CASH_FII_BUY", "observation_date": "2025-11-01", "value": "120000.50", "unit": "INR crore", "frequency": "monthly", "source_id": "cash"},
            {"series_id": "CASH_FII_SELL", "observation_date": "2025-11-01", "value": "125000.00", "unit": "INR crore", "frequency": "monthly", "source_id": "cash"},
            {"series_id": "CASH_FII_NET", "observation_date": "2025-11-01", "value": "-4999.50", "unit": "INR crore", "frequency": "monthly", "source_id": "cash"},
            {"series_id": "CASH_DII_BUY", "observation_date": "2025-11-01", "value": "95000.00", "unit": "INR crore", "frequency": "monthly", "source_id": "cash"},
            {"series_id": "CASH_DII_SELL", "observation_date": "2025-11-01", "value": "88000.00", "unit": "INR crore", "frequency": "monthly", "source_id": "cash"},
            {"series_id": "CASH_DII_NET", "observation_date": "2025-11-01", "value": "7000.00", "unit": "INR crore", "frequency": "monthly", "source_id": "cash"},
            {"series_id": "NIFTY_50_PE", "observation_date": "2025-11-28", "value": "22.4", "unit": "times", "frequency": "sampled trading dates", "source_id": "nse_2025-11-28"},
            {"series_id": "NIFTY_50_PB", "observation_date": "2025-11-28", "value": "3.55", "unit": "times", "frequency": "sampled trading dates", "source_id": "nse_2025-11-28"},
            {"series_id": "NIFTY_50_DIV_YIELD", "observation_date": "2025-11-28", "value": "1.28", "unit": "percent", "frequency": "sampled trading dates", "source_id": "nse_2025-11-28"},
            {"series_id": "wb_NY.GDP.MKTP.KD.ZG", "observation_date": "2020-12-31", "value": "-5.7777", "unit": "percent", "frequency": "annual", "source_id": "wb_NY.GDP.MKTP.KD.ZG"},
            {"series_id": "wb_BN.CAB.XOKA.GD.ZS", "observation_date": "2021-12-31", "value": "0.0", "unit": "percent", "frequency": "annual", "source_id": "wb_BN.CAB.XOKA.GD.ZS"},
        ]

    obs_buf = io.StringIO()
    cols = ["series_id", "observation_date", "value", "unit", "frequency", "source_id"]
    w = csv.DictWriter(obs_buf, fieldnames=cols, lineterminator="\n")
    w.writeheader()
    w.writerows(obs_rows)
    obs_bytes = obs_buf.getvalue().encode("utf-8")
    obs_sha = override_sha or hashlib.sha256(obs_bytes).hexdigest()

    cov_map: dict[str, dict] = {}
    for r in obs_rows:
        try:
            float_v = float(r["value"])
        except ValueError:
            continue
        if not (abs(float_v) < 1e308):
            continue
        cur = cov_map.get(r["series_id"])
        if cur is None:
            cov_map[r["series_id"]] = {"series_id": r["series_id"], "start": r["observation_date"], "end": r["observation_date"], "rows": 1}
        else:
            cur["start"] = min(cur["start"], r["observation_date"])
            cur["end"] = max(cur["end"], r["observation_date"])
            cur["rows"] += 1
    if tamper_cov_rows:
        for sid, cnt in tamper_cov_rows.items():
            if sid in cov_map:
                cov_map[sid]["rows"] = cnt

    cov_buf = io.StringIO()
    cw = csv.DictWriter(cov_buf, fieldnames=["series_id", "start", "end", "rows"], lineterminator="\n")
    cw.writeheader()
    for sid in sorted(cov_map):
        cw.writerow(cov_map[sid])
    cov_bytes = cov_buf.getvalue().encode("utf-8")

    sources = {
        "bis": {"url": "https://data.bis.org/static/bulk/WS_CBPOL_csv_col.zip", "raw_sha256": "aaa111"},
        "INDIRLTLT01STM": {"url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=INDIRLTLT01STM", "raw_sha256": "bbb222"},
        "IRSTCI01INM156N": {"url": "https://fred.stlouisfed.org/graph/fredgraph.csv?id=IRSTCI01INM156N", "raw_sha256": "ccc333"},
        "cash": {"url": "https://www.moneycontrol.com/stocks/marketstats/fii_dii_activity/", "raw_sha256": "ddd444"},
        "nse_2025-11-28": {"url": "https://archives.nseindia.com/content/indices/ind_close_all_28112025.csv", "raw_sha256": "eee555"},
        "wb_NY.GDP.MKTP.KD.ZG": {"url": "https://api.worldbank.org/v2/country/IND/indicator/NY.GDP.MKTP.KD.ZG", "raw_sha256": "fff666"},
        "wb_BN.CAB.XOKA.GD.ZS": {"url": "https://api.worldbank.org/v2/country/IND/indicator/BN.CAB.XOKA.GD.ZS", "raw_sha256": "ggg777"},
    }
    if drop_source_key:
        sources.pop(drop_source_key, None)

    manifest = {
        "snapshot_date": "2026-12-10",
        "usage": "REFERENCE_ONLY: provider revisions and historically known publication times unverified.",
        "observations_sha256": obs_sha,
        "sources": sources,
    }
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
        zf.writestr("observations.csv", obs_bytes)
        zf.writestr("coverage.csv", cov_bytes)
        zf.writestr("README.txt", b"QuantDesk India Reference")
    return zbuf.getvalue()


class P1ReferenceBundleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_validation_rejections_checksum_duplicates_sources_and_coverage(self):
        # 1. Tampered SHA-256 rejected
        bad_sha_zip = _build_mini_bundle_zip(override_sha="0" * 64)
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            validate_and_parse_bundle(bad_sha_zip)

        # 2. Duplicate (series_id, observation_date) rejected
        dup_rows = [
            {"series_id": "BIS_IN_POLICY_RATE", "observation_date": "2025-12-05", "value": "5.25", "unit": "percent", "frequency": "daily", "source_id": "bis"},
            {"series_id": "BIS_IN_POLICY_RATE", "observation_date": "2025-12-05", "value": "5.50", "unit": "percent", "frequency": "daily", "source_id": "bis"},
        ]
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            validate_and_parse_bundle(_build_mini_bundle_zip(obs_rows=dup_rows))

        # 3. Missing source_id in manifest rejected
        with self.assertRaisesRegex(ValueError, "Unresolved source_id"):
            validate_and_parse_bundle(_build_mini_bundle_zip(drop_source_key="bis"))

        # 4. coverage.csv mismatch rejected
        with self.assertRaisesRegex(ValueError, "coverage.csv mismatch"):
            validate_and_parse_bundle(_build_mini_bundle_zip(tamper_cov_rows={"BIS_IN_POLICY_RATE": 99}))

    def test_import_retains_negative_zeros_separates_reference_only_and_idempotent_retry(self):
        raw_zip = _build_mini_bundle_zip()
        client = TestClient(app)

        # Import via API multipart upload
        resp = client.post(
            "/api/market/import-reference-bundle",
            files={"file": ("QuantDesk_India_Historical_Reference.zip", raw_zip, "application/zip")},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        out = resp.json()
        self.assertEqual(out["status"], "imported")
        self.assertTrue(out["coverage_match"])
        self.assertEqual(out["valid_rows"], 15)
        self.assertEqual(out["cash_months_imported"], 2)  # FII + DII 2025-11-01
        self.assertEqual(out["index_valuation_rows_imported"], 1)  # NIFTY 50 @ 2025-11-28

        # Retrying identical ZIP is an exact idempotent no-op
        resp2 = client.post(
            "/api/market/import-reference-bundle",
            files={"file": ("QuantDesk_India_Historical_Reference.zip", raw_zip, "application/zip")},
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["status"], "already_imported")

        # Verify DB state: genuine negative/zero WB values retained, BIS regime notes present, S18 daily cap STILL NEEDS DATA!
        with connect(data.ROOT) as db:
            gdp_v = db.execute("SELECT value, quality_disposition, available_at FROM macro_observations WHERE series_id='wb_NY.GDP.MKTP.KD.ZG'").fetchone()
            cab_v = db.execute("SELECT value FROM macro_observations WHERE series_id='wb_BN.CAB.XOKA.GD.ZS'").fetchone()
            bis_note = db.execute("SELECT regime_notes FROM macro_observations WHERE series_id='BIS_IN_POLICY_RATE'").fetchone()
            cash_m = db.execute("SELECT frequency, quality_disposition, available_at FROM fii_dii_cash_flows WHERE investor_category='FII'").fetchone()
            cap_fii = db.execute("SELECT status FROM dataset_capabilities WHERE dataset_key='fii_dii'").fetchone()

        self.assertAlmostEqual(float(gdp_v[0]), -5.7777, places=4)
        self.assertEqual(gdp_v[1], "REFERENCE_ONLY")
        self.assertIsNone(gdp_v[2])
        self.assertEqual(float(cab_v[0]), 0.0)
        self.assertIn("Bank Rate", str(bis_note[0]))
        self.assertEqual(cash_m[0], "monthly")
        self.assertEqual(cash_m[1], "REFERENCE_ONLY")
        self.assertIsNone(cash_m[2])
        self.assertEqual(cap_fii[0], "NEEDS DATA")

        # Inventory & Samples API checks (F8!)
        inv = client.get("/api/market/data-inventory").json()
        sids = {r["series_id"] for r in inv["series"]}
        self.assertIn("BIS_IN_POLICY_RATE", sids)
        self.assertIn("INDIRLTLT01STM", sids)
        self.assertIn("NIFTY_50_VALUATIONS", sids)
        self.assertIn("FII_DII_CASH_MONTHLY_MONEYCONTROL_SECONDARY", sids)
        # Ensure one source succeeding did NOT mark NSE official daily cash green!
        src_map = {s["source_key"]: s for s in inv["sources"]}
        self.assertEqual(src_map["bis_policy_rate"]["status"], "REFERENCE_ONLY")
        self.assertEqual(src_map["nse_cash_activity"]["status"], "NEEDS DATA")

        # Year & series samples inspection
        bis_samp = client.get("/api/market/series-samples", params={"series_id": "BIS_IN_POLICY_RATE", "year": 2025}).json()
        self.assertEqual(bis_samp["count"], 1)
        self.assertEqual(bis_samp["samples"][0]["value"], 5.25)

        pe_samp = client.get("/api/market/series-samples", params={"series_id": "NIFTY_50_VALUATIONS"}).json()
        self.assertEqual(pe_samp["count"], 1)
        self.assertEqual(pe_samp["samples"][0]["pe_times"], 22.4)

    def test_incremental_fetch_empty_200_and_partial_preservation(self):
        # Seed initial valid row via bundle import first
        import_reference_bundle(_build_mini_bundle_zip(), root=data.ROOT)

        class _FakeResp:
            def __init__(self, code: int, content: bytes, ctype: str = "text/csv"):
                self.status_code = code
                self.content = content
                self.text = content.decode("utf-8", errors="replace")
                self.headers = {"content-type": ctype}

        call_i = 0

        def _fake_get(url, *args, **kwargs):
            nonlocal call_i
            call_i += 1
            if "INDIRLTLT01STM" in url:
                # Simulate HTTP 200 with empty body -> must treat as missing/failure without wiping working rows!
                return _FakeResp(200, b"   \n")
            return _FakeResp(200, b"observation_date,IRSTCI01INM156N\n2026-01-01,6.10\n2026-02-01,.\n")

        with patch("httpx.Client.get", side_effect=lambda *a, **kw: _fake_get(a[-1] if a else kw.get("url", ""), *a, **kw)):
            # Need patch on instance method get(self, url) -> args = (self, url)
            pass

        with patch("httpx.Client") as mock_cli:
            inst = mock_cli.return_value.__enter__.return_value
            inst.get.side_effect = _fake_get
            res = fetch_incremental_fred_india_macro(root=data.ROOT)

        self.assertEqual(res["status"], "partial")
        self.assertEqual(res["succeeded"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["series"]["INDIRLTLT01STM"]["status"], "failed")
        self.assertEqual(res["series"]["IRSTCI01INM156N"]["status"], "ok")
        self.assertEqual(res["series"]["IRSTCI01INM156N"]["valid"], 1)
        self.assertEqual(res["series"]["IRSTCI01INM156N"]["rejected"], 1)

        # Verify original staged INDIRLTLT01STM observation is STILL preserved!
        s_old = get_series_samples("INDIRLTLT01STM", root=data.ROOT)
        self.assertEqual(s_old["count"], 1)
        self.assertEqual(s_old["samples"][0]["value"], 6.72)
