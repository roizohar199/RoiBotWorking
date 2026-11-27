"""BRR's native stop lifecycle uses exact account, order and price evidence."""

from dataclasses import replace
from datetime import timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from brr_broker import BrrBroker, BrrBrokerError
from paper_strategy_handoff import (
    PAPER_BROKER, PaperStrategyHandoffBlocked, assert_no_q24l_paper_reservation,
)
from post_entry_verification import PositionEvidence
from q24l_paper import utc
from q24l_paper_snapshot import PaperBaseline, PaperOrder, PaperOrderSnapshot


class BrrBrokerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        legacy = patch("brr_broker.LEGACY_POSITION_STATE_PATH", self.folder / "legacy.json")
        legacy.start()
        self.addCleanup(legacy.stop)
        self.now = 1201.
        self.profile = SimpleNamespace(account="Fixture", contract="NQZ2026", broker=PAPER_BROKER,
                                       page="https://www.tradingview.com/chart/Test/",
                                       paper_clock_offset=timezone.utc)
        self.journal = Mock()
        self.packet = SimpleNamespace(ticker="CME_MINI:NQZ2026", status="pending", order_side="buy",
                                      bar_close=1200, expires_at=1380, entry_price=Decimal("25100.25"),
                                      stop_price=Decimal("25095"), target_price=Decimal("25110.75"),
                                      last_canceled=0, event_fresh=lambda now: 1200 <= now < 1203)
        self.route = self.new_route()

    def new_route(self):
        route = BrrBroker(self.profile, {}, folder=self.folder, wall=lambda: self.now, clock=lambda: self.now)
        route._reader = Mock()
        route._snapshot = Mock()
        route._ticket = Mock()
        route._snapshot.baseline.return_value = PaperBaseline(
            self.profile.account, self.profile.contract, 42, utc(1200.4), frozenset({"9"}))
        return route

    def commit(self, packet=None):
        packet = self.packet if packet is None else packet

        def submit(*_args, admission, before_dispatch, **_kw):
            self.assertTrue(admission())
            self.assertFalse(self.route.busy)
            before_dispatch()
            self.assertTrue(self.route.busy)
            with self.assertRaises(PaperStrategyHandoffBlocked):
                assert_no_q24l_paper_reservation(self.folder, self.profile.account)
            return "SUBMITTED"

        self.route._ticket.submit.side_effect = submit
        self.assertTrue(self.route.start(packet, lambda: True, self.journal))

    def order_rows(self, *, pending=True):
        opposite = "sell" if self.packet.order_side == "buy" else "buy"
        parent = PaperOrder(
            "10", self.profile.contract, self.packet.order_side, 1, "stop",
            "working" if pending else "filled", utc(1201), stop_price=self.packet.entry_price,
            take_profit=self.packet.target_price, stop_loss=self.packet.stop_price,
            expiry_time=utc(self.packet.expires_at),
            fill_price=None if pending else self.packet.entry_price + Decimal("0.25"),
            closing_time=None if pending else utc(1203))
        target = PaperOrder("11", self.profile.contract, opposite, 1, "take profit",
                            "inactive" if pending else "working", utc(1201), limit_price=self.packet.target_price)
        stop = PaperOrder("12", self.profile.contract, opposite, 1, "stop loss",
                          "inactive" if pending else "working", utc(1201), stop_price=self.packet.stop_price)
        return parent, target, stop

    def native_views(self, rows, *, position="flat", position_evidence=(), history=None, window=42):
        def orders(history=False, **_kwargs):
            selected = history_rows if history else rows
            return PaperOrderSnapshot(self.profile.account, self.profile.contract, window, utc(self.now),
                                      "history" if history else "orders", tuple(selected))

        history_rows = rows if history is None else history
        active_count = len([row for row in rows if row.status in {"working", "inactive"}])
        self.route._snapshot.positions.side_effect = [
            SimpleNamespace(position=position, position_evidence=position_evidence,
                            working_orders=active_count, observed_at=self.now + offset)
            for offset in (.01, .02)
        ]
        self.route._snapshot.orders.side_effect = orders

    def test_submits_exact_dated_native_stop_and_structural_exit_prices(self):
        self.commit()
        args = self.route._ticket.submit.call_args
        self.assertEqual(args.args, ("buy", self.packet.entry_price))
        self.assertEqual(args.kwargs["stop_loss"], self.packet.stop_price)
        self.assertEqual(args.kwargs["take_profit"], self.packet.target_price)
        self.assertEqual(args.kwargs["expires_at"], utc(self.packet.expires_at))
        self.assertFalse(self.route.start(self.packet, lambda: True, self.journal))
        self.route._ticket.submit.assert_called_once()

    def test_short_recovers_and_only_cancels_the_exact_invalidated_native_parent(self):
        self.profile.contract = "MNQZ2026"
        self.route = self.new_route()
        self.packet.ticker = "CME_MINI:MNQZ2026"
        self.packet.order_side = "sell"
        self.packet.stop_price = Decimal("25104")
        self.packet.target_price = Decimal("25092.75")
        self.commit()
        self.route = self.new_route()
        self.assertTrue(self.route.busy)
        parent, target, stop = self.order_rows()
        self.now = 1261
        self.native_views((parent, target, stop))
        self.route.poll(SimpleNamespace(ticker="CME_MINI:NQZ2026", last_canceled=1200), self.journal)
        self.route._ticket.cancel.assert_not_called()

        def cancel(evidence, before_cancel):
            self.assertEqual(evidence, parent.working_evidence())
            before_cancel()
            return "CANCEL_SUBMITTED"

        self.route._ticket.cancel.side_effect = cancel
        self.now += 1
        self.native_views((parent, target, stop))
        self.packet.last_canceled = 1200
        self.route.poll(self.packet, self.journal)
        self.route._ticket.cancel.assert_called_once()
        self.assertTrue(self.route.busy)

        self.now += 1
        cancelled = replace(parent, status="cancelled", closing_time=utc(1263))
        self.native_views((), history=(cancelled,))
        self.route.poll(self.packet, self.journal)
        self.assertFalse(self.route.busy)
        self.assertEqual(self.route._journal.state()["outcome"], "NO_FILL_CANCELLED")
        assert_no_q24l_paper_reservation(self.folder, self.profile.account)

    def test_fill_slippage_keeps_absolute_bracket_and_waits_for_the_same_oco_to_close(self):
        self.commit()
        self.now = 1202
        self.native_views(self.order_rows())
        self.route.poll(self.packet, self.journal)
        self.assertEqual(self.route._journal.state()["child_ids"], ["11", "12"])

        self.now = 1204
        parent, target, stop = self.order_rows(pending=False)
        position = PositionEvidence(parent.contract, parent.side, 1, parent.fill_price,
                                    self.packet.target_price, self.packet.stop_price)
        self.native_views((parent, target, stop), position="open", position_evidence=(position,))
        self.route.poll(self.packet, self.journal)
        self.assertTrue(self.route._journal.state()["protected"])
        self.assertNotEqual(parent.fill_price, parent.stop_price)
        self.assertTrue(self.route.busy)

        closed_target = replace(target, status="filled", fill_price=target.limit_price, closing_time=utc(1261))
        closed_stop = replace(stop, status="cancelled", closing_time=utc(1261))
        self.now = 1262
        self.native_views((), history=(parent, closed_target, replace(closed_stop, order_id="20")))
        self.route.poll(None, self.journal)
        self.assertTrue(self.route.busy)
        self.now += 1
        self.native_views((), history=(parent, closed_target, closed_stop))
        self.route.poll(None, self.journal)
        self.assertFalse(self.route.busy)
        self.assertEqual(self.route._journal.state()["outcome"], "FILLED_AND_BRACKET_CLOSED")

    def test_rejects_continuous_contract_and_unconfirmed_source(self):
        self.assertFalse(self.route.start(self.packet, lambda: False, self.journal))
        self.packet.ticker = "CME_MINI:NQ1!"
        with self.assertRaisesRegex(BrrBrokerError, "INVALID_STOP_PLAN"):
            self.route.start(self.packet, lambda: True, self.journal)
        self.route._ticket.submit.assert_not_called()

    def test_changed_expiry_requests_cancel_and_wrong_window_cannot_adopt(self):
        self.commit()
        self.now += 1
        parent, target, stop = self.order_rows()
        self.native_views((parent, target, stop), window=99)
        self.route.poll(None, self.journal)
        self.assertIsNone(self.route._journal.state()["parent_id"])
        self.route._ticket.cancel.assert_not_called()
        self.now += 1
        self.native_views((replace(parent, expiry_time=utc(1440)), target, stop))
        self.route.poll(None, self.journal)
        self.route._ticket.cancel.assert_called_once()
        self.assertTrue(self.route.busy)


if __name__ == "__main__":
    unittest.main()
