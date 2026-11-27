"""Optical protocol + synthetic panning scenes. No desktop or trading input."""
from dataclasses import replace
from pathlib import Path
import hashlib
import struct
import unittest
from unittest.mock import Mock

import numpy as np

from live_signal_panel import (ALPHABET, COLS, ROWS, MAX_AGE, INSTAGRAM_ENTRY_PROFILE, OB_PROFILE, Packet, PanelDecoder,
                               PanelError, LiveSignalTracker, checksum, panel_binding, unpack)
from position_guard import signal_scan_region
import test_ticket_guard as ticket_tests


def packet(profile=1, **changes):
    return replace(Packet(profile, 3, 1 if profile == 1 else 60, "CME_MINI:NQZ2026",
                          1000, 0, 0, None, 990), **changes)


def encode(value):
    data = bytearray(52)
    data[:4] = b"RBT1"
    data[4], data[5] = value.profile, value.flags
    data[6:8] = struct.pack(">H", value.interval)
    data[8] = len(value.ticker)
    data[9:9+len(value.ticker)] = bytes(ALPHABET.index(c)+1 for c in value.ticker)
    data[29:41] = struct.pack(">III", value.heartbeat, value.bar_close, value.emitted)
    data[41] = {None: 0, "buy": 1, "sell": 2}[value.side]
    data[42:46] = struct.pack(">I", value.epoch)
    data[46:50] = checksum(data[:46])
    return bytes(data)


def render(value, width=168, height=108, left=8, top=40, background=None):
    image = (np.zeros((220, 360, 4), dtype=np.uint8) if background is None else background.copy())
    cells = np.zeros((ROWS+2, COLS+2), dtype=np.uint8)
    cells[1:-1, 1:-1] = np.unpackbits(np.frombuffer(encode(value), dtype=np.uint8)).reshape(ROWS, COLS)
    for row in range(ROWS+2):
        for column in range(COLS+2):
            color = ([230, 0, 230] if row in (0, ROWS+1) or column in (0, COLS+1)
                     else [245]*3 if cells[row, column] else [12]*3)
            y1 = top + round(row*height/(ROWS+2))
            y2 = top + round((row+1)*height/(ROWS+2))
            x1 = left + round(column*width/(COLS+2))
            x2 = left + round((column+1)*width/(COLS+2))
            image[y1:y2, x1:x2, :3] = color
    return image


class DecoderTests(unittest.TestCase):
    def test_unified_entry_packet_requires_pinned_dated_symbol_and_five_minutes(self):
        ticker = "CME_MINI:MNQZ2026"
        for side in ("buy", "sell"):
            valid = packet(10, ticker=ticker, interval=300, side=side, bar_close=1000, emitted=1000)
            decoder = PanelDecoder(profile=10)
            decoder.decode(render(valid)).validate(INSTAGRAM_ENTRY_PROFILE, {ticker}, 300, 1000.1)
            for invalid in (replace(valid, ticker="CME_MINI:NQZ2026"), replace(valid, interval=60)):
                with self.assertRaises(PanelError):
                    decoder.decode(render(invalid)).validate(INSTAGRAM_ENTRY_PROFILE, {ticker}, 300, 1000.1)

    def test_exact_symbol_timeframe_side_and_epoch_survive_pixel_transport(self):
        for profile in (1, 2, 3, 5):
            for side in ("buy", "sell"):
                expected=packet(profile, side=side, bar_close=1000, emitted=1000)
                self.assertEqual(PanelDecoder().decode(render(expected)), expected)

    def test_ob_v61_accepts_own_packets_and_rejects_legacy_ob_transport(self):
        for root in ("NQ", "MNQ"):
            ticker = f"CME_MINI:{root}Z2026"
            for side in ("buy", "sell"):
                value = packet(5, ticker=ticker, side=side, bar_close=1000, emitted=1000)
                PanelDecoder(profile=5).decode(render(value)).validate(OB_PROFILE, {ticker}, 60, 1000.1)
                with self.assertRaises(PanelError):
                    PanelDecoder(profile=5).decode(render(replace(value, profile=2)))

    def test_liquidity_hunter_requires_its_exact_one_minute_contract(self):
        for symbol in ("NQ", "MNQ"):
            ticker = f"CME_MINI:{symbol}1!"
            cfg = {"indicator_profile": "lh-1-5-15", "position_guard": {
                "chart_description": f"Chart for {ticker}, 1 minute",
                "chart_descriptions": [
                    f"Chart for {ticker}, 1 second",
                    f"Chart for CME_MINI:{symbol}Z2026, 1 minute",
                ],
            }}
            profile, tickers, interval = panel_binding(cfg)
            self.assertEqual(tickers, {ticker, f"CME_MINI:{symbol}Z2026"})
            event = packet(3, ticker=ticker, side="sell", bar_close=1000, emitted=1000)
            decoded = PanelDecoder().decode(render(event))
            decoded.validate(profile, tickers, interval, 1000.1)
            for wrong in ({"profile": 2}, {"interval": 1}, {"flags": 0},
                          {"ticker": "CME_MINI:ES1!"}):
                with self.subTest(symbol=symbol, wrong=wrong), self.assertRaises(PanelError):
                    replace(decoded, **wrong).validate(profile, tickers, interval, 1000.1)

    def test_fractional_cell_sizes_zoom_and_shifted_pane(self):
        expected=packet()
        for width, height, left, top in ((168,108,8,40),(139,83,39,92),(253,151,0,0),(112,72,240,120),
                                         (168,108,0,112)):
            with self.subTest(width=width,height=height):
                self.assertEqual(PanelDecoder().decode(render(expected,width,height,left,top)),expected)

    def test_one_pixel_border_rounding_does_not_duplicate_frame(self):
        expected = packet(3, side="buy", bar_close=1000, emitted=1000)
        image = render(expected, width=168, height=162, left=8, top=40)
        image[40, 175, :3] = 128
        self.assertEqual(PanelDecoder(profile=3).decode(image), expected)

    def test_panning_changing_candle_pixels_cannot_create_or_change_packet(self):
        random=np.random.default_rng(7)
        for _ in range(8):
            background=random.integers(0,180,(220,360,4),dtype=np.uint8)
            self.assertEqual(PanelDecoder().decode(render(packet(),background=background)),packet())

    def test_missing_clipped_covered_ambiguous_and_corrupt_packets_rejected(self):
        image=render(packet())
        corrupt=image.copy(); corrupt[48:54,14:20,:3]=128
        covered=image.copy(); covered[90:115,30:50,:3]=128
        duplicate=render(packet(),width=112,height=72,left=220,top=140,background=image)
        for candidate in (np.zeros_like(image),image[:,13:],image[:100],corrupt,covered,duplicate):
            with self.subTest(shape=candidate.shape), self.assertRaises(PanelError):
                PanelDecoder().decode(candidate)

    def test_corrupted_wire_checksum_and_nonzero_reserved_rejected(self):
        data=bytearray(encode(packet()))
        data[37]^=1
        with self.assertRaises(PanelError): unpack(bytes(data))

    def test_real_triangle_screenshot_extended_ticker_fails_closed_with_specific_reason(self):
        path=Path(__file__).parent/'fixtures/triangle_panel_extended_ticker.npz'
        data=bytearray(encode(packet()));data[51]=1
        with self.assertRaises(PanelError): unpack(bytes(data))
        if not path.is_file():
            self.skipTest("Local desktop capture is unavailable")
        with np.load(path) as fixture, self.assertRaisesRegex(PanelError, 'ticker length'):
            PanelDecoder().decode(fixture['image'])

    def test_real_ob_panel_occluded_by_candles_is_rejected(self):
        # Actual desktop capture: candles drawn above the optical table hide
        # frame/data cells. Keep rejecting this rather than relaxing decoding.
        path=Path(__file__).parent/'fixtures/ob_panel_candles_occluded.npz'
        if not path.is_file():
            self.skipTest("Local desktop capture is unavailable")
        with np.load(path) as fixture:
            image=fixture['image']
        with self.assertRaises(PanelError):
            PanelDecoder().decode(image)

    def test_real_ob_panel_execution_marks_rejected_and_foreground_readable(self):
        fixtures=Path(__file__).parent/'fixtures'
        if any(not (fixtures / name).is_file() for name in ("ob_panel_execution_marks_occluded.npz",
                                                            "ob_panel_foreground.npz")):
            self.skipTest("Local desktop captures are unavailable")
        with np.load(fixtures/'ob_panel_execution_marks_occluded.npz') as fixture:
            with self.assertRaises(PanelError):
                PanelDecoder().decode(fixture['image'])
        with np.load(fixtures/'ob_panel_foreground.npz') as fixture:
            value=PanelDecoder().decode(fixture['image'])
        value.validate('ob-circles',{'CME_MINI:NQZ2026'},60,value.heartbeat+.1)
        self.assertEqual((value.profile,value.flags,value.interval),(2,3,60))

    def test_single_pixel_chart_crosshair_preserves_exact_packet(self):
        expected=packet(2,side='buy',bar_close=1000,emitted=1000)
        for row in range(40,148):
            image=render(expected);image[row,:,:3]=125
            with self.subTest(row=row):
                self.assertEqual(PanelDecoder().decode(image),expected)
        for column in range(8,176):
            image=render(expected);image[:,column,:3]=125
            with self.subTest(column=column):
                self.assertEqual(PanelDecoder().decode(image),expected)

    def test_real_ob_crosshair_capture_remains_fully_checksum_valid(self):
        path=Path(__file__).parent/'fixtures/ob_panel_crosshair.npz'
        if not path.is_file():
            self.skipTest("Local desktop capture is unavailable")
        with np.load(path) as fixture:
            value=PanelDecoder().decode(fixture['image'])
        value.validate('ob-circles',{'CME_MINI:NQZ2026'},60,value.heartbeat+.1)

    def test_sample_quorum_does_not_accept_covering_or_changed_payload(self):
        expected=packet()
        covered=render(expected);covered[81:86,20:120,:3]=125
        flipped=render(expected);flipped[46:52,14:20,:3]=245
        for image in (covered,flipped):
            with self.assertRaises(PanelError):
                PanelDecoder().decode(image)

    def test_clock_replay_wrong_symbol_profile_and_timeframe_are_never_valid(self):
        for changes in ({'flags':0},{'flags':1},{'heartbeat':990},{'heartbeat':1003},
                        {'ticker':'CME_MINI:ESZ2026'},{'profile':2},{'interval':60},
                        {'side':'buy','bar_close':1001,'emitted':1000},
                        {'side':None,'bar_close':1000},{'epoch':1001}):
            with self.subTest(changes=changes),self.assertRaises(PanelError):
                replace(packet(),**changes).validate('triangles',{'CME_MINI:NQZ2026'},1,1000.1)

    def test_observed_feed_clock_skew_is_allowed_but_not_old_or_far_future_events(self):
        current=packet(heartbeat=1001,bar_close=1001,emitted=1001,side='buy')
        current.validate('triangles',{'CME_MINI:NQZ2026'},1,999.55)
        self.assertTrue(current.event_fresh(999.55))
        current.validate('triangles',{'CME_MINI:NQZ2026'},1,998.69)
        self.assertTrue(current.event_fresh(998.69))
        self.assertFalse(current.event_fresh(998.4))
        self.assertFalse(current.event_fresh(1004.1))
        with self.assertRaises(PanelError):
            current.validate('triangles',{'CME_MINI:NQZ2026'},1,998.4)

    def test_panel_capture_preserves_edges_and_legacy_crop_unchanged(self):
        bounds=(100,200,900,800)
        cfg={'scan_bound_chart':True,'signal_mode':'live-panel'}
        self.assertEqual(signal_scan_region(cfg,bounds),dict(left=100,top=200,width=800,height=600))
        cfg['signal_mode']='markers'
        self.assertEqual(signal_scan_region(cfg,bounds),dict(left=108,top=204,width=702,height=570))


class RealtimePolicyTests(unittest.TestCase):
    def setUp(self):
        self.tracker=LiveSignalTracker()
        self.clock=0
        self.update(packet())

    def update(self,p):
        self.clock+=.02
        return self.tracker.update(p, p.heartbeat+.1, self.clock)

    def signal(self,close=1001,side='buy',**kw):
        return packet(heartbeat=close,bar_close=close,emitted=close,side=side,**kw)

    def test_new_event_two_captures_once_for_both_directions(self):
        for close,side in ((1001,'buy'),(1002,'sell')):
            p=self.signal(close,side)
            self.assertFalse(self.update(p))
            self.assertTrue(self.update(p))
            self.assertFalse(self.update(p))

    def test_startup_baselines_even_a_fresh_current_signal(self):
        tracker=LiveSignalTracker();p=self.signal()
        self.assertFalse(tracker.update(p,1001.1,0))
        self.assertFalse(tracker.update(p,1001.2,.1))

    def test_missing_panel_recovery_and_pine_reload_do_not_replay(self):
        p=self.signal();self.update(p)
        self.tracker.suspend('covered')
        self.assertFalse(self.update(p));self.assertFalse(self.update(p))
        newer=self.signal(1002,epoch=1002)
        self.assertFalse(self.update(newer));self.assertFalse(self.update(newer))
        self.assertFalse(self.update(self.signal(1003,epoch=1002)))
        self.assertTrue(self.update(self.signal(1003,epoch=1002)))

    def test_transient_panel_error_preserves_unconfirmed_fresh_event(self):
        event = self.signal()
        self.assertFalse(self.update(event))
        self.tracker.interrupt('one unreadable frame')
        self.assertFalse(self.update(event))
        self.assertTrue(self.update(event))
        self.tracker.interrupt('another unreadable frame')
        self.assertFalse(self.update(event))
        self.assertFalse(self.update(event))

    def test_conflicting_directions_before_confirmation_fail_closed(self):
        buy = self.signal()
        sell = replace(buy, side='sell')
        self.assertFalse(self.update(buy))
        self.tracker.interrupt('one unreadable frame')
        self.assertFalse(self.update(sell))
        self.assertEqual(self.tracker.discarded, 'same-bar conflicting event')
        self.assertFalse(self.update(sell))
        self.assertFalse(self.update(buy))

    def test_old_event_later_reappearing_and_same_bar_direction_change_are_consumed(self):
        p=self.signal();self.update(p);self.assertTrue(self.update(p))
        self.assertFalse(self.update(replace(p,side='sell')))
        self.assertFalse(self.update(p))
        old=self.signal(1000)
        self.assertFalse(self.update(old));self.assertFalse(self.update(old))

    def test_delayed_history_with_fresh_heartbeat_never_enters(self):
        stale=self.signal(995)
        stale=replace(stale,heartbeat=1001,emitted=1001)
        self.assertFalse(self.update(stale));self.assertFalse(self.update(stale))

    def test_capture_gap_rebaselines_pending_new_signal(self):
        p=self.signal();self.update(p);self.clock+=2
        self.assertFalse(self.update(p));self.assertFalse(self.update(p))


class ScannerIntegrationTests(unittest.TestCase):
    pixel=ticket_tests.TicketGuardTests.pixel
    click=ticket_tests.TicketGuardTests.click

    def setUp(self):
        ticket_tests.TicketGuardTests.setUp(self)
        self.cfg.update(scan_bound_chart=True,signal_mode='live-panel',indicator_profile='triangles',signal_shape='triangle')
        self.cfg['position_guard']['chart_description']='Chart for CME_MINI:NQZ2026, 1 second'
        self.scanner=self.bot.SignalScanner(self.cfg)
        self.capture=Mock()
        self.bounds=(0,0,360,220)

    def observe(self,p,last_trade=None):
        self.bot.time.now=p.heartbeat+.1
        self.capture.grab.return_value=render(p)
        self.scanner.capture(self.capture,self.bounds,last_trade,5)
        return self.scanner.selected

    def test_bound_chart_resize_restarts_confirmation_without_consuming_event(self):
        self.assertIsNone(self.observe(packet()))
        event = packet(heartbeat=1001, bar_close=1001, emitted=1001, side='sell')
        self.assertIsNone(self.observe(event))
        self.bounds = (120, 70, 480, 290)
        self.assertIsNone(self.observe(event))
        self.assertEqual(self.observe(event).side, 'sell')

    def test_unavailable_bound_chart_rebaselines_then_accepts_next_event(self):
        self.assertIsNone(self.observe(packet()))
        event = packet(heartbeat=1001, bar_close=1001, emitted=1001, side='sell')
        self.assertIsNone(self.observe(event))
        self.assertFalse(self.scanner.capture(self.capture, None, None, 5))
        self.assertIsNone(self.observe(event))
        self.assertEqual(self.scanner.panel_tracker.discarded, 'baseline')
        self.assertIsNone(self.observe(event))
        next_event = packet(heartbeat=1002, bar_close=1002, emitted=1002, side='buy')
        self.assertIsNone(self.observe(next_event))
        self.assertEqual(self.observe(next_event).side, 'buy')

    def test_final_verification_retries_a_bad_frame_but_not_a_changed_event(self):
        self.assertIsNone(self.observe(packet()))
        event = packet(heartbeat=1001, bar_close=1001, emitted=1001, side='buy')
        self.assertIsNone(self.observe(event))
        self.assertEqual(self.observe(event).side, 'buy')
        self.capture.grab.side_effect = [np.zeros((220, 360, 4), dtype=np.uint8), render(event)]
        self.assertTrue(self.scanner.verify_selected(self.capture))
        self.capture.grab.side_effect = [render(replace(event, side='sell')), render(event)]
        self.assertFalse(self.scanner.verify_selected(self.capture))

    def test_panning_backgrounds_no_restart_then_new_event_selects(self):
        self.assertIsNone(self.observe(packet()))
        p=packet(heartbeat=1001,bar_close=1001,emitted=1001,side='buy')
        self.assertIsNone(self.observe(p))
        self.assertEqual(self.observe(p).side,'buy')
        self.assertTrue(self.scanner.verify_selected(self.capture))
        self.capture.grab.return_value=render(replace(p,side='sell'))
        self.assertFalse(self.scanner.verify_selected(self.capture))
        self.assertIsNone(self.observe(p))

    def test_missing_panel_never_falls_back_to_visible_shapes(self):
        from test_signal_tracker import frame
        self.capture.grab.return_value=frame(('buy',80,80))
        for _ in range(3):
            self.scanner.capture(self.capture,self.bounds,None,5)
            self.assertIsNone(self.scanner.selected)
        self.assertIn('WAIT PANEL',self.scanner.panel_status)

    def test_cooldown_event_is_consumed_without_later_entry(self):
        self.observe(packet())
        p=packet(heartbeat=1001,bar_close=1001,emitted=1001,side='buy')
        self.observe(p,1000);self.assertIsNone(self.observe(p,1000))
        self.assertTrue(any('cooldown' in text for text in self.scanner.messages))
        self.assertIsNone(self.observe(replace(p,heartbeat=1002),990))

    def test_liquidity_hunter_pine_uses_original_confirmed_signal_and_shared_transport(self):
        root = Path(__file__).resolve().parents[1]
        template = (root / "pine_templates/live_signal_panel.pine").read_text(encoding="utf-8")
        source = (root / "outputs/liquidity-hunter-replay/liquidity_hunter_1_5_15_no_delay.pine")
        marker = "// BEGIN ROI LIVE PANEL V1"
        status_marker = "// BEGIN LH STATUS ROW"
        signal_source, status = source.read_text(encoding="utf-8").split("\n" + status_marker, 1)
        original, transport = signal_source.split(marker, 1)
        original = original.replace(", behind_chart=false", "", 1)
        self.assertEqual(
            hashlib.sha256(original[:-1].encode()).hexdigest(),
            "ee23194b763a136d3205bab3d41e2721d5cdfa5402b957b9a505c6efd55f7ed7",
        )
        expected = (
            template.replace("ROI_FRESH_BUY", "(newSide == 1)")
            .replace("ROI_FRESH_SELL", "(newSide == -1)")
            .replace("ROI_PROFILE", "3")
            .replace("input.float(0.6,", "input.float(0.9,", 1)
            .replace('input.float(0.9, "Link cell height', 'input.float(1.3, "Link cell height', 1)
            .replace("table.new(position.middle_left, 28, 18", "table.new(position.top_right, 28, 18", 1)
        )
        self.assertEqual(marker + transport, expected)
        self.assertIn("table.new(position.bottom_center, 4, 1)", status)
        self.assertIn("if lhShowStatus", status)
        self.assertIn("table.clear(lhStatus, 0, 0, 3, 0)", status)

    def test_ib3c_v14_compact_status_preserves_rules_and_exact_optical_transport(self):
        root = Path(__file__).resolve().parents[1]
        name = "Instant Breakout RSI & VWAP - 1s - Three Consecutive v1.4"
        source = (root / "אינדיקטוריםTRADING VIEW" / "פעיל בצורה תקינה וטובה אסטרטגיה מרוויחה"
                  / "אסטרטגיות פעילות בTRADING VIEW" / name / f"{name}.pine")
        original, display = source.read_text(encoding="utf-8").split("bool roiShow =", 1)
        template = (root / "pine_templates/live_signal_panel.pine").read_text(encoding="utf-8")
        self.assertEqual(
            hashlib.sha256(original.encode()).hexdigest(),
            "b6ccc6c7b43d3f7743af3b299c1a3d9e1c0059b631a9f0d6f10b33e920af1a37",
        )
        # The optical inputs precede the human-readable section to keep their input IDs.
        inputs, display = ("bool roiShow =" + display).split("string status_mode =", 1)
        status, transport = display.split("// BEGIN ROI LIVE PANEL V1", 1)
        header, payload = transport.split("const string roiAlphabet", 1)
        actual = "// BEGIN ROI LIVE PANEL V1" + header + inputs + "const string roiAlphabet" + payload
        expected = (template.replace("ROI_FRESH_BUY", "fresh_buy").replace("ROI_FRESH_SELL", "fresh_sell")
                    .replace("ROI_PROFILE", "1").replace("position.middle_left", "position.bottom_left"))
        self.assertEqual(actual, expected)
        self.assertIn('input.string("Compact", "Status panel size"', status)
        self.assertIn("table.new(position.bottom_center", status)
        self.assertNotIn("roiLink", status)

    def test_ob_v5_preserves_rules_and_exact_optical_transport(self):
        root = Path(__file__).resolve().parents[1]
        source = next(root.rglob("OB_5M_Entry_1M_Circles_v5.pine"))
        template = (root / "pine_templates/live_signal_panel.pine").read_text(encoding="utf-8")
        marker = "// BEGIN ROI LIVE PANEL V1"
        original, transport = source.read_text(encoding="utf-8").split(marker, 1)
        self.assertIn(", behind_chart = false", original.splitlines()[1])
        original = original.replace(", behind_chart = false", "", 1)
        self.assertEqual(
            hashlib.sha256(original[:-1].encode()).hexdigest(),
            "b06608d6749653f9fd1f74abb0fdc0e0867e87d5d85df7443fb3a99c82996ca5",
        )
        expected = (template.replace("ROI_FRESH_BUY", "longSignal").replace("ROI_FRESH_SELL", "shortSignal")
                    .replace("ROI_PROFILE", "2"))
        self.assertEqual(marker + transport, expected)


class LiveDualTests(unittest.TestCase):
    pixel=ticket_tests.TicketGuardTests.pixel
    click=ticket_tests.TicketGuardTests.click

    def setUp(self):
        from test_dual_chart_scanning import DualChartTests
        DualChartTests.setUp(self)

    def prepare(self,triangle_side,ob_side):
        idle = [render(packet(profile)) for profile in (1, 2)]
        events = [render(packet(profile, side=side, bar_close=1000, emitted=1000)) if side else idle[profile - 1]
                  for profile, side in enumerate((triangle_side, ob_side), 1)]
        capture = self.bot.mss.MSS.return_value
        capture.__enter__ = Mock(return_value=capture)
        capture.__exit__ = Mock(return_value=False)
        capture.grab.side_effect = idle + events * 2
        self.bot.keyboard.is_pressed.side_effect = [False] * 3 + [True]
        self.bot.enter = Mock()
        self.journal.record.reset_mock()

    def observe_both(self):
        with self.bot.indicator_profile('both'):
            self.bot.run(dry=True, signal_mode='live-panel')
        self.bot.enter.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()

    def recorded(self, event):
        return [(call.kwargs['source'], call.kwargs['side']) for call in self.journal.record.call_args_list
                if call.args[0] == event]

    def test_both_profiles_can_be_observed_independently_without_enabling_ob_entries(self):
        for triangle,ob,expected in [('buy',None,'triangles'),(None,'sell','ob-circles')]:
            with self.subTest(source=expected):
                self.prepare(triangle,ob)
                self.observe_both()
                self.assertEqual(self.recorded('test_signal'), [(expected, triangle or ob)])

    def test_conflicting_new_panel_signals_consumed_without_entry(self):
        self.prepare('buy','sell')
        self.observe_both()
        self.assertEqual(self.recorded('signal_detected'), [('triangles', 'buy'), ('ob-circles', 'sell')])
        self.assertFalse(self.recorded('test_signal'))

    def test_panel_mode_does_not_require_old_marker_colors_or_rectangle(self):
        import json
        for name in (self.bot.CFG_FILE,self.bot.OB_CFG_FILE):
            cfg=json.loads(Path(name).read_text())
            cfg.update(red_rgb=None,green_rgb=None,region=None)
            Path(name).write_text(json.dumps(cfg))
        self.prepare(None,'buy')
        self.observe_both()
        self.assertEqual(self.recorded('test_signal'), [('ob-circles', 'buy')])

    def test_cli_forwards_panel_mode_and_refuses_it_for_calibration(self):
        import contextlib,io
        self.bot.run=Mock()
        self.bot.main(['test','--indicator','both','--signal-mode','live-panel','--test-seconds','3'])
        self.bot.run.assert_called_once_with(dry=True,strategy_tag=None,signal_mode='live-panel',test_seconds=3.)
        with contextlib.redirect_stderr(io.StringIO()),self.assertRaises(SystemExit):
            self.bot.main(['calibrate','--signal-mode','live-panel'])


if __name__ == '__main__':
    unittest.main()
