"""Verify historical-source acceptance by invoking the actual CLI twice."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

with tempfile.TemporaryDirectory() as folder:
    command = [sys.executable, "-m", "quantdesk.market_replay", "--db",
               str(Path(folder) / "test.sqlite"), "archive"]
    first = subprocess.check_output(command + sys.argv[1:])
    if subprocess.check_output(command) != first:
        raise ValueError("Cached replay differs from source replay")
    report = json.loads(first)
    gold = report["mcx_gold_dec_2025"]
    currency = report["nse_usdinr_aug_2026"]
    expected = (252, 94, 93, "17590.0", "120.0000000")
    actual = (gold["observations"], gold["zero_volume_sessions"], len(gold["signals"]),
              gold["gross_price_points"], currency["one_long_lot_change_inr"])
    if actual != expected:
        raise ValueError(f"Archive regression: {actual}")
    if any(row["signal_date"] >= row["session"] for row in gold["signals"]):
        raise ValueError("Signal used a current or future close")
    print("PASS: three pinned market archives, signal chronology, settlement change and cache replay")
