"""Decode the BRR strategy's checksummed optical stop-order plan."""

from dataclasses import dataclass
from decimal import Decimal
import struct

from live_signal_panel import BRR_PROFILE, MAX_AGE, MAX_CLOCK_SKEW, PROFILES, PanelError, checksum


BRR_PROFILE_ID = PROFILES[BRR_PROFILE]
BRR_MAGIC = b"BRR1"
BRR_READY_MAX_AGE = 9.0
TICK = Decimal("0.25")
_MONTHS = "HMUZ"
_INSTRUMENTS = {1: "NQ", 2: "MNQ"}
_STATUSES = {0: "idle", 1: "pending", 2: "canceled", 3: "tester_filled"}
_SIDES = {0: None, 1: "buy", 2: "sell"}


@dataclass(frozen=True)
class BrrPacket:
    flags: int
    interval: int
    ticker: str
    heartbeat: int
    epoch: int
    bar_close: int
    emitted: int
    expires_at: int
    trigger_ticks: int
    stop_ticks: int
    target_ticks: int
    last_canceled: int
    status: str
    order_side: str | None

    profile = BRR_PROFILE_ID

    @property
    def side(self):
        return self.order_side if self.status == "pending" else None

    @property
    def key(self):
        # The generic tracker uses key[1] as the closed signal bar. The
        # final readback also binds the immutable price plan and deadline.
        return (self.epoch, self.bar_close, self.emitted, self.side, self.expires_at,
                self.trigger_ticks, self.stop_ticks, self.target_ticks)

    @property
    def entry_price(self):
        return self.trigger_ticks * TICK

    @property
    def stop_price(self):
        return self.stop_ticks * TICK

    @property
    def target_price(self):
        return self.target_ticks * TICK

    def validate(self, profile, tickers, interval, now):
        if profile != BRR_PROFILE or self.ticker not in tickers or self.interval != interval or interval != 60:
            raise PanelError("BRR requires the bound dated ticker on a one-minute chart")
        if self.flags != 3 or not 0 < self.epoch <= self.heartbeat:
            raise PanelError("BRR is not a standard realtime feed")
        if not -MAX_CLOCK_SKEW <= now - self.heartbeat <= MAX_AGE:
            raise PanelError("BRR heartbeat outside freshness window")
        # Pending ownership can outlive the signal freshness window.
        # Validate the price plan independently of current dispatch eligibility.
        if self.status == "idle":
            if self.order_side is not None or any((self.bar_close, self.emitted, self.expires_at,
                                                  self.trigger_ticks, self.stop_ticks, self.target_ticks,
                                                  self.last_canceled)):
                raise PanelError("Idle BRR plan contains an order")
            return
        if (self.status not in ("pending", "canceled", "tester_filled")
                or not 0 < self.bar_close <= self.emitted <= self.heartbeat
                or self.bar_close % 60 or self.emitted < self.epoch
                or not 60 <= self.expires_at - self.bar_close <= 30 * 60
                or self.expires_at % 60 or not 0 <= self.last_canceled <= self.bar_close
                or self.last_canceled % 60
                or (self.last_canceled == self.bar_close) != (self.status == "canceled")):
            raise PanelError("BRR plan contains inconsistent status or times")
        if not ((self.order_side == "buy" and 0 < self.stop_ticks < self.trigger_ticks < self.target_ticks)
                or (self.order_side == "sell" and 0 < self.target_ticks < self.trigger_ticks < self.stop_ticks)):
            raise PanelError("BRR plan contains an invalid structural bracket")

    def event_fresh(self, now):
        return (self.side is not None and now < self.expires_at
                and 0 <= now - self.bar_close <= BRR_READY_MAX_AGE
                and -MAX_CLOCK_SKEW <= now - self.emitted <= BRR_READY_MAX_AGE)


def unpack_brr(data):
    """Unpack the 52-byte frame after pixel sampling, without trusting its scope."""
    if len(data) != 52 or data[:4] != BRR_MAGIC or data[50:] != b"\0\0":
        raise PanelError("Unknown BRR optical panel format")
    if checksum(data[:46]) != data[46:50]:
        raise PanelError("BRR panel checksum failed (covered or mid-update)")
    flags, symbol_code, year, state_and_side = data[4:8]
    instrument, month = divmod(symbol_code, 16)
    status, side = divmod(state_and_side, 4)
    if (instrument not in _INSTRUMENTS or not 1 <= month <= len(_MONTHS) or year > 99
            or status not in _STATUSES or side not in _SIDES):
        raise PanelError("Invalid BRR ticker, lifecycle or side encoding")
    ticker = f"CME_MINI:{_INSTRUMENTS[instrument]}{_MONTHS[month - 1]}{2000 + year}"
    return BrrPacket(flags, int.from_bytes(data[44:46], "big"), ticker,
                     *struct.unpack(">9I", data[8:44]), _STATUSES[status], _SIDES[side])
