"""Weekly next-open paper cohorts. All money totals in integer paise."""
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import math

from .riskgate import approve, market_risk_ok


def paise(rupees):
    return int((Decimal(str(rupees))*100).quantize(Decimal('1'),rounding=ROUND_HALF_UP))


def simulate(cohort, weight, nav, peak, limits, stress=1):
    a,b = cohort['signals']
    score = {n:weight*a[n]+(1-weight)*b[n] for n in a}
    names = sorted(score,key=lambda n:(-score[n],n))[:max(1,math.ceil(len(score)/3))]
    book=dict(nav=nav,cash=nav,spent=0,sectors=Counter(),seen=set(),drawdown=1-nav/peak)
    fills=[]
    scenarios=[0.] * len(cohort['scenarios'][names[0]])
    for n in names:
        bar, sector = cohort['entry'][n], cohort['sectors'][n]
        opening = bar.opening
        adv = cohort['volumes'][n]
        size = min(1,limits['annual_vol_target']/max(.01,cohort['vols'][n]))/len(names)
        quantity = int(nav*size/(opening*100))
        def charge(q, value, costs, liquidity):
            rate=costs['fee_bps']+costs['spread_bps']+costs['impact_bps']*math.sqrt(q/max(1,liquidity))
            return round(value*rate*stress/10000)
        entry_cost,exit_cost=cohort['costs']
        # Conservative unit cost used by the gate includes charges up to participation cap.
        unit = math.ceil(opening*100*(1+stress*(entry_cost['fee_bps']+entry_cost['spread_bps']+
                         entry_cost['impact_bps']*math.sqrt(limits['participation']))/10000))
        q,verdict=approve(n,quantity,unit,sector,book,limits,adv)
        candidate=[base+q*opening*100/nav*r for base,r in zip(scenarios,cohort['scenarios'][n])]
        if q and not market_risk_ok(candidate,limits):
            q,verdict=0,'portfolio volatility or VaR cap'
        if not q:
            fills.append(dict(id=n,qty=0,verdict=verdict,gross=0,cost=0,net=0))
            continue
        scenarios=candidate
        buy=paise(q*opening)
        fee=charge(q,buy,entry_cost,adv)
        book['cash']-=buy+fee
        book['spent']+=buy+fee
        book['sectors'][sector]+=buy+fee
        book['seen'].add(n)
        shares=q
        income=0
        for row in cohort['holding']:
            held=row[n]
            income+=paise(shares*held.dividend)
            shares*=held.ratio
        exit_bar=cohort['holding'][-1][n]
        if shares > cohort['exit_volume'][n]*limits['participation']:
            raise ValueError('Exit exceeds participation; liquidation model insufficient for '+n)
        sale=paise(shares*exit_bar.opening)
        fee+=charge(shares,sale,exit_cost,cohort['exit_volume'][n])
        gross=sale+income-buy
        fills.append(dict(id=n,qty=q,verdict=verdict,gross=gross,cost=fee,net=gross-fee))
    end=nav+sum(f['net'] for f in fills)
    if book['cash']<0 or end-nav!=sum(f['gross']-f['cost'] for f in fills):
        raise RuntimeError('Cash reconciliation failed')
    return end,fills
