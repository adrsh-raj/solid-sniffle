import unittest

import pandas as pd

from workstation.data_layer.center_local import action_factor
from workstation.data_layer.constituents import (
    SCHEMES,
    check_boundary,
    contains,
    reviewed_spans,
)


class TimelineTests(unittest.TestCase):
    def test_legacy_split(self):
        self.assertEqual(action_factor("Face Value Split Rs 10 To Re 1"), 0.1)
        self.assertIsNone(action_factor("Face Value Split Rs 10 To Re 1 / Dividend"))
        self.assertIsNone(action_factor("Demerger"))

    def test_exit_and_reentry(self):
        spans = [("2014-01-01", "2017-05-26"), ("2018-04-02", None)]
        self.assertTrue(contains(spans, "2017-05-25"))
        self.assertFalse(contains(spans, "2017-05-26"))
        self.assertFalse(contains(spans, "2018-04-01"))
        self.assertTrue(contains(spans, "2018-04-02"))

    def test_hdfc(self):
        notice = {
            "announcement_date": "2023-07-04",
            "excerpt": "effective from July 13, 2023. 1) Nifty 50 company excluded HDFC company included LTIM 2) Nifty Bank HDFCBANK",
        }
        self.assertTrue(check_boundary("2023-07-13", "excluded", "HDFC", notice))
        self.assertFalse(check_boundary("2023-07-13", "included", "HDFC", notice))
        self.assertFalse(check_boundary("2023-07-13", "included", "HDFCBANK", notice))
        self.assertFalse(check_boundary("2023-07-14", "excluded", "HDFC", notice))
        self.assertEqual(
            SCHEMES[0][:6],
            ("HDFC", "2023-07-01", "Merger effective", "HDFCBANK", 42, 25),
        )

    def test_reviewed(self):
        spans = [
            (s, "2014-01-01", None, None, None)
            for s in ("BOSCHLTD", "EICHERMOT", "INDUSTOWER", "AUROPHARMA")
        ] + [
            ("YESBANK", "2015-03-27", "2020-03-27", None, None),
            ("SHREECEM", "2020-03-27", "2022-09-30", None, None),
        ]
        compare = pd.DataFrame(
            [["VEDL", "2015-01-01", "2016-04-01"]],
            columns=["current_symbol", "start", "end"],
        )
        fixed = reviewed_spans(spans, compare)
        self.assertEqual(fixed, reviewed_spans(fixed, compare))
        d = {s: (a, b) for s, a, b, _, _ in fixed}
        self.assertEqual(d["YESBANK"][1], d["SHREECEM"][0])
        self.assertEqual(d["SHREECEM"][0], "2020-03-19")
        self.assertEqual(d["BOSCHLTD"][0], "2015-05-29")
        for s in ("EICHERMOT", "INDUSTOWER", "AUROPHARMA"):
            self.assertEqual(d[s][0], d["VEDL"][1])
