"""Execute the real OB Pine transition bodies with confirmed-bar fixtures.

This is a small scalar/array adapter, not a TradingView runtime, TA engine or
backtest. Pivots are already confirmed inputs. No desktop/trading APIs are used.
"""
import copy
import math
from pathlib import Path
import re
from types import SimpleNamespace
import unittest

from pine_scalar import ScalarPine


ROOT = Path(__file__).resolve().parents[1]
BASE = next((ROOT / 'אינדיקטוריםTRADING VIEW').rglob('OB_5M_Entry_1M_Circles_v5.pine'))
AUDIT = BASE.with_name('OB_5M_Entry_1M_Circles_v5_1.pine')
NAN = float('nan')


def body(source, declaration):
    lines = source.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(declaration))
    result = []
    for line in lines[start + 1:]:
        if line and not line.startswith(' '):
            break
        result.append(line)
    return '\n'.join(result)


class BarScalar(ScalarPine):
    def evaluate(self, expression, values):
        expression = re.sub(r'\b(open|high|low|close|time_close|time)\[([^\]]+)\]',
                            lambda m: f"history('{m[1]}', {m[2]})", expression)
        values = values | {'history': lambda key, n: values['_history'][key][int(n)]
                          if 0 <= int(n) < len(values['_history'][key]) else NAN}
        # Resolve parenthesized ternaries before the base top-level parser.
        while '?' in expression:
            stack=[]; quote=None; replaced=False
            for i,char in enumerate(expression):
                if char in ('"',"'"):
                    quote=None if quote==char else char if quote is None else quote
                if quote is not None:
                    continue
                if char=='(':
                    stack.append(i)
                elif char==')':
                    start=stack.pop()
                    inner=expression[start+1:i]
                    if '?' in inner:
                        key=f'_conditional_{len(values)}'
                        values=values|{key:self.evaluate(inner,values)}
                        expression=expression[:start]+key+expression[i+1:]
                        replaced=True
                        break
            if not replaced:
                break
        return super().evaluate(expression, values)


class OBReplay:
    fields = ('usedLow', 'usedHigh', 'shortID', 'shortSourceClose', 'shortTop',
              'shortBottom', 'shortExtreme', 'longID', 'longSourceClose',
              'longTop', 'longBottom', 'longExtreme')

    def __init__(self, source):
        self.source = source
        self.scalar = BarScalar(source)
        self.array = SimpleNamespace(size=len, get=lambda a, i: a[int(i)],
                                     includes=lambda a, v: v in a,
                                     push=lambda a, v: a.append(v),
                                     remove=lambda a, i: a.pop(int(i)),
                                     shift=lambda a: a.pop(0))
        self.globals = dict(syminfo=SimpleNamespace(mintick=.25), stopTicks=1,
                            sweepTicks=1, capStop=False, maxStop=10, minRR=0,
                            allowSameBar=True, maxWait=100, maxCandidates=8,
                            minorLen=1, showZones=False, array=self.array)
        self.globals['Setup'] = SimpleNamespace(new=self.setup)

    def context_nodes(self):
        start = self.source.find('    // BEGIN OB AUDIT STATE')
        if start < 0:
            start = self.source.index('    bool bearBOS')
        end = self.source.index('    [shortID,', start)
        return self.scalar.parse(self.source[start:end])

    def context(self, values):
        self.scalar.execute(self.context_nodes(), values)
        return tuple(values.get(name) for name in self.fields)

    def record(self, type_name):
        result = {}
        self.scalar.execute(self.scalar.parse(body(self.source, 'type ' + type_name)), result)
        return SimpleNamespace(**result)

    def setup(self, **changes):
        value = self.record('Setup')
        value.__dict__.update(changes)
        value.beginSetup = lambda *args: self.method('beginSetup', s=value,
            **dict(zip(('side','eventID','sourceClose','top5M','bottom5M','extreme5M','prices','pivotTimes'),args)))
        value.advance = lambda side, minor, stats: self.method('advance', s=value,
                                                side=side,newMinor=minor,stats=stats)
        value.confirmEntry = lambda side, anchor, compact, stats: self.method('confirmEntry',
            s=value,side=side,anchor=anchor,compact=compact,stats=stats)
        return value

    def method(self, name, **arguments):
        values = self.globals | arguments
        declaration=('method ' if '\nmethod '+name+'(' in self.source else '')+name+'('
        return self.scalar.execute(self.scalar.parse(body(self.source,declaration)), values)


def scenario(side=-1):
    # A confirmed low at bar 80, a later confirmed high at 90, and a BOS at 100.
    values = dict(bar_index=100,time_close=30_000_000,structuralLow=100,
                  structuralHigh=105,lowBar=80,highBar=90,maxLeg=100,obSearch=10,
                  stopTicks=1,syminfo=SimpleNamespace(mintick=.25))
    values.update({field:None for field in OBReplay.fields})
    values['_history'] = {k:[100.] * 40 for k in ('open','high','low','close')}
    values['_history']['time'] = [30_000_000-i*300_000 for i in range(40)]
    values['_history']['time_close'] = [30_000_000-i*300_000 for i in range(40)]
    set_candle(values,0,101,102,98,99)
    set_candle(values,1,100,102,99,101)
    set_candle(values,10,103,105,102,104)
    if side == 1:
        values['structuralLow'],values['structuralHigh']=95,100
        values['lowBar'],values['highBar']=90,80
        for i in range(40):
            h=values['_history']
            o,hi,lo,c=(h[k][i] for k in ('open','high','low','close'))
            set_candle(values,i,200-o,200-lo,200-hi,200-c)
    return values


def set_candle(values,index,o,h,l,c):
    assert l <= min(o,c) <= max(o,c) <= h
    for name,value in zip(('open','high','low','close'),(o,h,l,c)):
        values['_history'][name][index]=value
        if index == 0:
            values[name]=value


def same_state(left,right):
    return all(a == b or isinstance(a,float) and isinstance(b,float)
               and math.isnan(a) and math.isnan(b) for a,b in zip(left,right))


class StructuralLevelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source=BASE.read_text(encoding='utf-8')

    def test_valid_first_break_produces_context_in_both_directions(self):
        for side in (-1,1):
            values=scenario(side);OBReplay(self.source).context(values)
            key='shortID' if side==-1 else 'longID'
            self.assertEqual(values[key],values['time_close'])

    def test_failed_first_break_is_a_broken_level_not_a_future_retry(self):
        # Changing this expectation would relax the one-BOS-per-pivot rule.
        for side in (-1,1):
            values=scenario(side)
            missing='highBar' if side==-1 else 'lowBar'
            values[missing]=None
            engine=OBReplay(self.source);engine.context(values)
            key='shortID' if side==-1 else 'longID'
            used='usedLow' if side==-1 else 'usedHigh'
            level='lowBar' if side==-1 else 'highBar'
            self.assertIsNone(values[key])
            self.assertEqual(values[used],values[level])
            values[missing]=90
            values['time_close']+=300_000
            engine.context(values)  # Another crossing of the same broken level.
            self.assertIsNone(values[key])
            values[level]=81  # A distinct newly confirmed structural pivot.
            values['time_close']+=300_000
            engine.context(values)
            self.assertEqual(values[key],values['time_close'])

    def test_nearest_opposite_candle_failure_does_not_select_an_older_zone(self):
        values=scenario();set_candle(values,10,100,105,98,101)
        set_candle(values,11,103,105,102,104)
        OBReplay(self.source).context(values)
        self.assertIsNone(values['shortID'])

    def test_deferring_consumption_would_allow_an_extra_rebreak_signal(self):
        mutated=self.source
        for used,level,event in [('usedLow','lowBar','shortID'),('usedHigh','highBar','longID')]:
            mutated=mutated.replace(f'        {used} := {level}\n','',1)
            mutated=mutated.replace(f'                        {event} := time_close',
                f'                        {used} := {level}\n                        {event} := time_close',1)
        for side in (-1,1):
            old,new=scenario(side),scenario(side)
            opposite='highBar' if side==-1 else 'lowBar'
            old[opposite]=new[opposite]=None
            original,relaxed=OBReplay(self.source),OBReplay(mutated)
            original.context(old);relaxed.context(new)
            old[opposite]=new[opposite]=90
            old['time_close']+=300_000;new['time_close']+=300_000
            original.context(old);relaxed.context(new)
            event='shortID' if side==-1 else 'longID'
            self.assertIsNone(old[event])
            self.assertEqual(new[event],new['time_close'])


class AuditEquivalenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original=BASE.read_text(encoding='utf-8')
        cls.audit=AUDIT.read_text(encoding='utf-8')

    def test_every_entry_and_candidate_transition_is_byte_identical(self):
        begin='type Stats\n';end='processStage('
        self.assertEqual(self.original.split(begin,1)[1].split(end,1)[0],
                         self.audit.split(begin,1)[1].split(end,1)[0])

    def test_raw_bos_conditions_and_level_consumption_are_byte_identical(self):
        original=self.original[self.original.index('    bool bearBOS'):]
        original=original.split('    [shortID,',1)[0]
        audited=self.audit[self.audit.index('    bool bearBOS'):]
        audited=audited.split('    [shortID,',1)[0]
        audited=re.sub(r'    // BEGIN OB AUDIT COUNTS.*?    // END OB AUDIT COUNTS\n',
                       '',audited,flags=re.S)
        audited='\n'.join(l for l in audited.splitlines() if '// OB AUDIT ONLY' not in l)+'\n'
        self.assertEqual(original,audited)

    def test_actual_htf_state_and_contexts_match_over_edge_case_grid(self):
        for side in (-1,1):
            for pivot in (None,79,80,90):
                for age in (5,100,101):
                    for shape in ('valid','missing','inside','stop'):
                        old=scenario(side);old['highBar' if side==-1 else 'lowBar']=pivot
                        if pivot is not None:old['bar_index']=pivot+age
                        if shape=='missing':
                            for i in range(40):set_candle(old,i,100,101,99,100)
                            if side==-1:set_candle(old,0,101,102,98,99);set_candle(old,1,100,102,99,101)
                            else:set_candle(old,0,99,102,98,101);set_candle(old,1,100,101,98,99)
                        elif shape=='inside':
                            offset=old['bar_index']-(pivot or 0)
                            if 0 <= offset < 40:
                                if side==-1:set_candle(old,offset,100,105,98,101)
                                else:set_candle(old,offset,100,102,95,99)
                        elif shape=='stop':
                            if side==-1:set_candle(old,0,101,105.25,98,99)
                            else:set_candle(old,0,99,102,94.75,101)
                        new=copy.deepcopy(old)
                        with self.subTest(side=side,pivot=pivot,age=age,shape=shape):
                            self.assertTrue(same_state(OBReplay(self.original).context(old),
                                                       OBReplay(self.audit).context(new)))

    def test_transport_and_nonrepainting_tuple_offsets_remain_intact(self):
        self.assertEqual(self.original.split('// BEGIN ROI LIVE PANEL V1',1)[1],
                         self.audit.split('// BEGIN ROI LIVE PANEL V1',1)[1])
        closed=body(self.audit,'closedHtfContexts()')
        returned=closed.strip().splitlines()[-1].strip()[1:-1].split(', ')
        self.assertTrue(all(v.endswith('[1]') for v in returned))
        self.assertIn('lookahead = barmerge.lookahead_on',self.audit)


class DiagnosticClassificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source=AUDIT.read_text(encoding='utf-8')

    def test_every_closed_5m_rejection_has_a_precise_code_and_counter(self):
        for side in (-1,1):
            for code,field in [(1,'Created'),(2,'Used'),(3,'Leg'),(4,'Leg'),
                               (5,'Leg'),(6,'Missing'),(7,'Departure'),(8,'Stop')]:
                values=scenario(side);prefix='aS' if side==-1 else 'aL'
                opposite='highBar' if side==-1 else 'lowBar'
                pivot='lowBar' if side==-1 else 'highBar'
                if code==2:values['usedLow' if side==-1 else 'usedHigh']=values[pivot]
                elif code==3:values[opposite]=None
                elif code==4:values[opposite]=values[pivot]
                elif code==5:values['bar_index']=values[opposite]+101
                elif code==6:
                    for n in range(10,20):set_candle(values,n,100,101,99,100)
                elif code==7:
                    if side==-1:set_candle(values,10,100,105,98,101)
                    else:set_candle(values,10,100,102,95,99)
                elif code==8:
                    if side==-1:set_candle(values,0,101,105.25,98,99)
                    else:set_candle(values,0,99,102,94.75,101)
                OBReplay(self.source).context(values)
                with self.subTest(side=side,code=code):
                    self.assertEqual(values[prefix+'Code'],code)
                    self.assertEqual(values[prefix+field],1)
                    self.assertEqual(values[prefix+'When'],values['time_close'])
                    self.assertEqual(sum(values[prefix+f] for f in
                        ('Used','Leg','Missing','Departure','Stop','Created')),values[prefix+'Crosses'])

    def test_counters_persist_and_do_not_create_additional_contexts(self):
        values=scenario();engine=OBReplay(self.source)
        engine.context(values);first=values['shortID']
        values['time_close']+=300_000;engine.context(values)
        self.assertEqual((values['aSCrosses'],values['aSCreated'],values['aSUsed']),(2,1,1))
        self.assertEqual(values['shortID'],first)
        values['_history']['close'][1]=values['close']
        engine.context(values)
        self.assertEqual(values['aSCrosses'],2)

    def test_max_leg_boundary_remains_inclusive(self):
        for age,created in [(100,True),(101,False)]:
            values=scenario();values['bar_index']=90+age
            for key in ('open','high','low','close'):
                values['_history'][key].extend([100.] * 120)
            set_candle(values,age,103,105,102,104)
            OBReplay(self.source).context(values)
            self.assertEqual(values['shortID'] is not None,created)


class CompactPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = AUDIT.read_text(encoding='utf-8')
        cls.scalar = BarScalar(cls.source)

    def next_condition(self, phase, side, ready=False, enabled=True):
        values = dict(s=SimpleNamespace(phase=phase, idm=100, bottom=102, top=105),
                      side=side, ready=ready, enabled=enabled, sweepTicks=1,
                      syminfo=SimpleNamespace(mintick=.25),
                      str=SimpleNamespace(tostring=lambda n, f: f'{n:.2f}'),
                      format=SimpleNamespace(mintick='tick'))
        return self.scalar.execute(self.scalar.parse(body(self.source, 'compactNext(')), values)

    def test_stage_text_and_prices_match_entry_comparisons(self):
        for side, sweep, rejection in ((-1, '>= 100.25', '< 102.00'),
                                       (1, '<= 99.75', '> 105.00')):
            self.assertEqual(self.next_condition(0, side), '5M BOS + OB')
            self.assertEqual(self.next_condition(1, side), '1M IDM pivot')
            self.assertEqual(self.next_condition(2, side), '1M sweep\n'+sweep)
            self.assertEqual(self.next_condition(3, side), 'OB rejection\n'+rejection)
            self.assertEqual(self.next_condition(3, side, ready=True), 'Signal confirmed')
            self.assertEqual(self.next_condition(3, side, ready=True, enabled=False), 'Disabled')

    def test_compact_and_expanded_cells_fit_allocated_rows(self):
        self.assertIn('showDiagnostics ? 26 : 6', self.source)
        compact = self.source.split('    if not showDiagnostics\n', 1)[1].split('    else\n', 1)[0]
        rows = [int(n) for n in re.findall(r'table.cell\(panel, \d, (\d),', compact)]
        self.assertEqual(set(rows), {1, 2, 3, 4, 5})
        self.assertIn('Last 5M check', compact)
        self.assertIn('not necessarily the current blocker', compact)
        self.assertIn('not confirmation of a bot order', compact)
        self.assertNotIn('Filtered cand.', compact)
        self.assertIn('row + 18', self.source)


class RejectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source=AUDIT.read_text(encoding='utf-8')

    def ready(self,phase=2):
        engine=OBReplay(self.source)
        engine.globals.update(open=101,high=103,low=99,close=100,time=600_000,
                              bar_index=20,_history={'time':[600_000,540_000]})
        setup=engine.setup(phase=phase,born=0,source=0,top=105,bottom=102,
                           idm=101.5,extreme=95,stop=105.25,target=95)
        return engine,setup,engine.record('Stats')

    def test_known_sweep_then_directional_rejection_can_confirm(self):
        engine,setup,stats=self.ready()
        self.assertTrue(setup.advance(-1,NAN,stats))
        self.assertEqual(stats.confirmations,1)

    def test_touch_before_known_sweep_is_rejected(self):
        engine,setup,stats=self.ready(1)
        self.assertFalse(setup.advance(-1,NAN,stats))
        self.assertEqual((setup.phase,stats.early),(0,1))

    def test_pivot_confirmed_this_bar_cannot_authorize_same_bar_path(self):
        engine,setup,stats=self.ready(1)
        self.assertFalse(setup.advance(-1,101.5,stats))
        self.assertEqual(stats.sequence,1)

    def test_disabled_or_unsupported_same_bar_path_remains_rejected(self):
        for disabled in (False,True):
            engine,setup,stats=self.ready()
            if disabled:engine.globals['allowSameBar']=False
            else:engine.globals['open']=102
            self.assertFalse(setup.advance(-1,NAN,stats))
            self.assertEqual(stats.sequence,1)

    def test_stop_breach_and_expiry_still_remove_setup(self):
        for expired in (False,True):
            engine,setup,stats=self.ready()
            if expired:engine.globals['bar_index']=100
            else:engine.globals['high']=105.25
            self.assertFalse(setup.advance(-1,NAN,stats))
            self.assertEqual(stats.expired if expired else stats.invalid,1)

    def test_target_touched_before_confirmation_still_rejects(self):
        for phase in (2,3):
            engine,setup,stats=self.ready(phase)
            engine.globals['low']=95
            self.assertFalse(setup.advance(-1,NAN,stats))
            self.assertEqual(stats.targetGone,1)

    def test_later_retest_can_confirm(self):
        engine,setup,stats=self.ready(3)
        self.assertTrue(setup.advance(-1,NAN,stats))

    def test_optional_filters_off_do_not_allow_nonpositive_risk_or_reward(self):
        for bad_stop in (False,True):
            engine,setup,stats=self.ready()
            if bad_stop:setup.stop=99
            else:setup.target=101
            self.assertFalse(setup.confirmEntry(-1,setup.target,False,stats))
            self.assertEqual(stats.risk if bad_stop else stats.reward,1)

    def test_enabled_distance_and_reward_filters_remain_effective(self):
        for cap in (False,True):
            engine,setup,stats=self.ready()
            if cap:engine.globals.update(capStop=True,maxStop=4)
            else:engine.globals['minRR']=2
            self.assertFalse(setup.confirmEntry(-1,95,False,stats))
            self.assertEqual(stats.risk if cap else stats.reward,1)

    def test_same_source_ob_is_not_readmitted_under_a_new_event_id(self):
        engine,setup,stats=self.ready()
        engine.globals['high']=101
        pool,sources=[],[]
        args=dict(pool=pool,sources=sources,stats=stats,side=-1,eventID=540_000,
                  sourceClose=300_000,top5M=105,bottom5M=102,extreme5M=95,
                  prices=[],pivotTimes=[],newMinor=NAN)
        self.assertFalse(engine.method('admitContext',**args)[0])
        self.assertEqual(len(pool),1)
        args['eventID']=600_000
        self.assertFalse(engine.method('admitContext',**args)[0])
        self.assertEqual((len(pool),stats.duplicate),(1,1))
