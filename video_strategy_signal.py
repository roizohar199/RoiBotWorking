"""One optical frame for three independent closed-minute market signals."""

from dataclasses import dataclass
from decimal import Decimal
from functools import partial
import re

from live_signal_panel import MAX_AGE, MAX_CLOCK_SKEW, VIDEO_PROFILES, PanelError, checksum


ROUTES = ("mamba", "ict", "sweep15")
REWARD = {"mamba": 3, "ict": 2, "sweep15": 2}
DATED_TICKER = re.compile(r"CME_MINI:(?:MNQ|NQ)[HMUZ]20\d{2}\Z")
MAGIC = b"RYS1"
EVENT_AGE = 9.0
TICK = Decimal("0.25")
CASH_OPEN_MINUTE = 15 * 60 + 30
CASH_CLOSE_MINUTE = 22 * 60


@dataclass(frozen=True)
class VideoPacket:
    route: str
    flags: int
    interval: int
    ticker: str
    heartbeat: int
    epoch: int
    bar_close: int
    side: str | None
    stop_ticks: int

    @property
    def profile(self):
        return VIDEO_PROFILES[self.route]

    @property
    def emitted(self):
        return self.bar_close

    @property
    def key(self):
        return self.epoch, self.bar_close, self.emitted, self.side, self.stop_ticks

    @property
    def reward(self):
        return REWARD[self.route]

    @property
    def stop_price(self):
        return self.stop_ticks * TICK

    def validate(self, profile, tickers, interval, now):
        if self.route != profile or self.ticker not in tickers or self.interval != interval or interval != 60:
            raise PanelError("Video signal requires its configured dated contract and the one-minute chart")
        if self.flags != 3 or self.epoch % 60 or not 0 < self.epoch <= self.heartbeat < self.epoch + 86400:
            raise PanelError("Video signal is not from a complete standard realtime session")
        if not -MAX_CLOCK_SKEW <= now - self.heartbeat <= MAX_AGE:
            raise PanelError("Video signal heartbeat outside freshness window")
        if self.bar_close > self.heartbeat:
            raise PanelError("Video signal candle is not yet closed")

    def event_fresh(self, now):
        return self.side is not None and 0 <= now - self.bar_close <= EVENT_AGE


def read_frame(data):
    if len(data) != 52 or data[:4] != MAGIC:
        raise PanelError("Unknown video signal panel format")
    if checksum(data[:48]) != data[48:52]:
        raise PanelError("Video signal panel checksum failed")
    flags, interval = data[4:6]
    heartbeat = int.from_bytes(data[6:10], "big")
    epoch = int.from_bytes(data[10:14], "big")
    length = data[14]
    ticker_end = 15 + length
    if not 1 <= length <= 18 or any(data[ticker_end:33]):
        raise PanelError("Invalid video signal ticker padding")
    try:
        ticker = data[15:ticker_end].decode("ascii")
    except UnicodeDecodeError as error:
        raise PanelError("Invalid video signal ticker encoding") from error
    if not DATED_TICKER.fullmatch(ticker):
        raise PanelError("Video signals must use a dated CME_MINI NQ or MNQ contract")

    packets = []
    for index, route in enumerate(ROUTES):
        start = 33 + 5 * index
        header = int.from_bytes(data[start:start + 2], "big")
        direction, offset = divmod(header, 1 << 14)
        stop = int.from_bytes(data[start + 2:start + 5], "big")
        if direction == 0 and offset == 0 and stop == 0:
            side, bar_close = None, 0
        elif direction in (1, 2) and CASH_OPEN_MINUTE < offset < CASH_CLOSE_MINUTE and stop > 0:
            side, bar_close = ("buy" if direction == 1 else "sell"), epoch + offset * 60
        else:
            raise PanelError("Invalid video strategy event")
        packets.append(VideoPacket(route, flags, interval, ticker, heartbeat, epoch, bar_close, side, stop))
    return tuple(packets)


def unpack_video(data, route):
    return read_frame(data)[ROUTES.index(route)]


def video_decoder(route):
    return partial(unpack_video, route=route)
