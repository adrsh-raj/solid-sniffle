"""P0 regression tests: cash-vs-derivatives repair, PIT availability/revisions, historical membership, and S14 OI consistency."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from workstation import data
from workstation.api import app
from workstation.data_layer.downloader import (
    compute_macro_availability_ist,
    repair_legacy_macro_timestamps,
    sync_nse_aux_archives_and_reconcile,
)
from workstation.data_layer.market_store import assemble_scope_dataset, quarantine_and_save_market_bars
from workstation.data_layer.pit import query_bars_as_of, resolve_membership_as_of
from workstation.data_layer.flows import (
    ingest_fii_dii_cash_report,
    migrate_legacy_fii_dii_flows,
    parse_fii_dii_cash_csv,
    parse_nse_fao_participant_oi,
    rebuild_auxiliary_capabilities,
    upsert_participant_positions,
)
from workstation.data_layer.reference import (
    compute_capability_matrix,
    register_instruments,
    register_membership_intervals,
)
from workstation.data_layer.store import connect
from workstation.ic.governance import build_and_save_dossier, record_ic_decision
from workstation.ic.memo import export_ic_memo_html
from workstation.signals.registry import get_strategy_plugin


class P0CashVsDerivativesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_fao_participant_oi_units_nulls_and_rejection(self):
        # 1. Valid fixture: FII long 100, short 60 -> +40 contracts and ZERO cash rows
        csv_ok = (
            '"Participant wise Open Interest (no. of contracts) as on Dec 01, 2026",,,\n'
            "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\n"
            "Client,200,150,10,10\n"
            "DII,50,80,-,20\n"
            "FII,100,60,300,250\n"
            "Pro,40,40,10,10\n"
        ).encode()
        recs = parse_nse_fao_participant_oi(
            csv_ok,
            "2026-12-01",
            available_at="2026-12-01T18:30:00+05:30",
        )
        upsert_participant_positions(recs, root=data.ROOT)
        rebuild_auxiliary_capabilities(root=data.ROOT)

        with connect(data.ROOT) as db:
            fii_idx = db.execute(
                "SELECT long_contracts, short_contracts, net_contracts, unit FROM fno_participant_positions WHERE session_date='2026-12-01' AND participant='FII' AND instrument_category='FUTURE_INDEX'"
            ).fetchone()
            dii_stk = db.execute(
                "SELECT long_contracts, short_contracts, net_contracts FROM fno_participant_positions WHERE session_date='2026-12-01' AND participant='DII' AND instrument_category='FUTURE_STOCK'"
            ).fetchone()
            cash_cnt = db.execute("SELECT count(*) FROM fii_dii_cash_flows").fetchone()[0]
            legacy_cnt = db.execute("SELECT count(*) FROM fii_dii_flows").fetchone()[0]
        self.assertEqual(fii_idx, (100.0, 60.0, 40.0, "contracts"))
        # Missing cell '-' must stay NULL, never 0.0
        self.assertIsNone(dii_stk[0])
        self.assertEqual(dii_stk[1], 20.0)
        self.assertIsNone(dii_stk[2])
        self.assertEqual(cash_cnt, 0)
        self.assertEqual(legacy_cnt, 0)

        # 2. Separate cash report: buys 120.50, sells 100.00 -> +20.50 crore; negative net & mixed venues coexist
        cash_rows = [
            {
                "session_date": "2026-12-01",
                "venue_scope": "NSE_ONLY",
                "investor_category": "FII",
                "gross_buy_cr": 120.50,
                "gross_sell_cr": 100.00,
                "provisional_status": "provisional",
                "frequency": "daily",
                "source": "nse_cash_activity",
                "release_evidence": "exchange_provisional_eod",
                "available_at": "2026-12-01T18:30:00+05:30",
            },
            {
                "session_date": "2026-12-01",
                "venue_scope": "NSE_ONLY",
                "investor_category": "DII",
                "gross_buy_cr": 80.00,
                "gross_sell_cr": 115.25,
                "provisional_status": "provisional",
                "frequency": "daily",
                "source": "nse_cash_activity",
                "release_evidence": "exchange_provisional_eod",
                "available_at": "2026-12-01T18:30:00+05:30",
            },
            {
                "session_date": "2026-12-01",
                "venue_scope": "NSE_BSE_MSEI_COMBINED",
                "investor_category": "FII",
                "gross_buy_cr": 150.00,
                "gross_sell_cr": 130.00,
                "provisional_status": "final",
                "frequency": "daily",
                "source": "nsdl_combined_cash",
                "release_evidence": "exchange_final_eod",
                "available_at": "2026-12-01T19:00:00+05:30",
            },
        ]
        res_cash = ingest_fii_dii_cash_report(cash_rows, root=data.ROOT)
        self.assertEqual(res_cash["rows_saved"], 3)

        with connect(data.ROOT) as db:
            nse_fii = db.execute(
                "SELECT gross_buy_cr, gross_sell_cr, net_cr, scale, provisional_status FROM fii_dii_cash_flows WHERE session_date='2026-12-01' AND venue_scope='NSE_ONLY' AND investor_category='FII'"
            ).fetchone()
            nse_dii = db.execute(
                "SELECT net_cr FROM fii_dii_cash_flows WHERE session_date='2026-12-01' AND venue_scope='NSE_ONLY' AND investor_category='DII'"
            ).fetchone()
            comb_fii = db.execute(
                "SELECT net_cr, provisional_status FROM fii_dii_cash_flows WHERE session_date='2026-12-01' AND venue_scope='NSE_BSE_MSEI_COMBINED' AND investor_category='FII'"
            ).fetchone()
            part_cnt = db.execute("SELECT count(*) FROM fno_participant_positions").fetchone()[0]
        self.assertEqual(nse_fii, (120.50, 100.0, 20.50, "crore", "provisional"))
        self.assertEqual(nse_dii[0], -35.25)
        self.assertEqual(comb_fii, (20.0, "final"))
        self.assertGreater(part_cnt, 0)

        # 3. Missing DII row or missing required columns -> rejected instead of writing zero
        csv_missing_dii = (
            "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\n"
            "FII,100,60,10,5\n"
        ).encode()
        with self.assertRaisesRegex(ValueError, "missing required participant"):
            parse_nse_fao_participant_oi(csv_missing_dii, "2026-12-02")

        csv_missing_col = (
            "Client Type,Future Index Long,Future Stock Long,Future Stock Short\n"
            "FII,100,10,5\n"
            "DII,50,10,5\n"
        ).encode()
        with self.assertRaisesRegex(ValueError, "missing required"):
            parse_nse_fao_participant_oi(csv_missing_col, "2026-12-02")

        # 4. Duplicate date in single cash report rejected
        with self.assertRaisesRegex(ValueError, "Duplicate cash observation"):
            ingest_fii_dii_cash_report([cash_rows[0], cash_rows[0]], root=data.ROOT)

    def test_migration_dry_run_idempotency_preserved_cash_and_superseded_runs(self):
        # Seed cached raw fao_participant_oi CSV for 2026-12-01
        raw_nse = data.ROOT / "market" / "raw" / "nse"
        raw_nse.mkdir(parents=True, exist_ok=True)
        (raw_nse / "fao_participant_oi_01122026.csv").write_text(
            "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\n"
            "DII,500,800,1000,2000\n"
            "FII,100,60,300,250\n",
            encoding="utf-8",
        )
        with connect(data.ROOT) as db:
            # Corrupted legacy row + shared-date genuine cash row + ambiguous row
            db.execute(
                "INSERT INTO fii_dii_flows VALUES ('2026-12-01', 90.0, -1300.0, 100.0, 60.0, 300.0, 250.0, '2026-12-01T18:30:00+05:30', 'nse_fao_participant_oi')"
            )
            db.execute(
                "INSERT INTO fii_dii_flows VALUES ('2026-12-02', 450.25, -120.0, NULL, NULL, NULL, NULL, '2026-12-02T18:30:00+05:30', 'nse_official_cash_backfill')"
            )
            db.execute(
                "INSERT INTO fii_dii_flows VALUES ('2026-12-03', 12.0, 5.0, NULL, NULL, NULL, NULL, '2026-12-03T18:30:00+05:30', '')"
            )
            # Stale registry claiming VERIFIED / AVAILABLE
            db.execute(
                "INSERT OR REPLACE INTO dataset_capabilities VALUES ('fii_dii', 'AVAILABLE', '{\"available\": true, \"source\": \"nse_fao_participant_oi\"}', '2026-12-01T18:30:00+05:30', '2026-12-01', '2026-12-01', 'VERIFIED', '2026-12-01T18:30:00+05:30')"
            )
            db.execute(
                "INSERT OR REPLACE INTO reference_configs VALUES ('optional_datasets', '{\"fii_dii\": {\"available\": true}}', '2026-12-01T18:30:00+05:30')"
            )
            # Affected historical S18 run
            fake_run = {"id": "run_s18_old", "config": {"strategy": "S18", "dataset": "a" * 64}, "metrics": {"net_pnl": 1000.0}, "provenance": {"badges": ["HISTORICAL RESEARCH"]}}
            db.execute("INSERT INTO runs VALUES ('run_s18_old', ?)", [json.dumps(fake_run)])
            db.execute("CREATE TABLE IF NOT EXISTS run_summaries (id VARCHAR PRIMARY KEY, is_member BOOLEAN, summary_json VARCHAR)")
            db.execute(
                "INSERT INTO run_summaries VALUES ('run_s18_old', FALSE, ?)",
                [json.dumps({"id": "run_s18_old", "strategy": "S18", "metrics": {"net_pnl": 1000.0}, "provenance": {}})],
            )

        dry = migrate_legacy_fii_dii_flows(dry_run=True, root=data.ROOT)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["before_fii_dii_flows_count"], 3)
        self.assertEqual(dry["to_migrate_dates"], 1)
        self.assertEqual(dry["raw_csv_recovered_dates"], 1)
        self.assertEqual(dry["preserved_cash_rows"], 1)
        self.assertEqual(len(dry["ambiguous_rows"]), 1)
        self.assertEqual(dry["s18_runs_to_mark_superseded"], 1)
        # Dry run must leave DB untouched
        with connect(data.ROOT) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM fii_dii_flows").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM fno_participant_positions").fetchone()[0], 0)

        # Execute migration and verify idempotency on second run
        m1 = migrate_legacy_fii_dii_flows(dry_run=False, root=data.ROOT)
        self.assertEqual(m1["migrated_dates"], 1)
        self.assertEqual(m1["after_fii_dii_flows_count"], 2)  # Preserved cash + ambiguous row
        self.assertGreaterEqual(m1["after_fno_participant_positions_count"], 4)
        self.assertEqual(m1["superseded_audit"]["runs_marked_superseded"], 1)

        m2 = migrate_legacy_fii_dii_flows(dry_run=False, root=data.ROOT)
        self.assertEqual(m2["migrated_dates"], 0)
        self.assertEqual(m2["after_fii_dii_flows_count"], m1["after_fii_dii_flows_count"])
        self.assertEqual(m2["after_fno_participant_positions_count"], m1["after_fno_participant_positions_count"])

        with connect(data.ROOT) as db:
            run_obj = json.loads(db.execute("SELECT result FROM runs WHERE id='run_s18_old'").fetchone()[0])
            self.assertTrue(run_obj["superseded"])
            self.assertIn("SUPERSEDED", run_obj["provenance"]["badges"])

        # Now delete the preserved cash row and rebuild capabilities -> old VERIFIED registry must flip to NEEDS DATA!
        with connect(data.ROOT) as db:
            db.execute("DELETE FROM fii_dii_flows")
        rebuild_auxiliary_capabilities(root=data.ROOT)
        caps = {c["dataset_key"]: c for c in compute_capability_matrix(root=data.ROOT)}
        self.assertEqual(caps["fii_dii"]["status"], "NEEDS DATA")
        self.assertEqual(caps["fno_participant_oi"]["status"], "AVAILABLE")

    def test_s18_rejects_monthly_reference_and_stale_or_out_of_range_cash(self):
        dates = pd.bdate_range("2025-01-01", periods=60, tz="Asia/Kolkata")
        bars = pd.DataFrame({
            "timestamp": dates,
            "symbol": "NIFTYBEES",
            "instrument_id": "NSE_EQ|NIFTYBEES",
            "open": 250.0 + np.arange(60) * 0.2,
            "high": 252.0 + np.arange(60) * 0.2,
            "low": 249.0 + np.arange(60) * 0.2,
            "close": 251.0 + np.arange(60) * 0.2,
            "volume": 500000.0,
        })
        s18 = get_strategy_plugin("S18")

        # 1. Monthly Moneycontrol cash cannot populate daily S18
        monthly_fd = pd.DataFrame({
            "date": pd.date_range("2024-01-01", periods=30, freq="MS"),
            "available_at": pd.date_range("2024-02-01", periods=30, freq="MS", tz="Asia/Kolkata"),
            "fii_net_cr": np.linspace(-5000.0, 5000.0, 30),
            "dii_net_cr": np.linspace(4000.0, 8000.0, 30),
            "frequency": "monthly",
            "quality_disposition": "REFERENCE_ONLY",
        })
        av_mon = s18.check_data_availability(bars, {"fii_dii": monthly_fd})
        self.assertFalse(av_mon["available"])
        self.assertIn("NEEDS DATA", av_mon["data_status"])
        res_mon = s18.transform(bars, optional_data={"fii_dii": monthly_fd})
        self.assertFalse(res_mon["available"])

        # 2. Daily cash outside run period -> NEEDS DATA
        out_fd = pd.DataFrame({
            "date": pd.bdate_range("2026-09-01", periods=40),
            "available_at": pd.bdate_range("2026-09-01", periods=40, tz="Asia/Kolkata") + pd.Timedelta(hours=18),
            "fii_net_cr": np.ones(40) * 100.0,
            "dii_net_cr": np.ones(40) * 50.0,
            "frequency": "daily",
        })
        self.assertFalse(s18.check_data_availability(bars, {"fii_dii": out_fd})["available"])

        # 3. Single stale release (not repeated 20 times!) -> blocked / NaN
        stale_fd = pd.DataFrame({
            "date": [dates[0]],
            "available_at": [dates[0] + pd.Timedelta(hours=18)],
            "fii_net_cr": [500.0],
            "dii_net_cr": [200.0],
            "frequency": "daily",
        })
        self.assertFalse(s18.check_data_availability(bars, {"fii_dii": stale_fd})["available"])

        # 4. Sync NSE aux archive with cached fao_participant_oi -> fii_dii stays NEEDS DATA, S18 blocked via API!
        raw_nse = data.ROOT / "market" / "raw" / "nse"
        raw_nse.mkdir(parents=True, exist_ok=True)
        (raw_nse / "fao_participant_oi_01122026.csv").write_text(
            "Client Type,Future Index Long,Future Index Short,Future Stock Long,Future Stock Short\n"
            "DII,500,800,1000,2000\n"
            "FII,100,60,300,250\n",
            encoding="utf-8",
        )
        import httpx
        from unittest.mock import patch

        class _Offline404Client:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def get(self, url, **kw):
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("workstation.data_layer.downloader.httpx.Client", _Offline404Client):
            sync_res = sync_nse_aux_archives_and_reconcile(sample_dates=["2026-12-01"], root=data.ROOT)
        self.assertEqual(sync_res["fii_dii_days"], 0)
        self.assertEqual(sync_res["participant_oi_sessions"], 1)

        with TestClient(app) as client:
            syn = client.post("/api/datasets/synthetic", json={"seed": 19, "periods": 60, "mode": "planted_trend"}).json()
            caps = {c["dataset_key"]: c for c in client.get(f"/api/capabilities?dataset_id={syn['id']}").json()["capabilities"]}
            self.assertEqual(caps["fii_dii"]["status"], "NEEDS DATA")
            self.assertEqual(caps["fno_participant_oi"]["status"], "AVAILABLE")
            run_s18 = client.post("/api/runs", json={"dataset": syn["id"], "strategy": "S18", "params": {}})
            self.assertEqual(run_s18.status_code, 422)
            self.assertIn("NEEDS DATA", run_s18.json()["detail"])


class P0TimingAndRevisionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_query_bars_as_of_mixed_offsets_missing_and_future_preservation(self):
        bars = pd.DataFrame({
            "timestamp": [
                "2026-01-05T15:30:00+05:30",
                "2026-01-06T15:30:00+05:30",
                "2026-01-07T15:30:00+05:30",
                "2026-01-08T15:30:00",  # Naive local IST
            ],
            "symbol": ["INFY"] * 4,
            "open": [100.0, 101.0, 102.0, 103.0],
            "high": [101.0, 102.0, 103.0, 104.0],
            "low": [99.0, 100.0, 101.0, 102.0],
            "close": [100.5, 101.5, 102.5, 103.5],
            "volume": [1000, 1000, 1000, 1000],
            "available_at": [
                "2026-01-05T10:00:00Z",          # 15:30 IST on Jan 5
                "2026-01-12T10:00:00-05:00",     # Known future release (Jan 12 20:30 IST)!
                None,                            # Missing available_at!
                "2026-01-08T15:30:00",           # Naive IST -> 15:30 IST on Jan 8
            ],
        })
        # Even when row 2 has missing available_at, row 1's known future release MUST NOT be overwritten by ingested_at!
        res_non_strict = query_bars_as_of(
            bars,
            "2026-01-09T16:00:00+05:30",
            ingested_at="2026-01-09T09:00:00+05:30",
            strict_replay=False,
        )
        # Rows 0, 2 (fallback Jan 9 09:00), 3 included; Row 1 (Jan 12) MUST remain excluded!
        self.assertEqual(len(res_non_strict), 3)
        self.assertNotIn("2026-01-06T15:30:00+05:30", res_non_strict["timestamp"].tolist())

        # In strict replay, missing available_at (row 2) is also excluded!
        res_strict = query_bars_as_of(
            bars,
            "2026-01-09T16:00:00+05:30",
            ingested_at="2026-01-09T09:00:00+05:30",
            strict_replay=True,
        )
        self.assertEqual(len(res_strict), 2)
        self.assertEqual(res_strict["timestamp"].tolist(), ["2026-01-05T15:30:00+05:30", "2026-01-08T15:30:00"])

    def test_foreign_macro_timezone_and_legacy_repair(self):
        from datetime import datetime, timezone

        # US 2026-12-08 NYMEX 17:00 EST close -> 2026-12-09 03:30 IST (NOT 2026-12-08 18:00 IST!)
        fetched_dt = datetime(2026, 12, 9, 16, 13, 0, tzinfo=timezone.utc)  # 21:43 IST on Dec 9
        av_dec8, settled8 = compute_macro_availability_ist("2026-12-08", source_tz="America/New_York", close_hour=17, close_minute=0, fetched_at_dt=fetched_dt)
        self.assertTrue(settled8)
        self.assertEqual(av_dec8, "2026-12-09T03:30:00+05:30")

        # 2026-12-09 NY bar fetched at 21:43 IST on Dec 9 is NOT settled yet -> excluded!
        av_dec9, settled9 = compute_macro_availability_ist("2026-12-09", source_tz="America/New_York", close_hour=17, close_minute=0, fetched_at_dt=fetched_dt)
        self.assertFalse(settled9)
        self.assertIsNone(av_dec9)

        # Legacy macro repair fixes 18:00 IST and removes incomplete Dec 9 bar
        raw_macro = data.ROOT / "market" / "raw" / "macro"
        raw_macro.mkdir(parents=True, exist_ok=True)
        (raw_macro / "yahoo_gold.json").write_text(
            json.dumps({"chart": {"result": [{"meta": {"regularMarketTime": int(fetched_dt.timestamp())}}]}}),
            encoding="utf-8",
        )
        with connect(data.ROOT) as db:
            db.execute("INSERT INTO macro_series VALUES ('GOLD', '2026-12-08', 2650.0, '2026-12-08T18:00:00+05:30', 'Yahoo')")
            db.execute("INSERT INTO macro_series VALUES ('GOLD', '2026-12-09', 2660.0, '2026-12-09T18:00:00+05:30', 'Yahoo')")
        rep = repair_legacy_macro_timestamps(dry_run=False, root=data.ROOT)
        self.assertEqual(rep["timestamps_repaired"], 1)
        self.assertEqual(rep["incomplete_intraday_rows_removed"], 1)
        with connect(data.ROOT) as db:
            rem = db.execute("SELECT date, available_at FROM macro_series WHERE series_id='GOLD'").fetchall()
        self.assertEqual(rem, [("2026-12-08", "2026-12-09T03:30:00+05:30")])

    def test_s17_jan_in_feb_revisions_same_day_split_times_and_no_stale_repeat(self):
        # 80 daily bars spanning Jan 2025 .. Apr 2025
        dates = pd.bdate_range("2025-01-01", periods=80, tz="Asia/Kolkata")
        rng = np.random.default_rng(17)
        rows = []
        for sym, sec in [("IT_A", "IT"), ("IT_B", "IT"), ("BANK_A", "Banks"), ("BANK_B", "Banks")]:
            px = 100.0
            for dt in dates:
                px = max(10.0, px * float(np.exp(rng.normal(0.0005, 0.01))))
                rows.append({
                    "timestamp": dt,
                    "symbol": sym,
                    "instrument_id": f"NSE_EQ|{sym}",
                    "sector": sec,
                    "open": px * 0.995,
                    "high": px * 1.01,
                    "low": px * 0.99,
                    "close": px,
                    "volume": 50000.0,
                })
        bars = pd.DataFrame(rows)

        # Build two daily macro series + a delayed/revised series:
        # Series FAST_AM releases at 10:00 IST on same day; Series LATE_PM releases at 19:00 IST on same day (visible next day!).
        macro_base_rows = []
        for idx, dt in enumerate(dates):
            d_str = dt.date().isoformat()
            macro_base_rows.append({
                "timestamp": d_str,
                "series_id": "FAST_AM",
                "value": 80.0 + idx * 0.1 + float(rng.normal(0, 0.3)),
                "available_at": f"{d_str}T10:00:00+05:30",
                "frequency": "daily",
                "unit": "",
            })
            macro_base_rows.append({
                "timestamp": d_str,
                "series_id": "LATE_PM",
                "value": 5.0 + idx * 0.02 + float(rng.normal(0, 0.1)),
                "available_at": f"{d_str}T19:00:00+05:30",
                "frequency": "daily",
                "unit": "percent",
            })

        # Add January observation (2025-01-01) released in February (2025-02-10) + later March revision (2025-03-10)
        jan_obs_feb_release = {
            "timestamp": "2025-01-01",
            "series_id": "FAST_AM",
            "value": 999.0,  # Huge spike in Jan obs, but NOT published until Feb 10!
            "available_at": "2025-02-10T10:00:00+05:30",
            "frequency": "daily",
            "unit": "",
        }
        mar_revision = {
            "timestamp": "2025-02-14",
            "series_id": "FAST_AM",
            "value": 250.0,
            "available_at": "2025-03-10T10:00:00+05:30",
            "frequency": "daily",
            "unit": "",
        }

        s17 = get_strategy_plugin("S17")
        res_clean = s17.transform(bars, {"reg_window": 30, "mom_window": 10}, optional_data={"macro": pd.DataFrame(macro_base_rows)})
        res_with_delayed_and_rev = s17.transform(
            bars,
            {"reg_window": 30, "mom_window": 10},
            optional_data={"macro": pd.DataFrame(macro_base_rows + [jan_obs_feb_release, mar_revision])},
        )
        self.assertTrue(res_clean["available"] and res_with_delayed_and_rev["available"])

        # Before Feb 10, signals MUST be bit-for-bit identical (January strategy sees neither Feb release nor Mar revision!)
        jan_cutoff = pd.Timestamp("2025-02-07T23:59:59+05:30")
        s_a = res_clean["signals"].loc[res_clean["signals"]["timestamp"] <= jan_cutoff, "raw_score"].reset_index(drop=True)
        s_b = res_with_delayed_and_rev["signals"].loc[res_with_delayed_and_rev["signals"]["timestamp"] <= jan_cutoff, "raw_score"].reset_index(drop=True)
        pd.testing.assert_series_equal(s_a, s_b)

        # After Mar 10, the March revision takes effect cleanly (later scores differ from unrevised)
        late_cut = pd.Timestamp("2025-03-12T00:00:00+05:30")
        l_a = res_clean["signals"].loc[res_clean["signals"]["timestamp"] >= late_cut, "raw_score"].dropna().reset_index(drop=True)
        l_b = res_with_delayed_and_rev["signals"].loc[res_with_delayed_and_rev["signals"]["timestamp"] >= late_cut, "raw_score"].dropna().reset_index(drop=True)
        self.assertFalse(l_a.equals(l_b))

        # Verify LATE_PM (19:00 IST) did NOT leak into same-day 15:30 decision when only 14 days released before cutoff
        only_late = pd.DataFrame([
            {"timestamp": d.date().isoformat(), "series_id": "LATE_PM", "value": 6.0 + i * 0.05, "available_at": f"{d.date().isoformat()}T19:00:00+05:30", "frequency": "daily"}
            for i, d in enumerate(dates[:15])
        ])
        # Over full 80-day bars, 15 releases stop early -> stale -> must NOT masquerade as 80 daily releases!
        self.assertFalse(s17.check_data_availability(bars, {"macro": only_late})["available"])


class P0HistoricalMembershipAndDelistingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_root = data.ROOT
        data.ROOT = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(setattr, data, "ROOT", self.orig_root)

    def test_resolver_edge_cases_gaps_overlaps_contradictions_and_empty_partial(self):
        # Empty intervals with relevant universe or zero matching members at date MUST return pit_verified=False
        intervals = [
            {
                "universe_id": "NIFTY50",
                "instrument_id": "NSE_EQ|A",
                "symbol": "STKA",
                "effective_from": "2025-02-01",
                "effective_to": "2025-02-28",
                "available_at": "2025-01-25T09:00:00+05:30",
                "listing_date": "2025-01-15",
                "delisting_date": "2025-03-15",
                "source": "nse_circular_001",
                "is_member": True,
            },
            {
                "universe_id": "NIFTY50",
                "instrument_id": "NSE_EQ|B",
                "symbol": "STKB",
                "effective_from": "2025-03-01",
                "effective_to": None,
                "available_at": "2025-03-05T09:00:00+05:30",  # Effective Mar 1, but NOT published until Mar 5!
                "source": "nse_circular_002",
                "is_member": True,
            },
        ]
        # 1. Pre-listing & announced-but-not-yet-effective (Jan 26: avail Jan 25, effective Feb 1 -> 0 members -> NOT verified!)
        jan26 = resolve_membership_as_of(intervals, "2025-01-26T15:30:00+05:30", universe_id="NIFTY50")
        self.assertFalse(jan26["pit_verified"])
        self.assertEqual(jan26["coverage_status"], "MISSING_COVERAGE")
        self.assertEqual(jan26["members"], [])

        # 2. Effective & published on Feb 10 -> verified A
        feb10 = resolve_membership_as_of(intervals, "2025-02-10T15:30:00+05:30", universe_id="NIFTY50")
        self.assertTrue(feb10["pit_verified"])
        self.assertEqual([m["symbol"] for m in feb10["members"]], ["STKA"])

        # 3. After removal & gap before STKB published (Mar 3: STKA expired Feb 28; STKB not published until Mar 5)
        mar03 = resolve_membership_as_of(intervals, "2025-03-03T15:30:00+05:30", universe_id="NIFTY50")
        self.assertFalse(mar03["pit_verified"])
        self.assertEqual(mar03["coverage_status"], "MISSING_COVERAGE")

        # 4. After STKB published (Mar 6) + partial roster check (expect 2, got 1 -> PARTIAL_ROSTER)
        mar06 = resolve_membership_as_of(intervals, "2025-03-06T15:30:00+05:30", universe_id="NIFTY50", expected_count=2)
        self.assertFalse(mar06["pit_verified"])
        self.assertEqual(mar06["coverage_status"], "PARTIAL_ROSTER")

        # 5. Overlapping intervals for same instrument
        overlap_ivs = intervals + [
            {
                "universe_id": "NIFTY50",
                "instrument_id": "NSE_EQ|A",
                "symbol": "STKA",
                "effective_from": "2025-02-10",
                "effective_to": "2025-02-20",
                "available_at": "2025-02-10T09:00:00+05:30",
                "source": "nse_circular_dup",
                "is_member": True,
            }
        ]
        ov = resolve_membership_as_of(overlap_ivs, "2025-02-15T15:30:00+05:30", universe_id="NIFTY50")
        self.assertFalse(ov["pit_verified"])
        self.assertEqual(ov["coverage_status"], "OVERLAPPING_INTERVALS")

        # 6. Contradictory membership (is_member=True and is_member=False simultaneously)
        contra_ivs = intervals + [
            {
                "universe_id": "NIFTY50",
                "instrument_id": "NSE_EQ|A",
                "symbol": "STKA",
                "effective_from": "2025-02-01",
                "effective_to": "2025-02-28",
                "available_at": "2025-02-05T09:00:00+05:30",
                "source": "nse_circular_err",
                "is_member": False,
            }
        ]
        ct = resolve_membership_as_of(contra_ivs, "2025-02-15T15:30:00+05:30", universe_id="NIFTY50")
        self.assertFalse(ct["pit_verified"])
        self.assertEqual(ct["coverage_status"], "CONTRADICTORY_INTERVALS")

    def _seed_pit_abc_universe(self, root: Path, *, include_delisted: bool = False, terminal_cash: float | None = None):
        with connect(root) as db:
            inst_rows = [
                ("NSE_EQ|A", "INE0001", "STKA", "Stock A", "NSE", "NSE_EQ", "EQ", "NSE_EQ|A", "IT", "IT Services", "IT", "LARGE_CAP", 0.05, 1, None, True, "2020-01-01", None, "2020-01-01", "[]", "test", "v1", "2025-01-01"),
                ("NSE_EQ|B", "INE0002", "STKB", "Stock B", "NSE", "NSE_EQ", "EQ", "NSE_EQ|B", "Banks", "Banks", "Banks", "LARGE_CAP", 0.05, 1, None, True, "2020-01-01", None, "2020-01-01", "[]", "test", "v1", "2025-01-01"),
                ("NSE_EQ|C", "INE0003", "STKC", "Stock C", "NSE", "NSE_EQ", "EQ", "NSE_EQ|C", "Auto", "Auto", "Auto", "LARGE_CAP", 0.05, 1, None, True, "2020-01-01", None, "2020-01-01", "[]", "test", "v1", "2025-01-01"),
            ]
            if include_delisted:
                inst_rows.append(
                    ("NSE_EQ|D", "INE0004", "STKD", "Stock D Delist", "NSE", "NSE_EQ", "EQ", "NSE_EQ|D", "IT", "IT Services", "IT", "LARGE_CAP", 0.05, 1, None, False, "2020-01-01", "2025-02-14", "2020-01-01", "[]", "test", "v1", "2025-01-01")
                )
            for row in inst_rows:
                db.execute("INSERT OR REPLACE INTO instrument_master VALUES (" + ",".join(["?"] * 23) + ")", list(row))
            if include_delisted and terminal_cash is not None:
                db.execute(
                    "INSERT OR REPLACE INTO corporate_actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    ["NSE_EQ|D", "STKD", "2025-02-14", "2025-02-14T15:30:00+05:30", "DELISTING", 1.0, float(terminal_cash), True, None, "nse_delist_notice"],
                )

        register_instruments(
            [
                {"instrument_id": "NSE_EQ|A", "symbol": "STKA", "sector": "IT"},
                {"instrument_id": "NSE_EQ|B", "symbol": "STKB", "sector": "Banks"},
                {"instrument_id": "NSE_EQ|C", "symbol": "STKC", "sector": "Auto"},
            ]
            + ([{"instrument_id": "NSE_EQ|D", "symbol": "STKD", "sector": "IT"}] if include_delisted else []),
            root=root,
        )
        # A leaves after Feb 14; B enters on Feb 17; C persists Jan 1..Apr 15
        ivs = [
            {"universe_id": "NIFTY50", "instrument_id": "NSE_EQ|A", "symbol": "STKA", "effective_from": "2025-01-01", "effective_to": "2025-02-14", "available_at": "2025-01-01T09:00:00+05:30", "source": "nse_official_pit", "is_member": True},
            {"universe_id": "NIFTY50", "instrument_id": "NSE_EQ|B", "symbol": "STKB", "effective_from": "2025-02-17", "effective_to": None, "available_at": "2025-02-14T18:00:00+05:30", "source": "nse_official_pit", "is_member": True},
            {"universe_id": "NIFTY50", "instrument_id": "NSE_EQ|C", "symbol": "STKC", "effective_from": "2025-01-01", "effective_to": None, "available_at": "2025-01-01T09:00:00+05:30", "source": "nse_official_pit", "is_member": True},
        ]
        if include_delisted:
            ivs.append(
                {"universe_id": "NIFTY50", "instrument_id": "NSE_EQ|D", "symbol": "STKD", "effective_from": "2025-01-01", "effective_to": "2025-02-14", "available_at": "2025-01-01T09:00:00+05:30", "source": "nse_official_pit", "is_member": True}
            )
        register_membership_intervals(ivs, root=root)

        dates = pd.bdate_range("2025-01-01", "2025-04-15", tz="Asia/Kolkata")
        bar_rows = []
        # A uptrends Jan->Feb14 then falls; B rises throughout; C steadily trends up; D halts/delists after Feb 14!
        for sym, iid in [("STKA", "NSE_EQ|A"), ("STKB", "NSE_EQ|B"), ("STKC", "NSE_EQ|C")] + ([("STKD", "NSE_EQ|D")] if include_delisted else []):
            px = 100.0
            for idx, dt in enumerate(dates):
                if sym == "STKD" and dt.date().isoformat() > "2025-02-14":
                    continue
                drift = 0.008 if (sym in ("STKB", "STKC", "STKD") or dt.date().isoformat() <= "2025-02-14") else -0.005
                op = px
                cl = px * (1.0 + drift)
                hi = max(op, cl) * 1.004
                lo = min(op, cl) * 0.996
                px = cl
                bar_rows.append([iid, sym, dt.isoformat(), round(op, 4), round(hi, 4), round(lo, 4), round(cl, 4), 100000.0, 0.0])

        df = pd.DataFrame(bar_rows, columns=["instrument_id", "symbol", "timestamp", "open", "high", "low", "close", "volume", "oi"])
        quarantine_and_save_market_bars(df, exchange="NSE", segment="NSE_EQ", timeframe="1d", adjustment="vendor-adjusted", source="test_abc", root=root)
        # Seed verified calendar for 2025 via canonical helper
        from workstation.data_layer.calendar import import_authoritative_calendar

        cal_csv = ("session_date\n" + "\n".join(d.date().isoformat() for d in dates)).encode("utf-8")
        import_authoritative_calendar(
            cal_csv,
            "nse_2025.csv",
            calendar_id="NSE_EQUITY_2025_V1",
            exchange="NSE",
            market_segment="NSE_EQ",
            source_reference="test_seed_2025",
            coverage_start="2025-01-01",
            coverage_end="2025-12-31",
            verification_status="VERIFIED",
            root=root,
        )

    def test_abc_rebalance_no_early_b_order_separate_warmup_and_distinct_dataset_ids(self):
        self._seed_pit_abc_universe(data.ROOT)
        # 1. With allow_pre_entry_warmup=False: B has NO pre-entry bars before Feb 17; warmup warnings do NOT pollute survivorship_warning
        asm_no_wu = assemble_scope_dataset(
            scope_type="NIFTY_50",
            universe_id="NIFTY50",
            universe_policy="HISTORICAL_PIT",
            allow_pre_entry_warmup=False,
            warmup_bars=45,
            start_date="2025-01-01",
            end_date="2025-04-15",
            root=data.ROOT,
        )
        ds_no_wu = asm_no_wu["dataset"]
        self.assertTrue(ds_no_wu["quality"]["pit_verified"])
        self.assertEqual(ds_no_wu["quality"]["membership_policy"], "HISTORICAL_PIT")
        self.assertFalse(ds_no_wu["quality"]["exploratory_only"])
        self.assertFalse(ds_no_wu["quality"].get("survivorship_warning"))
        self.assertTrue(ds_no_wu["quality"].get("warmup_warnings"))

        bars_no_wu = pd.read_parquet(ds_no_wu["parquet_path"])
        b_early = bars_no_wu[(bars_no_wu["symbol"] == "STKB") & (pd.to_datetime(bars_no_wu["timestamp"]).dt.strftime("%Y-%m-%d") < "2025-02-17")]
        self.assertTrue(b_early.empty)

        # 2. With allow_pre_entry_warmup=True: B has pre-entry warmup bars marked in_universe=False, and distinct dataset ID!
        asm_with_wu = assemble_scope_dataset(
            scope_type="NIFTY_50",
            universe_id="NIFTY50",
            universe_policy="HISTORICAL_PIT",
            allow_pre_entry_warmup=True,
            warmup_bars=45,
            start_date="2025-01-01",
            end_date="2025-04-15",
            root=data.ROOT,
        )
        ds_with_wu = asm_with_wu["dataset"]
        self.assertNotEqual(ds_no_wu["id"], ds_with_wu["id"])

        # 3. Exploratory policy yields yet ANOTHER distinct dataset ID even over identical underlying bars!
        asm_exp = assemble_scope_dataset(
            scope_type="NIFTY_50",
            universe_id="NIFTY50",
            universe_policy="CURRENT_BASKET_EXPLORATORY",
            start_date="2025-01-01",
            end_date="2025-04-15",
            root=data.ROOT,
        )
        self.assertNotEqual(ds_with_wu["id"], asm_exp["dataset"]["id"])
        self.assertTrue(asm_exp["dataset"]["quality"]["exploratory_only"])
        self.assertEqual(asm_exp["dataset"]["quality"]["membership_policy"], "CURRENT_BASKET_EXPLORATORY")
        self.assertIn("EXPLORATORY", asm_exp["dataset"]["quality"]["survivorship_warning"].upper())

        # 4. Run MA crossover & S19 via API on HISTORICAL_PIT (with warmup enabled -> B has Jan bars in parquet!):
        # B MUST receive ZERO historical orders before Feb 17, and A MUST exit cleanly after Feb 14 with no new post-removal entries!
        client = TestClient(app)
        resp_run = client.post(
            "/api/runs",
            json={
                "dataset": ds_with_wu["id"],
                "strategy": "MA crossover",
                "params": {"fast": 5, "slow": 15},
                "capital": 300000,
                "mode": "event",
                "short_leg_policy": "LONG_ONLY",
            },
        )
        self.assertEqual(resp_run.status_code, 200, resp_run.text)
        run_obj = resp_run.json()
        fills = run_obj["fills"]
        b_pre_entry_fills = [f for f in fills if f["symbol"] == "STKB" and f["timestamp"][:10] < "2025-02-17"]
        self.assertEqual(b_pre_entry_fills, [])
        a_post_exit_buys = [f for f in fills if f["symbol"] == "STKA" and f["timestamp"][:10] >= "2025-02-18" and f["side"] == "BUY"]
        self.assertEqual(a_post_exit_buys, [])
        a_post_exit_sells = [f for f in fills if f["symbol"] == "STKA" and f["timestamp"][:10] >= "2025-02-17" and f["side"] == "SELL"]
        self.assertGreaterEqual(len(a_post_exit_sells), 1)
        self.assertTrue(run_obj["provenance"]["pit_verified"])
        self.assertEqual(run_obj["provenance"]["membership_policy"], "HISTORICAL_PIT")

        # Verify S08 & S19 mask out pre-entry STKB & post-exit STKA even when warmup bars exist
        bars_with_wu = pd.read_parquet(ds_with_wu["parquet_path"])
        s19_res = get_strategy_plugin("S19").transform(bars_with_wu)
        self.assertTrue(s19_res["available"])
        sig_df = s19_res["signals"]
        b_pre = sig_df[(sig_df["symbol"] == "STKB") & (pd.to_datetime(sig_df["timestamp"]).dt.strftime("%Y-%m-%d") < "2025-02-17")]
        self.assertFalse(bool(b_pre["eligible"].any()))
        self.assertTrue(all("outside_universe_as_of_date" in str(r) for r in b_pre["reason_codes"]))
        a_post = sig_df[(sig_df["symbol"] == "STKA") & (pd.to_datetime(sig_df["timestamp"]).dt.strftime("%Y-%m-%d") > "2025-02-14")]
        self.assertFalse(bool(a_post["eligible"].any()))

        # 5. Exploratory run MUST be blocked in IC governance & flagged EXPLORATORY BASKET in exported IC memo!
        resp_exp = client.post(
            "/api/runs",
            json={"dataset": asm_exp["dataset"]["id"], "strategy": "MA crossover", "params": {"fast": 5, "slow": 15}, "capital": 200000},
        )
        self.assertEqual(resp_exp.status_code, 200, resp_exp.text)
        exp_run = resp_exp.json()
        self.assertIn("EXPLORATORY BASKET", exp_run["provenance"]["badges"])
        self.assertFalse(exp_run["provenance"]["promotable_as_verified_net"])

        dos = build_and_save_dossier(strategy_id="MA_CROSS_EXP", run_id=exp_run["id"], root=data.ROOT)
        self.assertIn("UNVERIFIED_OR_EXPLORATORY_MEMBERSHIP", dos["scorecard"]["hard_blocks"])
        self.assertFalse(dos["scorecard"]["promotion_eligible"])
        with self.assertRaises(ValueError):
            record_ic_decision(
                dossier_id=dos["dossier_id"],
                target_stage="INCUBATION",
                verdict="APPROVE",
                reviewer_role="Risk",
                reviewer="Auditor",
                notes="Attempted promotion of exploratory basket",
                root=data.ROOT,
            )
        memo_html = export_ic_memo_html(dos)
        self.assertIn("CURRENT_BASKET_EXPLORATORY", memo_html)
        self.assertIn("UNVERIFIED_OR_EXPLORATORY_MEMBERSHIP", memo_html)

    def test_delisting_terminal_cash_recovery_vs_unresolved_block_and_partial_empty_block(self):
        # A. Unresolved delisting (D halts Feb 14 with NO corporate_actions terminal recovery) -> blocks promotion!
        self._seed_pit_abc_universe(data.ROOT, include_delisted=True, terminal_cash=None)
        asm_unres = assemble_scope_dataset(
            scope_type="NIFTY_50",
            universe_id="NIFTY50",
            universe_policy="HISTORICAL_PIT",
            start_date="2025-01-01",
            end_date="2025-04-15",
            root=data.ROOT,
        )
        self.assertFalse(asm_unres["pit_verified"])
        self.assertTrue(asm_unres["unresolved_delistings"])
        client = TestClient(app)
        run_unres = client.post(
            "/api/runs",
            json={"dataset": asm_unres["dataset"]["id"], "strategy": "MA crossover", "params": {"fast": 5, "slow": 15}, "capital": 400000},
        ).json()
        self.assertIn("UNRESOLVED DELISTING", run_unres["provenance"]["badges"])
        dos_unres = build_and_save_dossier(strategy_id="TEST_DELIST", run_id=run_unres["id"], root=data.ROOT)
        self.assertTrue(any(b.startswith("UNRESOLVED_DELISTING_PRICES") for b in dos_unres["scorecard"]["hard_blocks"]))

        # B. Partial roster (expected_count=5 vs 3/4 active) -> fails pit_verified and adds PARTIAL_UNIVERSE_ROSTER hard block!
        asm_part = assemble_scope_dataset(
            scope_type="NIFTY_50",
            universe_id="NIFTY50",
            universe_policy="HISTORICAL_PIT",
            expected_count=10,
            start_date="2025-01-01",
            end_date="2025-04-15",
            root=data.ROOT,
        )
        self.assertFalse(asm_part["pit_verified"])
        run_part = client.post(
            "/api/runs",
            json={"dataset": asm_part["dataset"]["id"], "strategy": "MA crossover", "params": {"fast": 5, "slow": 15}, "capital": 400000},
        ).json()
        dos_part = build_and_save_dossier(strategy_id="TEST_PART", run_id=run_part["id"], root=data.ROOT)
        self.assertIn("PARTIAL_UNIVERSE_ROSTER", dos_part["scorecard"]["hard_blocks"])

        # C. Empty roster range (before 2025-01-01 -> 0 members) MUST fail cleanly!
        with self.assertRaises(ValueError):
            assemble_scope_dataset(
                scope_type="NIFTY_50",
                universe_id="NIFTY50",
                universe_policy="HISTORICAL_PIT",
                start_date="2024-01-01",
                end_date="2024-06-01",
                root=data.ROOT,
            )

        # D. Resolved delisting WITH explicit terminal cash recovery (e.g. 25.0 INR/share bankruptcy recovery) settles at exact 25.0!
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        r2 = Path(tmp2.name)
        data.ROOT = r2
        self._seed_pit_abc_universe(r2, include_delisted=True, terminal_cash=25.0)
        asm_rec = assemble_scope_dataset(
            scope_type="NIFTY_50",
            universe_id="NIFTY50",
            universe_policy="HISTORICAL_PIT",
            start_date="2025-01-01",
            end_date="2025-04-15",
            root=r2,
        )
        self.assertTrue(asm_rec["pit_verified"])
        self.assertEqual(asm_rec["unresolved_delistings"], [])
        run_rec = client.post(
            "/api/runs",
            json={"dataset": asm_rec["dataset"]["id"], "strategy": "MA crossover", "params": {"fast": 5, "slow": 15}, "capital": 400000},
        ).json()
        delist_fills = [f for f in run_rec["fills"] if f.get("symbol") == "STKD" and f.get("delisting_terminal_recovery")]
        self.assertEqual(len(delist_fills), 1)
        self.assertAlmostEqual(float(delist_fills[0]["execution_price"]), 25.0, places=4)


class P0S14OpenInterestTests(unittest.TestCase):
    def _make_bars(self, *, instrument_id: str, symbol: str, oi_vals: list[float], expiries: list[str] | None = None, periods: int = 40) -> pd.DataFrame:
        dates = pd.bdate_range("2025-01-01", periods=periods, tz="Asia/Kolkata")
        rows = []
        px = 100.0
        for t, dt in enumerate(dates):
            px *= 1.0 + (0.005 if t % 2 == 0 else -0.002)
            row = {
                "timestamp": dt,
                "symbol": symbol,
                "instrument_id": instrument_id,
                "open": px * 0.998,
                "high": px * 1.005,
                "low": px * 0.995,
                "close": px,
                "volume": 50000.0,
                "oi": float(oi_vals[t]),
                "available_at": dt,
            }
            if expiries is not None:
                row["expiry"] = expiries[t]
            rows.append(row)
        return pd.DataFrame(rows)

    def test_s14_readiness_and_execution_parity_and_rejection_cases(self):
        s14 = get_strategy_plugin("S14")

        # 1. All-zero cash OI -> blocked cleanly
        cash_zero = self._make_bars(instrument_id="NSE_EQ|RELIANCE", symbol="RELIANCE", oi_vals=[0.0] * 40)
        av_cz = s14.check_data_availability(cash_zero)
        self.assertFalse(av_cz["available"])
        self.assertFalse(s14.transform(cash_zero)["available"])

        # 2. Cash ticker sharing underlying symbol WITH valid fno_chain -> STILL insufficient / blocked!
        dates = pd.bdate_range("2025-01-01", periods=40, tz="Asia/Kolkata")
        valid_chain = pd.DataFrame([
            {
                "date": dt.date().isoformat(),
                "symbol": "RELIANCE",
                "expiry": "2025-03-27",
                "oi": float(500000 + t * 5000),
                "chg_oi": 5000.0 if t > 0 else 0.0,
                "available_at": f"{dt.date().isoformat()}T15:30:00+05:30",
            }
            for t, dt in enumerate(dates)
        ])
        av_cash_with_chain = s14.check_data_availability(cash_zero, {"fno_chain": valid_chain})
        self.assertFalse(av_cash_with_chain["available"])
        self.assertFalse(s14.transform(cash_zero, optional_data={"fno_chain": valid_chain})["available"])

        # 3. Placeholder dict or empty list in fno_chain -> MUST NEVER pass!
        fut_no_oi = self._make_bars(instrument_id="NSE_FO|RELIANCE25MARFUT", symbol="RELIANCE", oi_vals=[0.0] * 40).drop(columns=["oi"])
        self.assertFalse(s14.check_data_availability(fut_no_oi, {"fno_chain": {"placeholder": True}})["available"])
        self.assertFalse(s14.check_data_availability(fut_no_oi, {"fno_chain": [{}]})["available"])

        # 4. Unrelated chain (symbol mismatch) -> blocked
        unrel_chain = valid_chain.copy()
        unrel_chain["symbol"] = "TCS"
        self.assertFalse(s14.check_data_availability(fut_no_oi, {"fno_chain": unrel_chain})["available"])

        # 5. Mixed missing columns (missing expiry / available_at) -> blocked
        bad_cols = valid_chain.drop(columns=["expiry"])
        self.assertFalse(s14.check_data_availability(fut_no_oi, {"fno_chain": bad_cols})["available"])
        bad_avail = valid_chain.drop(columns=["available_at"])
        self.assertFalse(s14.check_data_availability(fut_no_oi, {"fno_chain": bad_avail})["available"])

        # 6. Zero-to-positive OI with insufficient valid history (< 25 positive bars) -> blocked!
        z_to_p_short = self._make_bars(
            instrument_id="NSE_FO|INFY25MARFUT",
            symbol="INFY_FUT",
            oi_vals=[0.0] * 30 + [1000.0 + i * 50.0 for i in range(10)],
        )
        self.assertFalse(s14.check_data_availability(z_to_p_short)["available"])
        self.assertFalse(s14.transform(z_to_p_short)["available"])

        # 7. Constant / unchanged OI across bars -> MUST NOT infer directional buildup (score == 0.0, reason == UNCHANGED_OI)
        flat_oi = self._make_bars(instrument_id="NSE_FO|SBIN25MARFUT", symbol="SBIN_FUT", oi_vals=[100000.0] * 40)
        res_flat = s14.transform(flat_oi, params={"vol_window": 10}, position_mode="FUTURES")
        self.assertTrue(res_flat["available"])
        elig_flat = res_flat["signals"][res_flat["signals"]["eligible"]]
        self.assertFalse(elig_flat.empty)
        self.assertTrue((elig_flat["raw_score"].abs() <= 1e-12).all())
        self.assertTrue(all("UNCHANGED_OI" in str(r) for r in elig_flat["reason_codes"]))

        # 8. Expiry rollover + genuinely valid futures OI -> roll boundary skipped safely; positive/negative dOI buildup detected cleanly
        expiries = ["2025-01-30" if t < 20 else "2025-02-27" for t in range(40)]
        oi_with_roll = [200000.0 + t * 5000.0 if t < 20 else 50000.0 + (t - 20) * 3000.0 for t in range(40)]
        fut_roll = self._make_bars(
            instrument_id="NSE_FO|RELIANCE25MARFUT",
            symbol="RELIANCE",
            oi_vals=oi_with_roll,
            expiries=expiries,
        )
        av_valid = s14.check_data_availability(fut_roll, {"vol_window": 10})
        res_valid = s14.transform(fut_roll, params={"vol_window": 10}, position_mode="FUTURES")
        self.assertTrue(av_valid["available"])
        self.assertTrue(res_valid["available"])
        self.assertEqual(res_valid["diagnostics"]["expiry_roll_skips"], 1)
        roll_row = res_valid["signals"].iloc[20]
        self.assertFalse(bool(roll_row["eligible"]))
        self.assertIn("expiry_roll_skip", str(roll_row["reason_codes"]))
        self.assertGreater(sum(res_valid["diagnostics"]["quadrant_counts"].values()), 0)

        # 9. Valid contract chain alignment via fno_chain (respecting available_at)
        res_chain = s14.transform(fut_no_oi, params={"vol_window": 10}, optional_data={"fno_chain": valid_chain}, position_mode="FUTURES")
        self.assertTrue(res_chain["available"])
        self.assertGreater(int(res_chain["signals"]["eligible"].sum()), 10)
