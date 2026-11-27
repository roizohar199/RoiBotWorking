"""Apply the IB3C dynamic-stop rules to an already protected position."""

import time
from dataclasses import dataclass, replace
from decimal import Decimal

from paper_bracket_editor import SUBMITTED
from post_entry_verification import PaperStopAdjustment, verify_post_entry


@dataclass(frozen=True)
class _PendingStop:
    step: str
    plan: PaperStopAdjustment
    trigger_at: float
    quote_at: float
    requested_at: float
    editor_result_at: float


class Ib3cPaperStop:
    WINDOW_SECONDS = 5.0
    REVERSAL_SECONDS = 5.0
    AMEND_SECONDS = 8.0
    INSPECT_SECONDS = 3.0
    VERIFY_SECONDS = 10.0
    QUOTE_MAX_AGE = 0.75
    EDIT_RETRY_SECONDS = 0.20
    PENDING_RESULTS = {SUBMITTED, "POSITION_EDITOR_SUBMISSION_UNCERTAIN", "BRACKET_AMENDMENT_RESULT_UNAVAILABLE"}
    RETRYABLE_DRAFT_RESULTS = {"PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED", "POSITION_EDITOR_CONFIRM_UNAVAILABLE",
                               "POSITION_EDITOR_BUTTON_UNVERIFIED", "POSITION_EDITOR_UIA_READBACK_COMERROR"}

    def __init__(self, proof, bracket, started_at, fields, *, journal_prefix="ib3c_dynamic_stop"):
        self.account = proof.account
        self.broker = proof.broker
        self.execution_contract = proof.execution_contract
        self.tradovate = proof.broker == "Tradovate"
        self.contract_alias = next((leg.contract for leg in (bracket.position, bracket.target, bracket.stop)
                                    if leg.contract != self.execution_contract), None) if self.tradovate else None
        self.bracket = bracket
        self.verified_exit_view = proof
        self.started_at = started_at
        self.adverse_deadline = started_at + self.WINDOW_SECONDS
        self.adverse_edit_until = 0.0
        self.fields = fields
        self.journal_prefix = journal_prefix
        self.pending = None
        self.last_pending_check_at = None
        self.attempts = {}
        self.retry_at = 0.0
        self.retry_after_quote_at = None
        self.last_quote_at = None
        self.quote_samples = 0
        self.best_move = None
        self.last_condition = None
        self.previous_move = None
        self.trigger_at = {}
        self.reversal_armed_until = 0.0
        self.reversal_deadline = 0.0
        self.profit_triggered = False
        self.profit_can_rearm = False

    def _condition(self, journal, reason, **details):
        if self.last_condition != reason:
            self._record(journal, "observation", reason=reason, **details)
            self.last_condition = reason

    def _same_position(self, view):
        if not self._same_account(view):
            return False
        if view.position != "open" or len(view.position_evidence or ()) != 1:
            return False
        actual, original = view.position_evidence[0], self.bracket.position
        return (actual.contract, actual.side, actual.quantity, actual.fill_price) == (
            original.contract, original.side, original.quantity, original.fill_price)

    def _same_account(self, view):
        return (view.page_ok and view.broker == self.broker and view.account == self.account
                and (not self.tradovate or view.execution_contract == self.execution_contract and view.foreground))

    def _matches_bracket_levels(self, position, target, stop):
        return ((position.take_profit, position.stop_loss) == (target, stop)
                or self.tradovate and position.take_profit in (None, target) and position.stop_loss in (None, stop))

    def _verify(self, view, monitor, timeout):
        proof = view if view.working_order_evidence is not None else monitor.verify_working_protection(view, timeout=timeout)
        if proof is None or not self._same_position(proof):
            return None
        position = self.bracket.position
        evidence = verify_post_entry(proof.position_evidence, proof.working_order_evidence,
                                     contract=self.execution_contract, side=position.side, quantity=position.quantity,
                                     broker=self.broker, contract_alias=self.contract_alias, allow_profit_stop=True)
        return (proof, evidence) if evidence.status == "FILLED_PROTECTED" else None

    def _record(self, journal, event, **details):
        if journal is None:
            return
        position = self.bracket.position
        journal.record(f"{self.journal_prefix}_{event}", **self.fields, side=position.side, contract=position.contract,
                       fill_price=str(position.fill_price), **details)

    def _verify_pending(self, view, monitor, journal, now):
        pending = self.pending
        step, plan, sent_at = pending.step, pending.plan, pending.editor_result_at
        verify_until = sent_at + self.VERIFY_SECONDS
        if now >= verify_until:
            self.stop(journal, "working_stop_verification_timed_out")
            return True
        if view.observed_at <= sent_at or not self._same_position(view):
            if (view.observed_at > sent_at and self._same_account(view)
                    and view.position == "flat" and view.working_orders == 0
                    and 0 <= now - view.observed_at <= self.QUOTE_MAX_AGE):
                self.stop(journal, "position_closed_before_verification")
                return True
            return False
        actual = view.position_evidence[0]
        if not self._matches_bracket_levels(actual, plan.take_profit, plan.stop_loss):
            return False
        if self.last_pending_check_at is not None and view.observed_at <= self.last_pending_check_at:
            return False
        self.last_pending_check_at = view.observed_at
        verified = self._verify(view, monitor, min(self.INSPECT_SECONDS, verify_until - now))
        if verified is None:
            return False
        proof, result = verified
        if proof.observed_at <= sent_at or (result.position.take_profit, result.position.stop_loss) != (
                plan.take_profit, plan.stop_loss):
            return False
        if self.tradovate and (result.target != self.bracket.target
                                or result.stop != replace(self.bracket.stop, stop_price=plan.stop_loss)):
            self.stop(journal, "working_exit_identity_changed")
            return True
        verified_at = time.monotonic()
        self._record(journal, "verified", step=step, stop_loss=str(plan.stop_loss), take_profit=str(plan.take_profit),
                     stop_order_id=result.stop.order_id, target_order_id=result.target.order_id,
                     stop_status=result.stop.status, target_status=result.target.status, verified_at=verified_at,
                     result_to_verification_ms=round(1000 * (verified_at - sent_at)),
                     request_to_verification_ms=round(1000 * (verified_at - pending.requested_at)),
                     quote_to_verification_ms=round(1000 * (verified_at - pending.quote_at)),
                     trigger_to_verification_ms=round(1000 * (verified_at - pending.trigger_at)))
        self.bracket, self.pending = result, None
        self.verified_exit_view = proof
        return step == "protect_profit"

    @staticmethod
    def quote(view):
        if view.broker == "Tradovate":
            return view.execution_quote, view.execution_quote_at
        return view.paper_quote, view.paper_quote_at

    def observe_price(self, view, journal, now):
        """Latch verified price movements, including quotes seen during fill checks."""
        position = self.bracket.position
        if not self._same_position(view) or not view.foreground:
            return None
        quote, quote_at = self.quote(view)
        if (view.execution_contract != self.execution_contract or not quote or quote_at is None
                or quote_at < self.started_at
                or not 0 <= now - quote_at <= self.QUOTE_MAX_AGE
                or self.last_quote_at is not None and quote_at < self.last_quote_at):
            return None
        bid, ask = quote
        sign = 1 if position.side == "buy" else -1
        mark = bid if sign == 1 else ask
        move = (mark - position.fill_price) * sign
        if quote_at != self.last_quote_at:
            self.last_quote_at = quote_at
            self.quote_samples += 1
            self.best_move = move if self.best_move is None else max(self.best_move, move)
            if move <= -2 and quote_at < self.adverse_deadline and not self.adverse_edit_until:
                self.adverse_edit_until = quote_at + self.AMEND_SECONDS
                self.trigger_at["cut_loss"] = quote_at
                self._record(journal, "adverse_move_detected", quote=str(mark), move_points=str(move))
            if move >= 1 and (self.previous_move is None or self.previous_move < 1):
                self.reversal_armed_until = quote_at + self.REVERSAL_SECONDS
            if move <= 0 and 0 < self.reversal_armed_until >= quote_at:
                self.reversal_armed_until = 0.0
                self.reversal_deadline = now + self.AMEND_SECONDS
                self.trigger_at["reversal_cut_loss"] = quote_at
                self._record(journal, "reversal_detected", quote=str(mark), move_points=str(move))
            if move < 4:
                self.profit_triggered = False
                self.trigger_at.pop("protect_profit", None)
                if self.profit_can_rearm:
                    self.attempts.pop("protect_profit", None)
                    self.profit_can_rearm = False
            elif move >= 5:
                self.profit_triggered = True
                self.trigger_at.setdefault("protect_profit", quote_at)
            self.previous_move = move
        return mark, move, sign

    def loss_trigger(self, now):
        if now < self.reversal_deadline:
            return "reversal_cut_loss", self.reversal_deadline
        if now < self.adverse_edit_until:
            return "cut_loss", self.adverse_edit_until
        return None, None

    def poll(self, view, monitor, journal, now):
        if self.pending is not None:
            return self._verify_pending(view, monitor, journal, now)
        if (self._same_account(view) and view.position == "flat" and view.working_orders == 0
                and 0 <= now - view.observed_at <= self.QUOTE_MAX_AGE):
            self.stop(journal, "position_closed")
            return True
        position = self.bracket.position
        if (not self._same_position(view) or not view.foreground
                or not self._matches_bracket_levels(view.position_evidence[0], position.take_profit, position.stop_loss)):
            self._condition(journal, "waiting_for_verified_position" if self.tradovate else
                            "waiting_for_verified_paper_position")
            return False
        quote = self.observe_price(view, journal, now)
        if quote is None:
            self._condition(journal, "waiting_for_fresh_execution_quote")
            return False
        mark, move, sign = quote
        quote_at = self.last_quote_at
        if self.profit_triggered:
            step, offset = "protect_profit", 3
            deadline = now + self.AMEND_SECONDS
        else:
            step, deadline = self.loss_trigger(now)
            if step is None:
                self._condition(journal, "tracking_price", quote=str(mark), move_points=str(move))
                return False
            offset = -4
        new_stop = position.fill_price + Decimal(sign * offset)
        if (self.attempts.get(step, 0) >= 2 or (new_stop - position.stop_loss) * sign <= 0
                or now < self.retry_at or (self.retry_after_quote_at is not None
                                           and quote_at <= self.retry_after_quote_at)):
            return False
        if (mark - new_stop) * sign <= 0:
            self._condition(journal, "market_at_or_through_stop", step=step, quote=str(mark),
                            requested_stop=str(new_stop))
            return False
        self._condition(journal, f"{step}_trigger_reached", quote=str(mark), move_points=str(move),
                        requested_stop=str(new_stop))
        # A fresh Positions row still shows the exact protected position and
        # both working exits. Use the last verified Orders receipt as provenance
        # and let the editor recheck the current row and both enabled prices.
        # The published change always requires a new native Orders read.
        proof = self.verified_exit_view
        if (self.tradovate or view.account_type != "paper" or view.working_order_evidence is not None
                or view.working_orders != 2
                or view.realized_pnl is None or view.realized_pnl != proof.realized_pnl
                or not 0 <= now - view.observed_at <= self.QUOTE_MAX_AGE):
            verified = self._verify(view, monitor, min(self.INSPECT_SECONDS, deadline - now))
            if verified is None:
                self._record(journal, "retry_wait", step=step, reason="working_exit_proof_unavailable")
                self.retry_at = time.monotonic() + 1.0
                return False
            proof, bracket = verified
            if (bracket.position, bracket.target, bracket.stop) != (position, self.bracket.target, self.bracket.stop):
                self.stop(journal, "working_exit_identity_changed")
                return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self._record(journal, "skipped", step=step, reason="window_expired_before_edit")
            return False
        self.attempts[step] = self.attempts.get(step, 0) + 1
        plan = PaperStopAdjustment(position.take_profit, new_stop)
        requested_at = time.monotonic()
        trigger_at = self.trigger_at.get(step, quote_at)
        self._record(journal, "requested", step=step, quote=str(mark), previous_stop=str(position.stop_loss),
                     requested_stop=str(new_stop), requested_at=requested_at, trigger_at=trigger_at,
                     quote_to_request_ms=round(1000 * (requested_at - quote_at)))
        result = monitor.amend_working_protection(proof, plan, timeout=remaining)
        sent_at = time.monotonic()
        self._record(journal, "editor_result", step=step, result=result,
                     request_to_result_ms=round(1000 * (sent_at - requested_at)))
        if result in self.PENDING_RESULTS:
            self.pending = _PendingStop(step, plan, trigger_at, quote_at, requested_at, sent_at)
            self.last_pending_check_at = None
            self.attempts[step] = 2
        elif result.partition(":")[0] in self.RETRYABLE_DRAFT_RESULTS:
            # The editor has confirmed that it never submitted this draft.
            self.retry_at = sent_at + self.EDIT_RETRY_SECONDS
            self.retry_after_quote_at = quote_at
            if step == "protect_profit":
                self.profit_can_rearm = True
        else:
            self.attempts[step] = 2
        return False

    def stop(self, journal, reason):
        self._record(journal, "ended", reason=reason, awaiting_verification=self.pending is not None,
                     quote_samples=self.quote_samples,
                     best_move_points=str(self.best_move) if self.best_move is not None else None,
                     last_condition=self.last_condition)
