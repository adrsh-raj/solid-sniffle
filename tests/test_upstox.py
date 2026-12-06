import json
import unittest
from quantdesk.data.upstox import inspect


class UpstoxDailyTests(unittest.TestCase):
    row = ["2025-01-02T00:00:00+05:30", 100, 105, 98, 104, 70]
    receipt = "2025-01-03T12:00:00+05:30"

    def snapshot(self, rows):
        raw = json.dumps(dict(status="success", data=dict(candles=rows))).encode()
        return inspect(raw, self.receipt)

    def test_visibility_and_fingerprint(self):
        saved = self.snapshot([self.row])
        self.assertEqual(saved, self.snapshot([self.row]))
        with self.assertRaises(ValueError):
            saved.as_of("2025-01-03T11:59:59+05:30")
        self.assertEqual(len(saved.as_of(self.receipt)), 1)

    def test_duplicates_and_bad_prices(self):
        for rows in ([self.row,self.row], [self.row[:4]+[999,70]], []):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.snapshot(rows)
