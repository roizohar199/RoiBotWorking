"""Offline native Stop entry fixtures for BRR on Paper and Tradovate."""

import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from brr_ticket import PaperStopTicket, TradovateStopTicket
from q24l_paper_ticket import CANCEL_SUBMITTED, SUBMITTED, PostCommitRefusal
import test_q24l_paper_ticket as paper_fixtures
import test_q24l_tradovate as tradovate_fixtures


TRIGGER = Decimal("27800.25")
LOW = Decimal("27795.00")
HIGH = Decimal("27804.00")
EXPIRES_AT = datetime(2026, 11, 19, 14, 32, tzinfo=timezone.utc)


class StopTicketTests(unittest.TestCase):
    def fixture(self, contract="NQZ2026", broker="paper", side="buy"):
        if broker == "paper":
            draft = paper_fixtures.PaperLimitTicketTests()
            draft.setUp()
            symbol = contract
            adapter = PaperStopTicket
        else:
            symbol = contract[:-4] + contract[-1:]
            draft = tradovate_fixtures.TradovateTicketTests().fixture("Selected account", contract, symbol)
            adapter = TradovateStopTicket
        draft.contract_title.Name = symbol
        draft.dispatch.Name = f"{side} 1 {symbol} @ 27,800.25 STOP"
        if side == "sell":
            draft.buy.Name = "Buy 27,801.25"
            draft.sell.Name = "Sell 27,801.00"
        draft.limit_tab.Name = draft.limit_tab.AutomationId = "Stop"
        draft.tp_unit.Name = "Take profit price"
        draft.sl_unit.Name = "Stop loss price"
        draft.gtd_controls()
        draft.adapter = adapter(draft.reader, draft.reader.read.return_value.account, contract,
                                clock=draft.clock, sleep=draft.advance)
        return draft

    def submit(self, draft, side="buy", **changes):
        prices = {"stop_loss": LOW if side == "buy" else HIGH,
                  "take_profit": HIGH if side == "buy" else LOW}
        return draft.adapter.submit(side, TRIGGER, admission=draft.admission,
                                    before_dispatch=draft.before,
                                    **({"expires_at": EXPIRES_AT, **prices} | changes))

    def test_exact_stop_bracket_and_expiry_for_both_sides_contracts_and_brokers(self):
        for broker in ("paper", "tradovate"):
            for contract in ("NQZ2026", "MNQZ2026"):
                for side in ("buy", "sell"):
                    with self.subTest(broker=broker, contract=contract, side=side):
                        draft = self.fixture(contract, broker, side)
                        receipts = Mock()
                        self.assertEqual(self.submit(draft, side, on_ticket_event=receipts), SUBMITTED)
                        self.assertEqual(draft.qty.edit.Value, "1")
                        self.assertEqual(draft.price.edit.Value, "27800.25")
                        target, stop = ("27804.00", "27795.00") if side == "buy" else ("27795.00", "27804.00")
                        self.assertEqual((draft.tp.edit.Value, draft.sl.edit.Value), (target, stop))
                        stage = receipts.call_args_list[0].kwargs
                        self.assertEqual((stage["order_type"], stage["trigger_price"], stage["expires_at_local"]),
                                         ("stop", str(TRIGGER), EXPIRES_AT.isoformat()))
                        draft.before.assert_called_once()
                        draft.dispatch.invoke.assert_called_once()

    def test_never_substitutes_limit_stop_limit_or_market(self):
        for label in ("Buy 1 NQZ2026 @ 27,800.25 LIMIT",
                      "Buy 1 NQZ2026 @ 27,800.25 STOP LIMIT", "Buy 1 NQZ2026 MARKET"):
            with self.subTest(label=label):
                draft = self.fixture()
                draft.dispatch.Name = label
                self.assertEqual(self.submit(draft), "TICKET_FINAL_READBACK_MISMATCH")
                draft.before.assert_not_called()
                draft.dispatch.invoke.assert_not_called()

    def test_requires_price_mode_and_exact_minute_expiry(self):
        draft = self.fixture()
        self.assertEqual(self.submit(draft, expires_at=None), "TICKET_NATIVE_GTD_INVALID_EXPIRATION")
        self.assertEqual(self.submit(draft, stop_loss=Decimal("27795.10")), "TICKET_INVALID_INTENT")
        draft.tp_unit.Name = "Take profit ticks"
        self.assertEqual(self.submit(draft), "TICKET_BRACKET_UNIT_OR_SWITCH_UNVERIFIED")
        draft.before.assert_not_called()
        draft.dispatch.invoke.assert_not_called()

    def test_stages_absolute_modes_from_the_observed_portal_picker(self):
        draft = self.fixture()
        node = paper_fixtures.NativeNode
        for caption, control in (("Take profit", draft.tp_unit), ("Stop loss", draft.sl_unit)):
            control.Name = f"{caption} ticks"
            control.BoundingRectangle = SimpleNamespace(left=600, top=100, right=705, bottom=120)
            price = node("Price", "GroupControl", node("Price", "TextControl"))
            portal = node("overlap manager", "GroupControl", price, node("Ticks", "TextControl"),
                          node("% price", "TextControl"),
                          node("Exit price is equal to the number of ticks from the main order price", "ButtonControl"),
                          node("Exit price is calculated as a percentage of the main order price", "ButtonControl"))
            portal.BoundingRectangle = SimpleNamespace(left=600, top=120, right=750, bottom=280)
            control.invoke.side_effect = lambda portal=portal, **_: setattr(
                draft.document, "children", (draft.panel, portal))

            def select_price(control=control, caption=caption, **_):
                control.Name = f"{caption} price"
                draft.document.children = (draft.panel,)

            price.invoke.side_effect = select_price
        self.assertEqual(self.submit(draft), SUBMITTED)
        self.assertEqual((draft.tp.edit.Value, draft.sl.edit.Value), ("27804.00", "27795.00"))
        draft.dispatch.invoke.assert_called_once()

    def test_stages_gtd_from_the_observed_portal_picker(self):
        draft = self.fixture()
        mode = next(item for item in draft.ticket.children if item.AutomationId == "duration-select-input")
        mode.edit.Value = "Week"
        mode.BoundingRectangle = SimpleNamespace(left=600, top=100, right=705, bottom=120)
        node = paper_fixtures.NativeNode
        gtd = node("GTD", "ListItemControl")
        portal = node("Time in force choices", "ListControl", gtd, *(
            node(label, "ListItemControl") for label in ("Day", "Week", "Month")
        ))
        portal.BoundingRectangle = SimpleNamespace(left=600, top=120, right=750, bottom=280)

        def expand():
            draft.document.children = (draft.panel, portal)

        def select_gtd():
            mode.edit.Value = "GTD"
            draft.document.children = (draft.panel,)

        mode.GetExpandCollapsePattern = lambda: SimpleNamespace(Expand=expand)
        gtd.selection = SimpleNamespace(Select=select_gtd)
        self.assertEqual(self.submit(draft), SUBMITTED)
        date = next(item for item in draft.ticket.children if item.Name == "YYYY-MM-DD")
        self.assertEqual(date.edit.Value, "2026-11-19")
        draft.dispatch.invoke.assert_called_once()

    def test_rechecks_stop_draft_after_durable_commit(self):
        draft = self.fixture()
        draft.before.side_effect = lambda: setattr(draft.sl.edit, "Value", "27795.25")
        self.assertIs(self.submit(draft), PostCommitRefusal.DRAFT_CHANGED)
        draft.dispatch.invoke.assert_not_called()

    def test_stop_trigger_must_be_pending_before_staging_and_dispatch(self):
        draft = self.fixture()
        draft.buy.Name = "Buy 27,800.25"
        self.assertEqual(self.submit(draft), "TICKET_STOP_TRIGGER_CROSSED_OR_QUOTE_UNVERIFIED")
        draft.buy.invoke.assert_not_called()
        draft.before.assert_not_called()
        draft.dispatch.invoke.assert_not_called()

        draft = self.fixture(side="sell")
        draft.before.side_effect = lambda: setattr(draft.sell, "Name", "Sell 27,800.00")
        self.assertIs(self.submit(draft, "sell"), PostCommitRefusal.DRAFT_CHANGED)
        draft.dispatch.invoke.assert_not_called()

    def test_cancel_only_the_exact_owned_stop_and_recheck_it_after_commit(self):
        for filled in (False, True):
            with self.subTest(filled=filled):
                draft = self.fixture()
                parent, cancel, cancel_all, other = draft.pending()
                self.assertEqual(draft.adapter.cancel(parent, before_cancel=draft.before), "CANCEL_INVALID_PARENT")
                parent = replace(parent, order_type="stop", limit_price=None, stop_price=TRIGGER)
                draft.reader.read.return_value = replace(draft.reader.read.return_value,
                                                         working_order_evidence=(parent,))
                if filled:
                    draft.before.side_effect = lambda: setattr(
                        draft.reader.read, "return_value",
                        replace(draft.reader.read.return_value, position="open", working_order_evidence=()),
                    )
                expected = "CANCEL_EXACT_PARENT_UNVERIFIED" if filled else CANCEL_SUBMITTED
                self.assertEqual(draft.adapter.cancel(parent, before_cancel=draft.before), expected)
                self.assertEqual(cancel.invoke.call_count, int(not filled))
                draft.before.assert_called_once()
                cancel_all.invoke.assert_not_called()
                other.invoke.assert_not_called()
