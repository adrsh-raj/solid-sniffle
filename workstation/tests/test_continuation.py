"""Offline evidence and paper-order protocol tests. No historical trial or training."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from workstation import data
from workstation import discovery as d
from workstation.data_layer.intelligence import compare_disclosures
from workstation.data_layer.reporting import (
    Selection,
    evidence_for,
    explain_selection,
    save_report,
)
from workstation.engine.delivery import coverage_windows
from workstation.opportunities import diagnostics, ranked, ticket_totals, variants


class Continuation(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        context = patch.object(data, "ROOT", self.root)
        context.start()
        self.addCleanup(context.stop)

    def test_reconciles_units_scope_and_conflicts(self):
        items = [
            {
                "authority": a,
                "passage_excerpt": f"Consolidated FY2025 revenue was ₹{v}.",
            }
            for a, v in [
                ("Exchange / public institution", "10 crore"),
                ("External publisher", "100 million"),
            ]
        ]
        self.assertFalse(compare_disclosures(items)[0]["conflict"])
        items[1]["passage_excerpt"] = "FY25 consolidated revenue was INR 11 crore."
        conflict = compare_disclosures(items)[0]
        self.assertTrue(conflict["conflict"])
        self.assertEqual(conflict["preferred"]["source"], 1)
        items[1]["passage_excerpt"] = "FY25 standalone revenue was INR 11 crore."
        self.assertFalse(compare_disclosures(items))
        items[1]["passage_excerpt"] = "Q3 FY25 consolidated revenue was INR 11 crore."
        self.assertFalse(compare_disclosures(items))

    def test_report_evidence_bound_to_immutable_point(self):
        report = {
            "coverage": {"T": {}, "U": {}},
            "flows": [],
            "chart": {"T": [["d", 3]]},
            "results": {
                "financials": {
                    "T": {
                        "fiscal": [
                            {"FY": "2021-22", "profit": 1},
                            {"FY": "2022-23", "profit": 3},
                        ]
                    }
                },
                "regression": [{"x": "T", "y": "U", "n": 10}],
            },
        }
        key = save_report(report, "q", self.root)["report_id"]
        sel = Selection(report_id=key, kind="annual", name="T", index=1)
        with patch(
            "workstation.data_layer.reporting.explain_evidence",
            return_value="Profit 999",
        ):
            res = explain_selection(sel, self.root)
        self.assertFalse(res["generated"])
        self.assertEqual(res["evidence"]["prior"]["profit"], 1)
        self.assertEqual(
            evidence_for(
                Selection(report_id=key, kind="relationship", name="U", other="T"),
                self.root,
            )["selected"]["n"],
            10,
        )
        with self.assertRaises(ValueError):
            evidence_for(
                Selection(report_id=key, kind="observation", name="T", index=3),
                self.root,
            )
        (self.root / "analysis_reports" / (key + ".json")).write_text("{}")
        with self.assertRaisesRegex(ValueError, "revision"):
            evidence_for(sel, self.root)

    def test_specifications_only(self):
        specs = list(variants(["A", "B"], "weighted"))
        self.assertEqual(
            [x[0] for x in specs], ["A", "B", "A + B", "2×A + B", "2×B + A"]
        )

    def test_diagnostics_and_ticket(self):
        with d.ledger() as db:
            db.execute(
                "INSERT INTO signals(id,run,symbol,engine,sector,rank,probability,expected) VALUES(1,'test','T','A','X',1,.8,3)"
            )
            db.execute("INSERT INTO outcomes(signal,actual,error) VALUES(1,1,-2)")
            values = diagnostics(db, "test")
            self.assertAlmostEqual(values["calibration"][0]["brier"], 0.04)
            self.assertEqual(values["bins"][0]["bucket"], 8)
            self.assertEqual(values["sectors"][0]["net_pct"], 1)
        self.assertEqual(
            ticket_totals({"entry": 10, "exit": 14, "buy_cost": 2, "sell_cost": 3}, 2)[
                "pnl_inr"
            ],
            3,
        )
        self.assertEqual(ticket_totals({"entry": None}, 2)["state"], "awaiting entry")

    def test_ranking_no_double_count(self):
        rows = [
            {"symbol": "T", "engine": k, "rank": 1, "expected": e, "probability": p}
            for k, e, p in [("a", 3, 0.6), ("b", 2, 0.7), ("c", None, None)]
        ]
        picks = ranked(rows)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0]["votes"], 3)
        self.assertEqual(picks[0]["expected"], 2)

    def test_tariff_windows(self):
        from datetime import date

        windows = coverage_windows(date(2016, 1, 1), date(2026, 12, 13))
        self.assertEqual(
            [r["status"] for r in windows],
            ["incomplete"] * 3 + ["verified", "incomplete"],
        )
        self.assertEqual(windows[1]["exchange_bps"], 0.297)

    def test_forward_ticket_idempotency_and_stale_guard(self):
        pick = {
            "symbol": "T",
            "day": "2026-12-09",
            "calendar": "test",
            "entry_day": "2026-12-10",
            "exit_day": "2026-12-11",
            "rank": 1,
            "expected": None,
            "probability": None,
        }
        cfg = d.Scan(dataset="a", horizon=2)
        with d.ledger() as db:
            db.execute(
                "INSERT INTO scans(id,config,state) VALUES('r',?,'complete')",
                [cfg.model_dump_json()],
            )
            db.execute(
                "INSERT INTO forward_picks VALUES('p','r','2026-12-09',?)",
                [json.dumps(pick)],
            )
        with (
            patch("workstation.data_layer.calendar.get_calendar", return_value={}),
            patch.object(
                d,
                "session_window",
                return_value=("2026-12-09", "2026-12-10", "2026-12-11"),
            ) as dates,
        ):
            d.paper_order("r", "p")
            d.paper_order("r", "p")
            with d.ledger() as db:
                self.assertEqual(len(d.forward_book(db, "r")), 1)
            dates.return_value = ("2026-12-10", "2026-12-11", "2026-12-14")
            with self.assertRaisesRegex(ValueError, "Stale"):
                d.paper_order("r", "p")

    def test_session_boundary(self):
        calendar = {
            "verification_status": "VERIFIED",
            "exchange": "NSE",
            "coverage_start": "2026-01-01",
            "coverage_end": "2026-12-31",
            "sessions": ["2026-12-09", "2026-12-10", "2026-12-11"],
        }
        with self.assertRaises(ValueError):
            d.session_window(calendar, pd.Timestamp("2026-12-09 14:00"), 2)
        self.assertEqual(
            d.session_window(calendar, pd.Timestamp("2026-12-09 16:00"), 2)[2],
            "2026-12-11",
        )

    def test_future_signal_cannot_be_scored(self):
        with d.ledger() as db:
            db.execute(
                "INSERT INTO signals(id,run,symbol,engine,probability,expected) VALUES(1,'r','T','a',0.6,2)"
            )
            self.assertEqual(diagnostics(db, "r")["calibration"], [])

    def test_reconcile_observed_bars_without_inventing_net(self):
        cfg = d.Scan(dataset="past", horizon=1)
        pick = {
            "symbol": "T",
            "day": "2025-01-02",
            "entry_day": "2025-01-03",
            "exit_day": "2025-01-03",
            "rank": 1,
            "expected": None,
            "probability": None,
        }
        with d.ledger() as db:
            db.execute(
                "INSERT INTO scans(id,config,state) VALUES('r',?,'complete')",
                [cfg.model_dump_json()],
            )
            db.execute(
                "INSERT INTO forward_picks VALUES('p','r','2025-01-02',?)",
                [json.dumps(pick)],
            )
            db.execute(
                "INSERT INTO paper_orders(pick,submitted) VALUES('p','2025-01-02T16:30:00+05:30')"
            )
        with data.database() as conn:
            conn.execute("INSERT INTO datasets VALUES ('isolated','{}')")
        fixture = pd.DataFrame(
            [
                {
                    "timestamp": "2025-01-03",
                    "symbol": "T",
                    "open": 10,
                    "close": 12,
                    "volume": 100,
                    "available_at": "2025-01-03T16:00:00+05:30",
                }
            ]
        )
        with (
            patch.object(d, "require_forward_data"),
            patch.object(data, "load_bars_as_of", return_value=fixture),
        ):
            req = d.ForwardInput(dataset="isolated")
            self.assertEqual(d.reconcile("r", req)["observations"], 2)
            with self.assertRaisesRegex(ValueError, "outstanding"):
                d.reconcile("r", req)
        with d.ledger() as db:
            row = d.forward_book(db, "r")[0]
            self.assertIn("net blocked", row["state"])
            self.assertNotIn("actual", row)
            self.assertEqual(row["sale"]["price"], 12)

    def test_rejects_synthetic_forward_and_nonclosing_stamp(self):
        with self.assertRaises(ValueError):
            d.require_forward_data({"kind": "historical", "synthetic": True}, "s")
        with self.assertRaises(ValueError):
            d.session_window(
                {"verification_status": "UNVERIFIED"}, pd.Timestamp("2026-12-09"), 1
            )
