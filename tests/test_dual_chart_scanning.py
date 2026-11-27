"""Two chart sources, fake desktop only, one account reader and entry gate."""
import copy
from dataclasses import replace
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from position_guard import WindowsAccountReader, PositionGate, AccountView
from signal_tracker import find_markers, MarkerTracker
import test_ticket_guard as ticket_tests
from test_ob_circles import frame as circle_frame
from test_signal_tracker import frame as triangle_frame


class DualChartTests(unittest.TestCase):
    pixel = ticket_tests.TicketGuardTests.pixel
    click = ticket_tests.TicketGuardTests.click

    def setUp(self):
        ticket_tests.TicketGuardTests.setUp(self)
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.cfg.update(use_ticket=False, fill_sltp=False, scan_bound_chart=True)
        self.cfg['position_guard'].update(chart_name='Chart #4',
            chart_description='Chart for CME_MINI:NQZ2026, 1 second', chart_descriptions=[])
        self.ob = copy.deepcopy(self.cfg)
        self.ob.update(red_rgb=[255,152,0], green_rgb=[0,229,255])
        self.ob['position_guard'].update(chart_name='Chart #1',
            chart_description='Chart for CME_MINI:NQZ2026, 1 minute')
        self.bot.CFG_FILE = str(Path(self.folder.name)/'triangles.json')
        self.bot.OB_CFG_FILE = str(Path(self.folder.name)/'ob.json')
        Path(self.bot.CFG_FILE).write_text(json.dumps(self.cfg))
        Path(self.bot.OB_CFG_FILE).write_text(json.dumps(self.ob))
        self.bounds = {'triangles': (100,100,360,310), 'ob-circles': (500,100,760,310)}
        self.guard.monitor.latest.signal_chart_bounds = self.bounds
        self.guard.monitor.latest.signal_chart_reasons = {}

    def prepare(self, triangle_side=None, ob_side=None, historical=False, extra_frames=0):
        images = []
        empty_t, empty_o = triangle_frame(), circle_frame()
        tri = triangle_frame((triangle_side,80,90)) if triangle_side else empty_t
        circle = circle_frame((ob_side,130,90,8)) if ob_side else empty_o
        for _ in range(100):
            images += [tri if historical else empty_t, circle if historical else empty_o]
        for _ in range(2 + extra_frames):
            images += [tri, circle]
        self.bot.keyboard.is_pressed.side_effect = [False]*(102+extra_frames)+[True]
        capture = self.bot.mss.MSS.return_value
        capture.__enter__ = Mock(return_value=capture)
        capture.__exit__ = Mock(return_value=False)
        capture.grab.side_effect = images
        self.bot.enter = Mock(return_value=True)

    def run_both(self, dry=False):
        with self.bot.indicator_profile('both'):
            self.bot.run(dry=dry)

    def test_each_source_independently_selects_through_the_same_guard(self):
        for triangle, ob, expected in [('buy',None,'triangles'),(None,'sell','ob-circles')]:
            with self.subTest(expected=expected):
                self.prepare(triangle,ob)
                self.run_both()
                self.bot.enter.assert_called_once()
                cfg = self.bot.enter.call_args.args[0]
                self.assertEqual(cfg['active_signal_profile'],expected)
                self.assertEqual(cfg['position_guard']['chart_name'],'Chart #4')
                self.assertIs(self.bot.enter.call_args.kwargs['guard'],self.guard)

    def test_simultaneous_same_direction_is_one_entry_and_consumed(self):
        self.prepare('buy','buy',extra_frames=4)
        self.run_both()
        self.bot.enter.assert_called_once()
        self.assertEqual(self.bot.enter.call_args.args[0]['active_signal_profile'],'triangles')
        self.assertTrue(any('same-direction' in c.args[0] for c in self.bot.log.call_args_list))

    def test_opposite_directions_are_both_consumed_without_delayed_entry(self):
        self.prepare('buy','sell',extra_frames=4)
        self.run_both()
        self.bot.enter.assert_not_called()
        self.assertTrue(any('conflicting signals' in c.args[0] for c in self.bot.log.call_args_list))

    def test_startup_history_on_both_charts_never_enters(self):
        self.prepare('buy','sell',historical=True)
        self.run_both()
        self.bot.enter.assert_not_called()

    def test_test_never_enters_but_identifies_source(self):
        self.prepare(None,'buy')
        self.run_both(dry=True)
        self.bot.enter.assert_not_called()
        self.journal.record.assert_any_call('test_signal',side='buy',source='ob-circles')
        self.bot.pyautogui.click.assert_not_called()

    def test_open_account_discards_both_sources(self):
        self.prepare('buy','buy')
        self.guard.observe.return_value=False
        self.guard.reason='BLOCKED: open position'
        self.run_both()
        self.bot.enter.assert_not_called()

    def test_missing_ob_pane_never_falls_back_to_triangle_bounds(self):
        self.prepare('buy',None)
        self.guard.monitor.latest.signal_chart_bounds={'triangles':self.bounds['triangles']}
        # Only one capture per iteration because the OB chart is missing.
        capture=self.bot.mss.MSS.return_value
        capture.grab.side_effect=None
        capture.grab.return_value=triangle_frame()
        self.run_both()
        self.bot.enter.assert_not_called()
        self.assertTrue(all(c.args[0]['left']==108 for c in capture.grab.call_args_list))

    def test_cooldown_is_shared_between_sources(self):
        sources=self.bot.combined_sources()
        scanner=self.bot.SignalScanner(sources[1])
        capture=Mock()
        capture.grab.side_effect=[circle_frame(),circle_frame(('buy',130,90,8)),circle_frame(('buy',130,90,8))]
        self.bot.time.now=0
        scanner.capture(capture,self.bounds['ob-circles'],None,5)
        self.bot.time.now=.4
        scanner.capture(capture,self.bounds['ob-circles'],.1,5)
        scanner.capture(capture,self.bounds['ob-circles'],.1,5)
        self.assertIsNone(scanner.selected)
        self.assertTrue(any('cooldown' in text for text in scanner.messages))

    def test_chart_recovery_rebaselines_visible_old_circles(self):
        scanner=self.bot.SignalScanner(self.bot.combined_sources()[1])
        capture=Mock();capture.grab.return_value=circle_frame(('buy',130,90,8))
        scanner.capture(capture,self.bounds['ob-circles'],None,5)
        self.bot.time.now+=.4
        scanner.capture(capture,self.bounds['ob-circles'],None,5)
        self.assertIsNone(scanner.selected)
        self.assertFalse(scanner.capture(capture,None,None,5))
        self.bot.time.now+=.4
        scanner.capture(capture,self.bounds['ob-circles'],None,5)
        self.bot.time.now+=.4
        scanner.capture(capture,self.bounds['ob-circles'],None,5)
        self.assertIsNone(scanner.selected)

    def test_duplicate_chart_and_other_symbol_or_account_bindings_are_refused(self):
        for changes in ({'chart_name':'Chart #4'}, {'account':'other'},
                        {'chart_description':'Chart for CME_MINI:ESZ2026, 1 minute'}):
            with self.subTest(changes=changes):
                cfg=copy.deepcopy(self.ob)
                cfg['position_guard'].update(changes)
                Path(self.bot.OB_CFG_FILE).write_text(json.dumps(cfg))
                with self.assertRaises(ValueError):
                    self.bot.combined_sources()

    def test_real_user_circle_pixels_detect_and_are_baselined(self):
        path = Path(__file__).parent / "fixtures/ob_long_circle.npz"
        if not path.is_file():
            self.skipTest("Local desktop capture is unavailable")
        with np.load(path) as fixture:
            img=fixture['image']
        markers=find_markers(img,[96,195,215],25,12,'buy',shape='circle')
        self.assertEqual([(m.side,m.x,m.y) for m in markers],[('buy',250,161)])
        tracker=MarkerTracker()
        self.assertEqual(tracker.update(markers,0),[])
        self.assertEqual(tracker.update(markers,.4),[])


class SignalChartReaderTests(unittest.TestCase):
    def setup_reader(self):
        def node(name,description,x):
            return SimpleNamespace(Name=name,description=description,IsOffscreen=False,
                BoundingRectangle=SimpleNamespace(left=x,top=100,right=x+400,bottom=400))
        self.a=node('Chart #4','Chart for TEST:NQ, 1 second',100)
        self.b=node('Chart #1','Chart for TEST:NQ, 1 minute',600)
        sources=[dict(indicator_profile=profile,scan_bound_chart=True,
                      position_guard=dict(chart_name=chart.Name,chart_description=chart.description))
                 for profile,chart in [('triangles',self.a),('ob-circles',self.b)]]
        reader=WindowsAccountReader(dict(signal_sources=sources))
        reader.window=SimpleNamespace(NativeWindowHandle=42)
        reader.signal_charts={self.a.Name:self.a,self.b.Name:self.b}
        reader.auto=SimpleNamespace(WindowFromPoint=lambda *p:42,GetAncestor=lambda h,n:h)
        reader._walk=lambda chart,**kw:iter([SimpleNamespace(Name=chart.description)])
        return reader

    def test_two_distinct_verified_native_rectangles(self):
        reader=self.setup_reader()
        data=reader._signal_data()
        self.assertEqual(data['signal_chart_bounds'],
                         {'triangles':(100,100,500,400),'ob-circles':(600,100,1000,400)})

    def test_covered_or_wrong_timeframe_ob_pane_does_not_invalidate_other_pane(self):
        reader=self.setup_reader()
        reader.auto.WindowFromPoint=lambda x,y:99 if x>550 else 42
        data=reader._signal_data()
        self.assertIsNotNone(data['signal_chart_bounds']['triangles'])
        self.assertIsNone(data['signal_chart_bounds']['ob-circles'])
        reader=self.setup_reader();self.b.description='Chart for TEST:NQ, 5 seconds'
        self.assertIsNone(reader._signal_data()['signal_chart_bounds']['ob-circles'])

    def test_shared_pane_is_read_once_and_each_route_keeps_its_symbol_binding(self):
        reader = self.setup_reader()
        minute = reader.cfg['signal_sources'][1]
        reader.cfg['signal_sources'] += [
            dict(minute, indicator_profile='lh-1-5-15'),
            dict(minute, indicator_profile='ict', position_guard={
                'chart_name': 'Chart #1', 'chart_description': 'Chart for TEST:MNQ, 1 minute',
            }),
        ]
        reader._walk = Mock(wraps=reader._walk)
        reader.auto.WindowFromPoint = Mock(return_value=42)

        result = reader._signal_data()

        bounds = result['signal_chart_bounds']
        self.assertEqual(bounds['ob-circles'], (600, 100, 1000, 400))
        self.assertEqual(bounds['lh-1-5-15'], bounds['ob-circles'])
        self.assertIsNone(bounds['ict'])
        self.assertEqual(result['signal_chart_reasons']['ict'], 'Unexpected signal symbol/timeframe')
        self.assertEqual(sum(call.args[0] is self.b for call in reader._walk.call_args_list), 1)
        self.assertEqual(reader.auto.WindowFromPoint.call_count, 18)

    def test_failed_pane_rediscovery_retries_and_keeps_other_pane_verified(self):
        reader = self.setup_reader()
        reader.signal_charts.pop('Chart #1')
        walk = reader._walk
        discovery = Mock(side_effect=[RuntimeError('Transient UIA traversal failure'), iter([self.b])])
        reader._walk = lambda chart, **options: discovery() if chart is reader.window else walk(chart, **options)

        failed = reader._signal_data()
        self.assertIsNotNone(failed['signal_chart_bounds']['triangles'])
        self.assertIsNone(failed['signal_chart_bounds']['ob-circles'])
        self.assertEqual(failed['signal_chart_reasons']['ob-circles'], 'Signal chart discovery failed (RuntimeError)')
        self.assertEqual(reader._signal_data()['signal_chart_bounds']['ob-circles'], (600, 100, 1000, 400))
        self.assertEqual(discovery.call_count, 2)


class SharedReservationTests(unittest.TestCase):
    def test_final_source_recheck_and_one_durable_reservation_for_both_sources(self):
        cfg={'position_guard':{'account':'test','broker':'Paper Trading'}}
        clock=[100.]
        def view(bounds):
            clock[0]+=.15
            return AccountView(clock[0],'test','Paper Trading','flat',1,0,True,True,'fixture',
                               (10,20),(30,20),True,signal_chart_bounds=bounds)
        monitor=Mock()
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'state.json'
            gate=PositionGate(cfg,monitor,path,clock=lambda:clock[0])
            good={'triangles':(100,100,500,400),'ob-circles':(600,100,1000,400)}
            gate.observe(view(good));gate.observe(view(good))
            monitor.fresh.side_effect=lambda:view({})
            self.assertFalse(gate.claim('ob-circles',good['ob-circles']))
            self.assertFalse(path.exists())
            monitor.fresh.side_effect=lambda:view(good)
            self.assertFalse(gate.claim('ob-circles',(601,100,1000,400)))
            self.assertTrue(gate.claim('ob-circles',good['ob-circles']))
            self.assertEqual(json.loads(path.read_text())['phase'],'pending')
            self.assertFalse(gate.claim('triangles',good['triangles']))
