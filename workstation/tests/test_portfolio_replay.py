import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from workstation import portfolio_replay as p


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        replace = patch.object(p.data, "ROOT", self.root)
        replace.start()
        self.addCleanup(replace.stop)
        self.days = (
            pd.date_range("2020-01-01", periods=12).strftime("%Y-%m-%d").tolist()
        )
        self.close = pd.DataFrame(
            {"A": [5, 5.1, 5, 5.2, 5.1, 5.2, 5.3, 5.3, 5.5, 5.4, 5.6, 5.6]},
            index=self.days,
        )
        self.close["B"] = self.close.A * 1000
        self.close.index.name = "day"
        self.close.columns.name = "symbol"
        self.bars = self.close.stack().rename("close").to_frame()
        self.bars["open"] = self.bars.close.shift(2)
        self.bars["volume"] = 100000000
        self.members = {day: {"A", "B"} for day in self.days}
        self.fee = p.d.AssumedDelivery(5)
        self.inputs = (
            self.days,
            6,
            self.close,
            self.bars,
            self.members,
            pd.DataFrame(),
            self.fee,
            "version",
        )
        self.config = {"lookback": 6, "positions": 2, "horizon": 2, "capital": 1000000}
        self.s = p.initial(1000000)
        self.key = "positive breadth|risk-adjusted trend|residual reversal|low risk"
        self.s["history"][self.key] = [0.05] * 30

    def step(self, i):
        return p.session(self.s, i, self.inputs, self.config)

    def test_capital_and_cash_reconcile(self):
        a, _ = self.step(6)
        self.assertEqual(a["reason"], "enter")
        one, two = sorted(self.s["pending"], key=lambda o: o["price"])
        self.assertGreaterEqual(one["qty"], two["qty"] * 999)
        self.assertLessEqual(one["qty"] * one["price"], one["budget"])
        self.assertEqual(self.s["cash"], 1000000)
        b, _ = self.step(7)
        self.assertGreaterEqual(b["cash"], 0)
        self.assertEqual(b["positions"], 2)
        c, trades = self.step(8)
        self.assertEqual(len(trades), 2)
        self.assertAlmostEqual(c["cash"], 1000000 + sum(t["net"] for t in trades))
        self.assertAlmostEqual(c["cash"], c["nav"])
        self.assertAlmostEqual(
            self.s["costs"], sum(t["buy_cost"] + t["sell_cost"] for t in trades)
        )
        self.assertEqual(c["samples"], 30)
        self.assertIsNotNone(self.s["lag"])
        self.step(9)
        self.step(10)
        self.assertEqual(len(self.s["history"][self.key]), 31)

    def test_cash_gate(self):
        self.s["history"] = {}
        self.assertEqual(self.step(6)[0]["reason"], "warming up")
        orders = self.s["shadow"]
        for regime, hist, why in [
            ("positive breadth", [0.0001] * 30, "edge below costs"),
            ("negative breadth", [0.1] * 30, "weak breadth"),
            ("positive breadth", [0.2, -0.18] * 15, "edge below costs"),
        ]:
            self.assertEqual(p.gate(orders, regime, hist, self.fee, 2)[0], why)
        self.assertEqual(self.s["pending"], [])

    def test_gap_missing_exit_no_double_spend(self):
        self.step(6)
        self.bars.loc[(self.days[7], "A"), "open"] = 8
        self.step(7)
        self.assertEqual(self.s["missed"], 1)
        self.bars.loc[(self.days[8], "B"), "volume"] = 0
        row, closed = self.step(8)
        self.assertEqual(row["stale"], 1)
        self.assertEqual(row["reason"], "unresolved exit")
        self.assertEqual(closed, [])
        self.assertEqual(self.s["pending"], [])
        self.assertEqual(len(self.step(9)[1]), 1)

    def test_future_releases(self):
        f = self.root / "dates.csv"
        f.write_text(
            "symbol,available_at,source,sector,fundamental,macro\nA,2020-01-07T16:01:00+05:30,test,IT,2,1\nB,2020-01-07T16:01:00+05:30,test,Bank,3,1\n"
        )
        frame = p.dated_features(pd.DataFrame(), self.bars, self.days[-1], f)
        self.inputs = (*self.inputs[:5], frame, *self.inputs[6:])
        self.assertNotIn("Fundamental factors", self.step(6)[0]["factors"])
        self.step(7)
        self.assertIn("Fundamental factors", self.step(8)[0]["factors"])
        cfg = p.d.Scan(dataset="x", combinations="weighted")
        self.assertEqual(
            p.coverage(pd.DataFrame(), cfg)[
                "source_variants_blocked_by_missing_inputs"
            ],
            284,
        )

    def test_atomic_resume(self):
        with closing(p.open_store()) as db:
            with db:
                db.execute(
                    "insert into portfolios values(?,?,?,?,?,?,?)",
                    [
                        "x",
                        "source",
                        json.dumps(self.config),
                        "version",
                        0,
                        6,
                        p.encode(self.s),
                    ],
                )
            original = p.session

            def stop(s, i, *args):
                if i == 8:
                    raise KeyboardInterrupt
                return original(s, i, *args)

            with patch.object(p, "session", stop), self.assertRaises(KeyboardInterrupt):
                p.advance(db, "x", self.inputs, self.config)
            self.assertEqual(p.report("x")["done"], 2)
            with self.assertRaises(ValueError):
                p.advance(db, "x", (*self.inputs[:-1], "changed"), self.config)
            p.advance(db, "x", self.inputs, self.config)
            p.advance(db, "x", self.inputs, self.config)
            result = p.report("x")
            self.assertEqual(len(result["daily"]), 6)
            for i in range(6, 12):
                self.step(i)
            self.assertAlmostEqual(result["nav"], self.s["nav"])
            self.assertEqual(result["closed"], len(result["trades"]))

    def test_flat_fees_cannot_hide_in_large_basket(self):
        self.step(6)
        orders = self.s["pending"]
        min(orders, key=lambda o: o["price"])["qty"] = 1
        self.assertEqual(
            p.gate(orders, "positive breadth", [0.05] * 30, self.fee, 2)[0],
            "edge below costs",
        )

    def test_invalid_volume_never_fills(self):
        self.step(6)
        self.bars.loc[(self.days[7], "A"), "volume"] = 0
        self.assertEqual(self.step(7)[0]["positions"], 1)
        self.assertEqual(self.s["missed"], 1)

    def test_after_close_macro_waits(self):
        days = pd.date_range("2020-01-01", periods=22).strftime("%Y-%m-%d").tolist()
        rows = pd.DataFrame({"observation_date": days[:21], "value": range(1, 22)})
        for key in ("available_at", "first_seen_at", "published_at"):
            rows[key] = [day + "T16:01:00+05:30" for day in days[:21]]
        with patch.object(p.data, "database") as db:
            db.return_value.__enter__.return_value.execute.return_value.df.return_value = rows
            self.assertEqual(p.scheduled_macro(days), {days[-1]: 1})
