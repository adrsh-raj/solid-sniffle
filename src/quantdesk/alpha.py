"""Daily industry-relative momentum and low-volatility scores."""
import math
from statistics import mean, pstdev


def ranks(values):
    ordered = sorted(values.values())
    counts = {}
    for i,v in enumerate(ordered):
        counts.setdefault(v,[]).append(i)
    return {k:mean(counts[v])/max(1,len(ordered)-1) for k,v in values.items()}


def scores(view, dates):
    today = view.rows(dates[-1])
    history = [view.rows(d) for d in dates]
    momentum,stability,volumes,vols,scenarios = {},{},{},{},{}
    for name,bar in today.items():
        if not bar.member or any(name not in row or not row[name].member for row in history):
            continue
        bars = [row[name] for row in history]
        returns = [math.log((b.close*b.ratio+b.dividend)/a.close) for a,b in zip(bars,bars[1:])]
        scenarios[name] = [math.expm1(r) for r in returns]
        momentum[name] = sum(returns)
        vols[name] = pstdev(returns)*math.sqrt(252)
        stability[name] = -vols[name]
        volumes[name] = min(b.volume for b in bars)
    for sector in {today[n].sector for n in momentum}:
        names = [n for n in momentum if today[n].sector==sector]
        center = mean(momentum[n] for n in names)
        for n in names:
            momentum[n] -= center
    return ranks(momentum),ranks(stability),volumes,vols,scenarios
