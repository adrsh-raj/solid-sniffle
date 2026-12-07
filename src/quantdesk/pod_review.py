"""Independent book audit and attribution on the marked execution ledger."""
from collections import defaultdict
from math import sqrt


import numpy as np


def audit(rows, cfg, limits):
    fees = cfg["fee_bps"] + cfg["spread_bps"]
    previous = None
    impact, fixed = 0.,0.
    liquidity_scales = []
    sectors = defaultdict(float)
    num_fills = 0
    first_halt = None
    for r in rows:
        if previous is not None and previous != r["start"]:
            raise ValueError("NAV discontinuity")
        previous = r["end"]
        ledger = r["ledger"]
        if len({x["symbol"] for x in ledger})!=len(ledger) or r["decision"]>=r["session"]:
            raise ValueError("Duplicate order or invalid signal clock")
        g = sum(x["sale"]-x["buy"] for x in ledger)
        c = sum(x["entry_cost"]+x["exit_cost"] for x in ledger)
        if (g,c,g-c,r["start"]+g-c)!=(r["gross"],r["cost"],r["net"],r["end"]):
            raise ValueError("Independent accounting failed")
        for x in ledger:
            if first_halt is None and x["verdict"]=="halt":
                first_halt = r["decision"]
            if not x["qty"]:
                continue
            num_fills += 1
            value = x["buy"]+x["sale"]
            fixed += value*fees/10000
            impact += value*cfg["impact"]*x["volatility"]*sqrt(x["participation"])
            liquidity_scales.append(limits["participation"]/x["participation"])
            sectors[x["sector"]] += x["buy"]/r["start"]
    surplus = sum(r["gross"] for r in rows)-fixed
    capacity = None
    if impact>0:
        scale = min((max(0,surplus)/impact)**2,min(liquidity_scales))
        capacity = scale*cfg["capital_inr"]
    return dict(first_halt=first_halt,symbol_round_trips=num_fills,
                average_sector_weights={k:v/len(rows) for k,v in sectors.items()},
                capacity_inr_fixed_trade_mix=capacity,ledger_reconciled=True)


def breadth(scores):
    """Effective number of linear dimensions from a historical correlation matrix."""
    matrix = np.asarray(scores)
    active = np.std(matrix,axis=0)>1e-12
    n = sum(active)
    if not n:
        return None
    if n==1:
        return 1.
    eig = np.linalg.eigvalsh(np.corrcoef(matrix[:,active],rowvar=False))
    return float(eig.sum()**2/(eig@eig))
