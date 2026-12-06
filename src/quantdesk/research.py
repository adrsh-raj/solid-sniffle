"""Run a registered research experiment on a daily Upstox bundle."""
import argparse
import hashlib
import json
import math
import sqlite3
import statistics
import tomllib
from collections import defaultdict
from datetime import date
from pathlib import Path

from .alpha import ranks, scores
from .data.panel import View, load
from .execution import paise, simulate


def weeks(panel, cfg):
    dates=sorted(panel)
    ends=[i for i in range(len(dates)-1) if date.fromisoformat(dates[i]).isocalendar()[:2]
          !=date.fromisoformat(dates[i+1]).isocalendar()[:2]]
    e=cfg['experiment']
    def terms(day):
        choices=[c for c in cfg['costs'] if c['effective']<=day]
        if not choices:
            raise ValueError('Missing effective cost schedule for '+day)
        return max(choices,key=lambda c:c['effective'])
    result=[]
    for i,j in zip(ends,ends[1:]):
        if i<e['lookback']:
            continue
        day=dates[i]
        view=View(panel,dates,i)
        if set(view.rows(day))!=set(panel[day]):
            raise ValueError('Late signal-day data on '+day)
        a,b,volumes,vols,scenarios=scores(view,dates[i-e['lookback']:i+1])
        if len(a)<2:
            raise ValueError('Insufficient eligible history on '+day)
        entry=panel[dates[i+1]]
        holding=[panel[d] for d in dates[i+2:j+2]]
        if any(n not in row for n in a for row in [entry,*holding]):
            raise ValueError('Missing entry, corporate action or terminal price on '+day)
        outcomes={}
        for n in a:
            shares,income=1.,0.
            for row in holding:
                income+=shares*row[n].dividend
                shares*=row[n].ratio
            outcomes[n]=(shares*holding[-1][n].opening+income)/entry[n].opening-1
        result.append(dict(day=day,index=i,entry_day=dates[i+1],exit=dates[j+1],exit_index=j+1,
                           signals=(a,b),scenarios=scenarios,entry=entry,holding=holding,outcomes=outcomes,
                           sectors={n:panel[day][n].sector for n in a},volumes=volumes,vols=vols,
                           exit_volume={n:panel[dates[j]][n].volume*holding[-1][n].ratio for n in a},
                           costs=(terms(dates[i+1]),terms(dates[j+1]))))
    return result


def replay(cohorts,weight,cfg,stress=1):
    initial=nav=peak=paise(cfg['experiment']['capital'])
    path=[]
    for cohort in cohorts:
        end,fills=simulate(cohort,weight,nav,peak,cfg['risk'],stress)
        peak=max(peak,end)
        path.append(dict(decision=cohort['day'],entry=cohort['entry_day'],exit=cohort['exit'],
                         nav_paise=end,weekly=end/nav-1,drawdown=1-end/peak,fills=fills))
        nav=end
    rets=[x['weekly'] for x in path]
    sd=statistics.stdev(rets) if len(rets)>1 else 0
    return dict(net=nav/initial-1,sharpe=statistics.mean(rets)*math.sqrt(52)/sd if sd else 0,
                max_drawdown=max((x['drawdown'] for x in path),default=0),weeks=len(path),path=path)


def report(cohorts,cfg,trial_count,fixture):
    e=cfg['experiment']
    test=[c for c in cohorts if c['day']>=e['holdout']]
    train=[c for c in cohorts if c['exit']<e['holdout'] and test
           and c['exit_index']+e['embargo_sessions']<test[0]['index']]
    minimum=e['min_train_weeks']
    if len(train)<minimum+2 or not test:
        raise ValueError('Need development, purged validation and holdout weeks')
    weights=e['blend_weights']
    validation={w:[] for w in weights}
    folds=[]
    for i in range(minimum,len(train)):
        prior=[c for c in train[:i] if c['exit_index']+e['embargo_sessions']<train[i]['index']]
        if len(prior)<minimum:
            continue
        best=max(weights,key=lambda w:replay(prior,w,cfg)['sharpe'])
        folds.append(dict(day=train[i]['day'],train_until=prior[-1]['exit'],weight=best,
                          net=replay([train[i]],best,cfg)['net']))
        for w in weights:
            validation[w].append(replay([train[i]],w,cfg)['net'])
    if not folds:
        raise ValueError('No purged validation folds')
    selected=max(weights,key=lambda w:statistics.mean(validation[w]))
    held=replay(test,selected,cfg)
    controls={name:replay(test,w,cfg) for name,w in [('momentum',1.),('low_vol',0.)]}
    stressed=replay(test,selected,cfg,2)
    groups=defaultdict(list)
    for c in test:
        a,b=c['signals']
        for g,names in [('year:'+c['day'][:4],list(a))]+[
                ('sector:'+s,[n for n in a if c['sectors'][n]==s]) for s in sorted(set(c['sectors'].values()))]:
            # Conservative two-sided spread and impact haircut for signal diagnostics.
            buy,sell=c['costs']
            def cost(n):
                participation=min(cfg['risk']['participation'],e['capital']/len(a)/c['entry'][n].opening/max(1,c['volumes'][n]))
                return sum((terms['fee_bps']+terms['spread_bps']+terms['impact_bps']*math.sqrt(participation))/10000 for terms in (buy,sell))
            x=ranks({n:selected*a[n]+(1-selected)*b[n] for n in names})
            y=ranks({n:c['outcomes'][n]-cost(n) for n in names})
            if len(set(x.values()))>1 and len(set(y.values()))>1:
                groups[g].append(statistics.correlation(list(x.values()),list(y.values())))
    ic={g:statistics.mean(vals) for g,vals in groups.items()}
    paired=[p['weekly']-q['weekly'] for p,q in zip(held['path'],max(controls.values(),key=lambda v:v['sharpe'])['path'])]
    nonzero=[x for x in paired if x]
    wins=sum(x>0 for x in nonzero)
    # Exact one-sided paired sign test under independent equiprobable signs.
    n=len(nonzero)
    p_value=min(1,trial_count*sum(math.comb(n,k) for k in range(wins,n+1))/2**n)
    checks=dict(holdout_length=len(test)>=cfg['review']['min_holdout_weeks'],
                positive_stressed_net=stressed['net']>0, positive_group_ic=all(ic.get(key,0)>0 for key in
                    ({'sector:'+s for c in test for s in c['sectors'].values()}|
                     {'year:'+c['day'][:4] for c in test})),
                beats_single_signals=held['sharpe']>max(v['sharpe'] for v in controls.values()),
                adjusted_sign_test=p_value<=cfg['review']['familywise_alpha'])
    return dict(hypothesis=cfg['hypothesis'],walk_forward=folds,selected_momentum_weight=selected,
                holdout=held,stressed_net=stressed['net'],trial_count=trial_count,
                controls={k:{a:b for a,b in v.items() if a!='path'} for k,v in controls.items()},
                rank_ic=ic,adjusted_sign_p=p_value,gates=checks,
                decision='FIXTURE_ONLY' if fixture else 'SHADOW_REVIEW' if all(checks.values()) else 'REJECT',
                paper_observations='independent forward paper record pending')


def run(manifest,config,registry):
    cfg=tomllib.loads(Path(config).read_text())
    if any(not cfg['hypothesis'].get(k,'').strip() for k in ('name','mechanism','counterparty','falsifier')):
        raise ValueError('Incomplete research hypothesis')
    e,r=cfg['experiment'],cfg['risk']
    date.fromisoformat(e['holdout'])
    if not (e['capital']>0 and e['lookback']>=2 and e['min_train_weeks']>=2 and
            e['embargo_sessions']>=0 and e['blend_weights'] and
            all(0<=w<=1 for w in e['blend_weights'])):
        raise ValueError('Invalid experiment limits')
    if not all(0<=r[k]<=1 for k in ('gross_cap','sector_cap','name_cap','participation','drawdown_halt')) or not 0<=r['weekly_turnover']<=2 or r['annual_vol_target']<=0:
        raise ValueError('Invalid risk limits')
    for term in cfg['costs']:
        date.fromisoformat(term['effective'])
        if not term['basis'] or any(not math.isfinite(term[k]) or term[k]<0 for k in ('fee_bps','spread_bps','impact_bps')):
            raise ValueError('Invalid dated cost schedule')
    panel,fixture,digest=load(manifest)
    raw=json.dumps(cfg,sort_keys=True)
    code=hashlib.sha256()
    for file in sorted(Path(__file__).parent.rglob('*.py')):
        code.update(str(file.relative_to(Path(__file__).parent)).encode()+b'\0'+file.read_bytes())
    config_hash=hashlib.sha256((code.hexdigest()+raw).encode()).hexdigest()
    with sqlite3.connect(registry,timeout=30) as db:
        db.execute('CREATE TABLE IF NOT EXISTS trials(data TEXT, config TEXT, specification TEXT, status TEXT, result TEXT, PRIMARY KEY(data,config))')
        db.execute('BEGIN IMMEDIATE')
        existing=db.execute('SELECT result FROM trials WHERE data=? AND config=?',(digest,config_hash)).fetchone()
        if existing and existing[0]:
            return json.loads(existing[0])
        if db.execute("SELECT 1 FROM trials WHERE data=? AND status='COMPLETE'",(digest,)).fetchone():
            raise ValueError('Holdout already opened for this snapshot; reserve fresh evaluation data')
        db.execute("INSERT OR IGNORE INTO trials VALUES(?,?,?,'REGISTERED',NULL)",(digest,config_hash,raw))
        count=sum(len(json.loads(r[0])['experiment']['blend_weights'])+2 for r in
                  db.execute('SELECT specification FROM trials WHERE data=?',(digest,)))
        try:
            cohorts=weeks(panel,cfg)
            result=report(cohorts,cfg,count,fixture)
            result['coverage']=dict(first=min(panel),last=max(panel),sessions=len(panel),
                                    observations=sum(map(len,panel.values())),weekly_cohorts=len(cohorts))
            fills=[f for week in result['holdout']['path'] for f in week['fills']]
            result['attribution_paise']={k:sum(f[k] for f in fills) for k in ('gross','cost','net')}
        except Exception:
            db.execute("UPDATE trials SET status='FAILED' WHERE data=? AND config=?",(digest,config_hash))
            db.commit()
            raise
        result.update(code_sha256=code.hexdigest(),dataset=digest,config=config_hash,provider='upstox',fixture=fixture,cost_schedule=cfg['costs'])
        db.execute("UPDATE trials SET status='COMPLETE',result=? WHERE data=? AND config=?",
                   (json.dumps(result,allow_nan=False),digest,config_hash))
        return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('manifest')
    p.add_argument('--config',default='configs/research.toml')
    p.add_argument('--registry',default='research.sqlite')
    a=p.parse_args()
    print(json.dumps(run(a.manifest,a.config,a.registry),indent=2))
