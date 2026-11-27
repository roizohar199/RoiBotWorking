"""Binding and signal selection for the shared scalping Paper run."""

from argparse import ArgumentTypeError, Namespace
import json
import re

from bot_launcher import ROOT, read_q24l_config
from live_signal_panel import BRR_PROFILE, INSTAGRAM_ENTRY_PROFILE, OB_PROFILE, VIDEO_PROFILES
from paper_strategy_handoff import PAPER_BROKER
from q24l_paper import Q24LPaperError, paper_binding, source_zone


SCALPING_LAYOUT = "ROI 2026 FULL SCALPING"
IB3C_PRESET = "ROI MARKET40/30"
IB3C_BRACKET_TICKS = {"take_profit": 40, "stop_loss": 30}
LH_PROFILE = "lh-1-5-15"


def _calibrated_scalping_page():
    path = ROOT / "nq_bot_config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    binding = config.get("position_guard") if isinstance(config, dict) else None
    page = binding.get("page_url") if isinstance(binding, dict) else None
    if isinstance(page, str) and re.fullmatch(r"https://www\.tradingview\.com/chart/[A-Za-z0-9]+/", page):
        return page
    return None


SCALPING_PAGE = _calibrated_scalping_page() or "https://www.tradingview.com/chart/ScalpingFixture/"


def load_combined_paper(cfg, *, config_path=None):
    """Pin both routes to the same approved Paper account and existing chart."""
    binding = cfg.get("position_guard", {})
    if (binding.get("window_title") != SCALPING_LAYOUT or binding.get("page_url") != SCALPING_PAGE
            or binding.get("chart_name") != "Chart #4"
            or binding.get("chart_description") != "Chart for CME_MINI:NQ1!, 1 second"
            or binding.get("tradovate_demo_only") or cfg.get("use_ticket")
            or cfg.get("fill_bracket_ticks") != IB3C_BRACKET_TICKS):
        raise ValueError("Combined Paper requires ROI 2026 FULL SCALPING, IB3C Chart #4 and the 40/30 preset")
    try:
        values = read_q24l_config(config_path)
        profile = Namespace(page=SCALPING_PAGE, layout=SCALPING_LAYOUT, account=values["account"], broker=PAPER_BROKER,
                            contract=values["contract"], paper_clock_offset=source_zone(values["paper_clock_offset"]))
        paper_binding(profile)
    except (OSError, ValueError, TypeError, ArgumentTypeError, Q24LPaperError) as error:
        raise ValueError("Combined Paper requires a valid Q24L Paper account configuration") from error
    binding = dict(binding, chart_descriptions=[binding["chart_description"],
                                               f"Chart for CME_MINI:{profile.contract}, 1 second"])
    return dict(cfg, position_guard=_paper_scope(binding, profile)), profile


def _paper_scope(binding, profile):
    pinned = {**binding, "enabled": True, "paper_only": True, "account_detection": "configured",
              "broker": PAPER_BROKER, "account": profile.account, "account_type": "paper",
              "entry_requires_foreground": True,
              "expected_quote_preset": IB3C_PRESET, "expected_execution_contract": profile.contract}
    pinned.pop("accounts", None)
    return pinned


def load_mnq_paper(cfg, *, config_path=None):
    """Use the same Paper account and delivery month for the IB3C micro contract."""
    cfg, profile = load_combined_paper(cfg, config_path=config_path)
    profile.contract = "M" + profile.contract
    continuous = "Chart for CME_MINI:MNQ1!, 1 second"
    dated = f"Chart for CME_MINI:{profile.contract}, 1 second"
    cfg["position_guard"].update(chart_description=continuous, chart_descriptions=[continuous, dated],
                                 expected_execution_contract=profile.contract)
    return cfg, profile


def load_active_ib3c(cfg, instrument):
    """Use the calibrated rollover month and the broker account selected in TradingView."""
    binding = cfg.get("position_guard", {})
    if (instrument not in ("NQ", "MNQ") or binding.get("window_title") != SCALPING_LAYOUT
            or binding.get("page_url") != SCALPING_PAGE or binding.get("chart_name") != "Chart #4"
            or binding.get("tradovate_demo_only") or binding.get("paper_only")
            or binding.get("expected_quote_preset") or cfg.get("use_ticket") or not cfg.get("scan_bound_chart")):
        raise ValueError("Active-account IB3C requires the calibrated one-click Chart #4 in ROI 2026 FULL SCALPING")
    descriptions = set(binding.get("chart_descriptions", ())) | {binding.get("chart_description", "")}
    suffixes = {match[1] for description in descriptions
                if isinstance(description, str)
                and (match := re.fullmatch(r"Chart for CME_MINI:M?NQ([HMUZ]20[0-9]{2}), 1 second", description))}
    if len(suffixes) != 1:
        raise ValueError("Active-account IB3C requires one calibrated dated NQ/MNQ contract")
    contract = instrument + suffixes.pop()
    dated = f"Chart for CME_MINI:{contract}, 1 second"
    continuous = f"Chart for CME_MINI:{instrument}1!, 1 second"
    selected = dict(binding, account_detection="active", expected_execution_contract=contract,
                    chart_description=dated, chart_descriptions=[dated, continuous],
                    entry_requires_foreground=True)
    for key in ("account", "broker", "account_type", "accounts"):
        selected.pop(key, None)
    return dict(cfg, position_guard=selected)


def load_selected_scalping(cfg, instrument, *, config_path=None, ib3c_only=False, q24l_enabled=True):
    """Use the calibrated contract and the operator's current TradingView selection."""
    from paper_chart_setup import selected_scalping_account

    if cfg.get("fill_bracket_ticks") != IB3C_BRACKET_TICKS:
        raise ValueError("Scalping requires calibrated 40/30 bracket ticks")
    discovery = load_active_ib3c(cfg, instrument)
    chart_scope = discovery["position_guard"]
    profile = Namespace(contract=chart_scope["expected_execution_contract"])
    if q24l_enabled and not ib3c_only:
        settings = read_q24l_config(config_path, account_required=False)
        profile.paper_clock_offset = source_zone(settings["paper_clock_offset"])
    view = selected_scalping_account(discovery)
    profile.account, profile.broker = view.account, view.broker
    if view.broker == PAPER_BROKER:
        return dict(cfg, position_guard=_paper_scope(chart_scope, profile)), profile
    selected = dict(chart_scope, account=view.account, broker=view.broker,
                    tradovate_market_ticket=True, pin_selected_account=True)
    return dict(cfg, position_guard=selected), profile


def load_instagram_entry(cfg, instrument):
    """Bind one-click execution and 5-minute signals to the same dated contract."""
    from paper_chart_setup import selected_scalping_account

    cfg = load_active_ib3c(cfg, instrument)
    binding = cfg["position_guard"]
    contract = binding["expected_execution_contract"]
    view = selected_scalping_account(cfg)
    binding = dict(binding, account=view.account, broker=view.broker,
                   pin_selected_account=True, tradovate_market_ticket=False,
                   chart_descriptions=[binding["chart_description"]])
    profile = Namespace(contract=contract, account=view.account, broker=view.broker)
    return dict(cfg, position_guard=binding, fill_bracket_ticks=None), profile


def instagram_entry_source(cfg):
    binding = cfg["position_guard"]
    chart = f"Chart for CME_MINI:{binding['expected_execution_contract']}"
    minute = f"{chart}, 1 minute"
    source = dict(binding, chart_name="Chart #1", chart_description=minute,
                  chart_descriptions=[minute, f"{chart}, 5 minutes"])
    return dict(cfg, position_guard=source, indicator_profile=INSTAGRAM_ENTRY_PROFILE,
                signal_shape="triangle", signal_mode="live-panel", scan_bound_chart=True)


def lh_paper_source(cfg):
    """Bind the minute signal pane to the same instrument as execution."""
    return _minute_source(cfg, LH_PROFILE, "diamond")


def brr_paper_source(cfg):
    """Read BRR from the minute pane and bind its prices to the dated execution contract."""
    return _minute_source(cfg, BRR_PROFILE, "arrow")


def ob_scalping_source(cfg):
    """Read only the v6.1 closed-minute OB stream on the matching contract."""
    return _minute_source(cfg, OB_PROFILE, "circle")


def video_scalping_source(cfg, profile, *, observe=False, q24l_enabled=False):
    """Allow Q24L's continuous NQ host while requiring the exact dated wire ticker."""
    if profile not in VIDEO_PROFILES:
        raise ValueError(f"Unknown video strategy {profile}")
    contract = cfg["position_guard"].get("expected_execution_contract")
    shared_nq_host = q24l_enabled and isinstance(contract, str) and contract.startswith("NQ")
    return _minute_source(cfg, profile, "arrow", dated_only=not (observe or shared_nq_host))


def _minute_source(cfg, profile, shape, *, dated_only=False):
    binding = cfg["position_guard"]
    contract = binding.get("expected_execution_contract")
    instrument = re.fullmatch(r"(MNQ|NQ)[HMUZ]20\d{2}", contract or "")
    paper = binding.get("broker") == PAPER_BROKER and binding.get("paper_only") is True
    tradovate = (binding.get("broker") == "Tradovate" and binding.get("account_detection") == "active"
                 and binding.get("tradovate_market_ticket") is True)
    if (instrument is None or binding.get("window_title") != SCALPING_LAYOUT
            or binding.get("page_url") != SCALPING_PAGE or binding.get("tradovate_demo_only")
            or not (paper or tradovate) or not binding.get("account")):
        raise ValueError(f"{profile} requires a pinned NQ or MNQ scalping Paper or Tradovate configuration")
    continuous = f"Chart for CME_MINI:{instrument[1]}1!, 1 minute"
    dated = f"Chart for CME_MINI:{contract}, 1 minute"
    signal_binding = dict(binding, chart_name="Chart #1", chart_description=dated if dated_only else continuous,
                          chart_descriptions=[dated] if dated_only else [continuous, dated])
    return dict(cfg, position_guard=signal_binding, indicator_profile=profile, signal_shape=shape,
                signal_mode="live-panel", scan_bound_chart=True)


def paper_is_flat(guard, view, account, now, *, broker=PAPER_BROKER):
    """Require fresh shared account evidence before granting the Q24L slot."""
    return (guard.phase == "flat" and guard.flat_reads >= 2 and guard.account == view.account == account
            and guard.broker == view.broker == broker
            and view.page_ok and view.foreground and 0 <= now - view.observed_at <= 0.75
            and view.position == "flat" and view.working_orders == 0)


def choose_paper_source(ib3c_side, q24l_side):
    """Pick one candidate. Opposite directions in the same scan are discarded."""
    if q24l_side and ib3c_side and q24l_side != ib3c_side:
        return "conflict"
    if q24l_side:
        return "q24l"
    if ib3c_side:
        return "ib3c"
    return None
