import json
from dataclasses import replace
from decimal import Decimal
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from datetime import timezone

from london_paper import LondonPaperRoute, LondonPlan
from paper_strategy_handoff import PAPER_BROKER
from q24l_paper import utc
from q24l_paper_snapshot import PaperBaseline, PaperOrder, PaperOrderSnapshot
from q24l_paper_ticket import PostCommitRefusal


class LondonPaperTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.profile = SimpleNamespace(broker=PAPER_BROKER, account="paper-test", contract="NQZ2026",
                                       page="test", paper_clock_offset=timezone.utc)
        self.now = 1202.25
        self.route = LondonPaperRoute(self.profile, {"position_guard": {"paper_only": True}},
                                     folder=workspace.name, wall=lambda: self.now, clock=lambda: self.now)
        self.route._slot = Mock()
        self.route._adapter = Mock()
        self.route.snapshot = Mock()
        self.route.ticket = Mock()
        self.plan = LondonPlan("NQZ2026", "buy", 1200, 106000, 83)
        self.run = Mock()
        self.baseline = PaperBaseline(self.profile.account, self.profile.contract, 7, utc(1202), frozenset({"10"}))
        self.route.snapshot.baseline.return_value = self.baseline

    def test_admission_is_bounded_and_bracket_rounds_up(self):
        self.assertEqual(self.plan.limit, Decimal("26502"))
        self.assertEqual(self.plan.bracket_ticks, (125, 83))
        self.assertFalse(self.plan.admission(1201.99))
        self.assertTrue(self.plan.admission(1202))
        self.assertFalse(self.plan.admission(1206))
        self.assertTrue(self.plan.quote_inside_band(Decimal("26500"), Decimal("26502")))
        self.assertFalse(self.plan.quote_inside_band(Decimal("26500"), Decimal("26502.25")))
        self.assertEqual(replace(self.plan, side="sell").limit, Decimal("26498"))

    def test_exact_limit_and_native_gtd_are_durable_before_submission(self):
        def native(plan, *, admission, before_dispatch, expires_at, on_ticket_event):
            self.assertTrue(admission())
            self.assertEqual((plan.limit, expires_at), (Decimal("26502"), utc(1260)))
            before_dispatch()
            self.assertEqual(self.route.journal.state()["status"], "pending")
            on_ticket_event("staged", limit_price=plan.limit)
            return "SUBMITTED"

        self.route.ticket.submit_signal.side_effect = native
        self.assertTrue(self.route.start(self.plan, self.run))
        self.assertTrue(self.route.busy)
        json.dumps(self.run.record.call_args_list[-2].kwargs)

    def test_confirmed_no_dispatch_releases_own_state(self):
        def refused(*args, **kwargs):
            kwargs["before_dispatch"]()
            return PostCommitRefusal.DRAFT_CHANGED

        self.route.ticket.submit_signal.side_effect = refused
        self.assertFalse(self.route.start(self.plan, self.run))
        self.assertEqual(self.route.journal.state()["outcome"], "CONFIRMED_NOT_SUBMITTED")

    def test_expired_working_parent_is_cancelled_by_id_and_blocks_other_routes(self):
        def native(*args, **kwargs):
            kwargs["before_dispatch"]()
            return "SUBMITTED"

        self.route.ticket.submit_signal.side_effect = native
        self.assertTrue(self.route.start(self.plan, self.run))
        self.now = 1206.4
        parent = PaperOrder("11", "NQZ2026", "buy", 1, "limit", "working", utc(1202),
                            limit_price=self.plan.limit)
        book = PaperOrderSnapshot(self.profile.account, self.profile.contract, 7, utc(self.now), "orders", (parent,))
        self.route.snapshot.orders.return_value = book

        def cancel(evidence, *, before_cancel):
            self.assertEqual(evidence.order_id, "11")
            before_cancel()
            return "CANCEL_SUBMITTED"

        self.route.ticket.cancel.side_effect = cancel
        self.route.poll(self.run)
        self.route.snapshot.orders.assert_called_with(placed_at_or_after=utc(1202))
        self.assertTrue(self.route.busy)
        self.assertEqual(self.route.journal.state()["cancel_requested_at"], self.now)
        self.now += 1
        self.route.poll(self.run)
        self.route.ticket.cancel.assert_called_once()

    def test_cannot_create_execution_route_for_real_account(self):
        self.profile.broker = "Tradovate"
        with self.assertRaisesRegex(ValueError, "Paper account"):
            LondonPaperRoute(self.profile, {"position_guard": {"paper_only": True}})


if __name__ == "__main__":
    unittest.main()
