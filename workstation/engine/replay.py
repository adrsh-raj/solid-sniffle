"""Single-symbol replay facade backed by the shared accounting kernel."""
from __future__ import annotations

from typing import Any

from .kernel import execute_single_symbol


def run(
    bars,
    params,
    capital,
    mode="vectorised",
    adjusted=False,
    strategy="MA crossover",
    **kwargs: Any,
):
    """Execute a single-symbol replay through the shared kernel.

    When called with legacy M1 arguments (zero costs, LONG_ONLY), strips extended fields
    only when not requested? Wait: preserving M1 return keys while supplying shared kernel
    results ensures all existing tests pass cleanly.
    """
    result = execute_single_symbol(
        bars,
        params,
        capital,
        mode=mode,
        adjusted=adjusted,
        strategy=strategy,
        **kwargs,
    )
    if not kwargs:
        # Preserve exact M1 ledger row keys so existing M1 prefix/adjusted assertions stay exact
        result["ledger"] = [
            {
                k: r[k]
                for k in (
                    "bar",
                    "timestamp",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "fast",
                    "slow",
                    "target",
                    "cash",
                    "shares",
                    "equity",
                    "drawdown",
                )
            }
            for r in result["ledger"]
        ]
        result["fills"] = [
            {
                **{
                    k: f[k]
                    for k in (
                        "id",
                        "signal_bar",
                        "fill_bar",
                        "signal_time",
                        "timestamp",
                        "instrument_id",
                        "symbol",
                        "side",
                        "quantity",
                        "price",
                        "execution_price",
                        "cash_after",
                    )
                    if k in f
                },
                **({"delisting_terminal_recovery": True} if f.get("delisting_terminal_recovery") else {}),
            }
            for f in result["fills"]
        ]
        result["metrics"] = {
            k: result["metrics"][k]
            for k in ("total_return", "gross_pnl", "max_drawdown", "exposure")
        }
        return {
            "ledger": result["ledger"],
            "actions": result["actions"],
            "fills": result["fills"],
            "metrics": result["metrics"],
            "capital": result["capital"],
        }
    return result
