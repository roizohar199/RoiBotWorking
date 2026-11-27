"""BRR's dated stop plan and frame lifecycle, without desktop input."""

from dataclasses import replace
from decimal import Decimal
import struct
import unittest

import numpy as np

from brr_signal import BRR_MAGIC, BRR_PROFILE, BRR_PROFILE_ID, unpack_brr
from live_signal_panel import COLS, OB_PROFILE, ROWS, LiveSignalTracker, PanelDecoder, PanelError, checksum, panel_binding
from test_live_signal_panel import packet, render


def brr_wire(*, micro=False, side=1, status=1, flags=3, heartbeat=1202, ready=1200, expires=1380,
             last_canceled=0):
    trigger, stop, target = (
        (100000, 99960, 100080) if side == 1 else (100000, 100040, 99920) if side == 2 else (0, 0, 0)
    )
    payload = struct.pack(
        ">4sBBBB9IH", BRR_MAGIC, flags, (2 if micro else 1) * 16 + 4, 26, status * 4 + side,
        heartbeat, 1190, ready, ready + 1 if ready else 0, expires,
        trigger, stop, target, last_canceled, 60,
    )
    return payload + checksum(payload) + b"\0\0"


def draw_brr(wire, background, left, *, top=40):
    cells = np.full((ROWS + 2, COLS + 2, 3), [230, 0, 230], dtype=np.uint8)
    bits = np.unpackbits(np.frombuffer(wire, dtype=np.uint8)).reshape(ROWS, COLS)
    cells[1:-1, 1:-1] = np.where(bits[..., None], 245, 12)
    pixels = cells.repeat(6, axis=0).repeat(6, axis=1)
    img = background.copy()
    img[top:top + len(pixels), left:left + pixels.shape[1], :3] = pixels
    return img


class BrrSignalTests(unittest.TestCase):
    def test_exact_dated_contract_and_structural_prices_in_both_directions(self):
        for micro, side in ((False, 1), (False, 2), (True, 1), (True, 2)):
            with self.subTest(micro=micro, side=side):
                contract = "MNQZ2026" if micro else "NQZ2026"
                ticker = f"CME_MINI:{contract}"
                cfg = {"indicator_profile": BRR_PROFILE, "position_guard": {
                    "chart_descriptions": [f"Chart for {ticker}, 1 minute", "Chart for CME_MINI:NQ1!, 1 minute"],
                    "expected_execution_contract": contract,
                }}
                profile, tickers, interval = panel_binding(cfg)
                self.assertEqual(tickers, {ticker})
                stop_plan = unpack_brr(brr_wire(micro=micro, side=side))
                stop_plan.validate(profile, tickers, interval, 1202.1)
                self.assertEqual(stop_plan.entry_price, Decimal("25000"))
                self.assertEqual(stop_plan.stop_price, Decimal("24990" if side == 1 else "25010"))
                self.assertEqual(stop_plan.target_price, Decimal("25020" if side == 1 else "24980"))
                self.assertEqual(stop_plan.expires_at, 1380)
                with self.assertRaises(PanelError):
                    stop_plan.validate(profile, {"CME_MINI:NQ1!", "CME_MINI:MNQ1!"}, interval, 1202.1)

    def test_ready_is_fresh_for_nine_seconds_and_heartbeat_must_be_fresh(self):
        stop_plan = unpack_brr(brr_wire(heartbeat=1208))
        stop_plan.validate(BRR_PROFILE, {stop_plan.ticker}, 60, 1208.8)
        self.assertFalse(stop_plan.event_fresh(1199.9))
        self.assertTrue(stop_plan.event_fresh(1209))
        self.assertFalse(stop_plan.event_fresh(1209.1))
        with self.assertRaisesRegex(PanelError, "heartbeat"):
            stop_plan.validate(BRR_PROFILE, {stop_plan.ticker}, 60, 1211.1)

    def test_cancellation_is_not_dispatchable_and_survives_the_next_plan(self):
        canceled = unpack_brr(brr_wire(status=2, last_canceled=1200, heartbeat=1261))
        canceled.validate(BRR_PROFILE, {canceled.ticker}, 60, 1261.1)
        self.assertIsNone(canceled.side)
        self.assertEqual(canceled.order_side, "buy")
        self.assertFalse(canceled.event_fresh(1261))
        self.assertEqual(canceled.last_canceled, canceled.bar_close)
        new_plan = unpack_brr(brr_wire(side=2, ready=1260, expires=1440, last_canceled=1200, heartbeat=1261))
        new_plan.validate(BRR_PROFILE, {new_plan.ticker}, 60, 1261.1)
        self.assertTrue(new_plan.event_fresh(1261))
        self.assertEqual(new_plan.last_canceled, canceled.bar_close)

    def test_baseline_quorum_and_changed_plan_for_same_bar(self):
        tracker = LiveSignalTracker()
        idle = unpack_brr(brr_wire(side=0, status=0, heartbeat=1198, ready=0, expires=0))
        stop_plan = unpack_brr(brr_wire())
        self.assertFalse(tracker.update(idle, 1198, 0.0))
        self.assertFalse(tracker.update(stop_plan, 1202, 0.1))
        changed_plan = replace(stop_plan, stop_ticks=stop_plan.stop_ticks - 1)
        self.assertFalse(tracker.update(changed_plan, 1202, 0.2))
        self.assertEqual(tracker.discarded, "same-bar conflicting event")
        self.assertFalse(tracker.update(stop_plan, 1202, 0.3))
        next_plan = replace(stop_plan, bar_close=1260, heartbeat=1261, emitted=1261)
        self.assertFalse(tracker.update(next_plan, 1261, 0.4))
        self.assertTrue(tracker.update(next_plan, 1261, 0.5))
        self.assertFalse(tracker.update(next_plan, 1261, 0.6))

    def test_replay_bad_bracket_and_checkpoint_fail_closed(self):
        for changes in ({"flags": 0}, {"stop_ticks": 100001}, {"expires_at": 1200}, {"last_canceled": 1200}):
            stop_plan = replace(unpack_brr(brr_wire()), **changes)
            with self.subTest(changes=changes), self.assertRaises(PanelError):
                stop_plan.validate(BRR_PROFILE, {stop_plan.ticker}, 60, 1202)
        corrupt = bytearray(brr_wire())
        corrupt[31] ^= 1
        with self.assertRaisesRegex(PanelError, "checksum"):
            unpack_brr(corrupt)

    def test_brr_and_lh_have_independent_decoders_in_one_chart(self):
        lh = packet(3)
        wire = brr_wire()
        image = draw_brr(wire, render(lh), left=180)
        self.assertEqual(PanelDecoder(profile=3).decode(image), lh)
        self.assertEqual(PanelDecoder(profile=BRR_PROFILE_ID, unpack_wire=unpack_brr).decode(image),
                         unpack_brr(wire))

    def test_ob_bottom_right_decodes_below_lh_and_brr(self):
        for micro in (False, True):
            wire = brr_wire(micro=micro)
            brr = unpack_brr(wire)
            lh = packet(3, ticker=brr.ticker, heartbeat=1202)
            for pane_height, pane_width in ((735, 665), (490, 482)):
                with self.subTest(ticker=brr.ticker, pane_height=pane_height, pane_width=pane_width):
                    pane = np.zeros((pane_height, pane_width, 4), dtype=np.uint8)
                    panel_left = pane_width - 178
                    ob_width = round(pane_width * 0.009 * (COLS + 2))
                    ob_height = round(pane_height * 0.009 * (ROWS + 2))
                    ob_left = pane_width - ob_width - 10
                    ob_bottom = pane_height - round(pane_height * 0.05) - 10
                    ob_top = ob_bottom - ob_height
                    pane[ob_top:ob_bottom, ob_left + 16:ob_left + 20, :3] = [30, 180, 230]
                    chart = render(lh, left=panel_left, top=10, background=pane)
                    chart = draw_brr(wire, chart, panel_left, top=(pane_height - 108) // 2)
                    decoder = PanelDecoder(profile=5)
                    tracker = LiveSignalTracker()
                    idle = packet(5, ticker=brr.ticker, heartbeat=1199)
                    baseline = render(idle, ob_width, ob_height, ob_left, ob_top, chart)
                    self.assertFalse(tracker.update(decoder.decode(baseline), 1199.1, 0.0))
                    ob = replace(idle, heartbeat=1202, bar_close=1200, emitted=1200, side="buy")
                    chart = render(ob, ob_width, ob_height, ob_left, ob_top, chart)
                    decoded = decoder.decode(chart)
                    decoded.validate(OB_PROFILE, {brr.ticker}, 60, 1202.1)
                    self.assertEqual(decoded, ob)
                    self.assertEqual(decoder.bounds, (ob_left, ob_top, pane_width - 10, ob_bottom))
                    self.assertFalse(tracker.update(decoded, 1202.1, 0.1))
                    self.assertTrue(tracker.update(decoder.decode(chart.copy()), 1202.2, 0.2))
                    self.assertEqual(PanelDecoder(profile=3).decode(chart), lh)
                    self.assertEqual(PanelDecoder(profile=BRR_PROFILE_ID, unpack_wire=unpack_brr).decode(chart), brr)


if __name__ == "__main__":
    unittest.main()
