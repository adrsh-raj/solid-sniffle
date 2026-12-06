"""Independent paper order limits. Sells in the cohort simulator only liquidate holdings."""
import math


def approve(name, quantity, price, sector, book, limits, volume):
    if limits['kill'] or book['drawdown'] >= limits['drawdown_halt']:
        return 0,'halt'
    if name in book['seen']:
        return 0,'duplicate'
    if price<=0 or volume<=0:
        return 0,'untradable'
    nav = book['nav']
    capacity = min(book['cash'],nav*limits['name_cap'],
                   nav*limits['sector_cap']-book['sectors'].get(sector,0),
                   nav*limits['gross_cap']-book['spent'],
                   nav*limits['weekly_turnover']/2-book['spent'])
    allowed = max(0,min(quantity,math.floor(volume*limits['participation']),math.floor(capacity/price)))
    return allowed, 'approved' if allowed==quantity else 'limited'

def market_risk_ok(scenarios, limits):
    """Historical 95% one-day loss quantile and annualized portfolio volatility."""
    from statistics import pstdev
    losses=sorted(-v for v in scenarios)
    var=losses[math.ceil(.95*len(losses))-1]
    return var<=limits['daily_var_cap'] and pstdev(scenarios)*math.sqrt(252)<=limits['annual_vol_target']
