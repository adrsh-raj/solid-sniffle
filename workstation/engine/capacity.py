"""Capacity curves (net Sharpe / cost drag vs AUM) and days-to-liquidate analysis."""
from __future__ import annotations

from math import ceil
from typing import Any

import pandas as pd

from .costs import CostScheduleName, SlippageModelName
from .kernel import execute_single_symbol


def days_to_liquidate(
    position_shares: int,
    trailing_adv: float,
    participation_cap: float = 0.10,
) -> float | None:
    """Compute estimated sessions needed to exit position at participation_cap of ADV."""
    if position_shares == 0:
        return 0.0
    daily_capacity = trailing_adv * participation_cap
    if daily_capacity <= 0:
        return None
    return float(abs(position_shares) / daily_capacity)


def analyze_capacity(
    bars: pd.DataFrame,
    params: Any,
    *,
    aum_levels: list[float] | None = None,
    strategy: str = "MA crossover",
    mode: str = "vectorised",
    adjusted: bool = False,
    cost_model: CostScheduleName = "india_delivery",
    slippage_model: SlippageModelName = "sqrt_impact",
    slippage_bps: float = 0.0,
    impact_bps: float = 25.0,
    participation_cap: float = 0.05,
    cost_stress: float = 1.0,
) -> dict[str, Any]:
    """Re-run identical strategy across increasing AUM tiers to quantify impact erosion."""
    tiers = aum_levels or [100_000.0, 500_000.0, 1_000_000.0, 5_000_000.0, 10_000_000.0, 50_000_000.0]
    curve: list[dict[str, Any]] = []
    max_viable_aum: float | None = None

    avg_vol = float(bars["volume"].mean()) if not bars.empty else 0.0
    last_close = float(bars["close"].iloc[-1]) if not bars.empty else 0.0

    for aum in tiers:
        if aum <= 0:
            raise ValueError("AUM tier must be strictly positive")
        res = execute_single_symbol(
            bars,
            params,
            capital=aum,
            mode=mode,
            adjusted=adjusted,
            strategy=strategy,
            cost_model=cost_model,
            slippage_model=slippage_model,
            slippage_bps=slippage_bps,
            impact_bps=impact_bps,
            cost_stress=cost_stress,
            participation_cap=participation_cap,
            include_detailed_metrics=True,
        )
        summary = res["analytics"]["summary"]
        fills = res["fills"]
        total_req = sum(int(f.get("requested_qty", f["quantity"])) for f in fills)
        total_filled = sum(int(f["quantity"]) for f in fills)
        fill_rate = (total_filled / total_req) if total_req > 0 else 1.0
        est_shares = int(aum / last_close) if last_close > 0 else 0
        dtl = days_to_liquidate(est_shares, avg_vol, participation_cap)
        net_ret = float(summary["total_return"])
        gross_ret = float(summary["gross_pnl"] / aum)
        if net_ret > 0:
            max_viable_aum = float(aum)
        curve.append({
            "aum": float(aum),
            "gross_return": gross_ret,
            "net_return": net_ret,
            "net_sharpe": summary["sharpe"],
            "total_cost": float(summary["total_cost"]),
            "cost_drag_bps": summary["cost_drag_bps"],
            "fill_rate": float(fill_rate),
            "days_to_liquidate": None if dtl is None else round(dtl, 4),
            "full_liquidation_sessions": None if dtl is None else ceil(dtl),
        })

    return {
        "strategy": strategy,
        "cost_model": cost_model,
        "slippage_model": slippage_model,
        "participation_cap": participation_cap,
        "avg_daily_volume": avg_vol,
        "max_viable_aum": max_viable_aum,
        "curve": curve,
    }
