from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from combined_paper import PAPER_BROKER, SCALPING_LAYOUT, SCALPING_PAGE
import paper_chart_setup as setup


class PaperChartSetupTests(unittest.TestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.pane = object()
        self.document = SimpleNamespace(Name="TradingView", ControlTypeName="DocumentControl")
        self.current = "Chart for CME_MINI:NQ1!, 1 minute"
        self.other = "Chart for CME_MINI:MNQZ2026, 1 second"
        self.sync = False
        self.search_value = SimpleNamespace(Value="")
        self.field = Mock(Name=setup._SEARCH, ControlTypeName="EditControl")
        self.field.GetValuePattern.return_value = self.search_value
        self.controls = Mock()
        self.controls.GetForegroundWindow.return_value = 21
        self.controls.GetFocusedControl.return_value = self.field
        self.controls.SendKeys.side_effect = self.handle_key
        self.view = SimpleNamespace(page_ok=True, foreground=True, account_type="paper", broker=PAPER_BROKER,
                                    account="Paper fixture", position="flat", working_orders=0)
        self.reader = Mock(window=SimpleNamespace(NativeWindowHandle=21), document=self.document, auto=self.controls)
        self.reader.read.return_value = self.view
        self.cfg = {"position_guard": {"window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE,
                                       "chart_name": "Chart #4", "expected_execution_contract": "MNQZ2026",
                                       "account": "Paper fixture", "broker": PAPER_BROKER,
                                       "account_type": "paper", "paper_only": True}}
        patches.enter_context(patch.object(setup, "WindowsAccountReader", return_value=self.reader))
        self.chart = patches.enter_context(patch.object(setup, "_chart", return_value=self.pane))
        patches.enter_context(patch.object(setup, "_identity", side_effect=id))
        patches.enter_context(patch.object(setup, "_inside", side_effect=lambda node, root:
                                           node is root or (node is self.field and root is self.document)))
        patches.enter_context(patch.object(setup, "_images", side_effect=self.images))
        button = Mock(Name="Change symbol", IsEnabled=True)
        patches.enter_context(patch.object(setup, "_target_tree", return_value=[(button, 1)]))
        self.invoke = patches.enter_context(patch.object(setup, "_invoke", return_value=True))
        patches.enter_context(patch.object(setup.time, "sleep"))

    def handle_key(self, value, **_):
        if value == "{Enter}":
            timeframe = self.current.split(", ")[1]
            self.current = f"Chart for {self.search_value.Value}, {timeframe}"
            self.controls.GetFocusedControl.return_value = self.document
            if self.sync:
                self.other = f"Chart for {self.search_value.Value}, 1 second"
        elif value.startswith("CME_MINI:"):
            self.search_value.Value = value

    def images(self, reader, root):
        current = [(self.pane, self.current)]
        return current + [(self.document, self.other)] if root is self.document else current

    def test_switches_only_the_lh_pane_to_the_matching_continuous_symbol(self):
        self.assertEqual(setup.select_lh_paper_symbol(self.cfg, "MNQZ2026"), "verified")
        self.chart.assert_called_with(self.reader, "Chart #1")
        self.assertEqual(self.current, "Chart for CME_MINI:MNQ1!, 1 minute")
        self.assertEqual(self.other, "Chart for CME_MINI:MNQZ2026, 1 second")
        self.assertEqual([call.args[0] for call in self.controls.SendKeys.call_args_list],
                         ["{Ctrl}a", "CME_MINI:MNQ1!", "{Enter}", "{Esc}"])

    def test_restores_nq_continuous_for_q24l(self):
        self.current = "Chart for CME_MINI:NQZ2026, 1 minute"
        self.cfg["position_guard"]["expected_execution_contract"] = "NQZ2026"
        self.assertEqual(setup.select_lh_paper_symbol(self.cfg, "NQZ2026"), "verified")
        self.assertEqual(self.current, "Chart for CME_MINI:NQ1!, 1 minute")

    def test_retains_the_matching_dated_mnq_signal_pane(self):
        self.current = "Chart for CME_MINI:MNQZ2026, 1 minute"
        self.assertEqual(setup.select_lh_paper_symbol(self.cfg, "MNQZ2026"), "verified")
        self.invoke.assert_not_called()

    def test_q24l_mnq_does_not_accept_a_continuous_signal_chart(self):
        self.current = "Chart for CME_MINI:MNQ1!, 1 minute"
        self.assertEqual(setup.select_q24l_paper_symbol(self.cfg, "MNQZ2026"), "verified")
        self.chart.assert_called_with(self.reader, "Chart #1")
        self.assertEqual(self.current, "Chart for CME_MINI:MNQZ2026, 1 minute")
        self.assertEqual(self.other, "Chart for CME_MINI:MNQZ2026, 1 second")

    def test_refuses_to_use_a_pane_change_if_symbol_sync_moved_the_execution_pane(self):
        self.sync = True
        self.assertEqual(setup.select_lh_paper_symbol(self.cfg, "MNQZ2026"),
                         "other_charts_changed_symbol_sync_enabled")

    def test_does_not_open_symbol_picker_without_correct_flat_account(self):
        for changes in ({"position": "open"}, {"working_orders": 1}, {"account": "Other account"}):
            with self.subTest(changes=changes):
                self.reader.read.return_value = SimpleNamespace(**{**vars(self.view), **changes})
                self.assertEqual(setup.select_lh_paper_symbol(self.cfg, "MNQZ2026"), "waiting_for_paper_positions")
        self.invoke.assert_not_called()
        self.controls.SendKeys.assert_not_called()

    def test_execution_setup_still_requires_the_dated_second_chart(self):
        self.current = "Chart for CME_MINI:MNQ1!, 1 second"
        self.other = "Chart for CME_MINI:MNQ1!, 1 minute"
        self.assertEqual(setup.select_paper_contract(self.cfg, "MNQZ2026"), "verified")
        self.chart.assert_called_with(self.reader, "Chart #4")
        self.assertEqual(self.current, "Chart for CME_MINI:MNQZ2026, 1 second")

    def test_selected_paper_account_replaces_the_saved_name_without_changing_configuration(self):
        self.view.account = "Another Paper account"
        self.assertEqual(setup.selected_paper_account(self.cfg), self.view.account)
        self.assertEqual(self.cfg["position_guard"]["account"], "Paper fixture")
        scope = dict(self.cfg["position_guard"], account_detection="active")
        for key in ("account", "broker"):
            scope.pop(key)
        setup.WindowsAccountReader.assert_called_with({"position_guard": scope})
        self.reader.close.assert_called_once()

    def test_selected_paper_account_requires_safe_native_observation(self):
        for changes in ({"broker": "Tradovate"}, {"foreground": False}, {"page_ok": False},
                        {"account": ""}, {"position": "unknown"}, {"working_orders": None}):
            with self.subTest(changes=changes):
                self.reader.read.return_value = SimpleNamespace(**{**vars(self.view), **changes})
                with self.assertRaisesRegex(ValueError, "selected TradingView Paper"):
                    setup.selected_paper_account(self.cfg, timeout=0)


if __name__ == "__main__":
    unittest.main()
