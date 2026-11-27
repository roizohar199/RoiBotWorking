"""Read one composite chart frame without changing the seven source protocols."""

import struct
import re

import numpy as np

from live_signal_panel import BRR_PROFILE, OB_PROFILE, VIDEO_PROFILES, PanelDecoder, PanelError


COLUMNS, ROWS = 36, 43
TILE_COLUMNS, TILE_ROWS = 16, 13
SLOTS = {"lh-1-5-15": (1, 1), OB_PROFILE: (19, 1), BRR_PROFILE: (1, 15),
         "q24l": (19, 15), **dict.fromkeys(VIDEO_PROFILES, (1, 29)), "london": (19, 29)}
GRAY_LEVELS = (12, 90, 165, 245)
OFFSETS = np.array([.25, .5, .75])


class CubeAbsent(PanelError):
    """The screenshot has no frame with the shared minute-cube signature."""


class CubeSlotUnavailable(PanelError):
    """A slot has missing or covered cells."""


def _sample_axis(origin, extent, cells):
    return np.floor(origin + (np.asarray(cells)[:, None] + OFFSETS) * extent).astype(int)


def _pixels(image, xs, ys):
    return image[ys[:, None, :, None], xs[None, :, None, :]]


def _gray_masks(pixels):
    for gray in GRAY_LEVELS:
        matches = ((pixels >= max(0, gray - 22)) & (pixels <= min(255, gray + 22))).all(axis=-1)
        yield matches.sum(axis=(2, 3)) >= 6


def locate_cube(image):
    if image.ndim != 3 or image.shape[2] < 3:
        raise PanelError("Invalid minute-cube capture")
    mask, candidates = PanelDecoder._candidate_bounds(image, COLUMNS, min_width=COLUMNS * 4, min_height=ROWS * 4)
    matches = []
    for left, top, right, bottom in candidates:
        dx, dy = (right - left) / COLUMNS, (bottom - top) / ROWS
        if min(dx, dy) < 4:
            continue
        xs = _sample_axis(left, dx, range(COLUMNS))
        ys = _sample_axis(top, dy, range(ROWS))
        border = _pixels(mask, xs, ys).sum(axis=(2, 3)) >= 6
        if not (border[0].all() and border[-1].all() and border[:, 0].all() and border[:, -1].all()):
            continue
        _, mid1, mid2, _ = _gray_masks(_pixels(image[:, :, :3], xs[17:19], ys[1:3]))
        if not (mid1[0, 0] and mid1[1, 1] and mid2[0, 1] and mid2[1, 0]):
            continue
        bounds = left, top, right, bottom
        if not any(all(abs(comp - earlier) <= 1 for comp, earlier in zip(bounds, other)) for other in matches):
            matches.append(bounds)
    if not matches:
        raise CubeAbsent("No complete shared minute cube is visible")
    if len(matches) != 1:
        raise PanelError("Multiple shared minute cubes are visible")
    return matches[0]


def read_slot(image, bounds, route):
    left, top, right, bottom = bounds
    x0, y0 = SLOTS[route]
    xs = _sample_axis(left, (right - left) / COLUMNS, range(x0, x0 + TILE_COLUMNS))
    ys = _sample_axis(top, (bottom - top) / ROWS, range(y0, y0 + TILE_ROWS))
    masks = tuple(_gray_masks(_pixels(image[:, :, :3], xs, ys)))
    if not np.logical_or.reduce(masks).all():
        raise CubeSlotUnavailable(f"Shared minute cube slot for {route} is covered or missing")
    pairs = np.argmax(masks, axis=0).reshape(-1, 4).astype(np.uint8)
    return (pairs[:, 0] << 6 | pairs[:, 1] << 4 | pairs[:, 2] << 2 | pairs[:, 3]).tobytes()


class MinuteRouteDecoder:
    def __init__(self, route, legacy, *, require_cube=False):
        self.route = route
        self.legacy = legacy
        self.require_cube = require_cube
        self.bounds = None

    def decode(self, image):
        self.bounds = None
        try:
            bounds = locate_cube(image)
            data = read_slot(image, bounds, self.route)
            if self.route in VIDEO_PROFILES and data == data[:1] * len(data):
                raise CubeSlotUnavailable(f"Shared minute cube slot for {self.route} has no payload")
        except (CubeAbsent, CubeSlotUnavailable) as error:
            # The three research routes can share their own checksum-verified
            # panel while the other routes continue to use the composite.
            if self.route not in VIDEO_PROFILES and (self.require_cube or isinstance(error, CubeSlotUnavailable)):
                raise
            packet = self.legacy.decode(image)
            self.bounds = self.legacy.bounds
            return packet
        packet = self.legacy.unpack_wire(data)
        if packet.profile != self.legacy.profile:
            raise PanelError(f"Wrong strategy in shared minute cube slot {self.route}")
        self.bounds = bounds
        return packet


def q24l_words(image, ticker):
    """Verify the optical ticker, then return the unchanged native Q24L words."""
    packed, *tail = struct.unpack(">13I", read_slot(image, locate_cube(image), "q24l"))
    contract_code, schema = divmod(packed, 1 << 16)
    if ticker == "CME_MINI:NQ1!":
        expected = 1
    elif dated := re.fullmatch(r"CME_MINI:MNQ([HMUZ])20(\d{2})", ticker or ""):
        expected = 0x2000 + int(dated[2]) * 4 + "HMUZ".index(dated[1])
    else:
        raise PanelError("Q24L shared minute cube has no configured source ticker")
    if contract_code != expected:
        raise PanelError("Q24L shared minute cube contract differs from the configured chart")
    return (schema, *tail)


def capture_q24l_words(profile, bounds):
    """Capture the exact Chart #1 rectangle that the Q24L worker just verified."""
    import mss
    from analysis.q24l_kquant.q24l_forward_source import SourceError

    left, top, right, bottom = bounds
    region = {"left": left, "top": top, "width": right - left, "height": bottom - top}
    try:
        with mss.MSS() as screen:
            return q24l_words(np.asarray(screen.grab(region)), profile.ticker)
    except (PanelError, OSError, getattr(mss, "ScreenShotError", OSError)) as error:
        raise SourceError(str(error)) from error
