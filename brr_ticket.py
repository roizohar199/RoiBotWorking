"""Native stop-entry tickets for the BRR structural order plan."""

from decimal import Decimal

from paper_bracket_editor import _invoke, _label, _single
from post_entry_verification import FillRelativeBracket, WorkingOrderEvidence, _price, _tick_aligned
from q24l_paper_snapshot import ORDER_ID, TICK
from q24l_paper_ticket import PaperLimitTicket, _QUOTE
from q24l_tradovate import TradovateLimitTicket


class _StopEntry:
    order_type = "stop"
    price_field_labels = frozenset({"price", "stop price"})
    recheck_after_commit = True
    recheck_cancel_after_commit = True

    def submit(self, side, trigger_price: Decimal, *, stop_loss: Decimal, take_profit: Decimal,
               admission, before_dispatch, expires_at, on_ticket_event=None):
        prices = (stop_loss, trigger_price, take_profit)
        if (side not in ("buy", "sell") or not all(_tick_aligned(value, TICK) for value in prices)
                or not (stop_loss < trigger_price < take_profit if side == "buy"
                        else take_profit < trigger_price < stop_loss)):
            return "TICKET_INVALID_INTENT"
        if expires_at is None:
            return "TICKET_NATIVE_GTD_INVALID_EXPIRATION"
        plan = FillRelativeBracket(take_profit=take_profit, stop_loss=stop_loss)
        return self._submit_order(side, trigger_price, plan, (None, None), admission=admission,
                                  before_dispatch=before_dispatch, expires_at=expires_at,
                                  on_ticket_event=on_ticket_event)

    def _staged_prices(self, entry_price, plan, bracket_ticks):
        return {"trigger_price": str(entry_price), "staged_take_profit": str(plan.take_profit),
                "staged_stop_loss": str(plan.stop_loss)}

    def _prepare_exit(self, exit_, index):
        if exit_.mode == "price":
            return exit_
        control = exit_.mode_control
        # Native Price mode retains the requested structural price across
        # slippage. A ticks-from-fill bracket does not.
        if not control.IsEnabled or not self.reader._visible(control) or not self._flat():
            return None
        if self._price_mode_option(control) is not None or _invoke(control) is False:
            return None

        def opened_price_mode():
            # TradingView rebuilds the mode button when it opens the popup.
            # Use the current button to anchor the popup to this exit.
            exits = self._exit_controls(self._ticket_nodes())
            if exits is not None and exits[index].mode == exit_.mode:
                return self._price_mode_option(exits[index].mode_control)
            return None

        choice = self._wait_for(opened_price_mode)
        if choice is None or not self._flat() or _invoke(choice) is False:
            return None

        def price_exit():
            exits = self._exit_controls(self._ticket_nodes())
            return exits[index] if exits is not None and exits[index].mode == "price" else None

        return self._wait_for(price_exit)

    def _price_mode_option(self, control):
        required = {
            "price", "ticks", "% price",
            "exit price is equal to the number of ticks from the main order price",
            "exit price is calculated as a percentage of the main order price",
        }
        roles = ("GroupControl", "CustomControl", "ListItemControl", "MenuItemControl")
        candidate = self._popup_option(control, {"price"}, required, roles)
        if candidate is None:
            return None
        get_invoke = getattr(candidate, "GetInvokePattern", None)
        if ((get_invoke is not None and get_invoke() is not None)
                or candidate.GetLegacyIAccessiblePattern() is not None):
            return candidate
        return None

    def _expand_duration(self, field):
        if super()._expand_duration(field):
            return True
        return field.IsEnabled and self.reader._visible(field) and _invoke(field) is not False

    def _gtd_option(self, field):
        nested = super()._gtd_option(field)
        if nested is not None:
            return nested
        roles = ("ListItemControl", "MenuItemControl")
        option = self._popup_option(field, self.gtd_labels, {"day", "week", "month"}, roles)
        return option if option is not None and option.GetSelectionItemPattern() is not None else None

    def _popup_option(self, control, option_labels, required, roles):
        # TradingView can render the picker under its page overlay rather than
        # under the ticket node. Match the complete recognizable menu near its
        # verified source control. A stray Price or GTD label is insufficient.
        matches = []
        for node in self._chart_nodes():
            if (node.ControlTypeName not in roles or _label(node) not in option_labels
                    or not node.IsEnabled or not self.reader._visible(node)):
                continue
            ancestor = node.GetParentControl()
            for _ in range(3):
                if ancestor is None:
                    break
                labels = {_label(peer) for peer in self.reader._walk(ancestor, limit=45, depth=5)
                          if self.reader._visible(peer)}
                if required <= labels and self._mode_popup_near(control, ancestor):
                    matches.append(node)
                    break
                ancestor = ancestor.GetParentControl()
        return _single(matches)

    @staticmethod
    def _mode_popup_near(control, popup):
        button, menu = control.BoundingRectangle, popup.BoundingRectangle
        if not (0 < menu.right - menu.left <= 450 and 0 < menu.bottom - menu.top <= 420):
            return False
        return (button.left < button.right and button.top < button.bottom
                and menu.right >= button.left and menu.left <= button.right
                and menu.top - 18 <= button.bottom and button.top <= menu.bottom + 18)

    def _entry_pending(self, nodes, side, entry_price):
        quotes = {}
        for direction in ("buy", "sell"):
            button = self._side_button(nodes, direction)
            if button is None or not self.reader._visible(button):
                return False
            match = _QUOTE.fullmatch(_label(button))
            quote = _price(match[2]) if match is not None and match[1] == direction else None
            if not _tick_aligned(quote, TICK):
                return False
            quotes[direction] = quote
        ask, bid = quotes["buy"], quotes["sell"]
        return bid <= ask and (entry_price > ask if side == "buy" else entry_price < bid)

    def _valid_parent(self, parent):
        return (isinstance(parent, WorkingOrderEvidence) and isinstance(parent.order_id, str)
                and ORDER_ID.fullmatch(parent.order_id) and isinstance(parent.contract, str)
                and parent.contract.casefold() in self._contract_names() and parent.side in ("buy", "sell")
                and parent.order_type == "stop" and parent.status == "working" and parent.quantity == 1
                and parent.limit_price is None and _tick_aligned(parent.stop_price, TICK))


class PaperStopTicket(_StopEntry, PaperLimitTicket):
    """Stage and verify an exact stop and both absolute exits in TradingView Paper."""

    def _stage_gtd(self, values):
        return self._select_gtd() and super()._stage_gtd(values)


class TradovateStopTicket(_StopEntry, TradovateLimitTicket):
    """Require the same verified stop draft on the selected Tradovate account."""
