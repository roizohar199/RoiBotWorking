from dataclasses import replace
from decimal import Decimal
from itertools import product
import unittest
from unittest.mock import Mock, patch

from ib3c_paper_stop import Ib3cPaperStop
from position_guard import AccountView
from post_entry_verification import PositionEvidence, WorkingOrderEvidence, verify_post_entry


class Ib3cPaperStopTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch("ib3c_paper_stop.time.monotonic", return_value=11.0).start()
        self.addCleanup(patch.stopall)
        self.monitor = Mock()
        self.monitor.amend_working_protection.return_value = "SUBMITTED"
        self.journal = Mock()

    def fixture(self, side, *, move, offset=-7.5, has_orders=True, observed_at=11.0, contract="NQZ2026",
                broker="Paper Trading"):
        sign = 1 if side == "buy" else -1
        fill = Decimal("27000.00")
        target, stop = fill + 10 * sign, fill + Decimal(str(offset)) * sign
        tradovate = broker == "Tradovate"
        alias = contract[:-4] + contract[-1] if tradovate else contract
        position = PositionEvidence(alias, side, 1, fill, None if tradovate else target, None if tradovate else stop)
        opposite = "sell" if sign == 1 else "buy"
        orders = (WorkingOrderEvidence(position.contract, opposite, 1, "take profit", "working", "101", limit_price=target),
                  WorkingOrderEvidence(position.contract, opposite, 1, "stop loss", "working", "102", stop_price=stop))
        mark = fill + Decimal(str(move)) * sign
        quote = (mark, mark + Decimal("0.25")) if sign == 1 else (mark - Decimal("0.25"), mark)
        quote_fields = ({"execution_quote": quote, "execution_quote_at": observed_at} if tradovate else
                        {"paper_quote": quote, "paper_quote_at": observed_at})
        return AccountView(observed_at, "native selected" if tradovate else "paper", broker, "open", 1, 2, True, True,
                           entry_surface_clear=True, entry_observed_at=observed_at,
                           account_type="unknown" if tradovate else "paper", realized_pnl=Decimal("0"),
                           execution_contract=contract, position_evidence=(position,),
                           working_order_evidence=orders if has_orders else None, **quote_fields)

    def manager(self, view):
        alias = view.position_evidence[0].contract if view.broker == "Tradovate" else None
        original = verify_post_entry(view.position_evidence, view.working_order_evidence, contract_alias=alias,
                                     contract=view.execution_contract, side=view.position_evidence[0].side,
                                     broker=view.broker, expected_tp_ticks=40, expected_sl_ticks=30)
        self.assertEqual(original.status, "FILLED_PROTECTED")
        return Ib3cPaperStop(view, original, 10.0, {"attempt_id": "fixture"})

    def test_both_directions_tighten_then_lock_profit_with_two_published_orders(self):
        for contract, side in product(("NQZ2026", "MNQZ2026"), ("buy", "sell")):
            with self.subTest(contract=contract, side=side):
                self.monitor.reset_mock()
                self.journal.reset_mock()
                initial = self.fixture(side, move=-2, contract=contract)
                manager = self.manager(initial)
                self.clock.return_value = 11.0
                manager.poll(initial, self.monitor, self.journal, 11.0)
                plan = self.monitor.amend_working_protection.call_args.args[1]
                adverse = self.fixture(side, move=-2, offset=-4, observed_at=11.5, contract=contract)
                self.assertEqual(plan.stop_loss, adverse.position_evidence[0].stop_loss)
                self.assertEqual(plan.take_profit, initial.position_evidence[0].take_profit)
                self.assertFalse(manager.poll(adverse, self.monitor, self.journal, 11.5))
                profit = self.fixture(side, move=5, offset=-4, observed_at=12.0, contract=contract)
                self.clock.return_value = 12.0
                manager.poll(profit, self.monitor, self.journal, 12.0)
                plan = self.monitor.amend_working_protection.call_args.args[1]
                confirmed = self.fixture(side, move=5, offset=3, observed_at=12.5, contract=contract)
                self.assertEqual(plan.stop_loss, confirmed.position_evidence[0].stop_loss)
                self.assertTrue(manager.poll(confirmed, self.monitor, self.journal, 12.5))
                self.assertEqual(self.monitor.amend_working_protection.call_count, 2)
                verified = [call.kwargs for call in self.journal.record.call_args_list
                            if call.args == ("ib3c_dynamic_stop_verified",)]
                self.assertEqual([row["step"] for row in verified], ["cut_loss", "protect_profit"])
                self.assertTrue(all(row["stop_order_id"] == "102" and row["target_order_id"] == "101" for row in verified))

    def test_tradovate_tightens_and_protects_profit_on_both_contracts_and_sides(self):
        for contract, side in product(("NQZ2026", "MNQZ2026"), ("buy", "sell")):
            with self.subTest(contract=contract, side=side):
                self.monitor.reset_mock()
                self.journal.reset_mock()
                scope = {"contract": contract, "broker": "Tradovate"}
                initial = self.fixture(side, move=-2, **scope)
                manager = self.manager(initial)
                self.clock.return_value = 11.0
                live = replace(initial, working_order_evidence=None)
                self.monitor.verify_working_protection.return_value = initial
                self.assertFalse(manager.poll(live, self.monitor, self.journal, 11.0))
                self.monitor.verify_working_protection.assert_called_once()
                first_plan = self.monitor.amend_working_protection.call_args.args[1]
                tightened = self.fixture(side, move=-1, offset=-4, observed_at=11.5, **scope)
                self.assertEqual(first_plan.stop_loss, tightened.working_order_evidence[1].stop_price)
                self.assertFalse(manager.poll(tightened, self.monitor, self.journal, 11.5))
                self.assertIsNone(manager.pending)
                profitable = self.fixture(side, move=5, offset=-4, observed_at=12.0, **scope)
                self.clock.return_value = 12.0
                manager.poll(profitable, self.monitor, self.journal, 12.0)
                second_plan = self.monitor.amend_working_protection.call_args.args[1]
                confirmed = self.fixture(side, move=5, offset=3, observed_at=12.5, **scope)
                self.assertEqual(second_plan.stop_loss, confirmed.working_order_evidence[1].stop_price)
                self.assertEqual(second_plan.take_profit, first_plan.take_profit)
                self.assertTrue(manager.poll(confirmed, self.monitor, self.journal, 12.5))
                self.assertEqual(self.monitor.amend_working_protection.call_count, 2)
                self.assertEqual(self.journal.record.call_args.kwargs["stop_order_id"], "102")

    def test_tradovate_does_not_fall_back_to_paper_quote_or_switch_account_or_chart(self):
        initial = self.fixture("buy", move=6, broker="Tradovate")
        for view in (replace(initial, execution_quote=None, paper_quote=initial.execution_quote, paper_quote_at=11.0),
                     replace(initial, execution_quote_at=10.0), replace(initial, foreground=False),
                     replace(initial, execution_contract="MNQZ2026"), replace(initial, account="different")):
            with self.subTest(view=view):
                self.manager(initial).poll(view, self.monitor, self.journal, 11.0)
        self.monitor.amend_working_protection.assert_not_called()

    def test_tradovate_with_new_stop_id_does_not_claim_success_after_submission(self):
        initial = self.fixture("sell", move=5, broker="Tradovate")
        manager = self.manager(initial)
        manager.poll(initial, self.monitor, self.journal, 11.0)
        published = self.fixture("sell", move=5, offset=3, observed_at=12.0, broker="Tradovate")
        target, stop = published.working_order_evidence
        replaced = replace(published, working_order_evidence=(target, replace(stop, order_id="200")))
        self.assertTrue(manager.poll(replaced, self.monitor, self.journal, 12.0))
        self.monitor.amend_working_protection.assert_called_once()
        self.assertEqual(self.journal.record.call_args.kwargs["reason"], "working_exit_identity_changed")

    def test_passed_level_stale_quotes_other_accounts_and_expired_windows_cannot_edit(self):
        initial = self.fixture("buy", move=5)
        for view, now in ((self.fixture("buy", move=-4), 11), (replace(initial, paper_quote_at=10), 11),
                          (replace(initial, account="different"), 11),
                          (self.fixture("buy", move=5, contract="MNQZ2026"), 11),
                          (self.fixture("buy", move=-2, observed_at=15), 15)):
            with self.subTest(view=view, now=now):
                self.manager(initial).poll(view, self.monitor, self.journal, now)
        self.monitor.amend_working_protection.assert_not_called()

    def test_exit_uses_fresh_quote_even_when_entry_controls_are_unverified(self):
        view = self.fixture("buy", move=6)
        manager = self.manager(view)
        self.assertFalse(manager.poll(replace(view, entry_surface_clear=False, entry_observed_at=8),
                                      self.monitor, self.journal, 11))
        self.monitor.amend_working_protection.assert_called_once()
        plan = self.monitor.amend_working_protection.call_args.args[1]
        self.assertEqual(plan.stop_loss, Decimal("27003.00"))

    def test_logs_threshold_and_waits_before_rechecking_working_orders(self):
        proof = self.fixture("buy", move=6)
        manager = self.manager(proof)
        view = replace(proof, working_orders=None, working_order_evidence=None)
        self.monitor.verify_working_protection.return_value = None
        manager.poll(view, self.monitor, self.journal, 11.0)
        manager.poll(view, self.monitor, self.journal, 11.5)
        self.monitor.verify_working_protection.assert_called_once_with(view, timeout=3.0)
        self.monitor.amend_working_protection.assert_not_called()
        observations = [call.kwargs for call in self.journal.record.call_args_list
                        if call.args == ("ib3c_dynamic_stop_observation",)]
        self.assertEqual(observations[0]["reason"], "protect_profit_trigger_reached")
        self.assertEqual(self.journal.record.call_args.kwargs["reason"], "working_exit_proof_unavailable")

    def test_temporary_pre_submit_failure_retries_once_with_a_new_quote(self):
        initial = self.fixture("buy", move=6)
        manager = self.manager(initial)
        self.monitor.amend_working_protection.return_value = (
            "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED:execution_quote_unavailable_or_stale")
        for now, quote_at in ((11.0, 11.0), (11.1, 11.1), (11.21, 11.0), (11.25, 11.25), (11.5, 11.5)):
            self.clock.return_value = now
            view = replace(self.fixture("buy", move=6, observed_at=now), paper_quote_at=quote_at)
            manager.poll(view, self.monitor, self.journal, now)
        self.assertEqual(self.monitor.amend_working_protection.call_count, 2)
        requests = [call.kwargs["requested_at"] for call in self.journal.record.call_args_list
                    if call.args == ("ib3c_dynamic_stop_requested",)]
        self.assertEqual(requests, [11.0, 11.25])

    def test_profit_edit_rearms_on_next_excursion_after_two_safe_refusals(self):
        initial = self.fixture("sell", move=6)
        manager = self.manager(initial)
        self.monitor.amend_working_protection.return_value = "POSITION_EDITOR_CONFIRM_UNAVAILABLE"
        for now, move in ((11.0, 6), (12.1, 5), (13.2, 6), (14.0, 3.75), (15.0, 5)):
            self.clock.return_value = now
            manager.poll(self.fixture("sell", move=move, observed_at=now), self.monitor, self.journal, now)
        self.assertEqual(self.monitor.amend_working_protection.call_count, 3)

    def test_quick_reversal_after_one_favorable_point_tightens_to_four_points_in_both_directions(self):
        for side, expected in (("buy", Decimal("26996.00")), ("sell", Decimal("27004.00"))):
            with self.subTest(side=side):
                self.monitor.reset_mock()
                manager = self.manager(self.fixture(side, move=0))
                self.clock.return_value = 20.0
                manager.poll(self.fixture(side, move=1, observed_at=20.0), self.monitor, self.journal, 20.0)
                self.monitor.amend_working_protection.assert_not_called()
                self.clock.return_value = 23.0
                manager.poll(self.fixture(side, move=0, observed_at=23.0), self.monitor, self.journal, 23.0)
                self.monitor.amend_working_protection.assert_called_once()
                plan = self.monitor.amend_working_protection.call_args.args[1]
                self.assertEqual(plan.stop_loss, expected)
                self.assertEqual(manager.pending.step, "reversal_cut_loss")
                published = self.fixture(side, move=0, offset=-4, observed_at=28.0)
                self.assertFalse(manager.poll(published, self.monitor, self.journal, 28.0))
                self.assertIsNone(manager.pending)
                self.assertEqual(self.journal.record.call_args.args, ("ib3c_dynamic_stop_verified",))
                self.assertEqual(self.journal.record.call_args.kwargs["step"], "reversal_cut_loss")

    def test_adverse_move_captured_during_fill_checks_survives_later_protection_proof(self):
        for side in ("buy", "sell"):
            with self.subTest(side=side):
                self.monitor.reset_mock()
                manager = self.manager(self.fixture(side, move=0))
                early = self.fixture(side, move=-2, offset=-8, has_orders=False, observed_at=13.0)
                manager.observe_price(early, self.journal, 13.1)
                self.clock.return_value = 16.0
                manager.poll(self.fixture(side, move=-1, observed_at=16.0), self.monitor, self.journal, 16.0)
                self.assertEqual(manager.pending.step, "cut_loss")
                self.monitor.amend_working_protection.assert_called_once()
                self.clock.return_value = 17.2
                updated = self.fixture(side, move=-1, offset=-4, observed_at=17.1)
                self.assertFalse(manager.poll(updated, self.monitor, self.journal, 17.2))
                event = self.journal.record.call_args
                self.assertEqual(event.args, ("ib3c_dynamic_stop_verified",))
                self.assertEqual(event.kwargs["quote_to_verification_ms"], 1200)
                self.assertEqual(event.kwargs["trigger_to_verification_ms"], 4200)
                self.assertEqual((event.kwargs["target_status"], event.kwargs["stop_status"]), ("working", "working"))

    def test_late_working_proof_confirms_submitted_stop_without_second_edit(self):
        view = self.fixture("buy", move=5)
        manager = self.manager(view)
        manager.poll(view, self.monitor, self.journal, 11.0)
        late = self.fixture("buy", move=5, offset=3, observed_at=18.0)
        self.clock.return_value = 18.1
        self.assertTrue(manager.poll(late, self.monitor, self.journal, 18.1))
        self.monitor.amend_working_protection.assert_called_once()
        self.assertEqual(self.journal.record.call_args.args, ("ib3c_dynamic_stop_verified",))

    def test_reversal_after_more_than_five_seconds_does_not_tighten(self):
        manager = self.manager(self.fixture("buy", move=0))
        for now, move in ((20.0, 1), (24.9, 2), (25.1, 0)):
            self.clock.return_value = now
            manager.poll(self.fixture("buy", move=move, observed_at=now), self.monitor, self.journal, now)
        self.monitor.amend_working_protection.assert_not_called()

    def test_short_can_protect_profit_after_initial_window_and_after_waiting_for_foreground(self):
        initial = self.fixture("sell", move=0)
        manager = self.manager(initial)
        profitable = self.fixture("sell", move=6.5, observed_at=29)
        self.clock.return_value = 29
        self.assertFalse(manager.poll(replace(profitable, foreground=False), self.monitor, self.journal, 29))
        self.monitor.amend_working_protection.assert_not_called()
        self.assertFalse(manager.poll(profitable, self.monitor, self.journal, 29))
        plan = self.monitor.amend_working_protection.call_args.args[1]
        self.assertEqual(plan.stop_loss, Decimal("26997.00"))
        self.assertEqual(plan.take_profit, Decimal("26990.00"))

    def test_position_closed_ends_monitoring_without_editing(self):
        initial = self.fixture("buy", move=0)
        closed = replace(initial, position="flat", working_orders=0, position_evidence=())
        self.assertTrue(self.manager(initial).poll(closed, self.monitor, self.journal, 11))
        self.monitor.amend_working_protection.assert_not_called()
        self.assertEqual(self.journal.record.call_args.kwargs["reason"], "position_closed")

    def test_uncertain_response_waits_for_publication_then_expires_without_second_edit(self):
        view = self.fixture("sell", move=5)
        manager = self.manager(view)
        self.monitor.amend_working_protection.return_value = "POSITION_EDITOR_SUBMISSION_UNCERTAIN"
        manager.poll(view, self.monitor, self.journal, 11.0)
        newer = replace(view, observed_at=12.0)
        self.assertFalse(manager.poll(newer, self.monitor, self.journal, 12.0))
        self.assertFalse(manager.poll(newer, self.monitor, self.journal, 14.0))
        self.assertTrue(manager.poll(newer, self.monitor, self.journal, 21.0))
        self.monitor.amend_working_protection.assert_called_once()
        self.assertEqual(self.journal.record.call_args.kwargs["reason"], "working_stop_verification_timed_out")

    def test_previous_target_and_stop_ids_must_still_match_before_edit(self):
        initial = self.fixture("buy", move=5)
        target, stop = initial.working_order_evidence
        view = replace(initial, working_order_evidence=(target, replace(stop, order_id="603")))
        self.assertTrue(self.manager(initial).poll(view, self.monitor, self.journal, 11.0))
        self.monitor.amend_working_protection.assert_not_called()

    def test_fresh_unchanged_positions_row_starts_edit_without_switching_tabs(self):
        initial = self.fixture("buy", move=5)
        manager = self.manager(initial)
        live = replace(initial, working_order_evidence=None)
        manager.poll(live, self.monitor, self.journal, 11.0)
        self.monitor.verify_working_protection.assert_not_called()
        self.assertIs(self.monitor.amend_working_protection.call_args.args[0], initial)

        published = self.fixture("buy", move=5, offset=3, observed_at=12.0)
        self.monitor.verify_working_protection.return_value = published
        live = replace(published, working_order_evidence=None)
        self.clock.return_value = 12.0
        self.assertTrue(manager.poll(live, self.monitor, self.journal, 12.0))
        self.monitor.verify_working_protection.assert_called_once()
        self.assertEqual(self.journal.record.call_args.args, ("ib3c_dynamic_stop_verified",))

    def test_unready_working_orders_are_rechecked_only_after_a_new_position_read(self):
        initial = self.fixture("buy", move=5)
        manager = self.manager(initial)
        manager.poll(initial, self.monitor, self.journal, 11)
        published = self.fixture("buy", move=5, offset=3, observed_at=12)
        view = replace(published, working_order_evidence=None)
        self.monitor.verify_working_protection.side_effect = [None, replace(published, observed_at=12.1)]
        self.clock.return_value = 12
        self.assertFalse(manager.poll(view, self.monitor, self.journal, 12))
        self.assertFalse(manager.poll(view, self.monitor, self.journal, 12.05))
        self.clock.return_value = 12.1
        self.assertTrue(manager.poll(replace(view, observed_at=12.1), self.monitor, self.journal, 12.1))
        self.assertEqual(self.monitor.verify_working_protection.call_count, 2)

    def test_changed_realized_result_requires_fresh_order_proof(self):
        initial = self.fixture("buy", move=5)
        live = replace(initial, working_order_evidence=None, realized_pnl=Decimal("10"))
        self.monitor.verify_working_protection.return_value = None
        self.manager(initial).poll(live, self.monitor, self.journal, 11.0)
        self.monitor.verify_working_protection.assert_called_once()
        self.monitor.amend_working_protection.assert_not_called()
