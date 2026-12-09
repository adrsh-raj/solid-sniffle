"""Single-symbol long/cash M1 ledger. All timestamps refer to bar labels."""

from math import floor, isfinite
from ..strategies.channel import signals

from ..strategies.ma import MovingAverage


def run(
    bars, params, capital, mode="vectorised", adjusted=False, strategy="MA crossover"
):
    signal_bars = bars
    scale = None
    if adjusted:
        # Forward-only total-return chain. A future ex-date never changes an earlier signal.
        ratio = (
            bars.close * bars.get("share_multiplier", 1) + bars.get("dividend", 0)
        ) / bars.close.shift()
        adjusted_close = ratio.fillna(1).cumprod() * bars.close.iloc[0]
        signal_bars = bars.assign(close=adjusted_close)
        scale = adjusted_close / bars.close
    if strategy == "MA crossover":
        fast, slow, targets = MovingAverage().signal(signal_bars, params, mode)
    elif strategy in ("Channel breakout", "Channel reversal"):
        fast, slow, targets = signals(
            signal_bars.close, params, mode, strategy == "Channel reversal"
        )
    else:
        raise ValueError("Unknown strategy")
    if scale is not None:
        fast, slow = fast / scale, slow / scale
    actions = []
    cash, shares, peak = capital, 0, capital
    fills, ledger = [], []
    for i, bar in enumerate(bars.itertuples(index=False)):
        stamp = bar.timestamp.isoformat()
        multiplier = getattr(bar, "share_multiplier", 1)
        dividend = getattr(bar, "dividend", 0)
        if multiplier != 1 or dividend:
            prior = shares
            credit = 0.0
            if adjusted:
                entitlement = shares * multiplier
                shares = floor(entitlement)
                credit = prior * dividend + (entitlement - shares) * bar.open
                cash += credit
            actions.append(
                dict(
                    bar=i,
                    timestamp=stamp,
                    share_multiplier=multiplier,
                    dividend=dividend,
                    shares_before=prior,
                    shares_after=shares,
                    cash_credit=credit,
                )
            )
        before = shares
        # Target is known only after the previous close. Closed positions wait in cash.
        desired = bool(i and targets.iloc[i - 1])
        if bar.volume > 0:
            if desired and shares == 0:
                shares = floor(cash / bar.open)
            elif not desired:
                shares = 0
        delta = shares - before
        cash -= delta * bar.open
        if delta:
            fills.append(
                dict(
                    id=len(fills) + 1,
                    signal_bar=i - 1,
                    fill_bar=i,
                    signal_time=ledger[-1]["timestamp"],
                    timestamp=stamp,
                    side="BUY" if delta > 0 else "SELL",
                    quantity=abs(delta),
                    price=bar.open,
                    cash_after=cash,
                )
            )
        equity = cash + shares * bar.close
        peak = max(peak, equity)
        ledger.append(
            dict(
                bar=i,
                timestamp=stamp,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=bar.volume,
                fast=None if not isfinite(fast.iloc[i]) else fast.iloc[i],
                slow=None if not isfinite(slow.iloc[i]) else slow.iloc[i],
                target=int(targets.iloc[i]),
                cash=cash,
                shares=shares,
                equity=equity,
                drawdown=1 - equity / peak,
            )
        )
    final = ledger[-1]["equity"]
    return dict(
        ledger=ledger,
        actions=actions,
        fills=fills,
        metrics=dict(
            total_return=final / capital - 1,
            gross_pnl=final - capital,
            max_drawdown=max(r["drawdown"] for r in ledger),
            exposure=sum(r["shares"] > 0 for r in ledger) / len(ledger),
        ),
        capital=capital,
    )
