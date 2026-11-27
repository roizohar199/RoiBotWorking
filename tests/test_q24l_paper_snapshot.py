import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from position_guard import AccountView
from post_entry_verification import PositionEvidence
from q24l_paper_snapshot import (
    ALL_FILTER,
    PaperBaseline,
    PaperForegroundRequired,
    PaperOrder,
    PaperOrderSnapshot,
    PaperSnapshotReader,
    SnapshotUnverified,
    find_entry,
    paper_order_rows,
    pending_children,
    prove_closed,
    prove_protection,
)
from test_post_entry_verification import grid, has_layout


PAPER = "Paper Trading"
ACCOUNT = "test-paper"
CONTRACT = "NQZ2026"
D = Decimal
NOW = datetime(2026, 11, 19, 14, 30, tzinfo=timezone.utc)


class Q24LPaperProofTests(unittest.TestCase):
    def setUp(self):
        self.baseline = PaperBaseline(ACCOUNT, CONTRACT, 42, NOW - timedelta(seconds=2), frozenset({"70"}))
        self.parent = PaperOrder("101", CONTRACT, "buy", 1, "limit", "working", NOW, D("28000"),
                                 take_profit=D("28102.50"), stop_loss=D("27980"))
        self.target = PaperOrder("102", CONTRACT, "sell", 1, "take profit", "inactive", NOW, D("28102.50"))
        self.stop = PaperOrder("103", CONTRACT, "sell", 1, "stop loss", "inactive", NOW, stop_price=D("27980"))
        self.pending = self.make_snapshot(self.parent, self.target, self.stop)

    @staticmethod
    def make_snapshot(*orders, source="orders"):
        return PaperOrderSnapshot(ACCOUNT, CONTRACT, 42, NOW + timedelta(seconds=5), source, orders)

    def entry(self, snapshot, entry_id=None):
        return find_entry(snapshot, self.baseline, side="long", cap=D("28000"),
                          submitted_at=NOW + timedelta(microseconds=200), entry_id=entry_id)

    def test_new_exact_limit_and_registered_but_inactive_children(self):
        self.assertEqual(self.entry(self.pending), self.parent)
        self.assertEqual(pending_children(self.pending, self.baseline, self.parent,
                                         side="buy", cap=D("28000")), (self.target, self.stop))
        poisoned = replace(self.pending, orders=(*self.pending.orders, replace(self.stop, order_id="104")))
        with self.assertRaisesRegex(SnapshotUnverified, "CANNOT_BE_ATTRIBUTED"):
            pending_children(poisoned, self.baseline, self.parent, side="buy", cap=D("28000"))

    def test_absent_entry_is_unknown_and_terminal_is_positive_evidence(self):
        self.assertIsNone(self.entry(self.make_snapshot(source="history"), "101"))
        terminal = replace(self.parent, status="cancelled", closing_time=NOW + timedelta(seconds=1))
        self.assertEqual(self.entry(self.make_snapshot(terminal, source="history"), "101").status, "cancelled")
        with self.assertRaisesRegex(SnapshotUnverified, "FIELDS_CHANGED"):
            self.entry(self.make_snapshot(replace(terminal, limit_price=D("28000.25")), source="history"), "101")
        with self.assertRaisesRegex(SnapshotUnverified, "ID_NOT_NEW"):
            self.entry(self.make_snapshot(terminal, source="history"), "70")

    def test_ambiguous_parent_time_account_and_outside_cap_fill_are_unverified(self):
        with self.assertRaisesRegex(SnapshotUnverified, "AMBIGUOUS"):
            self.entry(self.make_snapshot(self.parent, replace(self.parent, order_id="110")))
        with self.assertRaisesRegex(SnapshotUnverified, "SCOPE_MISMATCH"):
            self.entry(replace(self.pending, account="other"))
        with self.assertRaisesRegex(SnapshotUnverified, "OUTSIDE_OWNED_LIMIT_CAP"):
            self.entry(self.make_snapshot(replace(self.parent, status="filled", fill_price=D("28000.25"))), "101")
        self.assertIsNone(self.entry(self.make_snapshot(replace(self.parent, placing_time=NOW-timedelta(seconds=1)))))

    def test_actual_improved_fill_requires_both_exact_active_exit_ids(self):
        fill = replace(self.parent, status="filled", fill_price=D("27999.25"))
        position = PositionEvidence(CONTRACT, "buy", 1, fill.fill_price, D("28101.75"), D("27979.25"))
        view = AccountView(5, ACCOUNT, PAPER, "open", working_orders=2, foreground=True, page_ok=True,
                           account_type="paper", position_evidence=(position,))
        target = replace(self.target, status="working", limit_price=position.take_profit)
        stop = replace(self.stop, status="working", stop_price=position.stop_loss)
        proof = prove_protection(self.baseline, fill, view, self.make_snapshot(target, stop),
                                 side="buy", cap=D("28000"), expected_child_ids={"102", "103"})
        self.assertEqual(proof.status, "FILLED_PROTECTED")
        self.assertEqual((proof.journal_fields()["actual_tp_ticks"], proof.journal_fields()["actual_sl_ticks"]),
                         (410, 80))
        with self.assertRaisesRegex(SnapshotUnverified, "ORIGINAL_CHILD_IDENTITIES"):
            prove_protection(self.baseline, fill, view, self.make_snapshot(replace(target, order_id="105"), stop),
                             side="buy", cap=D("28000"), expected_child_ids={"102", "103"})
        mismatch_position = replace(position, take_profit=D("28102.50"), stop_loss=D("27980"))
        mismatch = prove_protection(self.baseline, fill, replace(view, position_evidence=(mismatch_position,)),
                                    self.make_snapshot(replace(self.target, status="working"),
                                                       replace(self.stop, status="working")),
                                    side="buy", cap=D("28000"), expected_child_ids={"102", "103"})
        self.assertEqual(mismatch.status, "FILLED_PROTECTED_DISTANCE_MISMATCH")

    def test_known_exit_and_sibling_cancellation_prove_closed_and_real_net(self):
        fill = replace(self.parent, status="filled", fill_price=D("28000"),
                       closing_time=NOW, commission_usd=D("1.55"))
        target = replace(self.target, order_type="limit", status="filled", fill_price=D("28102.50"),
                         closing_time=NOW + timedelta(seconds=3), commission_usd=D("1.55"))
        stop = replace(self.stop, order_type="stop", status="cancelled", closing_time=NOW + timedelta(seconds=3))
        closed = prove_closed(self.baseline, fill, self.make_snapshot(fill, stop, target, source="history"),
                              side="buy", cap=D("28000"), expected_child_ids={"102", "103"})
        self.assertEqual(D(closed.journal_fields()["net_pnl_usd"]), D("2046.90"))
        with self.assertRaisesRegex(SnapshotUnverified, "EXACT_CHILD_HISTORY_MISSING"):
            prove_closed(self.baseline, fill, self.make_snapshot(fill, stop, source="history"),
                         side="buy", cap=D("28000"), expected_child_ids={"102", "103"})

    def test_native_table_typed_header_and_broker_local_time(self):
        fields = ("symbol", "side", "type", "qty", "limitPrice", "stopPrice", "avgPrice", "takeProfit",
                  "stopLoss", "status", "placingTime", "id")
        native = ("CME_MINI:" + CONTRACT, "Buy", "Limit", "1", "28,000.00", "", "",
                  "28,102.50", "27,980.00", "Working", "2026-11-19 16:30:00", "101")
        labels = ("Symbol",) + ("",) * (len(fields) - 1)
        table = grid(labels, (native,), header_ids=fields, include_header=True, header_cell_type="DataItemControl")
        parsed = paper_order_rows(table, has_layout, timezone(timedelta(hours=2)))
        self.assertEqual(parsed, (self.parent,))
        timed = paper_order_rows(
            grid(labels + ("Expiry",), (native + ("2026-11-19 16:31:00",),),
                 header_ids=fields + ("expiry",)),
            has_layout, timezone(timedelta(hours=2)))
        self.assertEqual(timed, (replace(self.parent, expiry_time=NOW + timedelta(minutes=1)),))
        with self.assertRaisesRegex(SnapshotUnverified, "ID_DUPLICATE"):
            paper_order_rows(grid(labels, (native, native), header_ids=fields), has_layout,
                             timezone(timedelta(hours=2)))


class HeaderlessPaperOrdersTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.reader.binding = {"paper_only": True, "page_url": "https://www.tradingview.com/chart/exact/"}
        self.reader.window = SimpleNamespace(NativeWindowHandle=42)
        self.reader.read.return_value = AccountView(
            1, ACCOUNT, PAPER, "unknown", working_orders=0, foreground=True, page_ok=True, account_type="paper",
        )
        self.reader._has_layout.side_effect = has_layout
        self.reader._visible.side_effect = lambda node: node.shown
        self.reader._select_account_tab.side_effect = self.select_tab
        self.reader._account_tab.side_effect = lambda tab: SimpleNamespace(IsSelected=self.selected == tab)
        self.selected = "positions"
        self.cell = SimpleNamespace(ControlTypeName="DataItemControl", shown=True,
                                    Name="Nothing to show yet. Your account activity will appear here.")
        self.table = SimpleNamespace(
            ControlTypeName="DataGridControl", AutomationId="", shown=True,
            GetGridPattern=lambda: SimpleNamespace(RowCount=1, ColumnCount=1, GetItem=lambda *_: self.cell),
            GetTablePattern=lambda: SimpleNamespace(GetColumnHeaders=lambda: ()),
        )
        self.reader._walk.return_value = [self.table]
        self.snapshot = PaperSnapshotReader(self.reader, account=ACCOUNT, contract=CONTRACT,
                                            account_timezone=timezone.utc, clock=lambda: NOW)

    def select_tab(self, tab):
        if tab == ALL_FILTER:
            return False
        self.selected = tab
        return True

    def test_headerless_empty_orders_proves_no_orders_in_two_reads(self):
        self.assertEqual(self.snapshot.orders(), PaperOrderSnapshot(ACCOUNT, CONTRACT, 42, NOW, "orders", ()))
        self.assertEqual(self.reader._walk.call_count, 2)
        self.assertEqual(self.reader.read.call_count, 3)

    def test_baseline_brackets_headerless_grid_with_two_flat_positions_reads(self):
        template = self.reader.read.return_value

        def view(**_):
            return replace(template, observed_at=self.reader.read.call_count,
                           position="flat" if self.selected == "positions" else "unknown")

        self.reader.read.side_effect = view
        self.assertEqual(self.snapshot.baseline(), PaperBaseline(ACCOUNT, CONTRACT, 42, NOW, frozenset()))
        self.assertEqual(self.selected, "positions")

    def test_same_empty_shape_cannot_verify_history_without_all_filter(self):
        with self.assertRaisesRegex(SnapshotUnverified, "PAPER_ALL_ORDER_FILTER_UNAVAILABLE"):
            self.snapshot.orders(history=True)
        self.reader._walk.assert_not_called()

    def test_empty_fallback_rejects_positive_working_badge_or_wrong_account_after_capture(self):
        initial = self.reader.read.return_value
        for changed, reason in ((replace(initial, working_orders=1), "EMPTY_ORDERS_SCOPE_UNVERIFIED"),
                                (replace(initial, account="other"), "ACCOUNT_PAGE_OR_FOREGROUND_UNVERIFIED")):
            with self.subTest(changed=changed):
                self.reader.read.side_effect = [initial, initial, changed]
                with self.assertRaisesRegex(SnapshotUnverified, reason):
                    self.snapshot.orders()

    def test_visible_or_selected_order_filters_invalidate_empty_fallback(self):
        for shown, is_selected in ((True, False), (False, True)):
            with self.subTest(shown=shown, is_selected=is_selected):
                filter_tab = SimpleNamespace(
                    ControlTypeName="TabItemControl", AutomationId="orderstatus-working", shown=shown,
                    GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=is_selected),
                )
                self.reader._walk.side_effect = [[self.table], [self.table, filter_tab]]
                with self.assertRaisesRegex(SnapshotUnverified, "EMPTY_ORDERS_FILTER_PRESENT"):
                    self.snapshot.orders()

    def test_single_grid_with_no_headers_and_exact_rendered_notice_required(self):
        self.reader._walk.return_value = [self.table, self.table]
        with self.assertRaisesRegex(SnapshotUnverified, "EMPTY_ORDERS_GRID_UNVERIFIED"):
            self.snapshot.orders()
        self.reader._walk.return_value = [self.table]
        table_pattern = self.table.GetTablePattern
        self.table.GetTablePattern = lambda: SimpleNamespace(GetColumnHeaders=lambda: ("Symbol",))
        with self.assertRaisesRegex(SnapshotUnverified, "EMPTY_ORDERS_GRID_UNVERIFIED"):
            self.snapshot.orders()
        self.table.GetTablePattern = table_pattern
        self.cell.Name = "Loading..."
        with self.assertRaisesRegex(SnapshotUnverified, "EMPTY_ORDERS_NOTICE_UNVERIFIED"):
            self.snapshot.orders()


class PaperBackgroundScopeTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.reader.binding = {"paper_only": True, "page_url": "https://www.tradingview.com/chart/exact/",
                               "account": ACCOUNT, "broker": PAPER}
        self.reader.cfg = {"position_guard": self.reader.binding}
        self.reader.window = SimpleNamespace(NativeWindowHandle=42)
        self.exact = AccountView(1, ACCOUNT, PAPER, "flat", working_orders=0, foreground=True,
                                 page_ok=True, account_type="paper")
        self.background = replace(self.exact, observed_at=2, foreground=False)
        self.reader.read.return_value = self.exact
        self.snapshot = PaperSnapshotReader(self.reader, account=ACCOUNT, contract=CONTRACT,
                                            account_timezone=timezone.utc)
        self.capture = Mock(return_value=object())

    def test_a_background_window_cannot_establish_the_original_binding(self):
        self.reader.read.return_value = self.background
        with self.assertRaises(SnapshotUnverified) as blocked:
            self.snapshot._account_view()
        self.assertNotIsInstance(blocked.exception, PaperForegroundRequired)
        self.assertIsNone(self.snapshot.window_id)
        with self.assertRaisesRegex(SnapshotUnverified, "REQUIRES_PINNED_PAPER_ACCOUNT"):
            self.snapshot.read_background_source(self.capture)
        self.capture.assert_not_called()

    def test_scope_only_background_cannot_select_tabs_and_can_capture_read_only(self):
        self.snapshot._account_view()
        self.reader.read.return_value = self.background
        with self.assertRaisesRegex(PaperForegroundRequired, "WINDOW_NOT_FOREGROUND"):
            self.snapshot.positions()
        self.reader._select_account_tab.assert_not_called()
        self.reader.read.side_effect = [self.background, replace(self.background, observed_at=3)]
        self.assertIs(self.snapshot.read_background_source(self.capture), self.capture.return_value)
        self.capture.assert_called_once_with()
        self.assertEqual(self.snapshot.window_id, 42)
        self.assertTrue(all(call.kwargs == {"include_entry": False, "include_trade_details": False}
                            for call in self.reader.read.call_args_list))

    def test_wrong_page_window_account_or_broker_cannot_be_background_only(self):
        self.snapshot._account_view()
        for changes in ({"page_ok": False}, {"account": "other"}, {"broker": "Tradovate"},
                        {"account_type": "pa"}, {}):
            self.reader.read.return_value = replace(self.background, **changes)
            self.reader.window.NativeWindowHandle = 51 if not changes else 42
            with self.subTest(changes=changes), self.assertRaises(SnapshotUnverified) as blocked:
                self.snapshot._account_view()
            self.assertNotIsInstance(blocked.exception, PaperForegroundRequired)
            with self.assertRaises(SnapshotUnverified):
                self.snapshot.read_background_source(self.capture)
        self.capture.assert_not_called()
        self.assertEqual(self.snapshot.window_id, 42)

    def test_scope_or_foreground_changes_during_read_discard_the_frame(self):
        self.snapshot._account_view()
        for changed in (replace(self.background, observed_at=3, page_ok=False),
                        replace(self.background, observed_at=3, account="other"),
                        replace(self.exact, observed_at=3), self.background):
            self.reader.read.side_effect = [self.background, changed]
            with self.assertRaises(SnapshotUnverified):
                self.snapshot.read_background_source(self.capture)
        self.assertEqual(self.capture.call_count, 4)
        self.reader.read.side_effect = [self.background, replace(self.background, observed_at=4)]
        self.capture.side_effect = lambda: setattr(self.reader.window, "NativeWindowHandle", 51)
        with self.assertRaisesRegex(SnapshotUnverified, "BOUND_WINDOW_CHANGED"):
            self.snapshot.read_background_source(self.capture)
        self.assertEqual(self.snapshot.window_id, 42)

    def test_foreground_or_mixed_broker_binding_never_reads_background_source(self):
        self.snapshot._account_view()
        with self.assertRaisesRegex(SnapshotUnverified, "FOREGROUND_CHANGED"):
            self.snapshot.read_background_source(self.capture)
        self.reader.binding["accounts"] = [{"account": "foreign", "broker": "Tradovate"}]
        with self.assertRaisesRegex(SnapshotUnverified, "REQUIRES_PINNED_PAPER_ACCOUNT"):
            self.snapshot.read_background_source(self.capture)
        self.capture.assert_not_called()


if __name__ == "__main__":
    unittest.main()
