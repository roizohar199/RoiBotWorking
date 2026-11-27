"""Generate and decode the local, closed-minute Q24L Paper intent source."""

import argparse
import hashlib
import math
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


STRATEGY_TITLE = "Q24L | U30 Paper Research"
SOURCE = "Q24L_U30_PAPER_V1"
TICKER = "CME_MINI:NQ1!"
SCHEMA = 2401
CHART_DESCRIPTION = f"Chart for {TICKER}, 1 minute"
SCALPING_LAYOUT = "ROI 2026 FULL SCALPING"
SCALPING_CHARTS = (CHART_DESCRIPTION, f"Chart for {TICKER}, 1 second")
SCALPING_CONTRACT = re.compile(r"(MNQ|NQ)[HMUZ]20\d{2}")
MNQ_RESEARCH_TITLE = "Q24L | MNQ Research"
PINNED_LOG_CONTROLS = frozenset(("Close", "Disable logging", "Search", "Start date", "Settings"))
UIA_FULL_DESCRIPTION_PROPERTY = 30159
UIA_ARIA_PROPERTIES_PROPERTY = 30102
PIN = "a8c1f7f0ebc5cd041b564ff53195c2f23a4c080593057a0c7e32ac1163eb74ad"
TEMPLATE = Path(__file__).resolve().parents[2] / "pine_templates" / "q24l_forward_transport.pine"
LABELS = tuple("Q24L Paper " + field for field in (
    "Schema", "Epoch", "Heartbeat", "Bar Close", "Side", "Expiry", "Close Ticks",
    "Cap Ticks", "Limit Ticks", "TP Ticks", "SL Ticks", "Cutoff", "Checksum",
))
LOG_TIMESTAMP_PREFIX = re.compile(r"\[\d{4}-\d{2}-\d{2}T[^][\s]+")
NUMBER = re.compile(r"(?:[0-9]+|[0-9]{1,3}(?:[,\u00a0\u202f][0-9]{3})+)(?:\.0+)?\Z")
MAX_HEARTBEAT_AGE = 72.0
MAX_INTENT_AGE = 9.0
MAX_CLOCK_LEAD = 2.5
SOURCE_NODE_LIMIT = 4600
SOURCE_SCAN_SECONDS = 1.5
SCALPING_SCAN_SECONDS = 3.0
SOURCE_CONTAINERS = {"WindowControl", "DocumentControl", "PaneControl", "GroupControl", "CustomControl", "TextControl"}


@dataclass(frozen=True)
class SourceProfile:
    name: str
    ticker: str
    title: str
    schema: int
    prefix: str

    @property
    def packet_pattern(self):
        return re.compile(r"(?<![\w|])" + re.escape(self.prefix) + r"(?:\|[0-9]{1,10}){13}(?![\w|])")

    @property
    def chart(self):
        return f"Chart for {self.ticker}, 1 minute"


NQ_SOURCE = SourceProfile(SOURCE, TICKER, STRATEGY_TITLE, SCHEMA, "Q24LPV1")


def mnq_source(contract):
    if re.fullmatch(r"MNQ[HMUZ]20\d{2}", contract) is None:
        raise ValueError("Expected a dated MNQ research contract")
    return SourceProfile("Q24L_MNQ_PAPER_V1", f"CME_MINI:{contract}", MNQ_RESEARCH_TITLE, 2402, "Q24LMNQV1")


def scalping_source(contract):
    """Select the wire format for the exact configured Paper delivery contract."""
    instrument = SCALPING_CONTRACT.fullmatch(contract) if isinstance(contract, str) else None
    if instrument is None:
        raise ValueError("Expected a dated NQ or MNQ scalping Paper contract")
    if instrument[1] == "NQ":
        return NQ_SOURCE
    research = mnq_source(contract)
    return SourceProfile(research.name, research.ticker, STRATEGY_TITLE, research.schema, f"{research.prefix}_{contract}")


def scalping_second_charts(binding):
    contract = binding.get("q24l_controlling_contract", "")
    instrument = SCALPING_CONTRACT.fullmatch(contract) if isinstance(contract, str) else None
    if instrument is not None:
        return {f"Chart for CME_MINI:{instrument[1]}1!, 1 second", f"Chart for CME_MINI:{contract}, 1 second"}
    return {SCALPING_CHARTS[1]}


class SourceError(ValueError):
    """Source is absent, stale, wrong scope or internally inconsistent."""


class _SourceScanBound(SourceError):
    """The accessibility tree could not be traversed within its budget."""


def scalping_binding_source(binding):
    if "q24l_controlling_contract" not in binding:
        return NQ_SOURCE
    try:
        profile = scalping_source(binding["q24l_controlling_contract"])
    except ValueError as error:
        raise SourceError(str(error)) from error
    if profile != NQ_SOURCE and binding.get("chart_description") != profile.chart:
        raise SourceError("Q24L SCALPING MNQ requires its bound dated one-minute chart")
    return profile


def is_pinned_log_menu(node):
    """Current Chrome may expose Settings as an unnamed popup menu button."""
    properties = node.GetPropertyValue(UIA_ARIA_PROPERTIES_PROPERTY)
    return isinstance(properties, str) and "haspopup=menu" in properties.split(";")


@dataclass(frozen=True)
class EntryIntent:
    closed_at: int
    expires_at: int
    side: str
    close_ticks: int
    cap_distance_ticks: int
    limit_ticks: int
    tp_ticks: int
    sl_ticks: int
    cutoff_at: int
    epoch: int
    emitted_at: int
    source: str = SOURCE
    ticker: str = TICKER

    @property
    def signal_id(self):
        # Reloads and conflicting directions cannot create a second attempt for
        # the same strategy, symbol and completed minute.
        return f"{self.source}|{self.ticker}|{self.closed_at}"


@dataclass(frozen=True)
class SourceFrame:
    epoch: int
    heartbeat: int
    bar_closed_at: int
    intent: EntryIntent | None

    def fresh_intent(self, now):
        if self.intent is None:
            return None
        sent = now - self.intent.emitted_at
        closed = now - self.intent.closed_at
        if -MAX_CLOCK_LEAD <= sent <= MAX_INTENT_AGE and -MAX_CLOCK_LEAD <= closed <= MAX_INTENT_AGE:
            return self.intent
        return None


def checksum(values: Iterable[int]):
    value = 0
    for field in values:
        value = (value * 131 + field) % 2147483647
    return value


def decode_frame(values, *, now, profile=NQ_SOURCE):
    values = tuple(values)
    if len(values) != len(LABELS) or any(type(n) is not int or not 0 <= n < 10**10 for n in values):
        raise SourceError("Q24L source words are incomplete or invalid")
    if values[0] != profile.schema or checksum(values[:-1]) != values[-1]:
        raise SourceError("Q24L source schema or checksum failed")
    _, epoch, heartbeat, bar_close, side, expiry, price, cap, limit_, target, stop, cutoff, _ = values
    if (not math.isfinite(now) or not 0 < epoch <= heartbeat or not bar_close or bar_close % 60
            or not -2 <= heartbeat - bar_close <= MAX_INTENT_AGE
            or not -MAX_CLOCK_LEAD <= now - heartbeat <= MAX_HEARTBEAT_AGE):
        raise SourceError("Q24L source heartbeat is stale or inconsistent")
    intent = None
    if side == 0:
        if any((expiry, price, cap, limit_, target, stop, cutoff)):
            raise SourceError("Q24L idle frame contains an entry")
    else:
        if side not in (1, 2) or expiry != bar_close + 60 or not expiry <= cutoff <= bar_close + 23400:
            raise SourceError("Q24L source direction or next-minute expiry is invalid")
        signed = 1 if side == 1 else -1
        if (price <= 0 or not 0 <= cap <= 40 or limit_ <= 0 or limit_ != price + signed * cap
                or (target, stop) != (410, 80)):
            raise SourceError("Q24L source entry cap or bracket is invalid")
        intent = EntryIntent(bar_close, expiry, "LONG" if side == 1 else "SHORT",
                             price, cap, limit_, target, stop, cutoff, epoch, heartbeat,
                             source=profile.name, ticker=profile.ticker)
    return SourceFrame(epoch, heartbeat, bar_close, intent)


def decode_data_window(rows: Mapping[str, str], *, now):
    values = []
    for label in LABELS:
        raw = rows.get(label, "").strip()
        if not NUMBER.fullmatch(raw):
            raise SourceError(f"Missing or non-integer Q24L Data Window field {label}")
        values.append(int(raw.split(".")[0].translate(str.maketrans("", "", ",\u00a0\u202f"))))
    return decode_frame(values, now=now)


def decode_pine_log(text: str, *, now, profile=NQ_SOURCE):
    """Decode a single atomically rendered Pine log. A wider UI may contain several."""
    matches = profile.packet_pattern.findall(text)
    if len(matches) != 1:
        raise SourceError("Expected exactly one complete Q24L local Pine log")
    return decode_frame(map(int, matches[0].split("|")[1:]), now=now, profile=profile)


def _atomic_log_message(name, profile=NQ_SOURCE):
    # TradingView presents an atomic line either as the message itself or with
    # its timestamp prefix. A container aggregating logs must still be walked.
    prefix, separator, message = name.partition("]: ")
    if separator and not LOG_TIMESTAMP_PREFIX.fullmatch(prefix):
        return None
    if not separator:
        message = name
    return message if profile.packet_pattern.fullmatch(message) else None


def _expired_atomic_log_text(name, now, profile=NQ_SOURCE):
    message = _atomic_log_message(name, profile)
    if message is None:
        return False
    words = tuple(map(int, message.split("|")[1:]))
    return (words[0] == profile.schema and now - words[2] > MAX_HEARTBEAT_AGE
            and checksum(words[:-1]) == words[-1])


def _timestamped_pine_frame(name, now, profile=NQ_SOURCE):
    prefix, separator, message = name.partition("]: ")
    if not separator or not LOG_TIMESTAMP_PREFIX.fullmatch(prefix) or not profile.packet_pattern.fullmatch(message):
        raise SourceError("Expected one timestamped Q24L Pine log row")
    frame = decode_pine_log(message, now=now, profile=profile)
    try:
        event_time = datetime.fromisoformat(prefix[1:])
    except ValueError as error:
        raise SourceError("Invalid Q24L Pine log event timestamp") from error
    if event_time.utcoffset() is None or abs(event_time.timestamp() - frame.heartbeat) > MAX_CLOCK_LEAD:
        raise SourceError("Q24L Pine log event time does not match its heartbeat")
    return frame


def read_uia_frame(reader, *, now, scalping_layout=False, profile=None):
    """Read visible TradingView source fields from a bound WindowsAccountReader.

    This function only reads accessibility. The caller verifies current
    Paper account, routes, and page identity independently before acting.
    """
    return _read_uia_source(reader, now=now, scalping_layout=scalping_layout, profile=profile)


def find_scalping_log_scroll(reader, *, now):
    """Return the unique visible tail button inside the verified Q24L Logs pane."""
    return _read_uia_source(reader, now=now, scalping_layout=True, locate_scroll=True)


def _read_uia_source(reader, *, now, scalping_layout, locate_scroll=False, profile=None):
    if reader.window is None:
        raise SourceError("Q24L source chart accessibility is unbound")
    binding = getattr(reader, "binding", {})
    if scalping_layout:
        if binding.get("window_title") != SCALPING_LAYOUT:
            raise SourceError("Q24L multi-chart source requires the bound ROI 2026 FULL SCALPING layout")
        expected = scalping_binding_source(binding)
        if profile is not None and profile != expected:
            raise SourceError("Q24L SCALPING source profile does not match the bound contract")
        profile = expected
    elif profile is None:
        profile = NQ_SOURCE
    mnq_research = not scalping_layout and profile != NQ_SOURCE
    if mnq_research and (profile.title != MNQ_RESEARCH_TITLE or binding.get("chart_description") != profile.chart):
        raise SourceError("Q24L MNQ source requires its bound dated research chart")
    pinned_logs = scalping_layout or mnq_research
    logs_label = "Q24L SCALPING" if scalping_layout else "Q24L MNQ"

    try:
        from _ctypes import COMError
    except ImportError:
        class COMError(Exception):
            pass

    native_errors = (COMError, OSError, RuntimeError, AttributeError)

    def available(read, default):
        try:
            return read()
        except native_errors:
            # Chrome can discard an accessibility object between two calls.
            # Missing objects contribute no source evidence.
            return default

    def details(root, limit, depth, *, source_tree=False):
        deadline = time.monotonic() + (SCALPING_SCAN_SECONDS if pinned_logs else SOURCE_SCAN_SECONDS)
        stack, visited = [(root, ())], 0
        while stack:
            node, path = stack.pop()
            visited += 1
            if visited > limit or time.monotonic() > deadline:
                raise _SourceScanBound("Q24L accessibility source scan reached its bound")
            name = " ".join((available(lambda: node.Name, "") or "").split())
            if source_tree and name == "Account manager":
                # Native account verification is performed by the listener.
                # Its changing positions and order-history grids hold no source fields.
                continue
            kind = available(lambda: node.ControlTypeName, "")
            if (source_tree and kind == "TextControl" and profile.prefix in name
                    and _expired_atomic_log_text(name, now, profile)
                    and available(lambda: node.IsOffscreen, False)):
                continue
            yield node, name, kind, path
            if (pinned_logs and source_tree and kind == "TextControl" and name
                    and (profile.prefix not in name or _atomic_log_message(name, profile) is not None)):
                # In the scoped Chrome tree, static labels and atomic log
                # text are terminal evidence. Keep walking compound log text.
                continue
            if pinned_logs and source_tree and kind not in SOURCE_CONTAINERS:
                continue
            if len(path) < depth:
                children = available(lambda: node.GetChildren(), ())
                stack.extend((child, (*path, index)) for index, child in reversed(tuple(enumerate(children or ()))))
        if time.monotonic() > deadline:
            raise _SourceScanBound("Q24L accessibility source scan reached its bound")

    def collect_pinned_logs(nodes, charts):
        chart_names = [name for name, _ in charts]
        if mnq_research and chart_names != [profile.chart]:
            raise SourceError("Q24L MNQ requires one visible chart of the exact dated contract at one minute")
        if scalping_layout and (chart_names.count(profile.chart) != 1
                                or sum(name in scalping_second_charts(binding) for name in chart_names) != 1):
            symbol = profile.ticker.removeprefix("CME_MINI:")
            instrument = "NQ" if profile == NQ_SOURCE else "MNQ"
            raise SourceError(f"Q24L SCALPING requires one visible {symbol} chart at 1m and one bound {instrument} chart at 1s")

        # A pinned Pine Logs pane uses the script title as its heading. The
        # same title in a chart legend is not evidence of the log component.
        chart_paths = [path for _, path in charts]
        entries = {path: (node, kind) for node, _, kind, path in nodes}
        children = {}
        for entry in nodes:
            path = entry[3]
            if path:
                children.setdefault(path[:-1], []).append(entry)

        transparent = {}

        def is_wrapper(path):
            if path not in transparent:
                node, kind = entries.get(path, (None, None))
                # Chrome's raw UIA tree puts the pinned header in structural
                # groups. The native control view treats these as transparent.
                transparent[path] = kind == "GroupControl" and available(lambda: node.IsControlElement, True) is False
            return transparent[path]

        def control_children(parent):
            stack = list(children.get(parent, ()))
            while stack:
                entry = stack.pop()
                if is_wrapper(entry[3]):
                    stack.extend(children.get(entry[3], ()))
                else:
                    yield entry

        def control_label(node, name, role):
            if name:
                return name
            if role == "ButtonControl" and available(lambda: is_pinned_log_menu(node), False):
                return "Settings"
            for read in (lambda: node.GetPropertyValue(UIA_FULL_DESCRIPTION_PROPERTY), lambda: node.HelpText,
                         lambda: node.GetLegacyIAccessiblePattern().Description):
                value = available(read, "")
                if isinstance(value, str) and (label := " ".join(value.split())):
                    return label
            return ""

        def unnamed_chrome_close(title_path, controls):
            # Chrome can omit the Close tooltip as well. In that case require
            # its exact placement beside the caption in the raw wrapper, with
            # all four toolbar controls in a separate branch below it.
            close_path, *toolbar_paths = (item[3] for item in controls)
            caption = title_path[:-1]
            wrapper = caption[:-1]
            toolbar = toolbar_paths[-1][:-1]
            if (close_path[:-1] != wrapper or close_path[-1] != caption[-1] + 1
                    or not is_wrapper(wrapper) or not is_wrapper(toolbar)
                    or len(toolbar) <= len(wrapper) or toolbar[:len(wrapper)] != wrapper
                    or toolbar[len(wrapper)] != close_path[-1] + 1
                    or any(path[:len(toolbar)] != toolbar for path in toolbar_paths)):
                return False
            visible = {path for node, _, role, path in control_children(toolbar)
                       if role in ("GroupControl", "ButtonControl")
                       and available(lambda: reader._visible(node), False)}
            menu = entries[toolbar_paths[-1]][0]
            return visible == set(toolbar_paths) and available(lambda: is_pinned_log_menu(menu), False)

        def chrome_header(title, title_path, controls):
            # Chrome may leave icon groups unnamed until hovered. Require
            # the complete native toolbar below the title and Close.
            if len(controls) != 5:
                return False
            expected = ("Close", "Disable logging", "Search", "Start date", "Settings")
            if [role for _, role, _, _ in controls] != ["GroupControl"] * 4 + ["ButtonControl"]:
                return False
            if controls[-1][2] != "Settings":
                return False
            if not all(label in ("", expected[index]) for index, (_, _, label, _) in enumerate(controls)):
                return False
            close, *toolbar = [bounds for bounds, _, _, _ in controls]
            first, *_, menu = toolbar
            geometry_matches = (
                title.right <= close.left and close.top < title.bottom and close.bottom > title.top
                and first.top >= title.bottom and first.left >= title.left - (first.right - first.left)
                and menu.left < close.right and menu.right > close.left
                and all(left.right <= right.left and left.top < right.bottom and left.bottom > right.top
                        for left, right in zip(toolbar, toolbar[1:]))
            )
            return geometry_matches and (
                controls[0][2] == "Close" or unnamed_chrome_close(title_path, controls))

        trusted = []
        for node, name, kind, path in nodes:
            if name != profile.title or kind not in ("TextControl", "ButtonControl", "ComboBoxControl"):
                continue
            parent = path[:-1]
            while parent and is_wrapper(parent):
                parent = parent[:-1]
            if not parent or entries.get(parent, (None, None))[1] not in ("GroupControl", "PaneControl"):
                continue
            if any(chart[:len(parent)] == parent or parent[:len(chart)] == chart for chart in chart_paths):
                continue
            if not available(lambda: node.IsControlElement and reader._visible(node), False):
                continue
            controls, row = [], []
            title_bounds = available(lambda: node.BoundingRectangle, None)
            siblings = sorted(control_children(parent), key=lambda sibling: sibling[3])
            for sibling, label, role, sibling_path in siblings:
                if sibling_path == path or role not in ("GroupControl", "ButtonControl"):
                    continue
                if not available(lambda: reader._visible(sibling), False):
                    continue
                control = control_label(sibling, label, role)
                if control in PINNED_LOG_CONTROLS and (control != "Settings" or role == "ButtonControl"):
                    controls.append((control, sibling_path))
                bounds = available(lambda: sibling.BoundingRectangle, None)
                if title_bounds is not None and bounds is not None and len(row) < 5:
                    row.append((bounds, role, control, sibling_path))
            if len(controls) == len(PINNED_LOG_CONTROLS) and {label for label, _ in controls} == PINNED_LOG_CONTROLS:
                trusted.append((parent, {path, *(control_path for _, control_path in controls)}))
            elif is_wrapper(path[:-1]) and chrome_header(title_bounds, path, row):
                trusted.append((parent, {path, *(control_path for _, _, _, control_path in row)}))
        if len(trusted) != 1:
            raise SourceError(f"{logs_label} requires the exact Q24L script selected in visible pinned Pine Logs")
        (region, header_paths), = trusted
        if locate_scroll:
            buttons = [node for node, name, kind, path in control_children(region)
                       if kind == "ButtonControl" and name == "Scroll down"
                       and available(lambda: node.IsEnabled and reader._visible(node), False)]
            if len(buttons) > 1:
                raise SourceError("Q24L Pine Logs tail control is ambiguous")
            return tuple(buttons)
        if any(name == "Waiting on logs" and path[:len(region)] == region
               and available(lambda: reader._visible(node), False) for node, name, _, path in nodes):
            raise SourceError(f"{logs_label} is waiting for a realtime Pine Logs heartbeat")

        candidates = set()
        for node, name, kind, path in nodes:
            if kind != "TextControl" or profile.prefix not in name or path[:len(region)] != region:
                continue
            if (any(path[:len(header)] == header for header in header_paths)
                    or any(entries[path[:length]][1] in ("EditControl", "DocumentControl", "MenuControl",
                                                         "MenuItemControl", "ComboBoxControl")
                           for length in range(len(region) + 1, len(path)))):
                continue
            try:
                frame = _timestamped_pine_frame(name, now, profile)
            except SourceError:
                continue
            if available(lambda: reader._visible(node), False):
                candidates.add(frame)
        if not candidates:
            raise SourceError(f"{logs_label} has no verified timestamped Pine Logs heartbeat")
        return candidates

    def collect(root):
        nodes = list(details(root, SOURCE_NODE_LIMIT, 32, source_tree=True))
        charts = [(name, path) for node, name, _, path in nodes if name.startswith("Chart for ")
                  and available(lambda: reader._visible(node), False)]
        if pinned_logs:
            # The shared Data Window follows the selected pane. It does not
            # independently identify the Q24L script in a multi-chart layout.
            return collect_pinned_logs(nodes, charts)
        if {name for name, _ in charts} != {CHART_DESCRIPTION}:
            raise SourceError("Q24L source chart does not match NQ1! at one minute")
        candidates = set()
        for node, name, kind, _ in nodes:
            if kind != "TextControl" or "Q24LPV1" not in name:
                continue
            decoded = set()
            for packet in profile.packet_pattern.findall(name):
                try:
                    decoded.add(decode_pine_log(packet, now=now))
                except SourceError:
                    continue
            if decoded and available(lambda: reader._visible(node), False):
                candidates.update(decoded)
        data_window_selected = any(
            kind == "TabItemControl" and name == "Data window" and available(
                lambda: reader._visible(node) and node.GetSelectionItemPattern().IsSelected, False)
            for node, name, kind, _ in nodes
        )
        if not data_window_selected:
            return candidates
        found = {label: set() for label in LABELS}
        for node, name, kind, _ in nodes:
            if kind != "TextControl" or name not in found or not available(lambda: reader._has_layout(node), False):
                continue
            siblings = available(lambda: node.GetParentControl().GetChildren(), ()) or ()
            for index, sibling in enumerate(siblings[:-1]):
                if available(lambda: " ".join(sibling.Name.split()), "") != name:
                    continue
                next_sibling = siblings[index + 1]
                # The value lives next to its own label, possibly in a text wrapper.
                try:
                    pair = list(details(next_sibling, 12, 4))
                except SourceError:
                    continue
                for candidate, value, _, _ in pair:
                    if NUMBER.fullmatch(value) and available(lambda: reader._has_layout(candidate), False):
                        found[name].add(value)
        if all(len(values) == 1 for values in found.values()):
            try:
                candidates.add(decode_data_window(
                    {name: next(iter(values)) for name, values in found.items()}, now=now))
            except SourceError:
                pass
        return candidates

    roots = [reader.window]
    if reader.document is not None and reader.document is not reader.window:
        roots.insert(0, reader.document)
    frames = set()
    error = None
    bound_error = None
    for root in roots:
        try:
            frames = collect(root)
            if locate_scroll:
                return frames[0] if frames else None
        except _SourceScanBound as failure:
            bound_error = failure
        except SourceError as failure:
            error = failure
        if frames:
            break
    if not frames:
        if bound_error is not None:
            raise bound_error
        if pinned_logs and error is not None:
            raise error
        raise SourceError("Q24L source Data Window fields or Pine Logs heartbeat unavailable") from error
    latest_bar = max(frame.bar_closed_at for frame in frames)
    latest = {frame for frame in frames if frame.bar_closed_at == latest_bar}
    if len(latest) != 1:
        raise SourceError("Conflicting current Pine Logs frames")
    return latest.pop()


def generate(original, target):
    payload = original.read_bytes()
    if hashlib.sha256(payload).hexdigest() != PIN:
        raise SourceError("Original Pine source does not match the supplied Q24L file")
    source = payload.decode("utf-8-sig").replace("\r\n", "\n")
    changes = (
        ('strategy("Q24L + KQuant | U30 Chart + Webhook v1",', f'strategy("{STRATEGY_TITLE}",'),
        ('string gMode = "U30"', 'string gMode = "Q24L only"'),
        ('string botSecret = input.string("", "Webhook Secret")',
         'const string botSecret = ""  // Network alerts disabled in the local Paper source.'),
    )
    for old, new in changes:
        if source.count(old) != 1:
            raise SourceError("Unexpected original Pine structure")
        source = source.replace(old, new)
    # Remove the generic emulator-fill alert template. Native Pine calls
    # remain emulator-only and the supplied signal webhook is unreachable.
    source = re.sub(r"(?m)^//@strategy_alert_message [^\n]+\n", "", source, count=1)
    script = source.rstrip() + "\n\n" + TEMPLATE.read_text(encoding="utf-8").strip() + "\n"
    target.write_text(script, encoding="utf-8", newline="\n")
    return hashlib.sha256(script.encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("--out", type=Path, default=Path(__file__).with_name("q24l_forward_source.pine"))
    args = parser.parse_args()
    print(generate(args.original, args.out), args.out)


if __name__ == "__main__":
    main()
