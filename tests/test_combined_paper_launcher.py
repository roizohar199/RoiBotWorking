from contextlib import nullcontext
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import bot_launcher
from combined_paper import (
    LH_PROFILE, SCALPING_LAYOUT, SCALPING_PAGE, instagram_entry_source, lh_paper_source, load_active_ib3c,
    load_combined_paper, load_instagram_entry, load_mnq_paper, load_selected_scalping, video_scalping_source,
)
from live_signal_panel import INSTAGRAM_ENTRY_PROFILE, panel_binding


LIVE_PANEL_ARGS = ["--indicator", "triangles", "--signal-mode", "live-panel"]


class CombinedPaperLauncherTests(unittest.TestCase):
    def test_unified_entry_source_and_quote_bind_to_the_same_dated_contract(self):
        from position_guard import account_allowed, configuration_errors

        cfg = {"scan_bound_chart": True, "fill_bracket_ticks": {"take_profit": 40, "stop_loss": 30},
               "position_guard": {"window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE,
                                  "chart_name": "Chart #4",
                                  "chart_description": "Chart for CME_MINI:NQZ2026, 1 second"}}
        for root in ("NQ", "MNQ"):
            for broker, account in (("Paper Trading", "Operator Paper"), ("Tradovate", "PA-12345")):
                with self.subTest(root=root, broker=broker), patch(
                        "paper_chart_setup.selected_scalping_account", return_value=Mock(account=account, broker=broker)):
                    for mode in ("test", "run"):
                        self.assertEqual(bot_launcher.bot_args(f"selected-{root.lower()}-{mode}",
                                                              scalping_strategy=INSTAGRAM_ENTRY_PROFILE)[-2:],
                                         ["--scalping-strategy", INSTAGRAM_ENTRY_PROFILE])
                    route, profile = load_instagram_entry(cfg, root)
                    self.assertEqual(configuration_errors(route), [])
                    self.assertTrue(account_allowed(account, broker, route))
                    self.assertFalse(account_allowed("Switched", broker, route))
                    self.assertIsNone(route["fill_bracket_ticks"])
                    binding = route["position_guard"]
                    self.assertFalse(binding["tradovate_market_ticket"])
                    self.assertNotIn("expected_quote_preset", binding)
                    self.assertEqual(binding["chart_descriptions"], [f"Chart for CME_MINI:{profile.contract}, 1 second"])
                    source = instagram_entry_source(route)
                    signal_scope = source["position_guard"]
                    self.assertEqual(signal_scope["chart_name"], "Chart #1")
                    ticker = "CME_MINI:" + root + "Z2026"
                    hosts = [f"Chart for {ticker}, 1 minute", f"Chart for {ticker}, 5 minutes"]
                    self.assertEqual(signal_scope["chart_descriptions"], hosts)
                    self.assertEqual(panel_binding(source), (INSTAGRAM_ENTRY_PROFILE, {ticker}, 300))
                    for host in hosts:
                        host_only = dict(source, position_guard=dict(signal_scope, chart_description=host,
                                                                     chart_descriptions=[host]))
                        self.assertEqual(panel_binding(host_only), (INSTAGRAM_ENTRY_PROFILE, {ticker}, 300))

    def test_london_observation_preserves_the_seven_order_routes(self):
        for group in (bot_launcher.LONDON_OBSERVATION, bot_launcher.LONDON_TRADING):
            self.assertEqual(bot_launcher.SCALPING_STRATEGY_GROUPS[group], bot_launcher.SCALPING_STRATEGY_GROUPS["all-seven"])
            for command in ("run", "test"):
                self.assertEqual(bot_launcher.bot_args(f"selected-nq-{command}", scalping_strategy=group)[-2:],
                                 ["--scalping-strategy", group])
            with self.assertRaisesRegex(ValueError, "only for NQ"):
                bot_launcher.bot_args("selected-mnq-run", scalping_strategy=group)

    def test_main_buttons_route_both_contracts_to_selected_account(self):
        for symbol in ("NQ", "MNQ"):
            for command in ("run", "test"):
                args = bot_launcher.bot_args(f"selected-{symbol.lower()}-{command}", "markers")
                duration = ["--test-seconds", "30"] if command == "test" else []
                self.assertEqual(args, [command, *LIVE_PANEL_ARGS, *duration, "--with-lh-paper",
                                        "--selected-scalping", symbol])

    def test_selected_buttons_pass_each_single_strategy_for_both_contracts(self):
        for symbol in ("NQ", "MNQ"):
            for command in ("run", "test"):
                for strategy in (*bot_launcher.CORE_SCALPING_STRATEGIES, *bot_launcher.VIDEO_SCALPING_STRATEGIES):
                    with self.subTest(symbol=symbol, command=command, strategy=strategy):
                        args = bot_launcher.bot_args(f"selected-{symbol.lower()}-{command}",
                                                     scalping_strategy=strategy)
                        duration = ["--test-seconds", "30"] if command == "test" else []
                        self.assertEqual(args, [command, *LIVE_PANEL_ARGS, *duration, "--selected-scalping", symbol,
                                                "--scalping-strategy", strategy])
        with self.assertRaisesRegex(ValueError, "selected NQ or MNQ"):
            bot_launcher.bot_args("run", scalping_strategy="ob")

    def test_video_group_requires_an_explicit_selection(self):
        self.assertEqual(bot_launcher.SCALPING_STRATEGY_GROUPS["all"], ("q24l", "lh", "ob", "brr"))
        self.assertEqual(bot_launcher.SCALPING_STRATEGY_GROUPS["video"], ("mamba", "ict", "sweep15"))
        self.assertEqual(bot_launcher.SCALPING_STRATEGY_GROUPS["all-seven"],
                         ("q24l", "lh", "ob", "brr", "mamba", "ict", "sweep15"))
        self.assertEqual(next(iter(bot_launcher.SCALPING_MENU_LABELS)), "all")
        self.assertNotIn("ib3c", bot_launcher.SCALPING_MENU_LABELS)
        self.assertNotIn("all-eight", bot_launcher.SCALPING_MENU_LABELS)
        for symbol in ("NQ", "MNQ"):
            for command in ("run", "test"):
                for group, selected_group in (("video", "video"), ("all-seven", "all-seven"),
                                              ("all-eight", "all-seven")):
                    with self.subTest(symbol=symbol, command=command, group=group):
                        args = bot_launcher.bot_args(f"selected-{symbol.lower()}-{command}", scalping_strategy=group)
                        duration = ["--test-seconds", "30"] if command == "test" else []
                        lh = ["--with-lh-paper"] if selected_group == "all-seven" else []
                        self.assertEqual(args, [command, *LIVE_PANEL_ARGS, *duration, *lh,
                                                "--selected-scalping", symbol, "--scalping-strategy", selected_group])
        with self.assertRaisesRegex(ValueError, "selected NQ or MNQ"):
            bot_launcher.bot_args("combined-paper-run", scalping_strategy="video")

    def test_shared_video_live_host_preserves_dated_wire_on_both_contracts(self):
        for symbol in ("NQ", "MNQ"):
            contract = f"{symbol}Z2026"
            binding = {"window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE,
                       "broker": "Paper Trading", "paper_only": True, "account": "Exact Paper Fixture",
                       "expected_execution_contract": contract}
            cfg = {"position_guard": binding}
            dated = f"Chart for CME_MINI:{contract}, 1 minute"
            continuous = f"Chart for CME_MINI:{symbol}1!, 1 minute"
            for strategy in bot_launcher.VIDEO_SCALPING_STRATEGIES:
                with self.subTest(symbol=symbol, strategy=strategy):
                    standalone = video_scalping_source(cfg, strategy)
                    shared = video_scalping_source(cfg, strategy, q24l_enabled=True)
                    self.assertEqual(standalone["position_guard"]["chart_descriptions"], [dated])
                    self.assertEqual(shared["position_guard"]["chart_descriptions"],
                                     [continuous, dated] if symbol == "NQ" else [dated])
                    self.assertEqual(panel_binding(shared), (strategy, {f"CME_MINI:{contract}"}, 60))

    def test_combined_actions_select_live_panel_and_do_not_reset(self):
        self.assertEqual(
            bot_launcher.bot_args("combined-paper-run", "markers"),
            ["run", *LIVE_PANEL_ARGS, "--with-q24l-paper", "--with-lh-paper"],
        )
        self.assertEqual(
            bot_launcher.bot_args("combined-paper-test", "markers"),
            ["test", *LIVE_PANEL_ARGS, "--test-seconds", "30", "--with-q24l-paper", "--with-lh-paper"],
        )
        self.assertEqual(bot_launcher.bot_args("mnq-paper-run", "markers"),
                         ["run", *LIVE_PANEL_ARGS, "--paper-mnq", "--with-q24l-mnq-paper", "--with-lh-paper"])
        self.assertEqual(bot_launcher.bot_args("run", "markers"), [
            "run", "--indicator", "triangles", "--signal-mode", "markers",
        ])

    def test_lh_enabled_by_default_for_both_paper_order_and_observation_modes(self):
        for action, command, route in (
            ("combined-paper-run", "run", "--with-q24l-paper"),
            ("combined-paper-test", "test", "--with-q24l-paper"),
            ("mnq-paper-run", "run", "--paper-mnq"),
            ("mnq-paper-test", "test", "--paper-mnq"),
        ):
            with self.subTest(action=action):
                timeout = ["--test-seconds", "30"] if command == "test" else []
                expected = [command, *LIVE_PANEL_ARGS, *timeout, route]
                if route == "--paper-mnq":
                    expected.append("--with-q24l-mnq-paper")
                self.assertEqual(bot_launcher.bot_args(action, "markers"), [*expected, "--with-lh-paper"])
                self.assertEqual(bot_launcher.bot_args(action, "markers", with_lh_paper=True),
                                 [*expected, "--with-lh-paper"])
                self.assertEqual(bot_launcher.bot_args(action, "markers", with_lh_paper=False), expected)
        with self.assertRaisesRegex(ValueError, "TradingView Paper"):
            bot_launcher.bot_args("run", with_lh_paper=True)

    def test_lh_reads_the_requested_minute_pane_without_rebinding_execution(self):
        base = {
            "fill_bracket_ticks": {"take_profit": 40, "stop_loss": 30},
            "position_guard": {
                "window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE,
                "chart_name": "Chart #4", "chart_description": "Chart for CME_MINI:NQ1!, 1 second",
            },
        }
        with TemporaryDirectory() as folder:
            path = Path(folder) / "q24l_config.json"
            path.write_text(json.dumps({"page": SCALPING_PAGE, "layout": SCALPING_LAYOUT,
                                        "account": "Exact Paper Fixture", "contract": "NQZ2026",
                                        "paper_clock_offset": "+02:00"}), encoding="utf-8")
            for load, instrument in ((load_combined_paper, "NQ"), (load_mnq_paper, "MNQ")):
                with self.subTest(instrument=instrument):
                    cfg, profile = load(base, config_path=path)
                    source = lh_paper_source(cfg)
                    self.assertEqual(source["indicator_profile"], LH_PROFILE)
                    self.assertEqual(source["signal_mode"], "live-panel")
                    self.assertTrue(source["scan_bound_chart"])
                    binding = source["position_guard"]
                    self.assertEqual(binding["chart_name"], "Chart #1")
                    self.assertEqual(binding["chart_descriptions"], [
                        f"Chart for CME_MINI:{instrument}1!, 1 minute",
                        f"Chart for CME_MINI:{instrument}Z2026, 1 minute",
                    ])
                    self.assertEqual(binding["account"], profile.account)
                    self.assertEqual(cfg["position_guard"]["chart_name"], "Chart #4")
                    self.assertEqual(cfg["position_guard"]["expected_execution_contract"], profile.contract)
        with self.assertRaisesRegex(ValueError, "scalping Paper"):
            lh_paper_source(base)

    def test_active_account_uses_calibrated_contract_and_omits_saved_account(self):
        scope = {"window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE,
                 "chart_name": "Chart #4", "chart_description": "Chart for CME_MINI:NQ1!, 1 second",
                 "chart_descriptions": ["Chart for CME_MINI:NQZ2026, 1 second"],
                 "account_detection": "auto", "account": "saved", "broker": "Tradovate"}
        base = {"scan_bound_chart": True, "position_guard": scope}
        for instrument in ("NQ", "MNQ"):
            with self.subTest(instrument=instrument):
                active = load_active_ib3c(base, instrument)["position_guard"]
                self.assertEqual(active["account_detection"], "active")
                self.assertEqual(active["expected_execution_contract"], f"{instrument}Z2026")
                self.assertEqual(active["chart_descriptions"], [
                    f"Chart for CME_MINI:{instrument}Z2026, 1 second", f"Chart for CME_MINI:{instrument}1!, 1 second",
                ])
                self.assertTrue(active["entry_requires_foreground"])
                self.assertNotIn("account", active)
                self.assertNotIn("broker", active)
                action_prefix = f"active-{instrument.lower()}"
                self.assertEqual(bot_launcher.bot_args(f"{action_prefix}-run", "markers"),
                                 ["run", *LIVE_PANEL_ARGS, "--active-account", instrument])
                self.assertEqual(bot_launcher.bot_args(f"{action_prefix}-test"),
                                 ["test", *LIVE_PANEL_ARGS, "--test-seconds", "30", "--active-account", instrument])
        self.assertEqual(scope["account_detection"], "auto")
        with self.assertRaisesRegex(ValueError, "dated"):
            load_active_ib3c(dict(base, position_guard=dict(scope, chart_descriptions=[])), "MNQ")
        with self.assertRaisesRegex(ValueError, "calibrated"):
            load_active_ib3c(dict(base, position_guard=dict(scope, paper_only=True)), "NQ")

    def test_manual_scalping_selection_depends_on_contract_and_provider_not_account_category(self):
        from position_guard import account_allowed, configuration_errors

        cfg = {"scan_bound_chart": True, "fill_bracket_ticks": {"take_profit": 40, "stop_loss": 30},
               "position_guard": {
                   "window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE,
                   "chart_name": "Chart #4", "chart_description": "Chart for CME_MINI:NQ1!, 1 second",
                   "chart_descriptions": ["Chart for CME_MINI:NQZ2026, 1 second"],
                   "account_detection": "auto", "accounts": [{"account": "Saved", "broker": "Tradovate"}],
               }}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "q24l.json"
            path.write_text(json.dumps({"paper_clock_offset": "+02:00", "account": ""}), encoding="utf-8")
            for symbol in ("NQ", "MNQ"):
                for broker, account in (("Paper Trading", "Operator Paper"), ("Tradovate", "APEX12345"),
                                        ("Tradovate", "PA-APEX-12345-01"), ("Tradovate", "Custom Name")):
                    with self.subTest(symbol=symbol, broker=broker, account=account), patch(
                            "paper_chart_setup.selected_scalping_account",
                            return_value=Mock(account=account, broker=broker)) as read_selection:
                        routed, profile = load_selected_scalping(cfg, symbol, config_path=path)
                        discovery = read_selection.call_args.args[0]["position_guard"]
                        self.assertNotIn("accounts", discovery)
                        self.assertNotIn("account", discovery)
                        self.assertTrue(account_allowed(account, broker, routed))
                        self.assertFalse(account_allowed("Switched", broker, routed))
                        self.assertEqual(profile.contract, symbol + "Z2026")
                        self.assertEqual(routed["position_guard"]["expected_execution_contract"], profile.contract)
                        self.assertEqual(configuration_errors(routed), [])
            with self.assertRaises(ValueError):
                bot_launcher.read_q24l_config(path)

        with patch("paper_chart_setup.selected_scalping_account",
                   return_value=Mock(account="Custom Name", broker="Tradovate")):
            _, profile = load_selected_scalping(cfg, "MNQ", config_path=path, q24l_enabled=False)
            self.assertEqual(profile.contract, "MNQZ2026")

    def test_combined_recovery_binds_only_the_shared_scope_with_no_entry_flags(self):
        config = {
            "page": "https://www.tradingview.com/chart/StandAlone/",
            "layout": "Standalone Paper Research",
            "account": "Exact Paper Fixture",
            "contract": "NQZ2026",
            "paper_clock_offset": "+02:00",
        }
        with TemporaryDirectory() as folder:
            path = Path(folder) / "q24l_config.json"
            path.write_text(json.dumps(config), encoding="utf-8-sig")
            self.assertEqual(bot_launcher.read_q24l_config(path), config)
            recovery = bot_launcher.q24l_args("combined-paper-recover", config_path=path)
            standalone = bot_launcher.q24l_args("q24l-recover", config_path=path)
            self.assertEqual(bot_launcher.read_q24l_config(path), config)
        self.assertEqual(recovery, [
            "--q24l-paper", "recover", "--page", SCALPING_PAGE, "--layout", SCALPING_LAYOUT,
            "--account", config["account"], "--contract", config["contract"],
            "--paper-clock-offset", config["paper_clock_offset"],
        ])
        self.assertEqual(standalone[2:6], ["--page", config["page"], "--layout", config["layout"]])

    def test_combined_flag_is_forwarded_to_the_legacy_runner(self):
        callback = Mock(return_value=7)
        args = bot_launcher.bot_args("combined-paper-test")
        script = str(bot_launcher.ROOT / "nq_triangle_bot.py")
        with (
            patch("runpy.run_path", return_value={"main": callback}) as run_path,
            patch("bot_launcher.threading.Thread"),
            patch.object(sys, "argv", ["bot_launcher.py"]),
        ):
            self.assertEqual(bot_launcher.worker(args), 7)
            self.assertEqual(sys.argv, [script, *args])
        run_path.assert_called_once_with(script, run_name="roi_bot_worker")
        callback.assert_called_once_with()

    def test_launcher_reuses_single_child_slot_for_combined_actions(self):
        launcher = object.__new__(bot_launcher.Launcher)
        launcher.process = None
        launcher.mode = Mock()
        launcher.mode.get.return_value = "markers"
        launcher.actions = [Mock()]
        launcher.append = Mock()
        launcher.status = Mock()
        launcher.selector = Mock()
        launcher.strategy_selector = Mock()
        launcher.forward_paper_selector = Mock()
        launcher.stop_button = Mock()
        launcher.window = Mock()
        with (patch("bot_launcher.subprocess.Popen") as popen, patch("bot_launcher.threading.Thread"),
              patch("paper_chart_setup.focus_paper_window")):
            launcher.start("combined-paper-run")
            launcher.start("q24l-test")
        popen.assert_called_once()
        self.assertEqual(popen.call_args.args[0][3:], [
            "--worker", "run", *LIVE_PANEL_ARGS, "--with-q24l-paper", "--with-lh-paper",
        ])
        self.assertIs(launcher.process, popen.return_value)
        launcher.actions[0].configure.assert_called_once_with(state="disabled")
        launcher.window.iconify.assert_called_once_with()

    def test_launcher_sends_dropdown_choice_to_selected_worker(self):
        launcher = object.__new__(bot_launcher.Launcher)
        launcher.process = None
        launcher.mode = Mock()
        launcher.mode.get.return_value = "markers"
        launcher.actions = []
        launcher.append = Mock()
        launcher.status = Mock()
        launcher.selector = Mock()
        launcher.strategy_selector = Mock()
        launcher.forward_paper_selector = Mock()
        launcher.strategy_selector.current.return_value = tuple(bot_launcher.SCALPING_MENU_LABELS).index("all-seven")
        launcher.stop_button = Mock()
        launcher.window = Mock()
        with (patch("bot_launcher.subprocess.Popen") as popen, patch("bot_launcher.threading.Thread"),
              patch("paper_chart_setup.focus_active_account_window")):
            launcher.start("selected-mnq-test")
        self.assertEqual(popen.call_args.args[0][3:], [
            "--worker", "test", *LIVE_PANEL_ARGS, "--test-seconds", "30", "--with-lh-paper",
            "--selected-scalping", "MNQ", "--scalping-strategy", "all-seven",
        ])
        launcher.strategy_selector.configure.assert_called_once_with(state="disabled")

    def test_ib3c_dedicated_actions_ignore_the_dropdown_for_both_contracts(self):
        for symbol in ("NQ", "MNQ"):
            for command in ("run", "test"):
                with self.subTest(symbol=symbol, command=command):
                    launcher = object.__new__(bot_launcher.Launcher)
                    launcher.process = None
                    launcher.mode = Mock()
                    launcher.mode.get.return_value = "markers"
                    launcher.actions = []
                    launcher.append, launcher.status, launcher.selector = Mock(), Mock(), Mock()
                    launcher.strategy_selector, launcher.stop_button, launcher.window = Mock(), Mock(), Mock()
                    launcher.forward_paper_selector = Mock()
                    with (patch("bot_launcher.subprocess.Popen") as popen, patch("bot_launcher.threading.Thread"),
                          patch("paper_chart_setup.focus_active_account_window")):
                        launcher.start(f"selected-{symbol.lower()}-{command}", scalping_strategy="ib3c")
                    duration = ["--test-seconds", "30"] if command == "test" else []
                    self.assertEqual(popen.call_args.args[0][3:], [
                        "--worker", command, *LIVE_PANEL_ARGS, *duration, "--selected-scalping", symbol,
                        "--scalping-strategy", "ib3c",
                    ])
                    launcher.strategy_selector.current.assert_not_called()

    def test_forward_buttons_use_dedicated_paper_arms(self):
        self.assertEqual(next(iter(bot_launcher.IB3C_FORWARD_ARMS)), "filtered")
        for action, symbol, all_day in (("nq-long", "NQ", True), ("mnq-long-short", "MNQ", True),
                                        ("mnq-long", "MNQ", False)):
            expected = ["run", *LIVE_PANEL_ARGS, "--selected-scalping", symbol,
                        "--scalping-strategy", "ib3c", "--ib3c-forward-paper"]
            schedule = ["--ib3c-forward-all-day"] if all_day else []
            default_arm = "control" if all_day else "filtered"
            with self.subTest(action=action):
                self.assertEqual(bot_launcher.bot_args(action, "markers"),
                                 [*expected, default_arm, "--ib3c-forward-selected-account", *schedule])
                self.assertEqual(bot_launcher.bot_args(action, ib3c_forward_paper="control"),
                                 [*expected, "control", "--ib3c-forward-selected-account", *schedule])
                with self.assertRaises(ValueError):
                    bot_launcher.bot_args(action, ib3c_forward_paper="unknown")
                with self.assertRaises(ValueError):
                    bot_launcher.bot_args(action, with_lh_paper=True)
                if all_day:
                    with self.assertRaises(ValueError):
                        bot_launcher.bot_args(action, ib3c_forward_paper="filtered")
        with self.assertRaises(ValueError):
            bot_launcher.bot_args("selected-nq-run", scalping_strategy="ib3c", ib3c_forward_paper="control")

    def test_forward_buttons_use_their_paper_arm_and_a_single_worker_slot(self):
        for action, symbol, arm in (("nq-long", "NQ", "control"), ("mnq-long-short", "MNQ", "control"),
                                    ("mnq-long", "MNQ", "filtered")):
            with self.subTest(action=action, arm=arm):
                launcher = object.__new__(bot_launcher.Launcher)
                launcher.process = None
                launcher.mode, launcher.selector, launcher.strategy_selector = Mock(), Mock(), Mock()
                launcher.mode.get.return_value = "markers"
                launcher.forward_paper_selector = Mock()
                launcher.forward_paper_selector.current.return_value = 0
                launcher.actions = [Mock()]
                launcher.append, launcher.status, launcher.stop_button, launcher.window = Mock(), Mock(), Mock(), Mock()
                cfg = {"scan_bound_chart": True}
                discovery = {**cfg, "position_guard": {"expected_execution_contract": f"{symbol}Z2026"}}
                all_day = arm == "control"
                now = 4700 if all_day else 1000
                ui = Mock(UIAutomationInitializerInThread=Mock(return_value=nullcontext()))
                with (patch.dict(sys.modules, {"uiautomation": ui}),
                       patch("bot_launcher.subprocess.Popen") as popen, patch("bot_launcher.threading.Thread"),
                       patch("bot_launcher.time", return_value=now),
                      patch("ib3c_forward_paper.forward_window", return_value=("2026-11-24", 1100, 4700)),
                      patch("nq_triangle_bot.load", return_value=cfg),
                      patch("combined_paper.load_active_ib3c", return_value=discovery) as load_active,
                      patch("combined_paper.read_q24l_config") as load_q24l,
                      patch("paper_chart_setup.focus_paper_window") as focus_paper,
                      patch("paper_chart_setup.focus_active_account_window") as focus_active):
                    launcher.start(action)
                    launcher.start("selected-nq-run")
                popen.assert_called_once()
                schedule = ["--ib3c-forward-all-day"] if all_day else []
                self.assertEqual(popen.call_args.args[0][3:], [
                    "--worker", "run", *LIVE_PANEL_ARGS, "--selected-scalping", symbol,
                    "--scalping-strategy", "ib3c", "--ib3c-forward-paper", arm, "--ib3c-forward-selected-account", *schedule,
                ])
                launcher.forward_paper_selector.configure.assert_called_once_with(state="disabled")
                if all_day:
                    launcher.forward_paper_selector.current.assert_not_called()
                else:
                    launcher.forward_paper_selector.current.assert_called_once_with()
                launcher.strategy_selector.current.assert_not_called()
                load_active.assert_called_once_with(cfg, symbol)
                load_q24l.assert_not_called()
                focus_paper.assert_not_called()
                self.assertNotIn("paper_only", discovery["position_guard"])
                focus_active.assert_called_once_with(discovery)
                launcher.window.iconify.assert_called_once_with()

    def test_mnq_forward_button_after_cutoff_does_not_start_worker(self):
        launcher = object.__new__(bot_launcher.Launcher)
        launcher.process = None
        launcher.window = Mock()
        launcher.append = Mock()
        launcher.forward_paper_selector = Mock()
        launcher.forward_paper_selector.current.return_value = 0
        with (patch("bot_launcher.subprocess.Popen") as popen,
              patch("bot_launcher.time", return_value=4700),
              patch("ib3c_forward_paper.forward_window", return_value=("2026-11-24", 1100, 4700)),
              patch("paper_chart_setup.focus_paper_window") as focus_paper):
            launcher.start("mnq-long")

        popen.assert_not_called()
        focus_paper.assert_not_called()
        launcher.window.iconify.assert_not_called()
        self.assertIn("18:00–19:00", launcher.append.call_args.args[0])

    def test_launcher_missing_dropdown_choice_does_not_launch_strategy_group(self):
        launcher = object.__new__(bot_launcher.Launcher)
        launcher.process = None
        launcher.append = Mock()
        launcher.strategy_selector = Mock()
        launcher.strategy_selector.current.return_value = -1

        with patch("bot_launcher.subprocess.Popen") as popen:
            launcher.start("selected-nq-run")

        popen.assert_not_called()
        self.assertIsNone(launcher.process)
        launcher.append.assert_called_once()


if __name__ == "__main__":
    unittest.main()
