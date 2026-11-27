from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from position_guard import AccountView
from post_entry_verification import PositionEvidence, WorkingOrderEvidence, verify_post_entry
from q24l_paper_cutoff import (
    CLOSE_CONFIRMATION_REQUIRED,
    CLOSE_SUBMITTED,
    CLOSE_UNCERTAIN,
    PaperCutoffAttempt,
    PaperPositionCutoff,
)
from q24l_paper_snapshot import PAPER, PaperBaseline, PaperOrder, PaperOrderSnapshot, SnapshotUnverified


CUTOFF = 1795121820
CHILDREN = ("2001", "2002")


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


class Control:
    def __init__(self, name, kind, *children, layout=True, visible=True):
        self.Name = name
        self.ControlTypeName = kind
        self.children = children
        self.layout = layout
        self.visible = visible
        self.IsEnabled = True
        self.invoke = Mock(return_value=True)

    def GetInvokePattern(self):
        return SimpleNamespace(Invoke=self.invoke)


def walk(root, *, skip_tables=False, **_):
    yield root
    if skip_tables and root.ControlTypeName in ("TableControl", "DataGridControl"):
        return
    for child in root.children:
        yield from walk(child, skip_tables=skip_tables)


def positions_table(row, position):
    names = ("Symbol", "Side", "Quantity", "Avg fill price", "Take profit", "Stop loss")
    headers = []
    for index, name in enumerate(names):
        header = Control(name, "HeaderItemControl")
        header.GetGridItemPattern = Mock(return_value=SimpleNamespace(Column=index))
        headers.append(header)
    values = (
        f"CME_MINI:{position.contract}",
        "Long" if position.side == "buy" else "Short",
        str(position.quantity),
        str(position.fill_price),
        str(position.take_profit),
        str(position.stop_loss),
    )
    cells = tuple(Control(value, "DataItemControl") for value in values)
    table = Control("Positions", "DataGridControl", row)
    table.GetGridPattern = Mock(return_value=SimpleNamespace(
        RowCount=1, ColumnCount=len(names), GetItem=lambda _, column: cells[column]))
    table.GetTablePattern = Mock(return_value=SimpleNamespace(GetColumnHeaders=lambda: headers))
    return table


class PaperPositionCutoffTests(unittest.TestCase):
    def setUp(self):
        account = "test-paper"
        contract = "NQZ2026"
        self.view = AccountView(
            100, account, PAPER, position="open", working_orders=2, foreground=True, page_ok=True,
            account_type="paper", position_evidence=(
                PositionEvidence(contract, "buy", 1, Decimal("27742"), Decimal("27844.50"), Decimal("27722")),
            ),
        )
        self.parent = PaperOrder("1001", contract, "buy", 1, "limit", "filled", utc(CUTOFF - 121),
                                 limit_price=Decimal("27754"), fill_price=Decimal("27742"),
                                 closing_time=utc(CUTOFF - 120), commission_usd=Decimal("2.50"))
        self.baseline = PaperBaseline(account, contract, 42, utc(CUTOFF - 180), frozenset(("99",)))
        pos = self.view.position_evidence[0]
        self.children = (
            PaperOrder(CHILDREN[0], contract, "sell", 1, "take profit", "working", self.parent.closing_time,
                       limit_price=pos.take_profit),
            PaperOrder(CHILDREN[1], contract, "sell", 1, "stop loss", "working", self.parent.closing_time,
                       stop_price=pos.stop_loss),
        )
        old = replace(self.parent, order_id="100", placing_time=utc(CUTOFF - 700), closing_time=utc(CUTOFF - 699))
        self.inventory = PaperOrderSnapshot(account, contract, 42, utc(CUTOFF), "orders",
                                            (old, self.parent, *self.children))
        self.proof = verify_post_entry(
            self.view.position_evidence,
            (WorkingOrderEvidence(contract, "sell", 1, "take profit", "working", CHILDREN[0],
                                  limit_price=pos.take_profit),
             WorkingOrderEvidence(contract, "sell", 1, "stop loss", "working", CHILDREN[1],
                                  stop_price=pos.stop_loss)),
            contract=contract, side="buy", expected_tp_ticks=410, expected_sl_ticks=80, broker=PAPER,
        )
        self.close_button = Control("Close", "ButtonControl", visible=False)
        self.unrelated_close_button = Control("Close", "ButtonControl")
        self.row = Control("CME_MINI:NQZ2026 Long 1 27,742.00 27,844.50 27,722.00 Close",
                           "DataItemControl", self.close_button)
        self.table = positions_table(self.row, pos)
        self.manager = Control("Account Manager", "GroupControl", self.table, self.unrelated_close_button)
        self.document = Control("Chart", "DocumentControl", self.manager)
        reader = Mock()
        reader.manager = self.manager
        reader.document = self.document
        reader.binding = {"paper_only": True, "accounts": [{"account": account, "broker": PAPER}]}
        reader.cfg = {"position_guard": reader.binding}
        reader._walk.side_effect = walk
        reader._visible.side_effect = lambda node: node.visible
        reader._has_layout.side_effect = lambda node: node.layout
        self.snapshot = Mock(account=account, contract=contract, reader=reader, window_id=42)
        self.snapshot.protected.return_value = self.view, self.proof
        self.snapshot.orders.return_value = self.inventory
        self.snapshot._selected.return_value = True
        self.snapshot._account_view.return_value = self.view
        self.wall = Mock(return_value=CUTOFF)
        self.durable = Mock()
        self.cutoff = PaperPositionCutoff(self.snapshot, wall=self.wall)

    def close(self, **settings):
        args = dict(expected_child_ids=CHILDREN, cutoff_at=CUTOFF, before_close=self.durable)
        args.update(settings)
        return self.cutoff.close(self.baseline, self.parent, **args)

    def test_invokes_exact_row_only_after_durable_callback_and_second_bracket_read(self):
        steps = []
        self.snapshot.protected.side_effect = lambda *_, **__: (
            steps.append("verified") or (self.view, self.proof))
        self.durable.side_effect = lambda attempt: steps.append("durable")
        self.close_button.invoke.side_effect = lambda **_: steps.append("close")
        self.assertEqual(self.close(), CLOSE_SUBMITTED)
        self.assertEqual(steps, ["verified", "durable", "verified", "close"])
        receipt, = self.durable.call_args.args
        self.assertIsInstance(receipt, PaperCutoffAttempt)
        self.assertEqual(receipt.excluded_ids, frozenset({"100", "1001", *CHILDREN}))
        self.assertEqual(receipt.journal_fields()["close_intent_recorded_at_utc"], utc(CUTOFF).isoformat())
        self.snapshot.orders.assert_called_once_with()
        self.assertEqual(self.snapshot.protected.call_count, 2)
        for call in self.snapshot.protected.call_args_list:
            self.assertEqual(call.args, (self.baseline, self.parent))
            self.assertEqual(call.kwargs["expected_child_ids"], frozenset(CHILDREN))
        self.unrelated_close_button.invoke.assert_not_called()
        self.assertEqual(self.close(), "CUTOFF_CLOSE_ALREADY_ATTEMPTED")
        self.close_button.invoke.assert_called_once()

    def test_early_or_subminute_cutoff_never_touches_snapshot_or_action(self):
        self.wall.return_value = CUTOFF - .01
        self.assertEqual(self.close(), "CUTOFF_CLOSE_NOT_DUE")
        self.assertEqual(self.close(cutoff_at=CUTOFF + 1), "CUTOFF_CLOSE_INVALID_REQUEST")
        self.snapshot.protected.assert_not_called()
        self.durable.assert_not_called()
        self.close_button.invoke.assert_not_called()

    def test_cutoff_is_rechecked_after_durable_callback(self):
        self.wall.side_effect = (CUTOFF, CUTOFF, CUTOFF - .01)
        self.assertEqual(self.close(), "CUTOFF_CLOSE_NOT_DUE")
        self.durable.assert_called_once()
        self.close_button.invoke.assert_not_called()

    def test_past_action_window_refuses_before_any_native_reads(self):
        self.wall.return_value = CUTOFF + 15
        self.assertEqual(self.close(), "CUTOFF_CLOSE_ACTION_WINDOW_EXPIRED")
        self.snapshot.protected.assert_not_called()

    def test_long_preflight_expires_before_durable_callback(self):
        self.wall.side_effect = (CUTOFF, CUTOFF + 15)
        self.assertEqual(self.close(), "CUTOFF_CLOSE_ACTION_WINDOW_EXPIRED")
        self.durable.assert_not_called()
        self.close_button.invoke.assert_not_called()

    def test_broker_change_or_replaced_child_after_commit_refuses(self):
        changed = replace(self.proof, stop=replace(self.proof.stop, order_id="2011"))
        for unavailable in (SnapshotUnverified("Paper account changed"), (self.view, changed)):
            self.snapshot.protected.side_effect = [(self.view, self.proof), unavailable]
            self.assertEqual(self.close(), "CUTOFF_CLOSE_OWNERSHIP_UNVERIFIED")
        self.close_button.invoke.assert_not_called()

    def test_same_symbol_different_native_fill_or_quantity_lacks_row_authority(self):
        for revision in ({"fill_price": Decimal("27741")}, {"quantity": 2}):
            replacement = positions_table(self.row, replace(self.proof.position, **revision))
            self.manager.children = (replacement, self.unrelated_close_button)
            self.assertEqual(self.close(), "CUTOFF_CLOSE_EXACT_ROW_ACTION_UNVERIFIED")
        self.durable.assert_not_called()
        self.close_button.invoke.assert_not_called()
        self.unrelated_close_button.invoke.assert_not_called()

    def test_multiple_row_actions_are_ambiguous_even_with_a_single_position(self):
        self.row.children = (self.close_button, Control("Close", "ButtonControl"))
        self.assertEqual(self.close(), "CUTOFF_CLOSE_EXACT_ROW_ACTION_UNVERIFIED")
        self.durable.assert_not_called()
        self.close_button.invoke.assert_not_called()

    def test_latest_positions_recheck_rejects_flat_or_missing_protection(self):
        for revision in ({"position": "flat"}, {"working_orders": 1}):
            self.snapshot._account_view.return_value = replace(self.view, **revision)
            self.assertEqual(self.close(), "CUTOFF_CLOSE_POSITION_CHANGED")
        self.close_button.invoke.assert_not_called()

    def test_debug_or_trade_account_binding_is_refused(self):
        binding = self.snapshot.reader.binding
        binding["accounts"].append({"account": "real-account", "broker": "Tradovate"})
        with self.assertRaisesRegex(ValueError, "sole pinned Paper"):
            PaperPositionCutoff(self.snapshot)

    def test_invalid_ids_fail_before_any_native_reads(self):
        for ids in (("2001", "2001"), ("1001", "2002"), ("99", "2002"), ("x", "2002")):
            self.assertEqual(self.close(expected_child_ids=ids), "CUTOFF_CLOSE_INVALID_REQUEST")
        self.snapshot.protected.assert_not_called()
        self.close_button.invoke.assert_not_called()

    def test_existing_or_new_confirmation_is_never_invoked(self):
        confirm_action = Control("Close position", "ButtonControl")
        dialog = Control("Close position", "GroupControl", confirm_action)
        self.document.children = (self.manager, dialog)
        self.assertEqual(self.close(), "CUTOFF_CLOSE_EXISTING_CONFIRMATION")
        self.durable.assert_not_called()
        self.close_button.invoke.assert_not_called()
        self.document.children = (self.manager,)
        self.close_button.invoke.side_effect = lambda **_: setattr(self.document, "children", (self.manager, dialog))
        self.assertEqual(self.close(), CLOSE_CONFIRMATION_REQUIRED)
        self.assertEqual(self.close(), "CUTOFF_CLOSE_ALREADY_ATTEMPTED")
        confirm_action.invoke.assert_not_called()
        self.close_button.invoke.assert_called_once()

    def test_durable_failure_has_no_native_dispatch(self):
        self.durable.side_effect = OSError
        self.assertEqual(self.close(), "CUTOFF_CLOSE_PRE_DISPATCH_OSERROR")
        self.close_button.invoke.assert_not_called()

    def test_native_dispatch_error_is_uncertain_and_cannot_be_repeated(self):
        self.close_button.invoke.side_effect = OSError
        self.assertEqual(self.close(), CLOSE_UNCERTAIN)
        self.assertEqual(self.close(), "CUTOFF_CLOSE_ALREADY_ATTEMPTED")
        self.close_button.invoke.assert_called_once()

    def test_invalid_or_stale_full_orders_inventory_has_no_dispatch(self):
        for inventory in (replace(self.inventory, orders=self.children),
                          replace(self.inventory, window_id=7),
                          replace(self.inventory, observed_at=utc(CUTOFF - .1)),
                          replace(self.inventory, orders=(*self.inventory.orders, self.parent))):
            self.snapshot.orders.return_value = inventory
            self.assertEqual(self.close(), "CUTOFF_CLOSE_OWNERSHIP_UNVERIFIED")
        self.durable.assert_not_called()
        self.close_button.invoke.assert_not_called()

    def test_durable_callback_delay_expires_action_window(self):
        self.wall.side_effect = (CUTOFF, CUTOFF, CUTOFF + 15)
        self.assertEqual(self.close(), "CUTOFF_CLOSE_ACTION_WINDOW_EXPIRED")
        self.durable.assert_called_once()
        self.close_button.invoke.assert_not_called()


class PaperCutoffReconciliationTests(unittest.TestCase):
    def setUp(self):
        account = "test-paper"
        contract = "NQZ2026"
        self.baseline = PaperBaseline(account, contract, 42, utc(CUTOFF - 180), frozenset(("99",)))
        self.parent = PaperOrder("1001", contract, "buy", 1, "limit", "filled", utc(CUTOFF - 121),
                                 limit_price=Decimal("27754"), fill_price=Decimal("27742"),
                                 closing_time=utc(CUTOFF - 120), commission_usd=Decimal("2.50"))
        self.children = (
            PaperOrder(CHILDREN[0], contract, "sell", 1, "take profit", "cancelled", self.parent.closing_time,
                       limit_price=Decimal("27844.50"), closing_time=utc(CUTOFF + 2)),
            PaperOrder(CHILDREN[1], contract, "sell", 1, "stop loss", "cancelled", self.parent.closing_time,
                       stop_price=Decimal("27722"), closing_time=utc(CUTOFF + 2)),
        )
        self.exit = PaperOrder("3001", contract, "sell", 1, "market", "filled", utc(CUTOFF + 1),
                               fill_price=Decimal("27750.25"), closing_time=utc(CUTOFF + 2),
                               commission_usd=Decimal("2.50"))
        self.attempt = PaperCutoffAttempt(account, contract, 42, self.parent.order_id, frozenset(CHILDREN),
                                          frozenset(("100", self.parent.order_id, *CHILDREN)),
                                          utc(CUTOFF + .1), utc(CUTOFF + .2), CUTOFF)
        self.flat = AccountView(100, account, PAPER, position="flat", working_orders=0, foreground=True,
                                page_ok=True, account_type="paper")
        self.history = PaperOrderSnapshot(account, contract, 42, utc(CUTOFF + 4), "history",
                                          (self.parent, self.exit, *self.children))
        reader = Mock()
        reader.binding = {"paper_only": True, "accounts": [{"account": account, "broker": PAPER}]}
        reader.cfg = {"position_guard": reader.binding}
        self.snapshot = Mock(account=account, contract=contract, reader=reader, window_id=42)
        self.cutoff = PaperPositionCutoff(self.snapshot)

    def reconcile(self, *, history=None, attempt=None, first=None, second=None):
        self.snapshot.positions.side_effect = (first or self.flat, second or replace(self.flat, observed_at=101))
        self.snapshot.orders.return_value = history or self.history
        return self.cutoff.reconcile(self.baseline, self.parent, attempt or self.attempt)

    def test_reports_native_market_fill_and_both_cancelled_children(self):
        proof = self.reconcile()
        self.assertEqual(proof.filled_exit, self.exit)
        self.assertEqual(proof.cancelled_children, self.children)
        self.assertEqual(proof.journal_fields()["exit_reason"], "strategy_time_cutoff")
        self.assertEqual(proof.journal_fields()["gross_pnl_usd"], "165.00")
        self.assertEqual(proof.journal_fields()["net_pnl_usd"], "160.00")
        self.assertEqual(proof.journal_fields()["cancelled_child_order_ids"], list(CHILDREN))
        self.snapshot.orders.assert_called_once_with(history=True, placed_at_or_after=self.parent.placing_time)
        self.assertEqual(self.snapshot.positions.call_count, 2)
        self.snapshot.protected.assert_not_called()

    def test_missing_commission_remains_unknown(self):
        exit_order = replace(self.exit, commission_usd=None)
        history = replace(self.history, orders=(self.parent, exit_order, *self.children))
        fields = self.reconcile(history=history).journal_fields()
        self.assertIsNone(fields["net_pnl_usd"])
        self.assertFalse(fields["native_commissions_verified"])

    def test_prefill_inventory_or_baseline_excludes_old_market(self):
        for old_id in ("99", "100"):
            history = replace(self.history, orders=(self.parent, replace(self.exit, order_id=old_id), *self.children))
            with self.assertRaisesRegex(SnapshotUnverified, "NEW_MARKET_CLOSE_MISSING_OR_AMBIGUOUS"):
                self.reconcile(history=history)

    def test_ambiguous_or_missing_new_market_has_no_verified_exit(self):
        for orders in ((self.parent, *self.children),
                       (*self.history.orders, replace(self.exit, order_id="3002", status="rejected",
                                                     fill_price=None))):
            with self.assertRaisesRegex(SnapshotUnverified, "NEW_MARKET_CLOSE_MISSING_OR_AMBIGUOUS"):
                self.reconcile(history=replace(self.history, orders=orders))

    def test_orphan_filled_or_wrong_price_child_does_not_prove_cutoff(self):
        target, stop = self.children
        variants = (
            ((target,), "EXACT_CHILD_HISTORY_MISSING"),
            ((target, replace(stop, status="filled", fill_price=stop.stop_price)), "MUST_BE_CANCELLED"),
            ((target, replace(stop, closing_time=utc(CUTOFF - .1))), "MUST_BE_CANCELLED"),
            ((target, replace(stop, stop_price=Decimal("27722.25"))), "CHILD_HISTORY_PRICES_UNVERIFIED"),
        )
        for children, status in variants:
            with self.assertRaisesRegex(SnapshotUnverified, status):
                self.reconcile(history=replace(self.history, orders=(self.parent, self.exit, *children)))

    def test_parent_history_must_match_original_limit_and_fill(self):
        parent = replace(self.parent, fill_price=Decimal("27742.25"))
        with self.assertRaisesRegex(SnapshotUnverified, "FILLED_PARENT_HISTORY_UNVERIFIED"):
            self.reconcile(history=replace(self.history, orders=(parent, self.exit, *self.children)))

    def test_exact_opposite_one_lot_market_is_required(self):
        variations = ({"side": "buy"}, {"quantity": 2}, {"order_type": "limit"},
                      {"fill_price": Decimal("27750.20")}, {"closing_time": None})
        for fields in variations:
            history = replace(self.history, orders=(self.parent, replace(self.exit, **fields), *self.children))
            with self.assertRaisesRegex(SnapshotUnverified, "MARKET_FILL_HISTORY_UNVERIFIED"):
                self.reconcile(history=history)

    def test_ignores_market_order_outside_attempt_window(self):
        for delay in (-1, 31):
            exit_order = replace(self.exit, placing_time=utc(CUTOFF + delay), closing_time=utc(CUTOFF + delay))
            history = replace(self.history, orders=(self.parent, exit_order, *self.children),
                              observed_at=utc(CUTOFF + 35))
            with self.assertRaisesRegex(SnapshotUnverified, "NEW_MARKET_CLOSE_MISSING_OR_AMBIGUOUS"):
                self.reconcile(history=history)

    def test_durable_attempt_scope_and_full_exclusions_are_required(self):
        invalid_receipts = ({"parent_id": "8888"}, {"submitted_at": utc(CUTOFF - 1)}, {"window_id": 99})
        for fields in invalid_receipts:
            with self.assertRaisesRegex(SnapshotUnverified, "INTENT_SCOPE_OR_TIME_UNVERIFIED"):
                self.reconcile(attempt=replace(self.attempt, **fields))
        with self.assertRaisesRegex(SnapshotUnverified, "PRE_CLOSE_ORDER_INVENTORY_UNVERIFIED"):
            self.reconcile(attempt=replace(self.attempt, excluded_ids=frozenset({"1001"})))

    def test_position_samples_and_history_must_prove_same_clean_scope(self):
        with self.assertRaisesRegex(SnapshotUnverified, "FIRST_FLAT_SAMPLE_UNVERIFIED"):
            self.reconcile(first=replace(self.flat, broker="Tradovate"))
        self.snapshot.orders.assert_not_called()
        for second in (self.flat, replace(self.flat, observed_at=101, working_orders=1),
                       replace(self.flat, observed_at=101, page_ok=False)):
            with self.assertRaisesRegex(SnapshotUnverified, "FLAT_HISTORY_SCOPE_UNVERIFIED"):
                self.reconcile(second=second)
        for history in (replace(self.history, account="other"), replace(self.history, window_id=7)):
            with self.assertRaisesRegex(SnapshotUnverified, "EVIDENCE_SCOPE_MISMATCH"):
                self.reconcile(history=history)


if __name__ == "__main__":
    unittest.main()
