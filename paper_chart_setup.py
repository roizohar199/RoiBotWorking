"""Select the requested execution or LH signal symbol in the existing Paper layout."""

import re
import time

from combined_paper import PAPER_BROKER, SCALPING_LAYOUT, SCALPING_PAGE
from combined_paper_focus import _identity, _parent_chain, _target_tree
from paper_bracket_editor import _invoke, _single
from position_guard import WindowsAccountReader, account_allowed, selected_tradovate_one_click


_DATED_CONTRACT = re.compile(r"(MNQ|NQ)[HMUZ]20\d{2}")
_CHART_INSTRUMENT = r"Chart for CME_MINI:(?:MNQ|NQ)(?:1!|[HMUZ]20\d{2})"
_SEARCH = "Symbol, ISIN, or CUSIP"


def _images(reader, root):
    return [(node, node.Name) for node, _ in _target_tree(root, {"ImageControl"})
            if node.Name.startswith("Chart for ") and reader._visible(node)]


def _chart(reader, name):
    return _single([node for node, _ in _target_tree(reader.document, {"GroupControl"})
                    if node.Name == name and reader._visible(node)])


def _inside(node, root):
    root_id = _identity(root)
    return bool(root_id and any(_identity(parent) == root_id for parent in _parent_chain(node, 24)))


def focus_paper_window(cfg):
    """Hand focus from the launcher to the selected Paper account's window."""
    scope = cfg["position_guard"]
    if ((scope.get("window_title"), scope.get("page_url"), scope.get("paper_only"))
            != (SCALPING_LAYOUT, SCALPING_PAGE, True) or scope.get("tradovate_demo_only")):
        return False
    discovery = dict(cfg, position_guard=dict(scope, account_detection="active"))
    for key in ("account", "broker"):
        discovery["position_guard"].pop(key, None)
    return _focus_window(discovery, lambda view: account_allowed(view.account, view.broker, discovery))


def selected_paper_account(cfg, *, timeout=4.0):
    """Read the operator's selected Paper account before pinning the combined run."""
    scope = cfg["position_guard"]
    if ((scope.get("window_title"), scope.get("page_url"), scope.get("paper_only"))
            != (SCALPING_LAYOUT, SCALPING_PAGE, True) or scope.get("tradovate_demo_only")):
        raise ValueError("Selected Paper account requires the bound scalping layout")
    discovery = dict(cfg, position_guard=dict(scope, account_detection="active"))
    for key in ("account", "broker"):
        discovery["position_guard"].pop(key, None)
    return selected_scalping_account(discovery, timeout=timeout).account


def selected_scalping_account(cfg, *, timeout=4.0):
    """Read the single foreground account selected in the scalping layout."""
    scope = cfg["position_guard"]
    if ((scope.get("window_title"), scope.get("page_url"), scope.get("account_detection"))
            != (SCALPING_LAYOUT, SCALPING_PAGE, "active") or scope.get("tradovate_demo_only")):
        raise ValueError("Selected account requires the bound scalping layout")
    label = "selected TradingView Paper account" if scope.get("paper_only") else "selected TradingView account"
    reader = WindowsAccountReader(cfg)
    try:
        deadline = time.monotonic() + timeout
        while True:
            view = reader.read(include_entry=False)
            if (view.page_ok and view.foreground and view.position in ("flat", "open")
                    and type(view.working_orders) is int and view.working_orders >= 0
                    and account_allowed(view.account, view.broker, cfg)):
                return view
            if time.monotonic() >= deadline:
                raise ValueError(f"Open the {label} and its Positions panel")
            time.sleep(0.15)
    finally:
        reader.close()


def focus_active_account_window(cfg):
    """Hand focus to the TradingView layout with the account selected by the operator."""
    scope = cfg["position_guard"]
    if ((scope.get("window_title"), scope.get("page_url"), scope.get("account_detection"))
            != (SCALPING_LAYOUT, SCALPING_PAGE, "active") or scope.get("paper_only")
            or scope.get("tradovate_demo_only")):
        return False
    return _focus_window(cfg, lambda view: account_allowed(view.account, view.broker, cfg))


def _focus_window(cfg, verify_account):
    import uiautomation as auto

    reader = WindowsAccountReader(cfg)
    try:
        reader.auto = auto
        reader._bind(include_entry=False)
        window = reader.window
        view = reader.read(include_entry=False)
        if not view.page_ok or window is None or not verify_account(view):
            return False
        # A background empty Paper welcome cannot prove flat or retain its
        # reader binding. The exact layout window can still be brought forward.
        if not view.foreground:
            window.SetActive(waitTime=0)
        return reader.auto.GetForegroundWindow() == window.NativeWindowHandle
    finally:
        reader.close()


def select_paper_contract(cfg, contract):
    """Select the exact dated execution contract on Chart #4."""
    return _select_paper_symbol(cfg, contract, signal_chart=False)


def select_lh_paper_symbol(cfg, contract):
    """Match the one-minute LH source; retain NQ1! for the Q24L source."""
    return _select_paper_symbol(cfg, contract, signal_chart=True)


def select_q24l_paper_symbol(cfg, contract):
    """Keep NQ1! for Q24L NQ and use the exact dated minute pane for Q24L MNQ."""
    return _select_paper_symbol(cfg, contract, signal_chart=True, dated_micro_signal=True)


def select_video_paper_symbol(cfg, contract):
    """Use the exact dated contract in Chart #1 for absolute structural prices."""
    return _select_paper_symbol(cfg, contract, signal_chart=True, dated_signal=True)


def _select_paper_symbol(cfg, contract, *, signal_chart, dated_micro_signal=False, dated_signal=False):
    """Open the bound pane's symbol picker and verify the symbol and layout.

    Startup calls this only while holding the runner lock and before arming
    orders. It uses the existing account reader and never changes the broker.
    """
    scope = cfg["position_guard"]
    instrument = _DATED_CONTRACT.fullmatch(contract) if isinstance(contract, str) else None
    paper = scope.get("paper_only") is True and scope.get("broker") == PAPER_BROKER
    tradovate = (selected_tradovate_one_click(scope)
                 or scope.get("account_detection") == "active" and not scope.get("paper_only")
                 and scope.get("broker") == "Tradovate" and scope.get("tradovate_market_ticket") is True)
    if ((scope.get("window_title"), scope.get("page_url"))
            != (SCALPING_LAYOUT, SCALPING_PAGE) or scope.get("tradovate_demo_only")
            or scope.get("chart_name") != "Chart #4" or scope.get("expected_execution_contract") != contract
            or not (paper or tradovate)
            or not scope.get("account") or instrument is None):
        return "refused_wrong_paper_scope"
    chart_name, timeframe = ("Chart #1", "1 minute") if signal_chart else ("Chart #4", "1 second")
    micro_signal = signal_chart and instrument[1] == "MNQ"
    needs_dated = dated_signal or (micro_signal and dated_micro_signal)
    symbol = f"{instrument[1]}1!" if signal_chart and not needs_dated else contract
    ticker = f"CME_MINI:{symbol}"
    target = f"Chart for {ticker}, {timeframe}"
    accepted = {target}
    if micro_signal and not needs_dated:
        accepted.add(f"Chart for CME_MINI:{contract}, {timeframe}")
    reader = WindowsAccountReader(cfg)
    try:
        def pinned_flat():
            view = reader.read(include_entry=False)
            return (view.page_ok and view.foreground
                    and (view.broker, view.account) == (scope["broker"], scope["account"])
                    and view.position == "flat" and view.working_orders == 0
                    and reader.window is not None and reader.document is not None
                    and reader.auto.GetForegroundWindow() == reader.window.NativeWindowHandle)

        def search_field():
            if reader.window is None or reader.document is None:
                return None
            focus = reader.auto.GetFocusedControl()
            return (focus if focus is not None and focus.Name == _SEARCH
                    and focus.ControlTypeName == "EditControl" and _inside(focus, reader.document)
                    and reader.auto.GetForegroundWindow() == reader.window.NativeWindowHandle else None)

        if not pinned_flat():
            return "waiting_for_paper_positions"
        chart = _chart(reader, chart_name)
        if chart is None:
            return "lh_chart_unverified" if signal_chart else "execution_chart_unverified"
        image = _single(_images(reader, chart))
        if image is None or not re.fullmatch(f"{_CHART_INSTRUMENT}, {timeframe}", image[1]):
            return "expected_nq_or_mnq_one_minute_chart" if signal_chart else "expected_nq_or_mnq_one_second_chart"
        if image[1] in accepted:
            return "verified"
        remaining_charts = sorted(name for node, name in _images(reader, reader.document)
                                  if not _inside(node, chart))
        control = _single([node for node, _ in _target_tree(chart, {"ButtonControl"}, limit=350, max_depth=10)
                           if node.Name == "Change symbol" and node.IsEnabled and reader._visible(node)])
        if control is None or not pinned_flat() or _invoke(control) is False:
            return "symbol_picker_unverified"
        deadline = time.monotonic() + 1.4
        while not (field := search_field()) and time.monotonic() < deadline:
            time.sleep(.05)
        if field is None:
            return "symbol_picker_focus_unverified"
        field_id = _identity(field)
        if not field_id:
            return "symbol_picker_focus_unverified"
        reader.auto.SendKeys("{Ctrl}a", waitTime=0)
        field = search_field()
        if field is None or _identity(field) != field_id:
            return "symbol_picker_focus_changed"
        reader.auto.SendKeys(ticker, interval=.015, waitTime=0)
        deadline = time.monotonic() + .65
        while (field := search_field()) is not None:
            value = field.GetValuePattern()
            if value is not None and value.Value == ticker:
                break
            if time.monotonic() >= deadline:
                field = None
                break
            time.sleep(.035)
        valid = field is not None and pinned_flat()
        current = search_field()
        current_value = current.GetValuePattern() if current is not None else None
        if (not valid or current_value is None or current_value.Value != ticker
                or _identity(current) != field_id):
            if current is not None and _identity(current) == field_id:
                reader.auto.SendKeys("{Esc}", waitTime=0)
            return "exact_symbol_input_unverified"
        reader.auto.SendKeys("{Enter}", waitTime=0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            time.sleep(.15)
            if not pinned_flat():
                return "paper_scope_changed_during_selection"
            chart = _chart(reader, chart_name)
            if chart is not None and [name for _, name in _images(reader, chart)] == [target]:
                others = sorted(name for node, name in _images(reader, reader.document) if not _inside(node, chart))
                if others != remaining_charts:
                    return "other_charts_changed_symbol_sync_enabled"
                # Symbol selection can leave the price series selected above
                # the optical overlay. Escape just deselects it in this flat chart.
                focus = reader.auto.GetFocusedControl()
                if (focus is not None and (_identity(focus) == _identity(reader.document)
                                           or _inside(focus, reader.document))
                        and search_field() is None
                        and reader.auto.GetForegroundWindow() == reader.window.NativeWindowHandle):
                    reader.auto.SendKeys("{Esc}", waitTime=0)
                return "verified"
        return ("lh_symbol_not_verified_after_selection" if signal_chart
                else "execution_contract_not_verified_after_selection")
    except (AttributeError, RuntimeError, OSError, ValueError) as error:
        return f"chart_setup_unverified_{type(error).__name__}"
    except Exception as error:
        if type(error).__name__ == "COMError":
            return "chart_setup_unverified_COMError"
        raise
    finally:
        reader.close()
