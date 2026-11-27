import unittest
from unittest.mock import patch

from live_signal_panel import LiveSignalTracker, PanelDecoder, PanelError, VIDEO_PROFILES, checksum, panel_binding
from video_strategy_signal import ROUTES, read_frame, video_decoder
import test_live_signal_panel as optical_fixture


SESSION = 1_700_000_040
OFFSET = 960
SIGNAL = SESSION + OFFSET * 60


def wire(ticker, records=(), *, now=SIGNAL, flags=3):
    data = bytearray(52)
    data[:6] = b"RYS1" + bytes((flags, 60))
    data[6:10] = now.to_bytes(4, "big")
    data[10:14] = SESSION.to_bytes(4, "big")
    data[14] = len(ticker)
    data[15:15 + len(ticker)] = ticker.encode("ascii")
    for route, side, age, stop in records:
        start = 33 + ROUTES.index(route) * 5
        data[start:start + 2] = ((side << 14) | age).to_bytes(2, "big")
        data[start + 2:start + 5] = stop.to_bytes(3, "big")
    data[48:52] = checksum(data[:48])
    return bytes(data)


class VideoOpticalTests(unittest.TestCase):
    def test_three_independent_signals_share_pixels_on_both_contracts(self):
        for contract in ("NQZ2026", "MNQZ2026"):
            ticker = f"CME_MINI:{contract}"
            records = tuple((route, side, OFFSET, stop) for route, side, stop in (
                ("mamba", 1, 99_900), ("ict", 2, 100_105), ("sweep15", 1, 99_928)))
            with patch.object(optical_fixture, "encode", return_value=wire(ticker, records)):
                frame = optical_fixture.render(None, width=140, height=90)
            for route, direction, stop, rr in zip(ROUTES, ("buy", "sell", "buy"), (99900, 100105, 99928), (3, 2, 2)):
                with self.subTest(contract=contract, route=route):
                    packet = PanelDecoder(profile=VIDEO_PROFILES[route], unpack_wire=video_decoder(route)).decode(frame)
                    self.assertEqual((packet.side, packet.stop_ticks, packet.reward), (direction, stop, rr))
                    self.assertEqual(packet.bar_close, SIGNAL)
                    packet.validate(route, {ticker}, 60, SIGNAL + 1)

    def test_a_complete_idle_frame_is_distinct_from_replay(self):
        ticker = "CME_MINI:NQH2026"
        packets = read_frame(wire(ticker))
        self.assertEqual([(packet.side, packet.bar_close) for packet in packets], [(None, 0)] * 3)
        packets[0].validate("mamba", {ticker}, 60, SIGNAL)
        with self.assertRaises(PanelError):
            read_frame(wire(ticker, flags=0))[0].validate("mamba", {ticker}, 60, SIGNAL)

    def test_frame_rejects_corruption_and_wrong_event_geometry(self):
        ticker = "CME_MINI:MNQZ2026"
        damaged = bytearray(wire(ticker))
        damaged[41] ^= 1
        for frame in (damaged, wire(ticker, (("ict", 1, 929, 100000),)),
                      wire(ticker, (("sweep15", 3, OFFSET, 100000),)),
                      wire(ticker, (("mamba", 0, OFFSET, 100000),))):
            with self.subTest(frame=frame), self.assertRaises(PanelError):
                read_frame(frame)

    def test_wrong_contract_or_heartbeat_cannot_dispatch(self):
        ticker = "CME_MINI:NQZ2026"
        packet = read_frame(wire(ticker, (("mamba", 1, OFFSET, 99900),)))[0]
        for args in (("mamba", {"CME_MINI:MNQZ2026"}, 60, SIGNAL),
                     ("ict", {ticker}, 60, SIGNAL), ("mamba", {ticker}, 60, SIGNAL + 4)):
            with self.subTest(args=args), self.assertRaises(PanelError):
                packet.validate(*args)
        for stamp in (SIGNAL - 1, SIGNAL + 10):
            self.assertFalse(packet.event_fresh(stamp))

    def test_tracker_requires_two_reads_and_never_repeats_a_retained_event(self):
        ticker = "CME_MINI:MNQZ2026"
        baseline = read_frame(wire(ticker, now=SIGNAL - 1))[0]
        event = read_frame(wire(ticker, (("mamba", 1, OFFSET, 99900),)))[0]
        tracker = LiveSignalTracker()
        self.assertFalse(tracker.update(baseline, SIGNAL - 1, 1))
        self.assertFalse(tracker.update(event, SIGNAL, 1.1))
        self.assertTrue(tracker.update(event, SIGNAL, 1.2))
        self.assertFalse(tracker.update(event, SIGNAL, 1.3))

    def test_symbol_binding_only_accepts_the_dated_wire(self):
        cfg = {"indicator_profile": "ict", "position_guard": {
            "chart_descriptions": ["Chart for CME_MINI:NQ1!, 1 minute", "Chart for CME_MINI:NQZ2026, 1 minute"],
            "expected_execution_contract": "NQZ2026",
        }}
        self.assertEqual(panel_binding(cfg), ("ict", {"CME_MINI:NQZ2026"}, 60))
