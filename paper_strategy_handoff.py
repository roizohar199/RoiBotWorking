"""Inspect durable ownership before two Paper strategies share an account."""

import hashlib
import json
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent
LEGACY_POSITION_STATE_PATH = ROOT / "nq_bot_position_state.json"
Q24L_JOURNAL_DIR = ROOT / "nq_bot_logs"
PAPER_BROKER = "Paper Trading"
PAPER_ACCOUNT_KEY_FIELD = "paper_account_key"
_ACCOUNT_KEY = re.compile(r"[0-9a-f]{64}")
_Q24L_STATE_PREFIX = "q24l-paper-state_"
_GENERIC_PHASES = {"flat", "pending", "working", "open"}


class PaperStrategyHandoffBlocked(RuntimeError):
    """Local ownership evidence is missing, invalid, or still active."""


def _identity(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def paper_account_key(account, *, broker_name=PAPER_BROKER):
    """Return a stable key shared across the exact account's routes."""
    if not _identity(account) or broker_name not in (PAPER_BROKER, "Tradovate"):
        raise PaperStrategyHandoffBlocked("EXACT_PAPER_ACCOUNT_REQUIRED_FOR_HANDOFF")
    return hashlib.sha256(f"{broker_name}|{account}".encode("utf-8")).hexdigest()


def _unique_json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate ownership fields")
    return result


def _read_state(path, *, allow_absent=False):
    try:
        contents = path.read_text(encoding="utf-8")
        state = json.loads(contents, object_pairs_hook=_unique_json_object)
    except FileNotFoundError as error:
        if allow_absent:
            return None
        raise PaperStrategyHandoffBlocked(f"PAPER_OWNERSHIP_RECORD_UNREADABLE: {path.name}") from error
    except (OSError, ValueError, RecursionError) as error:
        raise PaperStrategyHandoffBlocked(f"PAPER_OWNERSHIP_RECORD_UNREADABLE: {path.name}") from error
    if not isinstance(state, dict):
        raise PaperStrategyHandoffBlocked(f"PAPER_OWNERSHIP_RECORD_INVALID: {path.name}")
    return state


def assert_no_legacy_paper_reservation(position_state_path, account, *, broker_name=PAPER_BROKER):
    """Block a new Q24L entry while the shared runner owns the same account."""
    paper_account_key(account, broker_name=broker_name)
    path = Path(position_state_path)
    state = _read_state(path, allow_absent=True)
    if state is None:
        return
    phase = state.get("phase")
    if not isinstance(phase, str) or phase not in _GENERIC_PHASES:
        raise PaperStrategyHandoffBlocked(f"LEGACY_PAPER_RESERVATION_STATE_INVALID: {path.name}")
    if phase == "flat":
        return
    broker, owner = state.get("broker"), state.get("account")
    if (not _identity(broker) or not _identity(owner)
            or (broker.casefold() == broker_name.casefold() and broker != broker_name)):
        raise PaperStrategyHandoffBlocked(f"LEGACY_PAPER_RESERVATION_SCOPE_UNKNOWN: {path.name}")
    if broker == broker_name and owner == account:
        raise PaperStrategyHandoffBlocked(f"LEGACY_PAPER_RESERVATION_UNRESOLVED: {phase}")


def assert_no_q24l_paper_reservation(journal_directory, account, *, recovering_path=None, broker_name=PAPER_BROKER):
    """Block orders while Q24L owns this account, except exact recovery."""
    account_key = paper_account_key(account, broker_name=broker_name)
    prefix = _Q24L_STATE_PREFIX if broker_name == PAPER_BROKER else "q24l-tradovate-state_"
    directory = Path(journal_directory)
    try:
        paths = sorted(path for path in directory.iterdir()
                       if path.name.startswith(prefix) and path.suffix == ".json")
    except FileNotFoundError:
        return
    except OSError as error:
        raise PaperStrategyHandoffBlocked("Q24L_PAPER_RESERVATION_DIRECTORY_UNREADABLE") from error
    for path in paths:
        state = _read_state(path)
        status = state.get("status")
        if status == "terminal":
            continue
        if status != "pending":
            raise PaperStrategyHandoffBlocked(f"Q24L_PAPER_RESERVATION_STATE_INVALID: {path.name}")
        owner = state.get(PAPER_ACCOUNT_KEY_FIELD)
        if not isinstance(owner, str) or not _ACCOUNT_KEY.fullmatch(owner):
            raise PaperStrategyHandoffBlocked(f"Q24L_PAPER_PENDING_OWNER_UNKNOWN: {path.name}")
        if owner == account_key and path != recovering_path:
            raise PaperStrategyHandoffBlocked(f"Q24L_PAPER_RESERVATION_UNRESOLVED: {path.name}")
