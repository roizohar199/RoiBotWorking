"""Replay the actual Pine transition block with confirmed OHLC fixtures.

This verifies transitions, not Pine compilation, TA calculations or profitability.
"""
import math
from pathlib import Path
from types import SimpleNamespace
import unittest

from test_ob_strategy_audit import BarScalar

SOURCE = (Path(__file__).resolve().parents[1] / 'אינדיקטוריםTRADING VIEW' /
          'אסטרטגיות' / 'Roi_Four_Methods_15_5_1_Rectangles_v3.pine').read_text(encoding='utf-8')


class TransitionTests(unittest.TestCase):
    def setUp(self):
        self.scalar = BarScalar(SOURCE)
        start = SOURCE.index('                if invalid\n')
        end = SOURCE.index('        int j=array.size(setups)-1', start)
        block = SOURCE[start:end].replace(
            '[obTop,obBottom]=f_opposite(c.direction==1,bar_index-c.born)',
            'obTop=ob_pair[0]\n                                obBottom=ob_pair[1]')
        self.nodes = self.scalar.parse(block)
        self.counts = []
        self.reasons = []

    def values(self, method=2, direction=1, stage=0):
        c = SimpleNamespace(methodId=method, direction=direction, stage=stage,
                            stageBar=9, born=5, expires=100_000, active=True,
                            trigger=100., top=99., bottom=98., invalidPrice=97.,
                            frozenMid=100., touchedBar=None, mssCounted=False)
        return dict(c=c, invalid=False, touched=True, hit=False, time_close=10_000,
                    bar_index=10, open=99., close=101., high=102., low=98.,
                    knownHigh=100., knownLow=100., buffer=.25,
                    sameBarS2=True, mssBarFVG=True, bullFVG=True, bearFVG=True,
                    confirmWindow=15, sweepWindow=15, entryWindow=10,
                    fvgWindow=3, atr1=2., mssBodyATR=.35, top=99., bottom=98.,
                    retestTolerance=.25, retestConfirmBars=2, halfRule='Zone midpoint',
                    ob_pair=(99.,98.), longMask=0, shortMask=0, gates=['']*4,
                    array=SimpleNamespace(set=lambda a,i,v: a.__setitem__(i,v)),
                    math=SimpleNamespace(abs=abs, floor=math.floor), int=int,
                    _history={'high':[102.,101.,99.], 'low':[98.,97.,96.]},
                    f_count=lambda m,k: self.counts.append((m,k)),
                    f_reason=lambda m,r: self.reasons.append((m,r)),
                    f_allowed=lambda direction: True,
                    f_mss=lambda *args: self.scalar.call('f_mss',*args),
                    f_recent_touch=lambda *args: self.scalar.call('f_recent_touch',*args))

    def advance(self, values):
        self.scalar.execute(self.nodes, values)
        return values['c']

    def test_s2_touch_and_mss_arms_without_same_bar_entry_both_sides(self):
        for direction in (1,-1):
            v=self.values(direction=direction)
            if direction == -1:
                v.update(open=101.,close=99.)
            c=self.advance(v)
            self.assertEqual(c.stage,4)
            self.assertTrue(c.active)
            self.assertFalse(v['hit'])
            self.assertEqual(c.stageBar,10)

    def test_s2_strict_setting_does_not_accept_already_broken_level(self):
        v=self.values(); v['sameBarS2']=False
        self.assertEqual(self.advance(v).stage,0)

    def test_s3_mss_bar_fvg_arms_but_never_enters_same_bar(self):
        for direction in (1,-1):
            v=self.values(method=3,direction=direction,stage=1)
            if direction == -1:
                v.update(open=101.,close=99.)
            c=self.advance(v)
            self.assertEqual(c.stage,3)
            self.assertTrue(c.active)
            self.assertFalse(v['hit'])

    def test_fvg_before_sweep_is_not_accepted(self):
        v=self.values(method=3,stage=1); v['c'].born=9
        self.assertEqual(self.advance(v).stage,2)

    def test_mss_body_filter_still_blocks_weak_candle(self):
        v=self.values(method=3,stage=1); v.update(open=100.5,close=101.,atr1=10.)
        self.assertEqual(self.advance(v).stage,1)
        self.assertIn('body below ATR',self.reasons[-1][1])

    def test_retest_touch_memory_is_bounded_both_sides(self):
        for direction in (1,-1):
            for age,expected in ((1,True),(2,True),(3,False)):
                v=self.values(method=3,direction=direction,stage=3)
                v.update(touched=False)
                v['c'].touchedBar=10-age
                if direction == -1:
                    v.update(open=100.,close=97.)
                self.advance(v)
                self.assertEqual(v['hit'],expected)
                self.assertEqual(v['c'].active,not expected)

    def test_s2_retest_memory_and_no_same_mss_bar_entry(self):
        v=self.values(stage=4); v['c'].stageBar=10
        self.advance(v); self.assertFalse(v['hit'])
        v['bar_index']=11
        self.advance(v); self.assertTrue(v['hit'])

    def test_invalid_or_expired_setup_cannot_use_remembered_touch(self):
        for invalid,stamp in ((True,10_000),(False,100_000)):
            v=self.values(method=3,stage=3)
            v.update(invalid=invalid,time_close=stamp)
            v['c'].touchedBar=9
            self.advance(v)
            self.assertFalse(v['c'].active)
            self.assertFalse(v['hit'])

    def test_s4_missing_ob_does_not_kill_or_extend_mss_window(self):
        v=self.values(method=4,stage=1); v['ob_pair']=(float('nan'),float('nan'))
        self.advance(v)
        self.assertTrue(v['c'].active)
        self.assertEqual(v['c'].stageBar,9)
        self.assertEqual(self.counts.count((4,2)),1)
        v['bar_index']=11
        self.advance(v)
        self.assertEqual(self.counts.count((4,2)),1)
        v['bar_index']=25
        self.advance(v)
        self.assertFalse(v['c'].active)

    def test_retry_needs_resolution_and_gap_and_can_be_disabled(self):
        retry=lambda same,enabled,busy,previous,now,gap: self.scalar.call(
            'f_retry',same,enabled,busy,previous,now,gap)
        self.assertFalse(retry(True,True,True,5,10,3))
        self.assertFalse(retry(True,True,False,9,10,3))
        self.assertFalse(retry(True,False,False,5,10,3))
        self.assertTrue(retry(True,True,False,5,10,3))
        self.assertTrue(retry(False,False,False,None,10,3))

    def test_resolved_setup_cannot_emit_again(self):
        v=self.values(method=3,stage=3)
        v['c'].touchedBar=9
        # Use the production outer active guard as well as its transition body.
        guarded=[('if',[('c.active',self.nodes)])]
        self.scalar.execute(guarded,v)
        self.assertEqual(v['longMask'],4)
        v.update(longMask=0,hit=False,bar_index=11)
        self.scalar.execute(guarded,v)
        self.assertEqual(v['longMask'],0)
        self.assertFalse(v['hit'])

    def test_conflict_is_reported_and_still_blocks_both_sides(self):
        start=SOURCE.index('    conflict:=longMask>0 and shortMask>0')
        end=SOURCE.index('    if signalLong or signalShort',start)
        v=self.values()
        v.update(longMask=2,shortMask=8,inAudit=True,conflicts=[0]*4)
        v['array'].get=lambda a,i: a[i]
        block=SOURCE[start:end].replace('for methodId=1','for methodId = 1')
        self.scalar.execute(self.scalar.parse(block),v)
        self.assertTrue(v['conflict'])
        self.assertFalse(v['signalLong'])
        self.assertFalse(v['signalShort'])
        self.assertEqual(v['conflicts'],[0,1,0,1])


if __name__ == '__main__':
    unittest.main()
