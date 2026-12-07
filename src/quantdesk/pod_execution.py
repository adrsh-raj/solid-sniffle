"""Book a close-auction research mark against a separately vetoed opening target."""
from collections import Counter
import math
import numpy as np

from .execution import paise
from .riskgate import approve, market_risk_ok


def execute(names, weights, history, entry, start, peak, cfg, limits, cost_factor):
    book = dict(nav=start,cash=start,spent=0,sectors=Counter(),seen=set(),drawdown=1-start/peak)
    exposure = np.zeros(len(names))
    moves = np.log([[row[n].close/row[n].opening for n in names] for row in history])
    ledger = []
    for i,n in enumerate(names):
        if weights[i] <= 1e-9:
            continue
        observed = [r[n] for r in history]
        bar = entry[n]
        adv = sum(b.volume for b in observed)/len(observed)
        vol = moves[:,i].std()
        desired = math.floor(weights[i]*start/paise(observed[-1].close))
        def side_fee(participation):
            return cost_factor*((cfg["fee_bps"]+cfg["spread_bps"])/10000+
                                cfg["impact"]*vol*math.sqrt(participation))
        unit = math.ceil(100*bar.opening*(1+side_fee(limits["participation"])))
        qty, reason = approve(n,desired,unit,bar.sector,book,limits,adv)
        exposure[i] = qty*bar.opening*100/start
        if qty and not market_risk_ok(np.expm1(moves)@exposure,limits):
            qty,reason,exposure[i] = 0,"portfolio VaR/volatility veto",0
        session_cap = math.floor(bar.volume*limits["participation"])
        if qty > session_cap:
            qty, reason = session_cap, "partial: observed session participation"
            exposure[i] = qty*bar.opening*100/start
        buy,sale = paise(qty*bar.opening),paise(qty*bar.close)
        fee = side_fee(qty/adv)
        entry_cost,exit_cost = round(buy*fee),round(sale*fee)
        book["cash"] -= buy+entry_cost
        book["spent"] += buy+entry_cost
        book["sectors"][bar.sector] += buy+entry_cost
        book["seen"].add(n)
        ledger.append(dict(symbol=n,sector=bar.sector,requested=desired,qty=qty,verdict=reason,
                           buy=buy,sale=sale,entry_cost=entry_cost,exit_cost=exit_cost,
                           adv_shares=adv,volatility=vol,participation=qty/adv,
                           gross=sale-buy,cost=entry_cost+exit_cost))
    gross = sum(r["gross"] for r in ledger)
    cost = sum(r["cost"] for r in ledger)
    end = book["cash"]+sum(r["sale"]-r["exit_cost"] for r in ledger)
    if book["cash"] < 0 or end != start+gross-cost:
        raise ArithmeticError("Cash ledger mismatch")
    return dict(start=start,end=end,gross=gross,cost=cost,net=end-start,ledger=ledger,
                turnover=sum(r["buy"]+r["sale"] for r in ledger)/start)
