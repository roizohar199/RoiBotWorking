"""Stage a fill-relative price amendment in TradingView's Paper position editor."""

import re
import time
from dataclasses import dataclass

from post_entry_verification import _price, read_position_evidence


SUBMITTED = "SUBMITTED"
_POSITION_EDITOR_TIMEOUT = .9
_CONFIRM_READY_TIMEOUT = .75


def _label(node):
    return " ".join(node.Name.replace("\u2026", "...").split()).casefold()


def _single(items):
    return items[0] if len(items) == 1 else None


def _read_value(field):
    pattern = field.GetValuePattern()
    value = pattern.Value if pattern is not None else None
    return _price(value.strip()) if isinstance(value, str) else None


def _invoke(button):
    get_invoke = getattr(button, "GetInvokePattern", None)
    pattern = get_invoke() if get_invoke is not None else None
    if pattern is not None:
        return pattern.Invoke(waitTime=0)
    pattern = button.GetLegacyIAccessiblePattern()
    if pattern is None:
        raise RuntimeError("Native button action unavailable")
    return pattern.DoDefaultAction(waitTime=0)


def _protect_button(reader, position):
    tables = [node for node in reader._walk(reader.manager, limit=350, depth=18, skip_tables=True)
              if node.ControlTypeName in ("TableControl", "DataGridControl") and reader._has_layout(node)]
    table = _single(tables)
    if table is None or read_position_evidence(table, reader._has_layout) != (position,):
        return None
    return _single([node for node in reader._walk(table, limit=250, depth=12)
                    if node.ControlTypeName == "ButtonControl" and _label(node) in ("protect position", "protect position...")
                    and reader._has_layout(node) and node.IsEnabled])


def _position_heading_matches(node, position):
    match = re.fullmatch(r"(long|short)\s+([1-9][0-9]*)\s*@\s*([0-9,.]+)", _label(node))
    return bool(match and (match[1] == "long") == (position.side == "buy")
                and int(match[2]) == position.quantity and _price(match[3]) == position.fill_price)


@dataclass(frozen=True)
class _Editor:
    target: object
    stop: object
    switches: tuple
    confirm: object
    discard: object

    def protections_enabled(self):
        return all(button.GetTogglePattern().ToggleState == 1 for button in self.switches)


def _trading_panel(reader):
    cached = getattr(reader, "paper_trading_panel", None)
    try:
        if cached is not None and reader._visible(cached) and _label(cached) == "trading panel":
            return cached
    except Exception:
        reader.paper_trading_panel = None
    root = reader.document if reader.document is not None else reader.window
    panel = _single([node for node in reader._walk(root, limit=1400, depth=28, skip_tables=True, breadth_first=True)
                     if _label(node) == "trading panel" and reader._visible(node)])
    reader.paper_trading_panel = panel
    return panel


def _editor(reader, panel, position):
    if panel is None or not reader._visible(panel) or _label(panel) != "trading panel":
        return None
    nodes = [node for node in reader._walk(panel, limit=300, depth=18) if reader._visible(node)]
    labels = [_label(node) for node in nodes]
    contract = position.contract.casefold()
    if not any(node.ControlTypeName == "TextControl" and label in (contract, "cme_mini:" + contract)
               for node, label in zip(nodes, labels)):
        return None
    if not any(node.ControlTypeName == "TextControl" and _position_heading_matches(node, position) for node in nodes):
        return None
    buttons = [(index, node, label) for index, (node, label) in enumerate(zip(nodes, labels))
               if node.ControlTypeName == "ButtonControl"]
    target_label = _single([(index, node) for index, node, label in buttons if label == "take profit price"])
    stop_label = _single([(index, node) for index, node, label in buttons if label == "stop loss price"])
    confirm = _single([(index, node) for index, node, label in buttons if label == "confirm"])
    discard = _single([node for _, node, label in buttons if label == "discard"])
    if target_label is None or stop_label is None or confirm is None or discard is None:
        return None
    first, second, last = target_label[0], stop_label[0], confirm[0]
    if not first < second < last:
        return None
    target = _single([node for node in nodes[first + 1:second] if node.ControlTypeName in ("EditControl", "SpinnerControl")])
    stop = _single([node for node in nodes[second + 1:last] if node.ControlTypeName in ("EditControl", "SpinnerControl")])
    switches = tuple(node for index, node, _ in buttons if index < last and node.GetTogglePattern() is not None)
    if target is None or stop is None or len(switches) != 2 or not target.IsEnabled or not stop.IsEnabled:
        return None
    return _Editor(target, stop, switches, confirm[1], discard)


def _set_price(field, price, *, delay=.05):
    pattern = field.GetValuePattern()
    if pattern is None or pattern.IsReadOnly:
        return False
    pattern.SetValue(format(price, ".2f"), waitTime=delay)
    return True


def _discard_owned_draft(reader, panel, position, plan, editor_id, still_current):
    if not still_current():
        return
    editor = _editor(reader, panel, position)
    if (editor is not None and editor.discard.IsEnabled and editor.discard.GetRuntimeId() == editor_id
            and _read_value(editor.target) in (position.take_profit, plan.take_profit)
            and _read_value(editor.stop) in (position.stop_loss, plan.stop_loss)):
        _invoke(editor.discard)


def _runtime_id(control):
    try:
        return control.GetRuntimeId() or None
    except Exception:
        return None


def _hidden_trading_dock(panel):
    try:
        if panel is None or panel.ControlTypeName != "GroupControl" or _label(panel) != "trading panel":
            return False
        classes = panel.ClassName.split()
        return "layout__area--tradingpanel" in classes and any(name.startswith("hidden-") for name in classes)
    except Exception:
        return False


def amend_paper_bracket(reader, position, plan, still_current, *, on_owned_dock_confirmed=None,
                        can_submit=None, initial_ib3c=False, before_open=None):
    """Modify in-place, preserving active exits until the editor submits both prices.

    The caller supplies a fresh account/position predicate and verifies published
    exits independently. A native Confirm alone does not prove broker acceptance.
    The opening check may reuse a recent native observation. Confirm always
    runs the separate fresh check supplied by the caller.
    """
    panel = editor_id = None
    submit_attempted = False
    phase = "CHECK_PAPER"
    window_unverified = ("PAPER_INITIAL_BRACKET_WINDOW_UNVERIFIED" if initial_ib3c
                         else "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED")
    check_open = before_open or can_submit or still_current
    open_refusal = window_unverified if can_submit is not None else "PAPER_POSITION_CHANGED"
    try:
        if reader.broker_control.Name != "Paper Trading":
            return "PAPER_POSITION_CHANGED"
        if not check_open():
            return open_refusal
        phase = "DISCOVER_PANEL"
        try:
            panel = _trading_panel(reader)
        except Exception as error:
            if type(error).__name__ != "COMError":
                raise
            reader.paper_trading_panel = None
            time.sleep(.03)
            if not check_open():
                return open_refusal
            panel = _trading_panel(reader)
        if _editor(reader, panel, position) is not None:
            return "POSITION_EDITOR_ALREADY_OPEN"
        hidden_dock = on_owned_dock_confirmed is not None and _hidden_trading_dock(panel)
        phase = "LOCATE_PROTECT"
        button = _protect_button(reader, position)
        if button is None:
            return "POSITION_EDITOR_BUTTON_UNVERIFIED"
        phase = "OPEN"
        _invoke(button)
        deadline = time.monotonic() + _POSITION_EDITOR_TIMEOUT
        phase = "DISCOVER_EDITOR"
        while True:
            try:
                if panel is None:
                    panel = _trading_panel(reader)
                editor = _editor(reader, panel, position)
                if editor is not None:
                    break
                if time.monotonic() >= deadline:
                    return "POSITION_EDITOR_UNVERIFIED"
            except Exception as error:
                if type(error).__name__ != "COMError" or time.monotonic() >= deadline:
                    raise
                panel = None
            if initial_ib3c:
                # Chrome can replace the collapsed dock when the editor opens.
                reader.paper_trading_panel = None
                panel = None
            time.sleep(.03)
        phase = "READ_ORIGINAL"
        if not editor.protections_enabled():
            return "POSITION_EDITOR_EXITS_NOT_ENABLED"
        if (_read_value(editor.target), _read_value(editor.stop)) != (position.take_profit, position.stop_loss):
            return "POSITION_EDITOR_ORIGINAL_PRICES_UNVERIFIED"
        # A new editor opened by this call can be cleaned up only if its
        # native Discard identity and its staged/current prices still match.
        editor_id = _runtime_id(editor.discard)
        owned_confirm_id = _runtime_id(editor.confirm) if hidden_dock and editor_id is not None else None
        phase = "WRITE_TARGET"
        if _read_value(editor.target) != plan.take_profit and not _set_price(editor.target, plan.take_profit):
            return "POSITION_EDITOR_TARGET_NOT_WRITABLE"
        if plan.take_profit != position.take_profit:
            phase = "READ_TARGET"
            editor = _editor(reader, panel, position)
            if editor is None or _read_value(editor.target) != plan.take_profit or not editor.protections_enabled():
                return "POSITION_EDITOR_TARGET_READBACK_MISMATCH"
        phase = "WRITE_STOP"
        if (_read_value(editor.stop) != plan.stop_loss
                and not _set_price(editor.stop, plan.stop_loss, delay=0 if can_submit is not None else .05)):
            return "POSITION_EDITOR_STOP_NOT_WRITABLE"
        phase = "CHECK_CURRENT"
        if can_submit is None and not still_current():
            return "PAPER_POSITION_CHANGED"
        phase = "READBACK"
        confirm_deadline = time.monotonic() + (_CONFIRM_READY_TIMEOUT if can_submit is not None else 0)
        prices_mismatch = False
        while True:
            try:
                if can_submit is None or editor is None:
                    editor = _editor(reader, panel, position)
                if editor is not None and editor.confirm.IsEnabled and editor.protections_enabled():
                    prices_mismatch = (_read_value(editor.target), _read_value(editor.stop)) != (plan.take_profit, plan.stop_loss)
                    if not prices_mismatch:
                        break
                    if can_submit is None:
                        return "POSITION_EDITOR_PRICE_READBACK_MISMATCH"
            except Exception as error:
                if can_submit is None or type(error).__name__ != "COMError":
                    raise
                editor = None
            if time.monotonic() >= confirm_deadline:
                if can_submit is not None and not can_submit():
                    return window_unverified
                if prices_mismatch:
                    return "POSITION_EDITOR_PRICE_READBACK_MISMATCH"
                return "POSITION_EDITOR_CONFIRM_UNAVAILABLE"
            time.sleep(.025)
        if can_submit is not None:
            if editor_id is None or _runtime_id(editor.discard) != editor_id:
                return "POSITION_EDITOR_CONFIRM_UNAVAILABLE"
            if not can_submit():
                return window_unverified
            if (not editor.confirm.IsEnabled or not editor.protections_enabled()
                    or _runtime_id(editor.discard) != editor_id):
                return "POSITION_EDITOR_CONFIRM_UNAVAILABLE"
            if (_read_value(editor.target), _read_value(editor.stop)) != (plan.take_profit, plan.stop_loss):
                return "POSITION_EDITOR_PRICE_READBACK_MISMATCH"
        confirm_owned_dock = (owned_confirm_id is not None and _runtime_id(editor.confirm) == owned_confirm_id
                              and _runtime_id(editor.discard) == editor_id)
        submit_attempted = True
        if _invoke(editor.confirm) is False:
            return "POSITION_EDITOR_SUBMISSION_UNCERTAIN"
        if confirm_owned_dock:
            try:
                on_owned_dock_confirmed()
            except Exception:
                pass
        return SUBMITTED
    except Exception as error:
        if submit_attempted:
            return "POSITION_EDITOR_SUBMISSION_UNCERTAIN"
        return f"POSITION_EDITOR_UIA_{phase}_{type(error).__name__.upper()}"
    finally:
        if editor_id is not None and not submit_attempted:
            try:
                _discard_owned_draft(reader, panel, position, plan, editor_id, still_current)
            except Exception:
                pass
