from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
from fastapi.testclient import TestClient
from pydantic import ValidationError

from workstation import data, history, jobs
from workstation.api import app
from workstation.data_layer.calendar import BUILTIN_CALENDARS, get_calendar
from workstation.data_layer.pit import query_bars_as_of, resolve_membership_as_of
from workstation.data_layer.reference import (
    DEFAULT_LINKAGE_GRAPH,
    DEFAULT_TAXONOMY,
    compute_capability_matrix,
    register_instruments,
    register_membership_intervals,
    resolve_scope,
)
from workstation.data_layer.store import connect
from workstation.data_layer.synthetic import generate_synthetic_dataset
from workstation.schemas import (
    Bar,
    CashLedger,
    CorporateAction,
    DataAdapter,
    DatasetManifest,
    Decision,
    Dossier,
    Instrument,
    MembershipInterval,
    MetricValue,
    OrderIntent,
    Position,
    RiskEvent,
    RunManifest,
    SignalFrame,
    SimulatedFill,
    TargetWeights,
    Trial,
    ValidationReport,
)


class P1FoundationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.original_root)

    def test_schemas_reject_nonfinite_and_validate_contracts(self):
        now = datetime(2026, 1, 5, 15, 45, tzinfo=UTC)
        bar = Bar(
            instrument_id="NSE_EQ|INE002A01018",
            symbol="RELIANCE",
            event_time=now,
            available_at=now,
            ingested_at=now,
            open=100.0,
            high=105.0,
            low=99.0,
            close=103.0,
            volume=1000,
        )
        self.assertEqual(bar.currency, "INR")
        with self.assertRaises(ValidationError):
            Bar(
                instrument_id="NSE_EQ|INE002A01018",
                symbol="RELIANCE",
                event_time=now,
                available_at=now,
                ingested_at=now,
                open=float("nan"),
                high=105.0,
                low=99.0,
                close=103.0,
                volume=1000,
            )
        with self.assertRaises(ValidationError):
            Bar(
                instrument_id="NSE_EQ|INE002A01018",
                symbol="RELIANCE",
                event_time=now,
                available_at=now,
                ingested_at=now,
                open=100.0,
                high=101.0,
                low=102.0,
                close=100.5,
                volume=1000,
            )

        intent = OrderIntent(
            intent_id="i1",
            decision_time=now,
            instrument_id="NSE_EQ|INE002A01018",
            symbol="RELIANCE",
            side="BUY",
            quantity=10,
            strategy_id="S01",
        )
        self.assertTrue(intent.simulation_only)

        # Ensure every canonical schema instantiates cleanly
        DatasetManifest(id="a" * 64, name="ds", rows=1, symbols=["RELIANCE"], first="2026-01-05", last="2026-01-05")
        Instrument(instrument_id="NSE_EQ|INE002A01018", symbol="RELIANCE")
        MembershipInterval(
            universe_id="NIFTY200",
            instrument_id="NSE_EQ|INE002A01018",
            symbol="RELIANCE",
            effective_from=date(2025, 1, 1),
            available_at=now,
            source="nse",
        )
        CorporateAction(
            instrument_id="NSE_EQ|INE002A01018",
            symbol="RELIANCE",
            ex_date=date(2025, 2, 1),
            available_at=now,
            action_type="dividend",
            cash_per_old=5.0,
        )
        SignalFrame(strategy_id="S01", strategy_version="1.0", decision_time=now, instrument_id="X", symbol="X", score=1.2)
        TargetWeights(decision_time=now, strategy_id="S01", weights={"X": 0.5}, cash_weight=0.5, gross_exposure=0.5, net_exposure=0.5)
        SimulatedFill(fill_id=1, signal_bar=0, fill_bar=1, signal_time="2026-01-05", timestamp="2026-01-06", side="BUY", requested_qty=10, quantity=10, price=100.0, execution_price=100.0, cash_after=9000.0)
        Position(instrument_id="X", symbol="X", quantity=10, avg_cost=100.0, market_price=101.0, market_value=1010.0, unrealized_pnl=10.0)
        CashLedger(bar=0, timestamp="2026-01-05", cash=9000.0, assets_value=1010.0, nav=10010.0, equity=10010.0, drawdown=0.0, invested=1010.0)
        RiskEvent(event_id="r1", timestamp="2026-01-05", rule="max_pos", verdict="APPROVED", reason="ok")
        Trial(attempt_id="a1", config_id="c1", dataset_id="d1", strategy_id="S01", created_at=now)
        RunManifest(run_id="run1", config_id="c1", dataset_id="d1", code_version="v1", created_at=now)
        ValidationReport(run_id="run1", trial_count=1, effective_trials=1)
        Dossier(dossier_id="dos1", strategy_id="S01", strategy_version="1.0", hypothesis="h", economic_rationale="r", created_at=now)
        Decision(decision_id="dec1", dossier_id="dos1", gate="Research", verdict="APPROVE", reviewer_role="Researcher", reviewer="alice", reason="ok", timestamp=now)
        mv = MetricValue(value=None, unit="ratio", formula="mean/std", sample_size=0, undefined_reason="zero_variance")
        self.assertIsNone(mv.value)
        self.assertTrue(hasattr(DataAdapter, "fetch"))

    def test_duckdb_migrations_and_partitioned_parquet(self):
        with connect(data.ROOT) as db:
            versions = {r[0] for r in db.execute("SELECT version FROM schema_migrations").fetchall()}
            self.assertIn("001_initial", versions)
            self.assertIn("002_institutional_foundation", versions)

        frame = pd.DataFrame({
            "timestamp": pd.date_range("2026-01-05", periods=3),
            "symbol": ["INFY", "INFY", "INFY"],
            "open": [100.0, 101.0, 102.0],
            "high": [102.0, 103.0, 104.0],
            "low": [99.0, 100.0, 101.0],
            "close": [101.0, 102.0, 103.0],
            "volume": [1000, 1100, 1200],
        })
        raw_bytes = frame.to_csv(index=False).encode()
        receipt = data.save_raw_receipt(raw_bytes, "infy.csv", provider="upstox", segment="NSE_EQ", root=data.ROOT)
        self.assertTrue(Path(receipt["path"]).is_file())
        meta = data.snapshot(
            frame,
            {k: k for k in data.FIELDS},
            "infy.csv",
            "raw",
            provider="upstox",
            segment="NSE_EQ",
            raw_sha256=receipt["sha256"],
        )
        self.assertTrue(Path(meta["parquet_path"]).is_file())
        self.assertIn("provider=upstox/segment=NSE_EQ", meta["parquet_path"])
        self.assertTrue((data.ROOT / f"{meta['id']}.parquet").is_file())

    def test_conflicting_vs_identical_duplicates(self):
        base = pd.DataFrame({
            "timestamp": ["2026-01-05", "2026-01-06"],
            "symbol": ["TCS", "TCS"],
            "open": [100.0, 102.0],
            "high": [103.0, 104.0],
            "low": [99.0, 101.0],
            "close": [102.0, 103.0],
            "volume": [1000, 1200],
        })
        mapping = {k: k for k in data.FIELDS}
        identical = pd.concat([base, base.iloc[[0]]], ignore_index=True)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            data.snapshot(identical, mapping, "dup.csv", "raw")
        deduped = data.snapshot(identical, mapping, "dup.csv", "raw", deduplicate_identical=True)
        self.assertEqual(deduped["rows"], 2)
        self.assertEqual(deduped["quality"]["identical_duplicates_removed"], 1)

        conflicting = pd.concat([base, base.iloc[[0]].assign(close=999.0, high=999.0)], ignore_index=True)
        with self.assertRaisesRegex(ValueError, "conflicting duplicate"):
            data.snapshot(conflicting, mapping, "conflict.csv", "raw", deduplicate_identical=True)

    def test_quality_diagnostics_and_unsupported_actions(self):
        # Consecutive flat OHLC bars -> stale prices; rights action -> unsupported block on adjusted run
        frame = pd.DataFrame({
            "timestamp": pd.date_range("2026-01-05", periods=5),
            "symbol": ["ABC"] * 5,
            "open": [100.0, 100.0, 100.0, 100.0, 140.0],
            "high": [100.0, 100.0, 100.0, 100.0, 140.0],
            "low": [100.0, 100.0, 100.0, 100.0, 140.0],
            "close": [100.0, 100.0, 100.0, 100.0, 140.0],
            "volume": [0, 100, 100, 100, 100],
            "share_multiplier": [1.0, 1.0, 1.0, 1.0, 1.0],
            "dividend": [0.0, 0.0, 0.0, 0.0, 0.0],
            "action_type": ["none", "none", "rights", "none", "none"],
        })
        mapping = {k: k for k in [*data.FIELDS, "share_multiplier", "dividend", "action_type"]}
        meta = data.snapshot(frame, mapping, "abc.csv", "raw")
        self.assertGreaterEqual(meta["quality"]["stale_price_bars"], 3)
        self.assertEqual(meta["quality"]["zero_volume"], 1)
        self.assertEqual(meta["quality"]["unexplained_outliers"], 1)
        self.assertTrue(meta["has_unsupported_actions"])
        self.assertEqual(meta["quality"]["unsupported_actions"], 1)

        with TestClient(app) as client:
            res = client.post(
                "/api/runs",
                json={"dataset": meta["id"], "symbol": "ABC", "adjusted": True, "params": {"fast": 1, "slow": 2}},
            )
            self.assertEqual(res.status_code, 422)
            self.assertIn("Unsupported corporate actions", res.json()["detail"])

    def test_pit_future_rejection_and_historical_membership(self):
        bars = pd.DataFrame({
            "timestamp": ["2026-01-05T00:00:00+05:30", "2026-01-06T00:00:00+05:30"],
            "symbol": ["SBIN", "SBIN"],
            "open": [100.0, 101.0],
            "high": [102.0, 103.0],
            "low": [99.0, 100.0],
            "close": [101.0, 102.0],
            "volume": [1000, 1200],
            "available_at": ["2026-01-05T15:45:00+05:30", "2026-01-08T15:45:00+05:30"],
        })
        as_of_6 = query_bars_as_of(bars, "2026-01-06T16:00:00+05:30")
        self.assertEqual(len(as_of_6), 1)
        as_of_8 = query_bars_as_of(bars, "2026-01-08T16:00:00+05:30")
        self.assertEqual(len(as_of_8), 2)
        with self.assertRaisesRegex(ValueError, "Future observation"):
            query_bars_as_of(bars, "2026-01-06T16:00:00+05:30", requested_end="2026-01-07T16:00:00+05:30")

        intervals = [
            {
                "universe_id": "NIFTY200",
                "instrument_id": "NSE_EQ|OLD",
                "symbol": "OLDCO",
                "effective_from": "2024-01-01",
                "effective_to": "2024-06-30",
                "available_at": "2024-01-01T09:00:00+05:30",
                "source": "nse-circular",
                "is_member": True,
            },
            {
                "universe_id": "NIFTY200",
                "instrument_id": "NSE_EQ|NEW",
                "symbol": "NEWCO",
                "effective_from": "2024-07-01",
                "effective_to": None,
                "available_at": "2024-07-01T09:00:00+05:30",
                "source": "nse-circular",
                "is_member": True,
            },
        ]
        feb = resolve_membership_as_of(intervals, "2024-02-01T16:00:00+05:30", universe_id="NIFTY200")
        self.assertTrue(feb["pit_verified"])
        self.assertEqual([m["symbol"] for m in feb["members"]], ["OLDCO"])

        aug = resolve_membership_as_of(intervals, "2024-08-01T16:00:00+05:30", universe_id="NIFTY200")
        self.assertEqual([m["symbol"] for m in aug["members"]], ["NEWCO"])

        fallback = resolve_membership_as_of([], "2024-08-01T16:00:00+05:30", universe_id="NIFTY200", current_snapshot_fallback=["INFY"])
        self.assertFalse(fallback["pit_verified"])
        self.assertIn("SURVIVORSHIP BIAS WARNING", fallback["survivorship_warning"])

    def test_versioned_nse_calendar_and_gaps(self):
        cal = get_calendar("NSE_EQUITY_2026_V1")
        self.assertIn("2026-01-26", cal["holidays"])
        self.assertNotIn("2026-01-26", cal["sessions"])
        self.assertIn("2026-02-01", cal["sessions"])  # Budget Day Sunday special session
        self.assertIn("2026-11-08", cal["sessions"])  # Diwali Muhurat special session

        # 2026 bars skipping Jan 26 (Republic Day) -> 0 missing sessions under NSE_EQUITY_2026_V1
        frame = pd.DataFrame({
            "timestamp": ["2026-01-23", "2026-01-27"],
            "symbol": ["INFY", "INFY"],
            "open": [100.0, 101.0],
            "high": [102.0, 102.0],
            "low": [99.0, 100.0],
            "close": [101.0, 101.5],
            "volume": [1000, 1000],
        })
        meta = data.snapshot(frame, {k: k for k in data.FIELDS}, "jan26.csv", "raw", calendar_id="NSE_EQUITY_2026_V1")
        self.assertEqual(meta["quality"]["missing_symbol_sessions"], 0)
        self.assertEqual(meta["quality"]["calendar_hash"], BUILTIN_CALENDARS["NSE_EQUITY_2026_V1"]["version_hash"])

        # Uncovered year emits explicit warning instead of pretending NSE verification
        old_frame = frame.assign(timestamp=["2024-01-25", "2024-01-29"])
        old_meta = data.snapshot(old_frame, {k: k for k in data.FIELDS}, "old.csv", "raw")
        self.assertIsNotNone(old_meta["quality"]["calendar_warning"])

    def test_taxonomy_linkage_scope_and_capabilities(self):
        self.assertEqual(len(DEFAULT_TAXONOMY), 19)
        self.assertGreaterEqual(len(DEFAULT_LINKAGE_GRAPH), 8)
        register_instruments(
            [
                {"instrument_id": "NSE_EQ|IT1", "symbol": "TCS", "segment": "NSE_EQ", "sector": "IT", "industry": "IT Services"},
                {"instrument_id": "NSE_EQ|BK1", "symbol": "HDFCBANK", "segment": "NSE_EQ", "sector": "Banks", "industry": "Private Sector Bank"},
                {"instrument_id": "NSE_INDEX|NIFTY50", "symbol": "NIFTY50", "segment": "NSE_INDEX", "sector": "", "industry": ""},
            ],
            root=data.ROOT,
        )
        register_membership_intervals(
            [
                {
                    "universe_id": "NIFTY50",
                    "instrument_id": "NSE_EQ|IT1",
                    "symbol": "TCS",
                    "effective_from": "2024-01-01",
                    "effective_to": "2024-06-30",
                    "available_at": "2024-01-01T09:00:00+05:30",
                    "source": "test",
                },
                {
                    "universe_id": "NIFTY50",
                    "instrument_id": "NSE_EQ|BK1",
                    "symbol": "HDFCBANK",
                    "effective_from": "2024-01-01",
                    "effective_to": None,
                    "available_at": "2024-01-01T09:00:00+05:30",
                    "source": "test",
                },
            ],
            root=data.ROOT,
        )
        it_scope = resolve_scope(scope_type="SECTOR", as_of="2024-05-01T16:00:00+05:30", sectors=["IT"], root=data.ROOT)
        self.assertEqual([i["symbol"] for i in it_scope["instruments"]], ["TCS"])

        idx_early = resolve_scope(scope_type="INDEX_UNIVERSE", as_of="2024-05-01T16:00:00+05:30", universe_id="NIFTY50", root=data.ROOT)
        self.assertEqual([i["symbol"] for i in idx_early["instruments"]], ["HDFCBANK", "TCS"])
        idx_late = resolve_scope(scope_type="INDEX_UNIVERSE", as_of="2024-08-01T16:00:00+05:30", universe_id="NIFTY50", root=data.ROOT)
        self.assertEqual([i["symbol"] for i in idx_late["instruments"]], ["HDFCBANK"])

        idx_direct = resolve_scope(scope_type="SINGLE", as_of="2024-08-01T16:00:00+05:30", symbols=["NIFTY50"], tradeable_only=True, root=data.ROOT)
        self.assertEqual(idx_direct["instruments"], [])
        self.assertTrue(any("non-tradeable index" in w for w in idx_direct["warnings"]))

        caps = compute_capability_matrix(root=data.ROOT)
        by_key = {c["dataset_key"]: c for c in caps}
        self.assertEqual(by_key["fundamentals"]["status"], "NEEDS DATA")
        self.assertEqual(by_key["constituent_history"]["status"], "AVAILABLE")

    def test_synthetic_generator_determinism_and_labels(self):
        a = generate_synthetic_dataset(seed=42, periods=80, mode="planted_trend")
        b = generate_synthetic_dataset(seed=42, periods=80, mode="planted_trend")
        c = generate_synthetic_dataset(seed=99, periods=80, mode="null_random_walk")
        self.assertTrue(a["synthetic"])
        self.assertTrue(a["name"].startswith("SYNTHETIC"))
        pd.testing.assert_frame_equal(a["frame"], b["frame"])
        self.assertFalse(a["frame"]["close"].equals(c["frame"]["close"]))

    def test_job_queue_cancel_recovery_and_trial_persistence(self):
        # Restart recovery marks prior running/queued rows as failed
        with connect(data.ROOT) as db:
            db.execute(
                "INSERT INTO jobs VALUES ('orphan-1', 'backtest', 'running', 0.5, 'halfway', '{}', NULL, NULL, '2026-01-01', '2026-01-01')"
            )
        recovered = jobs.recover_interrupted_jobs(data.ROOT)
        self.assertEqual(recovered, 1)
        self.assertEqual(jobs.get_job("orphan-1", root=data.ROOT)["status"], "failed")

        # Cancelled job never reports succeeded or publishes result_id
        started = threading.Event()
        gate = threading.Event()

        def slow_worker(payload, cancel_ev, progress):
            started.set()
            gate.wait(timeout=2.0)
            if cancel_ev.is_set():
                raise InterruptedError("cancelled")
            return {"id": "should-not-publish"}

        job = jobs.submit_job("test_job", {"x": 1}, slow_worker, root=data.ROOT)
        self.assertTrue(started.wait(timeout=2.0))
        cancelled = jobs.cancel_job(job["job_id"], root=data.ROOT)
        gate.set()
        time.sleep(0.1)
        final = jobs.get_job(job["job_id"], root=data.ROOT)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(final["status"], "cancelled")
        self.assertIsNone(final["result_id"])

        # Persistent trial registry logs failed + succeeded attempts
        jobs.record_trial(config_id="cfg1", run_id=None, dataset_id="d1", strategy_id="MA", status="failed", error="boom", root=data.ROOT)
        jobs.record_trial(config_id="cfg1", run_id="r1", dataset_id="d1", strategy_id="MA", status="succeeded", root=data.ROOT)
        trials = jobs.list_trials(root=data.ROOT)
        self.assertEqual(trials["total_attempts"], 2)
        self.assertEqual(trials["effective_distinct_configs"], 1)

        # Kite Retry-After and secret redaction test (mocked HTTP, no external call)
        calls = {"n": 0}

        def fake_get(url, headers=None, params=None):
            calls["n"] += 1
            req = httpx.Request("GET", url)
            if calls["n"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, request=req)
            return httpx.Response(
                200,
                json={"data": {"candles": [["2026-01-05 00:00:00", 10, 11, 9, 10, 100, 0]]}},
                request=req,
            )

        with (
            patch.dict("os.environ", {"KITE_API_KEY": "SUPERKEY123", "KITE_ACCESS_TOKEN": "SECRETTOK999"}),
            patch("workstation.history.time.sleep", return_value=None),
            patch("httpx.Client.get", side_effect=fake_get),
        ):
            df = history.kite(408065, "INFY", "day", date(2026, 1, 5), date(2026, 1, 5))
            self.assertEqual(len(df), 1)
            self.assertEqual(calls["n"], 2)

        def fail_401(url, headers=None, params=None):
            req = httpx.Request("GET", url)
            return httpx.Response(401, request=req)

        with (
            patch.dict("os.environ", {"KITE_API_KEY": "SUPERKEY123", "KITE_ACCESS_TOKEN": "SECRETTOK999"}),
            patch("workstation.history.time.sleep", return_value=None),
            patch("httpx.Client.get", side_effect=fail_401),
        ):
            with self.assertRaises(ValueError) as ctx:
                history.kite(408066, "INFY", "day", date(2026, 1, 5), date(2026, 1, 5))
            self.assertNotIn("SECRETTOK999", str(ctx.exception))

    def test_p1_api_endpoints_and_nonfinite_rejection(self):
        with TestClient(app) as client:
            syn_res = client.post(
                "/api/datasets/synthetic",
                json={"seed": 123, "periods": 60, "mode": "planted_trend"},
            )
            self.assertEqual(syn_res.status_code, 200, syn_res.text)
            ds = syn_res.json()
            self.assertTrue(ds["synthetic"])
            # Real-only default hides synthetic; include_synthetic reveals it
            self.assertEqual(client.get("/api/datasets").json(), [])
            self.assertEqual(len(client.get("/api/datasets?include_synthetic=true").json()), 1)

            q = client.get(f"/api/datasets/{ds['id']}/quality")
            self.assertEqual(q.status_code, 200)
            self.assertIn("stale_price_bars", q.json()["quality"])

            as_of = client.get(
                f"/api/datasets/{ds['id']}/as-of",
                params={"decision_time": "2024-01-15T16:00:00+05:30"},
            )
            self.assertEqual(as_of.status_code, 200)
            self.assertGreater(as_of.json()["rows"], 0)
            future = client.get(
                f"/api/datasets/{ds['id']}/as-of",
                params={
                    "decision_time": "2024-01-15T16:00:00+05:30",
                    "requested_end": "2024-01-20T16:00:00+05:30",
                },
            )
            self.assertEqual(future.status_code, 422)

            self.assertEqual(len(client.get("/api/calendars").json()["calendars"]), 3)
            tax = client.get("/api/taxonomy").json()["sectors"]
            self.assertEqual(len(tax), 19)
            self.assertEqual(client.put("/api/taxonomy", json=tax).status_code, 200)
            edges = client.get("/api/linkage-graph").json()["edges"]
            self.assertEqual(client.put("/api/linkage-graph", json=edges).status_code, 200)

            caps = client.get(f"/api/capabilities?dataset_id={ds['id']}").json()["capabilities"]
            self.assertTrue(any(c["status"] == "NEEDS DATA" for c in caps))

            # Non-finite rejection at API boundary
            bad_run = client.post(
                "/api/runs",
                content=json.dumps({"dataset": ds["id"], "capital": 1e999}).replace("Infinity", "NaN"),
                headers={"Content-Type": "application/json"},
            )
            self.assertEqual(bad_run.status_code, 422)

            # Enqueue background job and poll until completion
            job = client.post(
                "/api/jobs/runs",
                json={"dataset": ds["id"], "symbol": "SYN_BANK_A", "params": {"fast": 2, "slow": 5}, "capital": 100000},
            )
            self.assertEqual(job.status_code, 200, job.text)
            job_id = job.json()["job_id"]
            state = None
            for _ in range(40):
                state = client.get(f"/api/jobs/{job_id}").json()
                if state["status"] in ("succeeded", "failed", "cancelled"):
                    break
                time.sleep(0.05)
            self.assertEqual(state["status"], "succeeded", state)
            self.assertIsNotNone(state["result_id"])

            trials = client.get("/api/trials").json()
            self.assertGreaterEqual(trials["total_attempts"], 1)
