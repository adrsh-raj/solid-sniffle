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

    def test_anchor_binary_and_percent_are_distinct(self):
        from workstation.data_layer.focus_extra import anchors

        directory = self.file.parent
        header = "DATE," + ",".join(f"S{i}" for i in range(50)) + "\n2020-01-31,"
        binary = header + ",".join(["1"] * 50)
        (directory / "binary.csv").write_text(binary)
        self.assertTrue(anchors(directory).anchor_pct.isna().all())
        weights = directory / "weights.csv"
        weights.write_text(binary)
        with self.assertRaises(ValueError):
            anchors(directory)
        weights.write_text(header + ",".join(["2"] * 50))
        self.assertEqual(anchors(directory).anchor_pct.sum(), 100)
        weights.write_text(weights.read_text().replace("S2,", "ALT,"))
        with self.assertRaises(ValueError):
            anchors(directory)

    def test_centered_oni_uses_last_month(self):
        from workstation.data_layer.focus_extra import climate

        path = self.file.parent / "oni.txt"
        path.write_text(" 1950 2026\n2023 " + "-99.9 " * 11 + "-0.75\n-99.90\n")
        self.assertEqual(
            list(climate(path)),
            [("ONI", date(2024, 1, 31), -0.75, "C", "oni.txt", None)],
        )

    def test_drift_uses_all_fifty_and_blocks_events(self):
        from workstation.data_layer.focus_extra import drift

        with duckdb.connect() as db:
            db.execute("""create table idx as select date '2020-02-03'+i::int as day from range(3) t(i);
            create table panel as select day,i::varchar symbol,if(i=1 and day='2020-02-05',2,1) closing,i::varchar iid,'vendor' origin,0 ex_events from idx cross join range(50) t(i)""")
            rows = [
                {"anchor_day": date(2020, 2, 3), "symbol": str(i), "anchor_pct": 2}
                for i in range(50)
            ]
            drift(db, rows, date(2020, 2, 5), focus.extra_lines)
            self.assertAlmostEqual(sum(r.pop("estimated_pct") for r in rows), 100)
            db.execute("update panel set ex_events=1 where day='2020-02-04'")
            drift(db, rows, date(2020, 2, 5), focus.extra_lines)
            self.assertNotIn("estimated_pct", rows[0])

    def test_dataset_archive_leaves_original_intact(self):
        from workstation.data_layer.focus_start import archive

        root = self.file.parent
        with duckdb.connect(str(root / "catalog.duckdb")) as db:
            db.execute(
                """create table datasets as select 'abc' as id,'{"name":"Nifty / Saved"}' as meta"""
            )
        source = root / "abc.parquet"
        source.write_bytes(b"fixture")
        for _ in range(2):
            self.assertEqual(archive(root), 1)
        copies = list(
            (root / "archive" / "saved-datasets").glob("nifty-saved*.parquet")
        )
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), source.read_bytes())

    def test_gold_refresh_keeps_first_observation(self):
        import httpx

        from workstation.data_layer.focus_start import gold

        def feed(request):
            return httpx.Response(
                200,
                json={
                    "chart": {
                        "result": [
                            {
                                "meta": {"symbol": "GC=F", "currency": "USD"},
                                "timestamp": [1686175200, 4102444800],
                                "indicators": {"quote": [{"close": [100, 200]}]},
                            }
                        ]
                    }
                },
            )

        with httpx.Client(transport=httpx.MockTransport(feed)) as client:
            gold(client, self.file.parent)
            gold(client, self.file.parent)
        with (self.file.parent / "gold_updates.csv").open() as f:
            values = list(csv.DictReader(f))
        self.assertEqual([row["price"] for row in values], ["100"])

    def test_gold_uses_own_latest_session(self):
        with duckdb.connect() as db:
            db.execute("""create table observations as select 'GOLD' series,date '2020-01-03' as day;
            create table idx as select date '2020-01-02' as day""")
            self.assertEqual(focus.default_day(db, "gold"), date(2020, 1, 3))
            self.assertEqual(focus.default_day(db, "nifty50"), date(2020, 1, 2))
