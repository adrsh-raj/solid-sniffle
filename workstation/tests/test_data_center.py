import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pandas as pd
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workstation.data_layer import data_center as center
from workstation.data_layer.center_local import action_factor, adjust, extract
from workstation.data_layer.center_sources import cash, parse


class CenterTests(unittest.TestCase):
    def test_split(self):
        self.assertEqual(
            action_factor(
                "Face Value Split (Sub-Division) - From Rs10/- Per Share To Re 1/- Per Share"
            ),
            0.1,
        )
        self.assertIsNone(action_factor("Bonus Preference Shares 21:1"))
        self.assertIsNone(action_factor("Bonus 1:1/Rights 1:1"))
        days = pd.date_range("2020-01-01", periods=3)
        f = pd.DataFrame(
            {
                "day": days,
                "Symbol": "X",
                "Close": [100, 50, 25],
                "valid_price": True,
                "source_sha256": "hash",
            }
        )
        e = pd.DataFrame(
            {
                "symbol": "X",
                "day": [days[1], days[2], days[2] + pd.Timedelta(days=1)],
                "subject": "Bonus 1:1",
                "factor": 0.5,
            }
        )
        self.assertEqual(adjust(f, e).partial_close.tolist(), [25, 25, 25])

    def test_mixed_date(self):
        f = pd.DataFrame({"Date": ["02-01-2010", "28-05-2007"]})
        for k in ["FII", "DII"]:
            f[k + "_Gross_Purchase"] = 100
            f[k + "_Gross_Sales"] = 80
            f[k + "_Net_Purchase/Sales"] = [20, 22]
        f = cash(f)
        self.assertEqual(
            f.day.dt.strftime("%Y-%m-%d").tolist(), ["2010-02-01", "2007-05-28"]
        )
        self.assertEqual(f.consistent.tolist(), [True, False])

    def test_xbrl(self):
        raw = b'<root><Symbol contextRef="OneD">OLD</Symbol><ReportingQuarter contextRef="OneD">First quarter</ReportingQuarter><DateOfEndOfReportingPeriod contextRef="OneD">2020-06-30</DateOfEndOfReportingPeriod><InterestEarned contextRef="OneD" unitRef="INR">12</InterestEarned><BasicEarningsPerShareAfterExtraordinaryItems contextRef="OneD" unitRef="INRPerShare">2.5</BasicEarningsPerShareAfterExtraordinaryItems></root>'
        self.assertIsNone(extract(raw, "NEW", "2020-06-30", set()))
        self.assertIsNone(
            extract(raw, "NEW", "2020-06-30", {("OLD", "NEW", "2019-01-01")})
        )
        r = extract(raw, "NEW", "2020-06-30", {("OLD", "NEW", "2021-01-01")})
        self.assertEqual(r["basic_eps_inr"], 2.5)
        self.assertIsNone(r["sales_inr"])
        self.assertEqual(r["as_filed"], "OLD")

    def test_provenance(self):
        with TemporaryDirectory() as tmp, patch.object(center.data, "ROOT", Path(tmp)):
            base = Path(tmp) / "data-center"
            raw = b"Date,Price\n1959-01,1\n1959-02,1\n1960-01,2\n"
            stamp = center.now()
            center.receive(base, "gold", raw, stamp)
            sha = center.digest(raw)
            with closing(center.database(base)) as db:
                center.publish(
                    base,
                    db,
                    "gold",
                    *parse("gold", raw),
                    center.URLS["gold"],
                    sha,
                    stamp,
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("update dataset_registry set backtest_eligible=1")
            app = FastAPI()
            app.include_router(center.router)
            with TestClient(app) as c:
                r = c.get("/api/data-center").json()["datasets"][0]
                self.assertIsNone(r["completeness_pct"])
                self.assertEqual(r["backtest_eligible"], 0)
                self.assertEqual(len(c.get("/api/data-center/gold").json()), 2)
                self.assertEqual(c.get("/api/data-center/no").status_code, 404)
                (base / r["relative_path"]).write_bytes(b"changed")
                self.assertEqual(c.get("/api/data-center/gold").status_code, 409)
            self.assertEqual((base / "bronze" / sha).read_bytes(), raw)
