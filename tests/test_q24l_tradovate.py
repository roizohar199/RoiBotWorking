"""Offline native ticket and order-grid fixtures for selected Tradovate."""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from position_guard import AccountView
from post_entry_verification import PositionEvidence
from q24l_paper import NativeBroker
from q24l_paper_snapshot import (
    PaperBaseline, PaperOrder, PaperOrderSnapshot, SnapshotUnverified,
    paper_order_rows, pending_children, prove_protection,
)
from q24l_paper_ticket import PostCommitRefusal
from q24l_tradovate import TradovateLimitTicket, TradovateSnapshotReader
from test_post_entry_verification import grid, has_layout
import test_q24l_paper_ticket as ticket_fixtures


BROKER = "Tradovate"
NOW = datetime(2026, 11, 19, 14, 30, tzinfo=timezone.utc)
PRICE = Decimal("27800.25")


def selected(reader, account):
    reader.binding = {"account_detection": "active", "broker": BROKER,
                      "account": account, "page_url": "https://www.tradingview.com/chart/scalping/"}
    reader.cfg = {"position_guard": reader.binding}


class TradovateTicketTests(unittest.TestCase):
    def fixture(self, account, contract, symbol):
        fixture = ticket_fixtures.PaperLimitTicketTests()
        fixture.setUp()
        selected(fixture.reader, account)
        fixture.reader.broker_control.Name = BROKER
        fixture.contract_title.Name = symbol
        fixture.dispatch.Name = f"Buy 1 {symbol} @ 27,800.25 LIMIT"
        fixture.reader.read.return_value = replace(fixture.reader.read.return_value,
                                                  account=account, broker=BROKER, account_type="unknown")
        fixture.adapter = TradovateLimitTicket(fixture.reader, account, contract, clock=fixture.clock,
                                               sleep=fixture.advance)
        return fixture

    def test_verified_minutes_and_bracket_dispatch_for_selected_names_and_both_products(self):
        for account, contract, symbol in (("PA-APEX-12345-01", "NQZ2026", "NQZ6"),
                                          ("Operator evaluation nickname", "MNQZ2026", "MNQZ6")):
            with self.subTest(contract=contract):
                fixture = self.fixture(account, contract, symbol)
                _, date, clock = fixture.gtd_controls()
                self.assertEqual(fixture.submit(expires_at=NOW + timedelta(minutes=1)), "SUBMITTED")
                self.assertEqual((date.edit.Value, clock.edit.Value), ("2026-11-19", "14:31"))
                self.assertEqual((fixture.tp.edit.Value, fixture.sl.edit.Value), ("410", "80"))
                fixture.before.assert_called_once()
                fixture.dispatch.invoke.assert_called_once()

    def test_missing_minute_expiry_or_selected_scope_prevents_dispatch(self):
        fixture = self.fixture("active", "MNQZ2026", "MNQZ6")
        self.assertEqual(fixture.submit(), "TRADOVATE_Q24L_NATIVE_MINUTE_EXPIRY_REQUIRED")
        self.assertEqual(fixture.submit(expires_at=NOW), "TICKET_NATIVE_GTD_DRAFT_UNVERIFIED")
        fixture.gtd_controls()
        fixture.reader.read.return_value = replace(fixture.reader.read.return_value, account="changed")
        self.assertEqual(fixture.submit(expires_at=NOW), "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED")
        fixture.before.assert_not_called()
        fixture.dispatch.invoke.assert_not_called()

    def test_wrong_delivery_month_is_never_dispatched(self):
        fixture = self.fixture("active", "MNQZ2026", "MNQH7")
        fixture.gtd_controls()
        self.assertEqual(fixture.submit(expires_at=NOW), "TICKET_SIDE_UNAVAILABLE")
        fixture.dispatch.invoke.assert_not_called()

    def test_account_switch_after_commit_has_a_typed_no_invoke_receipt(self):
        fixture = self.fixture("active", "NQZ2026", "NQZ6")
        fixture.gtd_controls()

        def switch_account():
            fixture.reader.read.return_value = replace(fixture.reader.read.return_value, account="changed")

        fixture.before.side_effect = switch_account
        self.assertIs(fixture.submit(expires_at=NOW), PostCommitRefusal.SCOPE_CHANGED)
        fixture.before.assert_called_once()
        fixture.dispatch.invoke.assert_not_called()


class TradovateReceiptTests(unittest.TestCase):
    def test_adapter_factory_accepts_arbitrary_selected_names_and_rejects_other_accounts(self):
        reader = Mock()
        reader.window = SimpleNamespace(NativeWindowHandle=42)
        for account_type in ("unknown", "evaluation", "pa"):
            with self.subTest(account_type=account_type):
                selected(reader, "Chosen account")
                reader.read.return_value = AccountView(
                    1, "Chosen account", BROKER, position="flat", working_orders=0,
                    foreground=True, page_ok=True, account_type=account_type)
                native = NativeBroker(reader, SimpleNamespace(account="Chosen account", contract="MNQZ2026"),
                                      timezone.utc, Mock(), broker=BROKER)
                self.assertIsInstance(native.snapshot, TradovateSnapshotReader)
                self.assertEqual(native.snapshot._account_view().account, "Chosen account")
                reader.read.return_value = replace(reader.read.return_value, account="other")
                with self.assertRaisesRegex(SnapshotUnverified, "ACCOUNT_OR_WINDOW"):
                    native.snapshot._account_view()

    def test_native_grid_normalizes_only_the_bound_alias_and_history_keeps_terminal_ids(self):
        fields = ("symbol", "side", "type", "qty", "limitPrice", "stopPrice", "avgPrice",
                  "status", "placingTime", "closeDate", "id")
        labels = ("Symbol", "Side", "Type", "Qty", "Limit price", "Stop price", "Avg fill price",
                  "Status", "Placing time", "Closing time", "Order ID")
        rows = (("MNQZ6", "Buy", "Limit", "1", "27800.25", "", "27800.25",
                 "Filled", "2026-11-19 14:30:00", "2026-11-19 14:30:01", "101"),
                ("MNQZ6", "Sell", "Stop", "1", "", "27780.25", "",
                 "Working", "2026-11-19 14:30:00", "", "102"))
        table = grid(labels, rows, header_ids=fields)
        parsed = paper_order_rows(table, has_layout, timezone.utc, contract="MNQZ2026", broker=BROKER)
        self.assertEqual([(row.contract, row.working_evidence().contract) for row in parsed],
                         [("MNQZ2026", "MNQZ6"), ("MNQZ2026", "MNQZ6")])
        history = paper_order_rows(table, has_layout, timezone.utc, history=True, contract="MNQZ2026",
                                   broker=BROKER, orders_as_history=True)
        self.assertEqual([row.order_id for row in history], ["101"])
        self.assertEqual(history[0].closing_time, NOW + timedelta(seconds=1))
        self.assertEqual(paper_order_rows(table, has_layout, timezone.utc, contract="NQZ2026",
                                         broker=BROKER)[0].contract, "MNQZ6")

    def test_children_preserve_native_ids_and_bracket_distance_without_tradovate_position_prices(self):
        account, contract, alias = "Chosen account", "MNQZ2026", "MNQZ6"
        baseline = PaperBaseline(account, contract, 42, NOW - timedelta(seconds=1), frozenset())
        parent = PaperOrder("101", contract, "buy", 1, "limit", "working", NOW, limit_price=PRICE,
                            native_contract=alias)
        target = PaperOrder("102", contract, "sell", 1, "limit", "inactive", NOW,
                            limit_price=PRICE + Decimal("102.50"), native_contract=alias)
        stop = PaperOrder("103", contract, "sell", 1, "stop", "inactive", NOW,
                          stop_price=PRICE - Decimal("20"), native_contract=alias)
        snapshot = PaperOrderSnapshot(account, contract, 42, NOW + timedelta(seconds=1), "orders",
                                      (parent, target, stop))
        self.assertEqual(pending_children(snapshot, baseline, parent, side="buy", cap=PRICE, broker=BROKER),
                         (target, stop))
        view = AccountView(1, account, BROKER, "open", working_orders=2, foreground=True, page_ok=True,
                           position_evidence=(PositionEvidence(alias, "buy", 1, PRICE, None, None),))
        opened = replace(parent, fill_price=PRICE, status="filled")
        working = replace(snapshot, orders=(replace(target, status="working"), replace(stop, status="working")))
        proof = prove_protection(baseline, opened, view, working, side="buy", cap=PRICE, broker=BROKER,
                                 expected_child_ids={"102", "103"})
        self.assertEqual(proof.status, "FILLED_PROTECTED")
        self.assertEqual((proof.target.order_id, proof.stop.order_id), ("102", "103"))
        with self.assertRaisesRegex(SnapshotUnverified, "CHILD_IDENTITIES"):
            prove_protection(baseline, opened, view, working, side="buy", cap=PRICE, broker=BROKER,
                             expected_child_ids={"104", "103"})


if __name__ == "__main__":
    unittest.main()
