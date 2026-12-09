"""Reproducible CLI & orchestrator for institutional market data acquisition (Upstox primary + NSE + Macro)."""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .downloader import (
    import_legacy_market_replay_sqlite,
    refresh_public_masters,
    start_bulk_download_job,
    sync_corporate_actions_history,
    sync_macro_and_cross_asset_series,
    sync_nse_aux_archives_and_reconcile,
    sync_verified_nse_calendars_2016_2026,
)
from .market_store import (
    build_canonical_instrument_master,
    build_equity_universes_and_membership,
    get_market_summary,
)

IST = ZoneInfo("Asia/Kolkata")


def run_full_acquisition(
    *,
    start_date: str = "2016-01-01",
    end_date: str | None = None,
    include_intraday: bool = True,
    root: Path | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    eff_end = end_date or (datetime.now(IST).date() - timedelta(days=1)).isoformat()
    report: dict[str, Any] = {"start_date": start_date, "end_date": eff_end, "steps": {}}

    print("[1/9] Refreshing official Upstox instrument masters & NSE constituent/listing CSVs...", flush=True)
    report["steps"]["masters_refresh"] = refresh_public_masters(root=root)

    print("[2/9] Building versioned Canonical Instrument Master & sector taxonomy...", flush=True)
    report["steps"]["instrument_master"] = build_canonical_instrument_master(root=root)

    print("[3/9] Resolving NIFTY 50 / 100 / 200 / 500 equity universes & membership metadata...", flush=True)
    univ_rep = build_equity_universes_and_membership(root=root)
    report["steps"]["universes"] = {
        k: {kk: vv for kk, vv in v.items() if kk != "members"} if isinstance(v, dict) else v
        for k, v in univ_rep.items()
    }

    print("[4/9] Importing preserved legacy market-replay.sqlite receipts...", flush=True)
    report["steps"]["legacy_replay"] = import_legacy_market_replay_sqlite(root=root)

    print("[5/9] Downloading Stage B: All 20 Benchmark & Sector Indices + India VIX (2016..latest)...", flush=True)
    report["steps"]["stage_b_indices"] = start_bulk_download_job(
        universe="INDICES_ALL",
        timeframe="1d",
        start_date=start_date,
        end_date=eff_end,
        background=False,
        root=root,
    )

    print("[6/9] Verifying NSE Equity Trading Calendars (2016..2026) via official NSE archives...", flush=True)
    report["steps"]["calendars"] = sync_verified_nse_calendars_2016_2026(root=root)

    print("[7/9] Downloading Stage A: NIFTY200_WITH_SEED Equities Daily (2016..latest)...", flush=True)
    report["steps"]["stage_a_nifty200"] = start_bulk_download_job(
        universe="NIFTY200_WITH_SEED",
        timeframe="1d",
        start_date=start_date,
        end_date=eff_end,
        background=False,
        root=root,
    )

    if include_intraday:
        print("[8/9] Downloading Stage C (Intraday 1h/15m/5m liquid leaders) & Stage D (Active Futures + Macro)...", flush=True)
        end_d = datetime.strptime(eff_end, "%Y-%m-%d").date()
        report["steps"]["stage_c_1h"] = start_bulk_download_job(
            universe="INTRADAY_LIQUID",
            timeframe="1h",
            start_date=(end_d - timedelta(days=729)).isoformat(),
            end_date=eff_end,
            background=False,
            root=root,
        )
        liquid_top6 = ["INFY", "TCS", "RELIANCE", "HDFCBANK", "ICICIBANK", "NIFTY50_IDX"]
        report["steps"]["stage_c_15m"] = start_bulk_download_job(
            universe="CUSTOM",
            symbols=liquid_top6,
            timeframe="15m",
            start_date=(end_d - timedelta(days=364)).isoformat(),
            end_date=eff_end,
            background=False,
            root=root,
        )
        report["steps"]["stage_c_5m"] = start_bulk_download_job(
            universe="CUSTOM",
            symbols=liquid_top6,
            timeframe="5m",
            start_date=(end_d - timedelta(days=179)).isoformat(),
            end_date=eff_end,
            background=False,
            root=root,
        )

    print("[9/9] Syncing Stage D Futures + Macro + NSE FO/Delivery/FII Archives + Corporate Actions + Reconciliation...", flush=True)
    report["steps"]["stage_d_futures"] = start_bulk_download_job(
        universe="ACTIVE_FUTURES",
        timeframe="1d",
        start_date="2026-01-01",
        end_date=eff_end,
        background=False,
        root=root,
    )
    report["steps"]["stage_d_macro"] = sync_macro_and_cross_asset_series(root=root)
    report["steps"]["nse_aux_reconcile"] = sync_nse_aux_archives_and_reconcile(root=root)
    report["steps"]["corporate_actions"] = sync_corporate_actions_history(limit=225, root=root)
    report["summary"] = get_market_summary(root=root)
    report["elapsed_seconds"] = round(time.monotonic() - t0, 2)

    mroot = Path("private-data/market") if root is None else Path(root) / "market"
    (mroot / "manifests" / "last_acquisition_report.json").write_text(json.dumps(report, indent=2, default=str))
    return report


def main() -> None:
    p = argparse.ArgumentParser(description="QuantDesk Market Data Acquisition CLI")
    p.add_argument("--start-date", default="2016-01-01")
    p.add_argument("--end-date", default=None)
    p.add_argument("--no-intraday", action="store_true")
    args = p.parse_args()
    out = run_full_acquisition(
        start_date=args.start_date,
        end_date=args.end_date,
        include_intraday=not args.no_intraday,
    )
    print(json.dumps(out["summary"], indent=2))


if __name__ == "__main__":
    main()
