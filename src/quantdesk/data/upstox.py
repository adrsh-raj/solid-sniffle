"""Validate a saved Upstox daily response and preserve receipt-time visibility."""
import argparse
import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Timestamp requires a timezone offset")
    return stamp


@dataclass(frozen=True)
class Snapshot:
    received: datetime
    sha256: str
    sessions: tuple

    def as_of(self, cutoff):
        if instant(cutoff) < self.received:
            raise ValueError("Response unavailable at decision time")
        return self.sessions


class NoDailyCandles(ValueError):
    """Successful provider response containing an empty candle list."""


def inspect(raw, received_at):
    received = instant(received_at)
    payload = json.loads(raw)
    if payload.get("status") != "success":
        raise ValueError("Unsuccessful Upstox response")
    candles = payload["data"]["candles"]
    if not isinstance(candles, list):
        raise ValueError("Expected a daily candle list")
    if not candles:
        raise NoDailyCandles("Empty daily response")
    days = set()
    for candle in candles:
        stamp = instant(candle[0])
        day = stamp.astimezone(ZoneInfo("Asia/Kolkata")).date()
        o, h, l, c = map(float, candle[1:5])
        if not all(math.isfinite(v) and v > 0 for v in (o,h,l,c)) or not l <= min(o,c) <= max(o,c) <= h:
            raise ValueError("Invalid OHLC")
        if type(candle[5]) is not int or candle[5] < 0:
            raise ValueError("Invalid volume")
        if day in days or stamp > received:
            raise ValueError("Duplicate session or future candle")
        days.add(day)
    return Snapshot(received, hashlib.sha256(raw).hexdigest(), tuple(sorted(days)))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("response", type=Path)
    cli.add_argument("--received-at", required=True)
    args = cli.parse_args()
    snapshot = inspect(args.response.read_bytes(), args.received_at)
    print(json.dumps(dict(sha256=snapshot.sha256, observed=len(snapshot.sessions),
                          first=str(snapshot.sessions[0]), last=str(snapshot.sessions[-1]),
                          received_at=snapshot.received.isoformat())))
