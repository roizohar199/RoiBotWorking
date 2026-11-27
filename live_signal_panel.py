"""Versioned optical Pine signal channel. Pure parsing; no UI or order APIs.

52 bytes, MSB first, in a 26 x 16 grid with a magenta one-cell frame.
Symbols use the exact alphabet below, not a collision-prone ticker hash.
The last two bytes are reserved zero. Fletcher-32 covers the first 46 bytes.
"""
from dataclasses import dataclass
import struct

import numpy as np

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_!:.-/"
BRR_PROFILE = "brr-5-1"
OB_PROFILE = "ob-5m-1m-v6-1"
INSTAGRAM_ENTRY_PROFILE = "instagram-entry"
VIDEO_PROFILES = {"mamba": 6, "ict": 7, "sweep15": 8}
PROFILES = {"triangles": 1, "ob-circles": 2, "lh-1-5-15": 3, BRR_PROFILE: 4, OB_PROFILE: 5,
            **VIDEO_PROFILES, "london": 9, INSTAGRAM_ENTRY_PROFILE: 10}
COLS, ROWS = 26, 16
MAGIC = b"RBT1"
MAX_AGE = 3.0
MAX_CLOCK_SKEW = 2.5  # Live TEST observed TradingView's clock leading the desktop by 2.31s.


class PanelError(ValueError):
    pass


def checksum(data):
    first = second = 0
    for index in range(0, len(data), 2):
        first = (first + data[index] * 256 + data[index + 1]) % 65535
        second = (second + first) % 65535
    return struct.pack(">HH", first, second)


@dataclass(frozen=True)
class Packet:
    profile: int
    flags: int
    interval: int
    ticker: str
    heartbeat: int
    bar_close: int
    emitted: int
    side: str | None
    epoch: int

    @property
    def key(self):
        return self.epoch, self.bar_close, self.emitted, self.side

    def validate(self, profile, tickers, interval, now):
        if self.profile != PROFILES[profile] or self.ticker not in tickers or self.interval != interval:
            raise PanelError("Panel strategy, ticker or timeframe differs from binding")
        if self.flags != 3 or not 0 < self.epoch <= self.heartbeat:
            raise PanelError("Panel is not a standard realtime feed")
        heartbeat_age = now - self.heartbeat
        if not -MAX_CLOCK_SKEW <= heartbeat_age <= MAX_AGE:
            raise PanelError(f"Panel heartbeat outside freshness window ({heartbeat_age:+.2f}s local minus feed)")
        if self.side is not None and not (0 < self.bar_close <= self.emitted <= self.heartbeat
                                         and self.epoch <= self.emitted):
            raise PanelError("Panel event times inconsistent")
        if self.side is None and (self.bar_close or self.emitted):
            raise PanelError("Panel idle event inconsistent")

    def event_fresh(self, now):
        return (self.side is not None and -MAX_CLOCK_SKEW <= now - self.bar_close <= MAX_AGE
                and -MAX_CLOCK_SKEW <= now - self.emitted <= MAX_AGE)


def unpack(data):
    if len(data) != 52 or data[:4] != MAGIC or data[50:] != b"\0\0":
        raise PanelError("Unknown optical panel format")
    if checksum(data[:46]) != data[46:50]:
        raise PanelError("Panel checksum failed (covered or mid-update)")
    length = data[8]
    if not 1 <= length <= 20 or any(data[9 + length:29]):
        raise PanelError("Invalid panel ticker length/padding")
    try:
        ticker = "".join(ALPHABET[value - 1] for value in data[9:9 + length]
                         if 1 <= value <= len(ALPHABET))
    except IndexError as error:
        raise PanelError("Invalid ticker encoding") from error
    if len(ticker) != length or data[41] not in (0, 1, 2):
        raise PanelError("Invalid ticker/direction encoding")
    return Packet(data[4], data[5], int.from_bytes(data[6:8], "big"), ticker,
                  *struct.unpack(">III", data[29:41]),
                  {0: None, 1: "buy", 2: "sell"}[data[41]],
                  int.from_bytes(data[42:46], "big"))


class PanelDecoder:
    """Locate an opaque framed table; reject partial/ambiguous panels."""
    def __init__(self, *, profile=None, unpack_wire=unpack):
        self.bounds = None
        self.profile = profile
        self.unpack_wire = unpack_wire

    def decode(self, image):
        image = np.asarray(image)
        if image.ndim != 3 or image.shape[2] < 3:
            raise PanelError("Invalid panel capture")
        mask, candidates = self._candidate_bounds(image, COLS + 2)
        decoded = []
        failures = []
        for bounds in candidates:
            try:
                packet = self._read(image, mask, bounds, self.unpack_wire)
                if self.profile is not None and packet.profile != self.profile:
                    continue
                # Antialiasing can shift the first border row by one pixel.
                # Count agreeing reads of that same frame only once.
                same_frame = any(packet == earlier and all(abs(a - b) <= 1 for a, b in zip(bounds, frame))
                                 for earlier, frame in decoded)
                if not same_frame:
                    decoded.append((packet, bounds))
            except PanelError as error:
                failures.append(error)
        if len(decoded) != 1:
            self.bounds = None
            if not decoded and len(failures) == 1:
                raise failures[0]
            raise PanelError("Expected one complete live signal panel; missing, covered or ambiguous")
        packet, self.bounds = decoded[0]
        return packet

    @staticmethod
    def _candidate_bounds(image, columns, *, min_width=84, min_height=54):
        # MSS supplies BGRA. Magenta has equal red/blue components.
        mask = ((image[:, :, 0] >= 200) & (image[:, :, 2] >= 200)
                & (image[:, :, 1] <= 60))
        # Chart crosshairs can replace a single pixel row/column even above
        # foreground tables. Bridge isolated gaps only when locating geometry;
        # the original pixels must still pass every cell and wire checksum.
        geometry = mask.copy()
        geometry[:, 1:-1] |= mask[:, :-2] & mask[:, 2:]
        candidates = []
        previous = set()
        previous_y = -3
        for y in np.flatnonzero(geometry.sum(axis=1) >= min_width):
            # A lower table can reuse the same span. Keep one-row gaps
            # connected because a crosshair can split a table's border.
            if y - previous_y > 2:
                previous.clear()
            edges = np.diff(np.r_[False, geometry[y], False].astype(np.int8))
            spans = {(int(left), int(right)) for left, right in
                     zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1))
                     if min_width <= right - left <= 1200}
            for left, right in spans - previous:
                x = left + max(1, round((right - left) / columns / 2))
                column = geometry[y:, x].copy()
                column[1:-1] |= column[:-2] & column[2:]
                gap = np.flatnonzero(~column)
                bottom = int(y + (gap[0] if len(gap) else image.shape[0] - y))
                if min_height <= bottom - y <= 700:
                    candidates.append((left, int(y), right, bottom))
            previous = spans
            previous_y = y
        return mask, tuple(dict.fromkeys(candidates))

    @staticmethod
    def _read(image, mask, bounds, unpack_wire):
        left, top, right, bottom = bounds
        if (right-left)/(COLS+2) < 4 or (bottom-top)/(ROWS+2) < 4:
            raise PanelError("Panel cells obscured or too small")
        offsets = np.array([.25, .5, .75])
        xs = np.floor(left + (np.arange(COLS+2)[:, None] + offsets)
                      * (right-left)/(COLS+2)).astype(int)
        ys = np.floor(top + (np.arange(ROWS+2)[:, None] + offsets)
                      * (bottom-top)/(ROWS+2)).astype(int)
        # Six of nine actual interior pixels must agree in every frame/data
        # cell. Never infer missing bits or repair a checksum. A narrow cursor
        # line may cover three samples; larger obstructions remain invalid.
        frame = mask[ys[:, None, :, None], xs[None, :, None, :]].sum(axis=(2, 3)) >= 6
        if (not frame[0].all() or not frame[-1].all()
                or not frame[:, 0].all() or not frame[:, -1].all()):
            raise PanelError("Panel frame incomplete")
        pixels = image[ys[1:-1, None, :, None], xs[None, 1:-1, None, :], :3]
        white = (pixels >= 210).all(axis=4).sum(axis=(2, 3)) >= 6
        black = (pixels <= 40).all(axis=4).sum(axis=(2, 3)) >= 6
        if not (white | black).all():
            raise PanelError("Panel cells obscured or too small")
        return unpack_wire(np.packbits(white.reshape(-1)).tobytes())


class LiveSignalTracker:
    """Confirm each fresh event once, with two independent valid captures."""
    def __init__(self):
        self.feed = None
        self.watermark = 0
        self.baseline = True
        self.candidate = None
        self.frames = 0
        self.first_seen = None
        self.last_update = None
        self.discarded = None
        self.reason = "WAIT PANEL: waiting for realtime baseline"

    def suspend(self, reason):
        """The source disappeared or a long blind period requires baselining."""
        self.baseline = True
        self.candidate = None
        self.interrupt(reason)

    def interrupt(self, reason):
        """One invalid frame breaks the quorum, not the event's eligibility."""
        self.frames = 0
        self.reason = "WAIT PANEL: " + reason

    def update(self, packet, wall_now, monotonic_now):
        self.discarded = None
        if self.last_update is not None and monotonic_now - self.last_update > 1:
            self.suspend("capture gap; baselining current event")
        self.last_update = monotonic_now
        feed = packet.profile, packet.ticker, packet.interval, packet.epoch
        if self.baseline or feed != self.feed:
            if feed != self.feed:
                self.watermark = 0
            self.feed = feed
            if packet.bar_close > self.watermark:
                self.watermark = packet.bar_close
                self.discarded = "baseline"
            self.baseline = False
            self.candidate = None
            self.frames = 0
            self.reason = "PANEL READY: baseline accepted; waiting for a new event"
            return False
        if packet.side is None or packet.bar_close <= self.watermark:
            self.frames = 0
            self.reason = "PANEL READY: no fresh event"
            return False
        if not packet.event_fresh(wall_now):
            self.frames = 0
            if wall_now - packet.bar_close > MAX_AGE:
                self.watermark = packet.bar_close
                self.discarded = "expired"
            self.reason = "PANEL READY: event outside freshness window"
            return False
        if self.candidate and packet.bar_close < self.candidate[1]:
            self.frames = 0
            self.reason = "PANEL READY: waiting for latest event"
            return False
        if self.candidate and packet.bar_close == self.candidate[1] and packet.key != self.candidate:
            self.watermark = packet.bar_close
            self.candidate = None
            self.frames = 0
            self.discarded = "same-bar conflicting event"
            self.reason = "PANEL READY: conflicting event discarded"
            return False
        if packet.key != self.candidate:
            self.candidate = packet.key
            self.first_seen = monotonic_now
            self.frames = 0
        self.frames += 1
        if self.frames < 2:
            self.reason = "PANEL READY: confirming new event"
            return False
        self.watermark = packet.bar_close
        self.candidate = None
        self.reason = "PANEL READY: new realtime event confirmed"
        return True


def panel_binding(cfg):
    profile = cfg.get("indicator_profile")
    if profile not in PROFILES:
        raise PanelError(f"Panel profile must be one of: {', '.join(PROFILES)}")
    binding = cfg.get("position_guard", {})
    descriptions = set(binding.get("chart_descriptions", []))
    if binding.get("chart_description"):
        descriptions.add(binding["chart_description"])
    suffixes, interval = {
        "triangles": ((", 1 second",), 1),
        INSTAGRAM_ENTRY_PROFILE: ((", 1 minute", ", 5 minutes"), 300),
    }.get(profile, ((", 1 minute",), 60))
    tickers = {value[len("Chart for "):-len(suffix)] for value in descriptions
               for suffix in suffixes if value.startswith("Chart for ") and value.endswith(suffix)}
    if not tickers:
        raise PanelError("Panel mode requires the profile's bound symbol/timeframe")
    if profile in (BRR_PROFILE, INSTAGRAM_ENTRY_PROFILE) or profile in VIDEO_PROFILES:
        contract = binding.get("expected_execution_contract")
        dated = f"CME_MINI:{contract}"
        if dated not in tickers:
            label = "BRR" if profile == BRR_PROFILE else profile
            raise PanelError(f"{label} requires the exact dated execution contract in its signal binding")
        tickers = {dated}
    return profile, tickers, interval
