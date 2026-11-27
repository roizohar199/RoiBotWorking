"""OB detection and profile isolation. All desktop input is replaced by fakes."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

import numpy as np

from signal_tracker import find_markers, MarkerTracker, choose_signal
import test_ticket_guard as ticket_tests


BUY, SELL = [0, 229, 255], [255, 152, 0]


def frame(*circles):
    image = np.zeros((180, 160, 4), dtype=np.uint8)
    yy, xx = np.ogrid[:180, :160]
    for side, x, y, radius in circles:
        disk = (xx - x) ** 2 + (yy - y) ** 2 <= radius ** 2
        image[disk, :3] = (BUY if side == "buy" else SELL)[::-1]
    return image


def detect(image, shape="circle"):
    return (find_markers(image, BUY, 25, 12, "buy", shape=shape)
            + find_markers(image, SELL, 25, 12, "sell", shape=shape))


class CircleDetectionTests(unittest.TestCase):
    def test_both_sides_sizes_and_subpixel_centres(self):
        for radius in (3, 4, 5, 6, 8, 10, 15, 19):
            for shift in (0, .5):
                with self.subTest(radius=radius, shift=shift):
                    markers = detect(frame(("buy", 35 + shift, 50 + shift, radius),
                                           ("sell", 110 + shift, 110 + shift, radius)))
                    self.assertEqual([(m.side, m.x, m.y) for m in markers],
                                     [("buy", 35 + shift, 50 + shift),
                                      ("sell", 110 + shift, 110 + shift)])

    def test_triangle_detector_still_rejects_ob_circles(self):
        self.assertEqual(detect(frame(("buy", 50, 60, 8), ("sell", 110, 100, 8)), "triangle"), [])

    def test_rejects_triangles_rectangles_diamonds_lines_and_hollow_circles(self):
        yy, xx = np.ogrid[:180, :160]
        disk = (xx - 70) ** 2 + (yy - 70) ** 2
        shapes = [((np.abs(xx - 70) <= (yy - 60) // 2) & (yy >= 60) & (yy <= 76)),
                  ((np.abs(xx - 70) <= (80 - yy) // 2) & (yy >= 64) & (yy <= 80)),
                  ((np.abs(xx - 70) <= 8) & (np.abs(yy - 70) <= 8)),
                  (np.abs(xx - 70) + np.abs(yy - 70) <= 8),
                  ((disk <= 8 ** 2) & (disk >= 6 ** 2)),
                  ((np.abs(xx - 70) <= 2) & (np.abs(yy - 70) <= 15))]
        for shape in shapes:
            for colour in (BUY, SELL):
                with self.subTest(colour=colour, pixels=int(shape.sum())):
                    image = frame()
                    image[shape, :3] = colour[::-1]
                    self.assertEqual(detect(image), [])

    def test_clipped_joined_and_oversized_circles_are_rejected(self):
        for circles in [(("buy", 0, 70, 8),), (("sell", 70, 1, 8),),
                        (("buy", 159, 70, 8),), (("sell", 70, 179, 8),),
                        (("buy", 50, 70, 8), ("buy", 61, 70, 8)),
                        (("buy", 70, 70, 22),)]:
            with self.subTest(circles=circles):
                self.assertEqual(detect(frame(*circles)), [])

    def test_single_vertical_grid_gap_is_bridged(self):
        image = frame(("buy", 50, 70, 8))
        image[:, 50] = 0
        self.assertEqual(len(detect(image)), 1)

    def test_historical_startup_then_one_new_confirmed_signal(self):
        tracker = MarkerTracker()
        old = ("buy", 50, 70, 8)
        for now in (0, .2, .4):
            self.assertEqual(tracker.update(detect(frame(old)), now), [])
        visible = detect(frame(old, ("sell", 130, 110, 8)))
        self.assertEqual(tracker.update(visible, .5), [])
        fresh = tracker.update(visible, .51)
        selected, _ = choose_signal(fresh, visible, 0, live_left=100)
        self.assertEqual(selected.side, "sell")
        self.assertEqual(tracker.update(visible, .52), [])

    def test_conflicting_circles_and_cooldown_do_not_queue(self):
        markers = detect(frame(("buy", 110, 50, 8), ("sell", 110, 100, 8)))
        self.assertIsNone(choose_signal(markers, markers, 0)[0])
        self.assertIsNone(choose_signal(markers[:1], markers[:1], 3)[0])

    def test_unsupported_shape_fails_closed(self):
        with self.assertRaises(ValueError):
            detect(frame(), "anything")


class ObProfileTests(unittest.TestCase):
    # Reuse only the fake desktop setup, not the base class's test cases.
    pixel = ticket_tests.TicketGuardTests.pixel
    click = ticket_tests.TicketGuardTests.click

    def setUp(self):
        ticket_tests.TicketGuardTests.setUp(self)
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.bot.CFG_FILE = str(Path(self.folder.name) / "triangles.json")
        self.bot.OB_CFG_FILE = str(Path(self.folder.name) / "ob.json")
        Path(self.bot.CFG_FILE).write_text(json.dumps(self.cfg), encoding="utf-8")
        self.original = Path(self.bot.CFG_FILE).read_bytes()

    def test_init_copies_bindings_but_clears_colours_and_never_overwrites(self):
        self.bot.main(["init-ob"])
        ob = Path(self.bot.OB_CFG_FILE)
        cfg = json.loads(ob.read_text())
        self.assertEqual(cfg["position_guard"], self.cfg["position_guard"])
        self.assertEqual(cfg["buy_btn"], self.cfg["buy_btn"])
        self.assertIsNone(cfg["red_rgb"])
        self.assertIsNone(cfg["green_rgb"])
        self.assertEqual(cfg["signal_shape"], "circle")
        before = ob.read_bytes()
        self.bot.main(["init-ob"])
        self.assertEqual(ob.read_bytes(), before)
        self.assertEqual(Path(self.bot.CFG_FILE).read_bytes(), self.original)
        self.bot.pyautogui.click.assert_not_called()

    def test_missing_profile_refuses_run_instead_of_using_triangles(self):
        self.bot.run = Mock()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.bot.main(["run", "--indicator", "ob-circles"])
        self.bot.run.assert_not_called()
        self.bot.mss.MSS.assert_not_called()

    def test_ob_colours_and_region_are_saved_only_in_ob_file(self):
        self.bot.init_ob_profile()
        self.bot.countdown = Mock(return_value=types.SimpleNamespace(x=60, y=60))
        self.bot.sample_signal_color = Mock(side_effect=[SELL, BUY])
        self.bot.main(["calibrate-colors", "--indicator", "ob-circles"])
        ob = json.loads(Path(self.bot.OB_CFG_FILE).read_text())
        self.assertEqual((ob["red_rgb"], ob["green_rgb"]), (SELL, BUY))
        self.assertTrue(all("CIRCLE" in call.args[0] for call in self.bot.countdown.call_args_list))
        self.bot.countdown.side_effect = [types.SimpleNamespace(x=50, y=100),
                                          types.SimpleNamespace(x=100, y=500)]
        self.bot.main(["calibrate-region", "--indicator", "ob-circles"])
        ob = json.loads(Path(self.bot.OB_CFG_FILE).read_text())
        self.assertEqual(ob["region"], dict(left=50, top=100, width=50, height=400))
        self.assertEqual(Path(self.bot.CFG_FILE).read_bytes(), self.original)
        self.bot.pyautogui.click.assert_not_called()

    def test_swapped_colours_do_not_overwrite_ob_calibration(self):
        self.bot.init_ob_profile()
        before = Path(self.bot.OB_CFG_FILE).read_bytes()
        self.bot.countdown = Mock(return_value=types.SimpleNamespace(x=60, y=60))
        self.bot.sample_signal_color = Mock(side_effect=[BUY, SELL])
        self.bot.main(["calibrate-colors", "--indicator", "ob-circles"])
        self.assertEqual(Path(self.bot.OB_CFG_FILE).read_bytes(), before)

    def test_existing_triangle_and_ob_screen_colours_are_accepted_and_detected(self):
        for sell, buy in (([242, 171, 71], [96, 195, 215]),
                          ([241, 157, 56], [104, 226, 251])):
            with self.subTest(sell=sell, buy=buy):
                self.bot.init_ob_profile()
                self.bot.countdown = Mock(return_value=types.SimpleNamespace(x=60, y=60))
                self.bot.sample_signal_color = Mock(side_effect=[sell, buy])
                self.bot.main(["calibrate-colors", "--indicator", "ob-circles"])
                saved = json.loads(Path(self.bot.OB_CFG_FILE).read_text())
                self.assertEqual((saved["red_rgb"], saved["green_rgb"]), (sell, buy))
                image = frame(("buy", 40, 60, 8), ("sell", 120, 110, 8))
                image[np.all(image[:, :, :3] == BUY[::-1], axis=2), :3] = buy[::-1]
                image[np.all(image[:, :, :3] == SELL[::-1], axis=2), :3] = sell[::-1]
                markers = (find_markers(image, buy, 25, 12, "buy", shape="circle")
                           + find_markers(image, sell, 25, 12, "sell", shape="circle"))
                self.assertEqual([(m.side, m.x) for m in markers], [("buy", 40), ("sell", 120)])
                self.assertEqual(Path(self.bot.CFG_FILE).read_bytes(), self.original)
                self.bot.pyautogui.click.assert_not_called()

    def test_ob_still_rejects_grey_wrong_hues_and_overlapping_colours(self):
        for sell, buy in (([156, 156, 156], BUY), (SELL, [255, 0, 255]),
                          ([0, 255, 0], BUY), (BUY, SELL),
                          ([230, 150, 40], [230, 150, 40])):
            with self.subTest(sell=sell, buy=buy), self.bot.indicator_profile("ob-circles"):
                cfg = dict(self.cfg, red_rgb=sell, green_rgb=buy)
                self.assertTrue(self.bot.signal_color_errors(cfg))

    def test_uncalibrated_profile_stops_before_desktop_and_points_to_ob_colours(self):
        self.bot.init_ob_profile()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.bot.main(["test", "--indicator", "ob-circles", "--test-seconds", "1"])
        self.assertIn("calibrate-colors --indicator ob-circles", output.getvalue())
        self.bot.mss.MSS.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()

    def test_cli_restores_profile_after_failure_and_keeps_default_triangle_mode(self):
        self.bot.init_ob_profile()
        self.bot.run = Mock(side_effect=RuntimeError("fixture"))
        with self.assertRaises(RuntimeError):
            self.bot.main(["test", "--indicator", "ob-circles"])
        self.assertEqual(self.bot.INDICATOR, "triangles")
        self.assertEqual(self.bot.load()["signal_shape"], "triangle")

    def prepare_frames(self, side):
        self.cfg.update(use_ticket=False, fill_sltp=False, red_rgb=SELL, green_rgb=BUY,
                        region=dict(left=10, top=10, width=160, height=180))
        self.bot.load = Mock(return_value=self.cfg)
        self.bot.keyboard.is_pressed.side_effect = [False] * 102 + [True]
        capture = self.bot.mss.MSS.return_value
        capture.__enter__ = Mock(return_value=capture)
        capture.__exit__ = Mock(return_value=False)
        capture.grab.side_effect = [frame()] * 100 + [frame((side, 130, 90, 8))] * 2

    def test_real_detector_routes_both_sides_through_existing_guard_once(self):
        for side in ("buy", "sell"):
            with self.subTest(side=side):
                self.prepare_frames(side)
                self.bot.enter = Mock(return_value=True)
                with self.bot.indicator_profile("ob-circles"):
                    self.bot.run()
                self.bot.enter.assert_called_once()
                self.assertEqual(self.bot.enter.call_args.args[1], side)
                self.assertIs(self.bot.enter.call_args.kwargs["guard"], self.guard)
                self.assertEqual(self.bot.RunJournal.call_args.args[0], "ob-circles-v2")

    def test_ob_test_never_enters_and_blocked_account_consumes_signal(self):
        self.prepare_frames("sell")
        self.bot.enter = Mock()
        with self.bot.indicator_profile("ob-circles"):
            self.bot.run(dry=True)
        self.bot.enter.assert_not_called()
        self.journal.record.assert_any_call("test_signal", side="sell")
        self.prepare_frames("buy")
        self.guard.observe.return_value = False
        self.guard.reason = "BLOCK: open position"
        with self.bot.indicator_profile("ob-circles"):
            self.bot.run()
        self.bot.enter.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()

    def test_diagnostics_are_separate_and_use_circle_metadata(self):
        cfg = dict(self.cfg, indicator_profile="ob-circles", signal_shape="circle")
        path = Path(self.actual_save_test_observation(frame(), cfg, [], None, [], 0,
                                                     folder=self.folder.name))
        self.assertEqual(path.parent.name, "ob-circles")
        metadata = json.loads(path.with_suffix(".json").read_text())
        self.assertIn("visible_circles", metadata)
        self.assertNotIn("visible_triangles", metadata)
