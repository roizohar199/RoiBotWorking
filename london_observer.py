"""Decode the London range signal and its contemporaneous quote."""

from dataclasses import dataclass
from decimal import Decimal
import re
import struct

from live_signal_panel import LiveSignalTracker, Packet, PanelError, checksum
from minute_signal_cube import locate_cube, read_slot


_HEADER = struct.Struct(">4sBBH8sIIIIiHBB6s")
_CONTRACT = re.compile(rb"NQ[HMUZ]20[0-9]{2}\x00")
_TICK = Decimal("0.25")


@dataclass(frozen=True)
class LondonPacket(Packet):
    reference_ticks: int
    risk_ticks: int
    controlled_extension: bool

    @property
    def key(self):
        return (*super().key, self.reference_ticks, self.risk_ticks, self.controlled_extension)


def unpack_london(data):
    if len(data) != 52 or data[50:] != b"\0\0" or checksum(data[:46]) != data[46:50]:
        raise PanelError("London panel checksum or length invalid")
    (magic, profile, flags, interval, instrument, heartbeat, closed, emitted, epoch,
     reference, risk, direction, controlled, reserved) = _HEADER.unpack(data[:46])
    if (magic != b"LOR1" or profile != 9 or not _CONTRACT.fullmatch(instrument) or reserved != b"\0" * 6
            or direction not in (0, 1, 2) or controlled not in (0, 1)):
        raise PanelError("London panel format or ticker invalid")
    if direction:
        if not (closed % 300 == 0 and reference > 0 and 48 <= risk <= 160):
            raise PanelError("London signal time or bracket invalid")
    elif reference or risk or controlled:
        raise PanelError("London idle packet carries a trade")
    return LondonPacket(profile, flags, interval, "CME_MINI:" + instrument[:-1].decode("ascii"),
                        heartbeat, closed, emitted, {0: None, 1: "buy", 2: "sell"}[direction], epoch,
                        reference, risk, bool(controlled))


class LondonObserver:
    def __init__(self, contract):
        self.contract = contract
        self.tracker = LiveSignalTracker()
        self.next_sample = 0.0

    def observe(self, image, view, wall, now):
        if now < self.next_sample:
            return None
        self.next_sample = now + .20
        try:
            packet = unpack_london(read_slot(image, locate_cube(image), "london"))
            packet.validate("london", {f"CME_MINI:{self.contract}"}, 60, wall)
        except PanelError as error:
            self.tracker.interrupt(str(error))
            return None
        if not self.tracker.update(packet, wall, now):
            return None

        reference = packet.reference_ticks * _TICK
        details = dict(contract=self.contract, side=packet.side, bar_close=packet.bar_close,
                       reference_ticks=packet.reference_ticks,
                       observation_age_ms=round((wall - packet.bar_close) * 1000),
                       reference_price=str(reference), stop_ticks=packet.risk_ticks,
                       target_ticks=(3 * packet.risk_ticks + 1) // 2,
                       controlled_extension=packet.controlled_extension, quote_inside_band=None)
        quote, observed = (view.paper_quote, view.paper_quote_at) if view.paper_quote else (
            view.execution_quote, view.execution_quote_at)
        if (view.execution_contract == self.contract and quote and observed is not None
                and 0 <= now - observed <= .75):
            bid, ask = quote
            executable = ask if packet.side == "buy" else bid
            details.update(bid=str(bid), ask=str(ask), quote_age_ms=round((now - observed) * 1000),
                           quote_inside_band=abs(executable - reference) <= 8 * _TICK)
        return details
