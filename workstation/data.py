"""Canonical IST bars, immutable snapshots and local research catalog."""

import hashlib
import io
import json
import os
import tempfile
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(os.getenv("QUANTDESK_HOME", "private-data/workstation"))
FIELDS = ["timestamp", "symbol", "open", "high", "low", "close", "volume"]
OPTIONAL = ["bid", "ask", "oi", "share_multiplier", "dividend"]


def digest(value):
    return hashlib.sha256(value).hexdigest()


def database():
    ROOT.mkdir(parents=True, exist_ok=True)
    db = duckdb.connect(str(ROOT / "catalog.duckdb"))
    db.execute(
        "CREATE TABLE IF NOT EXISTS datasets(id VARCHAR PRIMARY KEY, meta VARCHAR)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS runs(id VARCHAR PRIMARY KEY, result VARCHAR)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS trials(id UUID DEFAULT uuid(), run_id VARCHAR, created TIMESTAMP DEFAULT now())"
    )
    return db


def read_upload(name, raw):
    buf = io.BytesIO(raw)
    if name.lower().endswith(".csv"):
        return pd.read_csv(buf)
    if name.lower().endswith(".parquet"):
        return pd.read_parquet(buf)
    raise ValueError("Choose a CSV or Parquet file")


def snapshot(frame, mapping, name, adjustment, synthetic=False, sessions=None):
    if adjustment not in {"unknown", "raw", "vendor-adjusted"}:
        raise ValueError("Unknown adjustment status")
    if set(FIELDS) - mapping.keys() or mapping.keys() - set(FIELDS + OPTIONAL):
        raise ValueError("Map timestamp, symbol, OHLC and volume")
    if len(set(mapping.values())) != len(mapping) or set(mapping.values()) - set(
        frame.columns
    ):
        raise ValueError("Each field needs one distinct source column")
    keys = FIELDS + [k for k in OPTIONAL if k in mapping]
    bars = frame[[mapping[k] for k in keys]].copy()
    bars.columns = keys
    for field, default in (("share_multiplier", 1), ("dividend", 0)):
        if field in bars:
            bars[field] = bars[field].fillna(default)
    has_actions = any(k in mapping for k in ("share_multiplier", "dividend"))
    if has_actions and adjustment != "raw":
        raise ValueError("Action columns require raw OHLC")
    if bars.empty or bars.isna().any().any():
        raise ValueError("Empty dataset or missing mapped values")
    ts = pd.to_datetime(bars.timestamp, errors="raise", format="mixed")
    bars.timestamp = (
        ts.dt.tz_localize("Asia/Kolkata")
        if ts.dt.tz is None
        else ts.dt.tz_convert("Asia/Kolkata")
    )
    bars.symbol = bars.symbol.astype(str).str.strip()
    if bars.symbol.eq("").any():
        raise ValueError("Blank symbol")
    nums = bars.columns.difference(["symbol", "timestamp"])
    bars[nums] = bars[nums].apply(pd.to_numeric, errors="raise").astype(float)
    if not np.isfinite(bars[nums]).all().all() or bars[nums].lt(0).any().any():
        raise ValueError("Invalid numeric value")
    if (
        bars.low.le(0)
        | bars.low.gt(bars[["open", "close"]].min(axis=1))
        | bars.high.lt(bars[["open", "close"]].max(axis=1))
    ).any():
        raise ValueError("Invalid OHLC range")
    bars = bars.sort_values(["symbol", "timestamp"]).reset_index(drop=True)
    duplicates = int(bars.duplicated(["symbol", "timestamp"]).sum())
    if duplicates:
        raise ValueError(
            f"{duplicates} duplicate symbol/timestamp rows; resolve before import"
        )
    if "share_multiplier" in bars and bars.share_multiplier.le(0).any():
        raise ValueError("Share multiplier must be positive")
    group = bars.groupby("symbol")
    gaps = 0
    for _, part in group:
        dates = part.timestamp.dt.normalize().drop_duplicates()
        gaps += len(pd.bdate_range(dates.min(), dates.max()).difference(dates))
    quality = dict(
        duplicates=duplicates,
        missing_weekdays=gaps,
        weekend_rows=int((bars.timestamp.dt.weekday >= 5).sum()),
        moves_over_20pct=int(group.close.pct_change().abs().gt(0.2).sum()),
        zero_volume=int(bars.volume.eq(0).sum()),
        timezone="Asia/Kolkata",
        calendar="Weekday screen only; holidays and special sessions unverified",
    )
    calendar_hash = None
    if sessions is not None:
        if "date" not in sessions or sessions.empty:
            raise ValueError(
                "Calendar CSV needs a date column with one trading date per row"
            )
        dates = pd.DatetimeIndex(
            pd.to_datetime(sessions["date"], format="%Y-%m-%d", errors="raise")
        )
        if dates.has_duplicates or dates.hasnans:
            raise ValueError("Duplicate or missing calendar date")
        calendar = dates.tz_localize("Asia/Kolkata").sort_values()
        if (
            calendar.min() > bars.timestamp.min().normalize()
            or calendar.max() < bars.timestamp.max().normalize()
        ):
            raise ValueError("Provide a trading calendar spanning the full input range")
        calendar_hash = digest("\n".join(map(str, calendar)).encode())
        missing = off_calendar = 0
        for _, part in group:
            observed = pd.DatetimeIndex(part.timestamp.dt.normalize().unique())
            expected = calendar[
                (calendar >= observed.min()) & (calendar <= observed.max())
            ]
            missing += len(expected.difference(observed))
            off_calendar += len(observed.difference(expected))
        quality.update(
            calendar="User-supplied trading dates",
            calendar_hash=calendar_hash,
            missing_symbol_sessions=missing,
            off_calendar_symbol_sessions=off_calendar,
        )
    encoded = bars.to_csv(
        index=False, float_format="%.17g", lineterminator="\n"
    ).encode()
    identity = [adjustment, synthetic, digest(encoded)]
    if calendar_hash:
        identity.append(calendar_hash)
    key = digest(json.dumps(identity).encode())
    meta = dict(
        id=key,
        name=name,
        rows=len(bars),
        symbols=sorted(bars.symbol.unique()),
        first=str(bars.timestamp.min()),
        last=str(bars.timestamp.max()),
        synthetic=synthetic,
        adjustment=adjustment,
        has_actions=has_actions,
        quality=quality,
    )
    with database() as db:
        path = ROOT / (key + ".parquet")
        if not path.exists():
            with tempfile.NamedTemporaryFile(dir=ROOT, suffix=".parquet") as tmp:
                bars.to_parquet(tmp.name, index=False)
                # Keep temporary name until context cleanup.
                os.link(tmp.name, path)
        db.execute(
            "INSERT INTO datasets VALUES (?,?) ON CONFLICT DO NOTHING",
            [key, json.dumps(meta)],
        )
        return json.loads(
            db.execute("SELECT meta FROM datasets WHERE id=?", [key]).fetchone()[0]
        )


def seed():
    rng = np.random.default_rng(314159)
    dates = pd.bdate_range("2024-01-01", periods=180)
    prices = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.018, len(dates))))
    opens = np.r_[100.0, prices[:-1]] * np.exp(rng.normal(0, 0.004, len(dates)))
    frame = pd.DataFrame(
        dict(
            timestamp=dates,
            symbol="DEMO",
            open=opens,
            close=prices,
            high=np.maximum(opens, prices) * 1.006,
            low=np.minimum(opens, prices) * 0.994,
            volume=rng.integers(10000, 50000, len(dates)),
        )
    )
    return snapshot(
        frame, {k: k for k in FIELDS}, "Synthetic demo · seed 314159", "raw", True
    )
