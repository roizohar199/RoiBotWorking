from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from combined_paper import SCALPING_LAYOUT, SCALPING_PAGE
from combined_paper_focus import restore_q24l_focus
from analysis.q24l_kquant.q24l_forward_source import SCALPING_CHARTS, STRATEGY_TITLE, SourceError
from q24l_paper_snapshot import SnapshotUnverified


class Control:
    def __init__(self, name, role, *children, identifier="", rect=(1, 1, 10, 10), selected=False, help_text=""):
        self.Name = name
        self.ControlTypeName = role
        self.AutomationId = identifier
        self.BoundingRectangle = SimpleNamespace(**dict(zip(("left", "top", "right", "bottom"), rect)))
        self.selected = selected
        self.children = children
        self.parent = None
        self.visible = self.IsEnabled = True
        self.IsControlElement = True
        self.HelpText = help_text
        self.invoke = Mock()
        self.SetFocus = Mock(return_value=False)
        for child in children:
            child.parent = self

    def GetParentControl(self):
        return self.parent

    def GetChildren(self):
        return self.children

    def GetRuntimeId(self):
        return (id(self),)

    def GetSelectionItemPattern(self):
        return SimpleNamespace(IsSelected=self.selected)

    def GetInvokePattern(self):
        return SimpleNamespace(Invoke=self.invoke)

    def GetPropertyValue(self, _property_id):
        return None


class CombinedPaperFocusTest(unittest.TestCase):
    def setUp(self):
        self.minute = Control("1 minute", "RadioButtonControl")
        self.second = Control("1 second", "RadioButtonControl", selected=True)
        toolbar = Control("", "ToolBarControl", self.minute, self.second, *[
            Control(name, "ButtonControl", identifier=f"header-toolbar-{suffix}")
            for name, suffix in (("Symbol search", "symbol-search"), ("Layout", "layouts"), ("Settings", "properties"))
        ])
        self.minute_chart = Control(SCALPING_CHARTS[0], "ImageControl", rect=(100, 120, 400, 800))
        self.second_chart = Control(SCALPING_CHARTS[1], "ImageControl", rect=(408, 120, 850, 800))
        self.other_scroll = Control("Scroll down", "ButtonControl")
        self.scroll = Control("Scroll down", "ButtonControl")
        self.pine = Control("", "GroupControl", Control(STRATEGY_TITLE, "TextControl"), *[
            Control("", "GroupControl", help_text=name) for name in ("Close", "Disable logging", "Search", "Start date")
        ], Control("Settings", "ButtonControl"), self.scroll)
        self.account_button = Control("Hide values", "ButtonControl")
        manager = Control("Account manager", "GroupControl", self.account_button)
        document = Control("", "DocumentControl", toolbar, self.minute_chart, self.second_chart, self.pine,
                           self.other_scroll, manager, identifier="RootWebArea")
        self.auto = SimpleNamespace(GetFocusedControl=Mock(return_value=document), GetForegroundWindow=Mock(return_value=123),
                                    SendKeys=Mock(side_effect=self.go_to_minute))
        self.reader = SimpleNamespace(binding={"window_title": SCALPING_LAYOUT, "page_url": SCALPING_PAGE, "paper_only": True},
                                      document=document, manager=manager,
                                      window=SimpleNamespace(NativeWindowHandle=123), auto=self.auto,
                                      _visible=lambda control: control.visible)
        self.snapshot = SimpleNamespace(_account_view=Mock(return_value=SimpleNamespace(foreground=True)))
        ready = patch("combined_paper_focus.read_uia_frame")
        self.frame = ready.start()
        self.addCleanup(ready.stop)

    def go_to_minute(self, *_args, **_kwargs):
        self.second.selected = False
        self.minute.selected = True

    def restore(self, **kwargs):
        return restore_q24l_focus(self.reader, self.snapshot, pause=lambda _: None, **kwargs)

    def test_switches_once_then_reads_latest_logs(self):
        self.assertEqual(self.restore(), "source_ready")
        self.auto.SendKeys.assert_called_once_with("{Shift}{Tab}", waitTime=0)
        self.scroll.invoke.assert_called_once_with(waitTime=0)
        self.other_scroll.invoke.assert_not_called()
        self.frame.assert_called_once()

    def test_fresh_optical_source_checks_the_minute_pane_without_touching_pine_logs(self):
        capture = Mock()
        self.assertEqual(self.restore(source_check=capture), "source_ready")
        self.auto.SendKeys.assert_called_once_with("{Shift}{Tab}", waitTime=0)
        capture.assert_called_once_with()
        capture.side_effect = SourceError("optical slot unavailable")
        self.assertEqual(self.restore(source_check=capture), "source_unverified")
        self.scroll.invoke.assert_not_called()
        self.frame.assert_not_called()

    def test_fresh_selected_minute_needs_no_action(self):
        self.go_to_minute()
        self.scroll.visible = False
        self.assertEqual(self.restore(), "source_ready")
        self.auto.SendKeys.assert_not_called()
        self.scroll.invoke.assert_not_called()

    def test_selected_minute_with_visible_scroll_control_enables_tail_follow(self):
        self.go_to_minute()
        self.assertEqual(self.restore(), "source_ready")
        self.auto.SendKeys.assert_not_called()
        self.scroll.invoke.assert_called_once_with(waitTime=0)

    def test_no_repeat_if_shortcut_does_not_switch(self):
        self.auto.SendKeys.side_effect = None
        self.assertEqual(self.restore(), "minute_unverified")
        self.auto.SendKeys.assert_called_once()
        self.scroll.invoke.assert_not_called()

    def test_wrong_focused_window_or_account_has_no_action(self):
        self.auto.GetForegroundWindow.return_value = 456
        self.assertEqual(self.restore(), "scope_refused")
        self.auto.GetForegroundWindow.return_value = 123
        self.snapshot._account_view.side_effect = SnapshotUnverified("different account")
        self.assertEqual(self.restore(), "native_unverified")
        self.auto.SendKeys.assert_not_called()
        self.scroll.invoke.assert_not_called()

    def test_no_keys_in_a_focused_editor_or_outside_document(self):
        focus = Control("Price", "EditControl")
        focus.parent = self.reader.document
        self.auto.GetFocusedControl.return_value = focus
        self.assertEqual(self.restore(), "focus_refused")
        self.auto.GetFocusedControl.return_value = Control("Other browser tab", "DocumentControl")
        self.assertEqual(self.restore(), "focus_refused")
        self.auto.SendKeys.assert_not_called()

    def test_moves_focus_from_exact_account_manager_to_bound_document_before_shortcut(self):
        self.auto.GetFocusedControl.return_value = self.account_button

        def focus_document():
            self.auto.GetFocusedControl.return_value = self.reader.document
            return True

        self.reader.document.SetFocus.side_effect = focus_document
        self.assertEqual(self.restore(), "source_ready")
        self.reader.document.SetFocus.assert_called_once()
        self.auto.SendKeys.assert_called_once_with("{Shift}{Tab}", waitTime=0)

    def test_refuses_shortcut_if_account_focus_does_not_leave_or_set_focus_returns_false(self):
        self.auto.GetFocusedControl.return_value = self.account_button
        self.reader.document.SetFocus.return_value = True
        self.assertEqual(self.restore(), "document_focus_unverified")
        self.reader.document.SetFocus.return_value = False
        self.assertEqual(self.restore(), "document_focus_unverified")
        self.assertEqual(self.reader.document.SetFocus.call_count, 2)
        self.auto.SendKeys.assert_not_called()

    def test_never_moves_focus_from_bound_document_editor(self):
        focus = Control("Search", "EditControl")
        focus.parent = self.reader.manager
        self.auto.GetFocusedControl.return_value = focus
        self.assertEqual(self.restore(), "focus_refused")
        self.reader.document.SetFocus.assert_not_called()
        self.auto.SendKeys.assert_not_called()

    def test_missing_or_reordered_binding_does_not_send_keys(self):
        self.minute_chart.BoundingRectangle.left = 910
        self.assertEqual(self.restore(), "layout_unverified")
        self.auto.SendKeys.assert_not_called()

    def test_mnq_reaches_the_same_pinned_source_on_the_exact_dated_minute_pane(self):
        self.minute_chart.Name = "Chart for CME_MINI:MNQZ2026, 1 minute"
        self.second_chart.Name = "Chart for CME_MINI:MNQZ2026, 1 second"
        self.reader.binding.update(q24l_controlling_contract="MNQZ2026", chart_description=self.minute_chart.Name)
        self.assertEqual(self.restore(), "source_ready")
        self.auto.SendKeys.assert_called_once_with("{Shift}{Tab}", waitTime=0)
        self.scroll.invoke.assert_called_once_with(waitTime=0)
        self.frame.assert_called_once()

    def test_mnq_cannot_switch_or_scroll_another_contract_or_continuous_minute_pane(self):
        self.second_chart.Name = "Chart for CME_MINI:MNQZ2026, 1 second"
        self.reader.binding.update(q24l_controlling_contract="MNQZ2026",
                                   chart_description="Chart for CME_MINI:MNQZ2026, 1 minute")
        for chart in ("Chart for CME_MINI:MNQ1!, 1 minute", "Chart for CME_MINI:MNQH2027, 1 minute"):
            self.minute_chart.Name = chart
            with self.subTest(chart=chart):
                self.assertEqual(self.restore(), "layout_unverified")
        self.auto.SendKeys.assert_not_called()
        self.scroll.invoke.assert_not_called()
        self.frame.assert_not_called()

    def test_missing_pinned_heading_cannot_scroll_other_panes(self):
        self.pine.children[0].Name = "Pine logs"
        self.frame.side_effect = SourceError("missing pinned header")
        self.assertEqual(self.restore(), "source_unverified")
        self.other_scroll.invoke.assert_not_called()
        self.scroll.invoke.assert_not_called()

    def test_cancelled_request_has_no_native_actions(self):
        self.assertEqual(self.restore(cancelled=lambda: True), "scope_refused")
        self.auto.SendKeys.assert_not_called()
        self.scroll.invoke.assert_not_called()


if __name__ == "__main__":
    unittest.main()
