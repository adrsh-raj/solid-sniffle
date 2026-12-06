"""Reconcile independent weekly statement totals with replay on matching dates."""
import argparse
import csv
import json
from pathlib import Path


def review(result, rows, max_cost_gap, max_tracking_error):
    if min(max_cost_gap,max_tracking_error)<0:
        raise ValueError('Review tolerances must be nonnegative paise')
    expected={w['decision']:w for w in result['holdout']['path']}
    seen=set()
    findings=[]
    for row in rows:
        day=row['decision']
        if day not in expected or day in seen or row['config']!=result['config'] or not row['source'].strip():
            raise ValueError('Unmatched, unreferenced or duplicate paper statement')
        seen.add(day)
        week=expected[day]
        if (row['entry'],row['exit'])!=(week['entry'],week['exit']):
            raise ValueError('Statement uses a different execution clock')
        gross,cost,net=(int(row[k]) for k in ('gross_paise','cost_paise','net_paise'))
        if cost<0 or gross-cost!=net:
            raise ValueError('Independent statement fails accounting identity')
        fills=week['fills']
        findings.append(dict(day=day,source=row['source'],net_gap=net-sum(f['net'] for f in fills),
                             cost_gap=cost-sum(f['cost'] for f in fills)))
    complete=seen==set(expected) and bool(seen)
    breach=any(abs(r['net_gap'])>max_tracking_error or abs(r['cost_gap'])>max_cost_gap for r in findings)
    decision=('FIXTURE_ONLY' if result['fixture'] else 'RETIRE_OR_REVIEW' if breach else
              'CONTINUE_SHADOW' if not complete or result['decision']!='SHADOW_REVIEW' else 'HUMAN_REVIEW')
    return dict(decision=decision,complete=complete,unmatched=sorted(set(expected)-seen),weeks=findings)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('report',type=Path)
    p.add_argument('statement',type=Path)
    p.add_argument('--max-cost-gap-paise',type=int,required=True)
    p.add_argument('--max-tracking-error-paise',type=int,required=True)
    a=p.parse_args()
    with a.statement.open() as f:
        print(json.dumps(review(json.loads(a.report.read_text()),csv.DictReader(f),
                                a.max_cost_gap_paise,a.max_tracking_error_paise),indent=2))
