"""Native market tickets for the three opt-in structural-bracket strategies."""

from dataclasses import dataclass
from decimal import Decimal
import re
import time

from brr_ticket import _StopEntry
from combined_paper_focus import _selected_interval
from paper_bracket_editor import _invoke, _label, _read_value, _single, amend_paper_bracket
from position_guard import (
    EntryDispatchBlocked, WindowsAccountReader, account_allowed, selected_tradovate_market_scope,
    tradovate_execution_alias, valid_quote_preset_binding,
)
from post_entry_verification import FillRelativeBracket, _price, _tick_aligned, verify_post_entry
from q24l_paper_snapshot import CONTRACT, TICK
from q24l_paper_ticket import PAPER, PaperLimitTicket, _QUOTE, _tab, _write
from tradovate_bracket_editor import edit_tradovate_working_order
from tradovate_market_ticket import TradovateMarketTicket
from video_strategy_signal import EVENT_AGE, REWARD


TRADOVATE = "Tradovate"
_PROTECTION_WINDOW = 20.0
_QUOTE_MAX_AGE = .75


@dataclass(frozen=True)
class VideoMarketPlan:
    strategy: str
    ticker: str
    side: str
    close: int
    stop_ticks: int
    reward: int

    @property
    def stop(self):
        return self.stop_ticks * TICK

    def valid(self, contract):
        return (isinstance(contract, str) and CONTRACT.fullmatch(contract) is not None
                and self.ticker == f"CME_MINI:{contract}" and self.side in {"buy", "sell"}
                and type(self.close) is int and self.close > 0 and self.close % 60 == 0
                and type(self.stop_ticks) is int and self.stop_ticks > 0
                and type(self.reward) is int and REWARD.get(self.strategy) == self.reward)

    def fresh(self, now):
        return 0 <= now - self.close <= EVENT_AGE

    def bracket_at(self, fill):
        if not _tick_aligned(fill, TICK) or not _tick_aligned(self.stop, TICK):
            return None
        delta = fill - self.stop
        if not (delta > 0 if self.side == "buy" else self.side == "sell" and delta < 0):
            return None
        target = fill + delta * self.reward
        return FillRelativeBracket(target, self.stop) if _tick_aligned(target, TICK) else None

    def quote_in_bracket(self, bracket, quote):
        if bracket is None or not quote or len(quote) != 2:
            return False
        bid, ask = quote
        if not _tick_aligned(bid, TICK) or not _tick_aligned(ask, TICK) or bid > ask:
            return False
        return (bracket.stop_loss < bid <= ask < bracket.take_profit if self.side == "buy"
                else bracket.take_profit < bid <= ask < bracket.stop_loss)


@dataclass(frozen=True)
class VideoMarketDispatch:
    initial_target: Decimal


@dataclass(frozen=True)
class VideoTargetAdjustment(FillRelativeBracket):
    intent: VideoMarketPlan
    fill: Decimal
    initial_target: Decimal
    target_id: str
    stop_id: str


def video_entry_scope(cfg):
    binding = cfg.get("position_guard", {})
    account = binding.get("account")
    if (not isinstance(account, str) or not account or binding.get("chart_name") != "Chart #4"
            or cfg.get("use_ticket")):
        return False
    if binding.get("broker") == TRADOVATE:
        return selected_tradovate_market_scope(cfg)
    return (binding.get("broker") == PAPER and binding.get("paper_only") is True
            and valid_quote_preset_binding(binding) and account_allowed(account, PAPER, cfg))


class _StructuralMarketTicket(_StopEntry):
    """Use the exact native Market controls and an attached absolute stop."""

    _market_tab = staticmethod(TradovateMarketTicket._market_tab)
    _quantity = TradovateMarketTicket._quantity
    _intervals = TradovateMarketTicket._intervals
    _focus_interval = TradovateMarketTicket._focus_interval
    _routed_contract = TradovateMarketTicket._routed_contract

    def _quote(self, nodes):
        values = []
        for side in ("sell", "buy"):
            button = self._side_button(nodes, side)
            if button is None or not self.reader._visible(button):
                return None
            match = _QUOTE.fullmatch(_label(button))
            price = _price(match[2]) if match and match[1] == side else None
            if not _tick_aligned(price, TICK):
                return None
            values.append(price)
        return tuple(values) if values[0] <= values[1] else None

    def _stage_absolute_exits(self, bracket):
        for index, (label, price) in enumerate((("TP", bracket.take_profit), ("SL", bracket.stop_loss))):
            exits = self._wait_for(lambda: self._exit_controls(self._ticket_nodes()))
            if exits is None or not self._flat():
                return f"{label} controls or flat account could not be verified"
            exit_ = self._prepare_exit(exits[index], index)
            if exit_ is None or not exit_.switch.IsEnabled:
                return f"{label} Price mode or toggle could not be verified"
            if not exit_.enabled():
                exit_.switch.GetTogglePattern().Toggle(waitTime=.05)
            exits = self._wait_for(lambda: self._enabled_exits(index, "price"))
            if exits is None:
                return f"{label} could not be enabled in Price mode"
            field = exits[index].field
            if _read_value(field) != price and not _write(field, format(price, ".2f")):
                return f"{label} price could not be written"
        return None

    def _structural_ready(self, nodes, plan, bracket):
        quantity = self._quantity(nodes)
        if quantity is None:
            return None, "final Market ticket quantity field is unavailable"
        units = _read_value(quantity)
        if units != 1:
            return None, f"final Market ticket quantity is {units}, expected 1"
        exits = self._exit_controls(nodes)
        if exits is None:
            return None, "final Market ticket TP/SL controls could not be identified"
        for exit_, label, price in zip(exits, ("TP", "SL"), (bracket.take_profit, bracket.stop_loss)):
            if exit_.mode != "price":
                return None, f"final Market ticket {label} is in {exit_.mode} mode, expected Price"
            if not exit_.enabled():
                return None, f"final Market ticket {label} is disabled"
            actual = _read_value(exit_.field)
            if actual != price:
                return None, f"final Market ticket {label} price is {actual}, expected {price}"
        quote = self._quote(nodes)
        if quote is None:
            return None, "final Market ticket live Bid/Ask could not be read"
        if not plan.quote_in_bracket(bracket, quote):
            return None, (f"final Market ticket Bid/Ask {quote[0]}/{quote[1]} is outside "
                          f"TP {bracket.take_profit} and SL {bracket.stop_loss}")
        symbols = "|".join(re.escape(name) for name in sorted(self._contract_names()))
        pattern = re.compile(rf"{plan.side} 1 (?:cme_mini:)?(?:{symbols}) market")
        button = _single([node for node in nodes if node.ControlTypeName == "ButtonControl" and node.IsEnabled
                          and self.reader._visible(node) and pattern.fullmatch(_label(node))
                          and node.GetInvokePattern() is not None])
        if button is None:
            return None, f"final {plan.side.upper()} 1 {self.contract} Market submit button is unverified"
        return button, None

    def submit_structural_market(self, plan, guard, final_signal_check):
        def refuse(detail):
            guard.reason = f"BLOCKED: structural Market ticket {detail}"
            return None

        owned_ids, bracket = None, None
        switched = committed = False
        initial_window = getattr(self.reader.window, "NativeWindowHandle", None)
        try:
            if not self._flat() or self._wait_for(self._routed_contract) != self.contract:
                return refuse("account, empty Orders or dated execution chart is unverified")
            initial_window = getattr(self.reader.window, "NativeWindowHandle", None)
            if type(initial_window) is not int or initial_window <= 0:
                return refuse("window ownership is unverified")
            opener = self._wait_for(self._trade_opener)
            intervals = self._intervals(opener) if opener is not None else None
            interval = _selected_interval(intervals) if intervals else None
            if interval == "1 minute":
                switched = self._focus_interval(opener, "1 minute", "1 second")
                if switched:
                    opener = self._wait_for(self._trade_opener)
            if opener is None or not (interval == "1 second" or switched) or not self._flat() or _invoke(opener) is False:
                return refuse("verified Trade action is unavailable")
            owned = self._wait_for(self._owned_ticket)
            if owned is None:
                return refuse("native ticket or exact dated contract is unverified")
            dock, owned_ids, _ = owned
            side_button = self._side_button(self._nodes(dock), plan.side)
            if side_button is None or not self._flat() or _invoke(side_button) is False:
                return refuse("side is unverified")
            order_type = _tab(self._market_tab(self._ticket_nodes()))
            if order_type is None:
                return refuse("Market tab is unavailable")
            if not order_type.IsSelected:
                order_type.Select()
            quantity = self._wait_for(lambda: self._quantity(self._ticket_nodes()))
            if quantity is None or (_read_value(quantity) != 1 and not _write(quantity, "1")):
                return refuse("one-contract quantity could not be staged")
            quote = self._quote(self._ticket_nodes())
            if quote is None:
                return refuse("live Bid/Ask could not be read")
            bracket = plan.bracket_at(quote[1 if plan.side == "buy" else 0])
            if not plan.quote_in_bracket(bracket, quote):
                return refuse("live Bid/Ask is outside the structural TP and SL")
            if (exit_problem := self._stage_absolute_exits(bracket)) is not None:
                return refuse(exit_problem)

            # Use the possibly resized signal pane after opening the native dock.
            if self._wait_for(self._routed_contract) != self.contract:
                return refuse("dated execution chart changed")
            signal_bounds = self.reader._signal_data().get("signal_chart_bounds")

            def final_button():
                if getattr(self.reader.window, "NativeWindowHandle", None) != initial_window:
                    return None, "trading window changed during final ticket verification"
                ticket = self._owned_ticket()
                if ticket is None or ticket[1] != owned_ids:
                    return None, "owned Market ticket changed or disappeared before submission"
                return self._structural_ready(self._nodes(ticket[0]), plan, bracket)

            def refresh_account():
                current = self.reader.read(include_entry=False)
                return current if getattr(self.reader.window, "NativeWindowHandle", None) == initial_window else None

            button = guard.mark_video_market_ticket_dispatch(
                self.contract, signal_bounds, final_signal_check, final_button, refresh_account)
            committed = True
            if _invoke(button) is False:
                guard.reason = "Structural Market ticket dispatch requires reconciliation"
            return VideoMarketDispatch(bracket.take_profit)
        except EntryDispatchBlocked:
            raise
        except Exception as error:
            if committed:
                guard.reason = f"Structural Market ticket dispatch requires reconciliation ({type(error).__name__})"
                return VideoMarketDispatch(bracket.take_profit)
            return refuse(f"native evidence unavailable ({type(error).__name__})")
        finally:
            try:
                if (initial_window is not None
                        and getattr(self.reader.window, "NativeWindowHandle", None) == initial_window):
                    if owned_ids is not None:
                        self._close_owned_ticket(owned_ids)
                    if switched and (opener := self._trade_opener()) is not None:
                        self._focus_interval(opener, "1 second", "1 minute")
            except Exception:
                pass


class PaperVideoMarketTicket(_StructuralMarketTicket, PaperLimitTicket):
    """Attach the structural bracket in the pinned TradingView Paper account."""


class TradovateVideoMarketTicket(_StructuralMarketTicket, TradovateMarketTicket):
    """Attach the structural bracket in the exact selected Tradovate account."""


def enter_video_market(cfg, plan, guard, *, source_profile, source_bounds, signal_check, ticket_signal_check):
    if guard is None or not isinstance(plan, VideoMarketPlan):
        return None
    binding = cfg.get("position_guard", {})
    contract = binding.get("expected_execution_contract")
    if (not video_entry_scope(cfg) or not plan.valid(contract) or not plan.fresh(time.time())
            or not source_profile or not source_bounds
            or not callable(signal_check) or not callable(ticket_signal_check)):
        guard.reason = "BLOCKED: structural signal or native Market route unverified"
        return None
    if not guard.claim(source_profile=source_profile, source_bounds=source_bounds,
                       before_reserve=lambda: plan.fresh(time.time()) and signal_check()):
        return None
    reader = None
    try:
        reader = WindowsAccountReader(cfg)
        if binding["broker"] == PAPER:
            ticket = PaperVideoMarketTicket(reader, binding["account"], contract, open_on_demand=True)
        else:
            ticket = TradovateVideoMarketTicket(reader, binding["account"], contract)
        return ticket.submit_structural_market(
            plan, guard, lambda bounds: plan.fresh(time.time()) and ticket_signal_check(bounds))
    except EntryDispatchBlocked:
        return None
    finally:
        try:
            if reader is not None:
                reader.close()
        finally:
            guard.cancel_undispatched_claim()


def _post_evidence(view, plan, contract, broker):
    return verify_post_entry(view.position_evidence if view is not None else None,
                             view.working_order_evidence if view is not None else None,
                             contract=contract, side=plan.side, quantity=1, broker=broker,
                             contract_alias=tradovate_execution_alias(contract) if broker == TRADOVATE else None)


class VideoProtectionCheck:
    """Verify both native exits, then anchor the target to the actual fill."""

    def __init__(self, plan, baseline, dispatched_at, initial_target, fields):
        self.plan, self.baseline, self.fields = plan, baseline, fields
        self.dispatched_at, self.initial_target = dispatched_at, initial_target
        self.deadline = dispatched_at + _PROTECTION_WINDOW
        self.last_observed = dispatched_at
        self.finished = self.amended = False
        self.outcome = None
        self.latest = _post_evidence(None, plan, baseline.execution_contract, baseline.broker)

    def _matches(self, view, now):
        baseline = self.baseline
        return (view is not None and view.page_ok and view.foreground
                and (view.broker, view.account, view.execution_contract)
                == (baseline.broker, baseline.account, baseline.execution_contract)
                and (view.broker != PAPER or view.account_type == "paper")
                and self.last_observed < view.observed_at <= min(self.deadline, now)
                and 0 <= now - view.observed_at <= _QUOTE_MAX_AGE)

    def _remember(self, view):
        self.last_observed = view.observed_at
        evidence = _post_evidence(view, self.plan, self.baseline.execution_contract, self.baseline.broker)
        if evidence.target is not None or self.latest.target is None:
            self.latest = evidence
        return evidence

    def poll(self, view, monitor, journal, now):
        if self.finished:
            return True
        if self._matches(view, now) and view.position == "open":
            evidence = self._remember(view)
            if evidence.reason == "TWO_WORKING_EXIT_ORDERS_REQUIRED" and now < self.deadline:
                proof = monitor.verify_working_protection(view, timeout=min(3.0, self.deadline - now))
                now = time.monotonic()
                if self._matches(proof, now):
                    view, evidence = proof, self._remember(proof)
            if evidence.status == "FILLED_PROTECTED":
                fill = evidence.position.fill_price
                desired = self.plan.bracket_at(fill)
                if desired is None or evidence.stop.stop_price != self.plan.stop:
                    return self.finish(journal, "structural_stop_or_fill_mismatch")
                if evidence.target.limit_price == desired.take_profit:
                    return self.finish(journal, "verified")
                if not self.amended and evidence.target.limit_price == self.initial_target and now < self.deadline:
                    self.amended = True
                    adjustment = VideoTargetAdjustment(desired.take_profit, desired.stop_loss, self.plan, fill,
                                                       self.initial_target, evidence.target.order_id, evidence.stop.order_id)
                    result = monitor.amend_working_protection(view, adjustment, timeout=self.deadline - now)
                    journal.record("video_target_reanchor", **self.fields, amendment=result,
                                   requested_take_profit=str(desired.take_profit),
                                   requested_stop_loss=str(desired.stop_loss))
        return self.finish(journal, "observation_timeout") if now >= self.deadline else False

    def finish(self, journal, outcome):
        if not self.finished:
            self.finished = True
            self.outcome = outcome
            details = self.latest.journal_fields()
            details.update(self.fields)
            details.update(side=self.plan.side, outcome=outcome,
                           structural_stop=str(self.plan.stop), reward_multiple=self.plan.reward)
            journal.record("video_post_entry_verification", **details)
        return True


def amend_video_target(reader, opened, plan, deadline):
    """Reprice the verified target, preserving the already-working stop and order record."""
    if not video_entry_scope(reader.cfg):
        return "VIDEO_EDITOR_SCOPE_UNVERIFIED"
    contract = reader.binding.get("expected_execution_contract")
    account, broker = reader.binding["account"], reader.binding["broker"]
    if (opened.broker, opened.account, opened.execution_contract) != (broker, account, contract):
        return "VIDEO_EDITOR_SCOPE_UNVERIFIED"
    if not plan.intent.valid(contract) or plan.intent.bracket_at(plan.fill) != FillRelativeBracket(
            plan.take_profit, plan.stop_loss):
        return "VIDEO_EDITOR_PLAN_UNVERIFIED"
    live = _post_evidence(opened, plan.intent, contract, broker)
    if (live.status != "FILLED_PROTECTED" or live.position.fill_price != plan.fill
            or live.target.limit_price != plan.initial_target or live.stop.stop_price != plan.stop_loss
            or (live.target.order_id, live.stop.order_id) != (plan.target_id, plan.stop_id)):
        return "VIDEO_EDITOR_PROTECTION_UNVERIFIED"
    initial_position = opened.position_evidence
    initial_orders = {live.target, live.stop}
    options = ({"include_paper_stop_quote": True} if broker == PAPER else {"include_execution_quote": True})

    def fresh():
        return reader.read(include_entry=False, include_trade_details=True, **options)

    def scoped(view):
        now = time.monotonic()
        quote = view.paper_quote if broker == PAPER else view.execution_quote
        quote_at = view.paper_quote_at if broker == PAPER else view.execution_quote_at
        return (now < deadline and view.page_ok and view.foreground
                and (view.broker, view.account, view.execution_contract) == (broker, account, contract)
                and (broker != PAPER or view.account_type == "paper")
                and 0 <= now - view.observed_at <= _QUOTE_MAX_AGE
                and quote_at is not None and 0 <= now - quote_at <= _QUOTE_MAX_AGE
                and plan.intent.quote_in_bracket(plan, quote))

    def current_position():
        view = fresh()
        return scoped(view) and view.position == "open" and view.position_evidence == initial_position

    if broker == PAPER:
        def unchanged_pair():
            view = fresh()
            if not (scoped(view) and view.position == "open" and view.position_evidence == initial_position):
                return False
            proof = reader.inspect_working_protection(view)
            return (proof is not None and scoped(proof) and proof.position_evidence == initial_position
                    and set(proof.working_order_evidence or ()) == initial_orders)

        def own_dock():
            reader.amended_owned_paper_dock = True

        return amend_paper_bracket(reader, live.position, plan, current_position,
                                  on_owned_dock_confirmed=own_dock, can_submit=unchanged_pair, before_open=unchanged_pair)

    def working_pair():
        view = fresh()
        return scoped(view) and set(view.working_order_evidence or ()) == initial_orders

    def still_current():
        return reader._select_account_tab("positions") and current_position()

    try:
        return edit_tradovate_working_order(reader, live.target, plan.take_profit, still_current,
                                            expected_orders=initial_orders, can_submit=working_pair,
                                            execution_contract=contract)
    finally:
        view = fresh()
        if (view.page_ok and view.foreground and (view.broker, view.account) == (broker, account)):
            reader._select_account_tab("positions")
