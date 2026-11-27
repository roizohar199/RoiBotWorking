"""Offline fixtures for the native Paper position amendment flow."""

import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from paper_bracket_editor import SUBMITTED, amend_paper_bracket
from post_entry_verification import FillRelativeBracket, PositionEvidence


class PaperBracketEditorTests(unittest.TestCase):
    def setUp(self):
        self.position = PositionEvidence("NQZ2026", "buy", 1, Decimal("27706.75"),
                                         Decimal("27715.25"), Decimal("27697.75"))
        self.plan = FillRelativeBracket(Decimal("27716.75"), Decimal("27699.25"))
        self.open = False
        self.reader = Mock()
        self.reader.document = object()
        self.reader.manager = object()
        self.reader.paper_trading_panel = None
        self.reader.broker_control = SimpleNamespace(Name="Paper Trading")
        self.reader._has_layout.return_value = True
        self.reader._visible.return_value = True
        self.panel = self.node("Trading panel", "GroupControl")
        self.symbol = self.node("NQZ2026", "TextControl")
        self.heading = self.node("Long 1 @ 27,706.75", "TextControl")
        self.tp_switch = self.node("", "ButtonControl", toggle=1)
        self.sl_switch = self.node("", "ButtonControl", toggle=1)
        self.tp = self.field("27715.25")
        self.sl = self.field("27697.75")
        self.confirm = self.node("Confirm", "ButtonControl")
        self.discard = self.node("Discard", "ButtonControl")
        self.protect = self.node("Protect Position\u2026", "ButtonControl")
        self.protect.GetInvokePattern().Invoke.side_effect = self.open_position_editor
        self.table = self.node("Positions", "TableControl")
        self.reader._walk.side_effect = self.walk
        self.current = Mock(return_value=True)

    @staticmethod
    def node(name, role, toggle=None):
        button = Mock()
        return SimpleNamespace(Name=name, ControlTypeName=role, IsEnabled=True,
                               GetInvokePattern=lambda: button,
                               GetRuntimeId=lambda: [1, id(button)],
                               GetTogglePattern=lambda: SimpleNamespace(ToggleState=toggle) if toggle is not None else None)

    def field(self, value):
        node = self.node("", "EditControl")
        state = SimpleNamespace(Value=value, IsReadOnly=False)
        state.SetValue = lambda proposed, **_: setattr(state, "Value", proposed)
        node.GetValuePattern = lambda: state
        return node

    def open_position_editor(self, **_):
        self.open = True

    def walk(self, parent, **_):
        if parent is self.reader.manager:
            return iter((self.table,))
        if parent is self.table:
            return iter((self.protect,))
        if parent is self.reader.document:
            return iter((self.panel,))
        nodes = (self.symbol, self.heading, self.tp_switch, self.node("Take profit price", "ButtonControl"), self.tp,
                 self.sl_switch, self.node("Stop loss price", "ButtonControl"), self.sl, self.confirm, self.discard)
        return iter(nodes if self.open else ())

    def amend(self, discovery_timeout=0, *, on_owned_dock_confirmed=None, can_submit=None, initial_ib3c=False):
        with patch("paper_bracket_editor.read_position_evidence", return_value=(self.position,)), \
             patch("paper_bracket_editor._POSITION_EDITOR_TIMEOUT", discovery_timeout):
            return amend_paper_bracket(self.reader, self.position, self.plan, self.current,
                                       on_owned_dock_confirmed=on_owned_dock_confirmed, can_submit=can_submit,
                                       initial_ib3c=initial_ib3c)

    def test_ib3c_reacquires_replaced_panel_and_rechecks_quote_before_confirm(self):
        previous = self.panel
        replacement = self.node("Trading panel", "GroupControl")

        def walk(parent, **kwargs):
            if parent is previous:
                return iter(())
            return self.walk(parent, **kwargs)

        def open_editor(**_):
            self.panel = replacement
            self.open = True

        self.reader._walk.side_effect = walk
        self.protect.GetInvokePattern().Invoke.side_effect = open_editor
        quote_check = Mock(return_value=True)
        self.assertEqual(self.amend(.2, can_submit=quote_check, initial_ib3c=True), SUBMITTED)
        self.assertEqual(quote_check.call_count, 2)
        self.assertEqual(self.tp.GetValuePattern().Value, "27716.75")
        self.assertEqual(self.sl.GetValuePattern().Value, "27699.25")
        self.confirm.GetInvokePattern().Invoke.assert_called_once()

    def test_dynamic_edit_can_abort_at_confirmation_and_discard_its_draft(self):
        self.plan = FillRelativeBracket(self.position.take_profit, Decimal("27709.75"))
        self.tp.GetValuePattern().SetValue = Mock()
        guard = Mock(side_effect=(True, False))
        self.assertEqual(self.amend(can_submit=guard), "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED")
        self.tp.GetValuePattern().SetValue.assert_not_called()
        self.confirm.GetInvokePattern().Invoke.assert_not_called()
        self.discard.GetInvokePattern().Invoke.assert_called_once()

    def test_dynamic_edit_waits_for_confirm_and_rechecks_price_before_sending(self):
        self.confirm.IsEnabled = False
        guard = Mock(return_value=True)
        with patch("paper_bracket_editor.time.sleep", side_effect=lambda _: setattr(self.confirm, "IsEnabled", True)):
            self.assertEqual(self.amend(can_submit=guard), SUBMITTED)
        self.assertEqual(guard.call_count, 2)
        self.confirm.GetInvokePattern().Invoke.assert_called_once()

    def test_dynamic_stop_writes_without_fixed_sleep_and_waits_for_exact_readback(self):
        self.plan = FillRelativeBracket(self.position.take_profit, Decimal("27709.75"))
        value = self.sl.GetValuePattern()
        value.SetValue = Mock()
        with patch("paper_bracket_editor.time.sleep", side_effect=lambda _: setattr(value, "Value", "27709.75")):
            self.assertEqual(self.amend(can_submit=Mock(return_value=True)), SUBMITTED)
        value.SetValue.assert_called_once_with("27709.75", waitTime=0)
        self.confirm.GetInvokePattern().Invoke.assert_called_once()

    def test_disabled_confirm_with_market_crossed_does_not_send(self):
        self.confirm.IsEnabled = False
        guard = Mock(side_effect=(True, False))
        with patch("paper_bracket_editor._CONFIRM_READY_TIMEOUT", 0):
            self.assertEqual(self.amend(can_submit=guard), "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED")
        self.confirm.GetInvokePattern().Invoke.assert_not_called()
        self.discard.GetInvokePattern().Invoke.assert_called_once()

    def test_reanchors_both_enabled_exits_and_invokes_confirm_once(self):
        self.assertEqual(self.amend(), SUBMITTED)
        self.assertEqual(self.tp.GetValuePattern().Value, "27716.75")
        self.assertEqual(self.sl.GetValuePattern().Value, "27699.25")
        self.confirm.GetInvokePattern().Invoke.assert_called_once()
        self.discard.GetInvokePattern().Invoke.assert_not_called()

    def test_success_marks_an_initially_closed_dock_after_owned_confirm(self):
        self.panel.ClassName = "layout__area--tradingpanel rootContainer-wspftEtf hidden-wspftEtf"
        calls = []
        self.confirm.GetInvokePattern().Invoke.side_effect = lambda **_: calls.append("confirmed")
        self.assertEqual(self.amend(on_owned_dock_confirmed=lambda: calls.append("owned")), SUBMITTED)
        self.assertEqual(calls, ["confirmed", "owned"])

    def test_regular_visible_dock_is_preserved_and_ownership_is_not_signaled(self):
        self.panel.ClassName = "layout__area--tradingpanel rootContainer-wspftEtf"
        callback = Mock()
        self.assertEqual(self.amend(on_owned_dock_confirmed=callback), SUBMITTED)
        callback.assert_not_called()
        self.confirm.GetInvokePattern().Invoke.assert_called_once()

    def test_uncertain_confirm_never_signals_dock_ownership(self):
        self.panel.ClassName = "layout__area--tradingpanel rootContainer-wspftEtf hidden-wspftEtf"
        self.confirm.GetInvokePattern().Invoke.return_value = False
        callback = Mock()
        self.assertEqual(self.amend(on_owned_dock_confirmed=callback), "POSITION_EDITOR_SUBMISSION_UNCERTAIN")
        callback.assert_not_called()

    def test_changed_editor_identity_never_signals_dock_ownership(self):
        self.panel.ClassName = "layout__area--tradingpanel rootContainer-wspftEtf hidden-wspftEtf"
        self.confirm.GetRuntimeId = Mock(side_effect=([1, 1], [1, 2]))
        callback = Mock()
        self.assertEqual(self.amend(on_owned_dock_confirmed=callback), SUBMITTED)
        callback.assert_not_called()

    def test_dock_ownership_callback_failure_keeps_native_submission_result(self):
        self.panel.ClassName = "layout__area--tradingpanel rootContainer-wspftEtf hidden-wspftEtf"
        callback = Mock(side_effect=RuntimeError("hint unavailable"))
        self.assertEqual(self.amend(on_owned_dock_confirmed=callback), SUBMITTED)
        callback.assert_called_once_with()

    def test_never_opens_a_non_paper_account_or_adopts_a_user_editor(self):
        self.reader.broker_control.Name = "Tradovate"
        self.assertEqual(self.amend(), "PAPER_POSITION_CHANGED")
        self.reader.broker_control.Name = "Paper Trading"
        self.open = True
        self.assertEqual(self.amend(), "POSITION_EDITOR_ALREADY_OPEN")
        self.protect.GetInvokePattern().Invoke.assert_not_called()
        self.confirm.GetInvokePattern().Invoke.assert_not_called()

    def test_wrong_contract_or_disabled_exit_cannot_submit(self):
        self.symbol.Name = "NQH2027"
        self.assertEqual(self.amend(), "POSITION_EDITOR_UNVERIFIED")
        self.open = False
        self.symbol.Name = "NQZ2026"
        self.sl_switch.GetTogglePattern = lambda: SimpleNamespace(ToggleState=0)
        self.assertEqual(self.amend(), "POSITION_EDITOR_EXITS_NOT_ENABLED")
        self.confirm.GetInvokePattern().Invoke.assert_not_called()

    def test_account_change_or_stale_readback_cannot_submit(self):
        self.current.side_effect = [True, False, False]
        self.assertEqual(self.amend(), "PAPER_POSITION_CHANGED")
        self.open = False
        self.current.side_effect = None
        self.tp = self.field("27715.25")
        self.sl = self.field("27697.75")
        self.sl.GetValuePattern().SetValue = Mock()
        self.assertEqual(self.amend(), "POSITION_EDITOR_PRICE_READBACK_MISMATCH")
        self.confirm.GetInvokePattern().Invoke.assert_not_called()
        self.discard.GetInvokePattern().Invoke.assert_called_once()

    def test_never_discards_after_uncertain_confirm(self):
        self.confirm.GetInvokePattern().Invoke.side_effect = RuntimeError("outcome unknown")
        self.assertEqual(self.amend(), "POSITION_EDITOR_SUBMISSION_UNCERTAIN")
        self.confirm.GetInvokePattern().Invoke.assert_called_once()
        self.discard.GetInvokePattern().Invoke.assert_not_called()

    def test_reacquires_after_transient_com_error_and_can_submit_without_runtime_id(self):
        class COMError(RuntimeError):
            pass

        transient = True

        def walk(parent, **kwargs):
            nonlocal transient
            if self.open and parent is self.panel and transient:
                transient = False
                raise COMError("cached element invalid")
            return self.walk(parent, **kwargs)

        self.reader._walk.side_effect = walk
        self.discard.GetRuntimeId = Mock(side_effect=COMError("runtime identity unavailable"))
        self.assertEqual(self.amend(.2), SUBMITTED)
        self.confirm.GetInvokePattern().Invoke.assert_called_once()
        self.discard.GetInvokePattern().Invoke.assert_not_called()

    def test_retries_discovering_panel_after_transient_accessibility_error(self):
        class COMError(RuntimeError):
            pass

        with patch("paper_bracket_editor._trading_panel", side_effect=(COMError("rebuilt"), self.panel)):
            self.assertEqual(self.amend(), SUBMITTED)
        self.protect.GetInvokePattern().Invoke.assert_called_once()
        self.confirm.GetInvokePattern().Invoke.assert_called_once()


if __name__ == "__main__":
    unittest.main()
