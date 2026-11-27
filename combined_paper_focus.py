"""Restore the Q24L signal surface after an acknowledged combined Paper entry."""

from itertools import chain
import time

from analysis.q24l_kquant.q24l_forward_source import (
    SourceError, find_scalping_log_scroll, read_uia_frame, scalping_binding_source, scalping_second_charts,
)
from combined_paper import SCALPING_LAYOUT, SCALPING_PAGE
from q24l_paper_snapshot import SnapshotUnverified


_TOOLBAR_IDS = {"header-toolbar-symbol-search", "header-toolbar-layouts", "header-toolbar-properties"}
_EDITOR_ROLES = {"EditControl", "SpinnerControl", "ComboBoxControl", "MenuControl", "MenuItemControl", "WindowControl"}
_EDITOR_NAMES = {"order ticket", "trading panel", "pine editor", "alert editor"}
_INTERVALS = {"1 minute", "1 second"}
_CONTAINERS = {"DocumentControl", "GroupControl", "PaneControl", "ToolBarControl", "CustomControl"}

try:
    from _ctypes import COMError
except ImportError:
    class COMError(Exception):
        pass


def _parent_chain(node, limit):
    for _ in range(limit):
        node = node.GetParentControl()
        if node is None:
            return
        yield node


def _identity(node):
    return tuple(node.GetRuntimeId() or ())


def _target_tree(root, roles, *, limit=1800, max_depth=29):
    """Walk UIA containers only. Canvas controls, labels and widgets are leaves."""
    end = time.monotonic() + 2.5
    stack = [(root, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > limit or time.monotonic() > end:
            raise RuntimeError("Focus discovery exceeded its UIA budget")
        try:
            role = node.ControlTypeName
            if role in roles:
                yield node, role
            if role not in _CONTAINERS or depth >= max_depth:
                continue
            if role in ("GroupControl", "PaneControl"):
                name = node.Name
                if name in ("Account manager", "Trading panel"):
                    continue
            children = node.GetChildren()
        except COMError:
            continue
        stack.extend((child, depth + 1) for child in reversed(children))


def _visible_layout(reader):
    try:
        minute_chart = scalping_binding_source(reader.binding).chart
    except SourceError:
        return None
    settings = []
    chart_rows = []
    for node, role in _target_tree(reader.document, {"ButtonControl", "ImageControl"}):
        try:
            if role == "ButtonControl":
                if node.AutomationId == "header-toolbar-properties" and reader._visible(node):
                    settings.append(node)
            elif (name := node.Name).startswith("Chart for ") and reader._visible(node):
                chart_rows.append((name, node.BoundingRectangle))
        except COMError:
            continue
    if len(settings) != 1:
        return None
    toolbar = next((node for node in _parent_chain(settings[0], 5) if node.ControlTypeName == "ToolBarControl"), None)
    if toolbar is None or not reader._visible(toolbar):
        return None
    controls = list(_target_tree(toolbar, {"ButtonControl", "RadioButtonControl"}, limit=240, max_depth=10))
    if not _TOOLBAR_IDS <= {node.AutomationId for node, role in controls if role == "ButtonControl"}:
        return None
    intervals = [node for node, role in controls if role == "RadioButtonControl"
                 and node.Name in _INTERVALS and reader._visible(node)]
    if len(intervals) != 2 or {node.Name for node in intervals} != _INTERVALS:
        return None
    second_charts = scalping_second_charts(reader.binding)
    if (sum(name == minute_chart for name, _ in chart_rows) != 1
            or sum(name in second_charts for name, _ in chart_rows) != 1):
        return None
    chart_rows.sort(key=lambda chart: chart[1].left)
    minute_index = next(i for i, chart in enumerate(chart_rows) if chart[0] == minute_chart)
    if minute_index + 1 == len(chart_rows) or chart_rows[minute_index + 1][0] not in second_charts:
        return None
    minute, second = chart_rows[minute_index][1], chart_rows[minute_index + 1][1]
    if minute.right > second.left or abs(minute.top - second.top) > 30:
        return None
    return intervals


def _selected_interval(intervals):
    selected = []
    for node in intervals:
        pattern = node.GetSelectionItemPattern()
        if pattern is None:
            return None
        if pattern.IsSelected:
            selected.append(node.Name)
    return selected[0] if len(selected) == 1 else None


def _focus_area(reader):
    focus = reader.auto.GetFocusedControl()
    root = reader.document
    if (focus is None or root.ControlTypeName != "DocumentControl" or root.AutomationId != "RootWebArea"
            or not (document := _identity(root))):
        return None
    if _identity(focus) == document:
        return "document"
    manager = getattr(reader, "manager", None)
    account = _identity(manager) if manager is not None and manager.Name == "Account manager" else ()
    inside_account = False
    for node in chain((focus,), _parent_chain(focus, 24)):
        if node.ControlTypeName in _EDITOR_ROLES or node.Name.strip().casefold() in _EDITOR_NAMES:
            return None
        identity = _identity(node)
        if identity == document:
            return "account" if inside_account else "document_child"
        inside_account |= bool(account and identity == account)
    return None


def _safe_focus(reader):
    return _focus_area(reader) is not None


def close_ib3c_owned_dock(reader, snapshot, *, cancelled):
    """Close the regular order ticket left by a positively owned IB3C edit."""
    from q24l_paper_ticket import PaperLimitTicket

    try:
        if (cancelled() or not snapshot._account_view().foreground
                or not _focus_area(reader) or reader.auto.GetForegroundWindow() != reader.window.NativeWindowHandle):
            return "scope_unverified"
        ticket = PaperLimitTicket(reader, snapshot.account, snapshot.contract)
        owned = ticket._owned_ticket()
        if owned is None:
            return "already_closed" if ticket._dock_is_closed() else "owned_ticket_unverified"
        if cancelled() or not _focus_area(reader):
            return "scope_unverified"
        return ticket._close_owned_ticket(owned[1]) or "closed_verified"
    except (SnapshotUnverified, COMError, AttributeError, RuntimeError, OSError, ValueError):
        return "native_unverified"


def restore_q24l_focus(reader, snapshot, *, cancelled=lambda: False, pause=time.sleep, now=time.time,
                       source_check=None):
    """Restore the minute pane from a verified chart or account grid."""
    binding = reader.binding
    paper = binding.get("paper_only") is True
    tradovate = (binding.get("account_detection") == "active" and binding.get("broker") == "Tradovate"
                 and bool(binding.get("account")))
    if ((binding.get("window_title"), binding.get("page_url")) != (SCALPING_LAYOUT, SCALPING_PAGE)
            or binding.get("tradovate_demo_only") or not (paper or tradovate)):
        return "scope_refused"

    def scoped():
        if cancelled():
            return False
        return bool(snapshot._account_view().foreground and reader.document is not None
                    and reader.auto.GetForegroundWindow() == reader.window.NativeWindowHandle)

    def source_ready():
        try:
            read_uia_frame(reader, now=now(), scalping_layout=True)
        except SourceError:
            return False
        return True

    try:
        if not scoped():
            return "scope_refused"
        intervals = _visible_layout(reader)
        if intervals is None:
            return "layout_unverified"
        if _selected_interval(intervals) == "1 second":
            if not scoped() or _selected_interval(intervals) != "1 second":
                return "focus_refused"
            area = _focus_area(reader)
            if area in ("account", "document_child"):
                # Protection verification can leave keyboard focus on the Paper
                # account grid. Shift+Tab must be received by the chart document.
                if not reader.document.SetFocus():
                    return "document_focus_unverified"
                for _ in range(3):
                    pause(.05)
                    if cancelled():
                        return "scope_refused"
                    if _focus_area(reader) == "document":
                        break
                else:
                    return "document_focus_unverified"
            elif area != "document":
                return "focus_refused"
            if not scoped() or _selected_interval(intervals) != "1 second" or _focus_area(reader) != "document":
                return "document_focus_unverified"
            if cancelled() or reader.auto.GetForegroundWindow() != reader.window.NativeWindowHandle:
                return "scope_refused"
            # TradingView's documented multi-chart keyboard shortcut for the preceding pane.
            reader.auto.SendKeys("{Shift}{Tab}", waitTime=0)
            for _ in range(3):
                pause(.15)
                if cancelled():
                    return "scope_refused"
                if _selected_interval(intervals) == "1 minute":
                    break
            else:
                return "minute_unverified"
        if _selected_interval(intervals) != "1 minute" or not scoped():
            return "minute_unverified"
        if source_check is not None:
            try:
                source_check()
            except SourceError:
                return "source_unverified"
            return "source_ready" if scoped() else "source_unverified"
        try:
            scroll = find_scalping_log_scroll(reader, now=now())
        except SourceError:
            return "source_unverified"
        if scroll is None:
            return "source_ready" if source_ready() and scoped() else "source_unverified"
        if not scoped() or _selected_interval(intervals) != "1 minute" or not _safe_focus(reader):
            return "source_unverified"
        invoke = scroll.GetInvokePattern()
        if invoke is None or cancelled() or reader.auto.GetForegroundWindow() != reader.window.NativeWindowHandle:
            return "source_unverified"
        invoke.Invoke(waitTime=0)
        pause(.2)
        return "source_ready" if scoped() and source_ready() else "source_unverified"
    except (SnapshotUnverified, COMError, AttributeError, RuntimeError, OSError):
        return "native_unverified"
