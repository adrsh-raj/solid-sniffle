from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.engine.replay import run
from workstation.strategies.ma import Parameters


class BasketTests(unittest.TestCase):
    def test_basket_uses_one_capital_and_keeps_idle_sleeves(self):
        candles = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=6),
                "symbol": "A",
                "close": [10, 12, 13, 11, 9, 14],
                "volume": 100,
            }
        )
        for field in ["open", "high", "low"]:
            candles[field] = candles.close
        other = candles.iloc[2:].copy()
        other["symbol"] = "B"
        other["volume"] = 0
        with (
            TemporaryDirectory() as tmp,
            patch.object(data, "ROOT", Path(tmp)),
            TestClient(app) as client,
        ):
            ds = data.snapshot(
                pd.concat([candles, other]),
                {k: k for k in data.FIELDS},
                "Accounting fixture",
                "raw",
                True,
            )
            ids = set()
            for name in ["MA crossover", "Channel reversal", "Channel breakout"]:
                response = client.post(
                    "/api/runs",
                    json=dict(
                        dataset=ds["id"],
                        symbol=None,
                        strategy=name,
                        capital=100,
                        params=dict(fast=1, slow=2),
                    ),
                )
                self.assertEqual(response.status_code, 200, response.text)
                basket = response.json()
                ids.add(basket["id"])
                self.assertEqual(basket["members"][1]["fills"], 0)
                a = client.get("/api/runs/" + basket["members"][0]["id"]).json()
                for bar, part in zip(basket["ledger"], a["ledger"]):
                    self.assertAlmostEqual(bar["equity"], part["equity"] + 50)
                self.assertAlmostEqual(
                    sum(m["gross_pnl"] for m in basket["members"]),
                    basket["metrics"]["gross_pnl"],
                )
                self.assertEqual(
                    run(
                        candles, Parameters(fast=1, slow=2), 50, "event", strategy=name
                    ),
                    run(
                        candles,
                        Parameters(fast=1, slow=2),
                        50,
                        "vectorised",
                        strategy=name,
                    ),
                )
            self.assertEqual(len(ids), 3)
