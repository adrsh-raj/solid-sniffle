import json
import unittest
from datetime import date

import numpy as np
import pandas as pd

from workstation.data_layer.nse_evidence import index_rows
from workstation.research_v2 import (
    AssumedDelivery,
    allocation,
    combine,
    diagnostic,
    expense,
    features,
)


class EvidenceTests(unittest.TestCase):
    def test_index_identity_and_duplicates(self):
        r = {
            "Index Name": "Nifty 50",
            "Date": "02 Jan 2024",
            "TotalReturnsIndex": "123.4",
        }
        self.assertEqual(
            list(index_rows("tri", json.dumps([r]))), [("tri", date(2024, 1, 2), 123.4)]
        )
        for rows in [[r, r], [{**r, "Index Name": "Other"}]]:
            with self.assertRaises(ValueError):
                list(index_rows("tri", json.dumps(rows)))

    def test_embargo_excludes_recent_labels(self):
        self.assertIsNone(combine([(98, None, None)] * 30, None, 100))

    def test_cash_and_cap(self):
        r = pd.DataFrame([[0.01, 0.02], [0.02, -0.01], [0.01, -0.01]])
        a = np.array([0.1, 0.0002])
        c = np.array([0.002, 0.002])
        self.assertEqual(allocation(a, r, c, [0.15, 0.15], 0.11).sum(), 0)
        w = allocation(a, r, c, [0.1, 0.1], 0)
        self.assertAlmostEqual(w[0], 0.1)
        self.assertEqual(w[1], 0)

    def test_feature_window(self):
        rng = np.random.default_rng(1)
        close = pd.DataFrame(100 + rng.normal(size=(61, 14)))
        x, _b, _r = features(close, close * 0.98, close * 1000, close.mean(axis=1))
        self.assertEqual(x.shape, (14, 3))
        self.assertTrue(np.isfinite(x).all().all())

    def test_impact_and_monitor(self):
        args = (AssumedDelivery(5), "BUY", 100, 1200.0, "2020-01-01", 0.02)
        self.assertGreater(expense(*args, 1e7), expense(*args, 1e9))
        self.assertEqual(diagnostic([0.05] * 20 + [-0.1] * 10)["state"], "PROBATION")


class ReleaseTests(unittest.TestCase):
    def test_revisions_and_atomic_conflict(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from workstation.data_layer import vintages as v

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "input.csv"
            head = "symbol,field,period,available_at,value,unit,revision,source\n"
            row = "X,shares,2024-01-01,2024-01-02T15:00:00+05:30,100,count,a,https://example.com\n"
            path.write_text(
                head
                + row
                + row.replace("15:00", "16:01").replace("100,count,a", "102,count,b")
            )
            v.ingest(root, path)
            frame = v.load(root)
            self.assertTrue(v.known(frame, "2024-01-01").empty)
            self.assertEqual(v.known(frame, "2024-01-02").value.tolist(), ["100"])
            self.assertEqual(v.known(frame, "2024-01-03").value.tolist(), ["102"])
            path.write_text(
                head + row.replace("X,", "Y,") + row.replace("100,count", "999,count")
            )
            with self.assertRaises(ValueError):
                v.ingest(root, path)
            self.assertEqual(len(v.load(root)), 2)

    def test_float_boundary_and_missing_price(self):
        from workstation.data_layer.vintages import cap_weights

        prices = {str(i): 100 for i in range(50)}
        table = pd.DataFrame(
            [
                {"symbol": s, "field": k, "value": 1}
                for s in prices
                for k in ("membership", "shares")
            ]
        )
        self.assertEqual(cap_weights(table, "2009-06-25", prices)["1"], 2)
        self.assertFalse(cap_weights(table, "2009-06-26", prices))
        prices.pop("1")
        self.assertFalse(cap_weights(table, "2009-06-25", prices))

    def test_review_window(self):
        from workstation.data_layer.vintages import signals

        events = [("X", "2024-01-02", "2024-01-03", 1)]
        for day, n in [("2024-01-01", 0), ("2024-01-02", 1), ("2024-01-03", 0)]:
            z, counts = signals(
                pd.DataFrame(), day, pd.DataFrame(columns=["X", "Y"]), events
            )
            self.assertEqual(counts["S6 review"], n)
            self.assertTrue(np.isfinite(z).all().all())

    def test_incremental_archive_keeps_validated_quotes(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from zipfile import ZipFile

        from workstation.data_layer.nse_evidence import build, enrich, evidence

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "focus_sources").mkdir()
            (root / "focus_sources" / "m.csv").write_text("")
            dest = root / "nse-evidence"
            dest.mkdir()
            with ZipFile(dest / "cm2004-01-01.zip", "w") as z:
                z.writestr(
                    "cm.csv",
                    "SERIES,TIMESTAMP,SYMBOL,OPEN,HIGH,LOW,CLOSE,TOTTRDQTY\nEQ,01-JAN-2004,X,1,2,1,2,100\n",
                )
            build(root)
            build(root, incremental=True)
            self.assertEqual(evidence(root, "2004-01-01")["coverage"][-1]["records"], 1)
            report = {
                "date": "2004-01-01",
                "asset": "nifty50",
                "index": [],
                "members": [],
                "changes": [],
                "change_log": [],
            }
            archive = enrich(root, report)["nse"]["archive"]
            self.assertEqual(archive["quotes"][0]["symbol"], "X")
            self.assertEqual(archive["quotes"][0]["closing"], 2)
            self.assertEqual(report["members"], [])
            missing = enrich(root, {**report, "date": "2004-01-02"})["nse"]["archive"]
            self.assertEqual(missing["quotes"], [])
            self.assertEqual(missing["previous"], "2004-01-01")
