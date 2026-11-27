"""Edit the absolute price of one existing Tradovate working exit in TradingView."""

import re
import time
from decimal import Decimal

from paper_bracket_editor import SUBMITTED, _invoke, _label, _read_value, _runtime_id, _set_price, _single, _trading_panel
from post_entry_verification import (
    PaperStopAdjustment, _STOP_TYPES, _TARGET_TYPES, _tick_aligned, read_working_order_evidence, verify_post_entry,
)


_EDITOR_TIMEOUT = .9
_TICK = Decimal("0.25")
_PRICE_LABELS = {"stop": {"price", "stop price"}, "limit": {"price", "limit price"}}


def _leg_price(order):
    if order.order_type in _STOP_TYPES and order.limit_price is None:
        return "stop", order.stop_price
    if order.order_type in _TARGET_TYPES and order.stop_price is None:
        return "limit", order.limit_price
    return None, None


def _modify_button(reader, order, expected_orders=None):
    if not reader._select_account_tab("orders"):
        return None
    table = _single([node for node in reader._walk(reader.manager, limit=350, depth=18, skip_tables=True)
                     if node.ControlTypeName in ("TableControl", "DataGridControl") and reader._has_layout(node)])
    if table is None:
        return None
    orders = read_working_order_evidence(table, reader._has_layout, broker="Tradovate") or ()
    if expected_orders is not None and (len(orders) != len(expected_orders) or set(orders) != expected_orders):
        return None
    if _single([candidate for candidate in orders if candidate.order_id == order.order_id]) != order:
        return None
    header = _single([node for node in table.GetTablePattern().GetColumnHeaders()
                      if _label(node) == "order id" or (_label(node) == "" and node.AutomationId == "id")])
    if header is None:
        return None
    column = header.GetGridItemPattern().Column
    grid = table.GetGridPattern()
    cell = _single([item for index in range(grid.RowCount) if (item := grid.GetItem(index, column)) is not None
                    and item.Name.strip() == order.order_id and reader._has_layout(item)])
    if cell is None:
        return None
    row = cell.GetParentControl()
    if row is None or row.ControlTypeName != "DataItemControl":
        return None
    return _single([node for node in reader._walk(row, limit=50, depth=6)
                    if node.ControlTypeName == "ButtonControl" and _label(node) in ("modify order", "modify order...")
                    and node.IsEnabled and reader._has_layout(node)])


def _field_value(field):
    pattern = field.GetValuePattern()
    return pattern.Value.strip() if pattern is not None and isinstance(pattern.Value, str) else ""


def _selected(node):
    pattern = node.GetSelectionItemPattern()
    return pattern is not None and pattern.IsSelected


def _editor(reader, order, kind, *, require_trade_match=True, execution_contract=None):
    panel = _trading_panel(reader)
    if panel is None:
        return None
    nodes = [node for node in reader._walk(panel, limit=300, depth=18) if reader._visible(node)]
    if not any(_label(node) in ("modify order", "edit order") and node.ControlTypeName != "ButtonControl"
               for node in nodes):
        return None
    if not require_trade_match:
        return True
    symbols = {order.contract.casefold()}
    if execution_contract:
        symbols.add(execution_contract.casefold())
    labels = symbols | {"cme_mini:" + symbol for symbol in symbols}
    if not any(node.ControlTypeName == "TextControl" and _label(node) in labels
               for node in nodes):
        return None
    alternatives = "|".join(re.escape(symbol) for symbol in sorted(symbols))
    summary = re.compile(rf"(?:modify )?{order.side} {order.quantity} (?:cme_mini:)?(?:{alternatives}) {kind}")
    fields = [node for node in nodes if node.ControlTypeName in ("EditControl", "SpinnerControl") and node.IsEnabled]
    quantity = _single([node for node in fields if _label(node) in ("units", "qty", "quantity")])
    side = _single([node for node in nodes if node.ControlTypeName in ("RadioButtonControl", "TabItemControl")
                    and _label(node) in ("buy", "sell") and _selected(node)])
    order_type = _single([node for node in nodes if node.ControlTypeName == "TabItemControl"
                          and _label(node) in ("market", "limit", "stop", "stop limit") and _selected(node)])
    if not any(summary.fullmatch(_label(node)) for node in nodes) and (
            side is None or _label(side) != order.side or order_type is None or _label(order_type) != kind
            or quantity is None or _field_value(quantity) != str(order.quantity)):
        return None
    price = _single([node for node in fields if _label(node) in _PRICE_LABELS[kind]])
    confirm = _single([node for node in nodes if node.ControlTypeName == "ButtonControl"
                       and (_label(node) in ("modify", "modify order", "confirm") or summary.fullmatch(_label(node)))])
    return (price, confirm) if price is not None and confirm is not None else None


def edit_tradovate_working_order(reader, order, price, still_current, *, expected_orders=None, can_submit=None,
                                 execution_contract=None):
    """Submit at most one native price modification of a previously verified leg.

    The caller verifies the account and open position again and reads back both
    working legs independently. Native submission alone does not prove success.
    """
    kind, original_price = _leg_price(order)
    if (order.status != "working" or order.side not in ("buy", "sell") or kind is None
            or not _tick_aligned(original_price, _TICK) or not _tick_aligned(price, _TICK)):
        return "TRADOVATE_ORDER_PLAN_UNVERIFIED"
    if price == original_price:
        return "TRADOVATE_ORDER_PRICE_ALREADY_CORRECT"

    def current():
        return reader.broker_control.Name == "Tradovate" and still_current() and reader.broker_control.Name == "Tradovate"

    submit_attempted = False
    phase = "LOCATE"
    try:
        if not current():
            return "TRADOVATE_ORDER_ACCOUNT_OR_POSITION_CHANGED"
        if _editor(reader, order, kind, require_trade_match=False) is not None:
            return "TRADOVATE_ORDER_EDITOR_ALREADY_OPEN"
        button = _modify_button(reader, order, expected_orders)
        if button is None or reader.broker_control.Name != "Tradovate":
            return "TRADOVATE_WORKING_ORDER_UNVERIFIED"
        phase = "OPEN"
        _invoke(button)
        deadline = time.monotonic() + _EDITOR_TIMEOUT
        phase = "DISCOVER_EDITOR"
        editor = _editor(reader, order, kind, execution_contract=execution_contract)
        while editor is None and time.monotonic() < deadline:
            time.sleep(.03)
            editor = _editor(reader, order, kind, execution_contract=execution_contract)
        if editor is None or _read_value(editor[0]) != original_price:
            return "TRADOVATE_ORDER_ORIGINAL_PRICE_UNVERIFIED"
        field, confirm = editor
        editor_id = _runtime_id(confirm)
        phase = "STAGE_PRICE"
        if not _set_price(field, price):
            return "TRADOVATE_ORDER_PRICE_NOT_WRITABLE"
        phase = "RECHECK"
        if not current() or _modify_button(reader, order, expected_orders) is None:
            return "TRADOVATE_ORDER_ACCOUNT_OR_POSITION_CHANGED"
        if can_submit is not None and not can_submit():
            return "TRADOVATE_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED"
        editor = _editor(reader, order, kind, execution_contract=execution_contract)
        if (editor is None or not editor[1].IsEnabled or _read_value(editor[0]) != price
                or (editor_id is not None and _runtime_id(editor[1]) != editor_id)
                or reader.broker_control.Name != "Tradovate"):
            return "TRADOVATE_ORDER_PRICE_READBACK_UNVERIFIED"
        submit_attempted = True
        return "POSITION_EDITOR_SUBMISSION_UNCERTAIN" if _invoke(editor[1]) is False else SUBMITTED
    except Exception as error:
        if submit_attempted:
            return "POSITION_EDITOR_SUBMISSION_UNCERTAIN"
        return f"TRADOVATE_ORDER_UIA_{phase}_{type(error).__name__.upper()}"


def amend_tradovate_stop(reader, opened, plan, deadline, *, contract_alias=None):
    """Amend only a verified working stop in the active Tradovate account."""
    if (not isinstance(plan, PaperStopAdjustment) or not opened.page_ok or not opened.foreground
            or opened.broker != "Tradovate" or not opened.account or opened.position != "open"
            or not re.fullmatch(r"(?:MNQ|NQ)[HMUZ]20[0-9]{2}", opened.execution_contract or "")
            or len(opened.position_evidence or ()) != 1):
        return "TRADOVATE_DYNAMIC_STOP_SCOPE_UNVERIFIED"
    position = opened.position_evidence[0]
    active = verify_post_entry(opened.position_evidence, opened.working_order_evidence,
                               contract=opened.execution_contract, side=position.side,
                               broker="Tradovate", contract_alias=contract_alias, allow_profit_stop=True)
    if active.status != "FILLED_PROTECTED":
        return "TRADOVATE_WORKING_BRACKET_REQUIRED"
    if plan.take_profit != active.target.limit_price or not _tick_aligned(plan.stop_loss, _TICK):
        return "TRADOVATE_DYNAMIC_STOP_PLAN_UNVERIFIED"
    sign = 1 if position.side == "buy" else -1
    if not active.stop.stop_price * sign < plan.stop_loss * sign < plan.take_profit * sign:
        return "TRADOVATE_DYNAMIC_STOP_PLAN_UNVERIFIED"
    expected_orders = {active.target, active.stop}

    def same_account(view):
        return (view.page_ok and view.foreground and (view.broker, view.account, view.execution_contract)
                == (opened.broker, opened.account, opened.execution_contract))

    def usable_quote(view, now):
        if (not view.execution_quote or view.execution_quote_at is None
                or not 0 <= now - view.execution_quote_at <= .75):
            return False
        bid, ask = view.execution_quote
        if not _tick_aligned(bid, _TICK) or not _tick_aligned(ask, _TICK) or ask < bid:
            return False
        mark = bid if sign == 1 else ask
        return plan.stop_loss * sign < mark * sign < plan.take_profit * sign

    def still_current():
        if time.monotonic() >= deadline:
            return False
        account = reader.read(include_entry=False, include_execution_quote=True)
        if not same_account(account) or not reader._select_account_tab("positions"):
            return False
        fresh = reader.read(include_entry=False, include_trade_details=True, include_execution_quote=True)
        now = time.monotonic()
        return (now < deadline and same_account(fresh) and fresh.position == "open"
                and fresh.position_evidence == opened.position_evidence and usable_quote(fresh, now))

    def can_submit():
        fresh = reader.read(include_entry=False, include_trade_details=True, include_execution_quote=True)
        now = time.monotonic()
        orders = fresh.working_order_evidence or ()
        return (now < deadline and same_account(fresh) and len(orders) == len(expected_orders)
                and set(orders) == expected_orders and usable_quote(fresh, now))

    try:
        return edit_tradovate_working_order(reader, active.stop, plan.stop_loss, still_current,
                                            expected_orders=expected_orders, can_submit=can_submit,
                                            execution_contract=opened.execution_contract)
    finally:
        if reader.manager and same_account(reader.read(include_entry=False, include_execution_quote=True)):
            reader._select_account_tab("positions")
