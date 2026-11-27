"""Stage a native Market ticket with both exit legs on the selected Tradovate account."""

import re
import time
from dataclasses import replace

from combined_paper_focus import _focus_area, _parent_chain, _selected_interval
from paper_bracket_editor import _invoke, _label, _read_value, _single
from paper_chart_setup import _chart, _images
from position_guard import (
    EntryDispatchBlocked, WindowsAccountReader, selected_tradovate_market_scope, tradovate_execution_alias,
)
from q24l_paper_ticket import _tab, _write
from q24l_tradovate import TradovateLimitTicket


_EXIT_TICKS = (40, 30)
_EXIT_LABELS = ("take profit", "stop loss")
_MODE_LABELS = {"ticks", "price", "usd", "percent", "%"}


class TradovateMarketTicket(TradovateLimitTicket):
    """Use the common native dock mechanics, with independent Market and attached-leg proof."""

    def __init__(self, reader, account, contract, *, clock=time.monotonic, sleep=time.sleep):
        super().__init__(reader, account, contract, open_on_demand=True, clock=clock, sleep=sleep)
        self.window_id = None

    def _scope(self, view):
        if not super()._scope(view):
            return False
        window_id = getattr(self.reader.window, "NativeWindowHandle", None)
        if not isinstance(window_id, int) or window_id <= 0:
            return False
        if self.window_id is None:
            self.window_id = window_id
        return window_id == self.window_id

    @staticmethod
    def _market_tab(nodes):
        return _single([node for node in nodes if node.ControlTypeName == "TabItemControl"
                        and node.AutomationId in ("", "Market") and _label(node) == "market"])

    def _quantity(self, nodes):
        market = _tab(self._market_tab(nodes))
        if market is None or not market.IsSelected:
            return None
        return _single([node for node in nodes if node.ControlTypeName in ("EditControl", "SpinnerControl")
                        and node.AutomationId == "quantity-field" and _label(node) in ("units", "qty", "quantity")])

    def _routed_contract(self):
        # The ticket can display a short-year alias. Only a fresh explicit
        # full-year symbol on the bound execution pane qualifies that alias.
        if self.reader.document is None:
            return None
        chart = _chart(self.reader, self.reader.binding.get("chart_name"))
        if chart is None:
            return None
        images = [name for _, name in _images(self.reader, chart)]
        return self.contract if images == [f"Chart for CME_MINI:{self.contract}, 1 second"] else None

    def _ready(self, side, nodes):
        quantity = self._quantity(nodes)
        if quantity is None or _read_value(quantity) != 1:
            return None
        exits = self._exit_controls(nodes)
        if exits is None or any(exit_.mode != "ticks" or not exit_.enabled() or _read_value(exit_.field) != ticks
                                for exit_, ticks in zip(exits, _EXIT_TICKS)):
            return None
        aliases = (self.contract, tradovate_execution_alias(self.contract))
        symbols = "|".join(re.escape(alias.casefold()) for alias in aliases if alias is not None)
        summary = re.compile(rf"{side} 1 (?:cme_mini:)?(?:{symbols}) market")
        return _single([node for node in nodes if node.ControlTypeName == "ButtonControl" and node.IsEnabled
                        and self.reader._visible(node) and summary.fullmatch(_label(node))
                        and node.GetInvokePattern() is not None])

    def _intervals(self, opener):
        toolbar = next((node for node in _parent_chain(opener, 4)
                        if node.ControlTypeName == "ToolBarControl" and self.reader._visible(node)), None)
        if toolbar is None:
            return None
        intervals = [node for node in self.reader._walk(toolbar, limit=240, depth=8)
                     if node.ControlTypeName == "RadioButtonControl" and self.reader._visible(node)
                     and node.Name in ("1 minute", "1 second")]
        if len(intervals) == 2 and {node.Name for node in intervals} == {"1 minute", "1 second"}:
            return intervals
        return None

    def _focus_interval(self, opener, expected, desired):
        intervals = self._intervals(opener)
        if not intervals or _selected_interval(intervals) != expected or self._read() is None:
            return False
        reader = self.reader
        area = _focus_area(reader)
        if area in ("account", "document_child"):
            if not reader.document.SetFocus():
                return False
            if not self._wait_for(lambda: _focus_area(reader) == "document" or None, timeout=.35):
                return False
        elif area != "document":
            return False
        if (self._read() is None or _selected_interval(intervals) != expected or _focus_area(reader) != "document"
                or reader.auto.GetForegroundWindow() != reader.window.NativeWindowHandle):
            return False
        # The adjacent bound panes are Chart #1 (minute) and Chart #4
        # (second). Verify the new active interval before opening a ticket.
        reader.auto.SendKeys("{Tab}" if desired == "1 second" else "{Shift}{Tab}", waitTime=0)
        return bool(self._wait_for(lambda: _selected_interval(intervals) == desired or None, timeout=.6))

    def _ticks_option(self):
        nodes = self._chart_nodes()
        options = [node for node in nodes if node.ControlTypeName in ("MenuItemControl", "ListItemControl", "ButtonControl")
                   and _label(node) == "ticks" and node.IsEnabled and self.reader._visible(node)]
        option = _single(options)
        if option is None:
            return None
        container = option.GetParentControl()
        for _ in range(4):
            if container is None:
                return None
            if container.ControlTypeName in ("MenuControl", "ListControl", "GroupControl"):
                menu_options = {_label(node) for node in self.reader._walk(container, limit=40, depth=4)
                                if node.ControlTypeName in ("MenuItemControl", "ListItemControl", "ButtonControl")
                                and self.reader._visible(node)}
                if {"ticks", "price"} <= menu_options <= _MODE_LABELS:
                    return option
            container = container.GetParentControl()
        return None

    def _stage_exits(self):
        exits = self._wait_for(lambda: self._exit_controls(self._ticket_nodes()))
        if exits is None:
            return False
        for index, ticks in enumerate(_EXIT_TICKS):
            exit_ = exits[index]
            if not exit_.enabled():
                exit_.switch.GetTogglePattern().Toggle(waitTime=.05)
                exits = self._wait_for(lambda: self._enabled_exits(index, exit_.mode))
                if exits is None:
                    return False
                exit_ = exits[index]
            if exit_.mode != "ticks":
                mode_button = _single([node for node in self._ticket_nodes() if node.ControlTypeName == "ButtonControl"
                                       and node.IsEnabled and self.reader._visible(node)
                                       and _label(node) == f"{_EXIT_LABELS[index]} {exit_.mode}"])
                if mode_button is None or _invoke(mode_button) is False:
                    return False
                option = self._wait_for(self._ticks_option)
                if option is None or _invoke(option) is False:
                    return False
            exits = self._wait_for(lambda: self._enabled_exits(index, "ticks"))
            if exits is None or _read_value(exits[index].field) != ticks and not _write(exits[index].field, str(ticks)):
                return False
        return True

    def submit_market(self, side, guard):
        """Return False for an untouched parent or True once native dispatch is attempted."""
        def refuse(detail):
            guard.reason = f"BLOCKED: Tradovate market ticket {detail}"
            return False

        owned_ids = None
        switched_interval = False
        committed = False
        try:
            if side not in ("buy", "sell") or not self._flat() or self._routed_contract() != self.contract:
                return refuse("account, Positions/Orders or dated chart is unverified")
            opener = self._wait_for(self._trade_opener)
            intervals = self._intervals(opener) if opener is not None else None
            current_interval = _selected_interval(intervals) if intervals else None
            if current_interval == "1 minute":
                switched_interval = self._focus_interval(opener, "1 minute", "1 second")
                if switched_interval:
                    opener = self._trade_opener()
            if (opener is None or not (current_interval == "1 second" or switched_interval)
                    or not self._flat() or _invoke(opener) is False):
                return refuse("native Trade button is unavailable or an order editor is already open")
            owned = self._wait_for(self._owned_ticket)
            if owned is None:
                return refuse("native ticket or exact contract is unverified")
            ticket, owned_ids, _ = owned
            side_button = self._side_button(self._nodes(ticket), side)
            if side_button is None or not self._flat() or _invoke(side_button) is False:
                return refuse("side is unverified")
            market = _tab(self._market_tab(self._ticket_nodes()))
            if market is None:
                return refuse("Market tab is unavailable")
            if not market.IsSelected:
                market.Select()
            quantity = self._wait_for(lambda: self._quantity(self._ticket_nodes()))
            if quantity is None or _read_value(quantity) != 1 and not _write(quantity, "1"):
                return refuse("quantity is unverified")
            if not self._stage_exits():
                return refuse("attached 40-tick target and 30-tick stop could not be staged")
            if self._routed_contract() != self.contract:
                return refuse("dated execution chart changed")
            signal_data = self.reader._signal_data() if self.reader.cfg.get("signal_sources") else {}
            view = self._read()
            if view is None:
                return refuse("selected account changed")
            current_dock = self._owned_ticket()
            if current_dock is None or current_dock[1] != owned_ids:
                return refuse("order ticket ownership changed")
            final = self._ready(side, self._nodes(current_dock[0]))
            if final is None:
                return refuse("could not confirm Market, quantity and both attached exits")
            pattern = final.GetInvokePattern()
            if pattern is None:
                return refuse("native order submit action vanished")
            guard.mark_market_ticket_dispatch(replace(view, execution_contract=self.contract, **signal_data))
            committed = True
            if pattern.Invoke(waitTime=0) is False:
                guard.reason = "Tradovate market dispatch requires reconciliation (native receipt unavailable)"
            return True
        except EntryDispatchBlocked:
            raise
        except Exception as error:
            if committed:
                guard.reason = f"Tradovate market dispatch requires reconciliation ({type(error).__name__})"
                return True
            return refuse(f"native evidence unavailable ({type(error).__name__})")
        finally:
            try:
                if owned_ids is not None:
                    self._close_owned_ticket(owned_ids)
                if switched_interval and (opener := self._trade_opener()) is not None:
                    self._focus_interval(opener, "1 second", "1 minute")
            except Exception:
                pass  # Never retry a possibly dispatched order or close an unowned dock.


def submit_tradovate_market(cfg, side, guard):
    """Trade only through the native, broker-scoped Market ticket."""
    if not selected_tradovate_market_scope(cfg):
        guard.reason = "BLOCKED: Tradovate market ticket account and exact dated chart are unverified"
        return False
    scope = cfg["position_guard"]
    if cfg.get("fill_bracket_ticks") != {"take_profit": 40, "stop_loss": 30}:
        guard.reason = "BLOCKED: Tradovate market ticket expects the configured 40/30 protection"
        return False
    reader = WindowsAccountReader(cfg)
    try:
        ticket = TradovateMarketTicket(reader, scope["account"], scope["expected_execution_contract"],
                                       clock=time.monotonic, sleep=time.sleep)
        return ticket.submit_market(side, guard)
    finally:
        reader.close()
