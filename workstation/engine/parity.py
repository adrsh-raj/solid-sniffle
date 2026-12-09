"""Full event-vs-vectorised parity checks and causal look-ahead detection."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pandas as pd

from .kernel import execute_single_symbol


def check_full_parity(
    bars: pd.DataFrame,
    params: Any,
    capital: float,
    strategy: str = "MA crossover",
    **kwargs: Any,
) -> dict[str, Any]:
    """Verify full parity across fills, positions, cash, fees, NAV, risk events, and metrics."""
    ev = execute_single_symbol(bars, params, capital, mode="event", strategy=strategy, **kwargs)
    vec = execute_single_symbol(bars, params, capital, mode="vectorised", strategy=strategy, **kwargs)

    mismatches: list[str] = []
    for section in ("fills", "positions", "actions", "risk_events", "cost_attribution", "metrics"):
        if ev[section] != vec[section]:
            mismatches.append(f"Mismatch in {section}")
    if len(ev["ledger"]) != len(vec["ledger"]):
        mismatches.append("Ledger length mismatch")
    else:
        for idx, (r_e, r_v) in enumerate(zip(ev["ledger"], vec["ledger"])):
            for field in ("cash", "shares", "equity", "nav", "target", "drawdown"):
                if r_e[field] != r_v[field]:
                    mismatches.append(f"Ledger[{idx}].{field}: {r_e[field]} != {r_v[field]}")
                    break

    return {
        "parity_ok": not mismatches,
        "mismatches": mismatches,
        "event_fill_count": len(ev["fills"]),
        "vector_fill_count": len(vec["fills"]),
        "event_final_nav": ev["ledger"][-1]["nav"],
        "vector_final_nav": vec["ledger"][-1]["nav"],
    }


def detect_lookahead(
    bars: pd.DataFrame,
    runner_fn: Callable[[pd.DataFrame], dict[str, Any]],
    check_cutoff: int,
) -> dict[str, Any]:
    """Mutate future bars (> check_cutoff) and check that all earlier decisions/fills/ledger rows are unchanged.

    Returns `{causal: bool, violations: [...]}`.
    """
    if check_cutoff < 1 or check_cutoff >= len(bars) - 1:
        raise ValueError("check_cutoff must leave at least one future bar to mutate")

    baseline = runner_fn(bars.copy())
    mutated = bars.copy()
    mutated.loc[check_cutoff + 1 :, ["open", "high", "low", "close"]] *= 3.5
    mutated.loc[check_cutoff + 1 :, "volume"] = mutated.loc[check_cutoff + 1 :, "volume"] * 10 + 999
    shocked = runner_fn(mutated)

    violations: list[str] = []
    base_prefix = baseline["ledger"][: check_cutoff + 1]
    shock_prefix = shocked["ledger"][: check_cutoff + 1]
    if base_prefix != shock_prefix:
        for idx, (b_row, s_row) in enumerate(zip(base_prefix, shock_prefix)):
            if b_row != s_row:
                violations.append(f"Ledger prefix altered at bar {idx}: {b_row} vs {s_row}")
                break

    base_fills = [f for f in baseline["fills"] if f["fill_bar"] <= check_cutoff]
    shock_fills = [f for f in shocked["fills"] if f["fill_bar"] <= check_cutoff]
    if base_fills != shock_fills:
        violations.append(f"Fills <= {check_cutoff} changed under future bar mutation")

    return {
        "causal": not violations,
        "check_cutoff": check_cutoff,
        "violations": violations,
    }
