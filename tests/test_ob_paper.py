from dataclasses import replace
from datetime import timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from combined_paper import LH_PROFILE
from lh_paper import LhEntryPlan, LhPaperRoute
from live_signal_panel import OB_PROFILE, PROFILES, Packet
from ob_paper import ObEntryPlan, ObPaperRoute
from position_guard import AccountView
from post_entry_verification import PositionEvidence, WorkingOrderEvidence, verify_post_entry
from q24l_paper import utc
from q24l_paper_snapshot import PaperBaseline, PaperOrder, PaperOrderSnapshot, SnapshotUnverified


class MinutePaperCases:
    signal_profile = OB_PROFILE
    plan_class = ObEntryPlan
    route_class = ObPaperRoute

    def route_options(self):
        return {}

    def setUp(self):
        self.contract = "NQZ2026"
        self.packet = Packet(PROFILES[self.signal_profile], 3, 60, "CME_MINI:NQ1!", 1201, 1200, 1200, "sell", 1100)
        self.view = AccountView(51.0, "Paper Fixture", "Paper Trading", "flat", 1, 0, True, True,
                                account_type="paper", execution_contract=self.contract,
                                paper_quote=(Decimal("26547.25"), Decimal("26548.00")), paper_quote_at=50.7)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        profile = SimpleNamespace(broker=self.view.broker, account=self.view.account, contract=self.contract,
                                  page="test", paper_clock_offset=timezone.utc)
        self.wall = 1201.1
        self.now = 51.0
        self.route = self.route_class(profile, {"position_guard": {"paper_only": True}}, folder=folder.name,
                                     wall=lambda: self.wall, clock=lambda: self.now, **self.route_options())
        self.route._slot = Mock()
        self.route._adapter = Mock()
        self.route.ticket = Mock()
        self.route.snapshot = Mock()
        self.route.snapshot.baseline.return_value = PaperBaseline(profile.account, self.contract, 9, utc(1201),
                                                                frozenset({"10"}))
        self.run = Mock()

    def make_plan(self, packet=None, view=None):
        return self.plan_class.from_signal(packet or self.packet, view or self.view, self.contract,
                                           wall=self.wall, now=self.now)

    def test_limit_is_at_most_one_point_worse_on_the_correct_side(self):
        short = self.make_plan()
        long = self.make_plan(replace(self.packet, side="buy"))
        self.assertEqual((short.reference, short.limit), (Decimal("26547.25"), Decimal("26546.25")))
        self.assertEqual((long.reference, long.limit), (Decimal("26548"), Decimal("26549")))
        self.assertEqual(short.bracket_ticks, (40, 30))
        self.assertTrue(short.quote_inside_band(Decimal("26546.25"), Decimal("26548")))
        self.assertFalse(short.quote_inside_band(Decimal("26546"), Decimal("26548")))
        self.assertTrue(long.quote_inside_band(Decimal("26547"), Decimal("26549")))
        self.assertFalse(long.quote_inside_band(Decimal("26547"), Decimal("26549.25")))

    def test_missing_stale_and_wrong_contract_quotes_never_open_the_ticket(self):
        for view in (replace(self.view, paper_quote=None), replace(self.view, paper_quote_at=50.14),
                     replace(self.view, execution_contract="NQH2027")):
            self.assertFalse(self.route.start_signal(self.packet, view, self.run, signal_check=Mock()))
        self.wall += 1
        self.assertIsNone(self.make_plan(view=replace(self.view, paper_quote_at=51.0)))
        self.route.ticket.submit_signal.assert_not_called()

    def test_native_order_uses_cap_and_expires_by_exact_id(self):
        def submit(plan, *, admission, before_dispatch, expires_at, on_ticket_event):
            self.assertTrue(admission())
            self.assertEqual(expires_at, utc(1260))
            self.assertEqual(plan.limit, Decimal("26546.25"))
            before_dispatch()
            self.assertEqual(self.route.journal.state()["strategy"], self.route.strategy)
            return "SUBMITTED"

        self.route.ticket.submit_signal.side_effect = submit
        signal_check = Mock(return_value=True)
        self.assertTrue(self.route.start_signal(self.packet, self.view, self.run, signal_check=signal_check))
        signal_check.assert_called_once()
        self.wall, self.now = 1206.2, 56.1
        parent = PaperOrder("11", self.contract, "sell", 1, "limit", "working", utc(1201),
                            limit_price=Decimal("26546.25"))
        book = PaperOrderSnapshot(self.view.account, self.contract, 9, utc(self.wall), "orders", (parent,))
        self.route.snapshot.orders.return_value = book

        def cancel(evidence, *, before_cancel):
            self.assertEqual(evidence.order_id, parent.order_id)
            before_cancel()
            return "CANCEL_SUBMITTED"

        self.route.ticket.cancel.side_effect = cancel
        self.route.poll(self.run)
        self.assertTrue(self.route.busy)
        self.route.ticket.cancel.assert_called_once()

    def test_failed_original_signal_recheck_creates_no_order_intent(self):
        def submit(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, "Original signal"):
                kwargs["before_dispatch"]()
            return "TICKET_PRE_DISPATCH_VALUEERROR"

        self.route.ticket.submit_signal.side_effect = submit
        self.assertFalse(self.route.start_signal(self.packet, self.view, self.run,
                                                signal_check=Mock(return_value=False)))
        self.assertIsNone(self.route.journal.state())


class ObPaperTests(MinutePaperCases, unittest.TestCase):
    pass


class LhPaperTests(MinutePaperCases, unittest.TestCase):
    signal_profile = LH_PROFILE
    plan_class = LhEntryPlan
    route_class = LhPaperRoute

    def route_options(self):
        self.monitor = Mock(inspect_trade_details=False)
        return {"monitor": self.monitor}

    def test_wrong_strategy_packet_cannot_produce_lh_plan(self):
        self.assertIsNone(self.make_plan(packet=replace(self.packet, profile=PROFILES[OB_PROFILE])))

    def test_lh_reanchors_to_filled_price_before_starting_dynamic_stop(self):
        for side, fill in (("buy", Decimal("26548.50")), ("sell", Decimal("26547.00"))):
            with self.subTest(side=side):
                self.setUp()
                packet = replace(self.packet, side=side)
                plan = self.make_plan(packet=packet)
                self.route.ticket.submit_signal.side_effect = lambda *a, **kw: kw["before_dispatch"]() or "SUBMITTED"
                self.assertTrue(self.route.start_signal(packet, self.view, self.run, signal_check=Mock(return_value=True)))
                self.route._save(dict(self.route.state, parent_id="11"))
                baseline = self.route._baseline()
                parent = PaperOrder("11", self.contract, side, 1, "limit", "filled", utc(1201),
                                    limit_price=plan.limit, fill_price=fill, closing_time=utc(1202))
                sign = 1 if side == "buy" else -1
                exit_side = "sell" if side == "buy" else "buy"

                def protection(anchor):
                    tp, sl = anchor + sign * Decimal("10.00"), anchor - sign * Decimal("7.50")
                    position = PositionEvidence(self.contract, side, 1, fill, tp, sl)
                    orders = (WorkingOrderEvidence(self.contract, exit_side, 1, "take profit", "working", "12",
                                                   limit_price=tp),
                              WorkingOrderEvidence(self.contract, exit_side, 1, "stop loss", "working", "13",
                                                   stop_price=sl))
                    opened = replace(self.view, position="open", working_orders=2, position_evidence=(position,),
                                     working_order_evidence=orders)
                    return opened, verify_post_entry((position,), orders, contract=self.contract, side=side,
                                                     expected_tp_ticks=40, expected_sl_ticks=30)

                self.route.reader = Mock()
                initial, mismatch = protection(plan.limit)
                self.route.snapshot.protected.return_value = initial, mismatch
                with self.assertRaisesRegex(SnapshotUnverified, "DISTANCES_DO_NOT_MATCH_FILL"):
                    self.route._protect_or_close(self.run, plan, baseline, parent)
                self.assertIsNone(self.route.paper_stop)
                bracket = self.route.reader.amend_working_protection.call_args.args[1]
                self.assertEqual((bracket.take_profit, bracket.stop_loss),
                                 (fill + sign * Decimal("10.00"), fill - sign * Decimal("7.50")))
                self.route.snapshot.protected.return_value = protection(fill)
                self.route._protect_or_close(self.run, plan, baseline, parent)
                stop = self.route.paper_stop
                self.assertEqual(stop.bracket.position.fill_price, fill)
                self.assertTrue(self.monitor.inspect_trade_details)
                self.route._protect_or_close(self.run, plan, baseline, parent)
                self.assertIs(self.route.paper_stop, stop)
                self.assertEqual(self.route.snapshot.protected.call_count, 2)
                self.route.reader.amend_working_protection.assert_called_once()
