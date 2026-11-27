"""Pixel transport for all minute routes and the separate IB3C frame."""

import struct
import unittest
from unittest.mock import patch
from decimal import Decimal
from types import SimpleNamespace

import numpy as np

from analysis.q24l_kquant.q24l_forward_source import checksum, decode_frame, scalping_source
from brr_signal import BRR_PROFILE, unpack_brr
from live_signal_panel import OB_PROFILE, PROFILES, VIDEO_PROFILES, PanelDecoder, PanelError
from live_signal_panel import checksum as panel_checksum
from london_observer import LondonObserver, unpack_london
from minute_signal_cube import COLUMNS, GRAY_LEVELS, ROWS, SLOTS, CubeAbsent, MinuteRouteDecoder, locate_cube, q24l_words
from test_brr_signal import brr_wire
from test_live_signal_panel import encode, packet, render
from test_video_strategy_signal import OFFSET, ROUTES, wire
from video_strategy_signal import video_decoder


def london_wire(closed=1200, direction=1, ticker=b"NQZ2026\0"):
    payload = struct.pack(">4sBBH8sIIIIiHBB6x", b"LOR1", 9, 3, 60, ticker, closed or 1199,
                          closed, closed, 1190, 106000 if direction else 0, 83 if direction else 0,
                          direction, int(bool(direction)))
    return payload + panel_checksum(payload) + b"\0\0"


def draw_cube(sources, background=None, left=13, top=120, size=5):
    image = (np.full((400, 409, 4), (41, 70, 121, 255), dtype=np.uint8)
             if background is None else background.copy())
    colors = np.zeros((ROWS, COLUMNS, 3), dtype=np.uint8)
    used = np.zeros((ROWS, COLUMNS), dtype=np.bool_)
    used[[0, -1], :] = used[:, [0, -1]] = True
    colors[used] = (230, 0, 230)
    used[1:3, 17:19] = True
    colors[1:3, 17:19] = np.array([[90, 165], [165, 90]])[:, :, None]
    for route, payload in sources.items():
        x, y = SLOTS[route]
        pairs = (np.frombuffer(payload, dtype=np.uint8)[:, None] >> np.array([6, 4, 2, 0]) & 3).reshape(13, 16)
        colors[y:y+13, x:x+16] = np.array(GRAY_LEVELS)[pairs, None]
        used[y:y+13, x:x+16] = True
    window = image[top:top + size*ROWS, left:left + size*COLUMNS, :3]
    present = used.repeat(size, axis=0).repeat(size, axis=1)
    projected = colors.repeat(size, axis=0).repeat(size, axis=1)
    window[present] = projected[present]
    return image


class MinuteCubeTests(unittest.TestCase):
    @staticmethod
    def decoder(route, *, strict=False):
        options = ({"unpack_wire": unpack_brr} if route == BRR_PROFILE else
                   {"unpack_wire": video_decoder(route)} if route in VIDEO_PROFILES else {})
        return MinuteRouteDecoder(route, PanelDecoder(profile=PROFILES[route], **options), require_cube=strict)

    def test_one_frame_preserves_all_seven_routes_and_does_not_capture_ib3c(self):
        for symbol, code, schema in (("NQZ2026", 1, 2401), ("MNQZ2026", 8299, 2402)):
            with self.subTest(symbol=symbol):
                ticker = f"CME_MINI:{symbol}"
                q_profile = scalping_source(symbol)
                heartbeat = 1202
                q = (schema, 1190, heartbeat, 1200, 2, 1260, 100000, 20, 99980, 410, 80, 2400)
                q = (*q, checksum(q))
                native = struct.pack(">13I", (code << 16) + schema, *q[1:])
                three = tuple((name, side, OFFSET, 100000 + side) for name, side in zip(ROUTES, (1, 2, 1)))
                lh, ob = packet(3, ticker=ticker, side="buy"), packet(5, ticker=ticker, side="sell")
                data = {"lh-1-5-15": encode(lh), OB_PROFILE: encode(ob), BRR_PROFILE: brr_wire(micro=code != 1),
                        "q24l": native, "mamba": wire(ticker, three)}
                if code == 1:
                    data["london"] = london_wire()
                second = packet(side="buy")
                img = draw_cube(data, render(second, left=230, top=4, background=np.zeros((400, 409, 4), dtype=np.uint8)))
                self.assertEqual(locate_cube(img), (13, 120, 193, 335))
                self.assertEqual(self.decoder("lh-1-5-15").decode(img), lh)
                self.assertEqual(self.decoder(OB_PROFILE).decode(img), ob)
                self.assertEqual(self.decoder(BRR_PROFILE).decode(img), unpack_brr(data[BRR_PROFILE]))
                self.assertEqual(q24l_words(img, q_profile.ticker), q)
                self.assertEqual(decode_frame(q24l_words(img, q_profile.ticker), now=heartbeat,
                                              profile=q_profile).intent.side, "SHORT")
                for route, side in zip(ROUTES, ("buy", "sell", "buy")):
                    self.assertEqual(self.decoder(route).decode(img).side, side)
                self.assertEqual(PanelDecoder(profile=1).decode(img), second)
                with self.assertRaisesRegex(PanelError, "contract differs"):
                    q24l_words(img, "CME_MINI:MNQH2027")

    def test_london_observer_logs_a_fresh_confirmed_event_once(self):
        observer = LondonObserver("NQZ2026")
        view = SimpleNamespace(paper_quote=(Decimal("26500"), Decimal("26501.25")), paper_quote_at=1.45,
                               execution_contract="NQZ2026")
        idle = draw_cube({"london": london_wire(0, 0)})
        event = draw_cube({"london": london_wire()})
        self.assertIsNone(observer.observe(idle, view, 1199.8, 1))
        self.assertIsNone(observer.observe(event, view, 1200.1, 1.25))
        logged = observer.observe(event, view, 1200.4, 1.55)
        self.assertTrue(logged["controlled_extension"] and logged["quote_inside_band"])
        self.assertEqual((logged["reference_price"], logged["stop_ticks"], logged["target_ticks"]),
                         ("26500.00", 83, 125))
        self.assertIsNone(observer.observe(event, view, 1200.8, 1.85))

    def test_london_rejects_mismatched_ticker_or_corrupted_packet(self):
        with self.assertRaisesRegex(PanelError, "binding"):
            unpack_london(london_wire()).validate("london", {"CME_MINI:NQH2027"}, 60, 1200)
        corrupt = bytearray(london_wire())
        corrupt[33] ^= 1
        with self.assertRaisesRegex(PanelError, "checksum"):
            unpack_london(corrupt)

    def test_only_legacy_mode_accepts_a_separate_panel(self):
        lh = packet(3)
        image = render(lh)
        self.assertEqual(self.decoder("lh-1-5-15").decode(image), lh)
        with self.assertRaises(CubeAbsent):
            self.decoder("lh-1-5-15", strict=True).decode(image)

    def test_missing_or_corrupted_slot_cannot_fall_back_to_a_visible_legacy_packet(self):
        lh = packet(3)
        previous = render(lh, width=160, height=90, left=232, top=15,
                          background=np.full((400, 409, 4), 30, dtype=np.uint8))
        bad = bytearray(encode(lh))
        bad[32] ^= 0x01
        for data in ({}, {"lh-1-5-15": bytes(bad)}, {"lh-1-5-15": encode(packet(5))}):
            with self.subTest(data=data), self.assertRaises(PanelError):
                self.decoder("lh-1-5-15").decode(draw_cube(data, previous))

    def test_research_routes_can_read_a_dedicated_panel_beside_the_composite(self):
        ticker = "CME_MINI:NQZ2026"
        records = tuple((route, side, OFFSET, 100000 + side) for route, side in zip(ROUTES, (1, 2, 1)))
        data = wire(ticker, records)
        with patch("test_live_signal_panel.encode", return_value=data):
            standalone = render(None, width=140, height=90, left=232, top=15,
                                background=np.full((400, 409, 4), 30, dtype=np.uint8))
        combined = draw_cube({"lh-1-5-15": encode(packet(3))}, standalone)
        for route, side in zip(ROUTES, ("buy", "sell", "buy")):
            with self.subTest(route=route):
                decoder = self.decoder(route, strict=True)
                self.assertEqual(decoder.decode(combined).side, side)
                self.assertEqual(decoder.decode(standalone).side, side)
                bad = bytearray(data)
                bad[40] ^= 1
                with self.assertRaises(PanelError):
                    decoder.decode(draw_cube({"mamba": bad}, standalone))
