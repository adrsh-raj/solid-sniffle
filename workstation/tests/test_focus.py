import csv
import tempfile
import unittest
from datetime import date
from pathlib import Path

import duckdb

from workstation.data_layer import focus


class FocusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = Path(temp.name) / "day.csv"

    def day(self, rows):
        with self.file.open("w") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["day", "symbol", "isin", "weight_pct", "available_at", "source"]
            )
            writer.writerows(rows)
        return focus.weights(self.file)

    def fixture(self):
        return [
            [
                "2020-01-02",
                f"T{i}",
                f"INE{i:09}",
                2,
                "2020-01-02T18:00:00+05:30",
                "test",
            ]
            for i in range(50)
        ]

    def test_one_day_only(self):
        batch = self.day(self.fixture())
        self.assertEqual({r[0] for r in batch}, {date(2020, 1, 2)})
        self.assertEqual(sum(r[3] for r in batch), 100)

    def test_reject_incomplete_or_conflicting_weights(self):
        a = self.fixture()
        for case in [a[:-1], a + [a[-1]], [], a[:49] + [a[0]]]:
            with self.assertRaises(ValueError):
                self.day(case)
        for i, v in [
            (3, 1),
            (3, "nan"),
            (3, "inf"),
            (2, "invalid"),
            (4, "2020-01-02T14:00:00+05:30"),
            (4, "2020-01-02T19:00:00"),
            (5, ""),
        ]:
            b = self.fixture()
            b[-1][i] = v
            with self.assertRaises(ValueError):
                self.day(b)

    def test_inclusive_entry_exclusive_exit(self):
        with duckdb.connect() as db:
            db.execute(
                """create table members as select i as symbol, date '2014-01-01' since_day,case when i=0 then date '2020-01-02' end until_day from range(50) t(i)"""
            )
            with self.assertRaises(ValueError):
                focus.check_members(db)
            db.execute("insert into members values (50,'2020-01-02',NULL)")
            focus.check_members(db)
            db.execute("update members set since_day='2020-01-01' where symbol=50")
            with self.assertRaises(ValueError):
                focus.check_members(db)

    def test_future_blocked(self):
        with self.assertRaises(ValueError):
            focus.snapshot(None, date.max, "nifty50")

    def test_unlisted_spinoff_is_not_a_tradeable_stock(self):
        self.assertEqual(
            focus.extra_lines(date(2023, 7, 20))[0]["state"], "PRE-LISTING"
        )
        self.assertEqual(focus.extra_lines(date(2023, 8, 21))[0]["state"], "LISTED")
        self.assertEqual(focus.extra_lines(date(2023, 9, 7)), [])
        self.assertEqual(focus.extra_lines(date(2026, 2, 23))[0]["entity"], "KWIL")
        self.assertEqual(focus.extra_lines(date(2026, 2, 24)), [])
