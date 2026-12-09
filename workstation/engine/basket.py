"""Each symbol gets an equal initial cash sleeve, with no cross-sleeve transfers."""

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
            dict(
                bar=len(ledger),
                timestamp=stamp,
                cash=cash,
                equity=equity,
                drawdown=1 - equity / peak,
                invested=equity - cash,
            )
        )
    return dict(
        ledger=ledger,
        capital=capital,
        fills=[],
        actions=[],
        fill_count=sum(len(m["fills"]) for m in members),
        metrics=dict(
            total_return=equity / capital - 1,
            gross_pnl=equity - capital,
            max_drawdown=max(r["drawdown"] for r in ledger),
            exposure=sum(r["invested"] > 1e-7 for r in ledger) / len(ledger),
        ),
    )
