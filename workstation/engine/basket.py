"""Each symbol gets an equal initial cash sleeve, with no cross-sleeve transfers."""
from __future__ import annotations

from collections import defaultdict


def aggregate(members, capital):
    changes = defaultdict(lambda: [0.0, 0.0])
    for member in members:
        previous = cash = member["capital"]
        for bar in member["ledger"]:
            delta = changes[bar["timestamp"]]
            delta[0] += bar["equity"] - previous
            delta[1] += bar["cash"] - cash
            previous, cash = bar["equity"], bar["cash"]
    equity = cash = peak = capital
    ledger = []
    for stamp, (nav_delta, cash_delta) in sorted(changes.items()):
        equity += nav_delta
        cash += cash_delta
        peak = max(peak, equity)
        ledger.append(
            {
                "bar": len(ledger),
                "timestamp": stamp,
                "cash": cash,
                "equity": equity,
                "drawdown": 1 - equity / peak,
                "invested": equity - cash,
            }
        )
    total_cost = sum(float(m["metrics"].get("total_cost", 0.0)) for m in members)
    net_pnl = equity - capital
    gross_pnl = net_pnl + total_cost
    all_fills = sorted(
        [f for m in members for f in (m.get("fills") or [])],
        key=lambda x: (str(x.get("timestamp", "")), str(x.get("symbol", "")), int(x.get("id", 0))),
    )
    all_actions = sorted(
        [a for m in members for a in (m.get("actions") or [])],
        key=lambda x: str(x.get("timestamp", "")),
    )
    return {
        "ledger": ledger,
        "capital": capital,
        "fills": all_fills,
        "actions": all_actions,
        "fill_count": len(all_fills),
        "metrics": {
            "total_return": equity / capital - 1,
            "gross_pnl": gross_pnl,
            "net_pnl": net_pnl,
            "total_cost": total_cost,
            "max_drawdown": max(r["drawdown"] for r in ledger),
            "exposure": sum(r["invested"] > 1e-7 for r in ledger) / len(ledger),
        },
    }
