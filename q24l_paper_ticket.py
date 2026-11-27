"""Native Paper-only limit order ticket and its exact-parent cancel action."""

import re
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum

from paper_bracket_editor import _hidden_trading_dock, _invoke, _label, _read_value, _runtime_id, _single
from position_guard import approved_accounts
from post_entry_verification import WorkingOrderEvidence, _price, fill_relative_bracket
from q24l_paper_snapshot import CONTRACT


TARGET_TICKS = 410
STOP_TICKS = 80
PAPER = "Paper Trading"
SUBMITTED = "SUBMITTED"
DISPATCH_UNCERTAIN = "DISPATCH_UNCERTAIN"
CANCEL_SUBMITTED = "CANCEL_SUBMITTED"
CANCEL_UNCERTAIN = "CANCEL_UNCERTAIN"
_EDIT = ("EditControl", "SpinnerControl")
_NATIVE_ID = re.compile(r"[0-9]{1,20}")
_QUOTE = re.compile(r"(buy|sell) ([0-9,.]+)")
_SUBMIT = re.compile(r"(buy|sell) 1 (m?nq[hmuz](?:20[0-9]{2}|[0-9])) @ ([0-9,.]+) (limit|stop)")
_EXIT_MODES = ("ticks", "price", "usd", "percent", "%")
_CHART_TOOLBAR_IDS = {
    "header-toolbar-symbol-search", "header-toolbar-layouts", "header-toolbar-properties",
}
_UI_WAIT = 1.35
_DOCK_WAIT = 1.8


class PostCommitRefusal(str, Enum):
    """The ticket changed after the journal write and no native invoke occurred."""

    SCOPE_CHANGED = "TICKET_POST_COMMIT_SCOPE_OR_ADMISSION_UNVERIFIED"
    DRAFT_CHANGED = "TICKET_POST_COMMIT_READBACK_MISMATCH"


@dataclass(frozen=True)
class _Exit:
    switch: object
    mode: str
    field: object
    mode_control: object

    def enabled(self):
        return self.switch.IsEnabled and self.switch.GetTogglePattern().ToggleState == 1


def _write(field, value):
    action = field.GetValuePattern() if field is not None and field.IsEnabled else None
    if action is None or action.IsReadOnly:
        return False
    action.SetValue(value, waitTime=.05)
    return True


def _tab(node):
    return node.GetSelectionItemPattern() if node is not None and node.IsEnabled else None


class PaperLimitTicket:
    """Accept staged UIA evidence only after a pinned Paper page read."""

    cancel_labels = frozenset({"cancel"})
    recheck_after_commit = False
    recheck_cancel_after_commit = False
    gtd_labels = frozenset({"gtd"})
    order_type = "limit"
    price_field_labels = frozenset({"price"})

    def __init__(self, reader, account, contract, *, open_on_demand=False, clock=time.monotonic, sleep=time.sleep):
        if (not isinstance(contract, str) or not CONTRACT.fullmatch(contract)
                or not isinstance(account, str) or not account or account.strip() != account):
            raise ValueError("Exact Paper account and dated NQ or MNQ contract required")
        binding = reader.binding
        if (binding.get("paper_only") is not True or binding.get("tradovate_demo_only")
                or approved_accounts(reader.cfg) != {(account, PAPER)}):
            raise ValueError("Ticket reader must be configured with the one approved Paper account")
        self.reader = reader
        self.account = account
        self.contract = contract
        self.open_on_demand = open_on_demand
        self.clock = clock
        self.sleep = sleep

    def _scope(self, view):
        age = self.clock() - view.observed_at
        broker = self.reader.broker_control
        return (0 <= age <= 2 and view.page_ok and view.foreground and view.account == self.account
                and view.broker == PAPER and view.account_type == "paper" and broker is not None
                and broker.Name == PAPER and self.reader._visible(broker))

    def _read(self, *, details=False):
        view = self.reader.read(include_entry=False, include_trade_details=details)
        return view if self._scope(view) else None

    def _flat(self):
        view = self._read()
        return view is not None and view.position == "flat" and view.working_orders == 0

    def _nodes(self, root):
        return [node for node in self.reader._walk(root, limit=360, depth=23) if self.reader._has_layout(node)]

    def _contract_names(self):
        return {self.contract.casefold()}

    def _contract_heading(self, nodes):
        names = self._contract_names()
        labels = names | {"cme_mini:" + name for name in names}
        headings = [node for node in nodes if node.ControlTypeName == "TextControl"
                    and (_label(node) in labels
                         or re.match(r"(?i)^m?nq[hmuz](?:20[0-9]{2}|[0-9]), (order|position) ", node.Name))]
        # The dated contract title is outside the order-ticket descendants.
        # Reject the separate order/position editor, even if it exposes a price.
        if len(headings) != 1 or _label(headings[0]) not in labels:
            return None
        return headings[0]

    def _ticket_in_panel(self, nodes):
        if self._contract_heading(nodes) is None:
            return None
        return _single([node for node in nodes if _label(node) == "order ticket" and self.reader._visible(node)])

    def _ticket(self):
        panel = self._open_panel()
        return None if panel is None else self._ticket_in_panel(self._nodes(panel))

    def _ticket_nodes(self):
        ticket = self._ticket()
        return self._nodes(ticket) if ticket is not None else []

    def _chart_nodes(self):
        root = self.reader.document if self.reader.document is not None else self.reader.window
        # Dock and toolbar live in the page shell above the chart and log contents.
        return list(self.reader._walk(root, limit=900, depth=12, skip_tables=True, breadth_first=True))

    def _dock_nodes(self):
        root = self.reader.document if self.reader.document is not None else self.reader.window
        return self.reader._walk(root, limit=400, depth=6, skip_tables=True, breadth_first=True)

    def _open_panel(self):
        # The closed accessibility dock can stay visible or be replaced when Trade opens.
        return _single([panel for panel in self._visible_docks(self._dock_nodes())
                        if not _hidden_trading_dock(panel)])

    def _visible_docks(self, nodes):
        return [node for node in nodes if node.ControlTypeName == "GroupControl"
                and _label(node) == "trading panel" and self.reader._visible(node)]

    def _dock_is_closed(self):
        panels = self._visible_docks(self._dock_nodes())
        return len(panels) <= 1 and all(_hidden_trading_dock(panel) for panel in panels)

    def _trade_opener(self):
        if not self._dock_is_closed():
            return None
        nodes = self._chart_nodes()
        settings = _single([node for node in nodes if node.ControlTypeName == "ButtonControl"
                            and node.AutomationId == "header-toolbar-properties" and self.reader._visible(node)])
        toolbar = settings
        for _ in range(4):
            toolbar = toolbar.GetParentControl() if toolbar is not None else None
            if toolbar is None:
                return None
            if toolbar.ControlTypeName == "ToolBarControl" and self.reader._visible(toolbar):
                controls = list(self.reader._walk(toolbar, limit=240, depth=8))
                if not _CHART_TOOLBAR_IDS <= {node.AutomationId for node in controls
                                              if node.ControlTypeName == "ButtonControl"}:
                    return None
                return _single([node for node in controls if node.ControlTypeName == "ButtonControl"
                                and _label(node) == "trade" and node.IsEnabled and self.reader._visible(node)])
        return None

    def _ticket_header_close(self, nodes):
        header = self._contract_heading(nodes)
        for _ in range(4):
            header = header.GetParentControl() if header is not None else None
            if header is None or _label(header) == "trading panel":
                return None
            controls = list(self.reader._walk(header, limit=45, depth=6))
            if any(_label(node) == "order ticket" for node in controls):
                return None
            matches = [node for node in controls if node.ControlTypeName == "ButtonControl"
                       and _label(node) in ("close", "close button")
                       and node.IsEnabled and self.reader._visible(node)]
            if matches:
                return _single(matches)
        return None

    def _owned_ticket(self):
        panel = self._open_panel()
        if panel is None:
            return None
        nodes = self._nodes(panel)
        ticket = self._ticket_in_panel(nodes)
        close = self._ticket_header_close(nodes) if ticket is not None else None
        if close is not None and (ticket_id := _runtime_id(ticket)) and (close_id := _runtime_id(close)):
            return ticket, (ticket_id, close_id), close
        return None

    def _close_owned_ticket(self, settled_ids):
        if self._read() is None:
            return "paper_scope_unverified"
        owned = self._wait_for(self._owned_ticket, timeout=_DOCK_WAIT)
        if owned is None or owned[1] != settled_ids:
            return "owned_ticket_unverified"
        if _invoke(owned[2]) is False:
            return "native_close_unconfirmed"
        closed = self._wait_for(lambda: self._dock_is_closed() or None, timeout=_DOCK_WAIT)
        if not closed or self._read() is None:
            return "closed_dock_unverified"
        return None

    def _wait_for(self, probe, *, timeout=_UI_WAIT):
        deadline = self.clock() + timeout
        while True:
            try:
                value = probe()
                if value is not None:
                    return value
            except Exception as exc:
                if type(exc).__name__ != "COMError":
                    raise
            if self.clock() >= deadline:
                return None
            self.sleep(.035)

    def _entry_tab(self, nodes):
        return _single([node for node in nodes if node.ControlTypeName == "TabItemControl"
                        and node.AutomationId == self.order_type.capitalize() and _label(node) == self.order_type])

    @staticmethod
    def _side_button(nodes, side):
        return _single([node for node in nodes if node.ControlTypeName == "ButtonControl" and node.IsEnabled
                        and (match := _QUOTE.fullmatch(_label(node))) is not None and match[1] == side
                        and _price(match[2]) is not None])

    def _basic_fields(self, nodes):
        entry_type = _tab(self._entry_tab(nodes))
        if entry_type is None or not entry_type.IsSelected:
            return None
        units = _single([(index, node) for index, node in enumerate(nodes) if node.ControlTypeName in _EDIT
                         and node.AutomationId == "quantity-field" and _label(node) == "units"])
        price_label = _single([index for index, node in enumerate(nodes)
                               if node.ControlTypeName == "TextControl" and _label(node) in self.price_field_labels])
        if units is None or price_label is None or not price_label < units[0]:
            return None
        price = _single([node for node in nodes[price_label + 1:units[0]] if node.ControlTypeName in _EDIT])
        return (price, units[1]) if price is not None else None

    @staticmethod
    def _exit_controls(nodes):
        labels = []
        for prefix in ("take profit", "stop loss"):
            label = _single([(index, node, mode) for index, node in enumerate(nodes) for mode in _EXIT_MODES
                             if node.ControlTypeName == "ButtonControl" and _label(node) == f"{prefix} {mode}"])
            if label is None:
                return None
            labels.append(label)
        (target_index, target_control, target_mode), (stop_index, stop_control, stop_mode) = labels
        section = _single([index for index, node in enumerate(nodes)
                           if node.ControlTypeName == "ButtonControl" and _label(node) == "exits"])
        if section is None or not section < target_index < stop_index:
            return None
        # Chrome exposes the unlabeled switches in DOM order immediately
        # before their labels. Refuse the UI if it exposes any extra switch.
        target_switch = _single([node for node in nodes[section + 1:target_index]
                                 if node.ControlTypeName in ("ButtonControl", "CheckBoxControl")
                                 and node.GetTogglePattern() is not None])
        stop_switch_location = _single([(index, node) for index, node in enumerate(nodes[target_index + 1:stop_index],
                                      target_index + 1) if node.ControlTypeName in ("ButtonControl", "CheckBoxControl")
                                        and node.GetTogglePattern() is not None])
        if target_switch is None or stop_switch_location is None:
            return None
        stop_switch_index, stop_switch = stop_switch_location
        target = _single([node for node in nodes[target_index + 1:stop_switch_index]
                          if node.ControlTypeName in _EDIT])
        # Expanded Time in force settings are a different section, with
        # their own date editor following the bracket fields.
        stop_tail = nodes[stop_index + 1:]
        for index, node in enumerate(stop_tail):
            if node.ControlTypeName == "ButtonControl" and _label(node) == "extra settings":
                stop_tail = stop_tail[:index]
                break
        stop = _single([node for node in stop_tail if node.ControlTypeName in _EDIT])
        if target is None or stop is None:
            return None
        return _Exit(target_switch, target_mode, target, target_control), _Exit(stop_switch, stop_mode, stop, stop_control)

    @staticmethod
    def _exit_value(mode, absolute, ticks):
        if mode == "price":
            return absolute
        return ticks if mode == "ticks" else None

    def _prepare_exit(self, exit_, index):
        return exit_

    def _entry_pending(self, nodes, side, entry_price):
        return True

    def _ready(self, nodes, side, entry_price, plan, bracket_ticks):
        fields = self._basic_fields(nodes)
        exits = self._exit_controls(nodes)
        if fields is None or exits is None:
            return None
        price, quantity = fields
        if _read_value(price) != entry_price or _read_value(quantity) != 1:
            return None
        for exit_, ticks, absolute in zip(exits, bracket_ticks, (plan.take_profit, plan.stop_loss)):
            desired = self._exit_value(exit_.mode, absolute, ticks)
            if desired is None or not exit_.enabled() or _read_value(exit_.field) != desired:
                return None
        return _single([node for node in nodes if node.ControlTypeName == "ButtonControl"
                        and node.IsEnabled and self.reader._visible(node)
                        and (match := _SUBMIT.fullmatch(_label(node))) is not None and match[1] == side
                        and match[2] in self._contract_names() and _price(match[3]) == entry_price
                        and match[4] == self.order_type])

    def _enabled_exits(self, index, mode):
        exits = self._exit_controls(self._ticket_nodes())
        if exits is not None and exits[index].mode == mode and exits[index].enabled():
            return exits
        return None

    @staticmethod
    def _literal_value(field):
        pattern = field.GetValuePattern()
        value = pattern.Value if pattern is not None else None
        return value.strip() if isinstance(value, str) else None

    def _duration_field(self, nodes):
        # The lower controls can be clipped and still expose real value actions.
        section = _single([index for index, node in enumerate(nodes) if node.ControlTypeName == "ButtonControl"
                           and _label(node) == "extra settings" and self.reader._has_layout(node)])
        if section is None:
            return None
        choices = [(index, node) for index, node in enumerate(nodes[section + 1:], section + 1)
                   if node.ControlTypeName == "ComboBoxControl" and node.AutomationId == "duration-select-input"
                   and _label(node) == "time in force" and self.reader._has_layout(node)]
        return _single(choices)

    def _gtd_fields(self, nodes):
        """Read the expanded, preselected GTD controls on the bound ticket."""
        choice = self._duration_field(nodes)
        if choice is None or not self._gtd_selected(choice[1]):
            return None
        dates = [(index, node) for index, node in enumerate(nodes[choice[0] + 1:], choice[0] + 1)
                 if node.ControlTypeName == "EditControl" and _label(node) == "yyyy-mm-dd"
                 and not node.AutomationId and self.reader._has_layout(node)]
        date = _single(dates)
        if date is None:
            return None
        time_field = _single([node for node in nodes[date[0] + 1:] if node.ControlTypeName == "ComboBoxControl"
                              and not _label(node) and not node.AutomationId and self.reader._has_layout(node)])
        if time_field is None or not date[1].IsEnabled or not time_field.IsEnabled:
            return None
        return date[1], time_field

    def _gtd_selected(self, field):
        return self._literal_value(field) == "GTD"

    def _expand_duration(self, field):
        expansion = field.GetExpandCollapsePattern()
        if expansion is None:
            return False
        expansion.Expand()
        return True

    def _gtd_option(self, field):
        return _single([node for node in self._nodes(field)
                        if node.ControlTypeName in ("ListItemControl", "MenuItemControl")
                        and _label(node) in self.gtd_labels and node.IsEnabled and self.reader._visible(node)
                        and node.GetSelectionItemPattern() is not None])

    def _select_gtd(self):
        nodes = self._ticket_nodes()
        duration = self._duration_field(nodes)
        if duration is None:
            extras = _single([node for node in nodes if node.ControlTypeName == "ButtonControl"
                              and _label(node) == "extra settings" and node.IsEnabled
                              and self.reader._visible(node)])
            if extras is None or not self._flat() or _invoke(extras) is False:
                return False
            duration = self._wait_for(lambda: self._duration_field(self._ticket_nodes()))
        if duration is None:
            return False
        _, field = duration
        if not self._gtd_selected(field):
            if not self._flat() or not self._expand_duration(field):
                return False

            def gtd_option():
                choice = self._duration_field(self._ticket_nodes())
                return None if choice is None else self._gtd_option(choice[1])

            option = self._wait_for(gtd_option)
            if option is None or not self._flat():
                return False
            option.GetSelectionItemPattern().Select()
        return self._wait_for(lambda: self._gtd_fields(self._ticket_nodes())) is not None

    def _stage_gtd(self, values):
        for index, value in enumerate(values):
            fields = self._gtd_fields(self._ticket_nodes())
            if fields is None:
                return False
            field = fields[index]
            if self._literal_value(field) != value and not _write(field, value):
                return False
        return True

    def _gtd_matches(self, nodes, values):
        fields = self._gtd_fields(nodes)
        return fields is not None and tuple(self._literal_value(field) for field in fields) == values

    def submit(self, side, limit_price: Decimal, *, admission, before_dispatch, expires_at=None,
               on_ticket_event=None):
        """Read back the native bracket and optional GTD in the ticket's time zone.

        The saved GTD setting must be selected and its controls expanded. An
        expiry is expressed in the ticket time zone and read back before submission.
        The optional receipts are observational and never authorize a dispatch.
        """
        if side not in ("buy", "sell"):
            return "TICKET_INVALID_INTENT"
        plan = fill_relative_bracket(limit_price, side, TARGET_TICKS, STOP_TICKS)
        if plan is None:
            return "TICKET_INVALID_INTENT"
        return self._submit_order(side, limit_price, plan, (TARGET_TICKS, STOP_TICKS), admission=admission,
                                  before_dispatch=before_dispatch, expires_at=expires_at,
                                  on_ticket_event=on_ticket_event)

    def _submit_order(self, side, entry_price, plan, bracket_ticks, *, admission, before_dispatch,
                      expires_at, on_ticket_event):
        expiry_values = None
        if expires_at is not None:
            if (not isinstance(expires_at, datetime) or expires_at.utcoffset() is None
                    or expires_at.second or expires_at.microsecond):
                return "TICKET_NATIVE_GTD_INVALID_EXPIRATION"
            expiry_values = expires_at.date().isoformat(), expires_at.strftime("%H:%M")
        attempted = False
        owned_ids = None
        events = []

        def evidence(event, outcome, **details):
            if on_ticket_event is not None:
                events.append((event, {"outcome": outcome, "ticket_observed_at_monotonic": self.clock(), **details}))

        try:
            if not admission() or not self._flat():
                return "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED"
            # A price update can replace a UIA element while Chrome enumerates the chart.
            # A complete empty scan permits opening the dock. A failed scan does not.
            initial = self._wait_for(lambda: (self._ticket_nodes(),), timeout=_DOCK_WAIT)
            if initial is None:
                return "TICKET_INITIAL_DOCK_UNVERIFIED"
            nodes, = initial
            if not nodes and self.open_on_demand:
                opener = self._wait_for(self._trade_opener, timeout=_DOCK_WAIT)
                if opener is None:
                    return "TICKET_TRADE_OPENER_UNVERIFIED"
                if not admission() or not self._flat():
                    return "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED"
                if _invoke(opener) is False:
                    evidence("native_ticket_open", "unverified", reason="native_open_unconfirmed")
                    return "TICKET_TRADE_OPEN_UNVERIFIED"
                opened = self._wait_for(self._owned_ticket, timeout=_DOCK_WAIT)
                if opened is None:
                    evidence("native_ticket_open", "unverified", reason="owned_ticket_unverified")
                    return "TICKET_TRADE_OPEN_UNVERIFIED"
                ticket, owned_ids, _ = opened
                evidence("native_ticket_open", "verified", contract=self.contract, opened_by_bot=True)
                if not self._flat():
                    return "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED"
                nodes = self._nodes(ticket)
            if not self._entry_pending(nodes, side, entry_price):
                return "TICKET_STOP_TRIGGER_CROSSED_OR_QUOTE_UNVERIFIED"
            side_button = self._side_button(nodes, side)
            if side_button is None or _invoke(side_button) is False:
                return "TICKET_SIDE_UNAVAILABLE"
            entry_type = _tab(self._entry_tab(self._ticket_nodes()))
            if entry_type is None:
                return f"TICKET_{self.order_type.upper()}_TAB_UNAVAILABLE"
            if not entry_type.IsSelected:
                entry_type.Select()
            fields = self._wait_for(lambda: self._basic_fields(self._ticket_nodes()))
            if fields is None:
                return "TICKET_FIELDS_UNVERIFIED"
            if not self._entry_pending(self._ticket_nodes(), side, entry_price):
                return "TICKET_STOP_TRIGGER_CROSSED_OR_QUOTE_UNVERIFIED"
            price, quantity = fields
            if (_read_value(price) != entry_price and not _write(price, format(entry_price, ".2f"))
                    or _read_value(quantity) != 1 and not _write(quantity, "1")):
                return "TICKET_PRICE_OR_QUANTITY_NOT_WRITABLE"
            exits = self._wait_for(lambda: self._exit_controls(self._ticket_nodes()))
            if exits is None:
                return "TICKET_BRACKET_CONTROLS_UNVERIFIED"
            for index, (ticks, absolute) in enumerate(zip(bracket_ticks, (plan.take_profit, plan.stop_loss))):
                exit_ = self._prepare_exit(exits[index], index)
                if exit_ is None or not exit_.switch.IsEnabled:
                    return "TICKET_BRACKET_UNIT_OR_SWITCH_UNVERIFIED"
                desired = self._exit_value(exit_.mode, absolute, ticks)
                if desired is None:
                    return "TICKET_BRACKET_UNIT_OR_SWITCH_UNVERIFIED"
                if not exit_.enabled():
                    exit_.switch.GetTogglePattern().Toggle(waitTime=.05)
                exits = self._wait_for(lambda: self._enabled_exits(index, exit_.mode))
                if exits is None:
                    return "TICKET_BRACKET_SWITCH_READBACK_MISMATCH"
                field = exits[index].field
                value = str(desired) if exit_.mode == "ticks" else format(desired, ".2f")
                if _read_value(field) != desired and not _write(field, value):
                    return "TICKET_BRACKET_FIELD_NOT_WRITABLE"
            if expiry_values is not None and not self._stage_gtd(expiry_values):
                return "TICKET_NATIVE_GTD_DRAFT_UNVERIFIED"
            if not self._flat() or not admission():
                return "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED"

            trigger_refusal = object()

            def verified_submit_button():
                nodes = self._ticket_nodes()
                if not self._entry_pending(nodes, side, entry_price):
                    return trigger_refusal
                if expiry_values is not None and not self._gtd_matches(nodes, expiry_values):
                    return None
                return self._ready(nodes, side, entry_price, plan, bracket_ticks)

            button = self._wait_for(verified_submit_button)
            if button is trigger_refusal:
                return "TICKET_STOP_TRIGGER_CROSSED_OR_QUOTE_UNVERIFIED"
            if button is None:
                if expiry_values is not None and not self._gtd_matches(self._ticket_nodes(), expiry_values):
                    return "TICKET_NATIVE_GTD_FINAL_READBACK_MISMATCH"
                return "TICKET_FINAL_READBACK_MISMATCH"
            evidence("native_ticket_staged", "verified", order_type=self.order_type, side=side,
                     contract=self.contract, quantity=1,
                     time_in_force="GTD" if expires_at is not None else None,
                     expires_at_local=expires_at.isoformat() if expires_at is not None else None,
                     **self._staged_prices(entry_price, plan, bracket_ticks))
            before_dispatch()
            if self.recheck_after_commit:
                if not self._flat() or not admission():
                    return PostCommitRefusal.SCOPE_CHANGED
                button = verified_submit_button()
                if button is None or button is trigger_refusal:
                    return PostCommitRefusal.DRAFT_CHANGED
            attempted = True
            result = DISPATCH_UNCERTAIN if _invoke(button) is False else SUBMITTED
            evidence("native_ticket_dispatch", "invoked" if result == SUBMITTED else "uncertain")
            return result
        except Exception as exc:
            if attempted:
                evidence("native_ticket_dispatch", "uncertain", reason=type(exc).__name__)
            return DISPATCH_UNCERTAIN if attempted else f"TICKET_PRE_DISPATCH_{type(exc).__name__.upper()}"
        finally:
            if owned_ids is not None:
                try:
                    reason = self._close_owned_ticket(owned_ids)
                except Exception as exc:
                    reason = type(exc).__name__
                evidence("native_ticket_close", "unverified" if reason else "verified", reason=reason)
            for event, details in events:
                try:
                    on_ticket_event(event, **details)
                except Exception:
                    # Durable dispatch admission is handled separately. A receipt
                    # write failure cannot prevent reconciliation of an order.
                    continue

    def _staged_prices(self, entry_price, plan, bracket_ticks):
        return {"limit_price": str(entry_price), "staged_target_ticks": bracket_ticks[0],
                "staged_stop_ticks": bracket_ticks[1]}

    def _cancel_button(self, parent):
        tables = [node for node in self.reader._walk(self.reader.manager, limit=350, depth=18, skip_tables=True)
                  if node.ControlTypeName in ("TableControl", "DataGridControl") and self.reader._has_layout(node)]
        table = _single(tables)
        if table is None:
            return None
        header = _single([node for node in table.GetTablePattern().GetColumnHeaders()
                          if (_label(node) == "order id" and node.AutomationId in ("", "id"))
                          or (node.AutomationId == "id" and _label(node) in ("", "order id"))])
        if header is None:
            return None
        grid = table.GetGridPattern()
        if grid is None or not 1 <= grid.RowCount <= 20:
            return None
        column = header.GetGridItemPattern().Column
        if not 0 <= column < grid.ColumnCount:
            return None
        cells = [grid.GetItem(index, column) for index in range(grid.RowCount)]
        cell = _single([node for node in cells if node.Name.strip() == parent.order_id
                        and self.reader._has_layout(node)])
        if cell is None:
            return None
        row = cell.GetParentControl()
        for _ in range(3):
            if row is None or row.ControlTypeName in ("TableControl", "DataGridControl"):
                return None
            if row.ControlTypeName == "DataItemControl":
                break
            row = row.GetParentControl()
        else:
            return None
        # The account panel may clip a real Working grid row. Its rendered
        # row-local action remains invokable through UIA, without coordinates.
        return _single([node for node in self._nodes(row) if node.ControlTypeName == "ButtonControl"
                        and _label(node) in self.cancel_labels and node.IsEnabled and self.reader._has_layout(node)
                        and (self.reader._visible(node) or node.GetInvokePattern() is not None)])

    def _valid_parent(self, parent):
        return (isinstance(parent, WorkingOrderEvidence) and isinstance(parent.order_id, str)
                and _NATIVE_ID.fullmatch(parent.order_id) and parent.contract == self.contract
                and parent.side in ("buy", "sell") and parent.order_type == "limit"
                and parent.quantity == 1 and parent.status == "working" and parent.stop_price is None
                and fill_relative_bracket(parent.limit_price, parent.side, TARGET_TICKS, STOP_TICKS) is not None)

    def cancel(self, parent: WorkingOrderEvidence, *, before_cancel):
        """Invoke Cancel only for the exact live parent in the native Working grid."""
        if not self._valid_parent(parent):
            return "CANCEL_INVALID_PARENT"
        attempted = selected = False
        try:
            before = self._read()
            # Paper counts the two inactive bracket children in the Orders
            # badge. An owned working parent may still need cancellation if
            # one or both children were rejected, so prove it in Working below.
            if before is None or before.position != "flat" or before.working_orders not in (1, 2, 3):
                return "CANCEL_SCOPE_OR_PARENT_UNVERIFIED"
            selected = self.reader._select_account_tab("orders")
            if not selected or not self.reader._select_account_tab("orderstatus-working"):
                return "CANCEL_WORKING_FILTER_UNVERIFIED"
            fresh = self._read(details=True)
            if (fresh is None or fresh.working_orders not in (1, 2, 3)
                    or fresh.working_order_evidence != (parent,)):
                return "CANCEL_EXACT_PARENT_UNVERIFIED"
            button = self._cancel_button(parent)
            if button is None:
                return "CANCEL_EXACT_ROW_ACTION_UNVERIFIED"
            check = self._read(details=True)
            if (check is None or check.working_orders != fresh.working_orders
                    or check.working_order_evidence != (parent,)):
                return "CANCEL_EXACT_PARENT_UNVERIFIED"
            button = self._cancel_button(parent)
            if button is None:
                return "CANCEL_EXACT_ROW_ACTION_UNVERIFIED"
            before_cancel()
            if self.recheck_cancel_after_commit:
                final = self._read(details=True)
                if (final is None or final.position != "flat" or final.working_orders != fresh.working_orders
                        or final.working_order_evidence != (parent,)):
                    return "CANCEL_EXACT_PARENT_UNVERIFIED"
                button = self._cancel_button(parent)
                if button is None:
                    return "CANCEL_EXACT_ROW_ACTION_UNVERIFIED"
            attempted = True
            return CANCEL_UNCERTAIN if _invoke(button) is False else CANCEL_SUBMITTED
        except Exception as exc:
            return CANCEL_UNCERTAIN if attempted else f"CANCEL_PRE_DISPATCH_{type(exc).__name__.upper()}"
        finally:
            if selected:
                try:
                    if self._read() is not None:
                        self.reader._select_account_tab("positions")
                except Exception:
                    pass
