"""Opt-in IB3C research signal transport and session admission."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from functools import lru_cache
import re
from zoneinfo import ZoneInfo

from live_signal_panel import MAGIC, Packet, PanelError, checksum, unpack
from paper_strategy_handoff import PAPER_BROKER


FORWARD_MAGIC = b"RBF1"
BREAKOUT_MAGIC = b"RBF2"
TICK_SIZE = Decimal("0.25")
MAX_BREAKOUT_QUOTE_AGE = 0.25
FORWARD_MAX_CONTRACTS = {"NQ": 4, "MNQ": 8}
FORWARD_INSTRUMENTS = tuple(FORWARD_MAX_CONTRACTS)
FORWARD_ARMS = ("control", "filtered")


@dataclass(frozen=True)
class ForwardPacket(Packet):
    extension_passes: bool
    breakout_ticks: int | None = None

    @property
    def key(self):
        return (*super().key, self.extension_passes, self.breakout_ticks)


def unpack_forward(data):
    """Read the research frame without admitting it through the standard decoder."""
    if len(data) != 52 or data[:4] not in (FORWARD_MAGIC, BREAKOUT_MAGIC) or data[5] not in (0, 3, 7):
        raise PanelError("Unknown IB3C forward format")
    if checksum(data[:46]) != data[46:50]:
        raise PanelError("IB3C forward panel checksum failed")
    extension_passes = data[5] == 7
    plain = bytearray(data)
    plain[:4] = MAGIC
    plain[5] &= 3
    breakout_ticks = None
    if data[:4] == BREAKOUT_MAGIC:
        # Dated CME_MINI NQ/MNQ tickers leave three checksum-covered padding bytes.
        if not 1 <= data[8] <= 17:
            raise PanelError("Invalid IB3C breakout frame ticker length")
        breakout_ticks = int.from_bytes(data[26:29], "big") or None
        plain[26:29] = b"\0\0\0"
    plain[46:50] = checksum(plain[:46])
    packet = unpack(plain)
    if packet.profile != 1 or packet.interval != 1 or (extension_passes and packet.side != "buy"):
        raise PanelError("Inconsistent IB3C forward event")
    if data[:4] == BREAKOUT_MAGIC and (
            not re.fullmatch(r"CME_MINI:M?NQ[HMUZ]20\d{2}", packet.ticker)
            or (packet.side is None) != (breakout_ticks is None)):
        raise PanelError("Inconsistent IB3C breakout level")
    return ForwardPacket(**vars(packet), extension_passes=extension_passes, breakout_ticks=breakout_ticks)


def observe_breakout(packet, view, now, *, same_signal):
    """Classify a TEST-only quote against the confirmed signal's frozen level."""
    if packet.breakout_ticks is None:
        return {"status": "level_unavailable"}
    level = TICK_SIZE * packet.breakout_ticks
    result = {"breakout_level": str(level)}
    if view.broker == PAPER_BROKER:
        quote, observed_at = view.paper_quote, view.paper_quote_at
    else:
        quote, observed_at = view.execution_quote, view.execution_quote_at
    if (view.broker not in (PAPER_BROKER, "Tradovate") or not view.page_ok or not view.foreground
            or not view.entry_surface_clear or f"CME_MINI:{view.execution_contract}" != packet.ticker
            or quote is None or observed_at is None or not 0 <= now - observed_at <= MAX_BREAKOUT_QUOTE_AGE):
        return dict(result, status="quote_unavailable")
    if not same_signal:
        return dict(result, status="signal_changed_or_stale")
    bid, ask = quote
    # The entry-side quote is the price available to buy or sell, before slippage.
    price = ask if packet.side == "buy" else bid
    intact = price > level if packet.side == "buy" else price < level
    return dict(result, status="intact" if intact else "lost", bid=str(bid), ask=str(ask),
                entry_side_quote=str(price), quote_age_ms=round((now - observed_at) * 1000))


@lru_cache(maxsize=1)
def _israel_zone():
    return ZoneInfo("Asia/Jerusalem")


def israel_time(stamp):
    return datetime.fromtimestamp(stamp, _israel_zone())


def forward_window(stamp):
    current = israel_time(stamp)
    start = current.replace(hour=18, minute=0, second=0, microsecond=0)
    return current.date(), start.timestamp(), start.replace(hour=19).timestamp()


def forward_paper_binding(binding, instrument, contract, account, broker):
    """Require the foreground-selected Paper scope and bind its exact dated feed."""
    from combined_paper import IB3C_PRESET

    if (instrument not in FORWARD_INSTRUMENTS or not isinstance(contract, str)
            or not re.fullmatch(instrument + r"[HMUZ]20\d{2}", contract)
            or broker != PAPER_BROKER or binding.get("enabled") is not True
            or binding.get("paper_only") is not True or binding.get("broker") != PAPER_BROKER
            or binding.get("account_type") != "paper" or binding.get("account_detection") != "configured"
            or binding.get("tradovate_demo_only") or binding.get("tradovate_market_ticket")
            or binding.get("expected_quote_preset") != IB3C_PRESET
            or binding.get("entry_requires_foreground") is not True
            or not account or binding.get("account") != account
            or binding.get("expected_execution_contract") != contract):
        raise ValueError("IB3C Long requires the verified selected Paper account and exact dated NQ/MNQ contract")
    dated = f"Chart for CME_MINI:{contract}, 1 second"
    return dict(binding, chart_description=dated, chart_descriptions=[dated])


def forward_execution_binding(cfg, instrument, contract, account, broker, *,
                              use_selected_account=False, use_selected_preset=False):
    """Use the selected account and visible preset with the same dated IB3C feed."""
    from combined_paper import IB3C_PRESET
    from position_guard import selected_tradovate_market_scope

    binding = cfg["position_guard"]
    if use_selected_preset and not use_selected_account:
        raise ValueError("Selecting the preset requires the selected-account IB3C mode")
    if not use_selected_account or broker == PAPER_BROKER:
        route = forward_paper_binding(binding, instrument, contract, account, broker)
        if use_selected_preset:
            route.pop("expected_quote_preset")
            route["use_selected_quote_preset"] = True
        return route
    if (instrument not in FORWARD_INSTRUMENTS or not isinstance(contract, str)
            or not re.fullmatch(instrument + r"[HMUZ]20\d{2}", contract)
            or broker != "Tradovate" or (binding.get("account"), binding.get("broker")) != (account, broker)
            or binding.get("expected_execution_contract") != contract
            or binding.get("entry_requires_foreground") is not True
            or binding.get("chart_name") != "Chart #4" or not selected_tradovate_market_scope(cfg)):
        raise ValueError("IB3C requires the selected TradingView account and exact dated NQ/MNQ contract")
    dated = f"Chart for CME_MINI:{contract}, 1 second"
    preset = ({"use_selected_quote_preset": True} if use_selected_preset
              else {"expected_quote_preset": IB3C_PRESET})
    return dict(binding, chart_description=dated, chart_descriptions=[dated],
                tradovate_market_ticket=False, tradovate_one_click=True, **preset)


def forward_accepts(packet, arm, expected_date, wall):
    """Admit fresh signals for all-day NQ/MNQ or the timed long-only experiment."""
    if (not isinstance(packet, ForwardPacket) or packet.flags != 3 or packet.side not in ("buy", "sell")
            or arm not in FORWARD_ARMS or not packet.event_fresh(wall)):
        return False
    if expected_date is None:
        return arm == "control"
    if packet.side != "buy" or (arm == "filtered" and not packet.extension_passes):
        return False
    signal = israel_time(packet.bar_close)
    current = israel_time(wall)
    return signal.date() == current.date() == expected_date and signal.hour == current.hour == 18
