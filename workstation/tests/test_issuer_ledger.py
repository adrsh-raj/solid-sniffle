import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from workstation.data_layer.issuer_ledger import (
    build,
    classify,
    panel_evidence,
    parse_document,
    read,
    release,
    stamp,
)


class IssuerLedgerTests(unittest.TestCase):
    def test_quarter_not_cumulative(self):
        raw = b"""<root><Symbol>XYZ</Symbol>
        <DateOfStartOfReportingPeriod contextRef="OneD">2020-01-01</DateOfStartOfReportingPeriod>
        <DateOfEndOfReportingPeriod contextRef="OneD">2020-03-31</DateOfEndOfReportingPeriod>
        <RevenueFromOperations contextRef="OneD" unitRef="INR">12</RevenueFromOperations>
        <RevenueFromOperations contextRef="FourD" unitRef="INR">88</RevenueFromOperations></root>"""
        self.assertEqual(
            parse_document(raw, "XYZ", "2020-03-31", "res", "2020-01-01")[1], 12
        )
        self.assertIsNone(
            parse_document(raw, "XYZ", "2020-03-30", "res", "2020-01-01")[1]
        )
        with self.assertRaises(ValueError):
            parse_document(raw, "OTHER", "2020-03-31", "res", "2020-01-01")

    def test_total_vs_public(self):
        raw = b"""<root><Symbol>XYZ</Symbol><context id="ShareholdingPatternI">
        <period><instant>2020-01-01</instant></period></context>
        <NumberOfShares unitRef="shares" contextRef="PublicShareholdingI">41</NumberOfShares>
        <NumberOfShares unitRef="shares" contextRef="ShareholdingPatternI">100</NumberOfShares></root>"""
        self.assertEqual(parse_document(raw, "XYZ", "2020-01-01", "shp")[0], 100)
        with self.assertRaises(ValueError):
            parse_document(raw, "XYZ", "2020-01-02", "shp")

    def test_publication_and_revisions(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            build(root, daily=True)
            base = {
                "symbol": "XYZ",
                "recordId": "9",
                "date": "31-DEC-2020",
                "broadcastDate": "01-Jan-2021 15:55:00",
                "systemDate": "01-Jan-2021 16:03:10",
                "public_val": "65",
                "pr_and_prgrp": "35",
            }
            with sqlite3.connect(root / "issuers.sqlite") as db:
                for row in (
                    base,
                    {
                        **base,
                        "systemDate": "04-Jan-2021 10:00:00",
                        "pr_and_prgrp": "34",
                    },
                ):
                    db.execute(
                        "insert into filings values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        release(root, "shp", "XYZ", row, "https://www.nseindia.com/"),
                    )
            self.assertFalse(panel_evidence(root, "2021-01-01", [base]))
            self.assertEqual(
                read(root, "XYZ", stamp("02-Jan-2021"))["ownership"][0]["promoter_pct"],
                35,
            )
            self.assertEqual(
                panel_evidence(root, "2021-01-04", [base])[0]["promoter_pct"], 34
            )
            with self.assertRaises(ValueError):
                release(root, "shp", "XYZ", {**base, "public_val": "120"}, "")
            self.assertEqual(classify("Interim Dividend"), "dividend")

    def test_response_history(self):
        import gzip

        from workstation.data_layer.issuer_ledger import archive_response

        with TemporaryDirectory() as temp:
            folder = Path(temp)
            for index, payload in enumerate([b"original", b"original", b"revision"]):
                sha = archive_response(
                    folder, "https://www.nseindia.com/", payload, str(index), "test"
                )
                self.assertEqual(
                    gzip.decompress((folder / "bronze" / (sha + ".gz")).read_bytes()),
                    payload,
                )
            self.assertEqual(len(list((folder / "bronze").glob("*.gz"))), 2)
            with sqlite3.connect(folder / "bronze" / "manifest.sqlite") as db:
                self.assertEqual(
                    db.execute("select count(*) from receipts").fetchone()[0], 3
                )
