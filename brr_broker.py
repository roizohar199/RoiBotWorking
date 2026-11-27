"""Native BRR stop orders with exact ownership and structural exit verification."""

from dataclasses import asdict, dataclass
from decimal import Decimal
import time

from paper_strategy_handoff import (
    LEGACY_POSITION_STATE_PATH, PAPER_ACCOUNT_KEY_FIELD, PAPER_BROKER,
    Q24L_JOURNAL_DIR, assert_no_legacy_paper_reservation, assert_no_q24l_paper_reservation,
    paper_account_key,
)
from position_guard import WindowsAccountReader, tradovate_execution_alias
from post_entry_verification import _tick_aligned
from q24l_paper import MAX_ENTRY_AGE, PaperJournal, TERMINAL_NO_FILL, utc
from q24l_paper_snapshot import CONTRACT, ORDER_ID, TICK, PaperBaseline, PaperSnapshotReader, SnapshotUnverified
from q24l_paper_ticket import PostCommitRefusal


_PENDING_GRACE_SECONDS = 4
_ACK_TIMEOUT_SECONDS = 12
_POLL_SECONDS = .5


class BrrBrokerError(RuntimeError):
    """An exact native order could not be reconciled safely."""


@dataclass(frozen=True)
class BrrStopPlan:
    ticker: str
    side: str
    close: int
    expires_at: int
    entry: Decimal
    stop: Decimal
    target: Decimal

    @classmethod
    def from_packet(cls, packet):
        return cls(packet.ticker, packet.order_side, packet.bar_close, packet.expires_at,
                   packet.entry_price, packet.stop_price, packet.target_price)

    @property
    def signal_id(self):
        return f"brr|{self.ticker}|{self.close}|{self.side}"

    @property
    def exit_side(self):
        return "sell" if self.side == "buy" else "buy"

    def validate(self, contract):
        prices = self.entry, self.stop, self.target
        if (self.ticker != f"CME_MINI:{contract}" or self.side not in {"buy", "sell"}
                or type(self.close) is not int or self.close <= 0 or self.close % 60
                or type(self.expires_at) is not int or self.expires_at % 60
                or not self.close < self.expires_at <= self.close + 30 * 60
                or not all(_tick_aligned(price, TICK) for price in prices)):
            raise BrrBrokerError("BRR_INVALID_STOP_PLAN")
        if not (self.stop < self.entry < self.target if self.side == "buy"
                else self.target < self.entry < self.stop):
            raise BrrBrokerError("BRR_INVALID_BRACKET_DIRECTION")


class BrrBroker:
    """Own one dated contract's verified native stop, including across restarts."""

    def __init__(self, profile, cfg, *, folder=Q24L_JOURNAL_DIR, wall=time.time,
                 clock=time.monotonic, reader_factory=WindowsAccountReader):
        self._broker = getattr(profile, "broker", PAPER_BROKER)
        self._account, self._contract = profile.account, profile.contract
        self._clock, self._wall, self._folder = clock, wall, folder
        self._account_key = paper_account_key(self._account, broker_name=self._broker)
        self._scope = {"broker_name": self._broker}
        if not CONTRACT.fullmatch(self._contract):
            raise BrrBrokerError("BRR_DATED_CONTRACT_REQUIRED")
        scope = f"brr|{self._broker}|{profile.page}|{self._account}|{self._contract}"
        # Share the managed-order ownership namespace with Q24L. This also
        # interlocks a standalone Q24L process with unresolved BRR ownership.
        self._journal = PaperJournal(folder, scope, **self._scope)
        try:
            self._state = self._journal.state()
        except (OSError, ValueError) as error:
            raise BrrBrokerError("BRR_SAVED_OWNERSHIP_UNREADABLE") from error
        self._validate_saved_state()
        self._reader_factory = reader_factory
        self._cfg, self._timezone = cfg, profile.paper_clock_offset
        self._reader = None
        self._snapshot = self._ticket = None
        self._next_poll = 0
        self._wait_since = self._last_wait = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if self._reader is not None:
            self._reader.close()
            self._reader = self._snapshot = self._ticket = None

    @property
    def busy(self):
        return self._state is not None and self._state["status"] == "pending"

    def _ensure_adapter(self):
        if self._reader is not None:
            return
        from brr_ticket import PaperStopTicket, TradovateStopTicket

        reader = self._reader_factory(self._cfg)
        try:
            options = dict(account=self._account, contract=self._contract, account_timezone=self._timezone)
            if self._broker == PAPER_BROKER:
                snapshot = PaperSnapshotReader(reader, **options)
                ticket = PaperStopTicket(reader, self._account, self._contract, open_on_demand=True)
            else:
                from q24l_tradovate import TradovateSnapshotReader

                snapshot = TradovateSnapshotReader(reader, **options)
                ticket = TradovateStopTicket(reader, self._account, self._contract, snapshot=snapshot,
                                             open_on_demand=True)
        except BaseException:
            reader.close()
            raise
        self._reader, self._snapshot, self._ticket = reader, snapshot, ticket
        if self.busy:
            self._snapshot.window_id = self._state["window_id"]

    def _saved_plan(self):
        fields = dict(self._state["plan"])
        fields.update({label: Decimal(fields[label]) for label in ("entry", "stop", "target")})
        return BrrStopPlan(**fields)

    def _validate_saved_state(self):
        if self._state is None:
            return
        try:
            state = self._state
            if (state["strategy"] != "BRR" or state[PAPER_ACCOUNT_KEY_FIELD] != self._account_key
                    or state["status"] not in {"pending", "terminal"}):
                raise ValueError
            plan = self._saved_plan()
            plan.validate(self._contract)
            if state["status"] == "terminal":
                return
            order_id, children = state["parent_id"], state["child_ids"]
            ids, cancel_requested = state["baseline_ids"], state["cancel_requested_at"]
            times = state["baseline_time"], state["submitted_at"]
            if (type(state["window_id"]) is not int or state["window_id"] <= 0
                    or not all(type(value) in (int, float) for value in times)
                    or not 0 < times[0] <= times[1] < plan.expires_at
                    or times[1] < plan.close
                    or type(state["protected"]) is not bool or state["protected"] and children is None
                    or cancel_requested is not None and (type(cancel_requested) not in (int, float)
                        or not times[1] <= cancel_requested)
                    or not isinstance(ids, list) or len(ids) != len(set(ids))
                    or any(not isinstance(item, str) or ORDER_ID.fullmatch(item) is None for item in ids)
                    or order_id is not None and (ORDER_ID.fullmatch(order_id) is None or order_id in ids)
                    or children is not None and (not isinstance(children, list) or len(set(children)) != 2
                        or order_id is None or order_id in children
                        or any(not isinstance(item, str) or ORDER_ID.fullmatch(item) is None or item in ids
                               for item in children))):
                raise ValueError
        except (KeyError, TypeError, ValueError, ArithmeticError, BrrBrokerError) as error:
            raise BrrBrokerError("BRR_SAVED_OWNERSHIP_UNVERIFIED") from error

    def _record(self, journal, event, **details):
        self._journal.record(event, strategy="BRR", **details)
        journal.record("brr_" + event, **details)

    def _save(self, state):
        self._journal.save(state)
        self._state = state

    def _shared_slot(self):
        assert_no_legacy_paper_reservation(LEGACY_POSITION_STATE_PATH, self._account, **self._scope)
        assert_no_q24l_paper_reservation(self._folder, self._account, **self._scope)

    def start(self, packet, fresh_signal, journal):
        """Submit once, only after native baseline and fresh source verification."""
        if self.busy or packet.status != "pending" or not packet.event_fresh(self._wall()):
            return False
        plan = BrrStopPlan.from_packet(packet)
        plan.validate(self._contract)
        if self._state is not None and plan.close <= self._saved_plan().close:
            return False
        if not fresh_signal():
            return False
        self._shared_slot()
        self._ensure_adapter()
        try:
            baseline = self._snapshot.baseline()
        except SnapshotUnverified as error:
            self._record(journal, "entry_not_submitted", signal_id=plan.signal_id, reason=str(error))
            return False

        def admission():
            now = self._wall()
            return plan.close <= now < min(plan.close + MAX_ENTRY_AGE, plan.expires_at) and fresh_signal()

        def before_dispatch():
            self._shared_slot()
            if self.busy or not admission():
                raise BrrBrokerError("BRR_ADMISSION_CHANGED_BEFORE_DISPATCH")
            now = self._wall()
            if not baseline.observed_at.timestamp() <= now < min(plan.close + MAX_ENTRY_AGE, plan.expires_at):
                raise BrrBrokerError("BRR_DISPATCH_CLOCK_OR_BASELINE_UNVERIFIED")
            self._save({
                "strategy": "BRR", "status": "pending", PAPER_ACCOUNT_KEY_FIELD: self._account_key,
                "plan": asdict(plan), "submitted_at": now, "baseline_time": baseline.observed_at.timestamp(),
                "baseline_ids": sorted(baseline.order_ids), "window_id": baseline.window_id,
                "parent_id": None, "child_ids": None, "cancel_requested_at": None, "protected": False,
            })
            self._record(journal, "stop_dispatch_committed", signal_id=plan.signal_id, side=plan.side,
                         contract=self._contract, stop_entry=plan.entry, stop_loss=plan.stop,
                         take_profit=plan.target, expires_at=plan.expires_at)

        if not admission():
            return False
        try:
            result = self._ticket.submit(
                plan.side, plan.entry, stop_loss=plan.stop, take_profit=plan.target, admission=admission,
                before_dispatch=before_dispatch, expires_at=utc(plan.expires_at).astimezone(self._timezone),
                on_ticket_event=lambda event, **details: self._record(journal, event, signal_id=plan.signal_id, **details),
            )
        except Exception as error:
            if not self.busy:
                raise
            result = f"DISPATCH_UNCERTAIN:{type(error).__name__}"
        self._record(journal, "stop_submission_result", signal_id=plan.signal_id, result=str(result))
        if isinstance(result, PostCommitRefusal) and self.busy:
            self._finish(plan, journal, "CONFIRMED_NOT_SUBMITTED")
            return False
        if self.busy:
            self._snapshot.window_id = self._state["window_id"]
            self._next_poll = 0
            self._last_wait = self._wait_since = None
        return self.busy

    def _finish(self, plan, journal, outcome):
        self._save(dict(self._state, status="terminal", outcome=outcome))
        self._record(journal, "ownership_released", signal_id=plan.signal_id, outcome=outcome,
                     parent_order_id=self._state["parent_id"], child_order_ids=self._state["child_ids"])

    def _baseline(self):
        state = self._state
        return PaperBaseline(self._account, self._contract, state["window_id"], utc(state["baseline_time"]),
                             frozenset(state["baseline_ids"]))

    def _matching_parent(self, book, plan, baseline):
        if (book.account, book.contract, book.window_id) != (baseline.account, baseline.contract, baseline.window_id):
            raise SnapshotUnverified("BRR_ORDER_SNAPSHOT_SCOPE_MISMATCH")
        state = self._state
        submitted = utc(state["submitted_at"])
        if book.observed_at < submitted:
            raise SnapshotUnverified("BRR_ORDER_SNAPSHOT_PREDATES_SUBMISSION")
        parent_id = state["parent_id"]
        matches = [
            row for row in book.orders if row.order_id not in baseline.order_ids
            and (parent_id is None or row.order_id == parent_id)
            and row.contract == self._contract and row.side == plan.side and row.quantity == 1
            and row.order_type == "stop" and row.limit_price is None and row.stop_price == plan.entry
            and submitted.replace(microsecond=0) <= row.placing_time <= book.observed_at.replace(microsecond=0)
        ]
        if len(matches) > 1 or not matches and any(row.order_id == parent_id for row in book.orders):
            raise SnapshotUnverified("BRR_NATIVE_STOP_PARENT_AMBIGUOUS_OR_CHANGED")
        if not matches:
            return None
        parent = matches[0]
        if parent.status == "filled" and _tick_aligned(parent.fill_price, TICK):
            return parent
        if parent.status != "filled" and parent.fill_price is None:
            return parent
        raise SnapshotUnverified("BRR_NATIVE_STOP_FILL_FIELDS_UNVERIFIED")

    def _match_children(self, rows, parent, plan, baseline, *, state):
        opposite = plan.exit_side
        parent_id = parent.order_id
        candidates = [row for row in rows if row.order_id != parent_id
                      and row.order_id not in baseline.order_ids and row.contract == self._contract
                      and row.side == opposite and row.quantity == 1 and row.placing_time >= parent.placing_time]
        target_types, stop_types = ({"take profit", "limit"}, {"stop loss", "stop"}) if self._broker == "Tradovate" else (
            {"take profit"}, {"stop loss"})
        targets = [row for row in candidates if row.order_type in target_types
                   and row.limit_price == plan.target and row.stop_price is None]
        stops = [row for row in candidates if row.order_type in stop_types
                 and row.stop_price == plan.stop and row.limit_price is None]
        if len(targets) != 1 or len(stops) != 1:
            raise SnapshotUnverified("BRR_NATIVE_EXIT_TYPES_OR_ABSOLUTE_PRICES_UNVERIFIED")
        target, stop = targets[0], stops[0]
        ids = [target.order_id, stop.order_id]
        if (len(set(ids)) != 2 or target.placing_time != stop.placing_time
                or self._state["child_ids"] is not None and self._state["child_ids"] != ids):
            raise SnapshotUnverified("BRR_NATIVE_EXIT_OWNERSHIP_CHANGED")
        if state == "inactive":
            if target.placing_time != parent.placing_time:
                raise SnapshotUnverified("BRR_PENDING_EXIT_TIMES_DO_NOT_MATCH_PARENT")
        if state in {"inactive", "working"}:
            if len(rows) != 2 or any(row.status != state or row.fill_price is not None for row in (target, stop)):
                raise SnapshotUnverified("BRR_EXPECTED_TWO_EXACT_NATIVE_EXITS")
        return target, stop

    def _pending_exits(self, order_book, parent, plan, baseline):
        parent_prices = parent.take_profit, parent.stop_loss
        if (parent_prices != (plan.target, plan.stop)
                and not (self._broker == "Tradovate" and parent_prices == (None, None))):
            raise SnapshotUnverified("BRR_PENDING_STOP_PARENT_PROTECTION_UNVERIFIED")
        exits = [row for row in order_book.active_orders if row.order_id != parent.order_id]
        return self._match_children(exits, parent, plan, baseline, state="inactive")

    def _open_exits(self, order_book, parent, plan, baseline, first, second):
        positions = second.position_evidence or ()
        if (first.position != "open" or first.position_evidence != positions or len(positions) != 1
                or first.working_orders != 2 or second.working_orders != 2
                or second.observed_at <= first.observed_at):
            raise SnapshotUnverified("BRR_NATIVE_POSITION_CHANGED_DURING_EXIT_VERIFICATION")
        position = positions[0]
        allowed = {self._contract}
        if self._broker == "Tradovate":
            allowed.add(tradovate_execution_alias(self._contract))
        if (position.contract not in allowed or position.side != plan.side or position.quantity != 1
                or position.fill_price != parent.fill_price
                or position.take_profit not in (None, plan.target) or position.stop_loss not in (None, plan.stop)):
            raise SnapshotUnverified("BRR_NATIVE_FILL_OR_PROTECTION_POSITION_MISMATCH")
        return self._match_children(order_book.active_orders, parent, plan, baseline, state="working")

    def _closed_exits(self, history, parent, plan, baseline):
        if (history is None or parent not in history.orders or parent.closing_time is None):
            raise SnapshotUnverified("BRR_CLOSED_PARENT_HISTORY_UNVERIFIED")
        target, stop = self._match_children(history.orders, parent, plan, baseline, state="history")
        actual = [row for row in (target, stop) if row.status == "filled" and _tick_aligned(row.fill_price, TICK)]
        cancelled = [row for row in (target, stop) if row.status == "cancelled" and row.fill_price is None]
        if (len(actual) != 1 or len(cancelled) != 1 or actual[0].closing_time is None
                or cancelled[0].closing_time is None
                or not parent.closing_time <= actual[0].closing_time <= cancelled[0].closing_time):
            raise SnapshotUnverified("BRR_CLOSED_OCO_HISTORY_UNVERIFIED")
        return target, stop

    def _verify_new_parent(self, order_book, history, parent, plan, baseline, first, second):
        # A matching trigger and placing timestamp alone could be another
        # stop, especially when the native invoke result was uncertain.
        parent_prices = parent.take_profit, parent.stop_loss
        if parent_prices == (plan.target, plan.stop):
            return
        if parent_prices != (None, None):
            raise SnapshotUnverified("BRR_NEW_STOP_PARENT_BRACKET_CONFLICT")
        if parent.status == "working":
            self._pending_exits(order_book, parent, plan, baseline)
        elif parent.status == "filled" and second.position == "open":
            self._open_exits(order_book, parent, plan, baseline, first, second)
        elif parent.status == "filled":
            self._closed_exits(history, parent, plan, baseline)
        elif parent.status not in TERMINAL_NO_FILL or parent.expiry_time != utc(plan.expires_at):
            raise SnapshotUnverified("BRR_NEW_STOP_PARENT_OWNERSHIP_UNVERIFIED")

    def _cancel(self, plan, parent, journal, reason):
        if self._state["cancel_requested_at"] is not None:
            return

        def commit():
            self._save(dict(self._state, cancel_requested_at=self._wall()))
            self._record(journal, "stop_cancellation_committed", signal_id=plan.signal_id,
                         parent_order_id=parent.order_id, reason=reason)

        result = self._ticket.cancel(parent.working_evidence(), before_cancel=commit)
        self._record(journal, "stop_cancellation_result", signal_id=plan.signal_id,
                     parent_order_id=parent.order_id, reason=reason, result=str(result))

    def _remember_children(self, plan, journal, children, *, filled=False):
        target, stop = children
        ids = [target.order_id, stop.order_id]
        if self._state["child_ids"] == ids and (not filled or self._state["protected"]):
            return
        self._save(dict(self._state, child_ids=ids, protected=self._state["protected"] or filled))
        self._record(journal, "native_protection_verified", signal_id=plan.signal_id,
                     parent_order_id=self._state["parent_id"], filled=filled, target_order_id=ids[0],
                     stop_order_id=ids[1], take_profit=plan.target, stop_loss=plan.stop)

    def _report_wait(self, plan, journal, error, *, fatal):
        reason = str(error)
        if reason != self._last_wait:
            self._record(journal, "native_observation_unverified", signal_id=plan.signal_id, reason=reason)
            self._last_wait = reason
        if self._wait_since is None:
            self._wait_since = self._clock()
        if fatal and self._clock() - self._wait_since >= _ACK_TIMEOUT_SECONDS:
            raise BrrBrokerError("BRR_NATIVE_OWNERSHIP_UNRESOLVED: " + reason)

    def poll(self, last_packet, journal, *, cancel_pending=False):
        """Read authenticated native order state and cancel only the owned parent."""
        if not self.busy or self._clock() < self._next_poll:
            return
        self._ensure_adapter()
        self._next_poll = self._clock() + _POLL_SECONDS
        plan, baseline = self._saved_plan(), self._baseline()
        submitted = utc(self._state["submitted_at"])
        invalidate = (last_packet is not None and last_packet.ticker == plan.ticker
                      and last_packet.last_canceled == plan.close)
        cancel_reason = ("restart_recovery" if cancel_pending else "source_invalidated" if invalidate
                         else "native_expiry" if self._wall() >= plan.expires_at else None)
        second = None
        try:
            first = self._snapshot.positions()
            try:
                book = self._snapshot.orders(placed_at_or_after=submitted)
                parent = self._matching_parent(book, plan, baseline)
                history = None
                if parent is None or parent.status in TERMINAL_NO_FILL or (
                        parent.status == "filled" and first.position == "flat"):
                    history = self._snapshot.orders(history=True, placed_at_or_after=submitted)
                    witnessed = self._matching_parent(history, plan, baseline)
                    if witnessed is not None:
                        parent = witnessed
            finally:
                second = self._snapshot.positions()
            if parent is None:
                raise SnapshotUnverified("BRR_NEW_NATIVE_STOP_ID_UNVERIFIED")
            if parent.order_id != self._state["parent_id"]:
                self._verify_new_parent(book, history, parent, plan, baseline, first, second)
                self._save(dict(self._state, parent_id=parent.order_id))
                self._record(journal, "stop_parent_identified", signal_id=plan.signal_id,
                             parent_order_id=parent.order_id, status=parent.status)
            if parent.status == "working":
                if parent.expiry_time is not None and parent.expiry_time != utc(plan.expires_at):
                    cancel_reason = "native_expiry_mismatch"
                if cancel_reason is None:
                    try:
                        children = self._pending_exits(book, parent, plan, baseline)
                    except SnapshotUnverified:
                        if self._wall() - self._state["submitted_at"] >= _PENDING_GRACE_SECONDS:
                            self._cancel(plan, parent, journal, "pending_structural_exits_unverified")
                        raise
                    self._remember_children(plan, journal, children)
                else:
                    self._cancel(plan, parent, journal, cancel_reason)
                    raise SnapshotUnverified("BRR_WAITING_FOR_NATIVE_CANCELLATION_RESULT")
            elif parent.status == "filled" and second.position == "open":
                children = self._open_exits(book, parent, plan, baseline, first, second)
                self._remember_children(plan, journal, children, filled=True)
            elif (first.position == second.position == "flat" and first.working_orders == second.working_orders == 0
                    and second.observed_at > first.observed_at and not book.active_orders):
                if parent.status in TERMINAL_NO_FILL and history is not None and parent in history.orders:
                    self._finish(plan, journal, "NO_FILL_" + parent.status.upper())
                elif parent.status == "filled":
                    self._closed_exits(history, parent, plan, baseline)
                    self._finish(plan, journal, "FILLED_AND_BRACKET_CLOSED")
                else:
                    raise SnapshotUnverified("BRR_NATIVE_STOP_STILL_SETTLING")
            else:
                raise SnapshotUnverified("BRR_NATIVE_STOP_STILL_SETTLING")
        except SnapshotUnverified as error:
            # Pending ownership stays durable while the UI or working book is
            # incomplete. Previously verified protection remains broker-side.
            self._report_wait(plan, journal, error,
                              fatal=not self._state["protected"] or second is not None and second.position == "open")
        else:
            self._last_wait = self._wait_since = None
