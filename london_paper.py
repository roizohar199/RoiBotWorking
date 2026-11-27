"""Paper-only London breakout order parameters."""

from dataclasses import dataclass

from paper_signal_limit import PaperSignalLimitRoute
from post_entry_verification import _tick_aligned
from q24l_paper_snapshot import CONTRACT, TICK


@dataclass(frozen=True)
class LondonPlan:
    contract: str
    side: str
    close: int
    reference_ticks: int
    stop_ticks: int

    @property
    def reference(self):
        return self.reference_ticks * TICK

    @property
    def limit(self):
        return self.reference + (8 if self.side == "buy" else -8) * TICK

    @property
    def bracket_ticks(self):
        return (3 * self.stop_ticks + 1) // 2, self.stop_ticks

    @property
    def gtd(self):
        return self.close + 60

    def valid(self, contract):
        return (self.contract == contract and bool(CONTRACT.fullmatch(contract)) and contract.startswith("NQ")
                and self.side in ("buy", "sell") and type(self.close) is int and self.close > 0
                and self.close % 300 == 0 and type(self.stop_ticks) is int and 48 <= self.stop_ticks <= 160
                and type(self.reference_ticks) is int and self.reference_ticks > 8)

    def admission(self, now):
        return self.close + 2 <= now < self.expires_at

    @property
    def expires_at(self):
        return self.close + 6

    def accepts_fill(self, price):
        return abs(price - self.reference) <= 8 * TICK

    def quote_inside_band(self, bid, ask):
        if not _tick_aligned(bid, TICK) or not _tick_aligned(ask, TICK) or bid > ask:
            return False
        executable = ask if self.side == "buy" else bid
        return abs(executable - self.reference) <= 8 * TICK


class LondonPaperRoute(PaperSignalLimitRoute):
    strategy = "London"
    plan_class = LondonPlan
    holding_seconds = 45 * 60
