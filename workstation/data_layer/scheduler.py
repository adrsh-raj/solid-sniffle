"""Persistent multi-feed scheduler, per-(instrument, timeframe, source) watermark tracker, and startup catch-up engine."""
from __future__ import annotations

import argparse
import json
import os
import threading
import uuid
from datetime import UTC, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .downloader import (
    sync_bis_policy_rate_incremental,
    sync_macro_and_cross_asset_series,
    sync_nse_aux_archives_and_reconcile,
    sync_nse_daily_cash_activity,
    sync_nse_index_valuations,
    sync_upstox_per_instrument_incremental,
)
from .reference_bundle import fetch_incremental_fred_india_macro
from .store import connect, get_root

IST = ZoneInfo("Asia/Kolkata")
SCHEDULED_HOUR_IST = 18
SCHEDULED_MINUTE_IST = 45
_CATCHUP_LOCK = threading.Lock()
_CATCHUP_THREADS: dict[str, threading.Thread] = {}

CONFIGURED_FEEDS: tuple[dict[str, Any], ...] = (
    {
        "feed_key": "daily_prices",
        "label": "Daily Equity & Index Prices (OHLCV)",
        "source_key": "upstox_daily",
        "source": "Upstox v3 (NSE_EQ / NSE_INDEX)",
        "timeframe": "1d",
        "frequency": "daily",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "intraday_bars",
        "label": "Intraday Equity & Index Bars",
        "source_key": "upstox_intraday",
        "source": "Upstox v3 (INTRADAY_LIQUID)",
        "timeframe": "1h/15m/5m",
        "frequency": "1h / 15m / 5m",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "cash_fii_dii",
        "label": "FII / DII Cash Flows (INR crore)",
        "source_key": "nse_cash_activity",
        "source": "NSE Official Daily Cash (fiidiiTradeReact)",
        "timeframe": "1d",
        "frequency": "daily (provisional)",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "futures_oi",
        "label": "Derivatives Futures & Participant OI",
        "source_key": "nse_futures_oi",
        "source": "NSE UDiFF F&O BhavCopy + NSCCL Participant OI",
        "timeframe": "1d",
        "frequency": "daily",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "delivery",
        "label": "NSE Security Delivery Volume & %",
        "source_key": "nse_delivery_daily",
        "source": "NSE sec_bhavdata_full",
        "timeframe": "1d",
        "frequency": "daily",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "macro",
        "label": "Daily Cross-Asset Macro (FX, Brent, Gold, US10Y)",
        "source_key": "macro_fred_yahoo",
        "source": "FRED (H.10/EIA/Treasury) + Yahoo Finance",
        "timeframe": "1d",
        "frequency": "daily",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "rates",
        "label": "India Policy & Overnight Call Rates",
        "source_key": "india_policy_call_rates",
        "source": "OECD/FRED (IRSTCI01INM156N) + BIS (WS_CBPOL D.IN)",
        "timeframe": "monthly+daily",
        "frequency": "monthly (OECD) / daily (BIS)",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "bonds",
        "label": "India 10Y Government Bond Yield",
        "source_key": "fred_oecd_india_bonds",
        "source": "OECD/FRED (INDIRLTLT01STM)",
        "timeframe": "monthly",
        "frequency": "monthly (% p.a. yield)",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "valuations",
        "label": "NSE Index Multiples (P/E, P/B, DivYield)",
        "source_key": "nse_index_valuations",
        "source": "NSE Indices (ind_close_all daily official)",
        "timeframe": "1d",
        "frequency": "daily",
        "schedule_ist": "Mon-Fri 18:45 IST",
        "auto_refresh": True,
    },
    {
        "feed_key": "membership",
        "label": "Historical Nifty Constituent Membership",
        "source_key": "nifty_membership_pit",
        "source": "NSE Dated Constituent Intervals (PIT)",
        "timeframe": "event",
        "frequency": "event / effective-date",
        "schedule_ist": "Audit on sync (PIT import required)",
        "auto_refresh": True,
    },
)

FEED_BY_KEY: dict[str, dict[str, Any]] = {f["feed_key"]: f for f in CONFIGURED_FEEDS}


def compute_next_scheduled_run_ist(now_ist: datetime | None = None) -> str:
    """Return the next Mon-Fri 18:45:00+05:30 slot strictly after `now_ist`."""
    ref = (now_ist.astimezone(IST) if now_ist else datetime.now(IST)).replace(microsecond=0)
    cand = datetime.combine(ref.date(), dtime(SCHEDULED_HOUR_IST, SCHEDULED_MINUTE_IST, 0), tzinfo=IST)
    if ref >= cand:
        cand = cand + timedelta(days=1)
    while cand.weekday() >= 5:
        cand = cand + timedelta(days=1)
    return cand.isoformat()


def _most_recent_expected_slot_ist(now_ist: datetime | None = None) -> datetime:
    ref = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    cand = datetime.combine(ref.date(), dtime(SCHEDULED_HOUR_IST, SCHEDULED_MINUTE_IST, 0), tzinfo=IST)
    if ref < cand:
        cand = cand - timedelta(days=1)
    while cand.weekday() >= 5:
        cand = cand - timedelta(days=1)
    return cand


def _parse_iso_ist(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def classify_and_select_scheduler_runs(
    raw_runs: list[dict[str, Any]],
    *,
    now_ist: datetime | None = None,
    skew_tolerance_seconds: int = 120,
) -> dict[str, Any]:
    """Flag future-dated or clock-skewed scheduler audit rows without mutating them, and select authoritative last sync."""
    ref_ist = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    tol = timedelta(seconds=max(0, int(skew_tolerance_seconds)))

    ordered = sorted(
        [dict(r) for r in raw_runs],
        key=lambda r: int(r.get("rowid") if r.get("rowid") is not None else 0),
    )
    parsed_start: list[datetime | None] = [_parse_iso_ist(r.get("started_at")) for r in ordered]
    parsed_fin: list[datetime | None] = [_parse_iso_ist(r.get("finished_at")) for r in ordered]

    annotated: list[dict[str, Any]] = []
    for idx, row in enumerate(ordered):
        s_dt = parsed_start[idx]
        f_dt = parsed_fin[idx]
        reasons: list[str] = []
        if s_dt is not None and s_dt > ref_ist + tol:
            reasons.append(f"started_at ({row.get('started_at')}) exceeds wall-clock time")
        if f_dt is not None and f_dt > ref_ist + tol:
            reasons.append(f"finished_at ({row.get('finished_at')}) exceeds wall-clock time")
        if s_dt is not None:
            for later_idx in range(idx + 1, len(ordered)):
                later_s = parsed_start[later_idx]
                if later_s is not None and later_s + tol < s_dt:
                    reasons.append(
                        f"pre-NTP clock inversion: timestamp precedes later-recorded run {ordered[later_idx].get('run_id')} ({ordered[later_idx].get('started_at')})"
                    )
                    break
        row_copy = {k: v for k, v in row.items() if k != "rowid"}
        row_copy["_rowid"] = int(row.get("rowid") if row.get("rowid") is not None else idx)
        row_copy["_sort_dt"] = f_dt or s_dt or datetime.min.replace(tzinfo=IST)
        row_copy["clock_anomaly"] = bool(reasons)
        row_copy["anomaly_reason"] = "; ".join(reasons) if reasons else None
        annotated.append(row_copy)

    valid_completed = [
        r
        for r in annotated
        if not r["clock_anomaly"] and str(r.get("status") or "") in ("OK", "PARTIAL") and r.get("finished_at")
    ]
    valid_completed.sort(key=lambda r: (r["_sort_dt"], r["_rowid"]), reverse=True)
    auth_raw = valid_completed[0] if valid_completed else None
    authoritative_last_run = (
        {k: v for k, v in auth_raw.items() if not k.startswith("_")}
        if auth_raw is not None
        else None
    )

    recent_sorted = sorted(
        annotated,
        key=lambda r: (0 if r["clock_anomaly"] else 1, r["_sort_dt"], r["_rowid"]),
        reverse=True,
    )
    cleaned_recent = [{k: v for k, v in r.items() if not k.startswith("_")} for r in recent_sorted]
    anomalies = [r for r in cleaned_recent if r["clock_anomaly"]]
    return {
        "authoritative_last_run": authoritative_last_run,
        "clock_anomaly_count": len(anomalies),
        "clock_anomaly_runs": anomalies,
        "recent_runs": cleaned_recent,
    }


def count_missed_scheduled_slots(
    last_success_at: str | None,
    *,
    now_ist: datetime | None = None,
    max_lookback_days: int = 30,
) -> list[str]:
    """Enumerate missed Mon-Fri 18:45 IST slots strictly after `last_success_at` and <= `now_ist`."""
    ref = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    last_expected = _most_recent_expected_slot_ist(ref)
    prev_dt = _parse_iso_ist(last_success_at)
    if prev_dt is None:
        return [last_expected.isoformat()]

    floor_dt = ref - timedelta(days=max_lookback_days)
    start_cursor = max(prev_dt, floor_dt)
    if start_cursor >= last_expected:
        return []

    slots: list[str] = []
    d = start_cursor.date()
    while d <= last_expected.date():
        if d.weekday() < 5:
            slot = datetime.combine(d, dtime(SCHEDULED_HOUR_IST, SCHEDULED_MINUTE_IST, 0), tzinfo=IST)
            if start_cursor < slot <= ref:
                slots.append(slot.isoformat())
        d += timedelta(days=1)
    return slots


def _upsert_feed_sync_row(
    db: Any,
    *,
    feed_key: str,
    source_key: str,
    instrument_id: str,
    timeframe: str,
    frequency: str,
    attempt_iso: str,
    success_iso: str | None,
    latest_obs: str | None,
    next_run_iso: str,
    status: str,
    failure_kind: str | None,
    last_error: str | None,
    rows_added: int,
    missed_recovered: int,
    details: dict[str, Any] | None = None,
) -> None:
    prev = db.execute(
        """
        SELECT last_success_at, latest_actual_obs
        FROM feed_sync_state
        WHERE feed_key = ? AND source_key = ? AND instrument_id = ? AND timeframe = ?
        """,
        [feed_key, source_key, instrument_id, timeframe],
    ).fetchone()
    eff_success = success_iso if success_iso is not None else (prev[0] if prev else None)
    prev_obs = str(prev[1]) if prev and prev[1] else None
    eff_obs = latest_obs or prev_obs
    if latest_obs and prev_obs:
        eff_obs = max(latest_obs, prev_obs)

    db.execute(
        """
        INSERT OR REPLACE INTO feed_sync_state
        (feed_key, source_key, instrument_id, timeframe, frequency, last_attempt_at,
         last_success_at, latest_actual_obs, next_run_at, status, failure_kind,
         last_error, rows_added, missed_periods_recovered, details_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            feed_key,
            source_key,
            instrument_id,
            timeframe,
            frequency,
            attempt_iso,
            eff_success,
            eff_obs,
            next_run_iso,
            status,
            failure_kind,
            last_error,
            int(rows_added),
            int(missed_recovered),
            json.dumps(details or {}, default=str),
            attempt_iso,
        ],
    )


def _membership_audit(root: Path | None, *, db: Any = None) -> dict[str, Any]:
    if db is not None:
        rows = db.execute(
            """
            SELECT source, count(*), min(effective_from), max(coalesce(available_at, effective_from))
            FROM membership_intervals
            GROUP BY source
            """
        ).fetchall()
    else:
        with connect(root) as conn:
            rows = conn.execute(
                """
                SELECT source, count(*), min(effective_from), max(coalesce(available_at, effective_from))
                FROM membership_intervals
                GROUP BY source
                """
            ).fetchall()
    verified_rows = 0
    backfill_rows = 0
    latest_date: str | None = None
    sources_seen: list[str] = []
    for src, cnt, eff_f, avail in rows:
        s_lbl = str(src or "")
        sources_seen.append(s_lbl)
        d_s = str(eff_f or avail or "")[:10]
        if d_s and (latest_date is None or d_s > latest_date):
            latest_date = d_s
        if "BACKFILL_SURVIVORSHIP_BIAS" in s_lbl or "SEED_BACKFILL" in s_lbl or not s_lbl:
            backfill_rows += int(cnt or 0)
        else:
            verified_rows += int(cnt or 0)

    if verified_rows == 0:
        return {
            "status": "NEEDS_DATA",
            "failure_kind": "missing_pit_membership_source",
            "rows_added": 0,
            "verified_rows": 0,
            "backfill_rows": backfill_rows,
            "latest_actual_obs": latest_date,
            "error": "Official dated Nifty constituent change history not imported; only current-roster backfill present (exploratory).",
            "sources": sources_seen,
        }
    return {
        "status": "OK",
        "failure_kind": None,
        "rows_added": 0,
        "verified_rows": verified_rows,
        "backfill_rows": backfill_rows,
        "latest_actual_obs": latest_date,
        "error": None,
        "sources": sources_seen,
    }


def _record_upstox_results(
    db: Any,
    *,
    feed_key: str,
    source_key: str,
    frequency: str,
    res: dict[str, Any],
    attempt_iso: str,
    next_run_iso: str,
    missed_cnt: int,
) -> None:
    st = str(res.get("status") or "FAILED")
    summary_ok = st == "OK"
    summary_success = attempt_iso if summary_ok else None
    summary_tf = "1d" if feed_key == "daily_prices" else "1h,15m,5m"
    _upsert_feed_sync_row(
        db,
        feed_key=feed_key,
        source_key=source_key,
        instrument_id="__FEED__",
        timeframe=summary_tf,
        frequency=frequency,
        attempt_iso=attempt_iso,
        success_iso=summary_success,
        latest_obs=res.get("latest_actual_obs"),
        next_run_iso=next_run_iso,
        status=st,
        failure_kind=res.get("failure_kind"),
        last_error=res.get("error"),
        rows_added=int(res.get("rows_added") or 0),
        missed_recovered=missed_cnt if st in ("OK", "PARTIAL") else 0,
        details={
            "instruments_checked": res.get("instruments_checked", 0),
            "instruments_updated": res.get("instruments_updated", 0),
            "instruments_skipped_current": res.get("instruments_skipped_current", 0),
            "instruments_failed": res.get("instruments_failed", 0),
            "min_instrument_obs": res.get("min_instrument_obs"),
            "lagging_instruments": res.get("lagging_instruments", [])[:15],
        },
    )
    for ir in res.get("instrument_results") or []:
        ir_st = str(ir.get("status") or "FAILED")
        ir_ok = ir_st == "OK"
        _upsert_feed_sync_row(
            db,
            feed_key=feed_key,
            source_key=source_key,
            instrument_id=str(ir["instrument_id"]),
            timeframe=str(ir["timeframe"]),
            frequency=ir["timeframe"],
            attempt_iso=attempt_iso,
            success_iso=attempt_iso if ir_ok else None,
            latest_obs=ir.get("latest_actual_obs"),
            next_run_iso=next_run_iso,
            status=ir_st,
            failure_kind=ir.get("failure_kind"),
            last_error=ir.get("error"),
            rows_added=int(ir.get("rows_added") or 0),
            missed_recovered=missed_cnt if ir_ok else 0,
            details={"symbol": ir.get("symbol")},
        )


def _sync_single_feed(
    feed_key: str,
    *,
    lookback_sessions: int,
    attempt_iso: str,
    next_run_iso: str,
    missed_cnt: int,
    root: Path | None = None,
) -> dict[str, Any]:
    meta = FEED_BY_KEY[feed_key]
    src_key = str(meta["source_key"])
    freq = str(meta["frequency"])

    if feed_key == "daily_prices":
        res = sync_upstox_per_instrument_incremental(
            universe_timeframes=(("INDICES_ALL", "1d"), ("NIFTY200_WITH_SEED", "1d")),
            overlap_days=max(2, missed_cnt + 2),
            root=root,
        )
        with connect(root) as db:
            db.execute("BEGIN TRANSACTION")
            try:
                _record_upstox_results(
                    db,
                    feed_key=feed_key,
                    source_key=src_key,
                    frequency=freq,
                    res=res,
                    attempt_iso=attempt_iso,
                    next_run_iso=next_run_iso,
                    missed_cnt=missed_cnt,
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return {k: v for k, v in res.items() if k != "instrument_results"}

    if feed_key == "intraday_bars":
        res = sync_upstox_per_instrument_incremental(
            universe_timeframes=(("INTRADAY_LIQUID", "1h"), ("INTRADAY_LIQUID", "15m"), ("INTRADAY_LIQUID", "5m")),
            overlap_days=max(2, missed_cnt + 2),
            root=root,
        )
        with connect(root) as db:
            db.execute("BEGIN TRANSACTION")
            try:
                _record_upstox_results(
                    db,
                    feed_key=feed_key,
                    source_key=src_key,
                    frequency=freq,
                    res=res,
                    attempt_iso=attempt_iso,
                    next_run_iso=next_run_iso,
                    missed_cnt=missed_cnt,
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return {k: v for k, v in res.items() if k != "instrument_results"}

    if feed_key == "cash_fii_dii":
        res = sync_nse_daily_cash_activity(root=root)
        st = str(res.get("status") or "NEEDS_DATA")
        is_ok = st == "OK"
        with connect(root) as db:
            _upsert_feed_sync_row(
                db,
                feed_key=feed_key,
                source_key=src_key,
                instrument_id="__FEED__",
                timeframe="1d",
                frequency=freq,
                attempt_iso=attempt_iso,
                success_iso=attempt_iso if is_ok else None,
                latest_obs=res.get("latest_actual_obs"),
                next_run_iso=next_run_iso,
                status=st,
                failure_kind=None if is_ok else ("needs_data" if st == "NEEDS_DATA" else "provider_error"),
                last_error=res.get("error"),
                rows_added=int(res.get("inserted") or 0),
                missed_recovered=missed_cnt if is_ok else 0,
                details=res,
            )
        return res

    if feed_key in ("futures_oi", "delivery"):
        res = sync_nse_aux_archives_and_reconcile(lookback_sessions=lookback_sessions, root=root)
        with connect(root) as db:
            # Record both futures_oi and delivery independently from their respective table deltas
            for fk, sk, latest_k, ins_k in (
                ("futures_oi", "nse_futures_oi", "latest_participant_oi_date", "participant_oi_inserted"),
                ("delivery", "nse_delivery_daily", "latest_delivery_date", "delivery_inserted"),
            ):
                if fk != feed_key:
                    continue
                extra_ins = int(res.get("fno_bhav_inserted") or 0) if fk == "futures_oi" else 0
                tot_ins = int(res.get(ins_k) or 0) + extra_ins
                latest_obs = res.get(latest_k)
                if fk == "futures_oi":
                    fo_d = res.get("latest_fno_bhav_date")
                    if fo_d and (not latest_obs or str(fo_d) > str(latest_obs)):
                        latest_obs = str(fo_d)
                errs = res.get("errors") or []
                relevant_errs = [e for e in errs if ("delivery" in e if fk == "delivery" else ("participant_oi" in e or "fo_bhav" in e))]
                st = "OK" if (not relevant_errs and latest_obs) else ("PARTIAL" if latest_obs else "FAILED")
                _upsert_feed_sync_row(
                    db,
                    feed_key=fk,
                    source_key=sk,
                    instrument_id="__FEED__",
                    timeframe="1d",
                    frequency="daily",
                    attempt_iso=attempt_iso,
                    success_iso=attempt_iso if st == "OK" else None,
                    latest_obs=latest_obs,
                    next_run_iso=next_run_iso,
                    status=st,
                    failure_kind="provider_error" if relevant_errs else None,
                    last_error="; ".join(relevant_errs) if relevant_errs else None,
                    rows_added=tot_ins,
                    missed_recovered=missed_cnt if st == "OK" else 0,
                    details=res,
                )
        return res

    if feed_key == "macro":
        res = sync_macro_and_cross_asset_series(root=root)
        latest_map = res.get("latest_by_series") or {}
        errs = res.get("errors") or {}
        all_dates = sorted(latest_map.values())
        max_obs = all_dates[-1] if all_dates else None
        st = "OK" if (latest_map and not errs) else ("PARTIAL" if latest_map else "FAILED")
        with connect(root) as db:
            _upsert_feed_sync_row(
                db,
                feed_key="macro",
                source_key="macro_fred_yahoo",
                instrument_id="__FEED__",
                timeframe="1d",
                frequency="daily",
                attempt_iso=attempt_iso,
                success_iso=attempt_iso if latest_map else None,
                latest_obs=max_obs,
                next_run_iso=next_run_iso,
                status=st,
                failure_kind="provider_error" if errs else None,
                last_error=json.dumps(errs) if errs else None,
                rows_added=int(res.get("inserted_obs_rows") or 0),
                missed_recovered=missed_cnt if latest_map else 0,
                details=res,
            )
            for sym, d_str in latest_map.items():
                _upsert_feed_sync_row(
                    db,
                    feed_key="macro",
                    source_key="macro_fred_yahoo",
                    instrument_id=f"MACRO|{sym}",
                    timeframe="1d",
                    frequency="daily",
                    attempt_iso=attempt_iso,
                    success_iso=attempt_iso,
                    latest_obs=d_str,
                    next_run_iso=next_run_iso,
                    status="OK",
                    failure_kind=None,
                    last_error=None,
                    rows_added=0,
                    missed_recovered=0,
                    details={"symbol": sym},
                )
        return res

    if feed_key == "rates":
        fred_res = fetch_incremental_fred_india_macro(series_filter=("IRSTCI01INM156N",), root=root)
        bis_res = sync_bis_policy_rate_incremental(root=root)
        oecd_info = (fred_res.get("series") or {}).get("IRSTCI01INM156N") or {}
        ins_tot = int(oecd_info.get("inserted") or 0) + int(bis_res.get("inserted") or 0)
        obs_cands = [x for x in (oecd_info.get("latest_observation"), bis_res.get("latest_actual_obs")) if x]
        latest_obs = max(obs_cands) if obs_cands else None
        errs = [e for e in (oecd_info.get("error"), bis_res.get("error")) if e]
        ok_cnt = int(oecd_info.get("status") == "ok") + int(bis_res.get("status") == "OK")
        st = "OK" if ok_cnt == 2 else ("PARTIAL" if ok_cnt > 0 else "FAILED")
        with connect(root) as db:
            _upsert_feed_sync_row(
                db,
                feed_key="rates",
                source_key="india_policy_call_rates",
                instrument_id="__FEED__",
                timeframe="monthly+daily",
                frequency="monthly (OECD) / daily (BIS)",
                attempt_iso=attempt_iso,
                success_iso=attempt_iso if ok_cnt > 0 else None,
                latest_obs=latest_obs,
                next_run_iso=next_run_iso,
                status=st,
                failure_kind="provider_error" if errs else None,
                last_error="; ".join(errs) if errs else None,
                rows_added=ins_tot,
                missed_recovered=missed_cnt if ok_cnt > 0 else 0,
                details={"oecd_call_rate": oecd_info, "bis_policy_rate": bis_res},
            )
            for sid, sk, tf, f_lbl, sres in (
                ("IRSTCI01INM156N", "fred_oecd_india_rates", "monthly", "monthly", oecd_info),
                ("BIS_IN_POLICY_RATE", "bis_policy_rate", "daily", "daily", bis_res),
            ):
                s_ok = str(sres.get("status") or "").lower() == "ok"
                _upsert_feed_sync_row(
                    db,
                    feed_key="rates",
                    source_key=sk,
                    instrument_id=sid,
                    timeframe=tf,
                    frequency=f_lbl,
                    attempt_iso=attempt_iso,
                    success_iso=attempt_iso if s_ok else None,
                    latest_obs=sres.get("latest_observation") or sres.get("latest_actual_obs"),
                    next_run_iso=next_run_iso,
                    status="OK" if s_ok else "FAILED",
                    failure_kind="provider_error" if sres.get("error") else None,
                    last_error=sres.get("error"),
                    rows_added=int(sres.get("inserted") or 0),
                    missed_recovered=0,
                    details=sres,
                )
        return {"oecd_call_rate": oecd_info, "bis_policy_rate": bis_res, "status": st}

    if feed_key == "bonds":
        fred_res = fetch_incremental_fred_india_macro(series_filter=("INDIRLTLT01STM",), root=root)
        bond_info = (fred_res.get("series") or {}).get("INDIRLTLT01STM") or {}
        b_ok = str(bond_info.get("status") or "").lower() == "ok"
        with connect(root) as db:
            _upsert_feed_sync_row(
                db,
                feed_key="bonds",
                source_key="fred_oecd_india_bonds",
                instrument_id="INDIRLTLT01STM",
                timeframe="monthly",
                frequency="monthly (% p.a. yield)",
                attempt_iso=attempt_iso,
                success_iso=attempt_iso if b_ok else None,
                latest_obs=bond_info.get("latest_observation"),
                next_run_iso=next_run_iso,
                status="OK" if b_ok else "FAILED",
                failure_kind="provider_error" if bond_info.get("error") else None,
                last_error=bond_info.get("error"),
                rows_added=int(bond_info.get("inserted") or 0),
                missed_recovered=missed_cnt if b_ok else 0,
                details=bond_info,
            )
        return {"bond_yield": bond_info, "status": "OK" if b_ok else "FAILED"}

    if feed_key == "valuations":
        res = sync_nse_index_valuations(lookback_days=max(20, lookback_sessions * 2), root=root)
        st = str(res.get("status") or "FAILED")
        with connect(root) as db:
            _upsert_feed_sync_row(
                db,
                feed_key="valuations",
                source_key="nse_index_valuations",
                instrument_id="__FEED__",
                timeframe="1d",
                frequency="daily",
                attempt_iso=attempt_iso,
                success_iso=attempt_iso if st in ("OK", "PARTIAL") else None,
                latest_obs=res.get("latest_actual_obs"),
                next_run_iso=next_run_iso,
                status=st,
                failure_kind="provider_error" if res.get("errors") else None,
                last_error="; ".join(res.get("errors") or []) or None,
                rows_added=int(res.get("inserted") or 0),
                missed_recovered=missed_cnt if st in ("OK", "PARTIAL") else 0,
                details=res,
            )
        return res

    if feed_key == "membership":
        res = _membership_audit(root)
        st = str(res.get("status") or "NEEDS_DATA")
        with connect(root) as db:
            _upsert_feed_sync_row(
                db,
                feed_key="membership",
                source_key="nifty_membership_pit",
                instrument_id="__FEED__",
                timeframe="event",
                frequency="event / effective-date",
                attempt_iso=attempt_iso,
                success_iso=attempt_iso if st == "OK" else None,
                latest_obs=res.get("latest_actual_obs"),
                next_run_iso=next_run_iso,
                status=st,
                failure_kind=res.get("failure_kind"),
                last_error=res.get("error"),
                rows_added=0,
                missed_recovered=0,
                details=res,
            )
        return res

    raise ValueError(f"Unsupported feed_key: {feed_key}")


def run_scheduled_sync(
    *,
    trigger_kind: str = "manual",
    feed_keys: list[str] | None = None,
    lookback_sessions: int = 10,
    root: Path | None = None,
) -> dict[str, Any]:
    """Run incremental refresh across all (or selected) configured feeds, tracking watermarks and missed recovery."""
    resolved_root = Path(root) if root is not None else get_root()
    now_ist = datetime.now(IST)
    attempt_iso = now_ist.isoformat()
    next_run_iso = compute_next_scheduled_run_ist(now_ist)
    run_id = uuid.uuid4().hex[:16]

    targets = [k for k in (feed_keys or [f["feed_key"] for f in CONFIGURED_FEEDS]) if k in FEED_BY_KEY]
    if not targets:
        raise ValueError("No valid feed_keys selected")

    with connect(resolved_root) as db:
        prev_succ_map = {
            str(r[0]): r[1]
            for r in db.execute(
                "SELECT feed_key, max(last_success_at) FROM feed_sync_state WHERE instrument_id = '__FEED__' OR instrument_id = 'INDIRLTLT01STM' GROUP BY feed_key"
            ).fetchall()
        }

    # If delivery & futures_oi both run, keep single NSE archive network pass when both included
    nse_aux_cache: dict[str, Any] | None = None
    feed_outcomes: dict[str, Any] = {}
    succeeded = 0
    failed = 0
    total_missed_recovered = 0
    max_lookback = lookback_sessions

    for fk in targets:
        missed_slots = count_missed_scheduled_slots(prev_succ_map.get(fk), now_ist=now_ist)
        missed_cnt = len(missed_slots)
        eff_lookback = max(max_lookback, missed_cnt + 4)

        try:
            if fk in ("futures_oi", "delivery"):
                if nse_aux_cache is None:
                    nse_aux_cache = sync_nse_aux_archives_and_reconcile(lookback_sessions=eff_lookback, root=resolved_root)
                res = nse_aux_cache
                # Record specific feed sync state from cached NSE aux result
                meta = FEED_BY_KEY[fk]
                latest_k = "latest_participant_oi_date" if fk == "futures_oi" else "latest_delivery_date"
                ins_k = "participant_oi_inserted" if fk == "futures_oi" else "delivery_inserted"
                extra_ins = int(res.get("fno_bhav_inserted") or 0) if fk == "futures_oi" else 0
                tot_ins = int(res.get(ins_k) or 0) + extra_ins
                latest_obs = res.get(latest_k)
                if fk == "futures_oi" and res.get("latest_fno_bhav_date"):
                    if not latest_obs or str(res["latest_fno_bhav_date"]) > str(latest_obs):
                        latest_obs = str(res["latest_fno_bhav_date"])
                errs = res.get("errors") or []
                rel_errs = [e for e in errs if ("delivery" in e if fk == "delivery" else ("participant_oi" in e or "fo_bhav" in e))]
                st_f = "OK" if (not rel_errs and latest_obs) else ("PARTIAL" if latest_obs else "FAILED")
                with connect(resolved_root) as db:
                    _upsert_feed_sync_row(
                        db,
                        feed_key=fk,
                        source_key=str(meta["source_key"]),
                        instrument_id="__FEED__",
                        timeframe="1d",
                        frequency=str(meta["frequency"]),
                        attempt_iso=attempt_iso,
                        success_iso=attempt_iso if st_f == "OK" else None,
                        latest_obs=latest_obs,
                        next_run_iso=next_run_iso,
                        status=st_f,
                        failure_kind="provider_error" if rel_errs else None,
                        last_error="; ".join(rel_errs) if rel_errs else None,
                        rows_added=tot_ins,
                        missed_recovered=missed_cnt if st_f == "OK" else 0,
                        details={
                            "rows_added": tot_ins,
                            "latest_actual_obs": latest_obs,
                            "delivery_rows": res.get("delivery_rows"),
                            "participant_oi_rows": res.get("participant_oi_rows"),
                            "fno_bhav_rows": res.get("fno_bhav_rows"),
                        },
                    )
                outcome = {"status": st_f, "rows_added": tot_ins, "latest_actual_obs": latest_obs, "errors": rel_errs}
            else:
                outcome = _sync_single_feed(
                    fk,
                    lookback_sessions=eff_lookback,
                    attempt_iso=attempt_iso,
                    next_run_iso=next_run_iso,
                    missed_cnt=missed_cnt,
                    root=resolved_root,
                )

            feed_outcomes[fk] = outcome
            st_val = str(outcome.get("status") or "OK")
            if st_val in ("OK", "PARTIAL"):
                succeeded += 1
                total_missed_recovered = max(total_missed_recovered, missed_cnt)
            elif st_val == "NEEDS_DATA":
                # Honest missing official source — counted separately from hard crashes, recorded cleanly
                pass
            else:
                failed += 1
        except Exception as exc:
            failed += 1
            err_msg = f"{type(exc).__name__}: {exc}"
            feed_outcomes[fk] = {"status": "FAILED", "error": err_msg}
            meta = FEED_BY_KEY[fk]
            with connect(resolved_root) as db:
                _upsert_feed_sync_row(
                    db,
                    feed_key=fk,
                    source_key=str(meta["source_key"]),
                    instrument_id="__FEED__",
                    timeframe=str(meta["timeframe"]),
                    frequency=str(meta["frequency"]),
                    attempt_iso=attempt_iso,
                    success_iso=None,
                    latest_obs=None,
                    next_run_iso=next_run_iso,
                    status="FAILED",
                    failure_kind="exception",
                    last_error=err_msg,
                    rows_added=0,
                    missed_recovered=0,
                    details={"error": err_msg},
                )

    if (
        feed_keys is None
        and trigger_kind in {"timer", "startup_catchup", "daily"}
        and os.getenv("QUANTDESK_DAILY_RESEARCH", "1") != "0"
    ):
        from .daily import collect

        try:
            result = collect(resolved_root)
            feed_outcomes["daily_research"] = {k: v for k, v in result.items() if k != "tasks"}
        except Exception as exc:  # noqa: BLE001 - isolate provider failures
            feed_outcomes["daily_research"] = {"status": "failed", "reason": type(exc).__name__}
        targets.append("daily_research")
        if feed_outcomes["daily_research"].get("status") == "ok":
            succeeded += 1
        else:
            failed += 1
    fin_ist = datetime.now(IST).isoformat()
    run_status = "OK" if failed == 0 else ("PARTIAL" if succeeded > 0 else "FAILED")
    summary = {
        "run_id": run_id,
        "trigger_kind": trigger_kind,
        "started_at": attempt_iso,
        "finished_at": fin_ist,
        "next_run_ist": next_run_iso,
        "status": run_status,
        "feeds_attempted": len(targets),
        "feeds_succeeded": succeeded,
        "feeds_failed": failed,
        "missed_recovered": total_missed_recovered,
        "feeds": feed_outcomes,
    }
    with connect(resolved_root) as db:
        db.execute(
            "INSERT OR REPLACE INTO scheduler_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                run_id,
                trigger_kind,
                attempt_iso,
                fin_ist,
                run_status,
                len(targets),
                succeeded,
                failed,
                total_missed_recovered,
                json.dumps(summary, default=str),
            ],
        )
    return summary


def recover_missed_runs(
    *,
    now_ist: datetime | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    """Recover missed scheduled weekday slots if the workstation/Kali host was offline."""
    resolved_root = Path(root) if root is not None else get_root()
    ref_ist = now_ist.astimezone(IST) if now_ist else datetime.now(IST)
    with connect(resolved_root) as db:
        raw_runs = [
            {
                "rowid": r[0],
                "run_id": r[1],
                "trigger_kind": r[2],
                "started_at": r[3],
                "finished_at": r[4],
                "status": r[5],
                "feeds_attempted": int(r[6] or 0),
                "feeds_succeeded": int(r[7] or 0),
                "feeds_failed": int(r[8] or 0),
                "missed_recovered": int(r[9] or 0),
            }
            for r in db.execute(
                "SELECT rowid, run_id, trigger_kind, started_at, finished_at, status, feeds_attempted, feeds_succeeded, feeds_failed, missed_recovered FROM scheduler_runs ORDER BY rowid DESC LIMIT 50"
            ).fetchall()
        ]
    sel = classify_and_select_scheduler_runs(raw_runs, now_ist=ref_ist)
    auth_run = sel.get("authoritative_last_run")
    last_fin = auth_run.get("finished_at") if auth_run else None
    missed = count_missed_scheduled_slots(last_fin, now_ist=ref_ist)
    if not missed:
        return {
            "recovered": False,
            "missed_slots": [],
            "next_run_ist": compute_next_scheduled_run_ist(ref_ist),
        }
    summary = run_scheduled_sync(
        trigger_kind="startup_catchup",
        lookback_sessions=max(10, len(missed) + 4),
        root=resolved_root,
    )
    summary["recovered"] = True
    summary["missed_slots"] = missed
    return summary


def maybe_schedule_startup_catchup(root: Path | None = None) -> bool:
    """Safely launch missed-slot catch-up on server startup without delaying offline/synthetic unit tests."""
    resolved_root = Path(root) if root is not None else get_root()
    if os.environ.get("QUANTDESK_DISABLE_CATCHUP", "") == "1":
        return False
    auto_flag = os.environ.get("QUANTDESK_AUTO_CATCHUP", "") == "1"
    is_default_ws = resolved_root.resolve() == Path("private-data/workstation").resolve()
    if not auto_flag and not is_default_ws:
        return False

    key = str(resolved_root.resolve())
    with _CATCHUP_LOCK:
        existing = _CATCHUP_THREADS.get(key)
        if existing and existing.is_alive():
            return False

        def _worker() -> None:
            try:
                recover_missed_runs(root=resolved_root)
            except Exception:
                # Never crash server process on background catch-up transport errors
                pass

        t = threading.Thread(target=_worker, name="qd-startup-catchup", daemon=True)
        _CATCHUP_THREADS[key] = t
        t.start()
    return True


def _live_table_watermarks(root: Path | None = None, *, db: Any = None) -> dict[str, dict[str, Any]]:
    """Inspect real persisted tables so F8 displays truthful dates/counts even before first scheduler run."""
    out: dict[str, dict[str, Any]] = {}

    def _collect(conn: Any) -> None:
        # 1. Daily OHLCV
        r1d = conn.execute(
            "SELECT count(DISTINCT instrument_id), min(end_date), max(end_date), coalesce(sum(row_count), 0), max(ingested_at) FROM market_bars_catalog WHERE timeframe='1d' AND segment IN ('NSE_EQ', 'NSE_INDEX')"
        ).fetchone()
        lag_rows = conn.execute(
            """
            SELECT symbol, instrument_id, max(end_date) me
            FROM market_bars_catalog
            WHERE timeframe='1d' AND segment IN ('NSE_EQ', 'NSE_INDEX')
            GROUP BY symbol, instrument_id
            HAVING max(end_date) < (SELECT max(end_date) FROM market_bars_catalog WHERE timeframe='1d' AND segment IN ('NSE_EQ', 'NSE_INDEX'))
            ORDER BY me ASC, symbol
            LIMIT 10
            """
        ).fetchall()
        out["daily_prices"] = {
            "instruments": int(r1d[0] or 0) if r1d else 0,
            "min_instrument_obs": str(r1d[1])[:10] if r1d and r1d[1] else None,
            "latest_actual_obs": str(r1d[2])[:10] if r1d and r1d[2] else None,
            "total_rows": int(r1d[3] or 0) if r1d else 0,
            "ingested_at": r1d[4] if r1d else None,
            "lagging_sample": [{"symbol": str(r[0]), "latest_actual_obs": str(r[2])[:10]} for r in lag_rows],
        }

        # 2. Intraday OHLCV
        rin = conn.execute(
            "SELECT count(DISTINCT instrument_id || '|' || timeframe), min(end_date), max(end_date), coalesce(sum(row_count), 0), max(ingested_at) FROM market_bars_catalog WHERE timeframe IN ('1h', '15m', '5m')"
        ).fetchone()
        out["intraday_bars"] = {
            "instruments": int(rin[0] or 0) if rin else 0,
            "min_instrument_obs": str(rin[1])[:10] if rin and rin[1] else None,
            "latest_actual_obs": str(rin[2])[:10] if rin and rin[2] else None,
            "total_rows": int(rin[3] or 0) if rin else 0,
            "ingested_at": rin[4] if rin else None,
        }

        # 3. Daily FII/DII Cash vs Monthly reference
        rcash = conn.execute(
            "SELECT count(*), max(session_date), max(fetched_at) FROM fii_dii_cash_flows WHERE frequency='daily' AND quality_disposition != 'REFERENCE_ONLY'"
        ).fetchone()
        rmon = conn.execute(
            "SELECT count(*), max(session_date) FROM fii_dii_cash_flows WHERE frequency='monthly'"
        ).fetchone()
        out["cash_fii_dii"] = {
            "total_rows": int(rcash[0] or 0) if rcash else 0,
            "latest_actual_obs": str(rcash[1])[:10] if rcash and rcash[1] else None,
            "ingested_at": rcash[2] if rcash else None,
            "monthly_ref_rows": int(rmon[0] or 0) if rmon else 0,
            "monthly_ref_latest": str(rmon[1])[:10] if rmon and rmon[1] else None,
        }

        # 4. Futures OI
        rpoi = conn.execute("SELECT count(*), max(session_date), max(fetched_at) FROM fno_participant_positions").fetchone()
        rfo = conn.execute("SELECT count(*), max(date), max(available_at) FROM fno_bhav_oi").fetchone()
        fo_cands = [str(x)[:10] for x in (rpoi[1] if rpoi else None, rfo[1] if rfo else None) if x]
        out["futures_oi"] = {
            "total_rows": int((rpoi[0] or 0) if rpoi else 0) + int((rfo[0] or 0) if rfo else 0),
            "latest_actual_obs": max(fo_cands) if fo_cands else None,
            "ingested_at": (rpoi[2] if rpoi and rpoi[2] else None) or (rfo[2] if rfo else None),
        }

        # 5. Delivery
        rdel = conn.execute("SELECT count(*), max(date), max(available_at) FROM delivery_daily").fetchone()
        out["delivery"] = {
            "total_rows": int(rdel[0] or 0) if rdel else 0,
            "latest_actual_obs": str(rdel[1])[:10] if rdel and rdel[1] else None,
            "ingested_at": rdel[2] if rdel else None,
        }

        # 6. Macro
        rmac = conn.execute("SELECT count(*), max(date), max(available_at) FROM macro_series").fetchone()
        out["macro"] = {
            "total_rows": int(rmac[0] or 0) if rmac else 0,
            "latest_actual_obs": str(rmac[1])[:10] if rmac and rmac[1] else None,
            "ingested_at": rmac[2] if rmac else None,
        }

        # 7. Rates
        rrates = conn.execute(
            "SELECT count(*), max(observation_date), max(fetched_at) FROM macro_observations WHERE series_id IN ('IRSTCI01INM156N', 'BIS_IN_POLICY_RATE')"
        ).fetchone()
        out["rates"] = {
            "total_rows": int(rrates[0] or 0) if rrates else 0,
            "latest_actual_obs": str(rrates[1])[:10] if rrates and rrates[1] else None,
            "ingested_at": rrates[2] if rrates else None,
        }

        # 8. Bonds
        rbond = conn.execute(
            "SELECT count(*), max(observation_date), max(fetched_at) FROM macro_observations WHERE series_id = 'INDIRLTLT01STM'"
        ).fetchone()
        out["bonds"] = {
            "total_rows": int(rbond[0] or 0) if rbond else 0,
            "latest_actual_obs": str(rbond[1])[:10] if rbond and rbond[1] else None,
            "ingested_at": rbond[2] if rbond else None,
        }

        # 9. Valuations
        rval = conn.execute("SELECT count(*), max(session_date), max(fetched_at) FROM index_valuations").fetchone()
        out["valuations"] = {
            "total_rows": int(rval[0] or 0) if rval else 0,
            "latest_actual_obs": str(rval[1])[:10] if rval and rval[1] else None,
            "ingested_at": rval[2] if rval else None,
        }

        # 10. Membership
        mem = _membership_audit(root, db=conn)
        out["membership"] = {
            "total_rows": mem["verified_rows"] or mem["backfill_rows"],
            "verified_rows": mem["verified_rows"],
            "backfill_rows": mem["backfill_rows"],
            "latest_actual_obs": mem["latest_actual_obs"],
            "ingested_at": None,
            "error": mem["error"],
        }

    if db is not None:
        _collect(db)
    else:
        with connect(root) as conn:
            _collect(conn)
    return out


def get_scheduler_status(*, root: Path | None = None) -> dict[str, Any]:
    """Return full 10-feed status matrix, per-instrument lag metrics, and recent scheduler runs for F8."""
    resolved_root = Path(root) if root is not None else get_root()
    now_ist = datetime.now(IST)
    next_run_ist = compute_next_scheduled_run_ist(now_ist)

    with connect(resolved_root) as db:
        live = _live_table_watermarks(resolved_root, db=db)
        sync_rows = {}
        for r in db.execute(
            """
            SELECT feed_key, source_key, instrument_id, timeframe, frequency,
                   last_attempt_at, last_success_at, latest_actual_obs, next_run_at,
                   status, failure_kind, last_error, rows_added, missed_periods_recovered, details_json
            FROM feed_sync_state
            WHERE instrument_id = '__FEED__' OR instrument_id = 'INDIRLTLT01STM'
            ORDER BY updated_at DESC
            """
        ).fetchall():
            fk = str(r[0])
            if fk not in sync_rows:
                sync_rows[fk] = {
                    "last_attempt_at": r[5],
                    "last_success_at": r[6],
                    "latest_actual_obs": r[7],
                    "next_run_at": r[8],
                    "status": r[9],
                    "failure_kind": r[10],
                    "last_error": r[11],
                    "rows_added": int(r[12] or 0),
                    "missed_periods_recovered": int(r[13] or 0),
                    "details": json.loads(r[14]) if r[14] else {},
                }

        raw_runs = [
            {
                "rowid": r[0],
                "run_id": r[1],
                "trigger_kind": r[2],
                "started_at": r[3],
                "finished_at": r[4],
                "status": r[5],
                "feeds_attempted": int(r[6] or 0),
                "feeds_succeeded": int(r[7] or 0),
                "feeds_failed": int(r[8] or 0),
                "missed_recovered": int(r[9] or 0),
            }
            for r in db.execute(
                "SELECT rowid, run_id, trigger_kind, started_at, finished_at, status, feeds_attempted, feeds_succeeded, feeds_failed, missed_recovered FROM scheduler_runs ORDER BY rowid DESC LIMIT 50"
            ).fetchall()
        ]
        sel_runs = classify_and_select_scheduler_runs(raw_runs, now_ist=now_ist)
        runs = sel_runs["recent_runs"][:10]
        tracked_inst_count = int(
            db.execute("SELECT count(*) FROM feed_sync_state WHERE instrument_id != '__FEED__'").fetchone()[0] or 0
        )

    feeds_out: list[dict[str, Any]] = []
    for meta in CONFIGURED_FEEDS:
        fk = str(meta["feed_key"])
        sr = sync_rows.get(fk, {})
        lv = live.get(fk, {})
        tot_rows = int(lv.get("total_rows") or 0)
        latest_obs = lv.get("latest_actual_obs") or sr.get("latest_actual_obs")

        # Determine authoritative feed status
        if fk == "membership" and int(lv.get("verified_rows") or 0) == 0:
            st = "NEEDS DATA"
            err_msg = lv.get("error") or sr.get("last_error")
        elif fk == "cash_fii_dii" and tot_rows == 0:
            st = "NEEDS DATA"
            ref_info = f"Monthly Moneycontrol reference rows ({lv.get('monthly_ref_rows', 0)}m up to {lv.get('monthly_ref_latest') or '—'}) kept separate; daily NSE cash missing."
            err_msg = sr.get("last_error") or ref_info
        elif sr.get("status") == "TOKEN_EXPIRED":
            st = "TOKEN_EXPIRED"
            err_msg = sr.get("last_error")
        elif sr.get("status"):
            raw_st = str(sr["status"])
            st = "NEEDS DATA" if raw_st == "NEEDS_DATA" else raw_st
            err_msg = sr.get("last_error")
        elif tot_rows == 0:
            st = "NEEDS DATA"
            err_msg = lv.get("error") or "No observations persisted yet."
        else:
            st = "OK"
            err_msg = None

        feeds_out.append({
            "feed_key": fk,
            "label": meta["label"],
            "source_key": meta["source_key"],
            "source": meta["source"],
            "timeframe": meta["timeframe"],
            "frequency": meta["frequency"],
            "schedule_ist": meta["schedule_ist"],
            "last_successful_fetch": sr.get("last_success_at") or lv.get("ingested_at"),
            "last_attempt_at": sr.get("last_attempt_at"),
            "latest_actual_observation": latest_obs,
            "next_run_ist": sr.get("next_run_at") or next_run_ist,
            "status": st,
            "failure_kind": sr.get("failure_kind"),
            "last_error": err_msg,
            "persisted_rows": tot_rows,
            "rows_added_last_run": int(sr.get("rows_added") or 0),
            "missed_periods_recovered": int(sr.get("missed_periods_recovered") or 0),
            "lagging_sample": lv.get("lagging_sample", []),
        })

    return {
        "timezone": "Asia/Kolkata",
        "current_time_ist": now_ist.isoformat(),
        "next_scheduled_run_ist": next_run_ist,
        "tracked_instrument_watermarks": tracked_inst_count,
        "feeds": feeds_out,
        "recent_runs": runs,
        "authoritative_last_run": sel_runs["authoritative_last_run"],
        "clock_anomaly_count": sel_runs["clock_anomaly_count"],
        "clock_anomaly_runs": sel_runs["clock_anomaly_runs"],
    }


def _try_api_scheduler_call(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    base_url: str | None = None,
) -> dict[str, Any] | None:
    """Delegate scheduler CLI call to running workstation server when it holds the DuckDB write lock."""
    import httpx

    url_base = (base_url or os.environ.get("QUANTDESK_API_URL") or "http://127.0.0.1:8767").rstrip("/")
    try:
        with httpx.Client(timeout=7200.0) as client:
            h = client.get(f"{url_base}/api/capabilities", timeout=2.0)
            if h.status_code != 200:
                return None
            if method.upper() == "GET":
                r = client.get(f"{url_base}{path}")
            else:
                r = client.post(f"{url_base}{path}", json=json_body or {})
            if r.status_code == 200:
                return r.json()
    except httpx.TransportError:
        return None
    return None


def _main() -> None:
    parser = argparse.ArgumentParser(description="QuantDesk India Multi-Feed Scheduler")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="Run scheduled feed refresh across configured feeds")
    p_run.add_argument("--trigger", default="manual")
    p_run.add_argument("--feeds", nargs="*", default=None)
    p_run.add_argument("--lookback", type=int, default=10)
    p_run.add_argument("--catchup", action="store_true")
    sub.add_parser("catchup", help="Recover missed scheduled runs if workstation was offline")
    sub.add_parser("status", help="Print JSON feed sync and next-run status")

    args = parser.parse_args()
    if args.cmd == "status":
        try:
            print(json.dumps(get_scheduler_status(), indent=2))
        except Exception as exc:
            if "Conflicting lock" in str(exc) or "lock" in str(exc).lower():
                api_res = _try_api_scheduler_call("GET", "/api/market/scheduler-status")
                if api_res is not None:
                    print(json.dumps(api_res, indent=2))
                    return
            raise
    elif args.cmd == "catchup":
        try:
            print(json.dumps(recover_missed_runs(), indent=2))
        except Exception as exc:
            if "lock" in str(exc).lower():
                api_res = _try_api_scheduler_call("POST", "/api/market/scheduler/run", json_body={"trigger_kind": "startup_catchup"})
                if api_res is not None:
                    print(json.dumps(api_res, indent=2))
                    return
            raise
    elif args.cmd == "run":
        try:
            if args.catchup:
                rec = recover_missed_runs()
                if rec.get("recovered"):
                    print(json.dumps(rec, indent=2))
                    return
            print(
                json.dumps(
                    run_scheduled_sync(
                        trigger_kind=args.trigger,
                        feed_keys=args.feeds,
                        lookback_sessions=args.lookback,
                    ),
                    indent=2,
                )
            )
        except Exception as exc:
            if "lock" in str(exc).lower():
                api_res = _try_api_scheduler_call(
                    "POST",
                    "/api/market/scheduler/run",
                    json_body={
                        "trigger_kind": args.trigger,
                        "feed_keys": args.feeds,
                        "lookback_sessions": args.lookback,
                    },
                )
                if api_res is not None:
                    print(json.dumps(api_res, indent=2))
                    return
            raise


if __name__ == "__main__":
    _main()
