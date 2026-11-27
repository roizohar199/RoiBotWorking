"""Exercise both IB3C table formats in one synthetic, chart-bound capture."""

from dataclasses import replace
from pathlib import Path
import unittest

import numpy as np

from ib3c_forward_paper import BREAKOUT_MAGIC, FORWARD_MAGIC, unpack_forward
from live_signal_panel import COLS, ROWS, PanelDecoder, PanelError, checksum, panel_binding
from position_guard import signal_scan_region
from test_live_signal_panel import encode, packet, render


def draw_forward(image, value, *, left, top, cell_width, cell_height, breakout_ticks=None):
    wire = bytearray(encode(value))
    wire[:4] = FORWARD_MAGIC if breakout_ticks is None else BREAKOUT_MAGIC
    if breakout_ticks is not None:
        wire[26:29] = breakout_ticks.to_bytes(3, "big")
    wire[5] = 7
    wire[46:50] = checksum(wire[:46])
    bits = np.unpackbits(np.frombuffer(wire, dtype=np.uint8)).reshape(ROWS, COLS)
    colors = np.full((ROWS + 2, COLS + 2, 3), (230, 0, 230), dtype=np.uint8)
    colors[1:-1, 1:-1] = np.where(bits[:, :, np.newaxis], 245, 12)
    raster = colors.repeat(cell_height, axis=0).repeat(cell_width, axis=1)
    height, width, _ = raster.shape
    image[top:top + height, left:left + width, :3] = raster


class Ib3cForwardPineTest(unittest.TestCase):
    def test_research_panel_is_a_separate_dated_opt_in(self):
        root = Path(__file__).resolve().parents[1]
        pine = (root / "outputs/annual-backtest/native/ib3c/ib3c_forward_paper.pine").read_text(encoding="utf8")
        self.assertIn('indicator("IB3C v1.4 Paper Forward"', pine)
        self.assertIn('input.bool(false, "Show IB3C Paper forward signal panel"', pine)
        self.assertIn("table.new(position.middle_right, 28, 18", pine)
        self.assertIn('maxval=1.5, step=0.1, group="Bot realtime link"', pine)
        self.assertIn("ticker.standard(syminfo.tickerid)", pine)
        self.assertIn('str.match(roiTicker, "^CME_MINI:M?NQ[HMUZ]20[0-9]{2}$")', pine)
        self.assertIn("if barstate.islast and roiShow and roiDatedContract", pine)
        self.assertIn("const int MAX_BUY_EXTENSION_TICKS = 4", pine)
        self.assertIn("roiPut(roiBytes, 26, roiBreakoutTicks, 3)", pine)
        self.assertIn("roiBreakoutTicks := int(math.round(last_signal_level / syminfo.mintick))", pine)
        for visual in ("show_levels", "show_vwap", "show_signals", "show_status"):
            self.assertIn(f"bool {visual} = input.bool(false,", pine)

    def test_dated_nq_and_mnq_forward_pixels_coexist_with_standard_ib3c(self):
        for instrument, other in (("NQ", "MNQ"), ("MNQ", "NQ")):
            with self.subTest(instrument=instrument):
                ticker = f"CME_MINI:{instrument}Z2026"
                config = {
                    "scan_bound_chart": True,
                    "signal_mode": "live-panel",
                    "indicator_profile": "triangles",
                    "position_guard": {"chart_description": f"Chart for {ticker}, 1 second"},
                }
                region = signal_scan_region(config, (30, 40, 1030, 640))
                self.assertEqual(region, {"left": 30, "top": 40, "width": 1000, "height": 600})
                width, height = region["width"], region["height"]
                canvas = np.zeros((height, width, 4), dtype=np.uint8)
                ordinary = packet(ticker=ticker, side="sell", bar_close=1000, emitted=1000)
                proposed = replace(ordinary, side="buy")
                ordinary_width, ordinary_height = (COLS + 2) * 20, (ROWS + 2) * 8
                canvas = render(ordinary, width=ordinary_width, height=ordinary_height,
                                left=0, top=height - ordinary_height, background=canvas)
                research_width, research_height = (COLS + 2) * 15, (ROWS + 2) * 8
                breakout_ticks = 100000 if instrument == "MNQ" else None
                draw_forward(canvas, proposed, left=width - research_width,
                             top=(height - research_height) // 2, cell_width=15, cell_height=8,
                             breakout_ticks=breakout_ticks)

                standard_decoder = PanelDecoder(profile=1)
                self.assertEqual(standard_decoder.decode(canvas), ordinary)
                research_decoder = PanelDecoder(profile=1, unpack_wire=unpack_forward)
                decoded = research_decoder.decode(canvas)
                decoded.validate(*panel_binding(config), 1000.1)
                self.assertEqual((decoded.ticker, decoded.side, decoded.extension_passes), (ticker, "buy", True))
                self.assertEqual(decoded.breakout_ticks, breakout_ticks)
                self.assertTrue(decoded.event_fresh(1003))
                self.assertFalse(decoded.event_fresh(1003.1))
                with self.assertRaises(PanelError):
                    decoded.validate("triangles", {f"CME_MINI:{other}Z2026"}, 1, 1000.1)


if __name__ == "__main__":
    unittest.main()
