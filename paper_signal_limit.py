"""Native Paper limit entries with bounded quotes and durable order ownership."""

from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
import time

from paper_strategy_handoff import (
    LEGACY_POSITION_STATE_PATH, PAPER_ACCOUNT_KEY_FIELD, PAPER_BROKER, Q24L_JOURNAL_DIR, PaperStrategyHandoffBlocked,
    assert_no_legacy_paper_reservation, assert_no_q24l_paper_reservation, paper_account_key,
)
from position_guard import WindowsAccountReader
from post_entry_verification import _price, fill_relative_bracket
from q24l_paper import PaperJournal, TERMINAL_NO_FILL, utc
from q24l_paper_cutoff import PaperCutoffAttempt, PaperPositionCutoff
from q24l_paper_snapshot import (
    ORDER_ID, PaperBaseline, PaperSnapshotReader, SnapshotUnverified,
    find_entry, pending_children, prove_closed,
)
from q24l_paper_ticket import PaperLimitTicket, PostCommitRefusal, _QUOTE, _label


class CappedLimitTicket(PaperLimitTicket):
    recheck_after_commit = True
    recheck_cancel_after_commit = True

    def submit_signal(self, plan, *, admission, before_dispatch, expires_at, on_ticket_event):
        self.plan = plan
        bracket = fill_relative_bracket(plan.limit, plan.side, *plan.bracket_ticks)
        return self._submit_order(plan.side, plan.limit, bracket, plan.bracket_ticks, admission=admission,
                                  before_dispatch=before_dispatch, expires_at=expires_at,
                                  on_ticket_event=on_ticket_event)

    def _entry_pending(self, nodes, side, entry_price):
        quotes = []
        for direction in ("sell", "buy"):
            button = self._side_button(nodes, direction)
            match = _QUOTE.fullmatch(_label(button)) if button is not None else None
            quotes.append(_price(match[2]) if match and match[1] == direction else None)
        return self.plan.quote_inside_band(*quotes)


class PaperSignalLimitRoute:
    """Block the shared slot until the exact native entry and its exits reconcile."""

    ticket_class = CappedLimitTicket
    holding_seconds = None

    def __init__(self, profile, cfg, *, folder=Q24L_JOURNAL_DIR, wall=time.time, clock=time.monotonic):
        if profile.broker != PAPER_BROKER or cfg["position_guard"].get("paper_only") is not True:
            raise ValueError(f"{self.strategy} execution requires the pinned TradingView Paper account")
        self.profile, self.cfg = profile, cfg
        self.wall, self.clock = wall, clock
        self.folder = folder
        self.account_key = paper_account_key(profile.account)
        self.journal = PaperJournal(folder, f"{self.strategy.lower()}|{profile.page}|{profile.account}|{profile.contract}")
        self.state = self.journal.state()
        self.reader = self.snapshot = self.ticket = None
        self.next_poll = 0.0
        self.last_status = None
        if self.state is not None:
            plan = self._plan()
            if (self.state.get("strategy") != self.strategy or self.state.get(PAPER_ACCOUNT_KEY_FIELD) != self.account_key
                    or self.state.get("status") not in ("pending", "terminal")
                    or not plan.valid(profile.contract)):
                raise ValueError(f"{self.strategy} native ownership state could not be verified")
            if self.busy:
                self._baseline()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        if self.reader is not None:
            self.reader.close()

    @property
    def busy(self):
        return self.state is not None and self.state["status"] == "pending"

    def _plan(self):
        return self.plan_class(**self.state["plan"])

    def _baseline(self):
        state = self.state
        ids = state["baseline_ids"]
        adopted = [state.get("parent_id"), *(state.get("child_ids") or [])]
        if (type(state["window_id"]) is not int or state["window_id"] <= 0
                or not isinstance(ids, list) or len(ids) != len(set(ids))
                or not 0 < state["baseline_time"] <= state["submitted_at"]
                or not self._plan().admission(state["submitted_at"])
                or any(not isinstance(id_, str) or not ORDER_ID.fullmatch(id_) for id_ in ids)
                or any(id_ is not None and (not isinstance(id_, str) or not ORDER_ID.fullmatch(id_) or id_ in ids)
                       for id_ in adopted)
                or len(set(adopted)) != len(adopted) or state.get("child_ids") and len(adopted) != 3):
            raise ValueError(f"{self.strategy} baseline and native order IDs could not be verified")
        return PaperBaseline(self.profile.account, self.profile.contract, state["window_id"],
                             utc(state["baseline_time"]), frozenset(ids))

    def _adapter(self):
        if self.reader is None:
            reader = WindowsAccountReader(self.cfg)
            try:
                self.snapshot = PaperSnapshotReader(reader, account=self.profile.account,
                                                    contract=self.profile.contract,
                                                    account_timezone=self.profile.paper_clock_offset)
                self.ticket = self.ticket_class(reader, self.profile.account, self.profile.contract,
                                                open_on_demand=True)
            except BaseException:
                reader.close()
                raise
            self.reader = reader
        if self.busy:
            self.snapshot.window_id = self.state["window_id"]

    def _record(self, run, event, **fields):
        fields = {key: str(value) if isinstance(value, Decimal) else value for key, value in fields.items()}
        self.journal.record(event, strategy=self.strategy, **fields)
        run.record(self.strategy.lower() + "_" + event, **fields)

    def _save(self, state):
        self.journal.save(state)
        self.state = state

    def _slot(self):
        assert_no_legacy_paper_reservation(LEGACY_POSITION_STATE_PATH, self.profile.account)
        assert_no_q24l_paper_reservation(self.folder, self.profile.account)

    def start(self, plan, run, *, signal_check=None):
        if (self.busy or not plan.valid(self.profile.contract) or not plan.admission(self.wall())
                or self.state and plan.close <= self._plan().close):
            return False
        try:
            self._slot()
        except PaperStrategyHandoffBlocked as error:
            self._record(run, "entry_skipped", reason=str(error))
            return False
        self._adapter()
        try:
            baseline = self.snapshot.baseline()
        except SnapshotUnverified as error:
            self._record(run, "entry_skipped", reason=str(error))
            return False

        def admission():
            return plan.admission(self.wall())

        def commit():
            self._slot()
            if signal_check is not None and not signal_check(self.reader):
                self._record(run, "entry_skipped", reason="original signal not verified at dispatch", close=plan.close)
                raise ValueError("Original signal not verified at dispatch")
            now = self.wall()
            if self.busy or not plan.admission(now):
                raise ValueError(f"{self.strategy} dispatch window closed")
            self._save({"strategy": self.strategy, "status": "pending", PAPER_ACCOUNT_KEY_FIELD: self.account_key,
                        "plan": asdict(plan), "submitted_at": now, "baseline_time": baseline.observed_at.timestamp(),
                        "baseline_ids": sorted(baseline.order_ids), "window_id": baseline.window_id,
                        "parent_id": None, "child_ids": None})
            self._record(run, "limit_dispatch_committed", close=plan.close, reference=plan.reference,
                         limit=plan.limit, side=plan.side,
                         target_ticks=plan.bracket_ticks[0], stop_ticks=plan.bracket_ticks[1])

        if not admission():
            return False
        result = self.ticket.submit_signal(
            plan, admission=admission, before_dispatch=commit,
            expires_at=utc(plan.gtd).astimezone(self.profile.paper_clock_offset),
            on_ticket_event=lambda event, **fields: self._record(run, event, **fields))
        self._record(run, "submission_result", result=str(result))
        if isinstance(result, PostCommitRefusal) and self.busy:
            self._finish(run, "CONFIRMED_NOT_SUBMITTED")
        if self.busy:
            self.next_poll = 0.0
        return self.busy

    def _finish(self, run, outcome, **fields):
        self._save(dict(self.state, status="terminal", outcome=outcome))
        self._record(run, "ownership_released", outcome=outcome, **fields)
        self.last_status = None

    def poll(self, run):
        if not self.busy or self.clock() < self.next_poll:
            return
        self.next_poll = self.clock() + .5
        self._adapter()
        try:
            self._poll(run)
        except SnapshotUnverified as error:
            if str(error) != self.last_status:
                self.last_status = str(error)
                self._record(run, "awaiting_native_proof", reason=self.last_status)

    def _poll(self, run):
        plan, baseline, state = self._plan(), self._baseline(), self.state
        submitted = utc(state["submitted_at"])
        earliest_row = submitted.replace(microsecond=0)
        kwargs = dict(side=plan.side, cap=plan.limit, submitted_at=submitted, entry_id=state["parent_id"])
        before = self.snapshot.positions()
        history = None
        try:
            book = self.snapshot.orders(placed_at_or_after=earliest_row)
            parent = find_entry(book, baseline, **kwargs)
            if parent is None or parent.status != "working":
                history = self.snapshot.orders(history=True, placed_at_or_after=earliest_row)
                parent = find_entry(history, baseline, **kwargs) or parent
        finally:
            after = self.snapshot.positions()
        if parent is None:
            raise SnapshotUnverified("OWNED_LIMIT_NOT_YET_IDENTIFIED")
        if parent.order_id != state["parent_id"]:
            self._save(dict(state, parent_id=parent.order_id))
        if parent.status == "working":
            if self.wall() >= plan.expires_at:
                self._cancel(run, parent)
            else:
                children = pending_children(book, baseline, parent, side=plan.side, cap=plan.limit,
                                            bracket_ticks=plan.bracket_ticks)
                self._remember_children(children)
            return
        if parent.status in TERMINAL_NO_FILL and history is not None and parent in history.orders:
            if (before.position == after.position == "flat" and before.working_orders == after.working_orders == 0
                    and after.observed_at > before.observed_at and not book.active_orders):
                self._finish(run, "NO_FILL_" + parent.status.upper())
            return
        if parent.status != "filled" or parent.closing_time is None:
            raise SnapshotUnverified("WAITING_FOR_TIMED_NATIVE_FILL")
        if after.position == "flat" and after.working_orders == 0:
            if not (before.position == "flat" and before.working_orders == 0 and history is not None
                    and not book.active_orders and after.observed_at > before.observed_at):
                return
            self._closed(run, plan, baseline, parent, history)
        elif after.position == "open":
            self._protect_or_close(run, plan, baseline, parent)

    def _cancel(self, run, parent):
        if self.state.get("cancel_requested_at") is not None:
            return

        def commit():
            self._save(dict(self.state, cancel_requested_at=self.wall()))

        result = self.ticket.cancel(parent.working_evidence(), before_cancel=commit)
        if result != self.last_status:
            self.last_status = result
            self._record(run, "entry_cancel_result", entry_order_id=parent.order_id, result=str(result))

    def _remember_children(self, children):
        ids = [child.order_id for child in children]
        if self.state.get("child_ids") not in (None, ids):
            raise SnapshotUnverified("OWNED_LIMIT_BRACKET_CHANGED")
        if self.state.get("child_ids") is None:
            self._save(dict(self.state, child_ids=ids))

    def _protect_or_close(self, run, plan, baseline, parent):
        opened, proof = self.snapshot.protected(
            baseline, parent, side=plan.side, cap=plan.limit, expected_child_ids=self.state.get("child_ids"),
            bracket_ticks=plan.bracket_ticks)
        if proof.target is None or proof.stop is None:
            raise SnapshotUnverified(proof.reason)
        self._remember_children((proof.target, proof.stop))
        late = parent.closing_time.timestamp() >= plan.expires_at
        invalid_entry = late or not plan.accepts_fill(parent.fill_price)
        if proof.status != "FILLED_PROTECTED":
            if proof.status == "FILLED_PROTECTED_DISTANCE_MISMATCH" and not self.state.get("amendment_attempted"):
                self._save(dict(self.state, amendment_attempted=True))
                result = self.reader.amend_working_protection(opened, proof.plan, self.clock() + 3)
                self._record(run, "protection_reanchor", result=result, **proof.journal_fields())
            raise SnapshotUnverified(proof.reason)
        if not self.state.get("fill_verified"):
            self._save(dict(self.state, fill_verified=True))
            self._record(run, "fill_protection_verified", late_fill=late, invalid_entry=invalid_entry,
                         **proof.journal_fields())
        if not invalid_entry and self.holding_seconds is None:
            self._on_protected(run, opened, proof)
            self.next_poll = self.clock() + 2
            return
        cutoff = int(parent.closing_time.timestamp()) if invalid_entry else plan.close + self.holding_seconds
        if self.wall() < cutoff or self.state.get("close_attempt"):
            self.next_poll = self.clock() + (2 if self.wall() < cutoff - 2 else .5)
            return
        closer = PaperPositionCutoff(self.snapshot, wall=self.wall, bracket_ticks=plan.bracket_ticks)

        def commit(attempt):
            self._save(dict(self.state, close_attempt=attempt.journal_fields()))

        result = closer.close(baseline, parent, expected_child_ids=self.state["child_ids"],
                              cutoff_at=cutoff, before_close=commit)
        if result != self.last_status:
            self.last_status = result
            self._record(run, "timed_close_result", invalid_entry=invalid_entry, result=str(result))

    def _on_protected(self, run, opened, proof):
        pass

    def _closed(self, run, plan, baseline, parent, history):
        ids = self.state.get("child_ids")
        if ids is None:
            opposite = "sell" if plan.side == "buy" else "buy"
            ownership = set()
            for anchor in (parent.fill_price, plan.limit):
                bracket = fill_relative_bracket(anchor, plan.side, *plan.bracket_ticks)
                exits = [row.order_id for row in history.orders if row.order_id not in baseline.order_ids
                     and row.contract == plan.contract and row.side == opposite and row.quantity == 1
                     and row.placing_time >= parent.placing_time and (
                         row.order_type == "take profit" and row.limit_price == bracket.take_profit
                         or row.order_type == "stop loss" and row.stop_price == bracket.stop_loss)]
                if len(exits) == 2:
                    ownership.add(frozenset(exits))
            if len(ownership) != 1:
                raise SnapshotUnverified("CLOSED_LIMIT_BRACKET_IDENTITIES_UNVERIFIED")
            ids = ownership.pop()
        saved = self.state.get("close_attempt")
        if saved is not None:
            attempt = PaperCutoffAttempt(
                saved["account"], saved["contract"], saved["window_id"], saved["entry_order_id"],
                frozenset(saved["child_order_ids"]), frozenset(saved["pre_close_order_ids"]),
                datetime.fromisoformat(saved["pre_close_inventory_at_utc"]),
                datetime.fromisoformat(saved["close_intent_recorded_at_utc"]),
                int(datetime.fromisoformat(saved["cutoff_at_utc"]).timestamp()))
            closer = PaperPositionCutoff(self.snapshot, wall=self.wall, bracket_ticks=plan.bracket_ticks)
            closed = closer.reconcile(baseline, parent, attempt)
        else:
            closed = prove_closed(baseline, parent, history, side=plan.side, cap=plan.limit, expected_child_ids=ids)
        self._finish(run, "CLOSED", **closed.journal_fields())
