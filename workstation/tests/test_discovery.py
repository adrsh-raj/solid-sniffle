"""Small isolated protocol fixtures. Never read user prices or fit models."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd

from workstation import data
from workstation import discovery as d
from workstation.data_layer.filing_reader import digest_pages
from workstation.data_layer.intelligence import overview
from workstation.data_layer.quant_tools import analyst, fiscal
from workstation.engine.delivery import DatedDelivery, coverage, schedules


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = patch.object(data, "ROOT", Path(self.tmp.name))
        root.start()
        self.addCleanup(root.stop)

    def test_fiscal(self):
        history = {
            p: {"net_profit": 2, "revenue": 12, "eps": 1}
            for p in ("Jun 2016", "Sep 2016", "Dec 2016", "Mar 2017", "Jun 2017")
        }
        rows = fiscal(
            history, 2019, {"Mar 2019": {"net_profit": 12, "eps": 3, "revenue": 49}}
        )
        self.assertEqual(rows[0]["revenue"], 48)
        self.assertIsNone(rows[0]["eps"])
        self.assertIsNone(rows[1]["profit"])
        self.assertEqual(rows[2]["eps"], 3)
        self.assertNotIn("profit_growth_pct", rows[2])

    def test_tools_plan_inspect_and_reject_unknown(self):
        x = pd.Series([1.0, 2.0, 3.0], index=pd.date_range("2020-01-01", periods=3))
        with patch(
            "workstation.data_layer.quant_tools.explain_evidence",
            side_effect=[
                '{"tool":"risk"}',
                '{"tool":"regression"}',
                '{"tool":"shell"}',
                httpx.ConnectError("offline"),
            ],
        ) as call:
            results, trace, notes = analyst(
                "compare", {"x": x, "y": 2 * x}, {}, {}, set()
            )
        self.assertEqual(len(trace), 2)
        self.assertIn("drawdown_pct", call.call_args_list[1].args[1])
        self.assertEqual(results["regression"][0]["slope"], 2)
        self.assertIn("status", notes)

    def test_source_and_number_guard(self):
        source = {
            "source_verified": True,
            "url": "https://www.nseindia.com/doc",
            "title": "Filing",
            "passage_excerpt": "sales were 18 crore",
        }
        with patch(
            "workstation.data_layer.intelligence.explain_evidence",
            return_value='[{"claim":"18 crore","sources":[1]},{"claim":"888 crore","sources":[1]},{"claim":"18","sources":[3]}]',
        ) as call:
            res = overview(
                {
                    "query": "sales",
                    "items": [
                        source,
                        source,
                        {"source_verified": False, "passage_excerpt": "SECRET"},
                    ],
                }
            )
        self.assertEqual(len(res["sources"]), 1)
        self.assertEqual(len(res["overview"]), 1)
        self.assertNotIn("SECRET", call.call_args.args[1])

    def test_filing_full_coverage_offline(self):
        with patch(
            "workstation.data_layer.filing_reader.explain_evidence",
            side_effect=httpx.ConnectError("offline"),
        ):
            result = digest_pages(
                "https://nsearchives.nseindia.in/f.pdf",
                ["readable"] * 12 + ["", "final page"],
            )
        self.assertTrue(result["sections"][-1]["url"].endswith("#page=14"))
        self.assertIn("[13]", result["coverage"])
        self.assertFalse(result["sections"][-1]["generated"])

    def test_rate_boundaries_and_tax_base(self):
        rows = schedules()
        with self.assertRaises(ValueError):
            coverage(["2017-01-01"], rows)
        with self.assertRaises(ValueError):
            coverage(["2026-12-09"], rows + rows)
        model = DatedDelivery(["2026-12-09"])
        sell = model.estimate_cost(
            side="SELL", quantity=100, price=1000, trade_date="2026-12-09"
        )
        self.assertEqual(sell["breakdown"]["gst"], 7.75)
        self.assertEqual(sell["breakdown"]["exchange"], 3.07)
        self.assertEqual(sell["breakdown"]["dp"], 20)
        self.assertAlmostEqual(sell["total_cost"], 150.92)
        with self.assertRaises(ValueError):
            model.estimate_cost(
                side="BUY", quantity=1, price=10, trade_date="2020-01-01"
            )

    def test_probability_is_not_return(self):
        self.assertIsNone(d.forecast([1] * 29)[1])
        self.assertEqual(d.forecast([1.0] * 20 + [-5.0] * 10), (-1.0, 2 / 3, 30))

    def test_snapshot_rejects_synthetic(self):
        with data.database() as db:
            db.execute(
                "INSERT INTO datasets VALUES (?,?)",
                ["a", json.dumps({"synthetic": True})],
            )
        with self.assertRaisesRegex(ValueError, "historical"):
            d.inputs(d.Scan(dataset="a"))

    def test_api_paused_resume_ledger(self):
        from fastapi.testclient import TestClient

        from workstation.api import app

        dates = pd.bdate_range(end="2026-12-11", periods=23)
        days = dates.strftime("%Y-%m-%d").tolist()
        frame = pd.DataFrame(
            {
                "day": days,
                "symbol": "TEST",
                "open": 100.0,
                "close": range(80, 103),
                "volume": 1000,
            }
        )
        price = frame.pivot(index="day", columns="symbol", values="close")
        fixture = (
            days,
            20,
            price,
            frame.set_index(["day", "symbol"]),
            {k: {"TEST"} for k in days},
            pd.DataFrame(),
            DatedDelivery(days[20:]),
            "revision",
        )
        client = TestClient(app)
        path = "/api/discovery/runs"
        with (
            patch.object(d, "inputs", return_value=fixture),
            patch.object(d, "launch", side_effect=lambda rid: {"id": rid}),
        ):
            rid = client.post(
                path,
                json={
                    "dataset": "fixture",
                    "universe": "Snapshot",
                    "engines": ["Momentum"],
                    "horizon": 2,
                },
            ).json()["id"]
            route = path + "/" + rid
            with d.ledger() as db:
                db.execute("UPDATE scans SET state='running'")
            client.post(route + "/pause")
            d.worker(rid)
            self.assertEqual(d.status(rid)["done"], 0)
            with d.ledger() as db:
                db.execute("UPDATE scans SET state='running'")
            d.worker(rid)
            info = client.get(route).json()
            self.assertEqual(info["state"], "complete", info)
            last, middle, first = info["signals"]
            self.assertIsNone(last["entry"])
            self.assertIsNone(middle["actual"])
            self.assertEqual(first["entry_day"], days[-2])
            self.assertEqual(first["exit_day"], days[-1])
            self.assertIsNone(first["probability"])
            self.assertLess(first["actual"], 2)
            self.assertEqual(
                client.post(route + "/paper/" + str(first["id"])).status_code, 200
            )
            self.assertEqual(len(d.status(rid)["paper"]), 1)
            with self.assertRaises(ValueError):
                d.track(rid, 999)

    def test_late_features_excluded(self):
        price = pd.DataFrame({"T": range(1, 22)})
        features = pd.DataFrame(
            {
                "symbol": ["T", "T"],
                "known": pd.to_datetime(["2026-12-08", "2026-12-12"], utc=True),
                "sector": ["A", "B"],
                "macro": [1, 3],
                "fundamental": [3, 5],
            }
        )
        out, _, sector, _ = d.scores(price, {"T"}, features, "2026-12-09", [])
        self.assertEqual(sector["T"], "A")
        self.assertEqual(out["Fundamental factors"]["T"], 3)
        self.assertNotIn("ML ranking", out)

    def test_paper_snapshot_adapter_and_holdout(self):
        stamps = pd.bdate_range(end="2026-11-20", periods=32, tz="Asia/Kolkata")
        frame = pd.DataFrame(
            {
                "timestamp": stamps,
                "available_at": stamps + pd.Timedelta(hours=16),
                "symbol": "FIXTURE",
                "open": 100,
                "high": 101,
                "low": 99,
                "close": 100,
                "volume": 100,
            }
        )
        # Isolated adapter contract only. No real scan, pricing or fit.
        snap = data.snapshot(
            frame, {k: k for k in frame}, "fixture", "raw", synthetic=True
        )
        with self.assertRaises(ValueError):
            d.inputs(
                d.Scan(dataset=snap["id"], mode="signals_only", universe="Snapshot")
            )
        from workstation.validation.holdout import slice_excluding_holdout

        dev, status = slice_excluding_holdout(snap["id"], frame, root=data.ROOT)
        self.assertTrue(status["locked"])
        self.assertLess(dev.timestamp.max(), pd.Timestamp(status["cutoff_date"]))

    def test_multi_source_route(self):
        from fastapi.testclient import TestClient

        from workstation.api import app

        def fetch(url, method="GET", **kw):
            if method == "POST":
                host = (
                    "nsearchives.nseindia.in"
                    if "filetype" in kw["json_body"]["query"]
                    else "publisher.example"
                )
                return {
                    "status_code": 200,
                    "content": json.dumps(
                        {
                            "results": [
                                {
                                    "title": "Results",
                                    "url": "https://" + host + "/report",
                                    "content": "INVENTED SNIPPET",
                                }
                            ]
                        }
                    ).encode(),
                }
            return {
                "status_code": 200,
                "url": url,
                "content_type": "text/html",
                "content": b"<p>Revenue for this period was 19 crore in audited results.</p>"
                + url.encode(),
            }

        with (
            patch.dict("os.environ", {"TAVILY_API_KEY": "fixture"}),
            patch(
                "workstation.data_layer.web_evidence._default_fetch_url",
                side_effect=fetch,
            ),
            patch(
                "workstation.data_layer.web_evidence._is_safe_public_url",
                return_value=(True, None),
            ),
            patch(
                "workstation.data_layer.intelligence.explain_evidence",
                return_value='[{"claim":"Revenue was 19 crore","sources":[1]}]',
            ) as explain,
        ):
            result = TestClient(app).post(
                "/api/market/research/find-evidence", json={"query": "Issuer revenue"}
            )
        self.assertEqual(result.status_code, 200, result.text)
        report = result.json()
        self.assertEqual(report["sources"][0]["domain"], "nsearchives.nseindia.in")
        self.assertEqual(len(report["sources"]), 2)
        self.assertEqual(report["overview"][0]["sources"], [1])
        self.assertNotIn("INVENTED SNIPPET", explain.call_args.args[1])

    def test_research_endpoint_offline(self):
        from fastapi.testclient import TestClient

        from workstation.api import app

        q = "workstation.data_layer.quant_tools."
        with (
            patch(q + "explain_evidence", side_effect=httpx.ConnectError("offline")),
            patch(
                q + "load_series_observations",
                return_value={
                    "observations": [
                        {"date": f"2026-01-0{i}", "return_pct": i, "source": "fixture"}
                        for i in range(1, 5)
                    ]
                },
            ),
        ):
            res = TestClient(app).post(
                "/api/discovery/research",
                json={"question": "risk", "catalog": ["GOLD_COMEX_USD"]},
            )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(len(res.json()["chart"]["GOLD_COMEX_USD"]), 4)

    def test_actual_pdf_parser_with_offline_model(self):
        from io import BytesIO

        from reportlab.pdfgen.canvas import Canvas

        from workstation.data_layer.filing_reader import filing_summary

        buf = BytesIO()
        doc = Canvas(buf)
        for n in range(14):
            doc.drawString(50, 700, f"Section {n + 1} of this document")
            doc.showPage()
        doc.save()
        with (
            patch("httpx.stream") as stream,
            patch(
                "workstation.data_layer.filing_reader.explain_evidence",
                side_effect=httpx.ConnectError("offline"),
            ),
        ):
            stream.return_value.__enter__.return_value.iter_bytes.return_value = [
                buf.getvalue()
            ]
            report = filing_summary("https://nsearchives.nseindia.in/test.pdf")
        self.assertEqual(len(report["sections"]), 14)
        self.assertIn("Section 14", report["sections"][-1]["text"])

    def test_feature_upload_validation_and_immutable_revision(self):
        from fastapi.testclient import TestClient

        from workstation.api import app

        with data.database() as db:
            db.execute("INSERT INTO datasets VALUES (?,?)", ["fixture", "{}"])
        client = TestClient(app)
        csv = b"symbol,available_at,source,sector,fundamental,macro\nTEST,2025-05-05T11:30:00+05:30,fixture,Test,2,3\n"

        def send(content):
            return client.post(
                "/api/discovery/features/fixture",
                files={"file": ("features.csv", content, "text/csv")},
            )

        self.assertEqual(send(b"missing\n").status_code, 422)
        self.assertEqual(send(csv).json()["rows"], 1)
        self.assertEqual(send(csv).status_code, 200)
        self.assertEqual(send(csv.replace(b"2,3", b"4,5")).status_code, 422)

    def test_manual_rate_cannot_self_verify(self):
        from fastapi.testclient import TestClient

        from workstation.api import app

        result = TestClient(app).post(
            "/api/cost-models/register",
            json={
                "schedule_id": "my-rate",
                "version": "v1",
                "classification": "delivery",
                "effective_from": "2016-01-01",
                "verification_status": "VERIFIED",
            },
        )
        self.assertEqual(result.status_code, 422)
        self.assertIn("Manual tariffs", result.text)

    def test_f1_rejects_uncovered_dates_before_signals(self):
        from workstation.engine.kernel import execute_single_symbol
        from workstation.strategies.ma import Parameters

        bars = pd.DataFrame({"timestamp": pd.date_range("2025-01-01", periods=3)})
        with (
            patch("workstation.engine.kernel.compute_signal_series") as signals,
            self.assertRaisesRegex(ValueError, "3 sessions"),
        ):
            execute_single_symbol(
                bars,
                Parameters(),
                10000,
                cost_model="india_delivery",
                cost_mode="VERIFIED_HISTORICAL",
            )
        signals.assert_not_called()
