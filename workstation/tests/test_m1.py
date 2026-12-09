import io
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient
import pandas as pd

from workstation import data
from workstation.api import app
from workstation.engine.replay import run
from workstation.strategies.ma import Parameters


class WorkstationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        original = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", original)
        self.frame = pd.DataFrame(
            dict(
                timestamp=pd.date_range("2025-01-01", periods=5),
                symbol="UNIT",
                open=[10, 20, 12, 9, 8],
                close=[10, 20, 11, 8, 7],
                volume=[20] * 5,
                high=[10, 20, 12, 9, 8],
                low=[10, 20, 11, 8, 7],
            )
        )
        self.params = Parameters(fast=1, slow=2)

    def test_accounting_and_metrics(self):
        result = run(self.frame, self.params, 100)
        self.assertEqual(
            [
                (f["signal_bar"], f["fill_bar"], f["quantity"], f["price"])
                for f in result["fills"]
            ],
            [(1, 2, 8, 12), (2, 3, 8, 9)],
        )
        self.assertEqual(
            [r["equity"] for r in result["ledger"]], [100, 100, 92, 76, 76]
        )
        self.assertAlmostEqual(result["metrics"]["max_drawdown"], 0.24)
        self.assertAlmostEqual(result["metrics"]["total_return"], -0.24)
        self.assertAlmostEqual(result["metrics"]["exposure"], 0.2)
        self.assertEqual(result["metrics"]["gross_pnl"], -24)

    def test_future_mutation_and_engine_parity(self):
        a = run(self.frame, self.params, 100)
        self.assertEqual(a, run(self.frame, self.params, 100, "event"))
        self.frame.loc[4, ["open", "high", "low", "close"]] = 1000
        b = run(self.frame, self.params, 100)
        self.assertEqual(a["ledger"][:4], b["ledger"][:4])
        self.assertEqual(a["fills"], b["fills"])

    def test_zero_volume_and_end_mark(self):
        self.frame.loc[3, "volume"] = 0
        r = run(self.frame.iloc[:4], self.params, 100)
        self.assertEqual(len(r["fills"]), 1)
        self.assertEqual(r["ledger"][-1]["equity"], 68)

    def test_import_formats_cache_and_validation(self):
        with TestClient(app) as client:
            mapping = json.dumps({k: k for k in data.FIELDS})
            raw = self.frame.to_csv(index=False).encode()
            self.assertEqual(
                client.post(
                    "/api/preview", files={"file": ("bars.csv", raw)}
                ).status_code,
                200,
            )

            def ingest(name, payload):
                return client.post(
                    "/api/datasets",
                    files={"file": (name, payload)},
                    data={"mapping": mapping, "synthetic": "true"},
                )

            d = ingest("bars.csv", raw).json()
            buf = io.BytesIO()
            self.frame.iloc[::-1].to_parquet(buf, index=False)
            self.assertEqual(
                d["id"], ingest("bars.parquet", buf.getvalue()).json()["id"]
            )
            self.assertEqual(
                ingest(
                    "dup.csv", pd.concat([self.frame, self.frame]).to_csv(index=False)
                ).status_code,
                422,
            )
            payload = dict(
                dataset=d["id"],
                symbol="UNIT",
                params=self.params.model_dump(),
                capital=100,
            )
            a = client.post("/api/runs", json=payload).json()
            b = client.post("/api/runs", json=payload).json()
            self.assertEqual(a["id"], b["id"])
            self.assertEqual(b["trial_count"], 2)
            self.assertTrue(b["synthetic"])
            self.assertEqual(
                client.get("/api/runs/" + a["id"]).json()["ledger"], a["ledger"]
            )
            self.assertEqual(
                client.post(
                    "/api/runs", json={**payload, "symbol": "ABSENT"}
                ).status_code,
                422,
            )
            self.assertEqual(
                client.post(
                    "/api/runs", json={**payload, "params": {"fast": 5, "slow": 2}}
                ).status_code,
                422,
            )

    def test_actions_apply_before_open_without_rewriting_earlier_bars(self):
        frame = self.frame.copy()
        frame["share_multiplier"] = [1, 1, 1, 2, 1]
        frame["dividend"] = [0, 0, 0, 1, 0]
        adjusted = run(frame, self.params, 100, adjusted=True)
        raw = run(frame, self.params, 100)
        self.assertEqual(raw["ledger"][:3], adjusted["ledger"][:3])
        action = adjusted["actions"][0]
        self.assertEqual(
            (action["shares_before"], action["shares_after"], action["cash_credit"]),
            (8, 16, 8),
        )
        self.assertEqual(adjusted["fills"][1]["quantity"], 16)
        self.assertEqual(adjusted["ledger"][3]["cash"], 156)

    def test_calendar_is_versioned(self):
        mapping = {k: k for k in data.FIELDS}
        base = data.snapshot(self.frame, mapping, "fixture", "raw", True)
        compared = data.snapshot(
            self.frame,
            mapping,
            "fixture",
            "raw",
            True,
            pd.DataFrame({"date": ["2025-01-01", "2025-01-02", "2025-01-05"]}),
        )
        self.assertNotEqual(base["id"], compared["id"])
        self.assertEqual(compared["quality"]["off_calendar_symbol_sessions"], 2)
