"""
NQ triangle bot - screen based, no API.
Detects a new configured SELL/BUY triangle on the chart and clicks Sell/Buy.
Run on a DEMO account first.

Install:  pip install mss pyautogui numpy keyboard uiautomation
One-click mode: enable One-click in TradingView and select the preset on chart buttons.
Setup:    python nq_triangle_bot.py calibrate   (F8 positions only in one-click mode)
Buttons:  python nq_triangle_bot.py calibrate-buttons (two F8 presses, no clicks)
Colours:  python nq_triangle_bot.py calibrate-colors (two F8 presses, keeps area/buttons)
Run:      python nq_triangle_bot.py run          (ESC = emergency stop)
Test:     python nq_triangle_bot.py test         (detect only, no clicks)
Account:  python nq_triangle_bot.py check-position (read only; keep Positions open)
OB setup: python nq_triangle_bot.py init-ob
OB mode:  add --indicator ob-circles to calibration, TEST and RUN commands
Both:     python nq_triangle_bot.py test --indicator both (one shared account guard)
Area only: python nq_triangle_bot.py calibrate-region (preserves colours and buttons)
Optional ticket mode (use_ticket=true):
          python nq_triangle_bot.py calibrate-ticket (manual F8, no order clicks)
          python nq_triangle_bot.py check-ticket     (reads ticket markers, no clicks)
"""
import sys, time, json, os
import argparse
import colorsys
import struct
import uuid
import zlib
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import date
from pathlib import Path
import numpy as np
import mss
import pyautogui
import keyboard
from signal_tracker import Marker, MarkerTracker, choose_signal, find_markers
from live_signal_panel import (BRR_PROFILE, INSTAGRAM_ENTRY_PROFILE, OB_PROFILE, PROFILES, VIDEO_PROFILES, PanelDecoder, PanelError,
                               LiveSignalTracker, panel_binding)
from bot_journal import RunJournal
from bot_launcher import (LONDON_OBSERVATION, LONDON_TRADING, SCALPING_STRATEGY_ALIASES, SCALPING_STRATEGY_GROUPS,
                          SCALPING_STRATEGY_LABELS)
from brr_broker import BrrBrokerError
from ib3c_forward_paper import (FORWARD_ARMS, FORWARD_INSTRUMENTS, FORWARD_MAX_CONTRACTS,
                                forward_execution_binding, forward_window, israel_time, observe_breakout)
from ib3c_paper_stop import Ib3cPaperStop
from minute_signal_cube import SLOTS as MINUTE_CUBE_SLOTS, MinuteRouteDecoder, capture_q24l_words
from paper_strategy_handoff import (PAPER_BROKER, Q24L_JOURNAL_DIR, PaperStrategyHandoffBlocked,
                                    assert_no_q24l_paper_reservation, paper_account_key)
from post_entry_verification import verify_post_entry
from position_guard import (MAX_FLAT_READ_GAP, ORDER_ACK_TIMEOUT, AccountMonitor, BotInstanceLock, EntryDispatchBlocked, OrderAcknowledgment,
                            PositionGate as TradingViewPositionGate, account_allowed,
                            configuration_errors, signal_scan_region, tradovate_execution_alias)

CFG_FILE = str(Path(__file__).resolve().with_name("nq_bot_config.json"))
OB_CFG_FILE = str(Path(__file__).resolve().with_name("nq_bot_config.ob-circles.json"))
INDICATOR = "triangles"
SCREEN_CAPTURE_ERROR = getattr(mss, "ScreenShotError", OSError)
pyautogui.PAUSE = 0          # no artificial delay between actions
pyautogui.FAILSAFE = True    # mouse to top-left corner = abort

DEFAULTS = {
    "fill_bracket_ticks": None,
    "region": None,          # {"left","top","width","height"} around the LAST candle(s)
    "red_rgb": None,         # sampled colour of the red triangle
    "green_rgb": None,       # sampled colour of the green triangle
    "tolerance": 25,         # per-channel colour tolerance
    "min_pixels": 12,        # min matching pixels to count as a triangle
    "buy_btn": None,         # [x, y] of the BUY / Long button
    "sell_btn": None,        # [x, y] of the SELL / Short button
    "use_ticket": False,     # False: one chart click; exits come from the TradingView preset
    "confirm_btn": None,     # [x, y] of the confirm button inside the order ticket
    "confirm_buy_rgb": None, # solid background sampled on the final BUY button
    "confirm_sell_rgb": None,# same screen point on the final SELL button
    "tp_toggle": None,       # centre of the TP switch, calibrated while ON
    "sl_toggle": None,       # centre of the SL switch, calibrated while ON
    "tp_enabled_rgb": None,
    "sl_enabled_rgb": None,
    "ticket_color_tolerance": 35, # allow small hover/background shade changes
    "ticket_timeout_ms": 1500,  # max wait for the ticket to appear (it is detected automatically)
    "ticket_settle_ms": 60,     # tiny pause after the ticket appears so it finishes rendering
    "fill_sltp": False,      # ticket mode only; ignored for one-click entries
    "tp_field": None,        # [x, y] of the Take Profit input in the order ticket
    "sl_field": None,        # [x, y] of the Stop Loss input in the order ticket
    "tp_value": "5",         # NQ: 5 points = 20 ticks = $100 (use the unit the field uses)
    "sl_value": "5",         # same for SL
    "cooldown_sec": 5,       # min seconds between two entries
    "poll_ms": 5,            # target capture-start interval (processing included)
    "scan_bound_chart": False, # automatically scan the bound 1-second price pane
    "signal_mode": "markers", # opt-in: live-panel uses timestamped Pine packets
    "position_guard": {},   # required bound account/page; unreadable = no entry
}


class PositionGate(TradingViewPositionGate):
    """Keep this runner from trading through an unresolved Q24L attempt."""

    _confirmed_handoff_account = None

    def _require_q24l_handoff(self, account, broker):
        # Each mutating runner holds BotInstanceLock throughout this scope.
        # A competing strategy cannot write ownership while the lock is held.
        if not account or self._confirmed_handoff_account != (account, broker):
            options = {} if broker == PAPER_BROKER else {"broker_name": broker}
            assert_no_q24l_paper_reservation(Q24L_JOURNAL_DIR, account, **options)
            self._confirmed_handoff_account = (account, broker)

    def observe(self, view):
        if (not self.dry and view.broker in (PAPER_BROKER, "Tradovate") and view.page_ok
                and (self.account is None or (self.account, self.broker) == (view.account, view.broker))
                and 0 <= self.clock() - view.observed_at <= 0.75
                and account_allowed(view.account, view.broker, self.cfg)):
            self._require_q24l_handoff(view.account, view.broker)
        return super().observe(view)

    def _save(self, phase):
        # Reset verifies the native scope independently and can reach this
        # write without calling observe first.
        if not self.dry and self.broker in (PAPER_BROKER, "Tradovate"):
            self._require_q24l_handoff(self.account, self.broker)
        return super()._save(phase)


def load():
    if not os.path.exists(CFG_FILE):
        return dict(DEFAULTS)
    with open(CFG_FILE) as f:
        cfg = {**DEFAULTS, **json.load(f)}
    # The CLI selects the detector; an edited file cannot silently switch it.
    cfg.update(indicator_profile=INDICATOR,
               signal_shape="circle" if INDICATOR == "ob-circles" else "triangle")
    return cfg


@contextmanager
def indicator_profile(name):
    """Select a separate calibration file while sharing account/instance locks."""
    global CFG_FILE, INDICATOR
    previous = CFG_FILE, INDICATOR
    try:
        INDICATOR = name
        if name == "ob-circles":
            CFG_FILE = OB_CFG_FILE
        yield
    finally:
        CFG_FILE, INDICATOR = previous


def init_ob_profile():
    """Copy local bindings once, without overwriting either calibration."""
    if not os.path.isfile(CFG_FILE):
        print("NOT CREATED: initialize the existing triangle configuration first.")
        return
    cfg = load()
    cfg.update(red_rgb=None, green_rgb=None, indicator_profile="ob-circles", signal_shape="circle")
    try:
        with open(OB_CFG_FILE, "x", encoding="utf-8") as stream:
            json.dump(cfg, stream, indent=2)
    except FileExistsError:
        print("OB profile already exists; all settings preserved.")
        return
    print("Created separate OB profile. Account/chart/buttons copied; circle colours require calibration.")
    print("Next: py nq_triangle_bot.py calibrate-colors --indicator ob-circles")


def save(cfg):
    with open(CFG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def command_hint(command):
    suffix = " --indicator ob-circles" if INDICATOR == "ob-circles" else ""
    return f"py nq_triangle_bot.py {command}{suffix}"


def countdown(msg, secs=0):
    # Consume the previous F8 hold, then sample this point immediately on the
    # NEXT press. A fixed post-press delay can let a moving candle leave it.
    while keyboard.is_pressed("f8"):
        time.sleep(0.01)
    print(f"\n{msg}\n  -> move the mouse there and press F8")
    keyboard.wait("f8")
    pos = pyautogui.position()
    print(f"  saved ({pos.x}, {pos.y})")
    return pos


def signal_color_errors(cfg):
    """Reject neutral samples and overlapping BUY/SELL colour tolerances."""
    errors = []
    colours = []
    for key, label in (("red_rgb", "SELL"), ("green_rgb", "BUY")):
        rgb = cfg.get(key)
        if (not isinstance(rgb, (list, tuple)) or len(rgb) != 3
                or any(not isinstance(value, int) or not 0 <= value <= 255 for value in rgb)):
            errors.append(f"{label}: missing or invalid RGB colour")
            continue
        colours.append(rgb)
        if max(rgb) < 80 or max(rgb) - min(rgb) < 60:
            errors.append(f"{label}: RGB {rgb} is dark/grey; sample the coloured marker, away from labels")
        if INDICATOR == "ob-circles":
            # Validate direction by hue, not the Pine source's exact RGB.
            # Chart rendering and user-selected colours can change channels;
            # detection must use the actual calibrated screen values.
            hue = colorsys.rgb_to_hsv(*(value / 255 for value in rgb))[0] * 360
            lower, upper = (15, 55) if key == "red_rgb" else (165, 205)
            if not lower <= hue <= upper:
                errors.append(f"{label}: sample an orange SELL circle or cyan BUY circle in the requested order")
    if len(colours) == 2 and all(abs(a - b) <= 2 * cfg["tolerance"]
                                 for a, b in zip(*colours)):
        errors.append("BUY and SELL colour ranges overlap; they cannot be distinguished reliably")
    return errors


def sample_signal_color(point):
    """Use the dominant coloured pixels near F8, ignoring a grey crosshair."""
    with mss.MSS() as capture:
        patch = np.asarray(capture.grab({"left": int(point.x) - 6, "top": int(point.y) - 6,
                                       "width": 13, "height": 13}))
    rgb = patch[:, :, 2::-1].reshape(-1, 3)
    saturated = rgb[(rgb.max(axis=1) >= 80) & (np.ptp(rgb, axis=1) >= 60)]
    if len(saturated) < 5:
        return None
    colours, counts = np.unique(saturated, axis=0, return_counts=True)
    index = int(counts.argmax())
    return colours[index].tolist() if counts[index] >= 5 else None


def read_signal_colors(cfg):
    sampled = dict(cfg)
    shape = "CIRCLE" if INDICATOR == "ob-circles" else "TRIANGLE"
    for key, label in (("red_rgb", "SELL (orange)"), ("green_rgb", "BUY (cyan)")):
        point = countdown(f"Hover over the CENTER of a {label} {shape}")
        colour = sample_signal_color(point)
        if colour is None:
            print(f"NOT SAVED: no clear coloured {shape.lower()} near the pointer; existing settings preserved.")
            return False
        sampled[key] = colour
        print(f"  {label} RGB: {colour}")
    errors = signal_color_errors(sampled)
    if errors:
        print("NOT SAVED:", "; ".join(errors))
        return False
    cfg.update(red_rgb=sampled["red_rgb"], green_rgb=sampled["green_rgb"])
    return True


def calibrate_colors():
    cfg = load()
    if read_signal_colors(cfg):
        save(cfg)
        print("Signal colours saved. Scan area, buttons and other settings preserved.")


def calibrate():
    cfg = load()
    # A new layout invalidates the separately calibrated ticket markers.
    for key in ("confirm_buy_rgb", "confirm_sell_rgb", "tp_toggle", "sl_toggle",
                "tp_enabled_rgb", "sl_enabled_rgb"):
        cfg[key] = None
    p1 = countdown("Hover over the TOP-LEFT corner of the scan area (right edge of the chart, around the last 2 candles)")
    p2 = countdown("Hover over the BOTTOM-RIGHT corner of the scan area")
    cfg["region"] = {
        "left": min(p1.x, p2.x), "top": min(p1.y, p2.y),
        "width": abs(p2.x - p1.x), "height": abs(p2.y - p1.y),
    }
    if not read_signal_colors(cfg):
        return
    pb = countdown("Hover over the BUY (long) button")
    cfg["buy_btn"] = [pb.x, pb.y]
    ps = countdown("Hover over the SELL (short) button")
    cfg["sell_btn"] = [ps.x, ps.y]
    if cfg["use_ticket"]:
        print("\nOpen the order ticket manually with One-click DISABLED. Do NOT submit an order.")
        print("Make sure the Take Profit and Stop Loss rows are enabled/ticked.")
        pt = countdown("Hover over the TAKE PROFIT input field in the ticket", 10)
        cfg["tp_field"] = [pt.x, pt.y]
        pl = countdown("Hover over the STOP LOSS input field in the ticket")
        cfg["sl_field"] = [pl.x, pl.y]
        pc = countdown("Hover over the final confirm (Buy) button inside the ticket")
        cfg["confirm_btn"] = [pc.x, pc.y]
        print("\nClose the ticket without sending the order. Next: " + command_hint("calibrate-ticket"))
        print("tp_value/sl_value must match the ticket's input units.")
    else:
        print("\nOne-click mode: no ticket calibration or field filling is used.")
        print("Select the desired TP/SL preset in TradingView on the chart Buy/Sell buttons.")
    warn = signal_color_errors(cfg)
    r = cfg["region"]
    if r["width"] < 20 or r["height"] < 20:
        warn.append("scan region is very small - it should cover the last candle(s), roughly 60x200 px or more")
    if abs(cfg["buy_btn"][0] - cfg["sell_btn"][0]) > 400 or abs(cfg["buy_btn"][1] - cfg["sell_btn"][1]) > 400:
        warn.append("Buy and Sell buttons are far apart - usually they are next to each other on the chart")
    if cfg["use_ticket"] and abs(cfg["tp_field"][1] - cfg["sl_field"][1]) > 400:
        warn.append("TP and SL fields are far apart - they should be in the same order ticket")
    if warn:
        print("\nNOT SAVED - invalid calibration; previous settings preserved:")
        for w in warn:
            print("  -", w)
        return
    else:
        print("\nCalibration looks reasonable. Now run: " + command_hint("test"))
    save(cfg)
    print("\nSaved to", CFG_FILE)


def calibrate_region():
    """Update only the screen scan area; never open or submit an order."""
    cfg = load()
    print("Region-only calibration: colours and order fields are preserved.")
    print("Use a narrow vertical strip around the LAST candle(s), including signal width.")
    print("Exclude old signals, chart labels, buttons and the price scale.")
    p1 = countdown("Hover over the TOP-LEFT corner of the scan area")
    p2 = countdown("Hover over the BOTTOM-RIGHT corner of the scan area")
    region = {
        "left": min(p1.x, p2.x), "top": min(p1.y, p2.y),
        "width": abs(p2.x - p1.x), "height": abs(p2.y - p1.y),
    }
    if not 20 <= region["width"] <= 120 or region["height"] < 100:
        print("NOT SAVED: use a strip 20-120 pixels wide and at least 100 pixels tall.")
        print("Received:", json.dumps(region))
        print("Run calibrate-region again. Existing settings were preserved.")
        return
    cfg["region"] = region
    cfg["scan_bound_chart"] = False
    save(cfg)
    print("Saved scan area:", json.dumps(region))
    print("Next: " + command_hint("test") + " (no clicks). ESC stops the test.")


def calibrate_buttons():
    """Recalibrate only chart Buy/Sell coordinates using manual F8 presses."""
    cfg = load()
    print("Show the chart buttons with the desired preset selected.")
    print("HOVER ONLY and press F8. Do NOT click Buy/Sell while One-click is enabled.")
    buy = countdown("Hover over the CENTRE of the chart BUY button")
    sell = countdown("Hover over the CENTRE of the chart SELL button")
    distance = abs(buy.x - sell.x) + abs(buy.y - sell.y)
    if distance < 20 or max(abs(buy.x - sell.x), abs(buy.y - sell.y)) > 400:
        print("NOT SAVED: chart Buy/Sell points should be distinct and near each other.")
        return
    cfg["buy_btn"] = [buy.x, buy.y]
    cfg["sell_btn"] = [sell.x, sell.y]
    save(cfg)
    print("Chart buttons saved. Scan area, colours and other settings were preserved.")


def count_color(img, rgb, tol):
    # img is BGRA from mss
    b, g, r = img[:, :, 0].astype(int), img[:, :, 1].astype(int), img[:, :, 2].astype(int)
    m = (abs(r - rgb[0]) <= tol) & (abs(g - rgb[1]) <= tol) & (abs(b - rgb[2]) <= tol)
    return int(m.sum())


def px(x, y):
    with mss.MSS() as s:
        a = np.array(s.grab({"left": int(x), "top": int(y), "width": 1, "height": 1}))
    return int(a[0, 0, 2]), int(a[0, 0, 1]), int(a[0, 0, 0])


def log(msg):
    print(time.strftime("%H:%M:%S"), f"{time.time() % 1:.3f}"[1:], msg, flush=True)


def save_test_observation(img, cfg, markers, selected, messages, slot, folder=None):
    """Save already-captured TEST pixels locally, never take another screenshot.

    Keep one baseline and a ring of 20 observations. This runs only in TEST,
    after the decision, and adds no disk I/O to live entry handling.
    """
    folder = Path(folder) if folder is not None else Path(__file__).with_name("nq_bot_diagnostics")
    profile = cfg.get("indicator_profile")
    if profile in ("ob-circles", "lh-1-5-15", OB_PROFILE):
        folder = folder / profile
    folder.mkdir(parents=True, exist_ok=True)
    stem = "baseline" if slot == 0 else f"observation-{(slot - 1) % 20:02d}"
    height, width = img.shape[:2]
    rgb = img[:, :, 2::-1]
    scanlines = b"".join(b"\x00" + row.tobytes() for row in rgb)

    def chunk(kind, payload):
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff))

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(scanlines)) + chunk(b"IEND", b""))
    path = folder / f"{stem}.png"
    path.write_bytes(png)
    metadata = {"observed_unix": time.time(), "scan_region": cfg["region"],
                "sell_rgb": cfg["red_rgb"], "buy_rgb": cfg["green_rgb"],
                "indicator_profile": cfg.get("indicator_profile", "triangles"),
                "signal_shape": cfg.get("signal_shape", "triangle"),
                "visible_triangles": [vars(marker) for marker in markers],
                "selected": vars(selected) if selected is not None else None,
                "messages": messages}
    if cfg.get("signal_shape") == "circle":
        metadata["visible_circles"] = metadata.pop("visible_triangles")
    path.with_suffix(".json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return str(path)


def ticket_required(cfg):
    keys = ["confirm_btn", "confirm_buy_rgb", "confirm_sell_rgb"]
    if cfg["fill_sltp"]:
        keys += ["tp_field", "sl_field", "tp_toggle", "sl_toggle",
                 "tp_enabled_rgb", "sl_enabled_rgb"]
    return keys


def ticket_matches(cfg, side):
    """Check calibrated visual markers, not order execution or input values."""
    if any(not cfg.get(key) for key in ticket_required(cfg)):
        return False
    markers = [(cfg["confirm_btn"], cfg[f"confirm_{side}_rgb"])]
    if cfg["fill_sltp"]:
        markers += [(cfg["tp_toggle"], cfg["tp_enabled_rgb"]),
                    (cfg["sl_toggle"], cfg["sl_enabled_rgb"])]
    tolerance = cfg["ticket_color_tolerance"]
    return all(max(abs(a - b) for a, b in zip(px(*point), expected)) <= tolerance
               for point, expected in markers)


def calibrate_ticket():
    """Only observe manually selected positions; never click a trading control."""
    cfg = load()
    print("Open the Paper Trading MARKET ticket manually with the preset applied.")
    print("Set Units=1, TP=20 ticks and SL=20 ticks. Both switches must be ON.")
    print("Keep the same window position/size. NEVER click the final Buy/Sell button.")
    for name, label in (("tp", "TAKE PROFIT"), ("sl", "STOP LOSS")):
        point = countdown(f"Hover over the CENTRE of the {label} switch while it is ON")
        colour = list(px(point.x, point.y))
        if max(colour) < 180:
            print("NOT SAVED: switch sample is too dark; enable it and try again.")
            return
        cfg[f"{name}_toggle"] = [point.x, point.y]
        cfg[f"{name}_enabled_rgb"] = colour
    for name, label in (("tp", "TAKE PROFIT"), ("sl", "STOP LOSS")):
        point = countdown(f"Hover INSIDE the LEFT {label} numeric input (ticks)")
        cfg[f"{name}_field"] = [point.x, point.y]
    point = countdown("Select BUY at the TOP of the ticket, then hover on a plain BLUE part of the BOTTOM confirmation button, away from text")
    cfg["confirm_btn"] = [point.x, point.y]
    cfg["confirm_buy_rgb"] = list(px(point.x, point.y))
    countdown("Select SELL at the TOP of the ticket, then hover on the SAME plain part of the BOTTOM confirmation button (now RED)")
    cfg["confirm_sell_rgb"] = list(px(*cfg["confirm_btn"]))
    buy, sell = cfg["confirm_buy_rgb"], cfg["confirm_sell_rgb"]
    if not (buy[2] > max(buy[0], buy[1]) + 40 and
            sell[0] > max(sell[1], sell[2]) + 40):
        print("NOT SAVED: expected BLUE Buy / RED Sell button backgrounds. Try again, away from text.")
        return
    # The SELL side is still open at the end of this manual calibration.
    if not ticket_matches(cfg, "sell"):
        print("NOT SAVED: ticket markers do not match; keep both switches ON and the layout fixed.")
        return
    save(cfg)
    print("Ticket calibration saved. Next: " + command_hint("check-ticket"))
    print("No order was clicked. Detection colours, scan area and chart buttons were preserved.")


def check_ticket():
    """Read-only check of a ticket the user has already opened."""
    cfg = load()
    missing = [key for key in ticket_required(cfg) if not cfg.get(key)]
    if missing:
        print("Missing ticket calibration:", ", ".join(missing))
        print("Run: " + command_hint("calibrate-ticket"))
        return
    for side in ("buy", "sell"):
        if ticket_matches(cfg, side):
            print(f"PASS: {side.upper()} button and enabled TP/SL markers match. No clicks.")
            print("This checks visual markers only. Verify Paper Trading, quantity and tick values yourself.")
            return
    print("FAIL: ticket markers do not match. No clicks. Keep run stopped.")
    print("Confirm point:", cfg["confirm_btn"], "actual RGB:", px(*cfg["confirm_btn"]))
    if cfg["fill_sltp"]:
        for name in ("tp", "sl"):
            print(name.upper(), "switch actual RGB:", px(*cfg[f"{name}_toggle"]),
                  "expected ON:", cfg[f"{name}_enabled_rgb"])


def _enter_unchecked(cfg, side, signal_seen_at=None, before_confirm=None, before_order_click=None):
    """Click the chart once, or handle a calibrated ticket when use_ticket is True."""
    mod = "command" if sys.platform == "darwin" else "ctrl"
    t0 = time.monotonic()
    use_ticket = cfg["use_ticket"]
    if use_ticket:
        if any(not cfg.get(key) for key in ticket_required(cfg)):
            log("ABORT: run calibrate-ticket first; no chart button was clicked")
            return False
        if ticket_matches(cfg, "buy") or ticket_matches(cfg, "sell"):
            log("ABORT: a recognized order ticket is already open; close it before run")
            return False
    if not cfg.get("ignore_global_escape") and keyboard.is_pressed("esc"):
        return False
    if not use_ticket and before_order_click is not None:
        before_order_click()
    # 1) click the chart: immediate order in one-click mode, otherwise open a ticket.
    pyautogui.click(*(cfg["buy_btn"] if side == "buy" else cfg["sell_btn"]))
    if not use_ticket:
        clicked_at = time.monotonic()
        observed = (f"; first observation to click {(clicked_at - signal_seen_at) * 1000:.1f}ms"
                    if signal_seen_at is not None else "")
        log(f"{side.upper()} chart button clicked once in {clicked_at - t0:.3f}s{observed}; "
            "waiting for order evidence from the account")
        return True
    # 2) require the correct side's button AND enabled TP/SL switch markers.
    deadline = time.monotonic() + cfg["ticket_timeout_ms"] / 1000
    while not ticket_matches(cfg, side):
        if keyboard.is_pressed("esc"):
            log("ABORT: ESC pressed; confirmation was not clicked")
            return False
        if time.monotonic() > deadline:
            log("ABORT: ticket was NOT RECOGNIZED at calibrated positions, or TP/SL are OFF; confirmation was not clicked")
            return False
        time.sleep(0.01)
    time.sleep(cfg["ticket_settle_ms"] / 1000)
    # 2) fill TP / SL ($100 each)
    if cfg["fill_sltp"]:
        for field, val in ((cfg["tp_field"], cfg["tp_value"]), (cfg["sl_field"], cfg["sl_value"])):
            if keyboard.is_pressed("esc") or not ticket_matches(cfg, side):
                log("ABORT: ticket changed or ESC pressed; confirmation was not clicked")
                return False
            pyautogui.click(*field)
            pyautogui.hotkey(mod, "a")
            pyautogui.write(str(val), interval=0)
        pyautogui.press("tab")
    # 3) confirm
    if keyboard.is_pressed("esc") or not ticket_matches(cfg, side):
        log("ABORT: ticket changed or TP/SL are OFF; confirmation was not clicked")
        return False
    if before_confirm is not None and not before_confirm():
        log("ABORT: account is no longer verified flat; confirmation was not clicked")
        return False
    if before_order_click is not None:
        before_order_click()
    pyautogui.click(*cfg["confirm_btn"])
    log(f"{side.upper()} confirmation clicked after filling SL={cfg['sl_value']} TP={cfg['tp_value']} in {time.monotonic() - t0:.2f}s; execution not verified")
    return True


def enter(cfg, side, signal_seen_at=None, guard=None, signal_check=None, *, ticket_signal_check=None,
          expected_quantity=None):
    """All RUN entries must reserve a verified-flat account before any click."""
    if guard is None:
        log("ABORT: position guard is required; no click")
        return False
    if not cfg.get("ignore_global_escape") and keyboard.is_pressed("esc"):
        return False
    source_options = ({"source_profile": cfg["active_signal_profile"],
                       "source_bounds": cfg["active_signal_bounds"]}
                      if cfg.get("active_signal_profile") else {})
    if signal_check is not None:
        source_options["before_reserve"] = signal_check
    if ticket_signal_check is not None:
        source_options["before_market_ticket_dispatch"] = ticket_signal_check
    if expected_quantity is not None:
        source_options["expected_quantity"] = expected_quantity
    if not guard.claim(**source_options):
        log(guard.reason + "; signal discarded")
        return None
    # An attempted dispatch or an exception keeps the durable reservation.
    native_ticket = cfg.get("position_guard", {}).get("tradovate_market_ticket") is True
    try:
        if native_ticket:
            from tradovate_market_ticket import submit_tradovate_market

            success = submit_tradovate_market(cfg, side, guard)
        else:
            success = _enter_unchecked(guard.entry_config(cfg), side, signal_seen_at, before_confirm=guard.still_flat,
                                       before_order_click=guard.mark_order_dispatch)
    except EntryDispatchBlocked:
        log(guard.reason + "; signal discarded")
        return None
    if not success:
        guard.cancel_undispatched_claim()
        if native_ticket:
            return None
    return success


class PendingOrderCheck:
    """Continue scanning while waiting for read-only post-click evidence."""
    def __init__(self, side, fields, clicked_at):
        self.side, self.fields, self.clicked_at = side, fields, clicked_at
        self.timeout_reported = False

    def poll(self, acknowledgment, journal, now):
        if isinstance(acknowledgment, OrderAcknowledgment):
            view = acknowledgment.view
            journal.record("order_acknowledged", side=self.side, evidence=acknowledgment.source,
                           observed_at=view.observed_at, account_type=view.account_type, broker=view.broker,
                           position=view.position, working_orders=view.working_orders,
                           after_timeout=self.timeout_reported, **self.fields)
            log(f"ORDER ACKNOWLEDGED: {self.side.upper()} — {acknowledgment.source}")
            return True
        if not self.timeout_reported and now - self.clicked_at >= ORDER_ACK_TIMEOUT:
            self.report_unverified(journal, "acknowledgment_timeout")
            log("ORDER UNVERIFIED: no fresh account evidence after click. Further entries blocked; check Orders/Positions.")
        return False

    def report_unverified(self, journal, reason):
        journal.record("order_unverified", side=self.side, reason=reason, **self.fields)
        self.timeout_reported = True


class PostEntryCheck:
    """Correlate a reserved entry with a priced position and its native exits."""
    WINDOW = 8.0
    RETRYABLE_PAPER_REANCHOR = {
        "PAPER_POSITION_CHANGED", "POSITION_EDITOR_BUTTON_UNVERIFIED", "POSITION_EDITOR_UNVERIFIED",
        "POSITION_EDITOR_TARGET_READBACK_MISMATCH", "POSITION_EDITOR_PRICE_READBACK_MISMATCH",
        "POSITION_EDITOR_CONFIRM_UNAVAILABLE", "POSITION_EDITOR_UIA_DISCOVER_PANEL_COMERROR",
        "POSITION_EDITOR_UIA_DISCOVER_EDITOR_COMERROR", "PAPER_INITIAL_BRACKET_WINDOW_UNVERIFIED",
    }

    def __init__(self, side, fields, baseline, dispatched_at, bracket_ticks=None, *,
                 dynamic_paper_stop=False, fill_relative_paper=False, selected_tradovate=False,
                 lh_dynamic_stop=False):
        self.side, self.fields, self.baseline = side, fields, baseline
        self.dispatched_at = dispatched_at
        self.deadline = dispatched_at + (15.0 if bracket_ticks is not None else self.WINDOW)
        self.distances = ({"expected_tp_ticks": bracket_ticks["take_profit"],
                           "expected_sl_ticks": bracket_ticks["stop_loss"]} if bracket_ticks is not None else {})
        self.amendment = None
        self.amendment_attempts = 0
        self.latest = None
        self.last_observed = dispatched_at
        self.next_inspection = dispatched_at
        self.finished = False
        self.dynamic_paper_stop = dynamic_paper_stop
        self.lh_dynamic_stop = lh_dynamic_stop
        self.selected_tradovate = selected_tradovate and baseline.broker == "Tradovate"
        self.initial_paper_bracket = ((dynamic_paper_stop or fill_relative_paper) and bracket_ticks is not None
                                      and baseline.broker == "Paper Trading" and baseline.account_type == "paper")
        self.pause_on_paper_mismatch = fill_relative_paper and self.initial_paper_bracket
        self.paper_bracket_mismatch = None
        self.paper_route_pause = None
        self.paper_stop = None
        self.paper_entry_quotes = []
        self.flat_after_fill = 0

    def matches(self, view, now):
        return (view.page_ok and (view.broker, view.account) == (self.baseline.broker, self.baseline.account)
                and self.last_observed < view.observed_at <= min(self.deadline, now)
                and (not self.initial_paper_bracket or view.account_type == "paper" and view.foreground
                     and view.execution_contract == self.baseline.execution_contract)
                and (not self.selected_tradovate
                     or view.foreground and view.execution_contract == self.baseline.execution_contract)
                and (self.baseline.account_type != "tradovate_demo"
                     or (view.broker_environment, view.broker_account_origin) == ("DEMO", "INDEPENDENT_DEMO")))

    def evaluate(self, view):
        broker = self.baseline.broker
        return verify_post_entry(view.position_evidence if view else None,
                                 view.working_order_evidence if view else None,
                                 contract=self.baseline.execution_contract, side=self.side,
                                 quantity=self.baseline.quantity, broker=broker,
                                 contract_alias=tradovate_execution_alias(self.baseline.execution_contract)
                                 if broker == "Tradovate" else None,
                                 allow_paper_reanchor=self.initial_paper_bracket, **self.distances)

    def _seed_paper_stop(self, proof, verified, journal):
        stop = Ib3cPaperStop(proof, verified, self.dispatched_at, self.fields)
        for quote_view, read_at, _ in self.paper_entry_quotes:
            stop.observe_price(quote_view, journal, read_at)
        return stop

    def _finish_verified(self, proof, verified, monitor, journal, now):
        self.latest = (proof, verified)
        self.finish(journal, "verified")
        if proof.broker != PAPER_BROKER and not self.selected_tradovate:
            return True
        if self.lh_dynamic_stop and verified.distances_match is True:
            self.paper_stop = Ib3cPaperStop(proof, verified, now, self.fields, journal_prefix="lh_dynamic_stop")
            journal.record("lh_dynamic_stop_started", side=self.side, started_at=now,
                           **verified.journal_fields(), **self.fields)
            return False
        if not self.dynamic_paper_stop:
            return True
        self.paper_stop = self._seed_paper_stop(proof, verified, journal)
        self.paper_entry_quotes.clear()
        return self.paper_stop.poll(proof, monitor, journal, now)

    def _remember_evidence(self, view, evidence):
        if self.pause_on_paper_mismatch and evidence.distances_match is False:
            self.paper_bracket_mismatch = evidence
        if (self.latest is not None and self.latest[1].position == evidence.position
                and self.latest[1].target is not None and evidence.target is None):
            # A later Positions-only sample cannot erase the working IDs
            # already captured for the identical position and price levels.
            return
        self.latest = (view, evidence)

    def _align(self, proof, verified, monitor, journal, now):
        journal.record("post_entry_bracket_before_reanchor", side=self.side,
                       observed_at=proof.observed_at, **verified.journal_fields(), **self.fields)
        if (self.baseline.broker == "Tradovate" and not self.selected_tradovate
                and self.baseline.account_type != "tradovate_demo"):
            self.amendment = "TRADOVATE_INDEPENDENT_DEMO_REQUIRED"
            return self.finish(journal, "distance_mismatch")
        if self.baseline.broker not in ("Paper Trading", "Tradovate"):
            self.amendment = "BRACKET_EDITOR_UNAVAILABLE"
            return self.finish(journal, "distance_mismatch")
        plan = verified.plan
        self.amendment_attempts += 1
        options = {"timeout": min(4.0, self.deadline - now)} if self.initial_paper_bracket else {}
        self.amendment = monitor.amend_working_protection(proof, plan, **options)
        now = time.monotonic()
        journal.record("post_entry_bracket_reanchor", side=self.side, amendment=self.amendment,
                       requested_take_profit=str(plan.take_profit), requested_stop_loss=str(plan.stop_loss),
                       **self.fields)
        if self.baseline.broker == "Tradovate" or self.amendment in Ib3cPaperStop.PENDING_RESULTS:
            self.last_observed = now
            self.deadline = now + self.WINDOW
            if self.initial_paper_bracket and self.amendment == "SUBMITTED":
                self.next_inspection = now
            return False
        if (self.initial_paper_bracket and self.amendment_attempts < 3 and now < self.deadline
                and self.amendment.partition(":")[0] in self.RETRYABLE_PAPER_REANCHOR):
            self.next_inspection = now + .15
            return False
        return self.finish(journal, "reanchor_not_confirmed")

    def poll(self, view, monitor, journal, now):
        if self.finished:
            return self.paper_stop is None or self.paper_stop.poll(view, monitor, journal, now)
        if self.matches(view, now):
            self.last_observed = view.observed_at
            evidence = self.evaluate(view)
            if self.initial_paper_bracket and self.latest is not None:
                self.flat_after_fill = self.flat_after_fill + 1 if (
                    view.position == "flat" and view.working_orders == 0) else 0
                if self.flat_after_fill >= 2:
                    return self.finish(journal, "position_closed_before_verification")
            if evidence.position is not None:
                quote, quote_at = Ib3cPaperStop.quote(view)
                if (self.dynamic_paper_stop and view.foreground and quote and quote_at is not None
                        and self.dispatched_at <= quote_at <= now
                        and now - quote_at <= Ib3cPaperStop.QUOTE_MAX_AGE
                        and (not self.paper_entry_quotes
                             or self.paper_entry_quotes[-1][2] < quote_at)):
                    self.paper_entry_quotes.append((view, now, quote_at))
                self._remember_evidence(view, evidence)
                may_inspect = now >= self.next_inspection
                proof, verified = view, evidence
                if (view.position == "open"
                        and (view.broker == "Tradovate" or view.working_orders == 2
                             or self.initial_paper_bracket and view.foreground)
                        and evidence.reason == "TWO_WORKING_EXIT_ORDERS_REQUIRED"
                        and may_inspect and now < self.deadline):
                    proof = monitor.verify_working_protection(view, timeout=min(3.0, self.deadline - now))
                    now = time.monotonic()
                    self.next_inspection = now + .25
                    if proof is not None and self.matches(proof, now):
                        self.last_observed = proof.observed_at
                        verified = self.evaluate(proof)
                        self._remember_evidence(proof, verified)
                    else:
                        proof, verified = view, evidence
                if verified.status == "FILLED_PROTECTED":
                    return self._finish_verified(proof, verified, monitor, journal, now)
                retry_paper = (self.initial_paper_bracket and self.amendment is not None
                               and self.amendment.partition(":")[0] in self.RETRYABLE_PAPER_REANCHOR
                               and self.amendment_attempts < 3 and may_inspect)
                if (verified.status == "FILLED_PROTECTED_DISTANCE_MISMATCH" and now < self.deadline
                        and (self.amendment is None or retry_paper)):
                    return self._align(proof, verified, monitor, journal, now)
        if not self.baseline.execution_contract:
            return self.finish(journal, "execution_contract_unavailable_at_dispatch")
        if now >= self.deadline:
            return self.finish(journal, "observation_timeout")
        return False

    def finish(self, journal, outcome):
        if self.finished:
            return True
        view, evidence = self.latest or (None, self.evaluate(None))
        initial_fields = {
            "initial_bracket_verified": outcome == "verified" and evidence.status == "FILLED_PROTECTED",
            "take_profit_status": evidence.target.status if evidence.target else None,
            "stop_loss_status": evidence.stop.status if evidence.stop else None,
        } if self.initial_paper_bracket else {}
        journal.record("post_entry_verification", side=self.side, outcome=outcome,
                       dispatched_at=self.dispatched_at, observed_at=view.observed_at if view else None,
                       broker=self.baseline.broker, account_type=self.baseline.account_type,
                       expected_contract=self.baseline.execution_contract,
                       working_orders=view.working_orders if view else None,
                       amendment=self.amendment,
                       **evidence.journal_fields(), **initial_fields, **self.fields)
        if outcome != "verified" and self.paper_bracket_mismatch is not None:
            self.paper_route_pause = dict(self.paper_bracket_mismatch.journal_fields(),
                                          outcome=outcome, amendment=self.amendment)
        self.finished = True
        if evidence.status == "FILLED_PROTECTED":
            p = evidence.position
            log(f"FILL AND EXITS VERIFIED: {p.contract} {self.side.upper()} {p.quantity} @ {p.fill_price}; TP {p.take_profit}, SL {p.stop_loss}")
        else:
            log(f"POST-ENTRY UNVERIFIED: {outcome}; {evidence.reason}. Check Positions and Orders.")
        return True


@contextmanager
def position_session(cfg, dry, reset_on_start=False):
    # Keep the same OS lock across reset AND the ensuing run. TEST reset is
    # simulated but also excludes RUN so its observations stay reviewable.
    with (nullcontext() if dry and not reset_on_start else BotInstanceLock()):
        with AccountMonitor(cfg) as monitor:
            if reset_on_start:
                print("STARTUP RESET: verifying FLAT, zero orders and quantity 1 on the selected TradingView session. "
                      "Retrying temporary accessibility failures for up to 20s (plus an in-flight read).")
                try:
                    gate = PositionGate(cfg, monitor, dry=dry)
                    gate.reset()
                except RuntimeError as error:
                    raise StartupResetError(str(error)) from error
                print("TEST: reset simulated; saved position lock unchanged." if dry else
                      "STARTUP RESET VERIFIED: reservation cleared. Waiting for a new signal.")
            else:
                gate = PositionGate(cfg, monitor, dry=dry)
            yield gate


class StartupResetError(RuntimeError):
    """Expected refusal: no reset and no entry loop after failed verification."""


def panel_event_fields(packet):
    fields = dict(signal_id=f"{packet.profile}|{packet.ticker}|{packet.interval}|{packet.bar_close}|{packet.side}",
                  signal_bar_close=packet.bar_close, signal_emitted=packet.emitted,
                  signal_mode="live-panel")
    if packet.profile == PROFILES[BRR_PROFILE]:
        fields.update(trigger_price=str(packet.entry_price), stop_price=str(packet.stop_price),
                      target_price=str(packet.target_price), signal_expiry=packet.expires_at)
    elif packet.profile in VIDEO_PROFILES.values():
        fields.update(structural_stop=str(packet.stop_price), target_r=packet.reward)
    return fields


class SignalScanner:
    """Independent visual history for one chart, using the existing detector."""
    def __init__(self, cfg):
        self.cfg = cfg
        self.profile = cfg["indicator_profile"]
        self.shape = cfg["signal_shape"]
        self.tracker = MarkerTracker()
        self.active_region = None
        self.observation_slot = 0
        self.live_panel = cfg.get("signal_mode", "markers") == "live-panel"
        decoder_options = {"profile": PROFILES.get(self.profile)}
        self.forward_arm = cfg.get("ib3c_forward_paper")
        if self.forward_arm is not None:
            from ib3c_forward_paper import forward_accepts, unpack_forward

            forward_date = cfg["ib3c_forward_date"]
            self.forward_date = date.fromisoformat(forward_date) if forward_date is not None else None
            self.forward_accepts = forward_accepts
            decoder_options["unpack_wire"] = unpack_forward
        elif self.profile == BRR_PROFILE:
            from brr_signal import unpack_brr

            decoder_options["unpack_wire"] = unpack_brr
        elif self.profile in VIDEO_PROFILES:
            from video_strategy_signal import video_decoder

            decoder_options["unpack_wire"] = video_decoder(self.profile)
        self.panel_decoder = PanelDecoder(**decoder_options)
        if self.live_panel and self.profile in MINUTE_CUBE_SLOTS:
            self.panel_decoder = MinuteRouteDecoder(self.profile, self.panel_decoder,
                                                    require_cube=cfg.get("shared_minute_panel") is True)
        self.panel_tracker = LiveSignalTracker()
        self.selected_packet = None
        self.confirmed_packet = None
        self.discarded_packet = None
        self.last_packet = None
        self.panel_status = "WAIT PANEL: no observation"
        self.panel_binding = panel_binding(cfg) if self.live_panel else None

    def suspend(self, reason="source unavailable"):
        self.tracker = MarkerTracker()
        self.active_region = None
        self.last_packet = None
        self.panel_tracker.suspend(reason)

    def first_seen_at(self, marker):
        return self.panel_tracker.first_seen if self.live_panel else self.tracker.first_seen_at(marker)

    def _panel_read(self, image):
        packet = self.panel_decoder.decode(image)
        packet.validate(*self.panel_binding, time.time())
        return packet

    def verify_selected(self, sct, *, bounds=None, event_max_age=None):
        """Recheck the same fresh packet, including after the order dock relocates the pane."""
        region = self.region if bounds is None else signal_scan_region(self.cfg, bounds)
        if region is None:
            return False
        for attempt in range(3):
            try:
                packet = self._panel_read(np.asarray(sct.grab(region)))
            except SCREEN_CAPTURE_ERROR:
                return False
            except PanelError:
                if attempt < 2:
                    time.sleep(.015)
                continue
            wall = time.time()
            fresh = (packet.event_fresh(wall) if event_max_age is None
                     else 0 <= wall - packet.bar_close < event_max_age)
            same_event = (self.selected_packet is not None and packet.ticker == self.selected_packet.ticker
                          and packet.key == self.selected_packet.key and fresh)
            return same_event and (self.forward_arm is None
                                   or self.forward_accepts(packet, self.forward_arm, self.forward_date, wall))
        return False

    def _capture_panel(self):
        self.markers, self.fresh, self.selected_packet = [], [], None
        self.confirmed_packet = self.discarded_packet = self.last_packet = None
        try:
            packet = self._panel_read(self.img)
        except PanelError as error:
            self.panel_tracker.interrupt(str(error))
            self.panel_status = self.panel_tracker.reason
            return True
        self.last_packet = packet
        emitted = self.panel_tracker.update(packet, time.time(), self.now)
        self.panel_status = self.panel_tracker.reason
        if self.panel_tracker.discarded:
            self.discarded_packet = packet
        if emitted:
            self.confirmed_packet = packet
            left, top, right, bottom = self.panel_decoder.bounds
            marker = Marker(packet.side, (left+right)/2, (top+bottom)/2,
                            left, top, right, bottom, (right-left)*(bottom-top))
            self.fresh = [marker]
            if self.remaining > 0:
                self.messages.append("SKIP: realtime panel event consumed during cooldown; not queued")
            else:
                self.selected, self.selected_packet = marker, packet
        return True

    def capture(self, sct, bounds, last_trade, cooldown):
        self.selected, self.messages, self.markers, self.fresh = None, [], [], []
        self.region = signal_scan_region(self.cfg, bounds) if bounds is not None or not self.cfg["scan_bound_chart"] else None
        if self.region is None:
            self.suspend()
            return False
        self.region_changed = self.region != self.active_region
        if self.region_changed:
            self.tracker = MarkerTracker()
            self.panel_tracker.interrupt("chart geometry changed; checking the current event again")
            self.active_region = dict(self.region)
        self.frame_cfg = dict(self.cfg, region=self.region)
        self.img = np.asarray(sct.grab(self.region))
        self.bounds = bounds
        self.now = time.monotonic()
        self.remaining = 0 if last_trade is None else max(0, cooldown - (self.now - last_trade))
        if self.live_panel:
            return self._capture_panel()
        self.markers = find_markers(self.img, self.cfg["red_rgb"], self.cfg["tolerance"],
                                    self.cfg["min_pixels"], "sell", shape=self.shape)
        self.markers += find_markers(self.img, self.cfg["green_rgb"], self.cfg["tolerance"],
                                     self.cfg["min_pixels"], "buy", shape=self.shape)
        if bounds is not None:
            left, top, right, bottom = bounds
            self.markers = [m for m in self.markers
                            if left <= self.region["left"] + m.x < right
                            and top <= self.region["top"] + m.y < bottom]
        self.fresh = self.tracker.update(self.markers, self.now)
        options = {"live_left": max(0, self.region["width"] - 120)} if self.cfg["scan_bound_chart"] else {}
        self.selected, self.messages = choose_signal(self.fresh, self.markers, self.remaining, **options)
        return True


def select_signal_source(scanners):
    candidates = [source for source in scanners if source.selected is not None]
    if len({source.selected.side for source in candidates}) > 1:
        for source in candidates:
            source.messages.append("SKIP: conflicting signals across charts; both consumed, not queued")
            source.selected = None
        return None
    if not candidates:
        return None
    # Deterministic tie policy: one shared entry; triangle source is first.
    for source in candidates[1:]:
        source.messages.append("SKIP: same-direction signal on another chart selected; not queued")
        source.selected = None
    return candidates[0]


def combined_sources(signal_mode=None):
    sources = []
    for profile in ("triangles", "ob-circles"):
        with indicator_profile(profile):
            cfg = load()
            if signal_mode is not None:
                cfg["signal_mode"] = signal_mode
            color_errors = signal_color_errors(cfg) if cfg.get("signal_mode", "markers") == "markers" else []
            if color_errors or configuration_errors(cfg):
                raise ValueError(f"Invalid calibration/binding for {profile}; calibrate it separately")
        if not cfg.get("region") and cfg.get("signal_mode", "markers") == "markers":
            raise ValueError(f"Missing scan region for {profile}")
        sources.append(cfg)
    first, second = (source["position_guard"] for source in sources)
    if first.get("chart_name") == second.get("chart_name"):
        raise ValueError("Combined mode requires distinct triangle and OB chart bindings")
    if any(first.get(key) != second.get(key) for key in ("window_title", "page_url", "accounts", "account", "broker")) or first.get("account_detection", "configured") != second.get("account_detection", "configured"):
        raise ValueError("Combined sources must share the same window, page and approved accounts")
    def symbols(binding):
        descriptions = set(binding.get("chart_descriptions", []))
        descriptions.add(binding.get("chart_description", ""))
        return {value.split(",", 1)[0] for value in descriptions if value.startswith("Chart for ")}
    if not symbols(second) or not symbols(second) <= symbols(first):
        raise ValueError("OB signal symbols must also be approved by the shared entry chart")
    return sources


def check_position(reset=False):
    cfg = load()
    errors = configuration_errors(cfg)
    if errors:
        print("\n".join(errors))
        return
    print("READ ONLY: no order clicks. Locating the bound account pane across the desktop; keep Positions selected.")
    # Read-only diagnostics may run while RUN holds its lock. A manual reset
    # may not: resetting an in-flight reservation from another process is unsafe.
    with (BotInstanceLock() if reset else nullcontext()):
        with AccountMonitor(cfg) as monitor:
            gate = PositionGate(cfg, monitor, dry=not reset)
            for _ in range(8):
                view = monitor.fresh()
                allowed = gate.observe(view)
                print(json.dumps(dict(position=view.position, quantity=view.quantity,
                                      execution_contract=view.execution_contract,
                                      expected_execution_contract=cfg["position_guard"].get("expected_execution_contract"),
                                      positions_bounds=view.positions_bounds,
                                      realized_pnl=view.realized_pnl, release_evidence=gate.release_evidence,
                                      entry_observed_at=view.entry_observed_at,
                                      working_orders=view.working_orders, foreground=view.foreground,
                                      entry_surface_clear=view.entry_surface_clear, surface_detail=view.surface_detail,
                                      page_ok=view.page_ok, guard_phase=gate.phase,
                                      entry_allowed=allowed, reason=gate.reason,
                                      read_detail=view.reason), ensure_ascii=False))
                if keyboard.is_pressed("esc"):
                    return
            if reset:
                gate.reset()
                print("Position reservation reset after verified flat observations. No clicks.")


class CombinedPaperHalted(RuntimeError):
    """The combined executor stopped while resolving its verified Paper scope."""


def run(dry=False, strategy_tag=None, test_seconds=None, reset_on_start=False, signal_mode=None, paper_once=False,
        with_q24l_paper=False, *, paper_mnq=False, with_q24l_mnq_paper=False, with_lh_paper=False, stop_requested=None,
        prepare_paper_chart=False, active_account=None, use_selected_paper=False, selected_scalping=None,
        scalping_strategy="all", ib3c_forward_paper=None, ib3c_forward_all_day=False,
        ib3c_forward_selected_account=False):
    scalping_strategy = SCALPING_STRATEGY_ALIASES.get(scalping_strategy, scalping_strategy)
    instagram_entry = scalping_strategy == INSTAGRAM_ENTRY_PROFILE
    trade_london = scalping_strategy == LONDON_TRADING
    observe_london = scalping_strategy in (LONDON_OBSERVATION, LONDON_TRADING)
    if observe_london and selected_scalping != "NQ":
        raise ValueError("London was calibrated only for NQ")
    paper_run = with_q24l_paper or paper_mnq
    combined_run = paper_run or selected_scalping is not None
    if with_q24l_mnq_paper and not paper_mnq:
        raise ValueError("Q24L MNQ requires the dedicated TradingView Paper MNQ mode")
    if with_lh_paper and not combined_run:
        raise ValueError("LH requires a combined TradingView NQ or MNQ run")
    if selected_scalping is not None and (paper_run or selected_scalping not in ("NQ", "MNQ")):
        raise ValueError("Choose one combined NQ or MNQ mode")
    if scalping_strategy not in SCALPING_STRATEGY_LABELS or (scalping_strategy != "all" and not selected_scalping):
        raise ValueError("A single scalping strategy requires the selected NQ or MNQ mode")
    if selected_scalping:
        enabled_strategies = SCALPING_STRATEGY_GROUPS.get(scalping_strategy, (scalping_strategy,))
    else:
        enabled_strategies = ["ib3c"]
        if with_q24l_paper or with_q24l_mnq_paper:
            enabled_strategies.append("q24l")
        if with_lh_paper:
            enabled_strategies.extend(("lh", "ob"))
        if combined_run:
            enabled_strategies.append("brr")
    ib3c_only = selected_scalping is not None and scalping_strategy == "ib3c"
    forward_start = forward_cutoff = None
    if ib3c_forward_selected_account and ib3c_forward_paper is None:
        raise ValueError("Selected-account forward mode requires an IB3C forward arm")
    if ib3c_forward_all_day and (ib3c_forward_paper != "control" or selected_scalping not in FORWARD_INSTRUMENTS):
        raise ValueError("All-day IB3C requires the unfiltered NQ or MNQ route")
    if ib3c_forward_paper is not None:
        if (ib3c_forward_paper not in FORWARD_ARMS or selected_scalping not in FORWARD_INSTRUMENTS
                or not ib3c_only or with_lh_paper or use_selected_paper):
            raise ValueError("IB3C Long requires standalone IB3C on the selected NQ or MNQ account")
        forward_now = time.time()
        if ib3c_forward_all_day:
            forward_date = israel_time(forward_now).date()
        else:
            forward_date, forward_start, forward_cutoff = forward_window(forward_now)
            if not dry and forward_now >= forward_cutoff:
                print(f"IB3C {selected_scalping} Long: the 18:00–19:00 Israel entry window closed on {forward_date}.")
                return
        prepare_paper_chart = ib3c_forward_all_day
    q24l_enabled = "q24l" in enabled_strategies
    video_enabled = any(name in VIDEO_PROFILES for name in enabled_strategies)
    if active_account is not None and (combined_run or paper_once or reset_on_start or INDICATOR != "triangles"
                                       or signal_mode not in (None, "live-panel")):
        raise ValueError("Active-account IB3C requires its own Live Panel run without a position-lock reset")
    if combined_run and (INDICATOR != "triangles" or reset_on_start or paper_once
                      or signal_mode not in (None, "live-panel") or with_q24l_paper and paper_mnq):
        raise ValueError("Paper NQ/MNQ requires IB3C Live Panel and its own run without a position-lock reset")
    # The legacy marker/profile path cannot authorize OB v6.1 orders.
    if not dry and INDICATOR == "ob-circles":
        raise ValueError("OB automatic entries are disabled; trade circles manually")
    if not dry and INDICATOR == "both":
        print("OB automatic entries disabled: RUN will use triangles only; circles are manual.")
        with indicator_profile("triangles"):
            return run(dry=False, strategy_tag=strategy_tag, test_seconds=test_seconds,
                       reset_on_start=reset_on_start, signal_mode=signal_mode, paper_once=paper_once,
                       stop_requested=stop_requested)
    if test_seconds is not None and not dry:
        raise ValueError("A timed diagnostic is supported only in TEST mode")
    cfg = load()
    cfg.pop("ib3c_forward_paper", None)
    cfg.pop("ib3c_forward_date", None)
    if active_account is not None:
        from combined_paper import load_active_ib3c

        cfg = load_active_ib3c(cfg, active_account)
        signal_mode = "live-panel"
        strategy_tag = strategy_tag or f"ib3c-active-{active_account.lower()}"
    q24l = nullcontext()
    combined_profile = None
    combined_broker = PAPER_BROKER
    minute_chart_source = None
    if combined_run:
        from combined_paper import (
            LH_PROFILE, brr_paper_source, choose_paper_source, instagram_entry_source, lh_paper_source,
            load_combined_paper, load_instagram_entry, load_mnq_paper, load_selected_scalping, ob_scalping_source,
            paper_is_flat, video_scalping_source,
        )

        if selected_scalping:
            if instagram_entry:
                cfg, combined_profile = load_instagram_entry(cfg, selected_scalping)
                prepare_paper_chart = False
            else:
                cfg, combined_profile = load_selected_scalping(
                    cfg, selected_scalping, ib3c_only=ib3c_only, q24l_enabled=q24l_enabled)
            combined_broker = combined_profile.broker
            if ib3c_forward_paper is not None:
                cfg.update(position_guard=forward_execution_binding(cfg, selected_scalping, combined_profile.contract,
                           combined_profile.account, combined_broker, use_selected_account=ib3c_forward_selected_account,
                           use_selected_preset=ib3c_forward_all_day and ib3c_forward_selected_account),
                           ib3c_forward_paper=ib3c_forward_paper,
                           ib3c_forward_date=None if ib3c_forward_all_day else forward_date.isoformat())
                route = "paper-" if combined_broker == PAPER_BROKER else ""
                strategy_tag = strategy_tag or f"ib3c-forward-{route}{selected_scalping.lower()}-{ib3c_forward_paper}"
            if trade_london and combined_broker != PAPER_BROKER:
                raise ValueError("All eight strategies require the selected TradingView Paper account")
            default_tag = f"scalping-selected-{selected_scalping.lower()}"
            if scalping_strategy != "all":
                default_tag += f"-{scalping_strategy}"
            strategy_tag = strategy_tag or default_tag
        else:
            cfg, combined_profile = (load_mnq_paper if paper_mnq else load_combined_paper)(cfg)
        if use_selected_paper and not selected_scalping:
            from paper_chart_setup import selected_paper_account

            combined_profile.account = selected_paper_account(cfg)
            cfg["position_guard"]["account"] = combined_profile.account
        cfg["ignore_global_escape"] = True
        cfg.pop("ib3c_dynamic_stop_trial", None)
        cfg["ib3c_dynamic_stop"] = "ib3c" in enabled_strategies and ib3c_forward_paper is None
        cfg["lh_dynamic_stop"] = "lh" in enabled_strategies
        signal_mode = "live-panel"
        if strategy_tag is None:
            strategy_tag = "ib3c-q24l-paper" if q24l_enabled else "ib3c-paper"
            if paper_mnq:
                strategy_tag = strategy_tag.removesuffix("-paper") + "-mnq-paper"
            if with_lh_paper:
                strategy_tag += "-lh"
        if q24l_enabled:
            from combined_paper_q24l import CombinedQ24L

            optical_q24l = {"source_words": capture_q24l_words} if cfg.get("shared_minute_panel") is True else {}
            q24l = CombinedQ24L(combined_profile, dry=dry, **optical_q24l)
    elif stop_requested is None:
        stop_requested = lambda: keyboard.is_pressed("esc")
    if paper_once:
        if dry or reset_on_start:
            raise ValueError("Paper single-entry mode requires RUN without a position-lock reset")
        cfg["position_guard"] = dict(cfg["position_guard"], paper_only=True)
    if signal_mode is not None:
        cfg["signal_mode"] = signal_mode
    shape = "circle" if INDICATOR == "ob-circles" else "triangle"
    cfg.update(indicator_profile=INDICATOR, signal_shape=shape)
    both = INDICATOR == "both"
    if both:
        sources = combined_sources(signal_mode)
        # Execution is shared through the original, verified triangle quote
        # controls. Other charts supply signals, never independent orders.
        cfg = dict(sources[0], indicator_profile="both", signal_shape="multiple",
                   signal_sources=sources)
        strategy_tag = strategy_tag or "triangles-and-ob"
    elif combined_run:
        sources = [instagram_entry_source(cfg)] if instagram_entry else ([cfg] if "ib3c" in enabled_strategies else [])
        for name, build_source in (("lh", lh_paper_source), ("ob", ob_scalping_source), ("brr", brr_paper_source)):
            if name in enabled_strategies:
                source = build_source(cfg)
                sources.append(source)
                minute_chart_source = source["indicator_profile"]
        for name in enabled_strategies:
            if name in VIDEO_PROFILES:
                sources.append(video_scalping_source(cfg, name, observe=dry, q24l_enabled=q24l_enabled))
                minute_chart_source = name
        if q24l_enabled:
            minute_chart_source = "q24l"
        cfg = dict(cfg, signal_sources=sources)
    else:
        sources = [cfg]
    multiple_sources = len(sources) > 1
    separate_signal_bounds = combined_run or multiple_sources
    source_fields_by_profile = {
        source["indicator_profile"]: (
            {"source": "ib3c" if combined_run and source["indicator_profile"] == "triangles"
             else source["indicator_profile"]} if combined_run or multiple_sources else {})
        for source in sources
    }
    if INDICATOR == "ob-circles" and strategy_tag is None:
        strategy_tag = "ob-circles-v2"
    binding = cfg["position_guard"]
    tradovate_preset = binding.get("tradovate_one_click") is True
    selected_preset = binding.get("use_selected_quote_preset") is True
    preset_exits = selected_preset or tradovate_preset
    bracket_ticks = None if preset_exits else cfg.get("fill_bracket_ticks")
    if bracket_ticks is not None and (not isinstance(bracket_ticks, dict)
            or set(bracket_ticks) != {"take_profit", "stop_loss"}
            or any(type(ticks) is not int or ticks <= 0 for ticks in bracket_ticks.values())):
        raise ValueError("fill_bracket_ticks must specify positive integer take_profit and stop_loss ticks")
    marker_sources = any(source.get("signal_mode", "markers") == "markers" for source in sources)
    required = ["region", "red_rgb", "green_rgb"] if marker_sources else []
    if not dry:
        required += ["buy_btn", "sell_btn"]
        if cfg["use_ticket"]:
            required += ticket_required(cfg)
    for k in required:
        if not cfg[k]:
            command = ("calibrate-colors" if k in ("red_rgb", "green_rgb") else
                       "calibrate-region" if k == "region" else
                       "calibrate-buttons" if k in ("buy_btn", "sell_btn") else "calibrate-ticket")
            print("Missing", k, "- run: " + command_hint(command))
            return
    errors = signal_color_errors(cfg) if marker_sources else []
    errors += configuration_errors(cfg)
    for source in sources:
        if source.get("signal_mode", "markers") not in ("markers", "live-panel"):
            errors.append("Unsupported signal_mode")
        elif source.get("signal_mode") == "live-panel":
            try:
                panel_binding(source)
                if not source["scan_bound_chart"]:
                    errors.append("Live panel mode requires scan_bound_chart=true")
            except PanelError as error:
                errors.append(str(error))
    if errors:
        print("ABORT: invalid calibration/account binding; no screen scan or click was started.")
        for error in errors:
            print("  -", error)
        print("Run: " + command_hint("calibrate-colors"))
        return
    print("Running", "(TEST - no clicks)" if dry else f"({combined_broker} - {selected_scalping} Long / Short)" if ib3c_forward_all_day
          else f"({combined_broker} - {selected_scalping} Long)" if ib3c_forward_paper
          else "(SCALPING - selected TradingView account)" if selected_scalping
          else "(PAPER - IB3C and Q24L)" if q24l_enabled
          else "(PAPER - IB3C MNQ)" if paper_mnq
          else "(PAPER - one automatic entry)" if paper_once
          else "(IB3C - selected TradingView account)" if active_account
          else "(LIVE on whatever account is open)",
          "- stop from Roi Bot or press Ctrl+C in the bot terminal" if combined_run else "- press ESC to stop")
    native_market_ticket = cfg["position_guard"].get("tradovate_market_ticket")
    if any(strategy in enabled_strategies for strategy in ("ib3c", "lh", "ob")):
        if preset_exits:
            preset_label = "your selected preset" if selected_preset else "the ROI MARKET40/30 preset"
            print(f"Mode: {combined_broker} ONE-CLICK via the Chart #4 Buy/Sell buttons and {preset_label}.")
            print("After a click the bot journals the actual fill and verifies both active exits in TradingView.")
        elif native_market_ticket:
            print("Mode: Tradovate Market ticket. The bot verifies one contract and both attached 40/30 exits before submit.")
        elif not cfg["use_ticket"]:
            print("Mode: ONE-CLICK. TradingView must have One-click enabled and the TP/SL preset selected.")
            print("After a click the bot journals the actual fill and verifies both active exits in TradingView.")
        else:
            print("Mode: ORDER TICKET with calibrated visual markers.")
    print(f"Cooldown: {cfg['cooldown_sec']} seconds.")
    max_contracts = (FORWARD_MAX_CONTRACTS[selected_scalping]
                     if ib3c_forward_paper is not None and combined_broker == PAPER_BROKER else 1)
    print(f"POSITION GUARD: max {max_contracts} per entry; open/unknown/pending = skip BOTH directions.")
    if not (paper_once or paper_run or trade_london):
        print("Account selection: managed manually in TradingView. Restart the bot after switching.")
    if contract := cfg["position_guard"].get("expected_execution_contract"):
        print("Verified execution contract required:", contract)
    print("Keep Positions selected; order controls and scan area must be uncovered. Keyboard focus may be elsewhere.")
    print(f"Target scan interval: {cfg['poll_ms']}ms (processing included); two-capture confirmation retained.")
    print("Tracking timestamped panel events; startup, feed changes and extended gaps baseline the current event." if not marker_sources else
          "Tracking separate markers. Existing startup markers are ignored (0.3s warmup).")
    print(f"Indicator profile: {INDICATOR}; calibration: {CFG_FILE}")
    if selected_scalping:
        print("Active strategies:", ", ".join(SCALPING_STRATEGY_LABELS[name] for name in enabled_strategies))
    signal_inputs = [f"{s['indicator_profile']}={s.get('signal_mode', 'markers')}" for s in sources]
    if q24l_enabled:
        signal_inputs.append("Q24L=Pine Logs")
    print("Signal input:", ", ".join(signal_inputs))
    if any(s.get("signal_mode") == "live-panel" for s in sources):
        print("LIVE PANEL: updated Pine tables required; no marker fallback. Panning is allowed; keep tables and controls uncovered.")
    if marker_sources:
        print("Shape check: independent triangle and circle detectors on two bound charts." if both else
              "Shape check: compact filled circle required; triangles rejected." if shape == "circle" else
              "Shape check: narrow tip, filled triangular body and correct direction required.")
    if multiple_sources:
        for source in sources:
            binding = source["position_guard"]
            print(f"Source [{source['indicator_profile']}]: {binding['chart_name']}; {binding.get('chart_description')}")
        entry_surface = ("verified Market ticket" if native_market_ticket or video_enabled
                         else "triangle chart quote controls and preset")
        print(f"Shared execution: {entry_surface}; one position and one cooldown.")
        print("Same-direction simultaneous signals share one entry; opposite signals are discarded.")
    if paper_mnq:
        print(f"Source: IB3C on Chart #4 at one second; verified execution contract: {combined_profile.contract}.")
    if instagram_entry:
        print(f"Unified entries: {combined_profile.contract}; Chart #1 at one or five minutes; Chart #4 at one second.")
        print("All four rules use confirmed five-minute candles on either signal chart.")
        print("Use one-click order controls. Configure entry hours in Pine and manage risk in TradingView.")
    if combined_run and "ib3c" in enabled_strategies:
        if ib3c_forward_paper is not None:
            if ib3c_forward_all_day:
                print(f"IB3C {selected_scalping}: long and short signals, no extension filter, manual start/stop.")
            else:
                print(f"IB3C {selected_scalping} Long arm: {ib3c_forward_paper}; "
                      f"Israel session {forward_date}, 18:00–19:00.")
            if preset_exits:
                print("IB3C protection: attached exits use the operator's selected TradingView preset.")
            else:
                print("IB3C fixed protection: 40 tick target and 30 tick stop from the actual fill.")
            print(f"Chart #4 must show CME_MINI:{combined_profile.contract} at 1 second with the IB3C forward panel enabled.")
            if dry and ib3c_forward_all_day:
                print("TEST breakout observation requires 'Include breakout level for TEST observation' in the Pine panel.")
        else:
            print("IB3C dynamic stop: early loss reduction and profit protection while open.")
    if combined_run and "lh" in enabled_strategies:
        print("LH dynamic stop: starts after verifying both exits against the actual fill.")
    if "lh" in enabled_strategies or "ob" in enabled_strategies:
        names = [SCALPING_STRATEGY_LABELS[name] for name in ("lh", "ob") if name in enabled_strategies]
        print(f"{', '.join(names)}: Chart #1 closed-minute signals; fill-relative MARKET40/30 on Chart #4.")
    if "brr" in enabled_strategies:
        print("BRR: Chart #1 closed-minute rejection, pending Stop with structural SL/TP and expiry.")
    if video_enabled:
        print("Video strategies: one shared signal panel on Chart #1, 1 minute. "
              "Orders use the dated contract on Chart #4 with a structural Stop and fill-relative target.")
    if sources:
        print("Fixed panels: new confirmed realtime events; chart panning/zoom allowed." if not marker_sources else
              "Full chart: existing markers are baselined; only new rightmost markers are eligible." if cfg["scan_bound_chart"] else
              "Keep the scan area around the LAST candles; TEST prints reasons for skipped signals.")
        print("Scan area: bound chart (existing markers ignored at startup)" if cfg["scan_bound_chart"] else f"Scan area: {cfg['region']}")
    if shape == "circle":
        print("OB: confirmed-close circles with fill-relative TP 40 and SL 30 ticks.")
        if combined_broker == PAPER_BROKER:
            print("OB Paper: one-point entry limit, six-second window, with native protection.")
    if marker_sources:
        print(f"Signal RGB: SELL={cfg['red_rgb']} BUY={cfg['green_rgb']}")
    if dry:
        print("TEST: SCAN lines are visibility status, not new signals. Local evidence is saved for new candidates.")
    scanners = [SignalScanner(source) for source in sources]
    paused_paper_sources = {}
    paper_pause_reason = "BLOCKED: Paper TP/SL mismatch; waiting for automatic entry recheck"
    cooldown = max((source["cooldown_sec"] for source in sources), default=cfg["cooldown_sec"])
    last_trade = None
    pending_order = None
    post_entry = None
    next_status = None
    last_guard_reason = None
    poll_interval = max(0, cfg["poll_ms"]) / 1000
    session = (position_session(cfg, dry, reset_on_start=True) if reset_on_start else
               position_session(cfg, dry))
    q24l_was_busy = False
    q24l_released_at = 0.0
    managed_released_at = 0.0
    with session as guard, RunJournal(strategy_tag, dry, cfg) as journal, mss.MSS() as sct, ExitStack() as routes:
        london_observer = london_route = london_plan = None
        if observe_london:
            from london_observer import LondonObserver

            london_observer = LondonObserver(combined_profile.contract)
            if trade_london and not dry:
                from london_paper import LondonPaperRoute

                london_route = routes.enter_context(LondonPaperRoute(combined_profile, cfg))
                print("London Paper execution enabled. The seven existing strategies have order priority.")
            else:
                print("London range observation enabled; London will only journal signals.")
        brr_route = ob_route = lh_route = None
        minute_limit_routes = {}
        # Standalone IB3C leaves existing managed orders to the position gate's handoff check.
        if combined_run and not dry and not (ib3c_only or instagram_entry):
            from brr_broker import BrrBroker

            # Recover previous native BRR ownership even if new BRR entries are disabled.
            brr_route = routes.enter_context(BrrBroker(combined_profile, cfg))
            if combined_broker == PAPER_BROKER:
                from lh_paper import LhPaperRoute
                from ob_paper import ENTRY_WINDOW_SECONDS, PRICE_TOLERANCE, ObPaperRoute

                lh_route = routes.enter_context(LhPaperRoute(combined_profile, cfg, monitor=guard.monitor))
                ob_route = routes.enter_context(ObPaperRoute(combined_profile, cfg))
                minute_limit_routes = {OB_PROFILE: ob_route, LH_PROFILE: lh_route}
                for strategy in ("ob", "lh"):
                    if strategy in enabled_strategies:
                        journal.record(f"{strategy}_limit_route_ready", contract=combined_profile.contract,
                                       maximum_adverse_points=str(PRICE_TOLERANCE), window_seconds=ENTRY_WINDOW_SECONDS)
        limit_routes = tuple(route for route in (london_route, ob_route, lh_route) if route is not None)
        q24l_route = (routes.enter_context(q24l) if not (brr_route and brr_route.busy
                                                       or any(route.busy for route in limit_routes)) else None)
        startup_pending_at = (guard.saved_pending_at
                              if combined_profile is not None and not dry and not instagram_entry
                              and (ib3c_forward_paper is None or ib3c_forward_all_day) else None)
        if ib3c_forward_all_day and combined_broker == PAPER_BROKER and not dry and guard.phase == "pending":
            # Older reservations without a trustworthy timestamp get the same
            # settling period starting from this launch.
            if startup_pending_at is None:
                startup_pending_at = time.time()
            log("Paper startup: found a previous entry lock. Waiting to verify a flat account and zero working orders.")
        next_paper_recovery = 0.0
        startup_q24l_restore = q24l_route is not None and not dry
        startup_q24l_restore_attempts = 0
        next_startup_q24l_restore = 0.0
        paper_chart_ready = not (combined_run and prepare_paper_chart and not dry)
        next_paper_chart_setup = 0.0
        last_paper_chart_setup = None
        minute_chart_ready = not (minute_chart_source and prepare_paper_chart and not dry)
        next_minute_chart_setup = 0.0
        last_minute_chart_setup = None
        q24l_source_reason = None
        if reset_on_start:
            journal.record("startup_position_reset", verified=True, simulated=dry,
                           account=guard.account, broker=guard.broker, phase=guard.phase)
        test_deadline = time.monotonic() + test_seconds if test_seconds is not None else None
        paper_deadline = time.monotonic() + 120 if paper_once else None
        forward_feed_seen = False
        if ib3c_forward_paper is not None:
            forward_heartbeats = set()
            protection_fields = ({"protection_source": "selected_quote_preset"}
                                 if preset_exits else {"target_ticks": 40, "stop_ticks": 30})
            journal.record("ib3c_forward_start", arm=ib3c_forward_paper, session_date=forward_date.isoformat(),
                           entry_timezone="Asia/Jerusalem", execution_contract=combined_profile.contract,
                           instrument=selected_scalping, all_day=ib3c_forward_all_day,
                           window_start_utc_epoch=forward_start, window_end_utc_epoch=forward_cutoff,
                           started_before_window=None if forward_start is None else time.time() <= forward_start,
                           max_contracts=max_contracts, broker=combined_broker, **protection_fields,
                           **({"paper_account_key": paper_account_key(combined_profile.account)}
                              if combined_broker == PAPER_BROKER else {}))
        if paper_once:
            baseline = guard.monitor.fresh()
            if (baseline.broker != "Paper Trading" or baseline.account_type != "paper" or not baseline.page_ok
                    or baseline.position != "flat" or baseline.working_orders != 0 or baseline.quantity != 1):
                journal.record("paper_once_refused", reason=baseline.reason)
                raise ValueError("Paper single-entry mode requires a verified flat Paper account with quantity one")
            journal.record("paper_once_armed", execution_contract=baseline.execution_contract)
        print(f"Declared strategy: {journal.strategy_tag}; journal: {journal.path}")
        if journal.strategy_tag == "unlabeled":
            print("Use --strategy LABEL to attribute this session; the chart version is not auto-detected.")
        while stop_requested is None or not stop_requested():
            if test_deadline is not None and time.monotonic() >= test_deadline:
                break
            if paper_deadline is not None and last_trade is None and time.monotonic() >= paper_deadline:
                journal.record("paper_once_expired", reason="no_eligible_signal")
                break
            frame_started = time.monotonic()
            brr_busy = brr_route is not None and brr_route.busy
            limit_owner = next((route for route in limit_routes if route.busy), None)
            limit_busy = limit_owner is not None
            if limit_busy:
                limit_owner.poll(journal)
                if not any(route.busy for route in limit_routes):
                    managed_released_at = time.monotonic()
                    guard.flat_reads = 0
                    guard.last_flat_at = -1
                    close_owned_dock = limit_owner is lh_route and guard.monitor.consume_paper_dock_ownership()
                    if q24l_enabled and q24l_route is None and not brr_busy:
                        q24l_route = routes.enter_context(q24l)
                        startup_q24l_restore = True
                        if close_owned_dock:
                            q24l_route.request_focus_restore(close_owned_dock=True)
                    elif q24l_route is not None:
                        q24l_route.request_focus_restore(close_owned_dock=close_owned_dock)
            if q24l_route is not None:
                for status in q24l_route.status():
                    event = status.pop("event")
                    journal.record(f"q24l_{event}", **status)
                    if status.get("fatal"):
                        raise CombinedPaperHalted(status.get("reason") or status.get("outcome") or event)
                    if event == "source_ready":
                        startup_q24l_restore = False
                    elif event == "source_unavailable":
                        q24l_source_reason = status.get("reason")
                    if event in ("source_ready", "source_unavailable", "session_started", "continuous_attempt_completed",
                                 "combined_pre_dispatch_retry_started", "automatic_recovery_started",
                                 "automatic_recovery_result"):
                        detail = (status.get("reason") or status.get("outcome") or status.get("journal")
                                  or status.get("signal_id") or "timestamped Pine Logs frame verified")
                        log(f"Q24L {event}: {detail}")
                q24l_busy = q24l_route.busy
                if q24l_was_busy and not q24l_busy:
                    q24l_released_at = time.monotonic()
                    guard.flat_reads = 0
                    guard.last_flat_at = -1
                q24l_was_busy = q24l_busy
            else:
                q24l_busy = False
            view = guard.monitor.latest
            waiting_for_paper = (combined_profile is not None and not (view.foreground and view.page_ok
                                 and view.broker == combined_broker and view.account == combined_profile.account))
            if guard.phase != "pending":
                startup_pending_at = None
            recovering_startup = startup_pending_at is not None and time.time() - startup_pending_at >= 15.0
            recovering_entry = (ib3c_forward_all_day and pending_order is not None and pending_order.timeout_reported
                                and post_entry is None and frame_started - pending_order.clicked_at >= 15.0
                                and guard.phase in ("pending", "flat"))
            if ((recovering_startup or recovering_entry) and combined_broker == PAPER_BROKER
                    and not waiting_for_paper and not q24l_busy and not brr_busy and not limit_busy
                    and frame_started >= next_paper_recovery and view.position == "flat" and view.working_orders == 0
                    and (ib3c_forward_all_day or guard.entry_quantity_allowed(view.quantity)) and not view.paper_empty_welcome
                    and 0 <= time.monotonic() - view.observed_at <= .75):
                next_paper_recovery = frame_started + 5.0
                try:
                    guard.reset(require_foreground=True, require_entry_controls=not ib3c_forward_all_day)
                except RuntimeError as error:
                    event = "combined_startup_reset_deferred" if recovering_startup else "ib3c_entry_reset_deferred"
                    journal.record(event, reason=str(error))
                else:
                    if recovering_startup:
                        startup_pending_at = None
                        journal.record("combined_startup_position_reset", verified=True, phase=guard.phase)
                        log("Paper startup: previous entry lock cleared after three independent flat checks.")
                    else:
                        journal.record("ib3c_entry_reservation_released", side=pending_order.side,
                                       verified_flat=True, **pending_order.fields)
                        pending_order = None
                        log("IB3C Paper: unconfirmed order reservation cleared after three independent flat checks.")
                    for source in scanners:
                        source.suspend("Paper reservation cleared")
                    if q24l_route is not None and (startup_packet := q24l_route.candidate()) is not None:
                        q24l_route.consume(startup_packet)
                    continue
            if not paper_chart_ready:
                # The broker can route a continuous chart to a dated contract.
                # Structural prices require that dated symbol on Chart #4 itself.
                if ((combined_broker == PAPER_BROKER or ib3c_forward_all_day) and not video_enabled
                        and view.execution_contract == combined_profile.contract
                        and not waiting_for_paper
                        and last_paper_chart_setup != "other_charts_changed_symbol_sync_enabled"):
                    paper_chart_ready = True
                    journal.record("paper_chart_ready", execution_contract=combined_profile.contract)
                elif (not waiting_for_paper and not q24l_busy and not brr_busy and not limit_busy and guard.phase == "flat"
                        and view.position == "flat" and view.working_orders == 0
                        and frame_started >= next_paper_chart_setup
                        and last_paper_chart_setup != "other_charts_changed_symbol_sync_enabled"):
                    from paper_chart_setup import select_paper_contract

                    result = select_paper_contract(cfg, combined_profile.contract)
                    paper_chart_ready = result == "verified"
                    if result != last_paper_chart_setup:
                        journal.record("paper_chart_setup", execution_contract=combined_profile.contract, outcome=result)
                        log(f"Execution chart {combined_profile.contract}: {result}")
                        last_paper_chart_setup = result
                    next_paper_chart_setup = time.monotonic() + 3
                    for source in scanners:
                        source.suspend("Execution contract selection")
                    continue
            if (not minute_chart_ready and paper_chart_ready and not waiting_for_paper and not q24l_busy
                    and not brr_busy and not limit_busy
                    and guard.phase == "flat" and view.position == "flat" and view.working_orders == 0
                    and frame_started >= next_minute_chart_setup):
                from paper_chart_setup import select_lh_paper_symbol, select_q24l_paper_symbol, select_video_paper_symbol

                if q24l_enabled:
                    select_minute_symbol = select_q24l_paper_symbol
                elif minute_chart_source in VIDEO_PROFILES:
                    select_minute_symbol = select_video_paper_symbol
                else:
                    select_minute_symbol = select_lh_paper_symbol
                result = select_minute_symbol(cfg, combined_profile.contract)
                minute_chart_ready = result == "verified"
                if result != last_minute_chart_setup:
                    journal.record("paper_minute_chart_setup", source=minute_chart_source,
                                   execution_contract=combined_profile.contract,
                                   outcome=result)
                    log(f"Paper minute chart for {combined_profile.contract}: {result}")
                    last_minute_chart_setup = result
                if result == "other_charts_changed_symbol_sync_enabled":
                    raise CombinedPaperHalted("Chart #1 symbol change affected other panes. Check layout symbol sync.")
                # Give the account reader a fresh frame after any picker interaction.
                # On a failed attempt other strategies may continue between retries.
                next_minute_chart_setup = time.monotonic() + 15
                for source in scanners:
                    source.suspend("TradingView Paper signal chart setup")
                if q24l_route is not None and (setup_packet := q24l_route.candidate()) is not None:
                    q24l_route.consume(setup_packet)
                continue
            active = []
            for source in scanners:
                if waiting_for_paper or not paper_chart_ready:
                    source.suspend(f"waiting for the selected {combined_broker} window")
                    continue
                if not minute_chart_ready and source.profile != "triangles":
                    source.suspend("waiting for Chart #1 symbol setup")
                    continue
                bounds = ((view.signal_chart_bounds or {}).get(source.profile)
                          if separate_signal_bounds else view.chart_bounds)
                # An unavailable/covered combined pane never falls back to a
                # manual rectangle or replays old pixels when it recovers.
                if separate_signal_bounds and bounds is None:
                    source.suspend()
                    continue
                try:
                    captured = source.capture(sct, bounds, last_trade, cooldown)
                except SCREEN_CAPTURE_ERROR:
                    source.suspend("screen capture temporarily unavailable")
                    continue
                if captured:
                    active.append(source)
                    fields = source_fields_by_profile[source.profile]
                    if ib3c_forward_paper is not None and source.last_packet is not None:
                        heartbeat = source.last_packet.heartbeat
                        if (forward_cutoff is not None and forward_start <= heartbeat < forward_cutoff
                                and forward_start <= time.time() < forward_cutoff):
                            forward_heartbeats.add(heartbeat)
                        if not forward_feed_seen:
                            forward_feed_seen = True
                            journal.record("ib3c_forward_feed_ready", arm=ib3c_forward_paper,
                                           session_date=forward_date.isoformat(), ticker=source.last_packet.ticker,
                                           instrument=selected_scalping)
                            log("IB3C forward signal panel verified.")
                    if source.region_changed:
                        journal.record("scan_region", region=source.region,
                                       baseline_existing=not source.live_panel or source.panel_tracker.reason.startswith(
                                           "PANEL READY: baseline accepted"), **fields)
                    if source.confirmed_packet is not None:
                        packet = source.confirmed_packet
                        journal.record("signal_detected", side=packet.side, **fields, **panel_event_fields(packet))
                        if ib3c_forward_paper is not None:
                            wall = time.time()
                            eligible = source.forward_accepts(packet, ib3c_forward_paper, source.forward_date, wall)
                            if ib3c_forward_all_day and not eligible:
                                reason = "signal no longer eligible"
                            elif not ib3c_forward_all_day and packet.side != "buy":
                                reason = "long signals only"
                            elif not source.forward_accepts(packet, "control", source.forward_date, wall):
                                reason = "outside assigned Israel session"
                            elif not eligible:
                                reason = "extension filter failed"
                            elif source.selected is None:
                                reason = "cooldown"
                            else:
                                reason = "eligible for account guard"
                            journal.record("ib3c_forward_signal", arm=ib3c_forward_paper,
                                           session_date=forward_date.isoformat(), eligible=eligible, reason=reason,
                                           extension_passes=packet.extension_passes, side=packet.side,
                                           **fields, **panel_event_fields(packet))
                            if not eligible:
                                source.selected = source.selected_packet = None
                    if source.discarded_packet is not None:
                        packet = source.discarded_packet
                        journal.record("panel_event_discarded", side=packet.side, reason=source.panel_tracker.discarded,
                                       **fields, **panel_event_fields(packet))
            if brr_busy:
                brr_packet = next((source.last_packet for source in active if source.profile == BRR_PROFILE), None)
                brr_route.poll(brr_packet, journal)
                if not brr_route.busy:
                    managed_released_at = time.monotonic()
                    guard.flat_reads = 0
                    guard.last_flat_at = -1
                    if q24l_enabled and q24l_route is None and not limit_busy:
                        q24l_route = routes.enter_context(q24l)
                        startup_q24l_restore = True
                    elif q24l_route is not None:
                        q24l_route.request_focus_restore()
            account_view = guard.monitor.latest
            account_requalified = (not brr_busy and not limit_busy
                                   and (not combined_run or account_view.observed_at > managed_released_at)
                                   and (q24l_route is None or
                                        (not q24l_busy and account_view.observed_at > q24l_released_at)))
            account_allowed = guard.observe(account_view) if account_requalified else False
            account_allowed = account_allowed and paper_chart_ready
            if (startup_q24l_restore and account_allowed and account_view.foreground
                    and pending_order is None and post_entry is None
                    and startup_q24l_restore_attempts < 3 and frame_started >= next_startup_q24l_restore
                    and q24l_source_reason in {
                        "Q24L SCALPING requires the exact Q24L script selected in visible pinned Pine Logs",
                        "Q24L SCALPING has no verified timestamped Pine Logs heartbeat",
                    }):
                startup_q24l_restore_attempts += 1
                next_startup_q24l_restore = frame_started + 8.0
                q24l_route.request_focus_restore()
                q24l_was_busy = q24l_route.busy
                journal.record("combined_startup_q24l_restore_requested", reason=q24l_source_reason)
                continue
            if pending_order is not None and pending_order.poll(guard.order_acknowledgment, journal, time.monotonic()):
                pending_order = None
                if instagram_entry:
                    guard.monitor.inspect_trade_details = False
            if post_entry is not None and post_entry.poll(account_view, guard.monitor, journal, time.monotonic()):
                guard.monitor.inspect_trade_details = False
                video_outcome = getattr(post_entry, "outcome", None)
                pause = getattr(post_entry, "paper_route_pause", None)
                if pause is not None:
                    profile = post_entry.fields["source"]
                    paused_paper_sources[profile] = (time.monotonic(), None)
                    journal.record("paper_market_strategy_paused", side=post_entry.side,
                                   reason=paper_pause_reason, **pause, **post_entry.fields)
                    log(f"[{profile}] {paper_pause_reason}. Fill {pause['fill_price']}; "
                        f"TP {pause['take_profit']} (expected {pause['desired_take_profit']}); "
                        f"SL {pause['stop_loss']} (expected {pause['desired_stop_loss']}).")
                post_entry = None
                if video_outcome not in (None, "verified"):
                    raise CombinedPaperHalted(f"Structural Market order requires reconciliation: {video_outcome}")
                acknowledgment = guard.order_acknowledgment
                if q24l_route is not None and acknowledgment is not None:
                    q24l_route.request_focus_restore(close_owned_dock=guard.monitor.consume_paper_dock_ownership())
                    q24l_was_busy = q24l_route.busy
                if paper_once:
                    journal.record("paper_once_complete")
                    break
                # Inspecting the bracket switches account tabs. Require a new
                # Positions/entry read before a later signal is dispatched.
                account_allowed = False
            if (forward_cutoff is not None and not dry and time.time() >= forward_cutoff
                    and pending_order is None and post_entry is None
                    and paper_is_flat(guard, account_view, combined_profile.account, time.monotonic())
                    and guard.entry_quantity_allowed(account_view.quantity)):
                journal.record("ib3c_forward_session_complete", arm=ib3c_forward_paper,
                               session_date=forward_date.isoformat(), feed_seen=forward_feed_seen,
                               instrument=selected_scalping, execution_contract=combined_profile.contract,
                               feed_heartbeats=len(forward_heartbeats),
                               first_window_heartbeat=min(forward_heartbeats, default=None),
                               last_window_heartbeat=max(forward_heartbeats, default=None),
                               realized_pnl=account_view.realized_pnl, reason="entry window closed; flat verified")
                break
            for source in active:
                recovery = paused_paper_sources.get(source.profile)
                if recovery is None:
                    continue
                if source.selected is not None:
                    source.selected = None
                    source.messages.append(paper_pause_reason)
                paused_at, first_entry_at = recovery
                entry_at = account_view.entry_observed_at
                if (not account_allowed or pending_order is not None or post_entry is not None
                        or not account_view.foreground or account_view.paper_empty_welcome
                        or account_view.observed_at <= paused_at or entry_at is None or entry_at <= paused_at
                        or source.last_packet is None
                        or (account_view.signal_chart_bounds or {}).get(source.profile) != source.bounds):
                    continue
                # The monitor caches entry data between full reads. Require two distinct refreshes.
                if first_entry_at is None or entry_at - first_entry_at > MAX_FLAT_READ_GAP:
                    paused_paper_sources[source.profile] = (paused_at, entry_at)
                    continue
                if entry_at - first_entry_at < 0.10:
                    continue
                # Consume even a partially confirmed event already on the panel when trading resumes.
                source.panel_tracker.suspend("Paper TP/SL recovery")
                source.panel_tracker.update(source.last_packet, time.time(), source.now)
                del paused_paper_sources[source.profile]
                journal.record("paper_market_strategy_resumed", execution_contract=account_view.execution_contract,
                               reason="two fresh Paper entry checks passed; waiting for a new signal",
                               **source_fields_by_profile[source.profile])
                log(f"[{source.profile}] Paper TP/SL recovery complete. Waiting for a new signal.")
            optical_sides = {s.selected.side for s in active if s.selected is not None}
            existing_contender = bool(optical_sides)
            selected_source = select_signal_source(active)
            selected = selected_source.selected if selected_source else None
            if q24l_route is not None:
                q_packet = q24l_route.candidate() if q24l_route.source_ready else None
                existing_contender = existing_contender or q_packet is not None
                if q_packet is not None and len(optical_sides) > 1:
                    q24l_route.consume(q_packet)
                    journal.record("combined_signal_conflict", source="q24l", side=q_packet.side,
                                   signal_id=q_packet.signal_id, reason="opposed optical signals")
                    q_packet = None
                shared_flat = (paper_chart_ready and account_requalified and pending_order is None and post_entry is None
                               and paper_is_flat(guard, account_view, combined_profile.account, time.monotonic(),
                                                 broker=combined_broker))
                if q_packet is not None and not (shared_flat or dry):
                    q24l_route.consume(q_packet)
                    journal.record("combined_signal_skipped", source="q24l", signal_id=q_packet.signal_id,
                                   reason="shared Paper slot not verified flat or already owned")
                    q_packet = None
                q_side = {"LONG": "buy", "SHORT": "sell"}[q_packet.side] if q_packet is not None else None
                decision = choose_paper_source(selected.side if selected is not None else None, q_side)
                if decision in ("conflict", "q24l"):
                    # Make the selection before either route can claim the same account.
                    fields = {"source": "q24l", "side": q_packet.side, "signal_id": q_packet.signal_id}
                    if decision == "conflict":
                        q24l_route.consume(q_packet)
                        source = source_fields_by_profile[selected_source.profile]["source"]
                        conflict = ({"ib3c_side": selected.side} if source == "ib3c"
                                    else {"conflicting_source": source, "conflicting_side": selected.side})
                        journal.record("combined_signal_conflict", **conflict, **fields)
                    elif dry:
                        q24l_route.consume(q_packet)
                        journal.record("combined_test_signal", **fields)
                        log(f"Q24L {q_packet.side} signal (TEST - no click)")
                    elif q24l_route.reserve(q_packet):
                        q24l_was_busy = True
                        journal.record("combined_route_reserved", **fields)
                    else:
                        journal.record("combined_signal_skipped", reason="Q24L intent no longer eligible", **fields)
                    if selected_source is not None:
                        selected_source.selected = None
                    selected = None
            if selected is not None and not account_requalified:
                selected_source.messages.append("Combined Paper paused: shared Paper slot unavailable")
                selected_source.selected = selected = None
            if not active:
                if scanners and (next_status is None or time.monotonic() >= next_status):
                    detail = ("; ".join(f"{s.profile}: {(view.signal_chart_reasons or {}).get(s.profile, 'unavailable')}"
                                        for s in scanners) if separate_signal_bounds else guard.monitor.latest.reason)
                    if waiting_for_paper:
                        if view.page_ok and (view.broker, view.account) == (combined_broker, combined_profile.account):
                            detail = f"Waiting for the selected {combined_broker} window in the foreground"
                        else:
                            detail = f"Selected {combined_broker} account or page unverified: {view.reason}"
                    elif not paper_chart_ready:
                        detail = f"Waiting for Chart #4 on {combined_profile.contract} at one second"
                        if last_paper_chart_setup:
                            detail += f" ({last_paper_chart_setup})"
                        elif view.position != "flat" or view.working_orders != 0:
                            detail += "; verify the selected account is flat with zero working orders"
                    journal.record("scan_unavailable", reason=detail)
                    log("WAIT SCAN: " + detail)
                    next_status = time.monotonic() + 5
                time.sleep(.01)
                continue
            now = active[-1].now
            source_fields = dict(source_fields_by_profile[selected_source.profile]) if selected_source else {}
            if selected_source and selected_source.selected_packet is not None:
                source_fields.update(panel_event_fields(selected_source.selected_packet))
            if guard.reason != last_guard_reason:
                scope_fields = ({"quote_preset": account_view.quote_preset,
                                 "execution_contract": account_view.execution_contract}
                                if combined_run or active_account else {})
                journal.record("position_guard", reason=guard.reason, phase=guard.phase,
                               position=account_view.position,
                               quantity=account_view.quantity,
                               working_orders=account_view.working_orders,
                               read_detail=account_view.reason,
                               entry_surface_clear=account_view.entry_surface_clear,
                               surface_detail=account_view.surface_detail,
                               positions_bounds=account_view.positions_bounds,
                               realized_pnl=account_view.realized_pnl,
                               release_evidence=guard.release_evidence,
                               entry_observed_at=account_view.entry_observed_at,
                               activity_observed_at=guard.activity_at,
                               entry_allowed=account_allowed, **scope_fields)
                last_guard_reason = guard.reason
            if selected is not None and not account_allowed and pending_order is None and post_entry is None:
                account_allowed = guard.refresh_for_signal(account_view)
                journal.record("signal_guard_recheck", entry_allowed=account_allowed, reason=guard.reason,
                               **source_fields)
            if selected is not None and (not account_allowed or pending_order is not None or post_entry is not None):
                reason = guard.reason if not account_allowed else "BLOCKED: waiting for post-entry account verification"
                selected_source.messages.append(reason + "; new signal discarded")
                selected = None
                selected_source.selected = None
            # Do the action before console output: slow terminal rendering must
            # not hold up an otherwise ready click. enter() logs after clicking.
            if selected is not None:
                scan_region = selected_source.region
                seen_at = selected_source.first_seen_at(selected)
                brr_selected = selected_source.profile == BRR_PROFILE
                video_selected = selected_source.profile in VIDEO_PROFILES
                minute_limit_route = minute_limit_routes.get(selected_source.profile)
                if not dry:
                    source_fields["attempt_id"] = uuid.uuid4().hex
                    if q24l_route is not None:
                        guard.monitor.consume_paper_dock_ownership()
                journal.record("signal_selected", side=selected.side,
                               screen_x=scan_region["left"] + selected.x,
                               screen_y=scan_region["top"] + selected.y,
                               first_seen_monotonic=seen_at, selected_monotonic=now, **source_fields)
                if dry:
                    journal.record("test_signal", side=selected.side, **source_fields)
                    if ib3c_forward_all_day:
                        packet = selected_source.selected_packet
                        quote_view = (guard.monitor.fresh(timeout=0.75)
                                      if packet.breakout_ticks is not None else account_view)
                        quote_chart = (quote_view.signal_chart_bounds or {}).get(selected_source.profile)
                        same_signal = (packet.breakout_ticks is not None and quote_view.foreground
                                       and (quote_view.broker, quote_view.account) == (combined_broker, combined_profile.account)
                                       and quote_chart is not None and tuple(quote_chart) == tuple(selected_source.bounds)
                                       and selected_source.verify_selected(sct, bounds=quote_chart))
                        observation = observe_breakout(packet, quote_view, time.monotonic(), same_signal=same_signal)
                        journal.record("ib3c_breakout_observation", side=selected.side, **observation, **source_fields)
                        detail = ""
                        if "entry_side_quote" in observation:
                            detail = (f"; {selected.side.upper()} quote={observation['entry_side_quote']}"
                                      f"; level={observation['breakout_level']}")
                        log("TEST IB3C breakout: " + observation["status"] + detail)
                elif minute_limit_route is not None:
                    def fresh_minute_signal(reader):
                        current = reader.read(include_entry=False)
                        bounds = (current.signal_chart_bounds or {}).get(selected_source.profile)
                        return (bounds is not None and current.page_ok and current.foreground
                                and (current.broker, current.account) == (combined_broker, combined_profile.account)
                                and selected_source.verify_selected(sct, bounds=bounds,
                                                                    event_max_age=ENTRY_WINDOW_SECONDS))

                    success = minute_limit_route.start_signal(selected_source.selected_packet, account_view, journal,
                                                              signal_check=fresh_minute_signal)
                elif brr_selected:
                    def fresh_brr_plan():
                        current = guard.monitor.fresh()
                        bounds = (current.signal_chart_bounds or {}).get(BRR_PROFILE)
                        return (bounds is not None and current.page_ok and current.foreground
                                and (current.broker, current.account) == (combined_broker, combined_profile.account)
                                and selected_source.verify_selected(sct, bounds=bounds))

                    journal.record("brr_stop_attempt", side=selected.side, **source_fields)
                    success = brr_route.start(selected_source.selected_packet, fresh_brr_plan, journal)
                elif video_selected:
                    from video_strategy_broker import VideoMarketPlan, VideoProtectionCheck, enter_video_market

                    packet = selected_source.selected_packet
                    video_plan = VideoMarketPlan(packet.route, packet.ticker, packet.side, packet.bar_close,
                                                 packet.stop_ticks, packet.reward)
                    journal.record("video_market_attempt", side=selected.side, **source_fields)
                    success = enter_video_market(cfg, video_plan, guard, source_profile=selected_source.profile,
                                                 source_bounds=selected_source.bounds,
                                                 signal_check=lambda: selected_source.verify_selected(sct),
                                                 ticket_signal_check=lambda bounds: selected_source.verify_selected(sct, bounds=bounds))
                    refusal = {"reason": guard.reason} if not success else {}
                    journal.record("video_market_dispatch", side=selected.side,
                                   automation_completed=bool(success), execution_verified=False,
                                   **refusal, **source_fields)
                    if not success:
                        log(f"{selected_source.profile}: {guard.reason}")
                else:
                    journal.record("click_attempt", side=selected.side, use_ticket=cfg["use_ticket"], **source_fields)
                    try:
                        entry_cfg = (dict(cfg, active_signal_profile=selected_source.profile,
                                          active_signal_bounds=selected_source.bounds) if separate_signal_bounds else cfg)
                        checks = {"signal_check": lambda: selected_source.verify_selected(sct)} if selected_source.live_panel else {}
                        if ib3c_forward_paper is not None:
                            checks["expected_quantity"] = account_view.quantity
                        if entry_cfg["position_guard"].get("tradovate_market_ticket"):
                            checks["ticket_signal_check"] = lambda bounds: selected_source.verify_selected(sct, bounds=bounds)
                        success = enter(entry_cfg, selected.side, signal_seen_at=seen_at, guard=guard, **checks)
                    except BaseException as error:
                        journal.record("click_interrupted", side=selected.side, error_type=type(error).__name__,
                                       execution_verified=False, **source_fields)
                        raise
                    if success and ib3c_forward_paper is not None:
                        source_fields["entry_quantity"] = guard.claimed_view.quantity
                        if preset_exits:
                            source_fields["entry_quote_preset"] = guard.claimed_view.quote_preset
                    journal.record("click_result", side=selected.side, automation_completed=bool(success),
                                   execution_verified=False, **source_fields)
                    if success is None:
                        journal.record("entry_refused", side=selected.side, reason=guard.reason, **source_fields)
                    elif not success:
                        log("Stopped after failed order attempt. Inspect/close the ticket before restarting.")
                        break
                if dry or success:
                    last_trade = time.monotonic()
                    if not dry and not (brr_selected or minute_limit_route is not None):
                        pending_order = PendingOrderCheck(selected.side, source_fields, last_trade)
                        if video_selected:
                            post_entry = VideoProtectionCheck(video_plan, guard.claimed_view, guard.dispatched_at,
                                                              success.initial_target, source_fields)
                        elif not instagram_entry:
                            minute_market_entry = combined_run and selected_source.profile in (LH_PROFILE, OB_PROFILE)
                            protection = ({"fill_relative_paper": True}
                                          if minute_market_entry or not preset_exits and ib3c_forward_paper is not None
                                          and combined_broker == PAPER_BROKER else {})
                            if selected_scalping and combined_broker == "Tradovate":
                                protection["selected_tradovate"] = True
                            post_entry = PostEntryCheck(selected.side, source_fields, guard.claimed_view,
                                                       guard.dispatched_at, bracket_ticks,
                                                       dynamic_paper_stop=(ib3c_forward_paper is None and combined_run
                                                                           and selected_source.profile == "triangles"),
                                                       lh_dynamic_stop=combined_run and selected_source.profile == LH_PROFILE,
                                                       **protection)
                    prefix = f"[{selected_source.profile}] " if multiple_sources else ""
                    log(prefix + f"{selected.side.upper()} signal detected at screen x={scan_region['left'] + selected.x:.1f}, "
                        f"y={scan_region['top'] + selected.y:.1f}" + (" (TEST - no click)" if dry else ""))
            for source in active:
                fields = source_fields_by_profile[source.profile]
                messages = source.tracker.messages + source.messages
                for message in messages:
                    packet = source.confirmed_packet
                    event_fields = dict(side=packet.side, **panel_event_fields(packet)) if packet is not None else {}
                    journal.record("signal_skipped", reason=message, **fields, **event_fields)
                    log((f"[{source.profile}] " if multiple_sources else "") + message)
                if dry and (source.observation_slot == 0 or source.fresh):
                    try:
                        evidence = save_test_observation(source.img, source.frame_cfg, source.markers,
                                                         source.selected, messages, source.observation_slot)
                        label = "startup baseline" if source.observation_slot == 0 else "candidate evidence"
                        log(f"TEST {label}: {evidence}")
                        journal.record("test_evidence", path=str(evidence), **fields)
                    except OSError as error:
                        log(f"TEST evidence could not be saved: {error}")
                    source.observation_slot += 1
            if london_observer is not None:
                minute_frame = next((source.img for source in active if source.profile == LH_PROFILE), None)
                if minute_frame is not None:
                    observation = london_observer.observe(minute_frame, guard.monitor.latest,
                                                          time.time(), time.monotonic())
                    if observation is not None:
                        journal.record("london_signal_observed", **observation)
                        log(f"London observed {observation['side']} at {observation['reference_price']}")
                        if london_route is not None:
                            from london_paper import LondonPlan

                            london_plan = LondonPlan(observation["contract"], observation["side"],
                                                     observation["bar_close"], observation["reference_ticks"],
                                                     observation["stop_ticks"])
                if london_plan is not None:
                    wall_now = time.time()
                    if (existing_contender or limit_busy or brr_busy or brr_route and brr_route.busy
                            or q24l_route and q24l_route.busy or not account_requalified or not minute_chart_ready
                            or pending_order is not None or post_entry is not None
                            or last_trade is not None and time.monotonic() - last_trade < cooldown
                            or wall_now >= london_plan.close + 6):
                        journal.record("london_entry_skipped", close=london_plan.close,
                                       reason="shared slot unavailable, existing signal, cooldown or expiry")
                        london_plan = None
                    elif london_plan.admission(wall_now):
                        if ((account_allowed or guard.refresh_for_signal(account_view))
                                and london_route.start(london_plan, journal)):
                            last_trade = time.monotonic()
                        london_plan = None
            if next_status is None or now >= next_status:
                if london_observer is not None:
                    journal.record("london_observation_status", status=london_observer.tracker.reason)
                for source in scanners:
                    fields = source_fields_by_profile[source.profile]
                    if source not in active:
                        reason = (view.signal_chart_reasons or {}).get(source.profile, "Signal chart unavailable")
                        log(f"WAIT SCAN [{source.profile}]: {reason}")
                        journal.record("scan_unavailable", reason=reason, **fields)
                        continue
                    buys = sum(marker.side == "buy" for marker in source.markers)
                    sells = sum(marker.side == "sell" for marker in source.markers)
                    entry_status = paper_pause_reason if source.profile in paused_paper_sources else guard.reason
                    minute_limit_route = minute_limit_routes.get(source.profile)
                    if minute_limit_route is not None:
                        fields = dict(fields, execution_mode="paper_limit",
                                      execution_quote_fresh=minute_limit_route.plan_class.has_fresh_quote(
                                          account_view, combined_profile.contract, time.monotonic()))
                    journal.record("scan_status", buy_count=buys, sell_count=sells,
                                   cooldown_remaining=source.remaining, position_guard=entry_status,
                                   reservation_phase=guard.phase,
                                   signal_mode=source.cfg.get("signal_mode", "markers"),
                                   signal_status=source.panel_status if source.live_panel else "visual markers", **fields)
                    prefix = f"[{source.profile}] " if multiple_sources else ""
                    status = source.panel_status if source.live_panel else f"visible BUY {source.shape}s={buys}, SELL {source.shape}s={sells}"
                    contract_status = account_view.execution_contract or "unverified"
                    log(f"SCAN: {prefix}{status}; STATUS ONLY; execution contract={contract_status}; {entry_status}")
                next_status = now + 5
            sleep_for = poll_interval - (time.monotonic() - frame_started)
            if sleep_for > 0:
                time.sleep(sleep_for)
        if pending_order is not None and not pending_order.timeout_reported:
            pending_order.report_unverified(journal, "stopped_before_acknowledgment")
        if post_entry is not None:
            post_entry.finish(journal, "stopped_before_verification")
            if post_entry.paper_stop is not None:
                post_entry.paper_stop.stop(journal, "bot_stopped")
    print("Stopped.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", choices=["calibrate", "calibrate-region", "calibrate-buttons",
                        "calibrate-colors", "calibrate-ticket", "check-ticket", "check-position",
                        "reset-position-lock", "init-ob", "run", "test"])
    parser.add_argument("--indicator", choices=["triangles", "ob-circles", "both"], default="triangles",
                        help="Detector and separate calibration profile (default: triangles)")
    parser.add_argument("--strategy", default=None,
                        help="User-declared chart version, e.g. 5sec-regime or 5sec-reversed-regime")
    parser.add_argument("--test-seconds", type=float, default=None,
                        help="Stop a read-only TEST automatically after this many seconds")
    parser.add_argument("--signal-mode", choices=["markers", "live-panel"], default=None,
                        help="live-panel reads timestamped fixed Pine tables, independent of chart panning")
    parser.add_argument("--reset-position-lock", action="store_true",
                        help="Verify flat/no-orders/quantity 1 and clear the reservation before RUN; simulate in TEST")
    parser.add_argument("--paper-once", action="store_true",
                        help="Accept one automatic signal on Paper Trading, verify its exits, and stop")
    paper_modes = parser.add_mutually_exclusive_group()
    paper_modes.add_argument("--with-q24l-paper", action="store_true",
                             help="Run the combined Q24L and IB3C executor on ROI 2026 FULL SCALPING Paper")
    paper_modes.add_argument("--paper-mnq", action="store_true",
                             help="Run IB3C on the verified MNQ chart and TradingView Paper account")
    paper_modes.add_argument("--selected-scalping", choices=["NQ", "MNQ"],
                             help="Run the scalping strategies on the account selected in TradingView")
    parser.add_argument("--scalping-strategy", choices=(*SCALPING_STRATEGY_LABELS, *SCALPING_STRATEGY_ALIASES),
                        help="Choose one strategy or a group. IB3C runs separately from the groups.")
    parser.add_argument("--ib3c-forward-paper", choices=FORWARD_ARMS,
                        help="Run or observe the fixed-stop IB3C feed on Paper Trading")
    parser.add_argument("--ib3c-forward-selected-account", action="store_true",
                        help="Use the selected TradingView account for the IB3C forward feed")
    parser.add_argument("--ib3c-forward-all-day", action="store_true",
                        help="Enable unfiltered NQ or MNQ longs and shorts at all hours until manually stopped")
    parser.add_argument("--with-q24l-mnq-paper", action="store_true",
                        help="Accept the dedicated Q24L dated MNQ feed alongside IB3C in --paper-mnq")
    parser.add_argument("--with-lh-paper", action="store_true",
                        help="Accept LH 1-5-15 signals alongside the selected NQ/MNQ combined mode")
    parser.add_argument("--active-account", choices=["NQ", "MNQ"],
                        help="Run or observe IB3C on the selected supported TradingView account and contract")
    args = parser.parse_args(argv)
    paper_run = args.with_q24l_paper or args.paper_mnq
    combined_run = paper_run or args.selected_scalping is not None
    if args.active_account and (combined_run or args.command not in ("run", "test") or args.indicator != "triangles"
                                or args.paper_once or args.reset_position_lock or args.signal_mode == "markers"):
        parser.error("--active-account requires triangles run/test with Live Panel, without Paper flags or a lock reset")
    if args.with_q24l_mnq_paper and not args.paper_mnq:
        parser.error("--with-q24l-mnq-paper requires --paper-mnq")
    if args.with_lh_paper and not combined_run:
        parser.error("--with-lh-paper requires a combined NQ/MNQ mode")
    if args.scalping_strategy is not None and not args.selected_scalping:
        parser.error("--scalping-strategy requires --selected-scalping")
    if args.ib3c_forward_paper and (args.selected_scalping not in FORWARD_INSTRUMENTS or args.scalping_strategy != "ib3c"
                                    or args.with_lh_paper):
        parser.error("--ib3c-forward-paper requires --selected-scalping NQ or MNQ and --scalping-strategy ib3c")
    if args.ib3c_forward_selected_account and not args.ib3c_forward_paper:
        parser.error("--ib3c-forward-selected-account requires --ib3c-forward-paper")
    if args.ib3c_forward_all_day and (args.ib3c_forward_paper != "control"
                                     or args.selected_scalping not in FORWARD_INSTRUMENTS):
        parser.error("--ib3c-forward-all-day requires --ib3c-forward-paper control and --selected-scalping NQ or MNQ")
    if args.scalping_strategy in (LONDON_OBSERVATION, LONDON_TRADING) and args.selected_scalping != "NQ":
        parser.error("London was calibrated only for NQ")
    if args.signal_mode is not None and args.command not in ("run", "test"):
        parser.error("--signal-mode is supported only with run or test")
    if args.reset_position_lock and args.command not in ("run", "test"):
        parser.error("--reset-position-lock is supported only with run or test")
    if args.paper_once and (args.command != "run" or args.reset_position_lock):
        parser.error("--paper-once requires RUN without --reset-position-lock")
    if combined_run and (args.command not in ("run", "test") or args.indicator != "triangles"
                      or args.reset_position_lock or args.paper_once or args.signal_mode == "markers"):
        parser.error("Combined NQ/MNQ requires triangles run/test with Live Panel and without reset or --paper-once")
    if args.test_seconds is not None and (args.command != "test" or not 0 < args.test_seconds <= 120):
        parser.error("--test-seconds requires TEST and a duration in (0, 120]")
    if args.strategy is not None:
        import re
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", args.strategy):
            parser.error("--strategy must be 1-80 ASCII letters, digits, dots, underscores or hyphens")
        if args.command not in ("run", "test"):
            parser.error("--strategy is supported only with run or test")
    cmd = args.command
    if args.indicator == "both" and cmd not in ("run", "test"):
        parser.error("--indicator both supports run/test; calibrate each profile separately")
    if cmd == "init-ob" and args.indicator != "triangles":
        parser.error("init-ob copies the triangle profile; omit --indicator for this command")
    if args.indicator in ("ob-circles", "both") and not os.path.isfile(OB_CFG_FILE):
        parser.error("OB profile is missing; run: py nq_triangle_bot.py init-ob")
    run_options = {"strategy_tag": args.strategy}
    if args.signal_mode is not None:
        run_options["signal_mode"] = args.signal_mode
    if args.reset_position_lock:
        run_options["reset_on_start"] = True
    if args.paper_once:
        run_options["paper_once"] = True
    if args.with_q24l_paper:
        run_options["with_q24l_paper"] = True
    if args.paper_mnq:
        run_options["paper_mnq"] = True
    if args.with_q24l_mnq_paper:
        run_options["with_q24l_mnq_paper"] = True
    if args.with_lh_paper:
        run_options["with_lh_paper"] = True
    if args.active_account:
        run_options["active_account"] = args.active_account
    if args.selected_scalping:
        run_options["selected_scalping"] = args.selected_scalping
    if args.scalping_strategy:
        run_options["scalping_strategy"] = args.scalping_strategy
    if args.ib3c_forward_paper:
        run_options["ib3c_forward_paper"] = args.ib3c_forward_paper
    if args.ib3c_forward_all_day:
        run_options["ib3c_forward_all_day"] = True
    if args.ib3c_forward_selected_account:
        run_options["ib3c_forward_selected_account"] = True
    if paper_run:
        run_options["use_selected_paper"] = True
    if combined_run and args.command == "run" and not args.ib3c_forward_paper:
        run_options["prepare_paper_chart"] = True

    def launch(**kwargs):
        try:
            desktop_awake = nullcontext()
            if combined_run:
                # The UIA library shares a COM client. Both readers must use the
                # same multithreaded apartment, initialized before either starts.
                sys.coinit_flags = 0  # COINIT_MULTITHREADED
                import uiautomation as auto

                auto.GetRootControl()
                if args.command == "run":
                    from paper_watch_awake import keep_paper_watch_awake

                    desktop_awake = keep_paper_watch_awake()
            with desktop_awake:
                run(**kwargs)
        except StartupResetError as error:
            parser.exit(2, f"STARTUP RESET REFUSED: {error}. No order clicks; run not started.\n")
        except (CombinedPaperHalted, BrrBrokerError) as error:
            parser.exit(2, f"COMBINED SCALPING STOPPED: {error}. See the run journal.\n")
        except ValueError as error:
            parser.exit(2, f"CONFIGURATION REFUSED: {error}. No order clicks; run not started.\n")
    with indicator_profile(args.indicator):
        try:
            dispatch_command(cmd, launch, run_options, args.test_seconds, parser)
        except PaperStrategyHandoffBlocked as error:
            parser.exit(2, f"PAPER HANDOFF REFUSED: {error}. No order clicks.\n")


def dispatch_command(cmd, launch, run_options, test_seconds, parser):
    if cmd == "init-ob":
        init_ob_profile()
    elif cmd == "calibrate":
        calibrate()
    elif cmd == "calibrate-region":
        calibrate_region()
    elif cmd == "calibrate-buttons":
        calibrate_buttons()
    elif cmd == "calibrate-colors":
        calibrate_colors()
    elif cmd == "calibrate-ticket":
        calibrate_ticket()
    elif cmd == "check-ticket":
        check_ticket()
    elif cmd == "check-position":
        check_position()
    elif cmd == "reset-position-lock":
        check_position(reset=True)
    elif cmd == "run":
        launch(**run_options)
    elif cmd == "test":
        if test_seconds is not None:
            launch(dry=True, test_seconds=test_seconds, **run_options)
        else:
            launch(dry=True, **run_options)
    else:
        parser.print_help()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped by Ctrl+C. No further order clicks.")
