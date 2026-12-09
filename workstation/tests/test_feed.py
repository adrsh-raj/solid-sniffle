"""Routing and cache tests use test-only protocol fixtures."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from fastapi.testclient import TestClient
from workstation.api import app
from workstation import data, upstox_feed as feed


class FeedTests(unittest.TestCase):
    def test_saved_receipt_fetch_and_industry_filter(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "receipts.sqlite"
            body = json.dumps(
                {
                    "status": "success",
                    "data": {
                        "candles": [["2025-01-02T00:00:00+05:30", 10, 11, 9, 10, 100]]
                    },
                }
            ).encode()
            key = "NSE_EQ|TEST"
            url = (
                "https://api.upstox.com/v3/historical-candle/"
                + quote(key, safe="")
                + "/days/1/2025-01-31/2025-01-01"
            )
            with sqlite3.connect(cache) as db:
                db.execute(
                    "CREATE TABLE receipt(url TEXT PRIMARY KEY,body BLOB,digest TEXT,received TEXT)"
                )
                db.execute(
                    "INSERT INTO receipt VALUES(?,?,?,?)",
                    (url, body, data.digest(body), "2025-02-01T00:00:00Z"),
                )
            items = [
                dict(key=key, label="UNIT", industry="IT"),
                dict(key="OTHER", label="OTHER", industry="Banks"),
            ]
            with (
                patch.object(data, "ROOT", root),
                patch.object(feed, "CACHE", cache),
                patch.object(feed, "catalog", return_value={"items": items}),
                patch.object(feed, "access_token", return_value=""),
                TestClient(app) as client,
            ):
                data.seed()
                self.assertEqual(client.get("/api/datasets").json(), [])
                request = dict(
                    group="Nifty 50",
                    industry="IT",
                    start="2025-01-01",
                    end="2025-01-31",
                )
                res = client.post("/api/upstox/fetch", json=request)
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["requested"], 1)
                self.assertEqual(res.json()["dataset"]["symbols"], ["UNIT"])
                self.assertEqual(
                    client.post(
                        "/api/upstox/fetch", json={**request, "industry": "Banks"}
                    ).status_code,
                    422,
                )
