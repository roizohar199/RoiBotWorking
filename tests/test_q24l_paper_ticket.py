"""Focused fixtures for the isolated TradingView Paper limit ticket."""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from position_guard import AccountView
from post_entry_verification import WorkingOrderEvidence
from q24l_paper_ticket import (
    CANCEL_SUBMITTED, CANCEL_UNCERTAIN, DISPATCH_UNCERTAIN, SUBMITTED, PaperLimitTicket,
)


class NativeNode:
    def __init__(self, name, role, *children, automation_id="", value=None, state=None):
        self.Name = name
        self.ControlTypeName = role
        self.AutomationId = automation_id
        self.children = children
        self.IsEnabled = True
        self.parent = None
        self.invoke = Mock()
        self.toggle = None
        self.edit = None
        self.selection = None
        for child in children:
            child.parent = self
        if value is not None:
            self.edit = SimpleNamespace(Value=value, IsReadOnly=False)
            self.edit.SetValue = Mock(side_effect=lambda proposed, **_: setattr(self.edit, "Value", proposed))
        if state is not None:
            self.toggle = SimpleNamespace(ToggleState=state)
            self.toggle.Toggle = Mock(side_effect=lambda **_: setattr(self.toggle, "ToggleState", 1 - self.toggle.ToggleState))
        if role == "TabItemControl":
            self.selection = SimpleNamespace(IsSelected=False)
            self.selection.Select = Mock(side_effect=lambda: setattr(self.selection, "IsSelected", True))

    def GetInvokePattern(self):
        return SimpleNamespace(Invoke=self.invoke)

    def GetValuePattern(self):
        return self.edit

    def GetTogglePattern(self):
        return self.toggle

    def GetSelectionItemPattern(self):
        return self.selection

    def GetParentControl(self):
        return self.parent

    def GetRuntimeId(self):
        return [1, id(self)]


def walk(node, *, skip_tables=False, **_):
    yield node
    if skip_tables and node.ControlTypeName in ("TableControl", "DataGridControl"):
        return
    for child in node.children:
        yield from walk(child, skip_tables=skip_tables)


class PaperLimitTicketTests(unittest.TestCase):
    LIMIT = Decimal("27800.25")

    def setUp(self):
        self.account = "test-paper"
        self.limit_tab = NativeNode("Limit", "TabItemControl", automation_id="Limit")
        self.price = NativeNode("", "EditControl", value="27800.00")
        self.qty = NativeNode("Units", "EditControl", automation_id="quantity-field", value="2")
        self.tp_toggle = NativeNode("", "ButtonControl", state=0)
        self.tp_unit = NativeNode("Take profit ticks", "ButtonControl")
        self.tp = NativeNode("", "EditControl", value="40")
        self.sl_toggle = NativeNode("", "CheckBoxControl", state=0)
        self.sl_unit = NativeNode("Stop loss ticks", "ButtonControl")
        self.sl = NativeNode("", "EditControl", value="30")
        self.buy = NativeNode("Buy 27,800.00", "ButtonControl")
        self.sell = NativeNode("Sell 27,799.75", "ButtonControl")
        self.dispatch = NativeNode("Buy 1 NQZ2026 @ 27,800.25 LIMIT", "ButtonControl")
        self.ticket = NativeNode(
            "Order ticket", "GroupControl", self.buy, self.sell, self.limit_tab,
            NativeNode("Price", "TextControl"), self.price, self.qty,
            NativeNode("Exits", "ButtonControl"), self.tp_toggle, self.tp_unit, self.tp,
            self.sl_toggle, self.sl_unit, self.sl, self.dispatch,
        )
        self.contract_title = NativeNode("NQZ2026", "TextControl")
        self.panel = NativeNode("Trading panel", "GroupControl", self.contract_title, self.ticket)
        self.document = NativeNode("chart", "DocumentControl", self.panel)
        self.reader = Mock()
        self.reader._visible.return_value = True
        self.reader._has_layout.return_value = True
        self.reader._walk.side_effect = walk
        self.reader.document = self.document
        self.reader.broker_control = NativeNode("Paper Trading", "ButtonControl")
        self.reader.binding = {
            "paper_only": True, "accounts": [{"account": self.account, "broker": "Paper Trading"}],
        }
        self.reader.cfg = {"position_guard": self.reader.binding}
        self.reader.read.return_value = AccountView(
            10, self.account, "Paper Trading", position="flat", working_orders=0,
            foreground=True, page_ok=True, account_type="paper",
        )
        self.now = 10
        self.clock = Mock(side_effect=lambda: self.now)
        self.adapter = PaperLimitTicket(self.reader, self.account, "NQZ2026",
                                        clock=self.clock, sleep=self.advance)
        self.admission = Mock(return_value=True)
        self.before = Mock()

    def advance(self, seconds):
        self.now += seconds

    def submit(self, side="buy", expires_at=None, *, on_ticket_event=None):
        return self.adapter.submit(side, self.LIMIT, admission=self.admission,
                                   before_dispatch=self.before, expires_at=expires_at,
                                   on_ticket_event=on_ticket_event)

    def gtd_controls(self, *, selected="GTD"):
        settings = NativeNode("Extra settings", "ButtonControl")
        mode = NativeNode("Time in force", "ComboBoxControl", automation_id="duration-select-input", value=selected)
        date = NativeNode("YYYY-MM-DD", "EditControl", value="2026-11-18")
        clock = NativeNode("", "ComboBoxControl", value="16:30")
        self.ticket.children = (*self.ticket.children[:-1], settings, NativeNode("Time in force", "TextControl"),
                                mode, date, NativeNode("", "GroupControl", clock), self.ticket.children[-1])
        return mode, date, clock

    def lazy_ticket(self, *, closed=True, duplicate=False):
        self.adapter.open_on_demand = True
        close = NativeNode("Close button", "ButtonControl")
        header = NativeNode("", "GroupControl", self.contract_title, close)
        self.panel.children = (header, self.ticket)
        header.parent = self.panel
        opener = NativeNode("Trade", "ButtonControl")
        buttons = (opener, NativeNode("Trade", "ButtonControl")) if duplicate else (opener,)
        toolbar = NativeNode(
            "", "ToolBarControl", *buttons, NativeNode("Symbol search", "ButtonControl",
                                                      automation_id="header-toolbar-symbol-search"),
            NativeNode("Layout setup", "ButtonControl", automation_id="header-toolbar-layouts"),
            NativeNode("Settings", "ButtonControl", automation_id="header-toolbar-properties"),
        )
        self.document.children = (toolbar,) if closed else (toolbar, self.panel)
        toolbar.parent = self.document
        opener.invoke.side_effect = lambda **_: setattr(self.document, "children", (toolbar, self.panel))
        close.invoke.side_effect = lambda **_: setattr(self.document, "children", (toolbar,))
        return opener, close

    def test_lazy_opens_exact_limit_gtd_then_closes_only_its_own_ticket_after_dispatch(self):
        opener, close = self.lazy_ticket()
        _, date, clock = self.gtd_controls()
        expiry = datetime(2026, 11, 19, 16, 32, tzinfo=timezone(timedelta(hours=2)))
        calls = []
        open_ticket = opener.invoke.side_effect
        close_ticket = close.invoke.side_effect

        def open_draft(**kwargs):
            calls.append("open")
            open_ticket(**kwargs)

        def dispatch(**_):
            calls.append("dispatch")
            self.reader.read.return_value = replace(self.reader.read.return_value, position="open", working_orders=2)

        def close_draft(**kwargs):
            calls.append("close")
            close_ticket(**kwargs)

        opener.invoke.side_effect = open_draft
        self.dispatch.invoke.side_effect = dispatch
        close.invoke.side_effect = close_draft
        self.before.side_effect = lambda: calls.append("commit")
        receipts = []

        def collect(event, **fields):
            calls.append(event)
            receipts.append(fields)

        self.assertEqual(self.submit(expires_at=expiry, on_ticket_event=collect), SUBMITTED)
        self.assertEqual(calls, ["open", "commit", "dispatch", "close", "native_ticket_open",
                                 "native_ticket_staged", "native_ticket_dispatch", "native_ticket_close"])
        self.assertEqual([details["outcome"] for details in receipts], ["verified", "verified", "invoked", "verified"])
        self.assertEqual({key: receipts[1][key] for key in ("order_type", "quantity", "limit_price", "time_in_force",
                                                           "expires_at_local", "staged_target_ticks", "staged_stop_ticks")},
                         {"order_type": "limit", "quantity": 1, "limit_price": str(self.LIMIT), "time_in_force": "GTD",
                          "expires_at_local": expiry.isoformat(), "staged_target_ticks": 410, "staged_stop_ticks": 80})
        self.assertEqual((date.edit.Value, clock.edit.Value), ("2026-11-19", "16:32"))

    def test_native_close_invocation_requires_observed_closed_dock(self):
        _, close = self.lazy_ticket()
        close.invoke.side_effect = None
        receipts = Mock()
        self.assertEqual(self.submit(on_ticket_event=receipts), SUBMITTED)
        close.invoke.assert_called_once()
        self.assertEqual(receipts.call_args.args, ("native_ticket_close",))
        self.assertEqual(receipts.call_args.kwargs["outcome"], "unverified")
        self.assertEqual(receipts.call_args.kwargs["reason"], "closed_dock_unverified")
        self.dispatch.invoke.assert_called_once()

    def test_receipt_write_failure_does_not_replace_native_submission_result(self):
        _, close = self.lazy_ticket()
        receipts = Mock(side_effect=OSError("receipt unavailable"))
        self.assertEqual(self.submit(on_ticket_event=receipts), SUBMITTED)
        self.assertEqual(receipts.call_count, 4)
        self.dispatch.invoke.assert_called_once()
        close.invoke.assert_called_once()

    def test_dirty_or_stale_scope_before_native_open_does_not_invoke_trade(self):
        opener, close = self.lazy_ticket()
        self.admission.side_effect = [True, False]
        self.assertEqual(self.submit(), "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED")
        opener.invoke.assert_not_called()
        close.invoke.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_closed_dock_accessibility_placeholder_can_open(self):
        opener, close = self.lazy_ticket()
        placeholder = NativeNode("Trading panel", "GroupControl")
        placeholder.ClassName = "layout__area--tradingpanel rootContainer-wspftEtf hidden-wspftEtf"
        self.document.children += (placeholder,)
        self.assertEqual(self.submit(), SUBMITTED)
        opener.invoke.assert_called_once()
        close.invoke.assert_called_once()

    def test_retries_transient_dock_read_before_opening(self):
        opener, _ = self.lazy_ticket()
        read = self.adapter._ticket_nodes

        class COMError(Exception):
            pass

        first = True

        def read_dock():
            nonlocal first
            if first:
                first = False
                raise COMError("Chrome replaced the node during the scan")
            return read()

        self.adapter._ticket_nodes = read_dock
        self.assertEqual(self.submit(), SUBMITTED)
        opener.invoke.assert_called_once()
        self.dispatch.invoke.assert_called_once()

    def test_ambiguous_chart_opener_or_existing_unknown_panel_does_not_toggle(self):
        opener, _ = self.lazy_ticket(duplicate=True)
        self.assertEqual(self.submit(), "TICKET_TRADE_OPENER_UNVERIFIED")
        opener.invoke.assert_not_called()
        opener, _ = self.lazy_ticket(closed=False)
        self.contract_title.Name = "NQH2027"
        self.assertEqual(self.submit(), "TICKET_TRADE_OPENER_UNVERIFIED")
        opener.invoke.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_existing_ticket_is_submitted_without_opening_or_closing_it(self):
        opener, close = self.lazy_ticket(closed=False)
        self.assertEqual(self.submit(), SUBMITTED)
        opener.invoke.assert_not_called()
        close.invoke.assert_not_called()
        self.dispatch.invoke.assert_called_once()

    def test_rejected_lazy_staging_cleans_up_and_never_submits(self):
        opener, close = self.lazy_ticket()
        self.gtd_controls(selected="Day")
        expiry = datetime(2026, 11, 19, 14, 32, tzinfo=timezone.utc)
        self.assertEqual(self.submit(expires_at=expiry), "TICKET_NATIVE_GTD_DRAFT_UNVERIFIED")
        opener.invoke.assert_called_once()
        close.invoke.assert_called_once()
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_replaced_ticket_is_never_closed_by_old_attempt(self):
        _, close = self.lazy_ticket()

        def replaced(**_):
            self.ticket.GetRuntimeId = lambda: [2, id(self.ticket)]

        self.dispatch.invoke.side_effect = replaced
        self.assertEqual(self.submit(), SUBMITTED)
        close.invoke.assert_not_called()

    def test_preselected_gtd_stages_date_and_time_before_dispatch(self):
        mode, date, clock = self.gtd_controls()
        expiry = datetime(2026, 11, 19, 16, 32, tzinfo=timezone(timedelta(hours=2)))

        def before_dispatch():
            self.assertEqual((mode.edit.Value, date.edit.Value, clock.edit.Value),
                             ("GTD", "2026-11-19", "16:32"))
            self.dispatch.invoke.assert_not_called()

        self.before.side_effect = before_dispatch
        self.assertEqual(self.submit(expires_at=expiry), SUBMITTED)
        date.edit.SetValue.assert_called_once_with("2026-11-19", waitTime=.05)
        clock.edit.SetValue.assert_called_once_with("16:32", waitTime=.05)
        self.dispatch.invoke.assert_called_once()

    def test_gtd_is_refused_if_time_in_force_is_not_already_selected(self):
        _, date, clock = self.gtd_controls(selected="Day")
        expiry = datetime(2026, 11, 19, 14, 32, tzinfo=timezone.utc)
        self.assertEqual(self.submit(expires_at=expiry), "TICKET_NATIVE_GTD_DRAFT_UNVERIFIED")
        date.edit.SetValue.assert_not_called()
        clock.edit.SetValue.assert_not_called()
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_gtd_must_survive_final_scope_check(self):
        _, _, clock = self.gtd_controls()
        expiry = datetime(2026, 11, 19, 14, 32, tzinfo=timezone.utc)

        def admission():
            if self.admission.call_count == 2:
                clock.edit.Value = "14:33"
            return True

        self.admission.side_effect = admission
        self.assertEqual(self.submit(expires_at=expiry), "TICKET_NATIVE_GTD_FINAL_READBACK_MISMATCH")
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_ambiguous_gtd_time_controls_never_dispatch(self):
        _, _, clock = self.gtd_controls()
        decoy = NativeNode("", "ComboBoxControl", value="16:33")
        self.ticket.children = (*self.ticket.children[:-1], decoy, self.ticket.children[-1])
        expiry = datetime(2026, 11, 19, 14, 32, tzinfo=timezone.utc)
        self.assertEqual(self.submit(expires_at=expiry), "TICKET_NATIVE_GTD_DRAFT_UNVERIFIED")
        clock.edit.SetValue.assert_not_called()
        decoy.edit.SetValue.assert_not_called()
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_gtd_expiry_requires_aware_whole_minute(self):
        for expiry in (datetime(2026, 11, 19, 16, 32),
                       datetime(2026, 11, 19, 16, 32, second=2, tzinfo=timezone.utc)):
            self.assertEqual(self.submit(expires_at=expiry), "TICKET_NATIVE_GTD_INVALID_EXPIRATION")
        self.buy.invoke.assert_not_called()
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_default_order_leaves_expanded_time_in_force_draft_unchanged(self):
        _, date, clock = self.gtd_controls()
        self.assertEqual(self.submit(), SUBMITTED)
        date.edit.SetValue.assert_not_called()
        clock.edit.SetValue.assert_not_called()

    def test_paper_ticket_sets_quantity_and_ticks_and_submits_once_after_durable_callback(self):
        calls = []
        self.before.side_effect = lambda: calls.append("durably marked")
        self.dispatch.invoke.side_effect = lambda **_: calls.append("native limit")
        self.assertEqual(self.submit(), SUBMITTED)
        self.assertEqual(self.price.edit.Value, "27800.25")
        self.assertEqual(self.qty.edit.Value, "1")
        self.assertEqual(self.tp.edit.Value, "410")
        self.assertEqual(self.sl.edit.Value, "80")
        self.assertEqual(self.tp_toggle.toggle.ToggleState, 1)
        self.assertEqual(self.sl_toggle.toggle.ToggleState, 1)
        self.assertEqual(calls, ["durably marked", "native limit"])
        self.limit_tab.selection.Select.assert_called_once()

    def test_short_absolute_bracket_fields_are_derived_from_limit_reference(self):
        self.tp_unit.Name = "Take profit price"
        self.sl_unit.Name = "Stop loss price"
        self.dispatch.Name = "Sell 1 NQZ2026 @ 27,800.25 LIMIT"
        self.assertEqual(self.submit("sell"), SUBMITTED)
        self.assertEqual(self.tp.edit.Value, "27697.75")
        self.assertEqual(self.sl.edit.Value, "27820.25")
        self.buy.invoke.assert_not_called()
        self.sell.invoke.assert_called_once()

    def test_second_flat_read_fails_if_account_scope_changes_mid_draft(self):
        confirmed = self.reader.read.return_value
        self.reader.read.side_effect = [confirmed, replace(confirmed, broker="Tradovate")]
        self.assertEqual(self.submit(), "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED")
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_market_caption_or_clamped_bracket_cannot_dispatch(self):
        self.dispatch.Name = "Buy 1 NQZ2026 MARKET"
        self.assertEqual(self.submit(), "TICKET_FINAL_READBACK_MISMATCH")
        self.dispatch.Name = "Buy 1 NQZ2026 @ 27,800.25 LIMIT"
        self.sl.edit.Value = "30"
        self.sl.edit.SetValue.side_effect = None
        self.assertEqual(self.submit(), "TICKET_FINAL_READBACK_MISMATCH")
        self.before.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_flat_page_and_native_paper_required_before_any_ticket_click(self):
        self.reader.broker_control.Name = "Tradovate"
        self.assertEqual(self.submit(), "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED")
        self.buy.invoke.assert_not_called()
        self.dispatch.invoke.assert_not_called()

    def test_non_paper_configuration_cannot_even_construct_adapter(self):
        self.reader.binding["accounts"].append({"account": "other", "broker": "Tradovate"})
        with self.assertRaises(ValueError):
            PaperLimitTicket(self.reader, self.account, "NQZ2026")

    def test_failed_durable_callback_never_invokes(self):
        self.before.side_effect = RuntimeError("durable write failed")
        self.assertEqual(self.submit(), "TICKET_PRE_DISPATCH_RUNTIMEERROR")
        self.dispatch.invoke.assert_not_called()

    def test_submit_error_after_invocation_is_uncertain_without_second_click(self):
        self.dispatch.invoke.side_effect = RuntimeError("broker response unknown")
        self.assertEqual(self.submit(), DISPATCH_UNCERTAIN)
        self.before.assert_called_once()
        self.dispatch.invoke.assert_called_once()

    def pending(self, *, duplicate_id=False, foreign=False):
        parent = WorkingOrderEvidence("NQZ2026", "buy", 1, "limit", "working", "3806121023", self.LIMIT)
        cancel = NativeNode("Cancel", "ButtonControl")
        cancel_all = NativeNode("Cancel all", "ButtonControl")
        native_id = NativeNode(parent.order_id, "CustomControl")
        row = NativeNode("parent", "DataItemControl", native_id, cancel)
        foreign_cancel = NativeNode("Cancel", "ButtonControl")
        other_id = NativeNode(parent.order_id if duplicate_id else "3806121024", "CustomControl")
        other = NativeNode("other", "DataItemControl", other_id, foreign_cancel)
        table = NativeNode("Orders", "DataGridControl", row, other)
        header = NativeNode("Order ID", "HeaderItemControl", automation_id="id")
        header.GetGridItemPattern = lambda: SimpleNamespace(Column=0)
        table.GetGridPattern = lambda: SimpleNamespace(
            RowCount=2, ColumnCount=1, GetItem=lambda index, column: [native_id, other_id][index],
        )
        table.GetTablePattern = lambda: SimpleNamespace(GetColumnHeaders=lambda: [header])
        self.reader.manager = NativeNode("Account manager", "GroupControl", table, cancel_all)
        self.reader.read.return_value = replace(
            self.reader.read.return_value, working_orders=3,
            working_order_evidence=(parent, replace(parent, order_id="3806121024")) if foreign else (parent,),
        )
        return parent, cancel, cancel_all, foreign_cancel

    def test_cancel_only_frozen_parent_with_inactive_children_count(self):
        parent, cancel, cancel_all, other = self.pending()
        self.assertEqual(self.adapter.cancel(parent, before_cancel=self.before), CANCEL_SUBMITTED)
        for item in cancel_all, other:
            item.invoke.assert_not_called()
        self.before.assert_called_once()
        cancel.invoke.assert_called_once()
        self.assertEqual([call.args[0] for call in self.reader._select_account_tab.call_args_list],
                         ["orders", "orderstatus-working", "positions"])

    def test_ambiguous_native_cancel_id_or_foreign_working_order_fails_closed(self):
        parent, cancel, _, _ = self.pending(duplicate_id=True)
        self.assertEqual(self.adapter.cancel(parent, before_cancel=self.before), "CANCEL_EXACT_ROW_ACTION_UNVERIFIED")
        cancel.invoke.assert_not_called()
        parent, cancel, _, _ = self.pending(foreign=True)
        self.assertEqual(self.adapter.cancel(parent, before_cancel=self.before), "CANCEL_EXACT_PARENT_UNVERIFIED")
        cancel.invoke.assert_not_called()
        self.before.assert_not_called()

    def test_fill_during_cancel_verification_or_durable_failure_never_invokes_cancel(self):
        parent, cancel, _, _ = self.pending()
        pending = self.reader.read.return_value
        self.reader.read.side_effect = [
            pending, pending, replace(pending, position="open", working_orders=2, working_order_evidence=()), pending,
        ]
        self.assertEqual(self.adapter.cancel(parent, before_cancel=self.before), "CANCEL_EXACT_PARENT_UNVERIFIED")
        self.reader.read.side_effect = None
        self.before.side_effect = RuntimeError("durable write failed")
        self.assertEqual(self.adapter.cancel(parent, before_cancel=self.before), "CANCEL_PRE_DISPATCH_RUNTIMEERROR")
        cancel.invoke.assert_not_called()

    def test_cancel_error_after_invocation_is_reconciliation_only(self):
        parent, cancel, _, _ = self.pending()
        cancel.invoke.side_effect = RuntimeError("broker response unknown")
        self.assertEqual(self.adapter.cancel(parent, before_cancel=self.before), CANCEL_UNCERTAIN)
        cancel.invoke.assert_called_once()


if __name__ == "__main__":
    unittest.main()
