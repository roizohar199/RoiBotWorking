"""Execute v6.1 Pine method bodies against confirmed-bar fixtures.

Scalar replay only: not Pine compilation, a TA engine, or a profitability test.
"""
import math
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from test_ob_strategy_audit import BarScalar, OBReplay

ROOT=Path(__file__).resolve().parents[1]
SOURCE=(ROOT/'אינדיקטוריםTRADING VIEW'/'אסטרטגיות'/'Roi_OB_5M_Entry_1M_Circles_v6_1_RESEARCH.pine').read_text(encoding='utf-8')
NAN=float('nan')


class RecordScalar(BarScalar):
    def parse(self, text):
        # The shared scalar parser knows Setup declarations; the new records
        # have the same declaration syntax. No transition rules are translated.
        text=re.sub(r'(?m)^(\s*)(SourceRecord|Stats) ',r'\1Setup ',text)
        return super().parse(text)


class Replay(OBReplay):
    def __init__(self):
        super().__init__(SOURCE)
        self.scalar=RecordScalar(SOURCE)
        self.globals.update(allowRetry=True,maxRetries=2,retestConfirmBars=2,
                            time=600_000,time_close=660_000,bar_index=20,
                            open=101.,high=103.,low=99.,close=100.,
                            _history={'time':[600_000,540_000]},
                            panelTimezone='Asia/Jerusalem')
        self.globals['SourceRecord']=SimpleNamespace(new=lambda:self.record('SourceRecord'))

    def setup(self, **changes):
        s=super().setup(**changes)
        s.resetAttempt=lambda why,stats:self.method('resetAttempt',s=s,why=why,stats=stats)
        return s

    def candidate(self,side=-1,phase=3):
        if side == -1:
            return self.setup(phase=phase,born=10,source=0,top=105.,bottom=102.,
                              idm=101.5,extreme=95.,stop=105.25,target=95.)
        self.globals.update(open=99.,high=101.,low=97.,close=100.)
        return self.setup(phase=phase,born=10,source=0,top=98.,bottom=95.,
                          idm=98.5,extreme=105.,stop=94.75,target=105.)


class RetestTests(unittest.TestCase):
    def test_touch_can_confirm_on_later_bar_both_sides(self):
        for side in (-1,1):
            e=Replay(); s=e.candidate(side); stats=e.record('Stats')
            if side==-1:e.globals.update(open=101.,close=102.5,high=103.,low=100.)
            else:e.globals.update(open=99.,close=97.5,low=97.,high=100.)
            self.assertFalse(s.advance(side,NAN,stats))
            self.assertEqual(s.touchedAt,20)
            e.globals.update(bar_index=21,time_close=720_000)
            if side==-1:e.globals.update(open=101.,close=100.,high=101.5,low=99.)
            else:e.globals.update(open=99.,close=100.,low=98.5,high=101.)
            self.assertTrue(s.advance(side,NAN,stats))
            self.assertEqual(s.phase,0)
            self.assertEqual(stats.confirmations,1)

    def test_old_touch_cannot_confirm_without_new_touch(self):
        for age in (2,3):
            e=Replay();s=e.candidate();stats=e.record('Stats')
            s.touchedAt=20-age
            e.globals.update(high=101.5)
            self.assertEqual(s.advance(-1,NAN,stats),age==2)

    def test_strict_setting_requires_touch_on_confirmation_bar(self):
        e=Replay();s=e.candidate();s.touchedAt=19;stats=e.record('Stats')
        e.globals.update(retestConfirmBars=0,high=101.5)
        self.assertFalse(s.advance(-1,NAN,stats))

    def test_stop_expiry_and_target_override_saved_touch(self):
        for fault in ('stop','expiry','target'):
            e=Replay();s=e.candidate();s.touchedAt=19;stats=e.record('Stats')
            if fault=='stop':e.globals['high']=105.25
            elif fault=='expiry':s.deadline=20
            else:e.globals['low']=95.
            self.assertFalse(s.advance(-1,NAN,stats))
            if fault=='target':self.assertEqual(s.phase,1)
            else:self.assertEqual(s.phase,0)

    def test_newly_confirmed_idm_cannot_authorize_same_bar_path(self):
        e=Replay();s=e.candidate(phase=1);stats=e.record('Stats')
        self.assertFalse(s.advance(-1,101.5,stats))
        self.assertEqual(stats.sequence,1)


class RetryTests(unittest.TestCase):
    def test_optional_filter_failure_retries_without_extending_age(self):
        for side in (-1,1):
            for cap in (False,True):
                e=Replay();s=e.candidate(side);stats=e.record('Stats')
                s.deadline=1_000_000
                r=e.record('SourceRecord');s.record=r
                if cap:e.globals.update(capStop=True,maxStop=1.)
                else:e.globals['minRR']=10.
                self.assertFalse(s.advance(side,NAN,stats))
                self.assertEqual((s.phase,s.retries,r.retries),(1,1,1))
                self.assertEqual((s.born,s.deadline),(10,1_000_000))
                self.assertEqual(s.retryAfter,660_000)
                self.assertTrue(math.isnan(s.touchedAt))

    def test_retry_limit_and_disabled_retry_still_end_setup(self):
        for disabled in (False,True):
            e=Replay();s=e.candidate();stats=e.record('Stats')
            e.globals.update(capStop=True,maxStop=1.)
            if disabled:e.globals['allowRetry']=False
            else:s.retries=2
            self.assertFalse(s.advance(-1,NAN,stats))
            self.assertEqual(s.phase,0)

    def test_invalid_risk_is_terminal_without_retry(self):
        e=Replay();s=e.candidate();stats=e.record('Stats');s.stop=99.
        self.assertFalse(s.confirmEntry(-1,95.,False,stats))
        self.assertEqual((s.phase,s.retries),(0,0))

    def test_retry_pivot_must_occur_after_failure_and_confirm_away_from_ob(self):
        for occurrence,touched,expected in ((660_000,False,1),(720_000,True,1),(720_000,False,2)):
            e=Replay();s=e.candidate(phase=1);stats=e.record('Stats')
            s.retryAfter=660_000
            e.globals.update(bar_index=23,time=780_000,time_close=840_000,
                             high=103. if touched else 101.,low=99.,open=100.,close=100.,
                             _history={'time':[780_000,occurrence]})
            s.advance(-1,101.5,stats)
            self.assertEqual(s.phase,expected)


class SourceLifecycleTests(unittest.TestCase):
    def admit(self,e,pool,records,stats,**changes):
        args=dict(pool=pool,records=records,stats=stats,side=-1,eventID=540_000,
                  sourceClose=300_000,top5M=105.,bottom5M=102.,extreme5M=95.,
                  prices=[],pivotTimes=[],newMinor=NAN)
        args.update(changes)
        return e.method('admitContext',**args)

    def test_failed_import_can_be_rechecked_without_new_deadline(self):
        e=Replay();stats=e.record('Stats');pool=[];records=[]
        e.globals['high']=101.
        self.admit(e,pool,records,stats,top5M=101.) # invalid geometry
        self.assertEqual((len(records),len(pool),stats.importRejected),(1,0,1))
        deadline=records[0].deadline
        e.globals.update(time=660_000,time_close=720_000,bar_index=21)
        self.admit(e,pool,records,stats,eventID=660_000)
        self.assertEqual((len(pool),stats.rechecks),(1,1))
        self.assertEqual((pool[0].born,pool[0].deadline),(20,deadline))

    def test_new_context_does_not_duplicate_active_source(self):
        e=Replay();stats=e.record('Stats');pool=[];records=[];e.globals['high']=101.
        self.admit(e,pool,records,stats)
        self.admit(e,pool,records,stats,eventID=600_000)
        self.assertEqual((len(pool),stats.admitted,stats.busySources),(1,1,1))

    def test_terminal_source_and_deadline_cannot_be_revived(self):
        for expired in (False,True):
            e=Replay();stats=e.record('Stats');pool=[];records=[];e.globals['high']=101.
            self.admit(e,pool,records,stats,top5M=101.)
            if expired:e.globals['bar_index']=records[0].deadline
            else:records[0].terminal=True
            self.admit(e,pool,records,stats,eventID=600_000)
            self.assertEqual(len(pool),0)
            self.assertEqual(stats.resolvedSources,1)

    def test_confirmed_candidate_consumes_record(self):
        e=Replay();s=e.candidate();stats=e.record('Stats')
        s.record=e.record('SourceRecord')
        self.assertTrue(s.advance(-1,NAN,stats))
        self.assertTrue(s.record.terminal)
        self.assertIn('Entry confirmed',s.record.reason)

    def test_capacity_drop_resolves_old_source(self):
        e=Replay();stats=e.record('Stats');pool=[];records=[]
        e.globals.update(high=101.,maxCandidates=1)
        self.admit(e,pool,records,stats)
        old=records[0]
        self.admit(e,pool,records,stats,sourceClose=360_000)
        self.assertEqual((len(pool),stats.capacity),(1,1))
        self.assertTrue(old.terminal)
        self.assertIn('capacity',old.reason)

    def test_recheck_carries_existing_retry_budget(self):
        e=Replay();stats=e.record('Stats');pool=[];records=[];e.globals['high']=101.
        self.admit(e,pool,records,stats,top5M=101.)
        records[0].retries=1
        self.admit(e,pool,records,stats)
        self.assertEqual(pool[0].retries,1)


if __name__=='__main__':
    unittest.main()
