"""TradingView account guard with post-entry account-tab inspection.

Entry permission requires positive evidence of FLAT, an empty working-order
badge, the bound account, the bound page, and the allowed entry quantity. A durable
reservation is written BEFORE the click. A reservation cannot expire by time.
"""
import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from entry_surface import DesktopQuoteReader
from paper_bracket_editor import amend_paper_bracket
from post_entry_verification import (
    PaperStopAdjustment,
    read_position_evidence, read_working_order_evidence, verify_post_entry,
)
from tradovate_bracket_editor import edit_tradovate_working_order

ROOT = Path(__file__).resolve().parent
EMPTY = "Nothing to show yet. Your account activity will appear here."
EMPTY_TEXTS = {EMPTY, "Make a trade to get started Buy or sell — choose your pill."}
EMPTY_TEXTS.add("Make a trade to get started Buy or sell — choose your pill. Sell or Buy")
MAX_FLAT_READ_GAP = 2.0
ORDER_ACK_TIMEOUT = 5.0
DATED_EXECUTION_CONTRACT = re.compile(r"(?:MNQ|NQ)[HMUZ]\d{4}")
SUPPORTED_ACTIVE_BROKERS = frozenset(("Paper Trading", "Tradovate"))


@dataclass(frozen=True)
class AccountView:
    observed_at: float
    account: str = ""
    broker: str = ""
    position: str = "unknown"
    quantity: int | None = None
    working_orders: int | None = None
    foreground: bool = False
    page_ok: bool = False
    reason: str = "Account view unavailable"
    buy_point: tuple | None = None
    sell_point: tuple | None = None
    entry_surface_clear: bool | None = None
    chart_bounds: tuple | None = None
    surface_detail: str = ""
    positions_bounds: tuple | None = None
    realized_pnl: str | None = None
    entry_observed_at: float | None = None
    signal_chart_bounds: dict | None = None
    signal_chart_reasons: dict | None = None
    account_type: str = "unknown"
    execution_contract: str | None = None
    position_evidence: tuple | None = None
    working_order_evidence: tuple | None = None
    broker_environment: str | None = None
    broker_account_origin: str | None = None
    quote_preset: str | None = None
    paper_quote: tuple[Decimal, Decimal] | None = None  # bid, ask on the bound execution chart
    paper_quote_at: float | None = None
    paper_empty_welcome: bool = False
    execution_quote: tuple[Decimal, Decimal] | None = None
    execution_quote_at: float | None = None


@dataclass(frozen=True)
class OrderAcknowledgment:
    source: str
    view: AccountView


@dataclass(frozen=True)
class _PaperPositionSnapshot:
    view: AccountView
    manager: object
    account_control: object
    positions_tab: object
    address: str


class EntryDispatchBlocked(RuntimeError):
    """An opted-in final entry check rejected the click before dispatch."""


def valid_quote_preset_binding(binding):
    label = binding.get("expected_quote_preset")
    contract = binding.get("expected_execution_contract")
    return ((binding.get("paper_only") is True or selected_tradovate_one_click(binding))
            and not binding.get("tradovate_demo_only")
            and isinstance(label, str) and bool(label) and " ".join(label.split()) == label
            and bool(binding.get("chart_description") or binding.get("chart_descriptions"))
            and ("expected_execution_contract" not in binding
                 or (isinstance(contract, str) and DATED_EXECUTION_CONTRACT.fullmatch(contract) is not None)))


def valid_active_entry_binding(binding):
    contract = binding.get("expected_execution_contract")
    return (isinstance(contract, str) and DATED_EXECUTION_CONTRACT.fullmatch(contract) is not None
            and bool(binding.get("chart_description") or binding.get("chart_descriptions")))


def selected_tradovate_one_click(binding):
    account = binding.get("account")
    return (binding.get("tradovate_one_click") is True
            and binding.get("broker") == "Tradovate" and binding.get("account_detection") == "active"
            and binding.get("pin_selected_account") is True
            and isinstance(account, str) and bool(account) and account == account.strip()
            and not binding.get("paper_only") and not binding.get("tradovate_demo_only")
            and not binding.get("tradovate_market_ticket")
            and binding.get("entry_requires_foreground") is True and binding.get("chart_name") == "Chart #4"
            and (binding.get("expected_quote_preset") == "ROI MARKET40/30"
                 or binding.get("use_selected_quote_preset") is True
                 and "expected_quote_preset" not in binding)
            and valid_active_entry_binding(binding))


def selected_quote_preset_binding(binding):
    if (binding.get("use_selected_quote_preset") is not True or "expected_quote_preset" in binding
            or binding.get("chart_name") != "Chart #4" or binding.get("entry_requires_foreground") is not True
            or not valid_active_entry_binding(binding)):
        return False
    return (selected_tradovate_one_click(binding)
            or binding.get("paper_only") is True and binding.get("broker") == "Paper Trading"
            and binding.get("account_detection") == "configured" and binding.get("account_type") == "paper"
            and bool(binding.get("account")) and not binding.get("tradovate_demo_only")
            and not binding.get("tradovate_market_ticket"))


def money_value(value):
    """Canonical exact account amount. Unreadable/hidden values stay unknown."""
    if not isinstance(value, str):
        return None
    value = value.strip().replace("\u2212", "-")
    if not re.fullmatch(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?", value):
        return None
    try:
        amount = Decimal(value.replace(",", ""))
        return "0" if amount == 0 else format(amount.normalize(), "f")
    except InvalidOperation:
        return None


def entry_surface_available(view):
    # Native observations supply an explicit visibility/hit-test result.
    # The fallback keeps legacy fixtures compatible, not native UI failures.
    return view.foreground if view.entry_surface_clear is None else view.entry_surface_clear


def account_status(view):
    """Account evidence is separate from permission to click a screen point."""
    orders = "?" if view.working_orders is None else str(view.working_orders)
    quantity = "?" if view.quantity is None else str(view.quantity)
    return (f"ACCOUNT: type={view.account_type.upper()}, broker={view.broker or '?'}, "
            f"account={masked_account(view.account)}, position={view.position.upper()}, "
            f"orders={orders}, entry quantity={quantity}")


def intersect_scan(region, bounds):
    left = max(region["left"], bounds[0])
    top = max(region["top"], bounds[1])
    right = min(region["left"] + region["width"], bounds[2])
    bottom = min(region["top"] + region["height"], bounds[3])
    return (left, top, right, bottom) if right > left and bottom > top else None


def region_probes(bounds):
    left, top, right, bottom = bounds
    return [(x, y) for x in (left, (left + right - 1) // 2, right - 1)
            for y in (top, (top + bottom - 1) // 2, bottom - 1)]


def signal_scan_region(cfg, bounds):
    if not cfg.get("scan_bound_chart", False):
        return cfg["region"]
    if bounds is None:
        return None
    left, top, right, bottom = bounds
    if right - left < 180 or bottom - top < 120:
        return None
    if cfg.get("signal_mode") == "live-panel":
        # Fixed Pine tables may touch the plot's left/bottom edge. Do not use
        # the marker crop, which deliberately removes axes and an 8px margin.
        return dict(left=left, top=top, width=right-left, height=bottom-top)
    return dict(left=left + 8, top=top + 4,
                width=right-left-98, height=bottom-top-30)


def approved_accounts(cfg):
    binding = cfg.get("position_guard", {})
    pairs = {(item.get("account"), item.get("broker")) for item in binding.get("accounts", [])}
    if binding.get("account") and binding.get("broker"):
        pairs.add((binding["account"], binding["broker"]))
    return {(account, broker) for account, broker in pairs if account and broker}


def masked_account(account):
    """Keep complete account identifiers out of console output."""
    if not account:
        return "?"
    return "***" + account[-4:] if len(account) > 4 else "*" * len(account)


def account_type(account, broker, cfg=None):
    """Classify the displayed identity, never the balance or Demo environment.

    Apex documents APEX-<digits>-<suffix> and PA-APEX-<digits>-<suffix>.
    TradingView also exposes compact APEX<digits> identities (observed locally).
    Compact PAAPEX identities use the same prefix rule. Unknown names fail
    closed in auto mode; explicit per-account metadata supports other aliases.
    """
    if not isinstance(account, str) or not account or account != account.strip():
        return "unknown"
    if broker == "Paper Trading":
        return "paper"
    if broker != "Tradovate":
        return "unknown"
    inferred = "unknown"
    if re.fullmatch(r"PA-APEX-\d+-\d{2,}|PAAPEX\d+", account):
        inferred = "pa"
    elif re.fullmatch(r"APEX-\d+-\d{2,}|APEX\d+", account):
        inferred = "evaluation"
    declared = {entry["account_type"] for entry in (cfg or {}).get("position_guard", {}).get("accounts", [])
                if entry.get("account") == account and entry.get("broker") == broker
                and entry.get("account_type") in ("evaluation", "pa")}
    if len(declared) > 1:
        return "unknown"
    if declared:
        explicit = next(iter(declared))
        return explicit if inferred in ("unknown", explicit) else "unknown"
    return inferred


def account_allowed(account, broker, cfg):
    binding = cfg.get("position_guard", {})
    if binding.get("tradovate_demo_only"):
        return (not binding.get("paper_only") and broker == "Tradovate"
                and isinstance(account, str) and bool(account) and account == account.strip()
                and account == binding.get("tradovate_demo_account")
                and "apex" not in account.casefold()
                and account_type(account, broker, cfg) == "unknown"
                and not any(item.get("account") == account and item.get("broker") == broker
                            and item.get("account_type") in ("live", "evaluation", "pa")
                            for item in binding.get("accounts", [])))
    if binding.get("paper_only") and broker != "Paper Trading":
        return False
    mode = binding.get("account_detection", "configured")
    if mode == "active":
        return (isinstance(broker, str) and broker in SUPPORTED_ACTIVE_BROKERS and isinstance(account, str)
                and bool(account) and account == account.strip()
                and (binding.get("pin_selected_account") is not True
                     or (account, broker) == (binding.get("account"), binding.get("broker"))))
    if mode == "auto":
        return account_type(account, broker, cfg) in ("paper", "evaluation", "pa")
    return mode == "configured" and (account, broker) in approved_accounts(cfg)


def pinned_paper_account(account, broker, cfg):
    binding = cfg.get("position_guard", {})
    return (binding.get("paper_only") is True and broker == "Paper Trading"
            and binding.get("account_detection", "configured") == "configured"
            and bool(account) and account == binding.get("account") and account_allowed(account, broker, cfg))


def paper_welcome_account(account, broker, cfg, *, foreground=False, selected_header=False):
    binding = cfg.get("position_guard", {})
    return (pinned_paper_account(account, broker, cfg)
            or (binding.get("account_detection") == "active" and broker == "Paper Trading"
                and foreground and selected_header and account_allowed(account, broker, cfg)))


def approved_brokers(cfg):
    binding = cfg.get("position_guard", {})
    if binding.get("tradovate_demo_only"):
        return set() if binding.get("paper_only") else {"Tradovate"}
    if binding.get("paper_only"):
        return {"Paper Trading"}
    mode = binding.get("account_detection", "configured")
    if mode == "active":
        if binding.get("pin_selected_account") is True:
            broker = binding.get("broker")
            return {broker} if account_allowed(binding.get("account"), broker, cfg) else set()
        return set(SUPPORTED_ACTIVE_BROKERS)
    brokers = {broker for account, broker in approved_accounts(cfg)}
    if mode == "auto":
        brokers.update(SUPPORTED_ACTIVE_BROKERS)
    return brokers


def tradovate_demo_view(view, cfg):
    """Require both native evidence fields and the exact dedicated account binding."""
    return (cfg.get("position_guard", {}).get("tradovate_demo_only") is True
            and view.page_ok and account_allowed(view.account, view.broker, cfg)
            and view.broker_environment == "DEMO"
            and view.broker_account_origin == "INDEPENDENT_DEMO")


def tradovate_execution_alias(contract):
    """Tradovate abbreviates the verified active route year on the same chart."""
    match = re.fullmatch(r"((?:MNQ|NQ)[HMUZ])20\d(\d)", contract or "")
    return match[1] + match[2] if match else None


def selected_tradovate_market_scope(cfg):
    binding = cfg.get("position_guard", {})
    return (binding.get("tradovate_market_ticket") is True
            and binding.get("account_detection") == "active" and binding.get("broker") == "Tradovate"
            and binding.get("pin_selected_account") is True
            and not binding.get("paper_only") and not binding.get("tradovate_demo_only")
            and account_allowed(binding.get("account"), "Tradovate", cfg)
            and valid_active_entry_binding(binding) and not binding.get("expected_quote_preset"))


def selected_tradovate_protection_scope(cfg):
    return (selected_tradovate_market_scope(cfg)
            or selected_tradovate_one_click(cfg.get("position_guard", {})))


def parse_account_label(label):
    """Read the selected account button's account/balance/currency layout."""
    match = re.fullmatch(r"(.+?)\s+([-+\u2212\d,.]+|[\u2022*]+)\s+[A-Z]{3}", label)
    if not match:
        return None
    account, balance = match.groups()
    if money_value(balance) is None and not re.fullmatch(r"[\u2022*]+", balance):
        return None
    return account.strip() or None


def select_account_label(labels, broker, cfg):
    """Select one header, rejecting ambiguity and unapproved identities.

    A balance-bearing header takes precedence over names in an open menu.
    Legacy exact-name controls remain supported when no header is exposed.
    """
    headers = [(index, parse_account_label(label)) for index, label in enumerate(labels)
               if parse_account_label(label) is not None]
    if not headers:
        binding = cfg.get("position_guard", {})
        if binding.get("account_detection") in ("auto", "active") or binding.get("tradovate_demo_only"):
            return None, ""
        expected = {account for account, allowed_broker in approved_accounts(cfg) if allowed_broker == broker}
        headers = [(index, label) for index, label in enumerate(labels) if label in expected]
    if len(headers) != 1:
        return None, ""
    index, account = headers[0]
    return (index, account) if account_allowed(account, broker, cfg) else (None, account)


def parse_view(data, observed_at, cfg):
    """Strict parsing, shared by native observations and offline fixtures."""
    account, broker = data.get("account", ""), data.get("broker", "")
    position = "unknown"
    reason = "Positions tab must be selected and readable"
    count = data.get("position_count")
    tab_stable = data.get("tab_stable", True)
    paper_empty_welcome = (data.get("paper_empty_welcome") is True and tab_stable and data.get("page_ok")
                           and paper_welcome_account(account, broker, cfg, foreground=data.get("foreground") is True,
                                                     selected_header=data.get("selected_account_header") is True)
                           and count is None
                           and data.get("working_orders") is None and not data.get("positions_selected")
                           and not data.get("position_rows") and not data.get("table_readable"))
    # A positive Positions badge is activity evidence even on Orders/summary.
    # Absence of a badge is never sufficient to assert FLAT.
    if paper_empty_welcome:
        position, reason = "flat", "Empty account confirmed by the native Paper Trading welcome panel"
    elif ((not data.get("positions_selected") or not data.get("table_readable"))
            and isinstance(count, int) and count > 0):
        position, reason = "open", "Positive Positions badge (position rows unavailable)"
    elif data.get("positions_selected") and data.get("table_readable"):
        count = data.get("position_count")
        empty = data.get("empty_text") in EMPTY_TEXTS
        rows = data.get("position_rows", [])
        if empty and count in (None, 0) and not rows:
            position, reason = "flat", "No open positions visible"
        elif not empty and (isinstance(count, int) and count > 0 or rows):
            position, reason = "open", "Open account position"
        else:
            reason = "Conflicting or incomplete position evidence"
    if not account_allowed(account, broker, cfg):
        position, reason = "unknown", "Account or broker differs from bound configuration"
    if not tab_stable:
        # Positive activity can only block/acknowledge, never grant entry.
        # A tab transition must not erase an OPEN captured for this account.
        if position != "open":
            position = "unknown"
        reason += "; account tab changed during read"
    active = cfg.get("position_guard", {}).get("account_detection") == "active"
    classification = ("paper" if broker == "Paper Trading" else "unknown") if active else account_type(account, broker, cfg)
    view = AccountView(observed_at, account, broker, position,
                       data.get("quantity"), 0 if paper_empty_welcome else data.get("working_orders"),
                       bool(data.get("foreground")), bool(data.get("page_ok")), reason,
                       data.get("buy_point"), data.get("sell_point"),
                       data.get("entry_surface_clear") if tab_stable else False, data.get("chart_bounds"),
                       data.get("surface_detail", ""), data.get("positions_bounds"),
                       money_value(data.get("realized_pnl")), data.get("entry_observed_at"),
                       data.get("signal_chart_bounds"), data.get("signal_chart_reasons"),
                       classification, data.get("execution_contract"),
                       data.get("position_evidence") if tab_stable and data.get("positions_selected") else None,
                       data.get("working_order_evidence") if tab_stable and data.get("working_selected") else None,
                       data.get("broker_environment") if tab_stable else None,
                       data.get("broker_account_origin") if tab_stable else None,
                       data.get("quote_preset") if tab_stable and data.get("page_ok") and (
                           broker == "Paper Trading" or broker == "Tradovate"
                           and selected_tradovate_one_click(cfg.get("position_guard", {}))) else None,
                       data.get("paper_quote") if tab_stable and data.get("page_ok") and broker == "Paper Trading" else None,
                       data.get("paper_quote_at") if tab_stable and data.get("page_ok") and broker == "Paper Trading" else None,
                       paper_empty_welcome=paper_empty_welcome,
                       execution_quote=data.get("execution_quote") if tab_stable and data.get("page_ok") else None,
                       execution_quote_at=data.get("execution_quote_at") if tab_stable and data.get("page_ok") else None)
    if cfg.get("position_guard", {}).get("tradovate_demo_only"):
        if not tradovate_demo_view(view, cfg):
            return replace(view, position="unknown", entry_surface_clear=False, position_evidence=None,
                           working_order_evidence=None, reason="Independent Tradovate Demo identity unverified")
        return replace(view, account_type="tradovate_demo")
    return view


def badge_count(name, child_names, prefix, absent=None):
    """Chrome may expose a badge in the tab name OR a separate text node."""
    match = re.fullmatch(re.escape(prefix) + r"(?:\s+(\d+))?", name)
    if not match:
        return None
    values = {int(value) for value in child_names if re.fullmatch(r"\d+", value)}
    if match[1] is not None:
        values.add(int(match[1]))
    return next(iter(values)) if len(values) == 1 else absent if not values else None


def is_position_row(name):
    """A real position row begins with symbol, side and nonzero quantity."""
    return bool(re.match(r"^[A-Z0-9_:!./-]+\s+(?:Long|Short|Buy|Sell)\s+[1-9]\d*(?:\.\d+)?\s", name))


class WindowsAccountReader:
    """Microsoft UI Automation reader for the bound TradingView account.

    Chrome must expose accessibility and keep the bound Positions pane open.
    Missing controls are UNKNOWN, never interpreted as a closed position.
    """
    def __init__(self, cfg):
        self.cfg = cfg
        self.binding = cfg.get("position_guard", {})
        self.auto = None
        self.window = None
        self.manager = None
        self.document = None
        self.quantity_detail = "not read"
        self.desktop_quotes = None
        self.cached_entry = {}
        self.signal_charts = {}
        self.execution_contract = None
        self.paper_quote_route = None
        self.paper_trading_panel = None
        self.paper_position_snapshot = None
        self.amended_owned_paper_dock = False

    def _walk(self, root, limit=1600, depth=35, skip_tables=False, timeout=1.2, breadth_first=False):
        deadline = time.monotonic() + timeout
        pending = deque([(root, 0)])
        total = 0
        while pending:
            node, level = pending.popleft() if breadth_first else pending.pop()
            total += 1
            if total > limit or time.monotonic() > deadline:
                raise RuntimeError("Accessibility traversal incomplete")
            yield node
            if skip_tables and node.ControlTypeName in ("TableControl", "DataGridControl"):
                continue
            if level < depth:
                children = node.GetChildren()
                pending.extend((child, level + 1) for child in (children if breadth_first else reversed(children)))

    @staticmethod
    def _visible(node):
        rect = node.BoundingRectangle
        return not node.IsOffscreen and rect.right > rect.left and rect.bottom > rect.top

    @staticmethod
    def _has_layout(node):
        rect = node.BoundingRectangle
        return rect.right > rect.left and rect.bottom > rect.top

    def _table_data(self, table):
        # A selected Positions grid can extend BELOW the viewport. Windows
        # accessibility still exposes its current rows. IsOffscreen is about
        # clipping, not whether the account is flat. CSS-hidden, zero-layout
        # grids and nodes are excluded; mixed evidence remains UNKNOWN.
        result = dict(table_readable=False, empty_text="", position_rows=[])
        if not self._has_layout(table):
            return result
        result["table_readable"] = True
        for node in self._walk(table, limit=250, depth=12):
            if not self._has_layout(node):
                continue
            name = " ".join(node.Name.split())
            if name in EMPTY_TEXTS:
                result["empty_text"] = name
            elif node.ControlTypeName == "DataItemControl" and is_position_row(name):
                result["position_rows"].append(name)
        return result

    def _realized_value(self, label, name="Realized PnL"):
        # Use the value paired with this label, independently of the other metrics.
        parent = label.GetParentControl()
        siblings = parent.GetChildren()
        # Paper wraps the Account margin label in a tooltip group while its
        # amount remains a sibling of that group in the account summary.
        if name == "Account margin" and len(siblings) == 1 and siblings[0].Name == name:
            siblings = parent.GetParentControl().GetChildren()
            matches = [index for index, node in enumerate(siblings[:-1])
                       if node.ControlTypeName == "GroupControl" and
                       [(child.ControlTypeName, child.Name) for child in node.GetChildren()] == [("TextControl", name)]]
        else:
            matches = [index for index, node in enumerate(siblings[:-1]) if node.Name == name]
        if len(matches) != 1:
            return None
        values = {money_value(child.Name) for child in self._walk(siblings[matches[0] + 1], limit=40, depth=5)
                  if self._has_layout(child)}
        values.discard(None)
        return next(iter(values)) if len(values) == 1 else None

    def _empty_paper_welcome(self, title, metrics):
        if any(len(metrics.get(name, ())) != 1 for name in ("Realized PnL", "Unrealized PnL", "Account margin")):
            return False
        if not self._visible(title) or title.Name != "Make a trade to get started":
            return False
        if any(self._realized_value(metrics[name][0], name) != "0"
               for name in ("Realized PnL", "Unrealized PnL", "Account margin")):
            return False
        panel = title.GetParentControl()
        heading_controls = panel.GetChildren()
        if len(heading_controls) == 1 and heading_controls[0].Name == title.Name:
            panel = panel.GetParentControl()
        children = {(node.ControlTypeName, node.Name) for node in self._walk(panel, limit=32, depth=5)
                    if self._visible(node)}
        return (("TextControl", "Make a trade to get started") in children
                and bool(children & {("TextControl", "Red or blue — choose your pill."),
                                     ("TextControl", "Buy or sell — choose your pill.")})
                and {("ButtonControl", "Sell"), ("ButtonControl", "Buy")} <= children)

    def _bind(self, *, include_entry=True):
        candidates = [node for node in self.auto.GetRootControl().GetChildren()
                      if self.binding["window_title"] in node.Name
                      and node.ClassName == "Chrome_WidgetWin_1"]
        if len(candidates) != 1:
            raise RuntimeError("Expected exactly one bound Chrome window: "
                               f"layout={self.binding['window_title']!r}, matches={len(candidates)}")
        self.window = candidates[0]
        self.manager = None
        self.address = None
        self.document = None
        self.broker_control = None
        self.chart = None
        self.cached_entry = {}
        self.signal_charts = {}
        self.paper_quote_route = None
        self.paper_trading_panel = None
        source_names = {source["position_guard"]["chart_name"] for source in self.cfg.get("signal_sources", [])}
        brokers = approved_brokers(self.cfg)
        # Cold discovery on a multi-chart layout can include a long Pine Logs
        # pane before the account. The account grid itself is not a bind target.
        paper_only = self.binding.get("paper_only") is True
        for node in self._walk(self.window, skip_tables=True, timeout=5.0 if paper_only else 3.0,
                               breadth_first=paper_only):
            name = node.Name
            if name == "Account manager" and self._visible(node):
                self.manager = node
            if node.ControlTypeName == "EditControl" and name in ("Address and search bar", "Address bar"):
                self.address = node
            if node.ControlTypeName == "DocumentControl":
                self.document = node
            if name == self.binding.get("chart_name", "Chart #4"):
                self.chart = node
            if name in source_names:
                self.signal_charts[name] = node
            if name in brokers and self._visible(node):
                self.broker_control = node
            entry_bound = self.chart and source_names <= self.signal_charts.keys()
            if (self.manager and (self.address or self.document) and self.broker_control
                    and (not include_entry or entry_bound)):
                break
        # Account discovery is independent of the entry chart/header. Search
        # the desktop's bound window, including windows spanning monitors.
        if not self.manager or not (self.address or self.document) or not self.broker_control:
            raise RuntimeError(f"Accessibility binding unavailable: account_pane={bool(self.manager)}, address={bool(self.address)}, document={bool(self.document)}, broker={bool(self.broker_control)}")

    def _quote_widget(self):
        # Locate the actual quantity field BETWEEN the two quote controls of
        # the configured chart. No OCR and no assumption that an old screen
        # coordinate still points to the quantity selector or an order button.
        widgets = []
        self.quote_controls = []
        self.paper_quote_route = None
        descriptions = set(self.binding.get("chart_descriptions", []))
        if self.binding.get("chart_description"):
            descriptions.add(self.binding["chart_description"])
        chart_description_ok = not descriptions
        actual_description = "unavailable"
        chart_images = []
        routed_contracts = {}
        self.execution_contract = None
        for node in self._walk(self.chart, limit=500, depth=15):
            name = node.Name
            if name.startswith("Chart for "):
                actual_description = name
                if node.ControlTypeName == "ImageControl":
                    chart_images.append((node, name))
            if name in descriptions:
                chart_description_ok = True
            notice = re.fullmatch(r"Continuous futures is used for charting, but the ((?:MNQ|NQ)[HMUZ]\d{4}) contract will be used for order placement\.", name)
            if notice:
                routed_contracts[notice[1]] = (node, name)
            if node.ControlTypeName != "TextControl" or not re.fullmatch(r"[1-9]\d*", node.Name.strip()):
                continue
            group = node.GetParentControl()
            rect = group.BoundingRectangle
            if not self._visible(group) or not (18 <= rect.right - rect.left <= 60 and 18 <= rect.bottom - rect.top <= 45):
                continue
            controls = group.GetChildren()
            if len(controls) != 1 or controls[0].Name != node.Name:
                continue
            left, right = [], []
            for sibling in group.GetParentControl().GetChildren():
                area = sibling.BoundingRectangle
                if not self._visible(sibling) or not (50 <= area.right - area.left <= 250 and 25 <= area.bottom - area.top <= 55):
                    continue
                if abs((area.top + area.bottom - rect.top - rect.bottom) / 2) > 12:
                    continue
                if area.right <= rect.left:
                    left.append(sibling)
                if area.left >= rect.right:
                    right.append(sibling)
            if len(left) == len(right) == 1:
                def midpoint(control):
                    bounds = control.BoundingRectangle
                    return (round((bounds.left + bounds.right) / 2), round((bounds.top + bounds.bottom) / 2))
                def quote_point(control):
                    bounds = control.BoundingRectangle
                    return (bounds.left + 6, round((bounds.top + bounds.bottom) / 2))
                widgets.append((int(node.Name), quote_point(right[0]), quote_point(left[0]), right[0], left[0], group))
        if len(widgets) != 1 or not chart_description_ok:
            self.quantity_detail = (f"Unexpected chart: {actual_description}" if not chart_description_ok else
                                    "Expected one quantity field between the chart's two quote buttons")
            return None, None, None
        self.quantity_detail = "Quantity and quote coordinates read from bound chart header"
        exact = re.match(r"^Chart for CME_MINI:((?:MNQ|NQ)[HMUZ]\d{4}), ", actual_description)
        continuous = re.match(r"^Chart for CME_MINI:(MNQ|NQ)1!, ", actual_description)
        route_notice = None
        if exact:
            self.execution_contract = exact[1]
        elif continuous and len(routed_contracts) == 1:
            routed = next(iter(routed_contracts))
            if routed.startswith(continuous[1]):
                self.execution_contract = routed
                route_notice = routed_contracts[routed]
        self.quote_controls = [(widgets[0][1], widgets[0][3]), (widgets[0][2], widgets[0][4]),
                               (midpoint(widgets[0][5]), widgets[0][5])]
        if ((self.binding.get("paper_only") is True or selected_tradovate_protection_scope(self.cfg))
                and self.execution_contract is not None
                and self.execution_contract == self.binding.get("expected_execution_contract")
                and len(chart_images) == 1 and chart_images[0][1] == actual_description):
            self.paper_quote_route = (self.chart, chart_images[0], route_notice)
        return widgets[0][:3]

    def _quote_preset(self, expected=None):
        """Verify the visible label inside each independently found quote card."""
        self.paper_quote = None
        if len(self.quote_controls) != 3:
            return None
        if (self.chart.Name != self.binding.get("chart_name", "Chart #4")
                or not self._visible(self.chart)):
            return None
        amount = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
        prices = []
        discover = expected is None
        verified = True
        for side, (_, control) in zip(("buy", "sell"), self.quote_controls[:2]):
            if not self._visible(control):
                return None
            preset_labels = set()
            numbers = set()
            bounds = control.BoundingRectangle
            aggregate = (rf"({amount}) (.+)" if expected is None
                         else rf"({amount}) ({re.escape(expected)})")
            if side == "sell":
                aggregate += rf"(?: {amount})?"  # Chrome can include the spread in the sell card.
            for node in self._walk(control, limit=40, depth=6):
                if node.ControlTypeName != "TextControl" or not self._visible(node):
                    continue
                rect = node.BoundingRectangle
                if not (bounds.left <= rect.left < rect.right <= bounds.right
                        and bounds.top <= rect.top < rect.bottom <= bounds.bottom):
                    continue
                name = " ".join(node.Name.split())
                if not name or name.casefold() == side:
                    continue
                if re.fullmatch(amount, name):
                    numbers.add(Decimal(name.replace(",", "")))
                    continue
                match = re.fullmatch(aggregate, name)
                if match:
                    numbers.add(Decimal(match[1].replace(",", "")))
                preset_labels.add(match[2] if match else name)
            if expected is None:
                if len(preset_labels) != 1:
                    return None
                expected = next(iter(preset_labels))
            verified &= preset_labels == {expected}
            prices.append(next(iter(numbers)) if len(numbers) == 1 else None)
        ask, bid = prices
        if ask is not None and bid is not None and 0 < bid <= ask and bid % Decimal("0.25") == ask % Decimal("0.25") == 0:
            self.paper_quote = (bid, ask)
        return expected if verified and (not discover or self.paper_quote is not None) else None

    def _quote_surface(self, control, point, side):
        if not self._visible(control) or not control.IsEnabled:
            return False, "Quote control hidden or disabled"
        area = control.BoundingRectangle
        if self.desktop_quotes is None:
            self.desktop_quotes = DesktopQuoteReader()
        return self.desktop_quotes.check((area.left, area.top, area.right, area.bottom), side, point)

    def close(self):
        if self.desktop_quotes is not None:
            self.desktop_quotes.close()
            self.desktop_quotes = None

    def _surface_clear(self):
        # A window spanning monitors can be visible while another window owns
        # keyboard focus. Verify the actual desktop points, not keyboard focus.
        bounds = self.chart.BoundingRectangle
        chart_bounds = (bounds.left, bounds.top, bounds.right, bounds.bottom)
        region = signal_scan_region(self.cfg, chart_bounds)
        scan = intersect_scan(region, chart_bounds) if region else None
        if not scan or len(self.quote_controls) != 3:
            return False, chart_bounds, "Chart scan area or quote controls unavailable"
        expected_handle = self.window.NativeWindowHandle

        def owner_at(point):
            handle = self.auto.WindowFromPoint(*point)
            return self.auto.GetAncestor(handle, 2) if handle else 0

        for point, control in self.quote_controls:
            if owner_at(point) != expected_handle:
                return False, chart_bounds, f"Another window covers order/quantity point {point}"
            if not self._visible(control) or not control.IsEnabled:
                return False, chart_bounds, "Order/quantity control hidden or disabled"
        for side, (point, control) in zip(("buy", "sell"), self.quote_controls[:2]):
            clear, detail = self._quote_surface(control, point, side)
            if not clear:
                return False, chart_bounds, f"Quote appearance unverified: {detail}"
            # Recheck ownership after capture; a newly covering window fails.
            if owner_at(point) != expected_handle:
                return False, chart_bounds, f"Another window covered {side.upper()} during verification"
        for point in region_probes(scan):
            if owner_at(point) != expected_handle:
                return False, chart_bounds, f"Another window covers chart scan point {point}"
        return True, chart_bounds, "Quote cards verified from desktop pixels; scan area uncovered"

    def _entry_data(self):
        """Entry controls can fail without erasing a readable Positions pane."""
        result = dict(quantity=None, buy_point=None, sell_point=None,
                      entry_surface_clear=False, chart_bounds=None,
                      surface_detail="Entry chart unavailable", execution_contract=None,
                      paper_quote=None, paper_quote_at=None)
        try:
            if self.chart is None:
                for node in self._walk(self.window):
                    if node.Name == self.binding.get("chart_name", "Chart #4"):
                        self.chart = node
                        break
            if self.chart is not None:
                quantity, buy_point, sell_point = self._quote_widget()
                # Preserve the readable quantity even if hit-testing fails.
                result.update(quantity=quantity, buy_point=buy_point, sell_point=sell_point,
                              execution_contract=self.execution_contract)
                clear, bounds, detail = self._surface_clear()
                result.update(entry_surface_clear=clear, chart_bounds=bounds, surface_detail=detail)
                expected_preset = self.binding.get("expected_quote_preset")
                if expected_preset or self.binding.get("use_selected_quote_preset") is True:
                    quote_at = time.monotonic()
                    preset = self._quote_preset(expected_preset)
                    result["quote_preset"] = preset if clear else None
                    if self.paper_quote is not None:
                        result.update(paper_quote=self.paper_quote, paper_quote_at=quote_at)
                        if self.binding.get("use_selected_quote_preset") is True and selected_tradovate_one_click(self.binding):
                            result.update(execution_quote=self.paper_quote, execution_quote_at=quote_at)
                    if clear and preset is None:
                        result.update(entry_surface_clear=False,
                                      surface_detail="Expected preset missing on one or both chart quote controls")
        except Exception as error:
            result["entry_surface_clear"] = False
            result["surface_detail"] = f"Entry controls unverified: {type(error).__name__}"
            self.chart = None
        return result

    def _paper_quote_route_matches(self):
        chart, (image, description), notice = self.paper_quote_route
        return (chart is self.chart and image.Name == description and self._visible(image)
                and (notice is None or notice[0].Name == notice[1]))

    def _paper_stop_quote(self):
        """Read the bound execution quote without scanning entry click surfaces."""
        expected = self.binding.get("expected_quote_preset")
        if self.chart is None or not expected or self.binding.get("paper_only") is not True:
            return None, None, None
        if self.paper_quote_route is not None:
            try:
                # Cache native control identities only. Read both prices anew,
                # and discard the binding after a rollover or rebuilt header.
                if self._paper_quote_route_matches():
                    observed_at = time.monotonic()
                    self._quote_preset(expected)
                    if self.paper_quote is not None and self._paper_quote_route_matches():
                        return self.execution_contract, self.paper_quote, observed_at
            except Exception:
                pass
        try:
            self._quote_widget()
            observed_at = time.monotonic()
            self._quote_preset(expected)
            return self.execution_contract, self.paper_quote, observed_at if self.paper_quote else None
        except Exception:
            return None, None, None

    def _execution_stop_quote(self):
        """Read the current active-contract quote cards without using an entry click point."""
        if not selected_tradovate_protection_scope(self.cfg):
            return None, None, None
        try:
            if self.chart is None:
                self.chart = next((node for node in self._walk(self.window)
                                   if node.Name == self.binding.get("chart_name", "Chart #4")), None)
            if self.chart is None or not self._visible(self.chart):
                return None, None, None
            if self.paper_quote_route is None or not self._paper_quote_route_matches():
                self._quote_widget()
            if self.paper_quote_route is None or not self._paper_quote_route_matches():
                return None, None, None
            observed_at = time.monotonic()
            if selected_tradovate_one_click(self.binding):
                self._quote_preset(self.binding.get("expected_quote_preset"))
                return (self.execution_contract, self.paper_quote, observed_at) if (
                    self.paper_quote and self._paper_quote_route_matches()) else (None, None, None)
            prices = []
            amount = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
            for side, (_, control) in zip(("buy", "sell"), self.quote_controls[:2]):
                if not self._visible(control):
                    return self.execution_contract, None, None
                labels = set()
                bounds = control.BoundingRectangle
                for node in self._walk(control, limit=40, depth=6):
                    if (node is not control and node.ControlTypeName != "TextControl") or not self._visible(node):
                        continue
                    rect = node.BoundingRectangle
                    if (bounds.left <= rect.left < rect.right <= bounds.right
                            and bounds.top <= rect.top < rect.bottom <= bounds.bottom):
                        labels.add(" ".join(node.Name.split()).casefold())
                other = "sell" if side == "buy" else "buy"
                if any(re.match(rf"^{other}(?: |$)", label) for label in labels):
                    return self.execution_contract, None, None
                titled = [match[1] for label in labels
                          if (match := re.fullmatch(rf"{side}(?: ({amount}))?", label))]
                numbers = {Decimal(label.replace(",", "")) for label in labels if re.fullmatch(amount, label)}
                numbers.update(Decimal(price.replace(",", "")) for price in titled if price is not None)
                if not titled or len(numbers) != 1:
                    return self.execution_contract, None, None
                prices.append(numbers.pop())
            if len(prices) != 2 or not self._paper_quote_route_matches():
                return None, None, None
            ask, bid = prices
            if not 0 < bid <= ask or bid % Decimal(".25") or ask % Decimal(".25"):
                return self.execution_contract, None, None
            return self.execution_contract, (bid, ask), observed_at
        except Exception:
            return None, None, None

    def _signal_data(self):
        """Verify each signal pane without duplicating account/quote readers."""
        bounds_by_profile, reasons = {}, {}
        sources = self.cfg.get("signal_sources", [])
        chart_names = {source["position_guard"]["chart_name"] for source in sources}
        missing = chart_names - self.signal_charts.keys()
        discovery_failure = "Signal chart unavailable"
        if missing:
            try:
                root = self.document if self.document is not None else self.window
                for node in self._walk(root, skip_tables=True, breadth_first=True):
                    name = node.Name
                    if name in missing:
                        self.signal_charts[name] = node
                        missing.remove(name)
                        if not missing:
                            break
            except Exception as error:
                discovery_failure = f"Signal chart discovery failed ({type(error).__name__})"

        panes, failures = {}, {}
        for name in chart_names:
            chart = self.signal_charts.get(name)
            if chart is None:
                failures[name] = discovery_failure
                continue
            try:
                if chart.Name != name or not self._visible(chart):
                    self.signal_charts.pop(name, None)
                    failures[name] = "Signal chart unavailable"
                    continue
                descriptions = {node.Name for node in self._walk(chart, limit=500, depth=15, skip_tables=True)
                                if node.Name.startswith("Chart for ")}
                area = chart.BoundingRectangle
                panes[name] = (descriptions, (area.left, area.top, area.right, area.bottom))
            except Exception as error:
                self.signal_charts.pop(name, None)
                failures[name] = f"Signal chart read failed ({type(error).__name__})"

        visibility = {}
        for source in sources:
            profile = source["indicator_profile"]
            binding = source["position_guard"]
            name = binding["chart_name"]
            bounds_by_profile[profile] = None
            if name in failures:
                reasons[profile] = failures[name]
                continue
            actual, bounds = panes[name]
            expected = set(binding.get("chart_descriptions", []))
            if binding.get("chart_description"):
                expected.add(binding["chart_description"])
            if len(actual) != 1 or not actual <= expected:
                reasons[profile] = "Unexpected signal symbol/timeframe"
                continue
            try:
                region = signal_scan_region(source, bounds)
                scan = intersect_scan(region, bounds) if region else None
                if scan is None:
                    reasons[profile] = "Signal chart unavailable"
                    continue
            except Exception as error:
                reasons[profile] = f"Signal chart visibility read failed ({type(error).__name__})"
                continue
            if scan not in visibility:
                try:
                    owner = self.window.NativeWindowHandle
                    visible = all((handle := self.auto.WindowFromPoint(*point))
                                  and self.auto.GetAncestor(handle, 2) == owner for point in region_probes(scan))
                    visibility[scan] = None if visible else "Signal chart covered by another window"
                except Exception as error:
                    visibility[scan] = f"Signal chart visibility read failed ({type(error).__name__})"
            if visibility[scan] is not None:
                reasons[profile] = visibility[scan]
                continue
            bounds_by_profile[profile] = bounds
            reasons[profile] = "Signal symbol/timeframe and visibility verified"
        return dict(signal_chart_bounds=bounds_by_profile, signal_chart_reasons=reasons)

    def read(self, include_entry=True, include_trade_details=False, *, include_paper_stop_quote=False,
             include_execution_quote=False):
        started = time.monotonic()
        self.paper_position_snapshot = None
        try:
            if self.auto is None:
                import uiautomation as auto
                self.auto = auto
            if not self.window:
                self._bind(include_entry=include_entry or include_paper_stop_quote or include_execution_quote)
            # Discovery can be slow on a cold UIA connection. Date the actual
            # account traversal, not the preceding desktop-window search.
            started = time.monotonic()
            # A fresh address-bar value prevents accepting another page in a
            # tab with a similar title. No browser internals or HTTP requests.
            url = (self.address.GetValuePattern().Value if self.address else
                   self.document.GetLegacyIAccessiblePattern().Value).strip()
            def url_identity(value):
                parsed = urlsplit(value if "://" in value else "https://" + value)
                return (parsed.hostname or "").removeprefix("www."), parsed.path.rstrip("/"), parsed.query
            page_ok = url_identity(url) == url_identity(self.binding["page_url"])
            foreground = self.auto.GetForegroundWindow()
            front_ok = bool(foreground and foreground == self.window.NativeWindowHandle)
            broker_name = self.broker_control.Name
            data = dict(account="", broker="", foreground=front_ok,
                        page_ok=page_ok,
                        positions_selected=False, table_readable=False,
                        position_count=None, working_orders=None,
                        empty_text="", position_rows=[])
            if self._visible(self.broker_control):
                data["broker"] = broker_name
            else:
                self.window = None
            tables = []
            realized_values = set()
            welcome_titles, welcome_metrics = [], {}
            active_selection = self.binding.get("account_detection") == "active"
            paper_welcome_possible = (page_ok and broker_name == "Paper Trading"
                                      and (self.binding.get("paper_only") is True or active_selection and front_ok))
            positions_tabs = orders_tabs = 0
            account_buttons = []
            account_label = ""
            account_control = positions_control = orders_control = working_control = None
            for node in self._walk(self.manager, limit=700, depth=18, skip_tables=True):
                name, kind = node.Name.strip(), node.ControlTypeName
                if kind in ("TableControl", "DataGridControl") and self._has_layout(node):
                    tables.append(node)
                if not self._visible(node):
                    continue
                if paper_welcome_possible and kind == "TextControl":
                    if name == "Make a trade to get started":
                        welcome_titles.append(node)
                    if name in ("Realized PnL", "Unrealized PnL", "Account margin"):
                        welcome_metrics.setdefault(name, []).append(node)
                if kind == "TextControl" and name == "Realized PnL":
                    try:
                        amount = self._realized_value(node)
                    except Exception:
                        # Optional closure evidence must not break position
                        # detection when a header rerenders or hides values.
                        amount = None
                    if amount is not None:
                        realized_values.add(amount)
                if kind == "ButtonControl":
                    account_buttons.append((name, node))
                if kind == "TabItemControl":
                    if re.fullmatch(r"Positions(?:\s+\d+)?", name):
                        positions_tabs += 1
                        data["positions_selected"] = node.GetSelectionItemPattern().IsSelected
                        positions_control = node
                        children = [child.Name.strip() for child in self._walk(node, limit=30, depth=4)]
                        data["position_count"] = badge_count(name, children, "Positions")
                    if re.fullmatch(r"Orders(?:\s+\d+)?", name):
                        orders_tabs += 1
                        orders_control = node
                        children = [child.Name.strip() for child in self._walk(node, limit=30, depth=4)]
                        data["working_orders"] = badge_count(name, children, "Orders", absent=0)
                    if include_trade_details and node.AutomationId == "orderstatus-working":
                        working_control = node
            data["working_selected"] = bool(include_trade_details and orders_control
                and orders_control.GetSelectionItemPattern().IsSelected
                and (broker_name == "Tradovate" or working_control
                     and working_control.GetSelectionItemPattern().IsSelected))
            index, selected_account = select_account_label([name for name, node in account_buttons], broker_name, self.cfg)
            data["account"] = selected_account
            if index is not None:
                account_label, account_control = account_buttons[index]
            data["selected_account_header"] = index is not None and parse_account_label(account_label) == selected_account
            welcome_title = (welcome_titles[0] if len(welcome_titles) == 1 and not tables
                             and positions_control is None and orders_control is None and working_control is None
                             and paper_welcome_account(selected_account, data["broker"], self.cfg, foreground=front_ok,
                                                       selected_header=data["selected_account_header"]) else None)
            if len(tables) == 1 and data["positions_selected"]:
                data.update(self._table_data(tables[0]))
                bounds = tables[0].BoundingRectangle
                data["positions_bounds"] = (bounds.left, bounds.top, bounds.right, bounds.bottom)
                if include_trade_details and (data["position_rows"] or data["position_count"]):
                    data["position_evidence"] = read_position_evidence(tables[0], self._has_layout, broker=broker_name)
            elif len(tables) == 1 and data["working_selected"]:
                data["working_order_evidence"] = read_working_order_evidence(
                    tables[0], self._has_layout, working_filter_selected=broker_name == "Paper Trading",
                    broker=broker_name)
            if len(realized_values) == 1:
                data["realized_pnl"] = next(iter(realized_values))
            # Read position/account evidence BEFORE consulting quote buttons.
            if include_entry:
                entry_started = time.monotonic()
                self.cached_entry = self._entry_data()
                if self.cfg.get("signal_sources"):
                    self.cached_entry.update(self._signal_data())
                self.cached_entry["entry_observed_at"] = entry_started
                # A rebuilt header must be located anew after a failed read.
                if self.cached_entry.get("quantity") is None:
                    self.chart = None
            data.update(self.cached_entry)
            if include_paper_stop_quote:
                contract, quote, quote_at = self._paper_stop_quote()
                data.update(execution_contract=contract, paper_quote=quote, paper_quote_at=quote_at)
            if (include_execution_quote and front_ok and page_ok and data["broker"] == "Tradovate"
                    and account_allowed(data["account"], data["broker"], self.cfg)):
                contract, quote, quote_at = self._execution_stop_quote()
                data.update(execution_contract=contract, execution_quote=quote, execution_quote_at=quote_at)
            data["paper_empty_welcome"] = (welcome_title is not None
                                           and self._empty_paper_welcome(welcome_title, welcome_metrics))
            data["tab_stable"] = (data["paper_empty_welcome"] or bool(positions_control and
                                  positions_control.GetSelectionItemPattern().IsSelected == data["positions_selected"]))
            if data["working_selected"]:
                data["tab_stable"] &= (orders_control.GetSelectionItemPattern().IsSelected
                                       and (broker_name == "Tradovate" or working_control.GetSelectionItemPattern().IsSelected))
            # Account switches and tab changes during a traversal invalidate
            # the entire observation rather than mixing two account views.
            missing_active_tabs = active_selection and not data["paper_empty_welcome"] and (
                positions_tabs != 1 or orders_tabs != 1)
            if (not account_control or (not positions_control and not data["paper_empty_welcome"])
                    or missing_active_tabs or active_selection and not self._visible(account_control)
                    or not self._visible(self.manager)
                    or self.broker_control.Name != data["broker"]
                    or not self._visible(self.broker_control)
                    or (parse_account_label(account_control.Name.strip()) or account_control.Name.strip()) != data["account"]):
                self.window = None
                detail = ("Account selection unavailable, ambiguous or not approved" if not account_control else
                          "Active account needs one readable Positions tab and one Orders tab"
                          if missing_active_tabs else
                          "Positions tab unavailable; open Account manager / Positions to verify positions and orders" if not positions_control else
                          "Account/tab changed during read")
                return replace(parse_view(data, started, self.cfg), position="unknown",
                               working_orders=None if data["paper_empty_welcome"] else data["working_orders"],
                               paper_empty_welcome=False,
                               position_evidence=None, working_order_evidence=None,
                               broker_environment=None, broker_account_origin=None,
                               quote_preset=None, paper_quote=None, paper_quote_at=None,
                               execution_quote=None, execution_quote_at=None,
                               entry_surface_clear=False, reason=detail)
            if not data["tab_stable"]:
                self.window = None
            result = parse_view(data, started, self.cfg)
            if (self._fast_nq_paper_protection(result) and result.foreground and result.page_ok
                    and result.position == "open" and result.position_evidence
                    and data["tab_stable"] and data["positions_selected"]):
                self.paper_position_snapshot = _PaperPositionSnapshot(result, self.manager, account_control,
                                                                      positions_control, url)
            if result.position == "unknown" or result.quantity is None:
                result = replace(result, reason=result.reason + "; " + self.quantity_detail +
                                 f"; selected={data['positions_selected']}, tables={len(tables)}, broker={bool(data['broker'])}, account={bool(data['account'])}")
            return result
        except Exception as error:
            self.window = self.manager = None
            return AccountView(started, reason=f"Account read failed: {type(error).__name__}: {error}")

    def _account_tab(self, automation_id):
        matches = [node for node in self._walk(self.manager, limit=350, depth=18, skip_tables=True)
                   if node.ControlTypeName == "TabItemControl" and node.AutomationId == automation_id
                   and self._visible(node)]
        return matches[0].GetSelectionItemPattern() if len(matches) == 1 else None

    def _select_account_tab(self, automation_id, *, immediate=False):
        tab = self._account_tab(automation_id)
        if immediate:
            for _ in range(4):
                if tab is not None:
                    break
                time.sleep(.025)
                tab = self._account_tab(automation_id)
        if tab is None:
            return False
        if not tab.IsSelected:
            if immediate:
                tab.Select(waitTime=0)
            else:
                tab.Select()
        if immediate:
            # UIA normally waits 500 ms after Select. Read the actual state.
            try:
                if tab.IsSelected:
                    return True
            except Exception as error:
                if type(error).__name__ != "COMError":
                    raise
        for _ in range(5):
            current = self._account_tab(automation_id)
            if current and current.IsSelected:
                return True
            time.sleep(.025)
        return False

    def inspect_working_protection(self, opened):
        """Bracket an Orders read with matching Positions on the same page/account."""
        paper = opened.broker == "Paper Trading"
        ib3c_paper = paper and self._ib3c_paper_protection(opened)
        fast_paper = ib3c_paper and self._fast_nq_paper_protection(opened)
        selected_tradovate = self._selected_tradovate_position(opened)
        if opened.broker == "Tradovate" and selected_tradovate_protection_scope(self.cfg) and not selected_tradovate:
            return None
        tab_options = {"immediate": True} if fast_paper else {}
        trade_options = {"include_trade_details": True}
        if selected_tradovate:
            trade_options["include_execution_quote"] = True
        if not paper and opened.broker != "Tradovate":
            return None

        def matches(view):
            return (view.page_ok and (view.broker, view.account) == (opened.broker, opened.account)
                    and (not ib3c_paper or view.foreground and view.account_type == "paper"
                         and view.execution_contract == opened.execution_contract)
                    and (not selected_tradovate or self._selected_tradovate_position(view))
                    and (not self.binding.get("tradovate_demo_only") or tradovate_demo_view(view, self.cfg)))

        before = self._recent_paper_position(opened) if fast_paper else None
        if before is None:
            before = self.read(include_entry=False, **trade_options)
        if (not matches(before) or before.position != "open"
                or not before.position_evidence or before.position_evidence != opened.position_evidence
                or paper and not ib3c_paper and before.working_orders != 2):
            return None
        orders = None
        try:
            if (self._select_account_tab("orders", **tab_options)
                    and (not paper or self._select_account_tab("orderstatus-working", **tab_options))):
                orders = self.read(include_entry=False, **trade_options)
                if fast_paper and matches(orders) and not orders.working_order_evidence:
                    orders = self.read(include_entry=False, include_trade_details=True)
        finally:
            # Restore the normal guard's tab, provided this account/page is still bound.
            current = orders if orders is not None and matches(orders) else self.read(
                include_entry=False, **(trade_options if selected_tradovate else {}))
            if self.manager and matches(current):
                self._select_account_tab("positions", **tab_options)
        quote_options = {"include_paper_stop_quote": True} if paper and self.binding.get("expected_quote_preset") else {}
        after = self.read(include_entry=False, **trade_options, **quote_options)
        if (orders is not None and matches(orders)
                and orders.working_order_evidence is not None and len(orders.working_order_evidence) == 2
                and matches(after) and (not paper or ib3c_paper or orders.working_orders == after.working_orders == 2)
                and after.position == "open" and after.position_evidence == before.position_evidence):
            return replace(after, working_orders=2, working_order_evidence=orders.working_order_evidence)
        return None

    def _selected_tradovate_position(self, view):
        return (selected_tradovate_protection_scope(self.cfg) and view.page_ok and view.foreground
                and view.broker == "Tradovate" and account_allowed(view.account, view.broker, self.cfg)
                and view.execution_contract == self.binding.get("expected_execution_contract"))

    def _ib3c_paper_protection(self, view):
        return (self.cfg.get("ib3c_dynamic_stop") is True and self.binding.get("paper_only") is True
                and self.binding.get("expected_quote_preset") == "ROI MARKET40/30"
                and view.account_type == "paper" and bool(view.execution_contract)
                and view.execution_contract == self.binding.get("expected_execution_contract"))

    def _fast_nq_paper_protection(self, view):
        return (self._ib3c_paper_protection(view) and view.broker == "Paper Trading"
                and view.execution_contract.startswith("NQ") and pinned_paper_account(view.account, view.broker, self.cfg))

    def _recent_paper_position(self, opened):
        cached = self.paper_position_snapshot
        if cached is None or cached.manager is not self.manager or not 0 <= time.monotonic() - cached.view.observed_at <= .50:
            return None
        view = cached.view
        if ((view.account, view.broker, view.execution_contract, view.position_evidence)
                != (opened.account, opened.broker, opened.execution_contract, opened.position_evidence)):
            return None
        try:
            address = (self.address.GetValuePattern().Value if self.address else
                       self.document.GetLegacyIAccessiblePattern().Value).strip()
            account_name = cached.account_control.Name.strip()
            if (address == cached.address and self.window is not None
                    and self.auto.GetForegroundWindow() == self.window.NativeWindowHandle
                    and self._visible(self.manager) and self._visible(self.broker_control)
                    and self.broker_control.Name == "Paper Trading" and self._visible(cached.account_control)
                    and (parse_account_label(account_name) or account_name) == opened.account
                    and self._visible(cached.positions_tab)
                    and cached.positions_tab.GetSelectionItemPattern().IsSelected):
                return view
        except Exception:
            # A rebuilt Chrome tree requires a fresh account read.
            pass
        return None

    def amend_working_protection(self, opened, plan, deadline):
        """Use the already-protected Paper position's own editor once."""
        self.amended_owned_paper_dock = False
        from video_strategy_broker import VideoTargetAdjustment, amend_video_target

        if isinstance(plan, VideoTargetAdjustment):
            return amend_video_target(self, opened, plan, deadline)
        dynamic = isinstance(plan, PaperStopAdjustment)
        if opened.broker == "Tradovate":
            if not dynamic:
                return self._amend_tradovate_protection(opened, plan, deadline)
            dynamic_enabled = self.cfg.get("ib3c_dynamic_stop") is True or self.cfg.get("lh_dynamic_stop") is True
            if not dynamic_enabled or not self._selected_tradovate_position(opened):
                return "TRADOVATE_DYNAMIC_STOP_SCOPE_UNVERIFIED"
            from tradovate_bracket_editor import amend_tradovate_stop
            return amend_tradovate_stop(self, opened, plan, deadline,
                                       contract_alias=tradovate_execution_alias(opened.execution_contract))
        if opened.broker != "Paper Trading" or not opened.position_evidence or not opened.working_order_evidence:
            return "PAPER_WORKING_BRACKET_REQUIRED"
        position = opened.position_evidence[0]
        buy = position.side == "buy"
        initial_ib3c = not dynamic and self._ib3c_paper_protection(opened)
        if initial_ib3c:
            active = verify_post_entry(opened.position_evidence, opened.working_order_evidence,
                                       contract=opened.execution_contract, side=position.side, quantity=position.quantity,
                                       expected_tp_ticks=40, expected_sl_ticks=30, broker="Paper Trading",
                                       allow_paper_reanchor=True)
            if not active.target or not active.stop or active.plan != plan:
                return "PAPER_WORKING_BRACKET_REQUIRED"
        if dynamic:
            tighter = position.stop_loss < plan.stop_loss < plan.take_profit if buy else (
                plan.take_profit < plan.stop_loss < position.stop_loss)
            if (self.binding.get("paper_only") is not True or not self.binding.get("expected_quote_preset")
                    or plan.take_profit != position.take_profit or not tighter):
                return "PAPER_DYNAMIC_STOP_NOT_TIGHTER_OR_SCOPE_UNVERIFIED"

        def matches_position(view):
            return (view.page_ok and view.broker == "Paper Trading" and view.account == opened.account
                    and view.position == "open" and view.position_evidence == (position,)
                    and (view.working_orders == 2 or initial_ib3c and view.working_orders in (None, 0))
                    and (not initial_ib3c or view.foreground and self._ib3c_paper_protection(view))
                    and (not (dynamic or initial_ib3c) or opened.realized_pnl is None
                         or view.realized_pnl == opened.realized_pnl))

        def still_current():
            # Scoped Paper submits use the stricter deadline and quote check.
            # An expired submit window can still leave an owned, unsent draft to discard.
            return ((dynamic or initial_ib3c or time.monotonic() < deadline)
                    and matches_position(self.read(include_entry=False, include_trade_details=True))
                    and (dynamic or initial_ib3c or time.monotonic() < deadline))

        quote_refusal = None

        def valid_quote(*, allow_recent=False):
            nonlocal quote_refusal
            if time.monotonic() >= deadline:
                quote_refusal = "edit_window_expired"
                return False
            view = self._recent_paper_position(opened) if allow_recent else None
            if view is None or view.paper_quote_at is None or not 0 <= time.monotonic() - view.paper_quote_at <= .25:
                view = self.read(include_entry=False, include_trade_details=True, include_paper_stop_quote=True)
            if time.monotonic() >= deadline:
                quote_refusal = "edit_window_expired"
                return False
            if not matches_position(view):
                quote_refusal = "paper_position_changed_or_unverified"
                return False
            if (not view.foreground or self.window is None
                    or self.auto.GetForegroundWindow() != self.window.NativeWindowHandle):
                quote_refusal = "bound_window_not_foreground"
                return False
            if (not view.paper_quote or view.execution_contract != position.contract or view.paper_quote_at is None
                    or not 0 <= time.monotonic() - view.paper_quote_at <= .75):
                quote_refusal = "execution_quote_unavailable_or_stale"
                return False
            bid, ask = view.paper_quote
            if not (plan.stop_loss < bid if buy else ask < plan.stop_loss):
                quote_refusal = "market_at_or_through_stop"
                return False
            if initial_ib3c and not (bid < plan.take_profit if buy else plan.take_profit < ask):
                quote_refusal = "market_at_or_through_target"
                return False
            return True

        if self.binding.get("expected_quote_preset") and self.binding.get("paper_only") is True:
            def own_dock():
                self.amended_owned_paper_dock = True

            if dynamic:
                options = ({"before_open": lambda: valid_quote(allow_recent=True)}
                           if self._fast_nq_paper_protection(opened) else {})
                outcome = amend_paper_bracket(self, position, plan, still_current, on_owned_dock_confirmed=own_dock,
                                              can_submit=valid_quote, **options)
                if outcome == "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED" and quote_refusal:
                    return f"{outcome}:{quote_refusal}"
                return outcome
            if initial_ib3c:
                outcome = amend_paper_bracket(self, position, plan, still_current, on_owned_dock_confirmed=own_dock,
                                              can_submit=valid_quote, initial_ib3c=True)
                if outcome == "PAPER_INITIAL_BRACKET_WINDOW_UNVERIFIED" and quote_refusal:
                    return f"{outcome}:{quote_refusal}"
                return outcome
            return amend_paper_bracket(self, position, plan, still_current, on_owned_dock_confirmed=own_dock)
        return amend_paper_bracket(self, position, plan, still_current)

    def _amend_tradovate_protection(self, opened, plan, deadline):
        if selected_tradovate_one_click(self.binding):
            return "TRADOVATE_OPERATOR_PRESET_READ_ONLY"
        selected = self._selected_tradovate_position(opened)
        if not (selected or tradovate_demo_view(opened, self.cfg)) or len(opened.position_evidence or ()) != 1:
            return ("TRADOVATE_SELECTED_ACCOUNT_OR_CONTRACT_UNVERIFIED" if selected_tradovate_protection_scope(self.cfg)
                    else "TRADOVATE_INDEPENDENT_DEMO_REQUIRED")
        position = opened.position_evidence[0]
        active = verify_post_entry(opened.position_evidence, opened.working_order_evidence,
                                   contract=opened.execution_contract, side=position.side, quantity=position.quantity,
                                   broker="Tradovate", contract_alias=tradovate_execution_alias(opened.execution_contract),
                                   **({"expected_tp_ticks": 40, "expected_sl_ticks": 30} if selected else {}))
        if not active.target or not active.stop or selected and active.plan != plan:
            return "TRADOVATE_WORKING_BRACKET_REQUIRED"

        def same_account(view):
            return (self._selected_tradovate_position(view) if selected else tradovate_demo_view(view, self.cfg)
                    ) and view.account == opened.account

        quote_options = {"include_execution_quote": True} if selected else {}

        def quote_valid(view):
            if (not same_account(view) or not view.execution_quote or view.execution_quote_at is None
                    or not 0 <= time.monotonic() - view.execution_quote_at <= .75):
                return False
            bid, ask = view.execution_quote
            return (plan.stop_loss < bid < plan.take_profit if position.side == "buy"
                    else plan.take_profit < ask < plan.stop_loss)

        def still_current():
            if time.monotonic() >= deadline:
                return False
            account = self.read(include_entry=False, **quote_options)
            if not same_account(account) or not self._select_account_tab("positions"):
                return False
            fresh = self.read(include_entry=False, include_trade_details=True, **quote_options)
            return (time.monotonic() < deadline and same_account(fresh)
                    and fresh.position_evidence == opened.position_evidence
                    and fresh.position == "open" and fresh.execution_contract == opened.execution_contract
                    and (not selected or quote_valid(fresh)))

        target, stop = active.target, active.stop
        stop_tightens = (plan.stop_loss > stop.stop_price if position.side == "buy"
                         else plan.stop_loss < stop.stop_price)
        target_update = (target, {"limit_price": plan.take_profit})
        stop_update = (stop, {"stop_price": plan.stop_loss})
        updates = (stop_update, target_update) if stop_tightens else (target_update, stop_update)
        expected = {order.order_id: order for order in (target, stop)}
        changed = False
        try:
            for order, prices in updates:
                updated = replace(order, **prices)
                if updated == order:
                    continue
                options = {"expected_orders": set(expected.values()), "can_submit": lambda: (
                    time.monotonic() < deadline and quote_valid(self.read(include_entry=False, **quote_options))
                )} if selected else {}
                outcome = edit_tradovate_working_order(self, order, next(iter(prices.values())), still_current, **options)
                if outcome not in ("SUBMITTED", "POSITION_EDITOR_SUBMISSION_UNCERTAIN"):
                    return "TRADOVATE_PARTIAL_" + outcome if changed else outcome
                expected[order.order_id] = updated
                if not still_current():
                    return "TRADOVATE_EXIT_UPDATE_UNVERIFIED"
                fresh = self.inspect_working_protection(opened)
                if (fresh is None or not same_account(fresh)
                        or {order.order_id: order for order in fresh.working_order_evidence or ()} != expected):
                    return "TRADOVATE_EXIT_UPDATE_UNVERIFIED"
                changed = True
            return "SUBMITTED"
        finally:
            current = self.read(include_entry=False, **quote_options)
            if self.manager and same_account(current):
                self._select_account_tab("positions")


class AccountMonitor:
    """UIA lives in its own COM-initialized thread; screenshots keep scanning."""
    def __init__(self, cfg, reader_factory=WindowsAccountReader):
        self.cfg, self.reader_factory = cfg, reader_factory
        self.condition = threading.Condition()
        self.stopped = threading.Event()
        self.requested = threading.Event()
        self.latest = AccountView(0)
        self.sequence = 0
        self.entry_sequence = 0
        self.request_generation = 0
        self.entry_generation = 0
        self.entry_latest = AccountView(0)
        self.activities = deque(maxlen=128)
        self.last_activity_signature = None
        self.thread = None
        self.failure = None
        self.inspect_trade_details = False
        self.protection_request = None
        self.protection_result = None
        self.owned_paper_dock = False

    def __enter__(self):
        self.thread = threading.Thread(target=self._worker, daemon=True, name="account-monitor")
        self.thread.start()
        return self

    def _worker(self):
        try:
            import uiautomation as auto
            with auto.UIAutomationInitializerInThread():
                reader = self.reader_factory(self.cfg)
                binding = self.cfg.get("position_guard", {})
                paper_quote_route = binding.get("paper_only") is True and valid_quote_preset_binding(binding)
                tradovate_quote_route = selected_tradovate_protection_scope(self.cfg)
                try:
                    next_entry_check = 0
                    while not self.stopped.is_set():
                        with self.condition:
                            generation = self.request_generation
                            current = self.latest
                            paper_exit = (paper_quote_route and self.inspect_trade_details and current.position == "open"
                                          and current.foreground and current.page_ok and current.account_type == "paper"
                                          and account_allowed(current.account, current.broker, self.cfg))
                            full = (generation > self.entry_generation
                                    or not paper_exit and time.monotonic() >= next_entry_check)
                            protection = self.protection_request
                            self.protection_request = None
                            if full:
                                self.requested.clear()
                        if protection is not None:
                            token, opened, plan, deadline = protection
                            try:
                                if plan is None:
                                    proof = reader.inspect_working_protection(opened)
                                else:
                                    proof = reader.amend_working_protection(opened, plan, deadline)
                            except Exception:
                                proof = None if plan is None else "BRACKET_AMENDMENT_UI_UNAVAILABLE"
                            with self.condition:
                                if plan is not None:
                                    self.owned_paper_dock = getattr(reader, "amended_owned_paper_dock", False) is True
                                self.protection_result = (token, proof)
                                self.condition.notify_all()
                        trade_details = {"include_trade_details": True} if self.inspect_trade_details else {}
                        if paper_exit and not full:
                            trade_details["include_paper_stop_quote"] = True
                        if tradovate_quote_route and self.inspect_trade_details:
                            trade_details["include_execution_quote"] = True
                        view = reader.read(include_entry=full, **trade_details)
                        self._publish(view, generation if full else None)
                        if full:
                            next_entry_check = time.monotonic() + .25
                        self.requested.wait(.02)
                finally:
                    reader.close()
        except Exception as error:
            with self.condition:
                self.latest = AccountView(time.monotonic(), reason=f"Account monitor failed: {error}")
                self.failure = self.latest
                self.sequence += 1
                self.condition.notify_all()

    def _publish(self, view, entry_generation=None):
        with self.condition:
            self.latest = view
            self.sequence += 1
            active = view.position == "open" or (view.working_orders is not None and view.working_orders > 0)
            signature = (view.account, view.broker, view.position, view.working_orders) if active else None
            if active and signature != self.last_activity_signature:
                self.activities.append(view)
            self.last_activity_signature = signature
            if entry_generation is not None:
                self.entry_latest = view
                self.entry_generation = entry_generation
                self.entry_sequence += 1
            self.condition.notify_all()

    def drain_activity(self):
        with self.condition:
            result = list(self.activities)
            self.activities.clear()
            return result

    def verify_working_protection(self, opened, timeout=3.0):
        return self._protection_operation(opened, None, timeout)

    def consume_paper_dock_ownership(self):
        with self.condition:
            owned, self.owned_paper_dock = self.owned_paper_dock, False
            return owned

    def amend_working_protection(self, opened, plan, timeout=None):
        if timeout is None:
            timeout = 20.0 if opened.broker == "Tradovate" else 9.0
        result = self._protection_operation(opened, plan, timeout)
        return result or "BRACKET_AMENDMENT_RESULT_UNAVAILABLE"

    def _protection_operation(self, opened, plan, timeout):
        token = object()
        with self.condition:
            self.protection_request = (token, opened, plan, time.monotonic() + timeout)
            self.requested.set()
            ready = self.condition.wait_for(
                lambda: self.failure is not None or (self.protection_result is not None
                        and self.protection_result[0] is token), timeout=timeout)
            if not ready and self.protection_request is not None and self.protection_request[0] is token:
                self.protection_request = None
            return self.protection_result[1] if ready and self.failure is None else None

    def fresh(self, timeout=None):
        with self.condition:
            # Cold COM/browser accessibility discovery can exceed the normal
            # per-signal budget. Only the first full observation gets longer.
            if timeout is None:
                timeout = 8.0 if self.entry_sequence == 0 else 2.0
            self.request_generation += 1
            target = self.request_generation
            self.requested.set()
            if not self.condition.wait_for(lambda: self.entry_generation >= target or self.failure is not None, timeout=timeout):
                return AccountView(time.monotonic(), reason="Fresh entry/account check timed out")
            if self.failure is not None:
                return self.failure
            return self.entry_latest

    def __exit__(self, *args):
        self.stopped.set()
        self.requested.set()
        if self.thread:
            self.thread.join(timeout=0.2)


class BotInstanceLock:
    """OS-held byte lock; even distinct config files cannot start two RUNs."""
    def __init__(self, path=ROOT / "nq_bot_single_instance.lock"):
        self.path = Path(path)

    def __enter__(self):
        import msvcrt
        self.stream = self.path.open("a+b")
        try:
            if os.fstat(self.stream.fileno()).st_size == 0:
                self.stream.write(b"0")
                self.stream.flush()
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.stream.close()
            raise RuntimeError("Another guarded RUN is already running")
        return self

    def __exit__(self, *args):
        import msvcrt
        self.stream.seek(0)
        msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
        self.stream.close()


class PositionGate:
    """Activity/closure acknowledgement, then two fresh FLAT/no-order reads.

    An unacknowledged reservation never expires by time. Closed fast trades
    may be acknowledged by a changed realized PnL from the pre-click baseline.
    """
    def __init__(self, cfg, monitor, state_path=ROOT / "nq_bot_position_state.json", dry=False, clock=time.monotonic):
        self.cfg, self.monitor, self.clock = cfg, monitor, clock
        self.path = Path(state_path) if state_path else None
        self.dry = dry
        binding = cfg.get("position_guard", {})
        self.expected_quote_preset = binding.get("expected_quote_preset")
        self.use_selected_quote_preset = selected_quote_preset_binding(binding)
        self.requires_quote_preset = self.expected_quote_preset is not None or self.use_selected_quote_preset
        self.tradovate_one_click = selected_tradovate_one_click(binding)
        self.expected_execution_contract = binding.get("expected_execution_contract")
        self.entry_requires_foreground = binding.get("entry_requires_foreground") is True
        self.ib3c_all_day = (cfg.get("ib3c_forward_paper") == "control" and cfg.get("ib3c_forward_date") is None
                             and binding.get("paper_only") is True)
        if binding.get("tradovate_one_click") and not self.tradovate_one_click:
            raise ValueError("Tradovate one-click requires the selected account and exact preset chart")
        if "expected_quote_preset" in binding and not valid_quote_preset_binding(binding):
            raise ValueError("Expected quote preset requires a nonempty label and an exact Paper chart binding")
        if binding.get("use_selected_quote_preset") and not self.use_selected_quote_preset:
            raise ValueError("Selected quote preset requires a pinned account and dated execution chart")
        self.max_contracts = 1
        if (cfg.get("ib3c_forward_paper") is not None and binding.get("tradovate_market_ticket") is not True
                and not self.tradovate_one_click):
            from ib3c_forward_paper import FORWARD_MAX_CONTRACTS

            contract = self.expected_execution_contract or ""
            if (binding.get("paper_only") is not True or not self.requires_quote_preset
                    or not self.entry_requires_foreground or DATED_EXECUTION_CONTRACT.fullmatch(contract) is None):
                raise ValueError("IB3C entry quantity requires the exact Paper quote and contract binding")
            self.max_contracts = FORWARD_MAX_CONTRACTS[contract[:-5]]
        self.active_account = binding.get("account_detection") == "active" and not binding.get("tradovate_demo_only")
        if self.active_account and not valid_active_entry_binding(binding):
            raise ValueError("Active account requires a bound chart and exact dated execution contract")
        if binding.get("tradovate_market_ticket") is True and not selected_tradovate_market_scope(cfg):
            raise ValueError("Tradovate market ticket requires the selected account and exact execution chart")
        bind_on_read = (binding.get("account_detection") == "auto" or binding.get("tradovate_demo_only")
                        or self.active_account and binding.get("pin_selected_account") is not True)
        self.account = None if bind_on_read else binding.get("account")
        self.broker = None if bind_on_read else binding.get("broker")
        self.phase = "flat"
        self.reserved_at = -1
        self.claimed_view = None
        self.claimed_signal_check = None
        self.claimed_market_signal_check = None
        self.claimed_signal_profile = None
        self.dispatched_at = None
        self.paper_dispatch_quote = None
        self.order_acknowledgment = None
        self.last_seen = -1
        self.flat_reads = 0
        self.last_flat_at = -1
        self.reservation_realized_pnl = None
        self.saved_pending_at = None
        self.release_evidence = ""
        self.activity_at = -1
        self.reason = "Waiting for account read"
        if self.path and self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if data.get("phase") not in ("flat", "pending", "open", "working"):
                    raise ValueError("Invalid guard phase")
                if data.get("phase") != "flat" and not account_allowed(data.get("account"), data.get("broker"), cfg):
                    raise ValueError("Unresolved reservation for a different account")
                self.phase = data["phase"]
                if self.phase != "flat":
                    self.account, self.broker = data["account"], data["broker"]
                if self.phase == "pending":
                    self.reservation_realized_pnl = money_value(data.get("reservation_realized_pnl"))
                    saved_at = data.get("updated_epoch")
                    if type(saved_at) in (int, float) and 0 < saved_at <= time.time():
                        self.saved_pending_at = saved_at
            except Exception as error:
                raise RuntimeError(f"Position lock cannot be trusted: {error}") from error

    def _save(self, phase):
        if not self.dry and self.path:
            data = dict(phase=phase, account=self.account, broker=self.broker,
                        updated_epoch=time.time(), max_contracts=self.max_contracts)
            if phase == "pending":
                data["reservation_realized_pnl"] = self.reservation_realized_pnl
            temporary = self.path.with_suffix(".tmp")
            with temporary.open("w", encoding="utf-8") as stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        self.phase = phase
        if phase == "flat":
            self.reservation_realized_pnl = None

    def observe(self, view):
        if (self.account is None and account_allowed(view.account, view.broker, self.cfg)
                and (not self.active_account or view.foreground and view.position in ("flat", "open"))
                and self._matches_scope(view) and view.page_ok and 0 <= self.clock() - view.observed_at <= 0.75):
            # Bind ONCE per run. Switching accounts later blocks until restart.
            self.account, self.broker = view.account, view.broker
        # The capture loop may be slower than a very short open/close cycle.
        # Consume latched positive activity before examining the latest FLAT.
        drain = getattr(type(self.monitor), "drain_activity", None)
        if drain is not None:
            for activity in self.monitor.drain_activity():
                if (activity.account == self.account and activity.broker == self.broker
                        and activity.page_ok and self._matches_scope(activity)
                        and 0 <= activity.observed_at <= self.clock()
                        and (self.phase != "pending" or activity.observed_at > self.reserved_at)):
                    if activity.position == "open":
                        self._acknowledge_order(activity, "position_open")
                        if self.phase != "open":
                            self._save("open")
                    elif activity.working_orders is not None and activity.working_orders > 0:
                        self._acknowledge_order(activity, "working_orders")
                        if self.phase in ("pending", "flat"):
                            self._save("working")
                    else:
                        continue
                    self.activity_at = max(self.activity_at, activity.observed_at)
                    self.flat_reads = 0
                    self.last_flat_at = -1
        identity_ok = (view.account == self.account and view.broker == self.broker and view.page_ok
                       and self._matches_scope(view))
        age = self.clock() - view.observed_at
        # Positive activity only locks the account. Do not discard an OPEN
        # seen after reservation because the slower quote hit-test took time.
        if identity_ok and age >= 0 and view.position == "open":
            self.flat_reads = 0
            if self.phase == "pending" and view.observed_at <= self.reserved_at:
                self.reason = "BLOCKED: old position observation predates reservation"
                return False
            self._acknowledge_order(view, "position_open")
            if self.phase != "open":
                self._save("open")
            self.activity_at = max(self.activity_at, view.observed_at)
            self.reason = "BLOCKED: open position (BUY and SELL ignored)"
            return False
        if not identity_ok or not 0 <= age <= 0.75:
            # Re-reading the same cached snapshot after it ages out cannot
            # allow a click or negate an already accepted independent read.
            cached_flat = (self.phase == "flat" and identity_ok and 0.75 < age <= MAX_FLAT_READ_GAP
                           and view.observed_at == self.last_seen)
            if not cached_flat:
                self.flat_reads = 0
            self.reason = "BLOCKED: account/page unavailable or stale"
            return False
        if view.working_orders is not None and view.working_orders > 0:
            self.flat_reads = 0
            if self.phase == "pending" and view.observed_at <= self.reserved_at:
                self.reason = "BLOCKED: old order observation predates reservation"
                return False
            self._acknowledge_order(view, "working_orders")
            if self.phase == "pending":
                self._save("working")
            self.activity_at = max(self.activity_at, view.observed_at)
            self.reason = "BLOCKED: working orders (BUY and SELL ignored)"
            return False
        if view.position != "flat" or view.working_orders != 0:
            self.flat_reads = 0
            self.reason = "BLOCKED: unreadable position or working orders"
            return False
        if view.paper_empty_welcome and self.phase != "flat":
            self.flat_reads = 0
            self.reason = "BLOCKED: Paper welcome cannot clear an existing order or position reservation"
            return False
        if view.observed_at <= self.activity_at:
            self.flat_reads = 0
            self.reason = "BLOCKED: flat observation predates recorded position/order activity"
            return False
        current_pnl = money_value(view.realized_pnl)
        # Paper can post an opening commission before exposing the position.
        # All-day IB3C reconciles missing activity with independent account reads instead.
        pnl_changed = (self.phase == "pending" and not self.ib3c_all_day and self.reservation_realized_pnl is not None
                       and current_pnl is not None
                       and current_pnl != self.reservation_realized_pnl
                       and view.observed_at > self.reserved_at)
        if self.phase == "pending" and not pnl_changed:
            self.flat_reads = 0
            self.reason = "BLOCKED: entry reserved; waiting for position/order activity or verified closure"
            return False
        if view.observed_at > self.last_seen:
            self.last_seen = view.observed_at
            if self.phase == "flat" and view.observed_at - self.last_flat_at > MAX_FLAT_READ_GAP:
                self.flat_reads = 0
            if self.last_flat_at < 0 or view.observed_at - self.last_flat_at >= 0.10:
                self.flat_reads += 1
                self.last_flat_at = view.observed_at
        if self.phase in ("open", "working", "pending") and self.flat_reads >= 2:
            if pnl_changed:
                self._acknowledge_order(view, "realized_pnl_changed_and_two_flat_reads")
            self.release_evidence = ("realized_pnl_changed_and_two_flat_reads" if pnl_changed else
                                     "working_orders_cleared_and_two_flat_reads" if self.phase == "working" else
                                     "position_closed_and_two_flat_reads")
            self._save("flat")
        # OPEN -> FLAT is determined by the account pane, even when entry
        # controls are covered or missing. Clicking still requires both checks.
        if self.phase == "pending":
            self.reason = "BLOCKED: closure detected; waiting for two fresh flat observations"
            return False
        if not self.entry_quantity_allowed(view.quantity):
            self.reason = ("BLOCKED: entry quantity is not exactly 1" if self.max_contracts == 1 else
                           f"BLOCKED: entry quantity must be between 1 and {self.max_contracts}")
            return False
        if not self._entry_is_fresh(view):
            self.reason = "BLOCKED: entry controls need a fresh check"
            return False
        if not self._active_route_ok(view):
            self.reason = "BLOCKED: active account needs the foreground and the exact bound execution chart"
            return False
        if not self._entry_preset_ok(view):
            label = repr(self.expected_quote_preset) if self.expected_quote_preset else "Selected preset"
            broker = "Paper" if self.broker == "Paper Trading" else self.broker
            self.reason = f"BLOCKED: {label} is unverified on both {broker} quote controls"
            return False
        if not entry_surface_available(view):
            self.reason = "BLOCKED: " + (view.surface_detail or "TradingView controls or scan area are covered/unverified")
            return False
        allowed = self.phase == "flat" and self.flat_reads >= 2
        self.reason = (f"READY: flat, no working orders, quantity {view.quantity}" if allowed else
                       "BLOCKED: entry reserved; waiting to observe open then closed" if self.phase == "pending" else
                       "BLOCKED: waiting for two fresh flat observations")
        return allowed

    def entry_quantity_allowed(self, quantity):
        return type(quantity) is int and 1 <= quantity <= self.max_contracts

    def _entry_is_fresh(self, view):
        return view.entry_observed_at is None or 0 <= self.clock() - view.entry_observed_at <= .75

    def _active_route_ok(self, view):
        return (not self.active_account
                or (view.foreground and view.entry_observed_at is not None and bool(view.chart_bounds)
                    and view.execution_contract == self.expected_execution_contract
                    and view.entry_surface_clear is True))

    def _preset_account_ok(self, view):
        if self.tradovate_one_click:
            return view.broker == "Tradovate" and account_allowed(view.account, view.broker, self.cfg)
        return view.broker == "Paper Trading" and view.account_type == "paper"

    def _entry_preset_ok(self, view):
        return (not self.requires_quote_preset
                or (bool(view.quote_preset) and (self.use_selected_quote_preset or view.quote_preset == self.expected_quote_preset)
                    and self._preset_account_ok(view)
                    and view.entry_observed_at is not None
                    and (not self.entry_requires_foreground or view.foreground)
                    and bool(view.chart_bounds) and view.entry_surface_clear is True
                    and DATED_EXECUTION_CONTRACT.fullmatch(view.execution_contract or "") is not None
                    and (self.expected_execution_contract is None
                         or view.execution_contract == self.expected_execution_contract)))

    def _matches_scope(self, view):
        return (not self.cfg.get("position_guard", {}).get("tradovate_demo_only")
                or tradovate_demo_view(view, self.cfg))

    def _entry_retry_allowed(self, view):
        # Modest UI lag may trigger a new read of the same known-flat account.
        # observe() still requires a fresh snapshot to authorize anything.
        age = self.clock() - view.observed_at
        return (self.phase == "flat" and view.position == "flat"
                 and view.working_orders == 0 and self.entry_quantity_allowed(view.quantity)
                and view.account == self.account and view.broker == self.broker
                and view.page_ok and self._matches_scope(view) and 0 <= age <= MAX_FLAT_READ_GAP
                and (age > 0.75 or self.flat_reads < 2 or not entry_surface_available(view)
                     or not self._entry_is_fresh(view) or not self._entry_preset_ok(view)
                     or not self._active_route_ok(view)))

    def _fresh_entry_check(self):
        for _ in range(2):
            view = self.monitor.fresh()
            if self.observe(view):
                return view
            if not self._entry_retry_allowed(view):
                break
        return None

    def refresh_for_signal(self, view):
        """Resolve a new signal against fresh UI, without reserving/clicking."""
        if not self._entry_retry_allowed(view):
            return False
        return self._fresh_entry_check() is not None

    def claim(self, source_profile=None, source_bounds=None, before_reserve=None, before_market_ticket_dispatch=None,
              *, expected_quantity=None):
        # Re-read immediately before claiming; do not click using a cached UI.
        view = self._fresh_entry_check()
        if view is None:
            return False
        if expected_quantity is not None and view.quantity != expected_quantity:
            self.reason = "BLOCKED: entry quantity changed before reservation"
            return False
        if source_profile is not None:
            actual_bounds = (view.signal_chart_bounds or {}).get(source_profile)
            if actual_bounds is None or tuple(actual_bounds) != tuple(source_bounds or ()):
                self.reason = "BLOCKED: signal chart changed, covered or unavailable before entry"
                return False
        if self.cfg.get("use_ticket", False):
            self.reason = "BLOCKED: ticket quantity is not validated; use calibrated one-click mode"
            return False
        if not view.buy_point or not view.sell_point:
            self.reason = "BLOCKED: chart quote buttons not verified"
            return False
        if before_reserve is not None and not before_reserve():
            self.reason = "BLOCKED: realtime signal changed, expired or panel unreadable before reservation"
            return False
        self.reservation_realized_pnl = money_value(view.realized_pnl)
        self.release_evidence = ""
        self.dispatched_at = None
        self.paper_dispatch_quote = None
        self.order_acknowledgment = None
        self._save("pending")  # Durable before any order-button click.
        self.reserved_at = self.clock()
        self.claimed_view = view
        if self.requires_quote_preset or self.active_account:
            self.claimed_signal_check = before_reserve
            self.claimed_signal_profile = source_profile
        if selected_tradovate_market_scope(self.cfg):
            self.claimed_market_signal_check = before_market_ticket_dispatch
        self.flat_reads = 0
        self.reason = "BLOCKED: entry reserved before click"
        return True

    def mark_order_dispatch(self):
        if self.phase != "pending" or self.claimed_view is None or self.dispatched_at is not None:
            raise RuntimeError("Order dispatch requires a new reservation")
        if self.cfg.get("position_guard", {}).get("tradovate_market_ticket") is True:
            self._block_entry_dispatch("Tradovate market order requires the independently verified attached-exits ticket")
        if self.requires_quote_preset:
            claimed = self.claimed_view
            broker = claimed.broker
            preset = claimed.quote_preset
            layout = (claimed.buy_point, claimed.sell_point, claimed.chart_bounds, claimed.execution_contract)
            for _ in range(2):
                view = self.monitor.fresh()
                current = (view.buy_point, view.sell_point, view.chart_bounds, view.execution_contract)
                if view.quantity is not None and view.quantity != claimed.quantity:
                    self._block_entry_dispatch("entry quantity changed before dispatch")
                if (current == layout and view.quote_preset == preset and self._can_confirm_flat(view)
                        and view.observed_at > self.reserved_at
                        and view.entry_observed_at > max(claimed.entry_observed_at, self.reserved_at)):
                    break
                # Retry missing or stale UI evidence only while the known account
                # is still flat. Every price-control and signal check remains required.
                if (not view.page_ok or view.account != self.account or not self._preset_account_ok(view)
                        or view.position != "flat"
                         or view.working_orders != 0 or view.quantity != claimed.quantity
                        or not 0 <= self.clock() - view.observed_at <= MAX_FLAT_READ_GAP
                        or view.quote_preset not in (None, preset)
                        or any(a is not None and a != b for a, b in zip(current, layout))):
                    self._block_entry_dispatch(f"{broker} quote preset or bound chart changed before dispatch")
            else:
                self._block_entry_dispatch(f"{broker} quote preset or bound chart changed before dispatch")
            self._verify_dispatch_signal(view, prefix=f"{broker} ")
            if not self._can_confirm_flat(view):
                self._block_entry_dispatch(f"{broker} quote proof expired before dispatch")
            if view.paper_quote is not None and view.paper_quote_at is not None:
                self.paper_dispatch_quote = (view.paper_quote, view.paper_quote_at)
            self.claimed_signal_check = None
            self.claimed_signal_profile = None
        elif self.active_account:
            claimed = self.claimed_view
            view = self.monitor.fresh()
            if (not self._can_confirm_flat(view) or view.observed_at <= self.reserved_at
                    or view.entry_observed_at <= max(claimed.entry_observed_at, self.reserved_at)
                    or (view.buy_point, view.sell_point, view.chart_bounds, view.execution_contract)
                    != (claimed.buy_point, claimed.sell_point, claimed.chart_bounds, claimed.execution_contract)):
                self._block_entry_dispatch("active account or execution chart could not be reconfirmed")
            self._verify_dispatch_signal(view)
            if not self._can_confirm_flat(view):
                self._block_entry_dispatch("active account proof expired before dispatch")
            self.claimed_signal_check = None
            self.claimed_signal_profile = None
        if self.cfg.get("position_guard", {}).get("tradovate_demo_only"):
            view = self.monitor.fresh()
            claimed = self.claimed_view
            if (not self._can_confirm_flat(view) or view.entry_observed_at is None
                    or not claimed.execution_contract
                    or (view.buy_point, view.sell_point, view.execution_contract)
                    != (claimed.buy_point, claimed.sell_point, claimed.execution_contract)):
                self.cancel_undispatched_claim()
                self.reason = "BLOCKED: independent Tradovate Demo entry could not be reconfirmed"
                raise RuntimeError(self.reason)
        self.dispatched_at = self.clock()
        self.monitor.inspect_trade_details = True

    def mark_market_ticket_dispatch(self, view):
        """Commit the staged native ticket only while the reserved account and signal are current."""
        if self.phase != "pending" or self.claimed_view is None or self.dispatched_at is not None:
            raise RuntimeError("Market ticket dispatch requires a new reservation")

        def still_current():
            return (selected_tradovate_market_scope(self.cfg)
                    and (view.account, view.broker) == (self.account, self.broker)
                    and (view.account, view.broker) == (self.claimed_view.account, self.claimed_view.broker)
                    and view.page_ok and view.foreground and view.position == "flat" and view.working_orders == 0
                    and view.execution_contract == self.expected_execution_contract
                    and view.observed_at > self.reserved_at and 0 <= self.clock() - view.observed_at <= .75)

        if not still_current():
            self._block_entry_dispatch("Tradovate account, working orders or market ticket route changed before dispatch")
        if self.claimed_market_signal_check is None:
            self._verify_dispatch_signal(view, prefix="Tradovate ")
        else:
            bounds = (view.signal_chart_bounds or {}).get(self.claimed_signal_profile)
            if bounds is None or not self.claimed_market_signal_check(bounds):
                self._block_entry_dispatch("Tradovate signal chart or optical packet changed before dispatch")
        if not still_current():
            self._block_entry_dispatch("Tradovate market ticket account proof expired before dispatch")
        self.claimed_signal_check = None
        self.claimed_market_signal_check = None
        self.claimed_signal_profile = None
        self.dispatched_at = self.clock()
        self.monitor.inspect_trade_details = True

    def mark_video_market_ticket_dispatch(self, contract, signal_bounds, signal_check, verified_button, refresh_account):
        """Commit only a freshly re-read, structurally protected native ticket."""
        from video_strategy_broker import video_entry_scope

        if self.phase != "pending" or self.claimed_view is None or self.dispatched_at is not None:
            raise RuntimeError("Structural Market ticket dispatch requires a new reservation")

        account = self.account, self.broker
        if not video_entry_scope(self.cfg) or (self.claimed_view.account, self.claimed_view.broker) != account:
            self._block_entry_dispatch("structural Market reserved account scope changed")
        if contract != self.expected_execution_contract or contract != self.claimed_view.execution_contract:
            self._block_entry_dispatch("structural Market dated execution contract changed")
        bounds = (signal_bounds or {}).get(self.claimed_signal_profile)
        if self.claimed_signal_profile is None or bounds is None:
            self._block_entry_dispatch("structural Market signal chart is unavailable before dispatch")
        try:
            button, failure = verified_button()
        except Exception as error:
            self._block_entry_dispatch(f"structural Market final ticket read failed ({type(error).__name__})")
        if button is None or failure is not None:
            self._block_entry_dispatch(failure or "structural Market final submit button is missing")

        # A fresh account traversal must start after the complete ticket
        # readback, so slow ticket controls cannot age out the account proof.
        ticket_checked_at = self.clock()
        try:
            view = refresh_account()
        except Exception as error:
            self._block_entry_dispatch(f"structural Market final account refresh failed ({type(error).__name__})")
        if view is None:
            self._block_entry_dispatch("structural Market trading window changed during final account refresh")
        if not view.page_ok:
            self._block_entry_dispatch("structural Market final account read could not verify the TradingView page")
        if not view.foreground:
            self._block_entry_dispatch("structural Market TradingView window left the foreground before dispatch")
        if (view.account, view.broker) != account or (self.broker == "Paper Trading" and view.account_type != "paper"):
            self._block_entry_dispatch("structural Market final account read did not match the selected account and broker")
        if view.position != "flat":
            self._block_entry_dispatch(f"structural Market final account position is {view.position}, expected flat")
        if view.working_orders != 0:
            self._block_entry_dispatch(f"structural Market final working order count is {view.working_orders}, expected 0")
        if view.observed_at < ticket_checked_at or view.observed_at <= self.reserved_at:
            self._block_entry_dispatch("structural Market final account read predates the ticket verification")
        try:
            signal_ready = signal_check(bounds)
        except Exception as error:
            self._block_entry_dispatch(f"structural Market final signal read failed ({type(error).__name__})")
        if not signal_ready:
            self._block_entry_dispatch("structural Market signal changed or expired before dispatch")
        if not 0 <= self.clock() - view.observed_at <= .75:
            self._block_entry_dispatch("structural Market final account read expired before dispatch")
        self.claimed_signal_check = None
        self.claimed_market_signal_check = None
        self.claimed_signal_profile = None
        self.dispatched_at = self.clock()
        self.monitor.inspect_trade_details = True
        return button

    def _verify_dispatch_signal(self, view, *, prefix=""):
        profile = self.claimed_signal_profile
        if profile is not None:
            bounds = (view.signal_chart_bounds or {}).get(profile)
            claimed_bounds = (self.claimed_view.signal_chart_bounds or {}).get(profile)
            if bounds is None or tuple(bounds) != tuple(claimed_bounds or ()):
                self._block_entry_dispatch(f"{prefix}signal chart changed before dispatch")
        if self.claimed_signal_check is not None and not self.claimed_signal_check():
            self._block_entry_dispatch("realtime signal changed or expired during the final quote check")

    def _block_entry_dispatch(self, detail):
        self.cancel_undispatched_claim()
        self.reason = "BLOCKED: " + detail
        raise EntryDispatchBlocked(self.reason)

    def _acknowledge_order(self, view, source):
        if (self.dispatched_at is not None and self.order_acknowledgment is None
                and self.dispatched_at < view.observed_at <= self.clock()
                and view.observed_at - self.dispatched_at <= ORDER_ACK_TIMEOUT
                and (view.account, view.broker) == (self.account, self.broker) and view.page_ok
                and self._matches_scope(view)):
            self.order_acknowledgment = OrderAcknowledgment(source, view)

    def cancel_undispatched_claim(self):
        """Clear a local abort only when the order button was never attempted."""
        if self.phase == "pending" and self.claimed_view is not None and self.dispatched_at is None:
            self._save("flat")
            self.claimed_view = None
            self.claimed_signal_check = None
            self.claimed_market_signal_check = None
            self.claimed_signal_profile = None

    def entry_config(self, cfg):
        if self.phase != "pending" or self.claimed_view is None:
            raise RuntimeError("No claimed entry coordinates")
        return dict(cfg, buy_btn=self.claimed_view.buy_point, sell_btn=self.claimed_view.sell_point)

    def still_flat(self):
        """Ticket confirmation recheck; a reservation alone is not permission."""
        return self._can_confirm_flat(self.monitor.fresh())

    def _can_confirm_flat(self, view):
        return (self.phase == "pending" and view.account == self.account
                and view.broker == self.broker and view.position == "flat" and self._matches_scope(view)
                and view.working_orders == 0 and self.entry_quantity_allowed(view.quantity)
                and (self.claimed_view is None or view.quantity == self.claimed_view.quantity)
                and entry_surface_available(view) and view.page_ok
                and self._entry_is_fresh(view) and self._entry_preset_ok(view) and self._active_route_ok(view)
                and 0 <= self.clock() - view.observed_at <= 0.75)

    def reset(self, *, require_foreground=False, require_entry_controls=True):
        """Explicit read-only recovery: no click permission is granted by reset.

        Window focus/coverage matters for clicking, not reading the bound
        account. Recovery still requires 3 independent fresh FLAT snapshots.
        A subsequent entry must independently pass the full visibility guard.
        """
        self.flat_reads = 0
        self.last_flat_at = -1
        independent = 0
        previous = -1
        deadline = time.monotonic() + 20.0
        observations = 0
        while observations < 40:
            view = self.monitor.fresh()
            # A cold or rebuilding accessibility tree is not evidence of an
            # open/flat account. Retry only transport/discovery failures,
            # never a positive position/order or a rejected account identity.
            transient = (view.position == "unknown" and not view.account and not view.broker
                         and view.working_orders is None
                         and view.reason.startswith(("Account read failed:",
                                                     "Fresh entry/account check timed out")))
            if transient and time.monotonic() < deadline:
                independent = 0
                previous = -1
                time.sleep(.10)
                continue
            # Discovery retries use the startup time budget, not the limit
            # for repeated account snapshots. Otherwise a missing browser
            # incorrectly reports non-independent FLAT reads after ~4s.
            observations += 1
            # A clear/brand-new lock binds to the approved account connected
            # now. An unresolved lock stays bound to its original account.
            entry_ok = (not require_entry_controls or
                        self.entry_quantity_allowed(view.quantity) and self._entry_is_fresh(view))
            if (self.account is None and self.broker is None
                    and account_allowed(view.account, view.broker, self.cfg)
                    and self._matches_scope(view)
                    and (not self.active_account or view.foreground)
                    and view.page_ok and view.position == "flat" and view.working_orders == 0
                    and entry_ok
                    and 0 <= self.clock() - view.observed_at <= .75):
                self.account, self.broker = view.account, view.broker
            # Recovery never overrides a positive OPEN or unknown UI state.
            if (view.position != "flat" or view.working_orders != 0 or not entry_ok
                    or view.account != self.account or view.broker != self.broker
                    or not view.page_ok or (require_foreground and not view.foreground)
                    or (view.paper_empty_welcome and self.phase != "flat")
                    or not self._matches_scope(view)
                    or not 0 <= self.clock() - view.observed_at <= 0.75):
                raise RuntimeError(f"Cannot reset: position={view.position}, orders={view.working_orders}, "
                                   f"quantity={view.quantity}, account={masked_account(view.account)}/{view.broker}, "
                                   f"expected={masked_account(self.account)}/{self.broker}; fresh same-account FLAT not verified; {view.reason}")
            if previous < 0 or view.observed_at - previous >= 0.10:
                independent += 1
                previous = view.observed_at
            if independent >= 3:
                break
            # Warm UIA reads can exhaust all attempts before 100ms elapses.
            # Space requests, while still validating each returned timestamp.
            time.sleep(.10)
        if independent < 3:
            raise RuntimeError("Cannot reset: flat observations not independent")
        self._save("flat")
        self.saved_pending_at = None
        self.reserved_at = -1
        self.claimed_view = None
        self.claimed_signal_check = None
        self.claimed_market_signal_check = None
        self.claimed_signal_profile = None
        self.dispatched_at = None
        self.paper_dispatch_quote = None
        self.order_acknowledgment = None
        self.flat_reads = 0
        self.reason = "Reset verified; waiting for independent entry-surface checks"


def configuration_errors(cfg):
    binding = cfg.get("position_guard", {})
    missing = [key for key in ("window_title", "page_url") if not binding.get(key)]
    mode = binding.get("account_detection", "configured")
    if mode not in ("configured", "auto", "active"):
        missing.append("valid account_detection (configured/auto/active)")
    if binding.get("tradovate_demo_only"):
        if not account_allowed(binding.get("tradovate_demo_account"), "Tradovate", cfg):
            missing.append("exact independent Tradovate Demo account")
    elif mode == "active":
        if not valid_active_entry_binding(binding):
            missing.append("active account requires a bound chart and exact dated execution contract")
        if (binding.get("pin_selected_account") is True
                and not account_allowed(binding.get("account"), binding.get("broker"), cfg)):
            missing.append("active account pin requires a complete account and supported broker identity")
    elif mode != "auto" and not approved_accounts(cfg):
        missing.append("accounts")
    if "expected_quote_preset" in binding and not valid_quote_preset_binding(binding):
        missing.append("expected_quote_preset requires a nonempty label and an exact Paper chart binding")
    if binding.get("use_selected_quote_preset") and not selected_quote_preset_binding(binding):
        missing.append("Selected quote preset requires a pinned account and dated execution chart")
    if binding.get("tradovate_one_click") and not selected_tradovate_one_click(binding):
        missing.append("Tradovate one-click requires the selected account and exact preset chart")
    if binding.get("tradovate_market_ticket") and not selected_tradovate_market_scope(cfg):
        missing.append("Tradovate market ticket requires the selected account and exact execution chart")
    return ["Missing position guard binding: " + ", ".join(missing)] if missing else []
