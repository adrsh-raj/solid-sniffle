"""Deterministic synthetic data generator with explicit SYNTHETIC provenance and planted/null modes."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")
SyntheticMode = Literal[
    "planted_trend",
    "planted_reversion",
    "planted_lead_lag",
    "planted_cointegrated",
    "null_random_walk",
]

_DEFAULT_SECTOR_MAP: list[tuple[str, str, str]] = [
    ("SYN_BANK_A", "Banks", "Private Sector Bank"),
    ("SYN_BANK_B", "Banks", "Public Sector Bank"),
    ("SYN_IT_A", "IT", "IT Services"),
    ("SYN_IT_B", "IT", "Software Products"),
    ("SYN_AUTO_A", "Auto", "Passenger Vehicles"),
    ("SYN_PHARMA_A", "Pharma", "Pharmaceuticals"),
]


def _trading_dates(start: date, periods: int) -> list[pd.Timestamp]:
    days: list[pd.Timestamp] = []
    cur = start
    while len(days) < periods:
        if cur.weekday() < 5:
            days.append(pd.Timestamp(datetime(cur.year, cur.month, cur.day, 0, 0, tzinfo=IST)))
        cur += timedelta(days=1)
    return days


def generate_synthetic_dataset(
    *,
    seed: int = 314159,
    periods: int = 180,
    start_date: str = "2024-01-01",
    mode: SyntheticMode = "planted_trend",
    symbols: list[str] | None = None,
    include_corporate_actions: bool = True,
    include_membership_changes: bool = True,
) -> dict[str, Any]:
    """Generate deterministic, explicitly labelled SYNTHETIC OHLCV bars plus PIT membership and corporate actions.

    Never returns real-data flags; `synthetic` is unconditionally True.
    """
    rng = np.random.default_rng(seed)
    dates = _trading_dates(date.fromisoformat(start_date), periods)
    universe = symbols or [row[0] for row in _DEFAULT_SECTOR_MAP]
    sector_lookup = {s: sec for s, sec, _ in _DEFAULT_SECTOR_MAP}
    industry_lookup = {s: ind for s, _, ind in _DEFAULT_SECTOR_MAP}

    rows: list[dict[str, Any]] = []
    instruments: list[dict[str, Any]] = []
    membership_intervals: list[dict[str, Any]] = []
    corporate_actions: list[dict[str, Any]] = []

    n = len(dates)
    # Market factor & regime schedule (0=low-vol trend, 1=high-vol mean-reversion)
    regime = np.zeros(n, dtype=int)
    if n >= 60:
        regime[n // 3 : (2 * n) // 3] = 1
    market_rets = np.where(
        regime == 0,
        rng.normal(0.0006, 0.009, n),
        rng.normal(0.0, 0.020, n),
    )

    leader_shocks = rng.normal(0.0, 0.014, n)
    coint_spread = np.zeros(n)
    for t in range(1, n):
        coint_spread[t] = 0.72 * coint_spread[t - 1] + rng.normal(0.0, 0.01)

    for idx, sym in enumerate(universe):
        sector = sector_lookup.get(sym, "IT" if idx % 2 == 0 else "Banks")
        industry = industry_lookup.get(sym, "IT Services" if idx % 2 == 0 else "Private Sector Bank")
        iid = f"SYNTH|{sym}"
        instruments.append({
            "instrument_id": iid,
            "exchange": "SYNTH",
            "segment": "NSE_EQ",
            "isin": None,
            "symbol": sym,
            "sector": sector,
            "industry": industry,
            "lot_size": 1,
            "multiplier": 1.0,
            "currency": "INR",
            "synthetic": True,
        })

        # Historical membership: last symbol exits mid-way if enabled
        if include_membership_changes and len(universe) > 2 and idx == len(universe) - 1 and n >= 40:
            exit_date = dates[n // 2].date().isoformat()
            membership_intervals.append({
                "universe_id": "SYNTH_NIFTY",
                "instrument_id": iid,
                "symbol": sym,
                "effective_from": dates[0].date().isoformat(),
                "effective_to": exit_date,
                "available_at": dates[0].isoformat(),
                "source": "SYNTHETIC generator",
                "is_member": True,
            })
        else:
            membership_intervals.append({
                "universe_id": "SYNTH_NIFTY",
                "instrument_id": iid,
                "symbol": sym,
                "effective_from": dates[0].date().isoformat(),
                "effective_to": None,
                "available_at": dates[0].isoformat(),
                "source": "SYNTHETIC generator",
                "is_member": True,
            })

        idio = rng.normal(0.0, 0.012, n)
        if mode == "null_random_walk":
            rets = rng.normal(0.0, 0.015, n)
        elif mode == "planted_trend":
            drift = 0.0012 if idx % 2 == 0 else -0.0002
            rets = drift + 0.6 * market_rets + 0.5 * idio
            # Add autocorrelation in trend mode
            for t in range(1, n):
                rets[t] += 0.18 * rets[t - 1]
        elif mode == "planted_reversion":
            rets = np.zeros(n)
            for t in range(1, n):
                rets[t] = -0.35 * rets[t - 1] + 0.5 * market_rets[t] + idio[t]
        elif mode == "planted_lead_lag":
            if idx == 0:
                rets = leader_shocks + 0.3 * market_rets
            elif idx == 1:
                lagged = np.roll(leader_shocks, 1)
                lagged[0] = 0.0
                rets = 0.75 * lagged + 0.3 * market_rets + 0.3 * idio
            else:
                rets = 0.5 * market_rets + idio
        elif mode == "planted_cointegrated":
            if idx == 0:
                rets = 0.7 * market_rets + 0.5 * idio
            elif idx == 1:
                rets = 0.7 * market_rets + np.diff(np.r_[0.0, coint_spread]) + 0.2 * idio
            else:
                rets = 0.5 * market_rets + idio
        else:
            raise ValueError(f"Unknown synthetic mode: {mode}")

        raw_closes = 100.0 * np.exp(np.cumsum(rets))
        split_bar = n // 2 if (include_corporate_actions and idx == 0 and n >= 30) else -1
        div_bar = (2 * n) // 3 if (include_corporate_actions and idx == 1 and n >= 30) else -1

        for t, ts in enumerate(dates):
            mult = 2.0 if t == split_bar else 1.0
            div = 2.5 if t == div_bar else 0.0
            scale = 2.0 if (split_bar >= 0 and t >= split_bar) else 1.0
            close_px = round(float(raw_closes[t] / scale), 2)
            prev_close = round(float((100.0 if t == 0 else raw_closes[t - 1]) / (2.0 if (split_bar >= 0 and t - 1 >= split_bar) else 1.0)), 2)
            gap = float(np.exp(rng.normal(0.0, 0.004)))
            open_px = round(max(0.05, prev_close * gap), 2)
            if t == split_bar:
                open_px = round(max(0.05, open_px / 2.0), 2)
            high_px = round(max(open_px, close_px) * (1.0 + abs(float(rng.normal(0.004, 0.002)))), 2)
            low_px = round(max(0.05, min(open_px, close_px) * (1.0 - abs(float(rng.normal(0.004, 0.002))))), 2)
            vol = int(rng.integers(15000, 60000) * scale)
            avail_ts = ts + pd.Timedelta(hours=15, minutes=45)

            rows.append({
                "timestamp": ts,
                "symbol": sym,
                "instrument_id": iid,
                "open": open_px,
                "high": high_px,
                "low": low_px,
                "close": close_px,
                "volume": vol,
                "share_multiplier": mult,
                "dividend": div,
                "available_at": avail_ts,
                "regime_label": int(regime[t]),
            })
            if mult != 1.0 or div > 0.0:
                corporate_actions.append({
                    "instrument_id": iid,
                    "symbol": sym,
                    "ex_date": ts.date().isoformat(),
                    "available_at": avail_ts.isoformat(),
                    "action_type": "split" if mult != 1.0 else "dividend",
                    "shares_per_old": mult,
                    "cash_per_old": div,
                    "supported": True,
                    "unsupported_reason": None,
                    "source": "SYNTHETIC generator",
                })

    frame = pd.DataFrame(rows)
    return {
        "name": f"SYNTHETIC · {mode} · seed {seed}",
        "kind": "synthetic",
        "synthetic": True,
        "seed": seed,
        "mode": mode,
        "adjustment": "raw",
        "frame": frame,
        "instruments": instruments,
        "membership_intervals": membership_intervals,
        "corporate_actions": corporate_actions,
    }
