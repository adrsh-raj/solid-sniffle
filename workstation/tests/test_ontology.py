import itertools
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duckdb
from fastapi import FastAPI
from fastapi.testclient import TestClient

from workstation.data_layer import investigations as inv
from workstation.data_layer.ontology import IST, history, universe


class TestOntology(unittest.TestCase):
    def test_market_receipt_and_revision(self):
        with duckdb.connect() as db:
            db.execute("""create table observations(id varchar,event_day date,available_at timestamptz,ingested_at timestamptz,vintage int);
            insert into observations values ('X','2023-01-01','2023-01-02 10:00:00+05:30','2023-01-03 12:00:00+05:30',1),
            ('X','2023-01-01','2023-01-02 16:05:00+05:30','2023-01-04 12:00:00+05:30',2)""")
            at = datetime(2023, 1, 2, 16, tzinfo=IST)
            self.assertEqual(history(db, "X", at)[0]["vintage"], 1)
            self.assertEqual(history(db, "X", at, at), [])
            later = at + timedelta(days=1)
            self.assertEqual(history(db, "X", later, later)[0]["vintage"], 1)
            self.assertEqual(history(db, "X", later)[0]["vintage"], 2)
            db.execute(
                "create table snapshots as select 'S'||i symbol,'I'||i isin,2 weight_pct,? available_at,'fixture' as source,? as day from range(50) t(i)",
                [at, at.date()],
            )
            self.assertTrue(universe(db, at)["complete"])
            db.execute("update snapshots set available_at=? where symbol='S1'", [later])
            self.assertFalse(universe(db, at)["members"])

    def test_lag_and_placebo(self):
        d = date(2020, 1, 1)
        bars = [
            {
                "event_day": d + timedelta(days=i),
                "available_at": d + timedelta(days=i),
                "val": 100 + (i * 17) % 13,
            }
            for i in range(210)
        ]
        drivers = [
            dict(t, available_at=t["event_day"] + timedelta(days=2)) for t in bars
        ]
        rows = inv.pairs(drivers, bars, 3)
        self.assertTrue(
            all(r["factor_day"] + timedelta(days=2) <= r["start"] for r in rows)
        )
        self.assertTrue(
            all(a["end"] <= b["start"] for a, b in itertools.pairwise(rows))
        )
        self.assertEqual(inv.placebo(rows, 1, 7), inv.placebo(rows, 1, 7))
        with self.assertRaises(ValueError):
            inv.placebo(rows[:4], 1, 1)

    def test_case_memory_and_no_trust_override(self):
        app = FastAPI()
        app.include_router(inv.router)
        c = TestClient(app)
        obj = {
            "revision": "r",
            "events": [],
            "series": [{"value": 1}],
            "as_of": "2020-01-01",
        }
        with (
            TemporaryDirectory() as tmp,
            patch.object(inv.data, "ROOT", Path(tmp)),
            patch.object(inv, "dossier", return_value=obj),
        ):
            case = c.post(
                "/api/intelligence/cases",
                json={
                    "symbol": "X",
                    "driver": "GOLD",
                    "sign": -1,
                    "lag": 2,
                    "as_of": "2020-01-01",
                    "mechanism": "Fixture hypothesis",
                },
            ).json()
            path = "/api/intelligence/cases/" + case["id"]
            with patch.object(
                inv, "ensure", side_effect=ValueError("Missing revision")
            ):
                self.assertEqual(c.post(path + "/estimate").status_code, 409)
            self.assertEqual(c.get(path).json()["trials"][0]["status"], "failed")
            self.assertEqual(
                c.post(
                    path + "/decision", json={"action": "trusted", "reason": "force"}
                ).status_code,
                422,
            )
            reason = {"action": "rejected", "reason": "No evidence"}
            self.assertEqual(c.post(path + "/decision", json=reason).status_code, 200)
            self.assertEqual(c.post(path + "/decision", json=reason).status_code, 409)
            self.assertEqual(c.get(path).json()["state"], "rejected")

    def test_qwen_read_only(self):
        obj = {
            "series": [],
            "events": [],
            "roster": [],
            "universe": {"complete": False},
            "as_of": "2020-01-01",
        }
        q = inv.Brief(symbol="X", as_of=date(2020, 1, 1), question="What changed?")
        with (
            patch.object(inv, "dossier", return_value=obj),
            patch(
                "workstation.data_layer.filing_reader.explain_evidence",
                side_effect=['{"tools":["events"]}', "Sample [events]"],
            ),
        ):
            self.assertEqual(inv.brief(q)["tools"], ["events", "coverage"])
        with (
            patch.object(inv, "dossier", return_value=obj),
            patch(
                "workstation.data_layer.filing_reader.explain_evidence",
                return_value='{"tools":["write"]}',
            ),
            self.assertRaises(inv.HTTPException),
        ):
            inv.brief(q)

    def test_complete_fixture_trial_and_immutable_result(self):
        app = FastAPI()
        app.include_router(inv.router)
        c = TestClient(app)
        obj = {
            "revision": "fixture",
            "events": [],
            "series": [{"value": 1}],
            "as_of": "2020-01-01",
        }
        with (
            TemporaryDirectory() as tmp,
            patch.object(inv.data, "ROOT", Path(tmp)),
            patch.object(inv, "dossier", return_value=obj),
        ):
            path = Path(tmp) / "fixture.duckdb"
            with duckdb.connect(str(path)) as db:
                db.execute("create table version as select 'fixture' revision")
                db.execute("""create table observations as select id, date '2018-01-01'+i::int event_day,
                    ('2018-01-01 10:00:00+05:30'::timestamptz + i*interval '1 day') available_at,
                    now() ingested_at,1 vintage,100+((i*i+if(id='X',3,8)*i)%17) val
                    from range(160) t(i) cross join (values ('X'),('GOLD')) s(id)""")
            case = c.post(
                "/api/intelligence/cases",
                json={
                    "symbol": "X",
                    "driver": "GOLD",
                    "sign": 1,
                    "lag": 2,
                    "as_of": "2020-01-01",
                    "mechanism": "Test only",
                },
            ).json()
            route = "/api/intelligence/cases/" + case["id"]
            with patch.object(inv, "ensure", return_value=path):
                self.assertEqual(c.post(route + "/estimate").status_code, 200)
                self.assertEqual(c.post(route + "/estimate").status_code, 409)
                result = c.get(route).json()
                self.assertEqual(result["state"], "estimated")
                self.assertGreater(result["trials"][0]["result"]["controls"], 199)
