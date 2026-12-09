from collections import deque
from math import fsum

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fast: int = Field(5, ge=1, le=250)
    slow: int = Field(20, ge=2, le=500)

    @model_validator(mode="after")
    def ordered(self):
        if self.fast >= self.slow:
            raise ValueError("Fast window must be smaller than slow window")
        return self


class MovingAverage:
    name = "MA crossover"
    version = "1"
    params_schema = Parameters

    def signal(self, bars, params, mode="vectorised"):
        if mode == "event":
            history = deque(maxlen=params.slow)
            fast, slow = [], []
            for close in bars.close:
                history.append(close)
                window = list(history)
                fast.append(
                    fsum(window[-params.fast :]) / params.fast
                    if len(window) >= params.fast
                    else float("nan")
                )
                slow.append(
                    fsum(window) / params.slow
                    if len(window) == params.slow
                    else float("nan")
                )
            fast, slow = pd.Series(fast), pd.Series(slow)
            return fast, slow, fast.gt(slow)
        fast = bars.close.rolling(params.fast).apply(fsum, raw=True) / params.fast
        slow = bars.close.rolling(params.slow).apply(fsum, raw=True) / params.slow
        return fast, slow, fast.gt(slow)
