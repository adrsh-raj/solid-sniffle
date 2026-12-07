"""Run three hypothesis pods and a centrally risk-gated portfolio on real peer archives."""
import argparse
from collections import defaultdict
from datetime import date
import hashlib
import json
from pathlib import Path
import sqlite3
import tomllib

import numpy as np

from .data.peer_archive import FILES, load_peers
from .pod_math import alpha, correlation, metrics, rank_ic, sleeve_weights, targets
from .pod_execution import execute
from .pod_review import audit, breadth

STYLES = ("momentum","reversal","low_vol")
BOOKS = (*STYLES,"global_momentum","equal_weight","combined")


def evaluate(panel, config, stress=1):
    s, limits = config["study"],config["risk"]
    names = sorted(FILES)
    groups = np.array([FILES[n][0] for n in names])
    days = sorted(panel)
    nav = dict.fromkeys(BOOKS,round(s["capital_inr"]*100))
    peak = nav.copy()
    paths = {k:[] for k in BOOKS}
    development = []
    frozen = None
    for i in range(s["history"]-1,len(days)-1):
        decision,entry_day = days[i:i+2]
        if date.fromisoformat(decision).weekday()!=s["decision_weekday"]:
            continue
        history = tuple(panel[d] for d in days[i+1-s["history"]:i+1])
        window = np.log([[r[n].close/r[n].opening for n in names] for r in history])
        scores = alpha(window,groups)
        scores["global_momentum"] = alpha(window,groups,False)["momentum"]
        pod_targets = {k:targets(v,window,groups,s,limits) for k,v in scores.items()}
        scores["equal_weight"] = np.zeros(len(names))
        pod_targets["equal_weight"] = np.full(len(names),limits["gross_cap"]/len(names))
        # Fit on past booked observations with a one-observation embargo.
        if len(development) > s["warmup_weeks"]:
            if decision < s["holdout"] or frozen is None:
                frozen = sleeve_weights(np.array(development[:-1]),s)
            budgets = frozen.copy()
        else:
            budgets = np.full(len(STYLES),1/len(STYLES))
        for j,k in enumerate(STYLES):
            if 1-nav[k]/peak[k] >= limits["drawdown_halt"]:
                budgets[j] = 0
        scores["combined"] = sum(w*scores[k] for k,w in zip(STYLES,budgets))
        pod_targets["combined"] = sum(w*pod_targets[k] for k,w in zip(STYLES,budgets))
        entry = panel[entry_day]
        outcome = [entry[n].close/entry[n].opening-1 for n in names]
        for k in BOOKS:
            row = execute(names,pod_targets[k],history,entry,nav[k],peak[k],s,limits,stress)
            nav[k] = row["end"]
            peak[k] = max(peak[k],nav[k])
            sector_ic = {}
            for g in sorted(set(groups)):
                idx = groups==g
                sector_ic[g] = rank_ic(scores[k][idx],np.asarray(outcome)[idx])
            row.update(decision=decision,session=entry_day,rank_ic=rank_ic(scores[k],outcome),
                       sector_ic=sector_ic,basket_return=float(np.mean(outcome)),regime_vol=float(window.mean(axis=1).std()),
                       targets=dict(zip(names,map(float,pod_targets[k]))))
            if k=="combined":
                row["sleeve_budgets"] = dict(zip(STYLES,map(float,budgets)))
            paths[k].append(row)
        if entry_day < s["holdout"]:
            development.append([paths[k][-1]["net"]/paths[k][-1]["start"] for k in STYLES])
    return paths


def review(paths, stressed, config):
    s = config["study"].copy()
    split = s["holdout"]
    results = {}
    trials = len(BOOKS)
    for phase in ("development","holdout"):
        sample = {k:[r for r in rows if (r["session"]<split if phase=="development" else r["decision"]>=split)]
                  for k,rows in paths.items()}
        if min(map(len,sample.values())) < config["review"]["min_weeks"]:
            raise ValueError("Insufficient chronological coverage")
        sr = []
        for rows in sample.values():
            ret = np.array([r["net"]/r["start"] for r in rows])-s["risk_free_per_period"]
            sr.append(ret.mean()/ret.std(ddof=1) if ret.std(ddof=1)>0 else 0)
        s["trial_sr_std"] = float(np.std(sr,ddof=1))
        results[phase] = {k:metrics(rows,trials,s) for k,rows in sample.items()}
        for k,rows in sample.items():
            results[phase][k].update(audit(rows,s,config["risk"]))
            base = np.array([r["basket_return"] for r in rows])
            returns = np.array([r["net"]/r["start"] for r in rows])
            results[phase][k]["beta_to_peer_basket"] = (float(np.cov(returns,base)[0,1]/base.var(ddof=1))
                                                        if base.var(ddof=1)>0 else None)
            by = defaultdict(list)
            for r in rows:
                for key,v in {**r["sector_ic"], r["decision"][:4]:r["rank_ic"],
                              ("higher_vol" if r["regime_vol"]>config["study"]["regime_cutoff"] else "lower_vol"):r["rank_ic"]}.items():
                    if v is not None:
                        by[key].append(v)
            results[phase][k]["rank_ic"] = {g:float(np.mean(x)) for g,x in by.items()}
    hold = results["holdout"]
    for k in BOOKS:
        rows = [r for r in stressed[k] if r["decision"]>=split]
        m = metrics(rows,trials,s)
        hold[k]["stressed_net"] = m["net_return"]
        controls = STYLES if k=="combined" else ()
        required = [hold[n]["sharpe"] for n in ("equal_weight",*controls)]
        ics = [r["rank_ic"] for r in paths[k] if r["decision"]>=split and r["rank_ic"] is not None]
        passed = (m["net_return"]>0 and bool(ics) and np.mean(ics)>0 and hold[k]["sharpe"] is not None
                  and all(x is not None and hold[k]["sharpe"]>x for x in required))
        hold[k]["decision"] = "CONTROL" if k=="equal_weight" else ("RESEARCH_REVIEW" if passed else "REJECT")
    monthly = {}
    for month in sorted({r["session"][:7] for r in paths["combined"] if r["decision"]>=split}):
        # Trailing OOS correlations as of month end, including observation counts.
        series = {k:[r["net"]/r["start"] for r in paths[k] if r["decision"]>=split and r["session"][:7]<=month][-26:]
                  for k in STYLES}
        monthly[month] = dict(observations=len(series[STYLES[0]]),
                              effective_sleeve_dimensions=breadth(list(zip(*series.values()))),
                              correlations={k:{j:correlation(x,y) for j,y in series.items()} for k,x in series.items()})
    return dict(results=results,monthly_sleeve_review=monthly,trial_count=trials)


def run(config_path, db_path, files=None):
    cfg = tomllib.loads(config_path.read_text())
    s = cfg["study"]
    if min(s["first"],s["holdout"]) < max(s["effective"],cfg["risk"]["effective"]):
        raise ValueError("Parameters unavailable for study dates")
    panel,receipts = load_peers(db_path,s["first"],s["last"],files)
    manifest = {k:v["sha256"] for k,v in receipts.items()}
    data = hashlib.sha256(json.dumps(manifest,sort_keys=True).encode()).hexdigest()
    h = hashlib.sha256(config_path.read_bytes())
    for file in sorted(Path(__file__).parent.rglob("*.py")):
        h.update(file.read_bytes())
    version = h.hexdigest()
    with sqlite3.connect(db_path,timeout=60) as db:
        db.execute("CREATE TABLE IF NOT EXISTS peer_study(dataset TEXT PRIMARY KEY, version TEXT, result TEXT)")
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT version,result FROM peer_study WHERE dataset=?",(data,)).fetchone()
        if prior:
            if prior[0]!=version:
                raise ValueError("Holdout already opened for this dataset; reserve fresh data")
            return json.loads(prior[1])
        paths = evaluate(panel,cfg)
        result = review(paths,evaluate(panel,cfg,s["stress"]),cfg)
        result.update(sessions=len(panel),receipts=receipts,version=version,config=cfg,ledger=paths,
                      use="Historical fixed-basket research; independent forward fills and licence review pending",
                      paper_observations=0,live_capital_inr=0)
        db.execute("INSERT INTO peer_study VALUES(?,?,?)",(data,version,json.dumps(result,allow_nan=False)))
    return result


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config",type=Path,default=Path("configs/pods.toml"))
    p.add_argument("--db",type=Path,default=Path("private-data/pods.sqlite"))
    p.add_argument("--files",type=Path)
    args=p.parse_args()
    print(json.dumps(run(args.config,args.db,args.files),indent=2,allow_nan=False))
