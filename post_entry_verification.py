"""Read-only position and working-order evidence from the TradingView account grid."""

import re
from dataclasses import dataclass, replace
from decimal import Decimal, DecimalException, ROUND_CEILING, ROUND_FLOOR


_PRICE = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")
_CONTRACT = re.compile(r"(?:CME_MINI:)?((?:MNQ|NQ)[HMUZ](?:20[0-9]{2}|[0-9]{1,2}))")
_ORDER_ID = re.compile(r"[0-9]{1,20}")
_POSITION_HEADERS = ("symbol", "side", "quantity", "avg fill price")
_EXIT_HEADERS = ("take profit", "stop loss")
_ORDER_HEADERS = ("symbol", "side", "type", "quantity", "limit price", "stop price", "status", "order id")
_TRADOVATE_QUANTITY_HEADERS = ("remaining qty", "filled qty")
_PAPER_HEADER_IDS = {"symbol": "symbol", "side": "side", "qty": "quantity", "avgPrice": "avg fill price",
                     "takeProfit": "take profit", "stopLoss": "stop loss", "type": "type",
                     "limitPrice": "limit price", "stopPrice": "stop price", "status": "status", "id": "order id"}
_TRADOVATE_HEADER_IDS = {**_PAPER_HEADER_IDS, "remainingQty": "remaining qty", "filledQty": "filled qty"}
_TERMINAL_ORDER_STATUSES = {"filled", "cancelled", "canceled", "rejected", "expired"}
_EMPTY = "nothing to show yet. your account activity will appear here."
_STOP_TYPES = {"stop", "stop loss", "stop market", "stop loss market"}
_TARGET_TYPES = {"limit", "take profit"}
_NQ_TICK_SIZE = Decimal("0.25")


@dataclass(frozen=True)
class PositionEvidence:
    contract: str
    side: str
    quantity: int
    fill_price: Decimal
    take_profit: Decimal | None = None
    stop_loss: Decimal | None = None


@dataclass(frozen=True)
class WorkingOrderEvidence:
    contract: str
    side: str
    quantity: int
    order_type: str
    status: str
    order_id: str
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None


@dataclass(frozen=True)
class FillRelativeBracket:
    take_profit: Decimal
    stop_loss: Decimal


@dataclass(frozen=True)
class PaperStopAdjustment(FillRelativeBracket):
    """A tighter stop paired with the position's existing target."""


@dataclass(frozen=True)
class PostEntryEvidence:
    status: str
    reason: str
    position: PositionEvidence | None = None
    target: WorkingOrderEvidence | None = None
    stop: WorkingOrderEvidence | None = None
    plan: FillRelativeBracket | None = None
    expected_ticks: tuple[int | None, int | None] | None = None
    tick_size: Decimal = _NQ_TICK_SIZE

    @property
    def distances_match(self):
        position = self.position
        if self.plan is None or position is None or position.take_profit is None or position.stop_loss is None:
            return None
        return (position.take_profit, position.stop_loss) == (self.plan.take_profit, self.plan.stop_loss)

    def journal_fields(self):
        position = self.position
        fields = {
            "verification_status": self.status,
            "verification_reason": self.reason,
            "fill_verified": position is not None,
            "protection_verified": self.target is not None and self.stop is not None,
            "contract": position.contract if position else None,
            "filled_quantity": position.quantity if position else None,
            "fill_price": str(position.fill_price) if position else None,
            "take_profit": str(position.take_profit) if position and position.take_profit is not None else None,
            "stop_loss": str(position.stop_loss) if position and position.stop_loss is not None else None,
            "take_profit_order_id": self.target.order_id if self.target else None,
            "stop_loss_order_id": self.stop.order_id if self.stop else None,
        }
        if self.expected_ticks is not None:
            tp_ticks, sl_ticks = self.expected_ticks
            actual_tp_ticks = actual_sl_ticks = None
            if position is not None:
                sign = 1 if position.side == "buy" else -1
                if _tick_aligned(position.take_profit, self.tick_size):
                    actual_tp_ticks = _tick_distance(sign * (position.take_profit - position.fill_price), self.tick_size)
                if _tick_aligned(position.stop_loss, self.tick_size):
                    actual_sl_ticks = _tick_distance(sign * (position.fill_price - position.stop_loss), self.tick_size)
            fields.update(expected_tp_ticks=tp_ticks, expected_sl_ticks=sl_ticks,
                          actual_tp_ticks=actual_tp_ticks, actual_sl_ticks=actual_sl_ticks,
                          desired_take_profit=str(self.plan.take_profit) if self.plan else None,
                          desired_stop_loss=str(self.plan.stop_loss) if self.plan else None,
                          distances_match=self.distances_match)
        return fields


def _label(value):
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def _price(value):
    if len(value) > 20 or not _PRICE.fullmatch(value):
        return None
    price = Decimal(value.replace(",", ""))
    return price if price > 0 else None


def _valid_optional_price(raw, parsed):
    return parsed is not None or raw in ("", "—", "-")


def _quantity(value):
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,7}", value) else None


def _contract(value):
    match = _CONTRACT.fullmatch(value) if isinstance(value, str) else None
    return match[1] if match else None


def _expected_contracts(contract, broker, contract_alias):
    symbol = _contract(contract)
    if symbol is None:
        return ()
    if contract_alias is None:
        return (symbol,)
    if broker != "Tradovate":
        return ()
    exact = re.fullmatch(r"((?:MNQ|NQ)[HMUZ])(20[0-9]{2})", symbol)
    alias = _contract(contract_alias)
    if exact is None or alias not in (exact[1] + exact[2][-1:], exact[1] + exact[2][-2:]):
        return ()
    return symbol, alias


def _side(value):
    return {"long": "buy", "short": "sell", "buy": "buy", "sell": "sell"}.get(_label(value))


def _positive_price(value):
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _tick_aligned(value, tick_size):
    try:
        return _positive_price(value) and value % tick_size == 0
    except DecimalException:
        return False


def _tick_distance(price_distance, tick_size):
    ticks = price_distance / tick_size
    return int(ticks) if ticks == ticks.to_integral_value() else float(ticks)


def _valid_tick_size(value):
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _positive_ticks(value):
    return type(value) is int and value > 0


def _correct_exit_sides(direction, fill, target, stop):
    return stop < fill < target if direction == "buy" else target < fill < stop


def _correct_profit_stop_sides(direction, fill, target, stop):
    return stop < target and fill < target if direction == "buy" else target < stop and target < fill


def fill_relative_bracket(fill_price, side, tp_ticks, sl_ticks, tick_size=_NQ_TICK_SIZE, *, round_average=False):
    """Derive on-tick exits from a verified execution price or Paper average fill."""
    direction = _side(side)
    if (not direction or not _valid_tick_size(tick_size) or not _positive_price(fill_price)
            or not _positive_ticks(tp_ticks) or not _positive_ticks(sl_ticks)
            or (not round_average and not _tick_aligned(fill_price, tick_size))):
        return None
    try:
        anchor = fill_price
        if round_average:
            # Round the target away from the average and the stop toward it.
            rounding = ROUND_CEILING if direction == "buy" else ROUND_FLOOR
            anchor = (fill_price / tick_size).to_integral_value(rounding=rounding) * tick_size
        step = tick_size if direction == "buy" else -tick_size
        target = anchor + step * tp_ticks
        stop = anchor - step * sl_ticks
        if not (_tick_aligned(target, tick_size) and _tick_aligned(stop, tick_size)):
            return None
        if not _correct_exit_sides(direction, fill_price, target, stop):
            return None
        return FillRelativeBracket(target, stop)
    except DecimalException:
        return None


def verify_post_entry(positions, working_orders, *, contract, side, quantity=1, tick_size=_NQ_TICK_SIZE,
                      expected_tp_ticks=None, expected_sl_ticks=None, broker=None, contract_alias=None,
                      allow_profit_stop=False, allow_paper_reanchor=False):
    """Require one exact position plus two distinct matching native working exits.

    Callers establish identity and freshness of the account samples and a
    flat/empty baseline before dispatch. A working-order badge alone is not evidence.
    """
    expected_ticks = None
    if expected_tp_ticks is not None or expected_sl_ticks is not None:
        expected_ticks = tuple(value if _positive_ticks(value) else None
                               for value in (expected_tp_ticks, expected_sl_ticks))

    plan = None

    def result(status, reason, position=None, target=None, stop=None):
        return PostEntryEvidence(status, reason, position, target, stop, plan, expected_ticks, tick_size)

    symbols, direction = _expected_contracts(contract, broker, contract_alias), _side(side)
    if not symbols or not direction:
        return result("FILL_UNVERIFIED", "EXPECTED_CONTRACT_OR_SIDE_UNVERIFIED")
    if not _valid_tick_size(tick_size):
        return result("FILL_UNVERIFIED", "EXPECTED_TICK_SIZE_UNVERIFIED")
    if positions is None or len(positions) != 1:
        return result("FILL_UNVERIFIED", "ONE_OPEN_POSITION_REQUIRED")
    position = positions[0]
    round_average = broker == "Paper Trading" and type(quantity) is int and quantity > 1
    if (position.contract not in symbols or position.side != direction or position.quantity != quantity
            or not _positive_price(position.fill_price)
            or (not round_average and not _tick_aligned(position.fill_price, tick_size))):
        return result("FILL_UNVERIFIED", "POSITION_DOES_NOT_MATCH_EXPECTED_FILL")

    if expected_ticks is not None:
        plan = fill_relative_bracket(position.fill_price, direction, *expected_ticks, tick_size=tick_size,
                                     round_average=round_average)
        if plan is None:
            return result("PROTECTION_UNVERIFIED", "FILL_RELATIVE_BRACKET_UNAVAILABLE", position)

    target, stop = position.take_profit, position.stop_loss
    tradovate = broker == "Tradovate"
    # Tradovate's Positions grid normally omits protection prices. Paper
    # continues to require them independently of the two order rows.
    if not tradovate:
        if not _tick_aligned(target, tick_size) or not _tick_aligned(stop, tick_size):
            return result("PROTECTION_UNVERIFIED", "POSITION_BRACKET_LEVELS_UNVERIFIED", position)
        if allow_paper_reanchor and plan is not None and broker == "Paper Trading":
            # A quote-relative Paper bracket can straddle the quote but miss
            # the fill entirely. Its actual working pair can still be repaired.
            valid_sides = stop < target if direction == "buy" else target < stop
        elif allow_profit_stop and broker == "Paper Trading":
            valid_sides = _correct_profit_stop_sides(direction, position.fill_price, target, stop)
        else:
            valid_sides = _correct_exit_sides(direction, position.fill_price, target, stop)
        if not valid_sides:
            return result("PROTECTION_UNVERIFIED", "POSITION_BRACKET_LEVELS_ON_WRONG_SIDE", position)
    if working_orders is None or len(working_orders) != 2:
        return result("PROTECTION_UNVERIFIED", "TWO_WORKING_EXIT_ORDERS_REQUIRED", position)
    opposite = "sell" if direction == "buy" else "buy"
    if any(order.contract not in symbols or order.side != opposite or order.quantity != quantity
           or order.status != "working" or not _ORDER_ID.fullmatch(order.order_id) for order in working_orders):
        return result("PROTECTION_UNVERIFIED", "WORKING_EXIT_ORDER_DOES_NOT_MATCH_POSITION", position)
    targets = [order for order in working_orders if order.order_type in _TARGET_TYPES
               and _tick_aligned(order.limit_price, tick_size) and order.stop_price is None
               and (order.limit_price == target or tradovate and target is None)]
    stops = [order for order in working_orders if order.order_type in _STOP_TYPES
             and _tick_aligned(order.stop_price, tick_size) and order.limit_price is None
             and (order.stop_price == stop or tradovate and stop is None)]
    if len(targets) != 1 or len(stops) != 1 or targets[0].order_id == stops[0].order_id:
        return result("PROTECTION_UNVERIFIED", "WORKING_EXIT_TYPES_PRICES_OR_IDS_UNVERIFIED", position)
    if tradovate:
        target, stop = targets[0].limit_price, stops[0].stop_price
        valid_sides = _correct_profit_stop_sides if allow_profit_stop else _correct_exit_sides
        if not valid_sides(direction, position.fill_price, target, stop):
            return result("PROTECTION_UNVERIFIED", "POSITION_BRACKET_LEVELS_ON_WRONG_SIDE", position)
        position = replace(position, take_profit=target, stop_loss=stop)
    if plan is not None and (target, stop) != (plan.take_profit, plan.stop_loss):
        return result("FILLED_PROTECTED_DISTANCE_MISMATCH", "WORKING_EXIT_DISTANCES_DO_NOT_MATCH_FILL",
                      position, targets[0], stops[0])
    return result("FILLED_PROTECTED", "POSITION_AND_TWO_WORKING_EXIT_ORDERS_MATCH", position, targets[0], stops[0])


def _header_label(value, broker):
    name = _label(value)
    return "quantity" if name == "qty" and broker == "Tradovate" else name


def _table_records(table, has_layout, required, optional=(), *, broker=None, max_rows=20):
    """Resolve columns by native header/index and never tokenize a flattened row."""
    try:
        if not has_layout(table):
            return None
        grid = table.GetGridPattern()
        row_count, column_count = grid.RowCount, grid.ColumnCount
        if not 0 <= row_count <= max_rows:
            return None
        headers = {}
        relevant = {*required, *optional}
        header_ids = _TRADOVATE_HEADER_IDS if broker == "Tradovate" else _PAPER_HEADER_IDS
        for header in table.GetTablePattern().GetColumnHeaders():
            name = _header_label(header.Name, broker)
            # Compact panes can hide header names while exposing each
            # native column's stable ID and grid index through UI Automation.
            from_id = header_ids.get(getattr(header, "AutomationId", ""))
            if from_id in relevant:
                if name and name != from_id:
                    return None
                name = from_id
            if name in relevant:
                index = header.GetGridItemPattern().Column
                if name in headers or index in headers.values() or not 0 <= index < column_count:
                    return None
                headers[name] = index
        if not all(name in headers for name in required):
            return None
        records = []
        for index in range(row_count):
            first = grid.GetItem(index, headers["symbol"])
            if not has_layout(first):
                return None
            if getattr(first, "ControlTypeName", "") == "HeaderItemControl" and (
                    getattr(first, "AutomationId", "") == "symbol" or _label(first.Name) == "symbol"):
                continue
            if _label(first.Name) == _EMPTY and row_count == 1:
                return ()
            row = {}
            header_cells = set()
            for name, column in headers.items():
                cell = first if name == "symbol" else grid.GetItem(index, column)
                cell_name = _header_label(cell.Name, broker)
                if index == 0 and header_ids.get(getattr(cell, "AutomationId", "")) == name and cell_name in ("", name):
                    header_cells.add(name)
                elif not has_layout(cell):
                    return None
                row[name] = cell.Name.strip()
            if all(name in header_cells or _header_label(row[name], broker) == name for name in required):
                continue
            records.append(row)
        return records
    except Exception:
        # A tab switch, unsupported UIA pattern or stale element is unknown.
        return None


def read_position_evidence(table, has_layout, *, broker=None):
    rows = _table_records(table, has_layout, _POSITION_HEADERS, _EXIT_HEADERS, broker=broker)
    if rows is None:
        return None
    result = []
    for row in rows:
        symbol, side = _contract(row["symbol"]), _side(row["side"])
        quantity, fill = _quantity(row["quantity"]), _price(row["avg fill price"])
        if symbol is None or side is None or quantity is None or fill is None:
            return None
        target_raw, stop_raw = row.get("take profit", ""), row.get("stop loss", "")
        target, stop = _price(target_raw), _price(stop_raw)
        if broker == "Tradovate" and (not _valid_optional_price(target_raw, target)
                                      or not _valid_optional_price(stop_raw, stop)):
            return None
        result.append(PositionEvidence(symbol, side, quantity, fill, target, stop))
    return tuple(result)


def read_working_order_evidence(table, has_layout, *, working_filter_selected=False, broker=None):
    # TradingView can omit the Status column within the native Working tab.
    # Only an independently verified, stable selection supplies that status.
    tradovate = broker == "Tradovate"
    if tradovate:
        required, optional = _ORDER_HEADERS + _TRADOVATE_QUANTITY_HEADERS, ()
    elif working_filter_selected:
        required, optional = tuple(name for name in _ORDER_HEADERS if name != "status"), ("status",)
    else:
        required, optional = _ORDER_HEADERS, ()
    rows = _table_records(table, has_layout, required, optional, broker=broker, max_rows=500 if tradovate else 20)
    if rows is None:
        return None
    result = []
    order_ids = set()
    for row in rows:
        order_type, status = _label(row["type"]), _label(row.get("status", "working"))
        order_id = row["order id"]
        if not _ORDER_ID.fullmatch(order_id) or not status:
            return None
        if tradovate:
            if order_id in order_ids:
                return None
            order_ids.add(order_id)
            if status in _TERMINAL_ORDER_STATUSES:
                continue
            if status != "working":
                return None
        symbol, side = _contract(row["symbol"]), _side(row["side"])
        quantity = _quantity(row["quantity"])
        if symbol is None or side is None or quantity is None or not order_type:
            return None
        if tradovate and (_quantity(row["remaining qty"]) != quantity or row["filled qty"] != "0"):
            return None
        limit_raw, stop_raw = row["limit price"], row["stop price"]
        limit, stop = _price(limit_raw), _price(stop_raw)
        if not _valid_optional_price(limit_raw, limit) or not _valid_optional_price(stop_raw, stop):
            return None
        result.append(WorkingOrderEvidence(symbol, side, quantity, order_type, status, order_id, limit, stop))
    return tuple(result)
