"""Read-only typed Paper order and position evidence for the Q24L route."""

import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit

from position_guard import AccountView, approved_accounts, tradovate_execution_alias
from post_entry_verification import (
    WorkingOrderEvidence,
    _contract,
    _label,
    _price,
    _quantity,
    _side,
    _tick_aligned,
    _valid_optional_price,
    fill_relative_bracket,
    verify_post_entry,
)


PAPER = "Paper Trading"
TICK = Decimal("0.25")
POINT_VALUE_USD = 20
TP_TICKS = 410
SL_TICKS = 80
EMPTY = "nothing to show yet. your account activity will appear here."
ALL_FILTER = "orderstatustatus-all"
TERMINAL = frozenset({"filled", "cancelled", "rejected", "expired"})
ACTIVE = frozenset({"working", "inactive", "pending", "partially filled"})
STATUSES = TERMINAL | ACTIVE
CONTRACT = re.compile(r"M?NQ[HMUZ]20\d{2}")
ORDER_ID = re.compile(r"[1-9]\d{0,19}")
ORDER_TYPES = {"take profit", "stop loss", "limit", "market", "stop", "stop limit"}
HEADERS = {
    "symbol": "symbol",
    "side": "side",
    "type": "type",
    "qty": "quantity",
    "limitPrice": "limit price",
    "stopPrice": "stop price",
    "avgPrice": "fill price",
    "takeProfit": "take profit",
    "stopLoss": "stop loss",
    "status": "status",
    "placingTime": "placing time",
    "closeDate": "closing time",
    "commission": "commission",
    "expiry": "expiry",
    "id": "order id",
}
CORE_HEADERS = frozenset(HEADERS.values()) - {"take profit", "stop loss", "closing time", "commission", "expiry"}


def point_value_usd(contract):
    if not CONTRACT.fullmatch(contract):
        raise ValueError("Expected a dated NQ or MNQ contract")
    return 2 if contract.startswith("MNQ") else POINT_VALUE_USD


class SnapshotUnverified(RuntimeError):
    """Current public UI does not prove an operation or result."""


class PaperForegroundRequired(SnapshotUnverified):
    """The already-pinned Paper scope is valid, but its window is in the background."""


@dataclass(frozen=True)
class PaperOrder:
    order_id: str
    contract: str
    side: str
    quantity: int
    order_type: str
    status: str
    placing_time: datetime
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    fill_price: Decimal | None = None
    take_profit: Decimal | None = None
    stop_loss: Decimal | None = None
    closing_time: datetime | None = None
    commission_usd: Decimal | None = None
    expiry_time: datetime | None = None
    native_contract: str | None = None

    def working_evidence(self):
        return WorkingOrderEvidence(self.native_contract or self.contract, self.side, self.quantity, self.order_type, self.status,
                                    self.order_id, self.limit_price, self.stop_price)

    def journal_fields(self):
        return {
            "order_id": self.order_id,
            "contract": self.contract,
            "side": self.side,
            "quantity": self.quantity,
            "order_type": self.order_type,
            "order_status": self.status,
            "order_placed_at_utc": self.placing_time.isoformat(),
            "order_closed_at_utc": self.closing_time.isoformat() if self.closing_time else None,
            "order_limit_price": str(self.limit_price) if self.limit_price is not None else None,
            "order_stop_price": str(self.stop_price) if self.stop_price is not None else None,
            "order_fill_price": str(self.fill_price) if self.fill_price is not None else None,
            "order_commission_usd": str(self.commission_usd) if self.commission_usd is not None else None,
            "order_expiry_utc": self.expiry_time.isoformat() if self.expiry_time else None,
        }


@dataclass(frozen=True)
class PaperOrderSnapshot:
    account: str
    contract: str
    window_id: int
    observed_at: datetime
    source: str
    orders: tuple[PaperOrder, ...]

    @property
    def active_orders(self):
        return tuple(row for row in self.orders if row.status not in TERMINAL)


@dataclass(frozen=True)
class PaperBaseline:
    account: str
    contract: str
    window_id: int
    observed_at: datetime
    order_ids: frozenset[str]


@dataclass(frozen=True)
class PaperClosedTrade:
    parent: PaperOrder
    filled_exit: PaperOrder
    cancelled_exit: PaperOrder

    def journal_fields(self):
        direction = 1 if self.parent.side == "buy" else -1
        gross = (self.filled_exit.fill_price - self.parent.fill_price) * point_value_usd(self.parent.contract) * direction
        commissions = self.parent.commission_usd, self.filled_exit.commission_usd
        net = gross - sum(commissions) if None not in commissions else None
        return {
            "entry_order_id": self.parent.order_id,
            "exit_order_id": self.filled_exit.order_id,
            "cancelled_sibling_order_id": self.cancelled_exit.order_id,
            "filled_at_utc": self.parent.closing_time.isoformat(),
            "closed_at_utc": self.filled_exit.closing_time.isoformat(),
            "entry_fill_price": str(self.parent.fill_price),
            "exit_fill_price": str(self.filled_exit.fill_price),
            "gross_pnl_usd": str(gross),
            "net_pnl_usd": str(net) if net is not None else None,
            "native_commissions_verified": net is not None,
        }


def _require(condition, reason):
    if not condition:
        raise SnapshotUnverified(reason)


def _utc(value):
    _require(isinstance(value, datetime) and value.utcoffset() is not None, "AWARE_UTC_TIME_REQUIRED")
    return value.astimezone(timezone.utc)


def _broker_time(value, account_timezone):
    _require(re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", value), "PAPER_ORDER_TIME_INVALID")
    wall = datetime.fromisoformat(value)
    a = wall.replace(tzinfo=account_timezone, fold=0)
    b = wall.replace(tzinfo=account_timezone, fold=1)
    # A repeated/missing local hour or missing timezone is not entry evidence.
    _require(a.utcoffset() is not None and a.utcoffset() == b.utcoffset(), "PAPER_ORDER_TIME_AMBIGUOUS")
    return _utc(a)


def _header_map(table, column_count, required, *, broker=PAPER):
    headers = {}
    for header in table.GetTablePattern().GetColumnHeaders():
        label = _label(header.Name)
        if broker == "Tradovate":
            label = {"qty": "quantity", "avg fill price": "fill price"}.get(label, label)
        stable = HEADERS.get(header.AutomationId)
        if stable is not None:
            _require(not label or label == stable, "PAPER_ORDER_HEADER_NAME_ID_CONFLICT")
            label = stable
        if label not in HEADERS.values():
            continue
        index = header.GetGridItemPattern().Column
        _require(label not in headers and index not in headers.values() and 0 <= index < column_count,
                 "PAPER_ORDER_HEADER_DUPLICATE_OR_INVALID")
        headers[label] = index
    _require(required <= headers.keys(), "PAPER_REQUIRED_ORDER_COLUMNS_MISSING")
    return headers


def _order_row(values, account_timezone, *, broker=PAPER, expected_contract=None):
    order_id = values["order id"]
    status = _label(values["status"]).replace("canceled", "cancelled")
    if broker == "Tradovate" and status == "placing":
        status = "pending"
    _require(ORDER_ID.fullmatch(order_id) and status in STATUSES, "PAPER_ORDER_ID_OR_STATUS_INVALID")
    contract, side = _contract(values["symbol"]), _side(values["side"])
    native_contract = None
    if broker == "Tradovate" and contract == tradovate_execution_alias(expected_contract):
        native_contract, contract = contract, expected_contract
    quantity = _quantity(values["quantity"])
    kind = _label(values["type"])
    _require(contract and side and quantity and kind in ORDER_TYPES, "PAPER_ORDER_PRODUCT_SIDE_OR_TYPE_INVALID")
    prices = {}
    for name in ("limit price", "stop price", "fill price", "take profit", "stop loss"):
        raw = values.get(name, "")
        amount = _price(raw)
        _require(_valid_optional_price(raw, amount) and (amount is None or _tick_aligned(amount, TICK)),
                 "PAPER_ORDER_PRICE_INVALID")
        prices[name.replace(" ", "_")] = amount
    placed = _broker_time(values["placing time"], account_timezone)
    closed = _broker_time(values["closing time"], account_timezone) if values.get("closing time") else None
    _require(closed is None or closed >= placed, "PAPER_ORDER_TIMES_NOT_CAUSAL")
    commission_text = values.get("commission", "").removeprefix("$").removesuffix(" USD").strip()
    commission = Decimal(commission_text.replace(",", "")) if re.fullmatch(
        r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?", commission_text) else None
    expiry_text = values.get("expiry", "")
    expiry = _broker_time(expiry_text, account_timezone) if expiry_text and expiry_text != "—" else None
    return PaperOrder(order_id, contract, side, quantity, kind, status, placed, closing_time=closed,
                      commission_usd=commission, expiry_time=expiry, native_contract=native_contract, **prices)


def paper_order_rows(table, has_layout, account_timezone, *, history=False, contract=None,
                     placed_at_or_after=None, broker=PAPER, orders_as_history=False):
    """Decode Orders/All or Order history/All by typed native columns."""
    try:
        _require(has_layout(table), "PAPER_ORDER_GRID_NOT_RENDERED")
        grid = table.GetGridPattern()
        count = grid.RowCount
        _require(0 <= count <= 501, "PAPER_ORDER_GRID_SIZE_UNVERIFIED")
        required = CORE_HEADERS | ({"closing time"} if history else {"take profit", "stop loss"})
        if broker == "Tradovate":
            # The broker may publish OCO child orders instead of bracket
            # columns on the parent. The child identities are proved below.
            required -= {"take profit", "stop loss"}
        headers = _header_map(table, grid.ColumnCount, required, broker=broker)
        rows = []
        seen = set()
        data_rows = 0
        for index in range(count):
            symbol_cell = grid.GetItem(index, headers["symbol"])
            symbol = _label(symbol_cell.Name)
            if index == 0 and symbol == "symbol" and (
                    symbol_cell.AutomationId == "symbol" or symbol_cell.ControlTypeName == "HeaderItemControl"):
                continue
            if symbol == EMPTY:
                _require(index == count - 1 and not data_rows and has_layout(symbol_cell),
                         "PAPER_EMPTY_ORDER_GRID_CONTRADICTION")
                return ()
            data_rows += 1
            status_cell = grid.GetItem(index, headers["status"])
            status = _label(status_cell.Name).replace("canceled", "cancelled")
            if orders_as_history and status in ACTIVE | {"placing"}:
                continue
            # Ignore unrelated terminal instruments. An unrelated active row
            # must block entry or cleanup regardless of what product it is.
            accepted_contracts = {contract}
            if broker == "Tradovate":
                accepted_contracts.add(tradovate_execution_alias(contract))
            if status in TERMINAL and contract and _contract(symbol_cell.Name.strip()) not in accepted_contracts:
                continue
            placed_cell = grid.GetItem(index, headers["placing time"])
            if (status in TERMINAL and placed_at_or_after is not None
                    and _broker_time(placed_cell.Name.strip(), account_timezone) < placed_at_or_after):
                continue
            cells = {name: grid.GetItem(index, column) for name, column in headers.items()
                     if name not in {"symbol", "status", "placing time"}}
            cells.update(symbol=symbol_cell, status=status_cell)
            cells["placing time"] = placed_cell
            _require(all(has_layout(cell) for cell in cells.values()), "PAPER_ORDER_CELL_NOT_RENDERED")
            row = _order_row({name: cell.Name.strip() for name, cell in cells.items()}, account_timezone,
                             broker=broker, expected_contract=contract)
            _require(row.order_id not in seen, "PAPER_ORDER_ID_DUPLICATE")
            _require(not history or row.status in TERMINAL, "PAPER_HISTORY_CONTAINS_ACTIVE_ORDER")
            seen.add(row.order_id)
            rows.append(row)
        _require(data_rows > 0 or broker == "Tradovate" and count == 0, "PAPER_ORDER_GRID_EMPTY_WITHOUT_NOTICE")
        return tuple(rows)
    except SnapshotUnverified:
        raise
    except Exception as error:
        raise SnapshotUnverified("PAPER_NATIVE_ORDER_GRID_UNAVAILABLE") from error


class PaperSnapshotReader:
    """Capture the exact bound, foreground Paper account through native UIA."""

    def __init__(self, reader, *, account, contract, account_timezone, clock=None):
        _require(bool(account) and account.strip() == account and CONTRACT.fullmatch(contract),
                 "PAPER_EXACT_ACCOUNT_AND_CONTRACT_REQUIRED")
        binding = reader.binding
        page = urlsplit(binding["page_url"])
        _require(binding.get("paper_only") is True and page.scheme == "https"
                 and page.hostname in {"tradingview.com", "www.tradingview.com"}
                 and page.netloc == page.hostname and not page.query and not page.fragment
                 and re.fullmatch(r"/chart/[A-Za-z0-9_-]+/?", page.path),
                 "PAPER_ONLY_PINNED_TRADINGVIEW_CHART_REQUIRED")
        _require(account_timezone is not None, "PAPER_ACCOUNT_TIMEZONE_REQUIRED")
        self.reader = reader
        self.account = account
        self.contract = contract
        self.account_timezone = account_timezone
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.window_id = None

    def _account_scope(self, details=False):
        view = self.reader.read(include_entry=False, include_trade_details=details)
        window = getattr(self.reader.window, "NativeWindowHandle", None)
        _require(view.page_ok and view.account_type == "paper" and view.broker == PAPER
                 and view.account == self.account and isinstance(window, int) and window > 0,
                 "PAPER_ACCOUNT_PAGE_OR_FOREGROUND_UNVERIFIED")
        _require(self.window_id is None or self.window_id == window, "PAPER_BOUND_WINDOW_CHANGED")
        return view, window

    def _account_view(self, details=False):
        view, window = self._account_scope(details)
        if not view.foreground:
            if view.foreground is False and self.window_id is not None:
                raise PaperForegroundRequired("PAPER_WINDOW_NOT_FOREGROUND")
            raise SnapshotUnverified("PAPER_ACCOUNT_PAGE_OR_FOREGROUND_UNVERIFIED")
        self.window_id = window
        return view

    def read_background_source(self, read_frame):
        """Bracket a read-only chart capture with the exact pinned background scope."""
        binding = self.reader.binding
        _require(self.window_id is not None and binding.get("paper_only") is True
                 and not binding.get("tradovate_demo_only") and approved_accounts(self.reader.cfg) == {(self.account, PAPER)},
                 "PAPER_BACKGROUND_OBSERVATION_REQUIRES_PINNED_PAPER_ACCOUNT")
        before, _ = self._account_scope()
        _require(before.foreground is False, "PAPER_BACKGROUND_FOREGROUND_CHANGED")
        frame = read_frame()
        after, _ = self._account_scope()
        _require(after.foreground is False and after.observed_at > before.observed_at,
                 "PAPER_BACKGROUND_OBSERVATION_SCOPE_CHANGED")
        return frame

    def _select(self, top_tab):
        self._account_view()
        _require(self.reader._select_account_tab(top_tab), "PAPER_ACCOUNT_TAB_UNAVAILABLE")

    def _selected(self, *ids):
        return all((tab := self.reader._account_tab(automation_id)) and tab.IsSelected for automation_id in ids)

    def positions(self) -> AccountView:
        self._select("positions")
        view = self._account_view(details=True)
        _require(self._selected("positions") and view.position in {"flat", "open"},
                 "PAPER_POSITIONS_STATE_UNVERIFIED")
        _require(view.position != "open" or bool(view.position_evidence), "PAPER_POSITION_TYPED_FIELDS_UNVERIFIED")
        return view

    def _order_tables(self, nodes):
        return [node for node in nodes if node.ControlTypeName in ("TableControl", "DataGridControl")
                and self.reader._has_layout(node)]

    def _verify_unfiltered_empty_orders(self):
        """Prove the fresh-account Orders layout when no filters are rendered."""
        view = self._account_view()
        _require(view.working_orders == 0 and self._selected("orders"),
                 "PAPER_UNFILTERED_EMPTY_ORDERS_SCOPE_UNVERIFIED")
        try:
            nodes = list(self.reader._walk(self.reader.manager, limit=700, depth=18, skip_tables=True))
            for node in nodes:
                if not (node.AutomationId or "").startswith("orderstatus"):
                    continue
                selection = node.GetSelectionItemPattern()
                _require(not self.reader._visible(node) and selection is not None and not selection.IsSelected,
                         "PAPER_UNFILTERED_EMPTY_ORDERS_FILTER_PRESENT")
            tables = self._order_tables(nodes)
            _require(len(tables) == 1 and tables[0].ControlTypeName == "DataGridControl",
                     "PAPER_UNFILTERED_EMPTY_ORDERS_GRID_UNVERIFIED")
            table = tables[0]
            grid = table.GetGridPattern()
            _require(grid is not None and grid.RowCount == grid.ColumnCount == 1
                     and len(table.GetTablePattern().GetColumnHeaders()) == 0,
                     "PAPER_UNFILTERED_EMPTY_ORDERS_GRID_UNVERIFIED")
            cell = grid.GetItem(0, 0)
            _require(cell.ControlTypeName == "DataItemControl" and _label(cell.Name) == EMPTY
                     and self.reader._has_layout(cell) and self._selected("orders"),
                     "PAPER_UNFILTERED_EMPTY_ORDERS_NOTICE_UNVERIFIED")
        except SnapshotUnverified:
            raise
        except Exception as error:
            raise SnapshotUnverified("PAPER_UNFILTERED_EMPTY_ORDERS_GRID_UNVERIFIED") from error

    def orders(self, history=False, *, placed_at_or_after=None) -> PaperOrderSnapshot:
        tab = "history" if history else "orders"
        self._select(tab)
        if not self.reader._select_account_tab(ALL_FILTER):
            _require(not history, "PAPER_ALL_ORDER_FILTER_UNAVAILABLE")
            self._verify_unfiltered_empty_orders()
            self._verify_unfiltered_empty_orders()
            return PaperOrderSnapshot(self.account, self.contract, self.window_id, _utc(self.clock()), tab, ())
        self._account_view()
        nodes = self.reader._walk(self.reader.manager, limit=700, depth=18, skip_tables=True)
        tables = self._order_tables(nodes)
        _require(len(tables) == 1 and self._selected(tab, ALL_FILTER), "PAPER_UNIQUE_SELECTED_ORDER_GRID_REQUIRED")
        start = _utc(placed_at_or_after).replace(microsecond=0) if placed_at_or_after is not None else None
        rows = paper_order_rows(tables[0], self.reader._has_layout, self.account_timezone, history=history,
                                contract=self.contract, placed_at_or_after=start)
        self._account_view()
        _require(self._selected(tab, ALL_FILTER), "PAPER_ORDER_TAB_CHANGED_DURING_CAPTURE")
        return PaperOrderSnapshot(self.account, self.contract, self.window_id, _utc(self.clock()), tab, rows)

    def baseline(self) -> PaperBaseline:
        first = self.positions()
        _require(first.position == "flat" and first.working_orders == 0, "PAPER_INITIAL_FLAT_AND_ZERO_WORKING_REQUIRED")
        try:
            book = self.orders()
        finally:
            second = self.positions()
        _require(not book.active_orders and second.position == "flat" and second.working_orders == 0
                 and second.observed_at > first.observed_at, "PAPER_TWO_FLAT_SAMPLES_AND_EMPTY_ACTIVE_ORDERS_REQUIRED")
        return PaperBaseline(self.account, self.contract, self.window_id, _utc(self.clock()),
                             frozenset(row.order_id for row in book.orders))

    def protected(self, baseline, parent, *, side, cap, expected_child_ids=None, bracket_ticks=(TP_TICKS, SL_TICKS)):
        """Bracket an Orders capture with identical native Positions evidence."""
        first = self.positions()
        try:
            working = self.orders(placed_at_or_after=parent.placing_time)
        finally:
            second = self.positions()
        _require(first.position == second.position == "open" and first.working_orders == second.working_orders == 2
                 and first.position_evidence == second.position_evidence and second.observed_at > first.observed_at,
                 "PAPER_POSITION_CHANGED_DURING_PROTECTION_CAPTURE")
        proof = prove_protection(baseline, parent, second, working, side=side, cap=cap,
                                 expected_child_ids=expected_child_ids, bracket_ticks=bracket_ticks)
        return replace(second, working_order_evidence=tuple(order.working_evidence()
                       for order in working.active_orders)), proof


def _same_scope(baseline, snapshot):
    _require((snapshot.account, snapshot.contract, snapshot.window_id) ==
             (baseline.account, baseline.contract, baseline.window_id),
             "PAPER_EVIDENCE_SCOPE_MISMATCH")
    _require(snapshot.observed_at >= baseline.observed_at, "PAPER_EVIDENCE_PREDATES_BASELINE")


def find_entry(snapshot, baseline, *, side, cap, submitted_at, entry_id=None) -> PaperOrder | None:
    """Identify one new exact submitted limit from native order rows.

    None is absence from this snapshot. It never proves cancellation.
    """
    _same_scope(baseline, snapshot)
    submitted = _utc(submitted_at)
    direction = _side(side)
    _require(direction and _tick_aligned(cap, TICK) and baseline.observed_at <= submitted <= snapshot.observed_at,
             "PAPER_ENTRY_CAP_SIDE_OR_SUBMISSION_TIME_INVALID")
    if entry_id is not None:
        _require(ORDER_ID.fullmatch(entry_id) and entry_id not in baseline.order_ids,
                 "PAPER_ENTRY_ID_NOT_NEW")
    placed_after = submitted.replace(microsecond=0)
    candidates = [
        order for order in snapshot.orders
        if order.order_id not in baseline.order_ids
        and (entry_id is None or order.order_id == entry_id)
        and order.contract == baseline.contract and order.side == direction and order.quantity == 1
        and order.order_type == "limit" and order.limit_price == cap and order.stop_price is None
        and placed_after <= order.placing_time <= snapshot.observed_at.replace(microsecond=0)
    ]
    _require(len(candidates) <= 1, "PAPER_NEW_PARENT_LIMIT_AMBIGUOUS")
    if not candidates:
        _require(entry_id is None or not any(order.order_id == entry_id for order in snapshot.orders),
                 "PAPER_OWNED_ORDER_FIELDS_CHANGED")
        return None
    parent = candidates[0]
    if parent.status == "filled":
        _require(_fill_within_cap(parent, direction, cap), "PAPER_FILL_OUTSIDE_OWNED_LIMIT_CAP")
    else:
        _require(parent.fill_price is None, "PAPER_PARENT_NONFILLED_STATE_HAS_EXECUTION")
    return parent


def _fill_within_cap(parent, direction, cap):
    return _tick_aligned(parent.fill_price, TICK) and (
        parent.fill_price <= cap if direction == "buy" else parent.fill_price >= cap)


def pending_children(snapshot, baseline, parent, *, side, cap, broker=PAPER, bracket_ticks=(TP_TICKS, SL_TICKS)):
    """Require exactly the registered children of the unique pending limit."""
    _same_scope(baseline, snapshot)
    direction = _side(side)
    plan = fill_relative_bracket(cap, direction, *bracket_ticks)
    _require(plan and parent.status == "working" and parent.order_type == "limit"
             and parent.contract == baseline.contract and parent.side == direction
             and parent.quantity == 1 and parent.order_id not in baseline.order_ids
             and parent.limit_price == cap and parent.fill_price is None
             and parent in snapshot.active_orders and snapshot.source == "orders",
             "PAPER_PENDING_OWNED_PARENT_REQUIRED")
    _require((parent.take_profit, parent.stop_loss) == (plan.take_profit, plan.stop_loss)
             or broker == "Tradovate" and parent.take_profit is parent.stop_loss is None,
             "PAPER_PENDING_PARENT_BRACKET_PRICES_MISMATCH")
    children = [order for order in snapshot.active_orders if order.order_id != parent.order_id]
    opposite = "sell" if direction == "buy" else "buy"
    _require(len(children) == 2 and all(
        order.contract == parent.contract and order.quantity == 1 and order.side == opposite
        and order.status == "inactive" and order.fill_price is None and order.placing_time == parent.placing_time
        and order.order_id not in baseline.order_ids for order in children
    ), "PAPER_PENDING_CHILDREN_CANNOT_BE_ATTRIBUTED")
    target_types = {"take profit", "limit"} if broker == "Tradovate" else {"take profit"}
    stop_types = {"stop loss", "stop"} if broker == "Tradovate" else {"stop loss"}
    targets = [order for order in children if order.order_type in target_types
               and order.limit_price == plan.take_profit and order.stop_price is None]
    stops = [order for order in children if order.order_type in stop_types
             and order.stop_price == plan.stop_loss and order.limit_price is None]
    _require(len(targets) == len(stops) == 1, "PAPER_PENDING_CHILD_TYPES_OR_PRICES_MISMATCH")
    return targets[0], stops[0]


def prove_protection(baseline, filled_parent, positions, working, *, side, cap,
                     expected_child_ids=None, broker=PAPER, bracket_ticks=(TP_TICKS, SL_TICKS)):
    """Match native position, owned filled limit and two exact active exit IDs."""
    _same_scope(baseline, working)
    direction = _side(side)
    _require(direction and _tick_aligned(cap, TICK) and filled_parent.status == "filled"
             and filled_parent.order_id not in baseline.order_ids and filled_parent.limit_price == cap
             and filled_parent.contract == baseline.contract and filled_parent.side == direction
             and filled_parent.quantity == 1 and filled_parent.order_type == "limit"
             and _fill_within_cap(filled_parent, direction, cap),
             "PAPER_OWNED_FILLED_LIMIT_UNVERIFIED")
    _require(positions.foreground and positions.page_ok and (broker != PAPER or positions.account_type == "paper")
             and positions.account == baseline.account and positions.broker == broker
             and positions.position == "open" and positions.working_orders == 2
             and len(positions.position_evidence or ()) == 1 and working.source == "orders"
             and positions.position_evidence[0].fill_price == filled_parent.fill_price,
             "PAPER_POSITION_AND_PARENT_FILL_DO_NOT_MATCH")
    orders = working.active_orders
    _require(len(orders) == 2 and all(order.placing_time >= filled_parent.placing_time
             and order.fill_price is None and order.order_id not in baseline.order_ids
             and order.order_id != filled_parent.order_id for order in orders),
             "PAPER_TWO_NEW_ACTIVE_EXITS_REQUIRED")
    ids = {row.order_id for row in orders}
    _require(len(ids) == 2 and (expected_child_ids is None or ids == set(expected_child_ids)),
             "PAPER_ORIGINAL_CHILD_IDENTITIES_CHANGED")
    _require(orders[0].placing_time == orders[1].placing_time, "PAPER_EXIT_GROUP_TIME_MISMATCH")
    contract_alias = tradovate_execution_alias(baseline.contract) if broker == "Tradovate" else None
    return verify_post_entry(positions.position_evidence, tuple(row.working_evidence() for row in orders),
                             contract=baseline.contract, side=direction, broker=broker,
                             contract_alias=contract_alias,
                             expected_tp_ticks=bracket_ticks[0], expected_sl_ticks=bracket_ticks[1])


def prove_closed(baseline, filled_parent, history, *, side, cap, expected_child_ids):
    """Prove a known bracket exit and its cancellation from exact Paper history IDs."""
    _same_scope(baseline, history)
    direction = _side(side)
    _require(history.source == "history" and direction and _tick_aligned(cap, TICK),
             "PAPER_CLOSURE_REQUIRES_HISTORY_AND_LIMIT_INTENT")
    by_id = {order.order_id: order for order in history.orders}
    ids = set(expected_child_ids or ())
    _require(len(ids) == 2 and filled_parent.order_id not in ids and not ids & baseline.order_ids
             and ids <= by_id.keys(), "PAPER_EXACT_CHILD_HISTORY_MISSING")
    parent = by_id.get(filled_parent.order_id)
    _require(parent and parent.status == "filled" and parent.order_type == "limit"
             and parent.order_id not in baseline.order_ids and parent.limit_price == cap
             and parent.contract == baseline.contract and parent.side == direction and parent.quantity == 1
             and parent.fill_price == filled_parent.fill_price and parent.placing_time == filled_parent.placing_time
             and parent.closing_time is not None and _fill_within_cap(parent, direction, cap),
             "PAPER_FILLED_PARENT_HISTORY_UNVERIFIED")
    children = [by_id[order_id] for order_id in ids]
    opposite = "sell" if direction == "buy" else "buy"
    _require(all(order.contract == parent.contract and order.side == opposite and order.quantity == 1
                 and order.placing_time >= parent.placing_time and order.closing_time is not None
                 and parent.closing_time <= order.closing_time <= history.observed_at.replace(microsecond=0)
                 for order in children), "PAPER_CHILD_HISTORY_SCOPE_OR_TIME_MISMATCH")
    stops = [order for order in children if order.order_type in {"stop", "stop loss"}
             and _tick_aligned(order.stop_price, TICK) and order.limit_price is None]
    targets = [order for order in children if order.order_type in {"limit", "take profit"}
               and _tick_aligned(order.limit_price, TICK) and order.stop_price is None]
    _require(len(stops) == len(targets) == 1, "PAPER_CLOSED_CHILD_TYPES_OR_PRICES_UNVERIFIED")
    executed = [order for order in children if order.status == "filled" and _tick_aligned(order.fill_price, TICK)]
    cancelled = [order for order in children if order.status == "cancelled" and order.fill_price is None]
    _require(len(executed) == len(cancelled) == 1 and executed[0].closing_time <= cancelled[0].closing_time,
             "PAPER_ONE_FILLED_EXIT_AND_ONE_CANCELLED_SIBLING_REQUIRED")
    return PaperClosedTrade(parent, executed[0], cancelled[0])
