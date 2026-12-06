import csv
import io
import tempfile
import unittest
from pathlib import Path

from quantdesk.data.universe import connect, export, latest, parse, sync


class UniverseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = connect(Path(directory.name) / "base.db")
        self.addCleanup(self.db.close)
        self.raw = ("Company Name,Industry,Symbol,Series,ISIN Code\n" +
                    "".join(f'Company,IT,S{i},EQ,INE{i:09d}\n' for i in range(200))).encode()

    def test_cache_refresh_failure_and_history(self):
        clock = lambda: 1000000000
        sync(self.db, "official", lambda _: self.raw, clock)
        def forbidden(_):
            self.fail("Unexpected HTTP request")
        self.assertEqual(sync(self.db, "official", forbidden, clock)[0], "cached")
        out = io.StringIO()
        export(self.db, "official", out, "2001-09-09")
        rows = list(csv.DictReader(io.StringIO(out.getvalue())))
        self.assertEqual(len(rows), 200)
        self.assertEqual(rows[0]["instrument_key"], "NSE_EQ|INE000000000")
        with self.assertRaises(ValueError):
            export(self.db, "official", io.StringIO(), "2001-09-08")
        with self.assertRaises(ValueError):
            sync(self.db, "official", lambda _: b"<html>", lambda: clock()+86401)
        with self.assertRaises(ValueError):
            sync(self.db, "official", forbidden, lambda: clock()+86402)
        self.assertEqual(latest(self.db, "official")[0], clock())

    def test_reject_invalid_inputs(self):
        for raw in [self.raw.replace(b"INE000000001", b"INE000000000"),
                    self.raw.replace(b"S1,", b"S0,"), self.raw.splitlines()[0]]:
            with self.assertRaises(ValueError):
                parse(raw)
        with self.assertRaises(ValueError):
            sync(self.db, "seed", lambda _: self.raw)
        self.assertIsNone(latest(self.db, "seed"))
