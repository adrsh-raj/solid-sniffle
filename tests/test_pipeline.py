import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from quantdesk.data.panel import View,load
from quantdesk.demo import generate
from quantdesk.governance import review
from quantdesk.research import run
from quantdesk.riskgate import approve


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp=tempfile.TemporaryDirectory()
        root=Path(cls.temp.name)
        cls.path=generate(root/'bundle')
        cls.registry=root/'runs.sqlite'
        cls.config=Path(__file__).resolve().parents[1]/'configs/research.toml'
        cls.result=run(cls.path,cls.config,cls.registry)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_visibility_and_removed_member(self):
        panel,_,_=load(self.path)
        days=sorted(panel)
        view=View(panel,days,90)
        with self.assertRaises(ValueError):
            view.rows(days[91])
        self.assertTrue(view.rows(days[90])['FIX-0'].member)
        self.assertFalse(View(panel,days,101).rows(days[101])['FIX-0'].member)
        split=panel[days[70]]['FIX-2']
        self.assertEqual(split.ratio,2)

    def test_holdout_and_idempotent_replay(self):
        r=self.result
        self.assertEqual(run(self.path,self.config,self.registry),r)
        self.assertTrue(all(f['train_until']<f['day']<r['holdout']['path'][0]['decision'] for f in r['walk_forward']))
        self.assertEqual(r['trial_count'],5)
        self.assertEqual(r['decision'],'FIXTURE_ONLY')
        altered=Path(self.temp.name)/'altered.toml'
        altered.write_text(self.config.read_text().replace('seed = 7103','seed = 92'))
        with self.assertRaisesRegex(ValueError,'Holdout already opened'):
            run(self.path,altered,self.registry)
        with sqlite3.connect(self.registry) as db:
            self.assertEqual(db.execute('select count(*) from trials').fetchone()[0],1)

    def test_gate_and_reconciliation(self):
        book=dict(drawdown=.1,seen=set(),nav=10000,cash=10000,sectors={},spent=0)
        limits=dict(kill=False,drawdown_halt=.08)
        self.assertEqual(approve('A',5,100,'IT',book,limits,100),(0,'halt'))
        book.update(drawdown=0,seen={'A'})
        self.assertEqual(approve('A',5,100,'IT',book,limits,100),(0,'duplicate'))
        r=self.result
        total=r['attribution_paise']
        self.assertEqual(total['gross']-total['cost'],total['net'])
        self.assertEqual(r['holdout']['path'][-1]['nav_paise']-100000000,total['net'])
        self.assertFalse(review(r,[],0,0)['complete'])
        rows=[]
        for week in r['holdout']['path']:
            row={k:week[k] for k in ('decision','entry','exit')}
            for key in ('gross','cost','net'):
                row[key+'_paise']=sum(f[key] for f in week['fills'])
            rows.append(dict(row,config=r['config'],source='test-statement'))
        self.assertTrue(review(r,rows,0,0)['complete'])
        rows[0]['net_paise']+=1
        with self.assertRaisesRegex(ValueError,'accounting'):
            review(r,rows,0,0)

    def test_hand_calculated_split_dividend_and_partial_fill(self):
        from quantdesk.data.panel import Bar
        from quantdesk.execution import simulate
        entry=Bar(100,100,100,True,'IT',1,0,None)
        exit_bar=Bar(49,49,200,True,'IT',2,3,None)
        schedule=dict(fee_bps=0,spread_bps=0,impact_bps=0)
        cfg=dict(name_cap=1,sector_cap=1,gross_cap=1,participation=.02,weekly_turnover=2,
                 annual_vol_target=.15,daily_var_cap=.02,drawdown_halt=.10,kill=False)
        cohort=dict(signals=({'A':1},{'A':1}),scenarios={'A':[0,0]},entry={'A':entry},sectors={'A':'IT'},
                    volumes={'A':100},vols={'A':.1},holding=[{'A':exit_bar}],exit_volume={'A':200},
                    costs=(schedule,schedule))
        # Two of ten shares filled at 100. Four shares exit at 49, plus 6 in dividends.
        nav,fills=simulate(cohort,.5,100000,100000,cfg)
        self.assertEqual((fills[0]['qty'],fills[0]['verdict'],nav),(2,'limited',100200))
        cfg['kill']=True
        self.assertEqual(simulate(cohort,.5,100000,100000,cfg)[0],100000)

    def test_historical_subset_rejected_and_late_receipts_hidden(self):
        import dataclasses
        from datetime import timedelta
        panel,_,_=load(self.path)
        days=sorted(panel)
        index=20
        bar=panel[days[index]]['FIX-1']
        panel[days[index]]['FIX-1']=dataclasses.replace(bar,available=bar.available+timedelta(days=1))
        self.assertNotIn('FIX-1',View(panel,days,index).rows(days[index]))
        manifest=json.loads(self.path.read_text())
        manifest['kind']='historical'
        path=self.path.with_name('subset.json')
        path.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError,'Incomplete membership'):
            load(path)
