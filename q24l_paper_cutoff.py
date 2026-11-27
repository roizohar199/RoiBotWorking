"""Opt-in native close action for an owned Q24L Paper position at cutoff."""

import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from paper_bracket_editor import _invoke, _label, _single
from position_guard import approved_accounts, is_position_row
from post_entry_verification import (
    _contract, _quantity, _side, _tick_aligned, fill_relative_bracket, read_position_evidence,
)
from q24l_paper_snapshot import (
    CONTRACT, ORDER_ID, PAPER, SL_TICKS, TICK, TP_TICKS, PaperBaseline, PaperOrder,
    SnapshotUnverified, _fill_within_cap, _require, _same_scope, _utc, point_value_usd, prove_protection,
)


CLOSE_SUBMITTED = "CUTOFF_CLOSE_SUBMITTED"
CLOSE_UNCERTAIN = "CUTOFF_CLOSE_DISPATCH_UNCERTAIN"
CLOSE_CONFIRMATION_REQUIRED = "CUTOFF_CLOSE_CONFIRMATION_REQUIRED"
CUTOFF_ACTION_SECONDS = 15
_DISPATCH_WINDOW = timedelta(seconds=30)
_GRID_TYPES = {"TableControl", "DataGridControl"}
_DIALOG_LABELS = {"close position", "confirm close position", "position close confirmation"}


def _epoch(value):
    return datetime.fromtimestamp(value, timezone.utc)


@dataclass(frozen=True)
class PaperCutoffAttempt:
    account: str
    contract: str
    window_id: int
    parent_id: str
    child_ids: frozenset[str]
    excluded_ids: frozenset[str]
    inventory_at: datetime
    submitted_at: datetime
    cutoff_at: int

    def journal_fields(self):
        return {
            "account": self.account,
            "contract": self.contract,
            "window_id": self.window_id,
            "entry_order_id": self.parent_id,
            "child_order_ids": sorted(self.child_ids),
            "pre_close_order_ids": sorted(self.excluded_ids),
            "pre_close_inventory_at_utc": self.inventory_at.isoformat(),
            "close_intent_recorded_at_utc": self.submitted_at.isoformat(),
            "cutoff_at_utc": _epoch(self.cutoff_at).isoformat(),
        }


@dataclass(frozen=True)
class PaperCutoffClosure:
    parent: PaperOrder
    filled_exit: PaperOrder
    cancelled_children: tuple[PaperOrder, PaperOrder]
    attempt: PaperCutoffAttempt

    def journal_fields(self):
        direction = 1 if self.parent.side == "buy" else -1
        gross = (self.filled_exit.fill_price - self.parent.fill_price) * point_value_usd(self.parent.contract) * direction
        fees = self.parent.commission_usd, self.filled_exit.commission_usd
        net = gross - sum(fees) if None not in fees else None
        return {
            "exit_reason": "strategy_time_cutoff",
            "entry_order_id": self.parent.order_id,
            "exit_order_id": self.filled_exit.order_id,
            "cancelled_child_order_ids": sorted(row.order_id for row in self.cancelled_children),
            "filled_at_utc": self.parent.closing_time.isoformat(),
            "closed_at_utc": self.filled_exit.closing_time.isoformat(),
            "entry_fill_price": str(self.parent.fill_price),
            "exit_fill_price": str(self.filled_exit.fill_price),
            "gross_pnl_usd": str(gross),
            "net_pnl_usd": str(net) if net is not None else None,
            "native_commissions_verified": net is not None,
        }


def _order_book(snapshot):
    orders = {order.order_id: order for order in snapshot.orders}
    _require(len(orders) == len(snapshot.orders), "PAPER_CUTOFF_DUPLICATE_ORDER_IDS")
    return orders


def _same_filled_parent(expected, observed):
    return (observed is not None and observed.order_id == expected.order_id
            and observed.status == expected.status == "filled" and observed.order_type == expected.order_type == "limit"
            and observed.contract == expected.contract and observed.side == expected.side
            and observed.quantity == expected.quantity == 1 and observed.placing_time == expected.placing_time
            and observed.limit_price == expected.limit_price and observed.stop_price is None
            and _tick_aligned(observed.limit_price, TICK) and observed.fill_price == expected.fill_price
            and _fill_within_cap(observed, observed.side, observed.limit_price)
            and (observed.closing_time is None or expected.closing_time in (None, observed.closing_time)))


def _flat(view, account, *, broker=PAPER):
    return (view.page_ok and view.foreground and (broker != PAPER or view.account_type == "paper") and view.broker == broker
            and view.account == account and view.position == "flat" and view.working_orders == 0
            and not view.position_evidence and not view.working_order_evidence)


def prove_cutoff_closed(baseline, filled_parent, history, attempt, *, first_flat, second_flat, broker=PAPER):
    """Attribute one native Market execution using cutoff intent, flat samples and history."""
    _same_scope(baseline, history)
    _require(history.source == "history" and not history.active_orders
             and _flat(first_flat, baseline.account, broker=broker)
             and _flat(second_flat, baseline.account, broker=broker) and first_flat.observed_at < second_flat.observed_at,
             "PAPER_CUTOFF_FLAT_HISTORY_SCOPE_UNVERIFIED")
    start = _utc(attempt.submitted_at)
    inventory_at = _utc(attempt.inventory_at)
    observed = _utc(history.observed_at)
    _require((attempt.account, attempt.contract, attempt.window_id) ==
             (baseline.account, baseline.contract, baseline.window_id)
             and attempt.parent_id == filled_parent.order_id and filled_parent.contract == baseline.contract
             and type(attempt.cutoff_at) is int and attempt.cutoff_at > 0 and attempt.cutoff_at % 60 == 0
             and _epoch(attempt.cutoff_at) <= inventory_at <= start <= observed
             and start < _epoch(attempt.cutoff_at + CUTOFF_ACTION_SECONDS)
             and start - inventory_at <= _DISPATCH_WINDOW and baseline.observed_at <= inventory_at,
             "PAPER_CUTOFF_INTENT_SCOPE_OR_TIME_UNVERIFIED")
    owned = {attempt.parent_id, *attempt.child_ids}
    _require(len(attempt.child_ids) == 2 and len(owned) == 3
             and all(isinstance(value, str) and ORDER_ID.fullmatch(value) for value in attempt.excluded_ids)
             and owned <= attempt.excluded_ids and not owned & baseline.order_ids,
             "PAPER_CUTOFF_PRE_CLOSE_ORDER_INVENTORY_UNVERIFIED")
    by_id = _order_book(history)
    parent = by_id.get(attempt.parent_id)
    plan = fill_relative_bracket(filled_parent.fill_price, filled_parent.side, TP_TICKS, SL_TICKS)
    _require(plan and _same_filled_parent(filled_parent, parent) and parent.closing_time is not None
             and baseline.observed_at <= parent.placing_time <= parent.closing_time <= start,
             "PAPER_CUTOFF_FILLED_PARENT_HISTORY_UNVERIFIED")
    opposite = "sell" if parent.side == "buy" else "buy"
    placing_start = start.replace(microsecond=0)
    placing_end = min(observed, start + _DISPATCH_WINDOW).replace(microsecond=0)
    candidates = [row for row in history.orders
                  if row.order_id not in attempt.excluded_ids and row.order_id not in baseline.order_ids
                  and row.contract == parent.contract and placing_start <= row.placing_time <= placing_end]
    _require(len(candidates) == 1, "PAPER_CUTOFF_NEW_MARKET_CLOSE_MISSING_OR_AMBIGUOUS")
    exit_order = candidates[0]
    _require(ORDER_ID.fullmatch(exit_order.order_id) and exit_order.side == opposite and exit_order.quantity == 1
             and exit_order.order_type == "market" and exit_order.status == "filled"
             and exit_order.limit_price is None and exit_order.stop_price is None
             and _tick_aligned(exit_order.fill_price, TICK) and exit_order.closing_time is not None
             and parent.closing_time <= exit_order.placing_time <= exit_order.closing_time <= observed,
             "PAPER_CUTOFF_MARKET_FILL_HISTORY_UNVERIFIED")
    _require(attempt.child_ids <= by_id.keys(), "PAPER_CUTOFF_EXACT_CHILD_HISTORY_MISSING")
    children = tuple(by_id[order_id] for order_id in sorted(attempt.child_ids))
    _require(all(row.contract == parent.contract and row.side == opposite and row.quantity == 1
                 and row.status == "cancelled" and row.fill_price is None and row.closing_time is not None
                 and parent.placing_time <= row.placing_time <= start
                 and exit_order.placing_time <= row.closing_time <= observed for row in children),
             "PAPER_CUTOFF_BOTH_KNOWN_CHILDREN_MUST_BE_CANCELLED")
    targets = [row for row in children if row.order_type in {"take profit", "limit"}
               and row.limit_price == plan.take_profit and row.stop_price is None]
    stops = [row for row in children if row.order_type in {"stop loss", "stop"}
             and row.stop_price == plan.stop_loss and row.limit_price is None]
    _require(len(targets) == len(stops) == 1, "PAPER_CUTOFF_CHILD_HISTORY_PRICES_UNVERIFIED")
    return PaperCutoffClosure(parent, exit_order, (targets[0], stops[0]), attempt)


class PaperPositionCutoff:
    """Invoke at most one verified native Close, without confirming another dialog."""

    broker = PAPER
    close_labels = frozenset({"close"})

    def __init__(self, snapshot, *, wall=time.time, bracket_ticks=None):
        self.snapshot = snapshot
        self.reader = snapshot.reader
        self._verify_binding()
        self.wall = wall
        self.bracket_ticks = bracket_ticks
        self._attempted = set()

    def _verify_binding(self):
        binding = self.reader.binding
        if (binding.get("paper_only") is not True or binding.get("tradovate_demo_only")
                or not CONTRACT.fullmatch(self.snapshot.contract)
                or approved_accounts(self.reader.cfg) != {(self.snapshot.account, PAPER)}):
            raise ValueError("Cutoff requires the sole pinned Paper account")

    def _outside_action_window(self, now, cutoff_at):
        if not math.isfinite(now) or now < cutoff_at:
            return "CUTOFF_CLOSE_NOT_DUE"
        if now >= cutoff_at + CUTOFF_ACTION_SECONDS:
            return "CUTOFF_CLOSE_ACTION_WINDOW_EXPIRED"
        return None

    def _request_valid(self, baseline, parent, child_ids, cutoff_at, before_close):
        return (
            isinstance(baseline, PaperBaseline) and isinstance(parent, PaperOrder)
            and baseline.account == self.snapshot.account
            and baseline.contract == parent.contract == self.snapshot.contract
            and type(cutoff_at) is int and cutoff_at > 0 and (self.bracket_ticks is not None or cutoff_at % 60 == 0)
            and isinstance(child_ids, (tuple, list, set, frozenset)) and len(child_ids) == 2
            and all(isinstance(value, str) and ORDER_ID.fullmatch(value) for value in child_ids)
            and isinstance(parent.order_id, str) and ORDER_ID.fullmatch(parent.order_id)
            and len({parent.order_id, *child_ids}) == 3
            and not {parent.order_id, *child_ids} & baseline.order_ids
            and callable(before_close)
        )

    def _verified_position(self, baseline, parent, child_ids):
        options = {"bracket_ticks": self.bracket_ticks} if self.bracket_ticks is not None else {}
        view, proof = self.snapshot.protected(
            baseline, parent, side=parent.side, cap=parent.limit_price, expected_child_ids=child_ids, **options)
        if (self.snapshot.window_id != baseline.window_id or proof.status != "FILLED_PROTECTED"
                or proof.position is None or proof.target is None or proof.stop is None
                or {proof.target.order_id, proof.stop.order_id} != child_ids
                or not self._matches_contract(proof.position.contract, parent.contract) or proof.position.side != parent.side
                or proof.position.quantity != 1 or proof.position.fill_price != parent.fill_price
                or not self._matches_position(view, proof.position)):
            raise SnapshotUnverified("PAPER_CUTOFF_EXACT_POSITION_AND_CHILDREN_REQUIRED")
        return view, proof.position

    @staticmethod
    def _matches_contract(native, dated):
        return native == dated

    @staticmethod
    def _matches_position(view, position):
        return view.position_evidence == (position,)

    def _pre_close_attempt(self, baseline, parent, child_ids, cutoff_at, view):
        inventory = self._pre_close_inventory(parent)
        _same_scope(baseline, inventory)
        book = _order_book(inventory)
        _require(_same_filled_parent(parent, book.get(parent.order_id)),
                 "PAPER_CUTOFF_PRE_CLOSE_PARENT_UNVERIFIED")
        proof = prove_protection(baseline, parent, view, inventory, side=parent.side,
                                 cap=parent.limit_price, expected_child_ids=child_ids, broker=self.broker)
        _require(proof.status == "FILLED_PROTECTED", "PAPER_CUTOFF_PRE_CLOSE_CHILDREN_UNVERIFIED")
        submitted_at = _epoch(self.wall())
        inventory_at = _utc(inventory.observed_at)
        _require(_epoch(cutoff_at) <= inventory_at <= submitted_at
                 and submitted_at - inventory_at <= _DISPATCH_WINDOW, "PAPER_CUTOFF_STALE_PRE_CLOSE_INVENTORY")
        return PaperCutoffAttempt(baseline.account, baseline.contract, baseline.window_id, parent.order_id,
                                  child_ids, frozenset(book), inventory_at, submitted_at, cutoff_at)

    def _pre_close_inventory(self, parent):
        return self.snapshot.orders()

    def _position_row(self, table, position):
        rows = []
        for node in self.reader._walk(table, limit=250, depth=12):
            if node.ControlTypeName != "DataItemControl" or not self.reader._has_layout(node):
                continue
            label = " ".join(node.Name.split())
            if is_position_row(label):
                symbol, side, quantity, *_ = label.split()
                if (_contract(symbol), _side(side), _quantity(quantity)) == (
                        position.contract, position.side, position.quantity):
                    rows.append(node)
        return _single(rows)

    def _button(self, position):
        if not self.snapshot._selected("positions"):
            return None
        table = _single([node for node in self.reader._walk(
            self.reader.manager, limit=350, depth=18, skip_tables=True)
            if node.ControlTypeName in _GRID_TYPES and self.reader._has_layout(node)])
        if table is None:
            return None
        positions = read_position_evidence(table, self.reader._has_layout, broker=self.broker)
        if not self._matches_evidence(positions, position):
            return None
        row = self._position_row(table, position)
        if row is None:
            return None
        # Only the exact row can supply the Close action.
        return _single([node for node in self.reader._walk(row, limit=160, depth=8)
                        if node.ControlTypeName == "ButtonControl" and _label(node) in self.close_labels
                        and node.IsEnabled and self.reader._has_layout(node)
                        and (self.reader._visible(node) or node.GetInvokePattern() is not None)])

    @staticmethod
    def _matches_evidence(positions, position):
        return positions == (position,)

    def _confirmation_visible(self):
        root = self.reader.document if self.reader.document is not None else self.reader.window
        return any(_label(node).removesuffix("...") in _DIALOG_LABELS and self.reader._visible(node)
                   for node in self.reader._walk(root, limit=1400, depth=28, skip_tables=True))

    def close(self, baseline, parent, *, expected_child_ids, cutoff_at, before_close):
        """Require an exact owned bracket twice, with a durable callback before invocation.

        cutoff_at is the source's epoch second. before_close receives a
        PaperCutoffAttempt and must durably claim it or raise. A successful
        gesture still requires native history reconciliation to prove execution.
        """
        if not self._request_valid(baseline, parent, expected_child_ids, cutoff_at, before_close):
            return "CUTOFF_CLOSE_INVALID_REQUEST"
        if parent.order_id in self._attempted:
            return "CUTOFF_CLOSE_ALREADY_ATTEMPTED"
        outside = self._outside_action_window(self.wall(), cutoff_at)
        if outside:
            return outside

        child_ids = frozenset(expected_child_ids)
        attempted = False
        try:
            view, position = self._verified_position(baseline, parent, child_ids)
            if self._confirmation_visible():
                return "CUTOFF_CLOSE_EXISTING_CONFIRMATION"
            if self._button(position) is None:
                return "CUTOFF_CLOSE_EXACT_ROW_ACTION_UNVERIFIED"
            attempt = self._pre_close_attempt(baseline, parent, child_ids, cutoff_at, view)
            outside = self._outside_action_window(attempt.submitted_at.timestamp(), cutoff_at)
            if outside:
                return outside
            before_close(attempt)
            _, updated_position = self._verified_position(baseline, parent, child_ids)
            if updated_position != position:
                return "CUTOFF_CLOSE_POSITION_CHANGED"
            if self._confirmation_visible():
                return "CUTOFF_CLOSE_EXISTING_CONFIRMATION"
            button = self._button(position)
            if button is None:
                return "CUTOFF_CLOSE_EXACT_ROW_ACTION_UNVERIFIED"
            view = self.snapshot._account_view(details=True)
            if (view.position != "open" or not self._matches_position(view, position) or view.working_orders != 2
                    or self.snapshot.window_id != baseline.window_id or not self.snapshot._selected("positions")):
                return "CUTOFF_CLOSE_POSITION_CHANGED"
            dispatch_at = self.wall()
            outside = self._outside_action_window(dispatch_at, cutoff_at)
            if outside:
                return outside
            dispatch_time = _epoch(dispatch_at)
            if not attempt.submitted_at <= dispatch_time <= attempt.inventory_at + _DISPATCH_WINDOW:
                return "CUTOFF_CLOSE_PRE_DISPATCH_INVENTORY_EXPIRED"
            self._attempted.add(parent.order_id)
            attempted = True
            result = _invoke(button)
            self.snapshot._account_view()
            if self._confirmation_visible():
                return CLOSE_CONFIRMATION_REQUIRED
            return CLOSE_UNCERTAIN if result is False else CLOSE_SUBMITTED
        except SnapshotUnverified:
            return CLOSE_UNCERTAIN if attempted else "CUTOFF_CLOSE_OWNERSHIP_UNVERIFIED"
        except Exception as error:
            return CLOSE_UNCERTAIN if attempted else f"CUTOFF_CLOSE_PRE_DISPATCH_{type(error).__name__.upper()}"

    def reconcile(self, baseline, parent, attempt):
        """Read history between two confirmed flat, zero-working Paper position samples."""
        first = self.snapshot.positions()
        _require(_flat(first, self.snapshot.account, broker=self.broker) and self.snapshot.window_id == baseline.window_id,
                 "PAPER_CUTOFF_FIRST_FLAT_SAMPLE_UNVERIFIED")
        try:
            history = self.snapshot.orders(history=True, placed_at_or_after=parent.placing_time)
        finally:
            second = self.snapshot.positions()
        _require(self.snapshot.window_id == baseline.window_id, "PAPER_CUTOFF_FLAT_WINDOW_CHANGED")
        return prove_cutoff_closed(baseline, parent, history, attempt, first_flat=first, second_flat=second,
                                   broker=self.broker)
