"""Synthetic accessibility fixtures for editing a verified working leg."""

import unittest
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from post_entry_verification import PaperStopAdjustment, PositionEvidence, WorkingOrderEvidence
from tradovate_bracket_editor import SUBMITTED, amend_tradovate_stop, edit_tradovate_working_order


class TradovateBracketEditorTests(unittest.TestCase):
    def setUp(self):
        self.stop = WorkingOrderEvidence("NQZ6", "buy", 1, "stop", "working", "10021",
                                         stop_price=Decimal("27698.25"))
        self.target = WorkingOrderEvidence("NQZ6", "buy", 1, "limit", "working", "10022",
                                           limit_price=Decimal("27680.75"))
        self.reader = Mock()
        self.reader.document = object()
        self.reader.manager = object()
        self.reader.broker_control = SimpleNamespace(Name="Tradovate")
        self.reader._has_layout.return_value = True
        self.reader._visible.return_value = True
        self.reader._select_account_tab.return_value = True
        self.reader._walk.side_effect = self.walk
        self.status = Mock(return_value=True)
        self.panel = self.node("Trading panel", "GroupControl")
        self.title = self.node("Modify order", "TextControl")
        self.symbol = self.node("NQZ6", "TextControl")
        self.side = self.node("Buy", "RadioButtonControl", selected=True)
        self.type = self.node("Stop", "TabItemControl", selected=True)
        self.quantity = self.field("Units", "1")
        self.price = self.field("Stop price", "27698.25")
        self.confirm = self.button("Modify")
        self.extra_nodes = []
        self.open = False
        self.header = self.node("Order ID", "HeaderItemControl")
        self.header.GetGridItemPattern = lambda: SimpleNamespace(Column=0)
        self.cells = []
        for leg in (self.stop, self.target):
            row = self.node("Working order", "DataItemControl")
            row.modify = self.button("Modify order\u2026", effect=self.open_editor)
            cell = self.node(leg.order_id, "DataItemControl")
            cell.GetParentControl = lambda row=row: row
            self.cells.append(cell)
        self.table = self.node("Orders", "TableControl")
        self.table.GetTablePattern = lambda: SimpleNamespace(GetColumnHeaders=lambda: (self.header,))
        self.table.GetGridPattern = lambda: SimpleNamespace(RowCount=len(self.cells),
                                                           GetItem=lambda row, column: self.cells[row])
        self.orders = (self.stop, self.target)

    @staticmethod
    def node(name, role, selected=False):
        return SimpleNamespace(Name=name, ControlTypeName=role, IsEnabled=True, AutomationId="",
                               GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=selected))

    def button(self, name, effect=None):
        control = self.node(name, "ButtonControl")
        control.action = Mock(side_effect=effect)
        control.GetInvokePattern = lambda: SimpleNamespace(Invoke=control.action)
        control.GetRuntimeId = lambda: [1, id(control)]
        return control

    def field(self, name, value):
        control = self.node(name, "EditControl")
        pattern = SimpleNamespace(Value=value, IsReadOnly=False)
        pattern.SetValue = Mock(side_effect=lambda value, **_: setattr(pattern, "Value", value))
        control.GetValuePattern = lambda: pattern
        return control

    def open_editor(self, **_):
        self.open = True

    def walk(self, node, **_):
        if node is self.reader.document:
            return iter((self.panel,))
        if node is self.reader.manager:
            return iter((self.table,))
        if node is self.panel:
            return iter((self.title, self.symbol, self.side, self.type, self.quantity, self.price, self.confirm,
                         *self.extra_nodes) if self.open else ())
        return iter((node.modify,))

    def edit(self, leg=None, desired=Decimal("27699.50")):
        with patch("tradovate_bracket_editor.read_working_order_evidence", return_value=self.orders), \
             patch("tradovate_bracket_editor._EDITOR_TIMEOUT", 0):
            return edit_tradovate_working_order(self.reader, leg or self.stop, desired, self.status)

    def test_modifies_exact_stop_by_order_id_and_submits_once(self):
        self.assertEqual(self.edit(), SUBMITTED)
        self.assertEqual(self.price.GetValuePattern().Value, "27699.50")
        self.cells[0].GetParentControl().modify.action.assert_called_once()
        self.cells[1].GetParentControl().modify.action.assert_not_called()
        self.confirm.action.assert_called_once()

    def test_modifies_limit_price_without_touching_stop(self):
        self.type.Name = "Limit"
        self.price = self.field("Limit price", "27680.75")

        self.assertEqual(self.edit(self.target, Decimal("27682.00")), SUBMITTED)
        self.assertEqual(self.price.GetValuePattern().Value, "27682.00")
        self.cells[0].GetParentControl().modify.action.assert_not_called()
        self.cells[1].GetParentControl().modify.action.assert_called_once()
        self.confirm.action.assert_called_once()

    def test_refuses_same_order_id_with_changed_working_evidence(self):
        self.orders = (replace(self.stop, stop_price=Decimal("27699.00")), self.target)

        self.assertEqual(self.edit(), "TRADOVATE_WORKING_ORDER_UNVERIFIED")
        self.cells[0].GetParentControl().modify.action.assert_not_called()
        self.confirm.action.assert_not_called()

    def test_refuses_ambiguous_ticket_fields_before_writing(self):
        self.extra_nodes.append(self.field("Stop price", "27698.25"))

        self.assertEqual(self.edit(), "TRADOVATE_ORDER_ORIGINAL_PRICE_UNVERIFIED")
        self.price.GetValuePattern().SetValue.assert_not_called()
        self.confirm.action.assert_not_called()

    def test_refuses_provider_change_after_staging(self):
        def change_provider(value, **_):
            self.price.GetValuePattern().Value = value
            self.reader.broker_control.Name = "Paper Trading"

        self.price.GetValuePattern().SetValue.side_effect = change_provider

        self.assertEqual(self.edit(), "TRADOVATE_ORDER_ACCOUNT_OR_POSITION_CHANGED")
        self.confirm.action.assert_not_called()

    def test_uncertain_submit_is_never_retried(self):
        self.confirm.action.side_effect = RuntimeError("native result unknown")

        self.assertEqual(self.edit(), "POSITION_EDITOR_SUBMISSION_UNCERTAIN")
        self.confirm.action.assert_called_once()

    def dynamic(self, plan=None, *, orders_changes=None, positions_changes=None, deadline=12.0,
                opened_changes=None):
        plan = plan or PaperStopAdjustment(Decimal("27680.75"), Decimal("27690.00"))
        self.account_tab = "positions"
        opened = dict(page_ok=True, foreground=True, broker="Tradovate", account="native selected",
                      execution_contract="NQZ2026", position="open",
                      position_evidence=(PositionEvidence("NQZ6", "sell", 1, Decimal("27692.00")),),
                      working_order_evidence=self.orders, execution_quote=(Decimal("27686.75"), Decimal("27687.00")),
                      execution_quote_at=11.0)
        positions = SimpleNamespace(**(opened | (positions_changes or {})))
        orders = opened | {"position": "unknown", "position_evidence": None}

        def select_tab(tab):
            self.account_tab = tab
            return True

        def read(*, include_trade_details=False, **_):
            if self.account_tab == "positions":
                return positions
            return SimpleNamespace(**(orders | ((orders_changes or {}) if include_trade_details else {})))

        self.reader._select_account_tab.side_effect = select_tab
        self.reader.read.side_effect = read
        with (
            patch("tradovate_bracket_editor.read_working_order_evidence", return_value=self.orders),
            patch("tradovate_bracket_editor._EDITOR_TIMEOUT", 0),
            patch("tradovate_bracket_editor.time.monotonic", return_value=11.0),
        ):
            return amend_tradovate_stop(self.reader, SimpleNamespace(**(opened | (opened_changes or {}))),
                                        plan, deadline, contract_alias="NQZ6")

    def test_dynamic_changes_only_existing_stop_for_same_selected_account_without_classification(self):
        self.assertEqual(self.dynamic(), SUBMITTED)
        self.assertEqual(self.price.GetValuePattern().Value, "27690.00")
        self.cells[0].GetParentControl().modify.action.assert_called_once()
        self.cells[1].GetParentControl().modify.action.assert_not_called()
        self.confirm.action.assert_called_once()
        self.assertEqual(self.account_tab, "positions")

    def test_dynamic_accepts_full_symbol_in_editor_with_short_symbol_in_orders_grid(self):
        self.symbol.Name = "CME_MINI:NQZ2026"
        self.assertEqual(self.dynamic(), SUBMITTED)
        self.confirm.action.assert_called_once()

    def test_dynamic_wont_open_editor_without_fresh_usable_bid_ask_and_deadline(self):
        for changes, deadline in (({"execution_quote": None}, 12.0), ({"execution_quote_at": 10.24}, 12.0),
                                  ({"execution_quote_at": 11.1}, 12.0), ({}, 11.0)):
            with self.subTest(changes=changes, deadline=deadline):
                self.assertEqual(self.dynamic(positions_changes=changes, deadline=deadline),
                                 "TRADOVATE_ORDER_ACCOUNT_OR_POSITION_CHANGED")
        self.cells[0].GetParentControl().modify.action.assert_not_called()
        self.confirm.action.assert_not_called()

    def test_dynamic_wont_confirm_after_account_switch_or_target_identity_change(self):
        for changes in ({"account": "other selected"}, {"execution_contract": "MNQZ2026"}, {"foreground": False},
                        {"working_order_evidence": (self.stop, replace(self.target, order_id="10333"))},
                        {"execution_quote": (Decimal("27690.00"), Decimal("27690.25"))},
                        {"execution_quote": (Decimal("27680.50"), Decimal("27680.75"))},
                        {"execution_quote_at": 10.20}):
            with self.subTest(changes=changes):
                self.open = False
                self.price.GetValuePattern().Value = "27698.25"
                self.assertEqual(self.dynamic(orders_changes=changes),
                                 "TRADOVATE_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED")
        self.confirm.action.assert_not_called()

    def test_dynamic_rejects_target_change_stop_relaxation_and_wrong_contract(self):
        for plan in (PaperStopAdjustment(Decimal("27680.00"), Decimal("27690.00")),
                     PaperStopAdjustment(Decimal("27680.75"), Decimal("27700.00")),
                     PaperStopAdjustment(Decimal("27680.75"), Decimal("27680.75")),
                     PaperStopAdjustment(Decimal("27680.75"), Decimal("27688.10"))):
            with self.subTest(plan=plan):
                self.assertEqual(self.dynamic(plan), "TRADOVATE_DYNAMIC_STOP_PLAN_UNVERIFIED")
        self.assertEqual(self.dynamic(opened_changes={"execution_contract": "NQ1!"}),
                         "TRADOVATE_DYNAMIC_STOP_SCOPE_UNVERIFIED")
        self.cells[0].GetParentControl().modify.action.assert_not_called()
        self.confirm.action.assert_not_called()


if __name__ == "__main__":
    unittest.main()
