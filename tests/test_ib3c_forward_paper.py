import struct
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal

from ib3c_forward_paper import (BREAKOUT_MAGIC, FORWARD_MAGIC, forward_accepts, forward_execution_binding,
                                forward_paper_binding, forward_window, israel_time, observe_breakout, unpack_forward)
from live_signal_panel import ALPHABET, MAGIC, PanelError, checksum, panel_binding, unpack
from position_guard import AccountView


def utc_stamp(month, day, hour, minute=0):
    return int(datetime(2026, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def frame(stamp, *, magic=FORWARD_MAGIC, flags=7, side=1, ticker="CME_MINI:NQZ2026", breakout_ticks=0):
    raw = bytearray(52)
    raw[:4] = magic
    raw[4:8] = bytes((1, flags, 0, 1))
    raw[8] = len(ticker)
    raw[9:9 + len(ticker)] = bytes(ALPHABET.index(c) + 1 for c in ticker)
    struct.pack_into(">III", raw, 29, stamp, stamp if side else 0, stamp if side else 0)
    raw[41] = side
    struct.pack_into(">I", raw, 42, stamp - 5)
    if magic == BREAKOUT_MAGIC:
        raw[26:29] = breakout_ticks.to_bytes(3, "big")
    raw[46:50] = checksum(raw[:46])
    return raw


class Ib3cForwardPaperTest(unittest.TestCase):
    def test_breakout_frame_preserves_legacy_and_binds_frozen_level_to_signal(self):
        stamp = utc_stamp(11, 25, 16)
        legacy = unpack_forward(frame(stamp))
        self.assertIsNone(legacy.breakout_ticks)
        wire = frame(stamp, magic=BREAKOUT_MAGIC, ticker="CME_MINI:MNQZ2026", breakout_ticks=100001)
        packet = unpack_forward(wire)
        packet.validate("triangles", {"CME_MINI:MNQZ2026"}, 1, stamp)
        self.assertEqual((packet.side, packet.breakout_ticks), ("buy", 100001))
        self.assertNotEqual(packet.key, replace(packet, breakout_ticks=100002).key)
        wire[28] ^= 1
        with self.assertRaises(PanelError):
            unpack_forward(wire)
        with self.assertRaises(PanelError):
            unpack_forward(frame(stamp, magic=BREAKOUT_MAGIC))
        idle = unpack_forward(frame(stamp, magic=BREAKOUT_MAGIC, flags=3, side=0))
        self.assertIsNone(idle.breakout_ticks)

    def test_breakout_observation_uses_fresh_entry_side_quote(self):
        stamp = utc_stamp(11, 25, 16)
        long = unpack_forward(frame(stamp, magic=BREAKOUT_MAGIC, breakout_ticks=100000))
        short = unpack_forward(frame(stamp, magic=BREAKOUT_MAGIC, flags=3, side=2, breakout_ticks=100000))
        price = Decimal("25000.00")
        quarter = Decimal("0.25")
        paper = AccountView(100, broker="Paper Trading", foreground=True, page_ok=True,
                            entry_surface_clear=True, execution_contract="NQZ2026",
                            paper_quote=(price - quarter, price), paper_quote_at=100)
        tradovate = replace(paper, broker="Tradovate", paper_quote=None, paper_quote_at=None,
                            execution_quote=(price, price + quarter), execution_quote_at=100)
        self.assertEqual(observe_breakout(long, paper, 100.1, same_signal=True)["status"], "lost")
        self.assertEqual(observe_breakout(short, paper, 100.1, same_signal=True)["status"], "intact")
        self.assertEqual(observe_breakout(long, tradovate, 100.1, same_signal=True)["status"], "intact")
        self.assertEqual(observe_breakout(short, tradovate, 100.1, same_signal=True)["status"], "lost")
        self.assertEqual(observe_breakout(short, tradovate, 100.3, same_signal=True)["status"], "quote_unavailable")
        self.assertEqual(observe_breakout(short, tradovate, 100.1, same_signal=False)["status"],
                         "signal_changed_or_stale")
        wrong_chart = replace(paper, execution_contract="MNQZ2026")
        self.assertEqual(observe_breakout(long, wrong_chart, 100.1, same_signal=True)["status"], "quote_unavailable")

    def test_selected_tradovate_forward_requires_explicit_opt_in_and_pinned_identity(self):
        for instrument in ("NQ", "MNQ"):
            contract = f"{instrument}Z2026"
            binding = {"account_detection": "active", "account": "Operator selected",
                       "broker": "Tradovate", "pin_selected_account": True, "tradovate_market_ticket": True,
                       "expected_execution_contract": contract, "entry_requires_foreground": True,
                       "chart_name": "Chart #4", "chart_description": f"Chart for CME_MINI:{instrument}1!, 1 second"}
            cfg = {"position_guard": binding}
            args = (instrument, contract, binding["account"], binding["broker"])
            with self.assertRaises(ValueError):
                forward_execution_binding(cfg, *args)
            route = forward_execution_binding(cfg, *args, use_selected_account=True)
            self.assertTrue(route["tradovate_one_click"])
            self.assertFalse(route["tradovate_market_ticket"])
            self.assertEqual(route["expected_quote_preset"], "ROI MARKET40/30")
            self.assertEqual(panel_binding({"indicator_profile": "triangles", "position_guard": route}),
                             ("triangles", {f"CME_MINI:{contract}"}, 1))
            for changed in ({"account": "switched"}, {"tradovate_market_ticket": False}, {"pin_selected_account": False}):
                with self.assertRaises(ValueError):
                    forward_execution_binding({"position_guard": {**binding, **changed}},
                                              *args, use_selected_account=True)

    def test_profiles_are_isolated_and_flags_are_verified(self):
        stamp = utc_stamp(11, 25, 16)
        proposed = frame(stamp)
        packet = unpack_forward(proposed)
        packet.validate("triangles", {"CME_MINI:NQZ2026"}, 1, stamp)
        self.assertTrue(packet.extension_passes)
        self.assertNotEqual(packet.key, unpack_forward(frame(stamp, flags=3)).key)
        with self.assertRaises(PanelError):
            unpack(proposed)
        with self.assertRaises(PanelError):
            unpack_forward(frame(stamp, magic=MAGIC, flags=3))
        with self.assertRaises(PanelError):
            unpack_forward(frame(stamp, side=2))
        proposed[5] = 3
        with self.assertRaises(PanelError):
            unpack_forward(proposed)

    def test_control_and_candidate_are_scoped_to_same_local_hour_and_day(self):
        stamp = utc_stamp(11, 25, 16)
        day = date(2026, 11, 25)
        passing = unpack_forward(frame(stamp))
        ordinary = unpack_forward(frame(stamp, flags=3))
        self.assertTrue(forward_accepts(passing, "filtered", day, stamp + 1))
        self.assertTrue(forward_accepts(ordinary, "control", day, stamp + 1))
        self.assertFalse(forward_accepts(ordinary, "filtered", day, stamp + 1))
        self.assertFalse(forward_accepts(unpack_forward(frame(stamp, flags=3, side=2)), "control", day, stamp))
        self.assertFalse(forward_accepts(unpack_forward(frame(stamp, flags=0)), "control", day, stamp))
        self.assertFalse(forward_accepts(passing, "control", day, stamp - 1))
        self.assertFalse(forward_accepts(passing, "control", day, stamp + 4))
        self.assertFalse(forward_accepts(passing, "control", day, stamp + 3600))
        self.assertFalse(forward_accepts(passing, "control", date(2026, 11, 26), stamp + 1))
        self.assertEqual(israel_time(utc_stamp(7, 1, 15)).hour, 18)

    def test_exact_dated_paper_contract_and_native_preset_are_required(self):
        for root in ("NQ", "MNQ"):
            contract = f"{root}Z2026"
            dated = f"CME_MINI:{contract}"
            continuous = f"Chart for CME_MINI:{root}1!, 1 second"
            base = {"enabled": True, "paper_only": True, "account_detection": "configured",
                    "account_type": "paper", "broker": "Paper Trading", "account": "paper account",
                    "entry_requires_foreground": True, "expected_quote_preset": "ROI MARKET40/30",
                    "chart_description": continuous, "expected_execution_contract": contract}
            with self.subTest(root=root):
                bound = forward_paper_binding(base, root, contract, "paper account", "Paper Trading")
                self.assertEqual(base["chart_description"], continuous)
                board = panel_binding({"indicator_profile": "triangles", "position_guard": bound})
                self.assertEqual(board, ("triangles", {dated}, 1))
                stamp = utc_stamp(11, 25, 16)
                unpack_forward(frame(stamp, ticker=dated)).validate(*board, stamp)
                with self.assertRaises(PanelError):
                    unpack_forward(frame(stamp, ticker=f"CME_MINI:{root}1!")).validate(*board, stamp)
                for changes in ({"paper_only": False}, {"expected_execution_contract": f"{root}H2027"},
                                {"tradovate_market_ticket": True}, {"expected_quote_preset": "wrong"}):
                    with self.subTest(changes=changes), self.assertRaises(ValueError):
                        forward_paper_binding({**base, **changes}, root, contract, "paper account", "Paper Trading")
                with self.assertRaises(ValueError):
                    forward_paper_binding(base, root, contract, "paper account", "Tradovate")

    def test_all_day_accepts_both_directions_and_keeps_freshness_at_midnight(self):
        stamp = utc_stamp(11, 25, 22) - 1
        passing = unpack_forward(frame(stamp))
        ordinary = unpack_forward(frame(stamp, flags=3))
        short = unpack_forward(frame(stamp, flags=3, side=2))
        self.assertTrue(forward_accepts(passing, "control", None, stamp + 1))
        self.assertTrue(forward_accepts(ordinary, "control", None, stamp + 1))
        self.assertTrue(forward_accepts(short, "control", None, stamp + 1))
        self.assertFalse(forward_accepts(passing, "filtered", None, stamp + 1))
        self.assertFalse(forward_accepts(passing, "control", None, stamp + 4))
        self.assertFalse(forward_accepts(short, "control", None, stamp + 4))
        self.assertFalse(forward_accepts(passing, "control", date(2026, 11, 25), stamp + 1))

    def test_mnq_window_uses_local_dst_and_closes_even_for_a_fresh_signal(self):
        start = utc_stamp(7, 1, 15)
        day, begin, end = forward_window(start - 1)
        self.assertEqual((day, begin, end), (date(2026, 7, 1), start, start + 3600))
        packet = unpack_forward(frame(int(end) - 1, ticker="CME_MINI:MNQU2026"))
        self.assertTrue(forward_accepts(packet, "filtered", day, end - .01))
        self.assertFalse(forward_accepts(packet, "control", day, end))


if __name__ == "__main__":
    unittest.main()
