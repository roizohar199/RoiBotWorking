"""Price-capped execution of confirmed minute signals on TradingView Paper."""

from dataclasses import dataclass
import time

from combined_paper_focus import COMError, _focus_area, _selected_interval
from live_signal_panel import OB_PROFILE, PROFILES
from paper_signal_limit import CappedLimitTicket, PaperSignalLimitRoute
from paper_strategy_handoff import PAPER_BROKER
from post_entry_verification import _tick_aligned
from q24l_paper_snapshot import CONTRACT, TICK


PRICE_TOLERANCE = 4 * TICK
ENTRY_WINDOW_SECONDS = 6


@dataclass(frozen=True)
class MinuteEntryPlan:
    contract: str
    side: str
    close: int
    reference_ticks: int

    @classmethod
    def from_signal(cls, packet, view, contract, *, wall, now):
        if (packet is None or packet.profile != PROFILES[cls.signal_profile] or packet.interval != 60
                or view.broker != PAPER_BROKER
                or view.account_type != "paper" or not (view.foreground and view.page_ok)
                or not cls.has_fresh_quote(view, contract, now)):
            return None
        quote_wall = wall - (now - view.paper_quote_at)
        if not -.75 <= quote_wall - packet.bar_close <= 1.5:
            return None
        bid, ask = view.paper_quote
        if not _tick_aligned(bid, TICK) or not _tick_aligned(ask, TICK) or not 0 < bid <= ask:
            return None
        price = ask if packet.side == "buy" else bid
        plan = cls(contract, packet.side, packet.bar_close, int(price / TICK))
        return plan if plan.valid(contract) and plan.admission(wall) else None

    @staticmethod
    def has_fresh_quote(view, contract, now):
        return (view.execution_contract == contract and view.paper_quote is not None
                and view.paper_quote_at is not None and 0 <= now - view.paper_quote_at <= .85)

    @property
    def reference(self):
        return self.reference_ticks * TICK

    @property
    def limit(self):
        return self.reference + (PRICE_TOLERANCE if self.side == "buy" else -PRICE_TOLERANCE)

    @property
    def bracket_ticks(self):
        return 40, 30

    @property
    def gtd(self):
        return self.close + 60

    @property
    def expires_at(self):
        return self.close + ENTRY_WINDOW_SECONDS

    def valid(self, contract):
        return (self.contract == contract and bool(CONTRACT.fullmatch(contract)) and self.side in ("buy", "sell")
                and type(self.close) is int and self.close > 0 and self.close % 60 == 0
                and type(self.reference_ticks) is int and self.reference_ticks > 4)

    def admission(self, now):
        return self.close <= now < self.expires_at

    def accepts_fill(self, price):
        return price <= self.limit if self.side == "buy" else price >= self.limit

    def quote_inside_band(self, bid, ask):
        if not _tick_aligned(bid, TICK) or not _tick_aligned(ask, TICK) or not 0 < bid <= ask:
            return False
        executable = ask if self.side == "buy" else bid
        return abs(executable - self.reference) <= PRICE_TOLERANCE


class MinuteLimitTicket(CappedLimitTicket):
    def _active_chart(self):
        nodes = self._chart_nodes()
        symbols = [node.Name.strip().upper() for node in nodes
                   if node.AutomationId == "header-toolbar-symbol-search" and self.reader._visible(node)]
        intervals = [node for node in nodes if node.ControlTypeName == "RadioButtonControl"
                     and node.Name in ("1 minute", "1 second") and self.reader._visible(node)]
        return (symbols[0], _selected_interval(intervals)) if len(symbols) == 1 and len(intervals) == 2 else (None, None)

    def _trade_opener(self):
        return super()._trade_opener() if self._active_chart() == (self.contract, "1 second") else None

    def submit_signal(self, plan, *, admission, before_dispatch, expires_at, on_ticket_event):
        try:
            if not self._flat() or not admission():
                return "TICKET_SCOPE_OR_ADMISSION_UNVERIFIED"
            if self._dock_is_closed() and not self._select_execution_chart(admission):
                return "TICKET_EXECUTION_CHART_UNVERIFIED"
        except (COMError, AttributeError, RuntimeError, OSError):
            return "TICKET_EXECUTION_CHART_UNVERIFIED"
        return super().submit_signal(plan, admission=admission, before_dispatch=before_dispatch,
                                     expires_at=expires_at, on_ticket_event=on_ticket_event)

    def _select_execution_chart(self, admission):
        symbol, interval = self._active_chart()
        if (symbol, interval) == (self.contract, "1 second"):
            return True
        continuous = "MNQ1!" if self.contract.startswith("MNQ") else "NQ1!"
        area = _focus_area(self.reader)
        if interval != "1 minute" or symbol not in (continuous, self.contract) or not area:
            return False
        document = self.reader.document
        if area != "document" and not document.SetFocus():
            return False
        focused = self._wait_for(lambda: _focus_area(self.reader) == "document" or None, timeout=.25)
        if (not admission() or not focused
                or self.reader.auto.GetForegroundWindow() != self.reader.window.NativeWindowHandle):
            return False
        self.reader.auto.SendKeys("{Tab}", waitTime=0)
        selected = self._wait_for(lambda: self._active_chart() == (self.contract, "1 second") or None, timeout=.5)
        return bool(selected and admission())


class MinutePaperRoute(PaperSignalLimitRoute):
    ticket_class = MinuteLimitTicket

    def start_signal(self, packet, view, run, *, signal_check):
        plan = self.plan_class.from_signal(packet, view, self.profile.contract, wall=self.wall(), now=self.clock())
        if plan is None or view.account != self.profile.account:
            self._record(run, "entry_skipped", reason=f"no verified execution quote at the {self.strategy} signal",
                         close=packet.bar_close if packet is not None else None)
            return False
        self._record(run, "reference_quote", close=plan.close, side=plan.side, reference=plan.reference,
                     bid=view.paper_quote[0], ask=view.paper_quote[1])
        return self.start(plan, run, signal_check=signal_check)


class ObEntryPlan(MinuteEntryPlan):
    signal_profile = OB_PROFILE


class ObPaperRoute(MinutePaperRoute):
    strategy = "OB"
    plan_class = ObEntryPlan
