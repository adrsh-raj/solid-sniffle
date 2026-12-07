"""Cross-sectional scores, covariance-aware allocation and trial-adjusted review."""
import numpy as np
from scipy.optimize import minimize
from scipy.stats import kurtosis, norm, rankdata, skew


def correlation(x, y):
    if len(x) < 2 or min(np.std(x), np.std(y)) < 1e-12:
        return None
    return float(np.corrcoef(x,y)[0,1])


def rank_ic(scores, returns):
    return correlation(rankdata(scores), rankdata(returns))


def alpha(window, groups, neutral=True):
    signals = {"momentum": window.mean(axis=0), "reversal": -window[-1],
               "low_vol": -window.std(axis=0)}
    for score in signals.values():
        for group in np.unique(groups) if neutral else [None]:
            idx = groups == group if neutral else np.ones(len(score), dtype=bool)
            values = score[idx]
            score[idx] = (values-values.mean()) / max(values.std(), 1e-12)
    return signals


def shrunk_cov(window, shrinkage):
    cov = np.cov(window, rowvar=False)
    return (1-shrinkage)*cov + shrinkage*np.diag(np.diag(cov)) + np.eye(len(cov))*1e-12


def sleeve_weights(history, cfg):
    cov = shrunk_cov(history, cfg["shrinkage"])
    # Equal risk budgets via the strictly convex risk-budgeting objective.
    n = cov.shape[0]
    def objective(x):
        return .5*x@cov@x - np.log(x).mean()
    fit = minimize(objective, 1/np.sqrt(n*np.diag(cov)), jac=lambda x: cov@x-1/(n*x),
                   bounds=[(1e-6,None)]*n, method="L-BFGS-B")
    if not fit.success:
        raise ValueError("Risk budgeting failed")
    w = cfg["shrinkage"]/n + (1-cfg["shrinkage"])*fit.x/fit.x.sum()
    # A capped sleeve leaves cash available. Never redistribute above the cap.
    return np.minimum(w, cfg["max_sleeve_share"])


def targets(score, window, groups, cfg, risk):
    cov = shrunk_cov(window,cfg["shrinkage"])
    mu = cfg["forecast_scale"] * score
    vol = np.sqrt(np.diag(cov))
    caps = np.minimum(risk["name_cap"], risk["annual_vol_target"]/(np.sqrt(252)*vol))
    caps = np.minimum(caps, cfg["kelly_fraction"]*np.maximum(mu,0)/vol**2)
    # All sleeves liquidate at the prior close, hence current holdings at entry are zero.
    cost = 2*(cfg["fee_bps"]+cfg["spread_bps"])/10000
    constraints = [dict(type="ineq",fun=lambda x:risk["gross_cap"]-x.sum())]
    for group in np.unique(groups):
        constraints.append(dict(type="ineq",fun=lambda x, mask=groups==group:risk["sector_cap"]-x[mask].sum()))
    fit = minimize(lambda x: 1000*(cfg["risk_aversion"]*.5*x@cov@x - (mu-cost)@x),
                   np.zeros(len(mu)), bounds=[(0,float(cap)) for cap in caps],
                   constraints=constraints, method="SLSQP", options={"ftol":1e-11})
    if not fit.success:
        raise ValueError("Portfolio optimisation failed: "+fit.message)
    return np.maximum(0,fit.x)


def metrics(rows, trials, cfg):
    ret = np.array([r["net"]/r["start"] for r in rows])
    excess = ret - cfg["risk_free_per_period"]
    sd = excess.std(ddof=1)
    sharpe = float(excess.mean()/sd) if sd > 1e-12 else None
    dsr = None
    if sharpe is not None and len(ret)>3 and trials>1:
        # Independent-trials approximation; trial SR dispersion supplied by reviewer.
        count, dispersion = trials, cfg["trial_sr_std"]
        gamma = np.euler_gamma
        benchmark = dispersion*((1-gamma)*norm.ppf(1-1/count)+gamma*norm.ppf(1-1/(count*np.e)))
        variance = (1-skew(excess)*sharpe+(kurtosis(excess,fisher=False)-1)*sharpe**2/4)/(len(ret)-1)
        if variance > 0:
            dsr = float(norm.cdf((sharpe-benchmark)/np.sqrt(variance)))
    nav = np.r_[1,np.cumprod(1+ret)]
    return dict(weeks=len(rows),net_return=float(nav[-1]-1),
                sharpe=sharpe*np.sqrt(cfg["annual_periods"]) if sharpe is not None else None,
                deflated_sharpe_probability=dsr,max_drawdown=float(max(1-nav/np.maximum.accumulate(nav))),
                gross_paise=sum(r["gross"] for r in rows),cost_paise=sum(r["cost"] for r in rows),
                net_paise=sum(r["net"] for r in rows),turnover=float(np.mean([r["turnover"] for r in rows])))
