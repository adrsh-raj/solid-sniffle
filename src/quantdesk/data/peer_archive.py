"""Pinned, fixed peer basket. Membership labels are research definitions."""
import csv
from datetime import date
import io
from math import isfinite
import sqlite3
from pathlib import Path

from ..market_replay import read_source
from .panel import Bar

REV = "da4ed35f2474b2f9fafd85ccc15877b178f6ce69"
SOURCE = "https://raw.githubusercontent.com/Ram9219/NIFTY-50-Stock-Market-Data-2000---2022-"
FILES = {
    "AXISBANK": ("banks", "c18be70ea4ce5817913147178adb977054e6230d"),
    "HDFCBANK": ("banks", "f7a65d8daf3a63b9eba708324e56d9f4e3c2bed6"),
    "ICICIBANK": ("banks", "5688beea740af1e753e5886ac04312b7045c5c21"),
    "INFY": ("IT services", "6be71cd019ca23750cbe60cdfa80ebd2881bdf96"),
    "TCS": ("IT services", "14054c09e9daeccb4cab53fabd53c859ad20fc07"),
    "WIPRO": ("IT services", "405ea6a4eee9b3ac181e2a8b31a895c4195f3357"),
}


def load_peers(store, first, last, files=None):
    Path(store).parent.mkdir(parents=True, exist_ok=True)
    panel, receipts = {}, {}
    with sqlite3.connect(store) as db:
        db.execute("CREATE TABLE IF NOT EXISTS receipt(url TEXT PRIMARY KEY, body BLOB, digest TEXT, received TEXT)")
        for name, (industry, blob) in FILES.items():
            filename = name + ".csv"
            url = f"{SOURCE}/{REV}/{filename}"
            raw, receipts[name] = read_source(db, url, local=files / filename if files else None, blob=blob)
            for r in csv.DictReader(io.StringIO(raw.decode())):
                day = date.fromisoformat(r["Date"]).isoformat()
                if first <= day <= last:
                    o,h,l,c = [float(r[k]) for k in ("Open","High","Low","Close")]
                    volume = int(r["Volume"])
                    rows = panel.setdefault(day, {})
                    if (name in rows or volume <= 0 or not all(map(isfinite,(o,h,l,c)))
                            or not 0 < l <= min(o,c) <= max(o,c) <= h):
                        raise ValueError(f"Invalid source row {name} {day}")
                    # No overnight position. No dividend or split term inferred from this file.
                    rows[name] = Bar(o,c,volume,True,industry,1,0,None)
    if not panel or any(set(rows) != set(FILES) for rows in panel.values()):
        raise ValueError("Incomplete fixed peer panel")
    return panel, receipts
