"""Q24L native receipts for the operator's selected Tradovate account."""

import re
import time
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from paper_bracket_editor import SUBMITTED, _invoke, _label, _single
from position_guard import account_allowed, tradovate_execution_alias
from post_entry_verification import WorkingOrderEvidence, _tick_aligned
from q24l_paper_cutoff import PaperPositionCutoff
from q24l_paper_snapshot import (
    ALL_FILTER, CONTRACT, ORDER_ID, TICK, PaperOrderSnapshot, PaperSnapshotReader, SnapshotUnverified,
    _require, _utc, paper_order_rows, prove_protection,
)
from q24l_paper_ticket import CANCEL_SUBMITTED, CANCEL_UNCERTAIN, PaperLimitTicket
from tradovate_bracket_editor import edit_tradovate_working_order


TRADOVATE = "Tradovate"
_GTD_LABELS = {"gtd", "good till date", "good 'til date", "good-till-date"}


def _pinned_scope(reader, account, contract):
    binding = reader.binding
    page = urlsplit(binding.get("page_url", ""))
    return (isinstance(contract, str) and CONTRACT.fullmatch(contract) is not None
            and binding.get("account_detection") == "active"
            and not binding.get("tradovate_demo_only") and not binding.get("paper_only")
            and binding.get("account") == account and binding.get("broker") == TRADOVATE
            and account_allowed(account, TRADOVATE, reader.cfg)
            and page.scheme == "https" and page.netloc in ("www.tradingview.com", "tradingview.com")
            and re.fullmatch(r"/chart/[A-Za-z0-9_-]+/?", page.path) is not None
            and not page.query and not page.fragment)


class TradovateSnapshotReader(PaperSnapshotReader):
    """Read an exact selected account and the broker's native Orders grids."""

    def __init__(self, reader, *, account, contract, account_timezone, clock=None):
        _require(_pinned_scope(reader, account, contract) and account_timezone is not None,
                 "TRADOVATE_Q24L_SELECTED_ACCOUNT_AND_CONTRACT_REQUIRED")
        self.reader, self.account, self.contract = reader, account, contract
        self.account_timezone = account_timezone
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.window_id = None

    def _account_scope(self, details=False):
        view = self.reader.read(include_entry=False, include_trade_details=details)
        window = getattr(self.reader.window, "NativeWindowHandle", None)
        _require(view.page_ok and (view.broker, view.account) == (TRADOVATE, self.account)
                 and isinstance(window, int) and window > 0
                 and (self.window_id is None or self.window_id == window),
                 "TRADOVATE_Q24L_ACCOUNT_OR_WINDOW_UNVERIFIED")
        return view, window

    def orders(self, history=False, *, placed_at_or_after=None):
        tab = "history" if history else "orders"
        self._account_view()
        # Some TradingView broker layouts expose terminal orders in Orders >
        # All. This is history only when the timestamp columns prove it.
        if history and self.reader._account_tab("history") is None:
            tab = "orders"
        self._select(tab)
        _require(self.reader._select_account_tab(ALL_FILTER),
                 "TRADOVATE_Q24L_NATIVE_ALL_FILTER_UNAVAILABLE")
        self._account_view()
        tables = self._order_tables(self.reader._walk(self.reader.manager, limit=700, depth=18, skip_tables=True))
        _require(len(tables) == 1 and self._selected(tab, ALL_FILTER), "TRADOVATE_Q24L_NATIVE_GRID_UNVERIFIED")
        start = _utc(placed_at_or_after).replace(microsecond=0) if placed_at_or_after is not None else None
        rows = paper_order_rows(tables[0], self.reader._has_layout, self.account_timezone,
                                history=history, contract=self.contract, placed_at_or_after=start, broker=TRADOVATE,
                                orders_as_history=history and tab == "orders")
        self._account_view()
        _require(self._selected(tab, ALL_FILTER), "TRADOVATE_Q24L_NATIVE_GRID_CHANGED")
        return PaperOrderSnapshot(self.account, self.contract, self.window_id, _utc(self.clock()),
                                  "history" if history else "orders", rows)

    def baseline(self):
        # Probe both grids pre-dispatch so missing timestamp/ID fields in
        # History cannot strand a new untracked order after submission.
        try:
            history = self.orders(history=True)
        finally:
            self.positions()
        baseline = super().baseline()
        return replace(baseline, order_ids=baseline.order_ids | {row.order_id for row in history.orders})

    def protected(self, baseline, parent, *, side, cap, expected_child_ids=None):
        first = self.positions()
        try:
            working = self.orders(placed_at_or_after=parent.placing_time)
        finally:
            second = self.positions()
        _require(first.position == second.position == "open" and first.working_orders == second.working_orders == 2
                 and first.position_evidence == second.position_evidence and second.observed_at > first.observed_at,
                 "TRADOVATE_Q24L_POSITION_CHANGED_DURING_PROTECTION_CAPTURE")
        proof = prove_protection(baseline, parent, second, working, side=side, cap=cap,
                                 expected_child_ids=expected_child_ids, broker=TRADOVATE)
        return replace(second, execution_contract=self.contract, working_order_evidence=tuple(
            row.working_evidence() for row in working.active_orders)), proof

    def amend(self, opened, proof, deadline):
        """Verify exact position and native orders before each price-only edit."""
        plan, target, stop = proof.plan, proof.target, proof.stop
        if plan is None or target is None or stop is None:
            return "TRADOVATE_Q24L_PROTECTION_UNVERIFIED"

        def current():
            if time.monotonic() >= deadline:
                return False
            view = self.positions()
            return (time.monotonic() < deadline and view.position == "open" and view.working_orders == 2
                    and view.position_evidence == opened.position_evidence)

        # Reanchor improving the stop first. If it would widen, the existing
        # stop remains active until after any necessary target correction.
        stop_first = (plan.stop_loss > stop.stop_price if proof.position.side == "buy"
                      else plan.stop_loss < stop.stop_price)
        changes = [(target, plan.take_profit, target.limit_price), (stop, plan.stop_loss, stop.stop_price)]
        if stop_first:
            changes.reverse()
        expected = {target.order_id: target, stop.order_id: stop}
        for leg, price, original in changes:
            if price == original:
                continue
            result = edit_tradovate_working_order(self.reader, leg, price, current)
            if result != SUBMITTED:
                return result
            # Verify the edit was received on the same order before an edit to
            # the sibling. A rebuilt position or order is left for reconciliation.
            expected[leg.order_id] = replace(leg, limit_price=price if leg.limit_price is not None else None,
                                             stop_price=price if leg.stop_price is not None else None)
            result = self._verify_amendment(current, expected, deadline)
            if result != SUBMITTED:
                return result
        return SUBMITTED

    def _verify_amendment(self, current, expected, deadline):
        while time.monotonic() < deadline:
            try:
                if not current():
                    return "TRADOVATE_Q24L_AMENDMENT_POSITION_CHANGED"
                try:
                    observed = self.orders()
                finally:
                    self.positions()
            except SnapshotUnverified:
                return "TRADOVATE_Q24L_AMENDMENT_READBACK_UNVERIFIED"
            active = {row.order_id: row.working_evidence() for row in observed.active_orders}
            if active.keys() != expected.keys():
                return "TRADOVATE_Q24L_AMENDMENT_ORDER_IDENTITIES_CHANGED"
            if active == expected:
                return SUBMITTED
            time.sleep(.05)
        return "TRADOVATE_Q24L_AMENDMENT_READBACK_UNVERIFIED"


class TradovateLimitTicket(PaperLimitTicket):
    """Use TradingView's verified ticket fields without inferring account type."""

    cancel_labels = frozenset({"cancel", "cancel order", "cancel order..."})
    recheck_after_commit = True
    gtd_labels = _GTD_LABELS

    def __init__(self, reader, account, contract, *, snapshot=None, open_on_demand=False,
                 clock=time.monotonic, sleep=time.sleep):
        if not _pinned_scope(reader, account, contract):
            raise ValueError("Tradovate requires the exact selected account and dated contract")
        self.reader, self.account, self.contract = reader, account, contract
        self.snapshot = snapshot
        self.open_on_demand, self.clock, self.sleep = open_on_demand, clock, sleep

    def _contract_names(self):
        return {self.contract.casefold(), tradovate_execution_alias(self.contract).casefold()}

    def _scope(self, view):
        broker = self.reader.broker_control
        return (0 <= self.clock() - view.observed_at <= 2 and view.page_ok and view.foreground
                and (view.broker, view.account) == (TRADOVATE, self.account)
                and broker is not None and broker.Name == TRADOVATE and self.reader._visible(broker)
                and (self.snapshot is None or self.snapshot.window_id == getattr(
                    self.reader.window, "NativeWindowHandle", None)))

    def _gtd_selected(self, field):
        return (self._literal_value(field) or "").casefold() in _GTD_LABELS

    def _stage_gtd(self, values):
        return self._select_gtd() and super()._stage_gtd(values)

    def submit(self, side, limit_price, *, admission, before_dispatch, expires_at=None, on_ticket_event=None):
        if expires_at is None:
            return "TRADOVATE_Q24L_NATIVE_MINUTE_EXPIRY_REQUIRED"
        return super().submit(side, limit_price, admission=admission, before_dispatch=before_dispatch,
                              expires_at=expires_at, on_ticket_event=on_ticket_event)

    def _valid_parent(self, parent):
        return (isinstance(parent, WorkingOrderEvidence)
                and isinstance(parent.order_id, str) and ORDER_ID.fullmatch(parent.order_id)
                and isinstance(parent.contract, str) and parent.contract.casefold() in self._contract_names()
                and parent.side in ("buy", "sell") and parent.order_type == "limit" and parent.status == "working"
                and parent.quantity == 1 and parent.stop_price is None and _tick_aligned(parent.limit_price, TICK))

    def cancel(self, parent, *, before_cancel):
        if self.snapshot is None or not self._valid_parent(parent):
            return "CANCEL_INVALID_PARENT"
        attempted = False
        try:
            before = self.snapshot.positions()
            if before.position != "flat" or before.working_orders not in (1, 2, 3):
                return "CANCEL_SCOPE_OR_PARENT_UNVERIFIED"

            def exact_button():
                book = self.snapshot.orders()
                parents = [row.working_evidence() for row in book.active_orders if row.order_id == parent.order_id]
                if parents != [parent] or not self._read() or not self.snapshot._selected("orders", ALL_FILTER):
                    return None
                return self._cancel_button(parent)

            if exact_button() is None:
                return "CANCEL_EXACT_PARENT_OR_ROW_ACTION_UNVERIFIED"
            before_cancel()
            button = exact_button()
            if button is None:
                return "CANCEL_EXACT_PARENT_OR_ROW_ACTION_UNVERIFIED"
            attempted = True
            return CANCEL_UNCERTAIN if _invoke(button) is False else CANCEL_SUBMITTED
        except Exception as error:
            return CANCEL_UNCERTAIN if attempted else f"CANCEL_PRE_DISPATCH_{type(error).__name__.upper()}"
        finally:
            try:
                self.snapshot.positions()
            except SnapshotUnverified:
                pass


class TradovatePositionCutoff(PaperPositionCutoff):
    broker = TRADOVATE
    close_labels = frozenset({"close", "close position", "close position..."})

    def _verify_binding(self):
        if not _pinned_scope(self.reader, self.snapshot.account, self.snapshot.contract):
            raise ValueError("Cutoff requires the exact selected Tradovate account")

    @staticmethod
    def _matches_contract(native, dated):
        return native in {dated, tradovate_execution_alias(dated)}

    def _matches_position(self, view, position):
        return self._matches_evidence(view.position_evidence, position)

    def _pre_close_inventory(self, parent):
        history = self.snapshot.orders(history=True, placed_at_or_after=parent.placing_time)
        inventory = self.snapshot.orders()
        native_ids = {row.order_id for row in inventory.orders}
        return replace(inventory, orders=inventory.orders + tuple(
            row for row in history.orders if row.order_id not in native_ids))

    @staticmethod
    def _matches_evidence(positions, position):
        if positions is None or len(positions) != 1:
            return False
        native, = positions
        return (replace(native, take_profit=position.take_profit, stop_loss=position.stop_loss) == position
                and native.take_profit in (None, position.take_profit) and native.stop_loss in (None, position.stop_loss))
