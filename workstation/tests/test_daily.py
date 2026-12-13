"""Offline fixtures only. Never hit a provider, fit a model or launch a sweep."""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from workstation import data, tracking
from workstation import discovery as d
from workstation.data_layer import daily, scheduler
from workstation.engine.delivery import AssumedDelivery, DatedDelivery


class DailyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = patch.object(data, "ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)

    def test_flat_assumption_does_not_certify_old_dates(self):
        fee = AssumedDelivery(0)
        for side in ("BUY", "SELL"):
            result = fee.estimate_cost(
                side=side, trade_date="2017-01-03", quantity=100, price=100
            )
            self.assertEqual(result["brokerage_charges"], 20)
            self.assertEqual(result["breakdown"]["dp"], 20 if side == "SELL" else 0)
            self.assertFalse(result["promotable_as_verified_net"])
            self.assertEqual(result["cost_mode"], "USER_CONFIGURED")
        with self.assertRaises(ValueError):
            DatedDelivery(["2017-01-03"])

    def test_one_daily_batch_preserves_success_on_partial_failure(self):
        stocks = [("NSE_EQ|TEST", "TEST", "TEST", "Finance")]
        with (
            patch.object(daily, "universe", return_value=stocks),
            patch.object(
                daily,
                "sync_upstox_fundamentals",
                side_effect=[ValueError("secret"), {"annual": []}],
            ) as sync,
            patch.object(
                daily, "sync_upstox_corporate_actions", return_value={"count": 0}
            ) as actions,
            patch.object(
                daily,
                "snapshot",
                return_value={"latest": daily.clock().date().isoformat()},
            ) as prices,
            patch.object(daily, "get_tavily_status", return_value={"configured": True}),
            patch.object(
                daily, "find_online_evidence", return_value={"items": []}
            ) as web,
            patch.object(
                daily, "overview", return_value={"overview": [{"claim": "fixture"}]}
            ) as model,
        ):
            first = daily.collect(self.root)
            self.assertEqual(first["status"], "partial")
            self.assertNotIn("secret", json.dumps(first))
            self.assertEqual(daily.collect(self.root)["status"], "ok")
            daily.collect(self.root)
            self.assertEqual(sync.call_count, 2)
            for call in (actions, prices, web, model):
                call.assert_called_once()
        with daily.journal(self.root) as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM observations WHERE kind='web'"
                ).fetchone()[0],
                1,
            )

    def test_timer_and_catchup_hook(self):
        with (
            patch.object(scheduler, "CONFIGURED_FEEDS", ({"feed_key": "membership"},)),
            patch.object(scheduler, "_sync_single_feed", return_value={"status": "OK"}),
            patch.object(daily, "collect", return_value={"status": "ok"}) as collect,
        ):
            for trigger in ("startup_catchup", "timer"):
                result = scheduler.run_scheduled_sync(
                    trigger_kind=trigger, root=self.root
                )
                self.assertEqual(result["feeds"]["daily_research"]["status"], "ok")
            self.assertEqual(collect.call_count, 2)

    def test_follow_does_not_change_parent_or_simulate_missed_signals(self):
        cfg = d.Scan(
            dataset="case",
            mode="assumed_current",
            constituents="NIFTY50",
            roster_at="t",
            universe="Snapshot",
            engines=["Momentum", "ML ranking"],
            lookback=6,
            horizon=2,
            follow=True,
        )
        with data.database() as db:
            db.execute(
                "INSERT INTO datasets VALUES ('case',?)",
                [json.dumps({"last": "2020-01-01"})],
            )
        with d.ledger() as db:
            db.execute(
                "INSERT INTO scans(id,config,state,done,total) VALUES ('p',?,'complete',1,1)",
                [cfg.model_dump_json()],
            )
        dates = pd.bdate_range("2020-01-02", periods=9).strftime("%Y-%m-%d").tolist()
        with (
            patch.object(d, "roster", return_value=({"NSE_EQ|A": "A"}, "t")),
            patch.object(
                tracking,
                "clock",
                return_value=datetime.fromisoformat("2020-01-01T19:00:00+05:30"),
            ),
        ):
            child = tracking.enroll("p")
        for i in range(6, 9):
            day = dates[i]
            with daily.journal(self.root) as db:
                db.executemany(
                    "INSERT OR IGNORE INTO prices VALUES (?,?,?,?,?,?,?)",
                    [(s, "NSE_EQ|A", "A", 100, 101, 1000, s) for s in dates[: i + 1]],
                )
            with patch.object(
                tracking,
                "clock",
                return_value=datetime.fromisoformat(day + "T19:00:00+05:30"),
            ):
                tracking.update_all(self.root, day)
                tracking.update_all(self.root, day)
        view = d.status(child)
        self.assertEqual(len(view["signals"]), 3, view["message"])
        self.assertEqual(view["done"], 9)
        self.assertEqual(view["config"]["engines"], ["Momentum"])
        self.assertIsNotNone(view["signals"][-1]["actual"])
        self.assertFalse(d.status("p")["signals"])
        self.assertEqual(d.status("p")["done"], 1)
