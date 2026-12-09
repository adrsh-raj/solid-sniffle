"""Long/cash rules on prior closing-price channels."""

from collections import deque
import pandas as pd


def signals(close, params, mode, reversal):
    if mode == "event":
        history = deque(maxlen=params.slow)
        lows, highs = [], []
        for price in close:
            lows.append(
                min(list(history)[-params.fast :])
                if len(history) >= params.fast
                else float("nan")
            )
            highs.append(max(history) if len(history) == params.slow else float("nan"))
            history.append(price)
        low, high = (
            pd.Series(lows, index=close.index),
            pd.Series(highs, index=close.index),
        )
    else:
        prior = close.shift()
        low, high = prior.rolling(params.fast).min(), prior.rolling(params.slow).max()
    held = False
    targets = []
    for price, lower, upper in zip(close, low, high):
        if pd.notna(upper):
            if price < lower:
                held = reversal
            elif price > upper:
                held = not reversal
        targets.append(held)
    return low, high, pd.Series(targets, index=close.index)
