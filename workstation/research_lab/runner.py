"""Extract causal multi-symbol SignalFrames from historical or synthetic datasets for Signal Lab."""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from ..strategies.channel import signals as channel_signals
from ..strategies.ma import MovingAverage, Parameters
from .signals import build_signal_frame


def extract_strategy_signal_frame(
    bars: pd.DataFrame,
    strategy_id: str,
    *,
    dataset_hash: str = "",
    params: dict[str, Any] | None = None,
    sector_map: dict[str, str] | None = None,
) -> pd.DataFrame:
    """Compute causal score observations per (timestamp, symbol) without future lookahead."""
    df = bars.copy()
    ts = pd.to_datetime(df["timestamp"], errors="raise")
    df["timestamp"] = (
        ts.dt.tz_localize("Asia/Kolkata") if ts.dt.tz is None else ts.dt.tz_convert("Asia/Kolkata")
    )
    df = df.sort_values(["symbol", "timestamp"]).reset_index(drop=True)
    p = params or {}

    if strategy_id in ("MA crossover", "Channel breakout", "Channel reversal"):
        ma_params = Parameters(fast=int(p.get("fast", 5)), slow=int(p.get("slow", 20)))
        parts: list[pd.DataFrame] = []
        for sym, grp in df.groupby("symbol", sort=False):
            g = grp.reset_index(drop=True)
            if strategy_id == "MA crossover":
                fast, slow, _ = MovingAverage().signal(g, ma_params, mode="vectorised")
                raw = (fast - slow) / slow.replace(0.0, np.nan)
            else:
                low, high, _ = channel_signals(g["close"], ma_params, "vectorised", strategy_id == "Channel reversal")
                mid = (high + low) / 2.0
                span = (high - low).replace(0.0, np.nan)
                sign = -1.0 if strategy_id == "Channel reversal" else 1.0
                raw = sign * ((g["close"] - mid) / span)
            parts.append(
                pd.DataFrame({
                    "timestamp": g["timestamp"],
                    "symbol": sym,
                    "raw_score": raw,
                })
            )
        combined = pd.concat(parts, ignore_index=True)
        return build_signal_frame(
            combined,
            strategy_id=strategy_id,
            strategy_version="1.0",
            dataset_hash=dataset_hash,
            sector_map=sector_map,
        )

    if strategy_id == "cross_sectional_momentum":
        lb = int(p.get("lookback", 20))
        parts = []
        for sym, grp in df.groupby("symbol", sort=False):
            g = grp.reset_index(drop=True)
            raw = g["close"].astype(float).pct_change(lb)
            parts.append(pd.DataFrame({"timestamp": g["timestamp"], "symbol": sym, "raw_score": raw}))
        return build_signal_frame(
            pd.concat(parts, ignore_index=True),
            strategy_id=strategy_id,
            strategy_version="1.0",
            dataset_hash=dataset_hash,
            sector_map=sector_map,
        )

    if strategy_id == "trailing_volatility":
        lb = int(p.get("lookback", 20))
        parts = []
        for sym, grp in df.groupby("symbol", sort=False):
            g = grp.reset_index(drop=True)
            rets = np.log(g["close"].astype(float)).diff()
            raw = -rets.rolling(lb).std(ddof=1)
            parts.append(pd.DataFrame({"timestamp": g["timestamp"], "symbol": sym, "raw_score": raw}))
        return build_signal_frame(
            pd.concat(parts, ignore_index=True),
            strategy_id=strategy_id,
            strategy_version="1.0",
            dataset_hash=dataset_hash,
            sector_map=sector_map,
        )

    raise ValueError(f"Unknown signal strategy_id: {strategy_id}")
