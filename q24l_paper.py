"""TradingView Paper execution for the frozen Q24L limit intent."""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from paper_strategy_handoff import (
    LEGACY_POSITION_STATE_PATH, PAPER_ACCOUNT_KEY_FIELD, PAPER_BROKER,
    assert_no_legacy_paper_reservation, assert_no_q24l_paper_reservation, paper_account_key,
)
from position_guard import BotInstanceLock, WindowsAccountReader
from q24l_paper_cutoff import CUTOFF_ACTION_SECONDS, CLOSE_UNCERTAIN, PaperCutoffAttempt, PaperPositionCutoff
from q24l_paper_snapshot import POINT_VALUE_USD, TICK, PaperForegroundRequired, PaperOrder, point_value_usd


ROOT = Path(__file__).resolve().parent
LOGS = ROOT / "nq_bot_logs"
PROTECTION = (410, 80)
MAX_ENTRY_AGE = 9.0  # Aligned with the versioned Pine transport's realtime window.
RECONCILE_SECONDS = 15.0
POLL_SECONDS = 0.20
BACKGROUND_RETRY_SECONDS = 1.0
TERMINAL_NO_FILL = {"cancelled", "canceled", "rejected", "expired"}
MECHANICAL_SOURCE = "Q24L_MECHANICAL_PAPER_V1"
GENUINE_SOURCE = "Q24L_U30_PAPER_V1"
SOURCE_TICKER = "CME_MINI:NQ1!"
MNQ_RESEARCH_SOURCE = "Q24L_MNQ_PAPER_V1"
CONTINUOUS_TERMINAL = {"NO_FILL_TERMINAL", "FILLED_CLOSED", "NO_DISPATCH_TERMINAL"}


class Q24LPaperError(RuntimeError):
    """The next native action could not be verified."""


@dataclass(frozen=True)
class LimitIntent:
    signal_id: str
    closed_at: int
    expires_at: int
    side: str
    close_ticks: int
    cap_distance_ticks: int
    limit_ticks: int
    tp_ticks: int = 410
    sl_ticks: int = 80

    @property
    def native_side(self):
        return {"LONG": "buy", "SHORT": "sell"}[self.side]

    @property
    def limit(self):
        return self.limit_ticks * TICK

    def validate(self):
        integers = (self.closed_at, self.expires_at, self.close_ticks, self.limit_ticks,
                    self.cap_distance_ticks, self.tp_ticks, self.sl_ticks)
        if not all(type(value) is int for value in integers):
            raise Q24LPaperError("Q24L_INTENT_NON_INTEGER_FIELD")
        if (not isinstance(self.signal_id, str) or not self.signal_id
                or len(self.signal_id) > 128 or self.side not in ("LONG", "SHORT")
                or self.closed_at <= 0 or self.closed_at % 60
                or self.expires_at != self.closed_at + 60 or (self.tp_ticks, self.sl_ticks) != PROTECTION
                or self.close_ticks <= 0 or self.limit_ticks <= 0
                or not 0 <= self.cap_distance_ticks <= 40):
            raise Q24LPaperError("Q24L_INTENT_PARAMETERS_INVALID")
        expected = self.close_ticks + (1 if self.side == "LONG" else -1) * self.cap_distance_ticks
        if self.limit_ticks != expected:
            raise Q24LPaperError("Q24L_INTENT_CAP_MISMATCH")

    def can_submit(self, now):
        return self.closed_at <= now < self.expires_at

    @classmethod
    def from_source(cls, packet):
        return cls(**{field.name: getattr(packet, field.name) for field in fields(cls)})


def source_cutoff(intent, *, source, ticker, cutoff_at, research_contract=None):
    expected = (GENUINE_SOURCE, SOURCE_TICKER) if research_contract is None else (
        MNQ_RESEARCH_SOURCE, f"CME_MINI:{research_contract}")
    if ((source, ticker) != expected
            or intent.signal_id != f"{source}|{ticker}|{intent.closed_at}"
            or type(cutoff_at) is not int or cutoff_at % 60
            or not intent.expires_at <= cutoff_at <= intent.closed_at + 23400):
        raise Q24LPaperError("GENUINE_Q24L_SOURCE_CUTOFF_REQUIRED")
    return cutoff_at


def daily_attempt_consumed(previous, intent):
    return bool(previous and previous["intent"]["closed_at"] // 86400 >= intent.closed_at // 86400)


class PaperJournal:
    """Synchronously persist every dispatch intent before invoking a native control."""

    def __init__(self, folder, scope, *, broker_name=PAPER_BROKER):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        key = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        name = "paper" if broker_name == PAPER_BROKER else "tradovate"
        self.provider = "TradingView Paper" if broker_name == PAPER_BROKER else broker_name
        self.path = self.folder / f"{stamp}_q24l-{name}_{key}.jsonl"
        self.state_path = self.folder / f"q24l-{name}-state_{key}.json"
        self.scope = key

    def record(self, event, **values):
        row = {"timestamp_utc": datetime.now(timezone.utc).isoformat(),
               "strategy": "Q24L", "provider": self.provider, "scope": self.scope,
               "account_scope_hash": self.scope,
               "event": event, **values}
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def state(self):
        if not self.state_path.exists():
            return None
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def save(self, state):
        temporary = self.state_path.with_suffix(".writing")
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(state, stream, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.state_path)


class PaperAttempt:
    """Own one native order ID from observed publication through cancellation or fill."""

    def __init__(self, broker, journal, *, exit_watch_seconds=0, close_at_source_cutoff=False, research_contract=None,
                 broker_name=PAPER_BROKER,
                 wall=time.time, pause=time.sleep):
        self.broker_name = broker_name
        self.broker = broker
        self.journal = journal
        self.exit_watch_seconds = exit_watch_seconds
        self.close_at_source_cutoff = close_at_source_cutoff
        self.research_contract = research_contract
        self.wall = wall
        self.pause = pause
        self.interrupted = False

    def start(self, intent, fresh_signal, *, source_fields=None, baseline=None, within_admission_window=None):
        intent.validate()
        previous = self.journal.state()
        source_fields = source_fields or {}
        source = source_fields.get("source")
        cutoff = (source_cutoff(intent, source=source, ticker=source_fields.get("ticker"),
                                cutoff_at=source_fields.get("cutoff_at"),
                                research_contract=self.research_contract) if self.close_at_source_cutoff else None)
        if self.research_contract is not None and (
                source != MNQ_RESEARCH_SOURCE or source_fields.get("ticker") != f"CME_MINI:{self.research_contract}"
                or intent.signal_id != f"{source}|CME_MINI:{self.research_contract}|{intent.closed_at}"):
            raise Q24LPaperError("EXACT_Q24L_MNQ_SOURCE_REQUIRED")
        if previous and previous["status"] == "pending":
            raise Q24LPaperError("PREVIOUS_NATIVE_DISPATCH_UNRESOLVED")
        if source != MECHANICAL_SOURCE and daily_attempt_consumed(previous, intent):
            raise Q24LPaperError("Q24L_PAPER_ATTEMPT_ALREADY_CONSUMED_TODAY")
        observed = self.wall()
        if not 0 <= observed - intent.closed_at <= MAX_ENTRY_AGE:
            raise Q24LPaperError("Q24L_INTENT_OUTSIDE_ENTRY_WINDOW")
        if baseline is None:
            baseline = self.broker.baseline()
        self.journal.record("signal_accepted", **asdict(intent), limit_price=intent.limit,
                            execution_contract=baseline.contract,
                            expected_target_ticks=410, expected_stop_ticks=80, **source_fields)
        state = None

        def admission():
            return (intent.can_submit(self.wall())
                    and (within_admission_window is None or within_admission_window()) and fresh_signal(intent))

        def dispatch():
            nonlocal state
            if (state is not None or not intent.can_submit(self.wall())
                    or within_admission_window is not None and not within_admission_window()):
                raise Q24LPaperError("Q24L_DISPATCH_WINDOW_CLOSED")
            committed_at = self.wall()
            candidate = {
                "status": "pending", "intent": asdict(intent), "submitted_at": committed_at,
                "baseline_ids": sorted(baseline.order_ids), "entry_order_id": None,
                "baseline_time": baseline.observed_at.timestamp(), "window_id": baseline.window_id,
                "cancel_requested_at": None, "cutoff_at": source_fields.get("cutoff_at"),
                "source": source, PAPER_ACCOUNT_KEY_FIELD: paper_account_key(baseline.account,
                                                                            broker_name=self.broker_name),
            }
            if cutoff is not None:
                candidate["source_ticker"] = source_fields["ticker"]
            self.journal.save(candidate)
            state = candidate
            self.journal.record("limit_dispatch_committed", signal_id=intent.signal_id,
                                limit_price=intent.limit, quantity=1, expected_target_ticks=410,
                                expected_stop_ticks=80, cancel_due_epoch=intent.expires_at,
                                dispatch_latency_ms=round((committed_at - intent.closed_at) * 1000))

        try:
            receipt = self.broker.submit(intent, admission=admission, before_dispatch=dispatch)
        except Exception as error:
            if state is None:
                raise
            receipt = f"DISPATCH_UNCERTAIN:{type(error).__name__}"
        self.journal.record("limit_request_result", signal_id=intent.signal_id, native_result=receipt)
        if state is None:
            return "ENTRY_NOT_DISPATCHED"
        from q24l_paper_ticket import PostCommitRefusal

        if isinstance(receipt, PostCommitRefusal):
            return self._finish(state, "NO_DISPATCH_TERMINAL", native_result=receipt.value)
        return self._reconcile(state, baseline, cancel_now=False, cutoff=cutoff)

    def reconcile(self, state, baseline, *, cancel_now=False, cutoff=None):
        return self._reconcile(state, baseline, cancel_now=cancel_now, cutoff=cutoff)

    def _reconcile(self, state, baseline, *, cancel_now, cutoff):
        intent = LimitIntent(**state["intent"])
        intent.validate()
        if "cutoff_close_attempt" in state:
            return self._reconcile_cutoff(intent, state, baseline)
        inspect_until = max(intent.expires_at, self.wall()) + RECONCILE_SECONDS
        parent = None
        try:
            while self.wall() <= inspect_until:
                order_id = state["entry_order_id"]
                try:
                    parent = self.broker.find_parent(intent, baseline, state["submitted_at"], order_id)
                except self.broker.not_ready as error:
                    parent = None
                    self.journal.record("native_observation_deferred", signal_id=intent.signal_id, reason=str(error))
                if parent is not None:
                    if parent.order_id != order_id:
                        state["entry_order_id"] = parent.order_id
                        self.journal.save(state)
                        self.journal.record("entry_order_identified", signal_id=intent.signal_id,
                                            entry_order_id=parent.order_id, native_status=parent.status,
                                            limit_price=intent.limit, native_expiry_utc=(
                                                parent.expiry_time.isoformat() if parent.expiry_time else None))
                    pending_ids = self.broker.pending_ids()
                    if pending_ids and not state.get("child_ids"):
                        state["child_ids"] = pending_ids
                        self.journal.save(state)
                    if parent.status == "filled":
                        return self._after_fill(intent, state, baseline, parent, cutoff=cutoff)
                    if parent.status in TERMINAL_NO_FILL and self.broker.clean_flat():
                        actual = parent.closing_time.timestamp() if parent.closing_time else None
                        return self._finish(state, "NO_FILL_TERMINAL", native_status=parent.status,
                                            native_order_closed_epoch=actual,
                                            expiry_epoch=intent.expires_at)
                    if parent.status == "working" and (cancel_now or self.wall() >= intent.expires_at):
                        self._cancel(intent, state, parent, cancel_now)
                self.pause(POLL_SECONDS)
        except KeyboardInterrupt:
            self.interrupted = True
            self.journal.record("observation_interrupted", signal_id=intent.signal_id)
            if not cancel_now:
                return self.reconcile(state, baseline, cancel_now=True)
            raise
        self.journal.record("native_reconciliation_required", signal_id=intent.signal_id,
                            entry_order_id=state["entry_order_id"],
                            last_native_status=parent.status if parent else None)
        return "NATIVE_STATE_UNRESOLVED"

    def _cancel(self, intent, state, parent, cancel_now):
        if state["cancel_requested_at"] is not None:
            return

        def before_cancel():
            requested = self.wall()
            if not cancel_now and requested < intent.expires_at:
                raise Q24LPaperError("Q24L_CANCELLATION_BEFORE_EXPIRY")
            state["cancel_requested_at"] = requested
            self.journal.save(state)
            self.journal.record("cancel_dispatch_committed", signal_id=intent.signal_id,
                                entry_order_id=parent.order_id, next_bar_closed_epoch=intent.expires_at,
                                delay_ms=round((requested - intent.expires_at) * 1000),
                                reason="operator_interruption" if cancel_now else "next_bar_closed")

        receipt = self.broker.cancel(parent, before_cancel=before_cancel)
        self.journal.record("cancel_request_result", signal_id=intent.signal_id,
                            entry_order_id=parent.order_id, native_result=receipt)

    def _after_fill(self, intent, state, baseline, parent, *, cutoff):
        self.journal.record("entry_fill_observed", signal_id=intent.signal_id,
                            entry_order_id=parent.order_id, cap_price=intent.limit,
                            **parent.journal_fields())
        if state.get("verified"):
            return self._watch_close(intent, state, baseline, parent, cutoff=cutoff)
        deadline = self.wall() + RECONCILE_SECONDS
        amendment_requested = state.get("amendment_requested", False)
        child_ids = state.get("child_ids")
        last_result = None
        while self.wall() <= deadline:
            try:
                proof = self.broker.prove(intent, baseline, parent, child_ids=child_ids)
            except self.broker.not_ready as error:
                self.pause(POLL_SECONDS)
                last_result = str(error)
                continue
            details = proof.journal_fields()
            if proof.status != last_result:
                self.journal.record("fill_protection_snapshot", signal_id=intent.signal_id,
                                    entry_order_id=parent.order_id, **details)
                last_result = proof.status
            if proof.status == "FILLED_PROTECTED":
                state["child_ids"] = [proof.target.order_id, proof.stop.order_id]
                state["verified"] = details
                self.journal.save(state)
                self.journal.record("fill_relative_bracket_verified", signal_id=intent.signal_id,
                                    entry_order_id=parent.order_id, **details)
                return self._watch_close(intent, state, baseline, parent, cutoff=cutoff)
            if (proof.status == "FILLED_PROTECTED_DISTANCE_MISMATCH" and proof.plan
                    and proof.target and proof.stop and not amendment_requested):
                child_ids = [proof.target.order_id, proof.stop.order_id]
                state["child_ids"] = child_ids
                state["amendment_requested"] = True
                self.journal.save(state)
                amendment_requested = True
                self.journal.record("fill_relative_amendment_committed", signal_id=intent.signal_id,
                                    entry_order_id=parent.order_id, **details)
                result = self.broker.amend(proof)
                self.journal.record("fill_relative_amendment_result", signal_id=intent.signal_id,
                                    entry_order_id=parent.order_id, native_result=result)
            self.pause(POLL_SECONDS)
        self.journal.record("protection_unverified", signal_id=intent.signal_id,
                            entry_order_id=parent.order_id, reason=last_result)
        return "FILLED_PROTECTION_UNRESOLVED"

    def _watch_close(self, intent, state, baseline, parent, *, cutoff):
        """Only score an owned exit with its exact two journaled child IDs."""
        deadline = self.wall() + self.exit_watch_seconds
        cutoff_checked = False
        if cutoff is not None:
            deadline = max(deadline, cutoff + CUTOFF_ACTION_SECONDS)
        while True:
            try:
                closed = self.broker.closed(intent, baseline, parent, state["child_ids"])
            except self.broker.not_ready as error:
                closed = None
                if self.wall() >= deadline:
                    self.journal.record("closure_observation_deferred", signal_id=intent.signal_id,
                                        entry_order_id=parent.order_id, reason=str(error))
            if closed is not None:
                return self._finish_closed(intent, state, closed)
            if cutoff is not None and not cutoff_checked and self.wall() >= cutoff:
                cutoff_checked = True
                self._request_cutoff(intent, state, baseline, parent, cutoff)
                if "cutoff_close_attempt" in state:
                    return self._reconcile_cutoff(intent, state, baseline)
            if state.get("source") == MECHANICAL_SOURCE:
                try:
                    cleanup = self.broker.probe_cleanup(parent, state["child_ids"])
                except self.broker.not_ready:
                    cleanup = None
                if cleanup:
                    return self._finish(state, "MECHANICAL_PROBE_CLEARED", scorable=False, **cleanup)
            now = self.wall()
            if now >= deadline:
                self.journal.record("protected_position_remains_under_observation", signal_id=intent.signal_id,
                                    entry_order_id=parent.order_id, exit_verified=False)
                return "CUTOFF_CLOSE_NOT_VERIFIED" if cutoff is not None else "FILLED_PROTECTED"
            self.pause(min(1, cutoff - now) if cutoff is not None and now < cutoff else 1)

    def _request_cutoff(self, intent, state, baseline, parent, cutoff):
        child_ids = frozenset(state["child_ids"])

        def before_close(receipt):
            latest = cutoff + CUTOFF_ACTION_SECONDS
            if ("cutoff_close_attempt" in state or not isinstance(receipt, PaperCutoffAttempt)
                    or (receipt.account, receipt.contract, receipt.window_id) !=
                    (baseline.account, baseline.contract, baseline.window_id)
                    or receipt.parent_id != parent.order_id or receipt.child_ids != child_ids
                    or not {parent.order_id, *child_ids} <= receipt.excluded_ids
                    or receipt.cutoff_at != cutoff
                    or not cutoff <= receipt.inventory_at.timestamp() <= receipt.submitted_at.timestamp() < latest
                    or not cutoff <= self.wall() < latest):
                raise Q24LPaperError("Q24L_CUTOFF_DISPATCH_AUTHORIZATION_EXPIRED_OR_CHANGED")
            payload = receipt.journal_fields()
            payload.update(parent_placed_at_utc=parent.placing_time.isoformat(),
                           parent_filled_at_utc=parent.closing_time.isoformat() if parent.closing_time else None,
                           parent_fill_price=str(parent.fill_price))
            self.journal.save({**state, "cutoff_close_attempt": payload})
            state["cutoff_close_attempt"] = payload
            event = {key: value for key, value in payload.items() if key != "account"}
            self.journal.record("cutoff_close_dispatch_committed", signal_id=intent.signal_id, **event)

        result = "CUTOFF_CLOSE_ACTION_WINDOW_EXPIRED"
        if cutoff <= self.wall() < cutoff + CUTOFF_ACTION_SECONDS:
            try:
                result = self.broker.close_at_cutoff(baseline, parent, child_ids=child_ids,
                                                     cutoff_at=cutoff, before_close=before_close)
            except Exception:
                if "cutoff_close_attempt" not in state:
                    raise
                result = CLOSE_UNCERTAIN
        self.journal.record("cutoff_close_request_result", signal_id=intent.signal_id,
                            entry_order_id=parent.order_id, cutoff_at=cutoff, native_result=result)

    def _reconcile_cutoff(self, intent, state, baseline):
        def aware(value):
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is None:
                raise ValueError("Cutoff receipt timestamp has no offset")
            return parsed

        try:
            cutoff_at = source_cutoff(intent, source=state["source"], ticker=state["source_ticker"],
                                      cutoff_at=state["cutoff_at"])
            saved = state["cutoff_close_attempt"]
            receipt = PaperCutoffAttempt(
                saved["account"], saved["contract"], saved["window_id"], saved["entry_order_id"],
                frozenset(saved["child_order_ids"]), frozenset(saved["pre_close_order_ids"]),
                aware(saved["pre_close_inventory_at_utc"]), aware(saved["close_intent_recorded_at_utc"]), cutoff_at)
            placed = aware(saved["parent_placed_at_utc"])
            filled_at = aware(saved["parent_filled_at_utc"]) if saved["parent_filled_at_utc"] else None
            fill = Decimal(saved["parent_fill_price"])
            if ((receipt.account, receipt.contract, receipt.window_id) !=
                    (baseline.account, baseline.contract, baseline.window_id)
                    or receipt.parent_id != state["entry_order_id"] or receipt.child_ids != frozenset(state["child_ids"])
                    or fill != Decimal(state["verified"]["fill_price"]) or not fill.is_finite() or not 0 < fill
                    or aware(saved["cutoff_at_utc"]) != utc(cutoff_at)
                    or not cutoff_at <= receipt.inventory_at.timestamp() <= receipt.submitted_at.timestamp()
                    < cutoff_at + CUTOFF_ACTION_SECONDS):
                raise ValueError("Cutoff receipt and verified position disagree")
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError) as error:
            raise Q24LPaperError("PERSISTED_Q24L_CUTOFF_RECEIPT_INVALID") from error
        parent = PaperOrder(receipt.parent_id, receipt.contract, intent.native_side, 1, "limit", "filled", placed,
                            limit_price=intent.limit, fill_price=fill, closing_time=filled_at)
        deadline = self.wall() + RECONCILE_SECONDS
        while True:
            reason = None
            try:
                cutoff_exit = self.broker.reconcile_cutoff(baseline, parent, receipt)
            except self.broker.not_ready as error:
                reason = str(error)
            else:
                if cutoff_exit is not None:
                    return self._finish_closed(intent, state, cutoff_exit, cutoff_exit=True)
            # A verified child may have filled while the native Close preflight was running.
            try:
                bracket_exit = self.broker.closed(intent, baseline, parent, state["child_ids"])
            except self.broker.not_ready:
                bracket_exit = None
            if bracket_exit is not None:
                return self._finish_closed(intent, state, bracket_exit)
            if self.wall() >= deadline:
                self.journal.record("cutoff_close_reconciliation_pending", signal_id=intent.signal_id,
                                    entry_order_id=parent.order_id, reason=reason)
                return "CUTOFF_CLOSE_RECONCILIATION_REQUIRED"
            self.pause(max(POLL_SECONDS, 1))

    def _finish_closed(self, intent, state, closed, *, cutoff_exit=False):
        detail = closed.journal_fields()
        entry_time = closed.parent.closing_time.timestamp()
        exit_time = closed.filled_exit.closing_time.timestamp()
        native_fee = detail["native_commissions_verified"]
        fee = (closed.parent.commission_usd + closed.filled_exit.commission_usd
               if native_fee else Decimal("3.10"))
        expected_cutoff = state.get("cutoff_at")
        exit_fields = {"cancelled_sibling_order_id": detail["cancelled_sibling_order_id"]} if not cutoff_exit else {
            "cancelled_child_order_ids": detail["cancelled_child_order_ids"],
            "exit_reason": detail["exit_reason"],
            "cutoff_exit_delay_ms": round((exit_time - expected_cutoff) * 1000),
        }
        exit_in_window = (expected_cutoff <= exit_time < expected_cutoff + CUTOFF_ACTION_SECONDS + RECONCILE_SECONDS
                          if cutoff_exit else expected_cutoff is None or exit_time < expected_cutoff)
        return self._finish(state, "FILLED_CLOSED", side=intent.side,
                            exit_order_id=detail["exit_order_id"], exit_order_type=closed.filled_exit.order_type,
                            entry_fill_epoch=entry_time, exit_fill_epoch=exit_time,
                            entry_fill_price=detail["entry_fill_price"], exit_fill_price=detail["exit_fill_price"],
                            entry_fill_ticks=int(closed.parent.fill_price / TICK),
                            exit_fill_ticks=int(closed.filled_exit.fill_price / TICK),
                            net_usd=Decimal(detail["gross_pnl_usd"]) - fee, commission_usd=fee,
                            pnl_basis="paper_actual_fills_with_" + ("reported" if native_fee else "assumed")
                                      + "_commission",
                            scorable=intent.closed_at <= entry_time < intent.expires_at and exit_in_window,
                            cutoff_at=expected_cutoff, **exit_fields)

    def _finish(self, state, result, **fields):
        self.journal.record("attempt_terminal", signal_id=state["intent"]["signal_id"],
                            source=state.get("source"), entry_order_id=state["entry_order_id"],
                            outcome=result, **fields)
        self.journal.save({**state, "status": "terminal", "outcome": result})
        return result


def _mnq_research_page():
    try:
        config = json.loads((ROOT / "nq_bot_config.mnq-research.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return config.get("page_url") if isinstance(config, dict) else None


def paper_binding(args, *, combined_mnq=False):
    url = urlsplit(args.page)
    research = getattr(args, "mnq_research", False)
    micro = research or combined_mnq
    contract_pattern = r"MNQ[HMUZ]20\d{2}" if micro else r"NQ[HMUZ]20\d{2}"
    if (url.scheme != "https" or url.netloc != "www.tradingview.com" or url.query or url.fragment
            or not re.fullmatch(r"/chart/[A-Za-z0-9]+/", url.path)
            or not args.layout.strip() or not args.account.strip()
            or not re.fullmatch(contract_pattern, args.contract)):
        raise Q24LPaperError("EXACT_TRADINGVIEW_PAPER_LAYOUT_ACCOUNT_AND_NQ_CONTRACT_REQUIRED")
    if combined_mnq:
        from combined_paper import SCALPING_LAYOUT, SCALPING_PAGE

        if research or (args.page, args.layout) != (SCALPING_PAGE, SCALPING_LAYOUT):
            raise Q24LPaperError("MNQ_COMBINED_EXECUTION_REQUIRES_THE_EXACT_SCALPING_LAYOUT")
    if research and (args.page != _mnq_research_page() or args.layout != "Q24L MNQ Research"):
        raise Q24LPaperError("MNQ_EXECUTION_REQUIRES_THE_ISOLATED_RESEARCH_LAYOUT")
    ticker = f"CME_MINI:{args.contract}" if micro else SOURCE_TICKER
    return {"position_guard": {"enabled": True, "paper_only": True, "broker": "Paper Trading",
        "account": args.account, "account_type": "paper", "account_detection": "configured",
        "window_title": args.layout, "page_url": args.page, "chart_name": "Chart #1",
        "chart_description": f"Chart for {ticker}, 1 minute"}}


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


class NativeBroker:
    """Join the separate native ticket and read-only proof adapters."""

    def __init__(self, reader, args, account_timezone, journal, *, broker="Paper Trading"):
        import q24l_paper_snapshot as evidence
        from q24l_paper_ticket import PaperLimitTicket

        self.evidence = evidence
        self.not_ready = evidence.SnapshotUnverified
        open_on_demand = getattr(args, "open_ticket_on_demand", False) or getattr(args, "mnq_research", False)
        if broker == "Tradovate":
            from q24l_tradovate import TradovateLimitTicket, TradovatePositionCutoff, TradovateSnapshotReader

            self.snapshot = TradovateSnapshotReader(
                reader, account=args.account, contract=args.contract, account_timezone=account_timezone)
            self.ticket = TradovateLimitTicket(
                reader, args.account, args.contract, snapshot=self.snapshot, open_on_demand=open_on_demand)
            self.cutoff = TradovatePositionCutoff
        elif broker == "Paper Trading":
            self.snapshot = evidence.PaperSnapshotReader(
                reader, account=args.account, contract=args.contract, account_timezone=account_timezone)
            self.ticket = PaperLimitTicket(reader, args.account, args.contract, open_on_demand=open_on_demand)
            self.cutoff = PaperPositionCutoff
        else:
            raise ValueError("Unsupported Q24L broker")
        self.broker = broker
        self.reader = reader
        self.journal = journal
        self.native_gtd = getattr(args, "native_gtd", False)
        self.account_timezone = account_timezone
        self.opened = None
        self.seen_pending = set()
        self.verified_pending_exits = None

    def baseline(self):
        baseline = self.snapshot.baseline()
        self.opened = None
        self.seen_pending.clear()
        self.verified_pending_exits = None
        return baseline

    def pending_ids(self):
        return self.verified_pending_exits

    def submit(self, intent, *, admission, before_dispatch):
        deadline = utc(intent.expires_at).astimezone(self.account_timezone) if self.native_gtd else None
        if deadline is not None:
            self.journal.record("native_expiry_requested", signal_id=intent.signal_id,
                                expires_at_local=deadline.isoformat())

        def record_ticket(event, **details):
            self.journal.record(event, signal_id=intent.signal_id, **details)

        return self.ticket.submit(intent.native_side, intent.limit, admission=admission,
                                  before_dispatch=before_dispatch, expires_at=deadline,
                                  on_ticket_event=record_ticket)

    def find_parent(self, intent, baseline, submitted_at, order_id):
        submitted = utc(submitted_at)
        try:
            book = self.snapshot.orders(placed_at_or_after=submitted)
            parent = self.evidence.find_entry(book, baseline, side=intent.native_side, cap=intent.limit,
                                              submitted_at=submitted, entry_id=order_id)
            if parent and parent.status == "working":
                if parent.order_id not in self.seen_pending:
                    try:
                        target, stop = self.evidence.pending_children(
                            book, baseline, parent, side=intent.native_side, cap=intent.limit, broker=self.broker)
                    except self.not_ready as error:
                        self.journal.record("pending_bracket_unverified", signal_id=intent.signal_id,
                                            entry_order_id=parent.order_id, reason=str(error))
                    else:
                        self.verified_pending_exits = [target.order_id, stop.order_id]
                        self.seen_pending.add(parent.order_id)
                        self.journal.record("pending_bracket_verified", signal_id=intent.signal_id,
                                            entry_order_id=parent.order_id,
                                            target_order_id=target.order_id, stop_order_id=stop.order_id,
                                            initial_target_price=target.limit_price, initial_stop_price=stop.stop_price,
                                            target_status=target.status, stop_status=stop.status)
                return parent
            history = self.snapshot.orders(history=True, placed_at_or_after=submitted)
            history_parent = self.evidence.find_entry(
                history, baseline, side=intent.native_side, cap=intent.limit, submitted_at=submitted,
                entry_id=order_id or (parent.order_id if parent else None))
            # Order publication can precede history by a render. A fill can be
            # protected right away while its broker timestamp is still absent.
            return history_parent or (parent if parent and parent.status == "filled" else None)
        finally:
            self.snapshot.positions()

    def clean_flat(self):
        try:
            self.snapshot.baseline()
        except self.not_ready:
            return False
        return True

    def cancel(self, parent, *, before_cancel):
        return self.ticket.cancel(parent.working_evidence(), before_cancel=before_cancel)

    def prove(self, intent, baseline, parent, *, child_ids):
        self.opened, proof = self.snapshot.protected(
            baseline, parent, side=intent.native_side, cap=intent.limit,
            expected_child_ids=child_ids or self.verified_pending_exits)
        return proof

    def amend(self, proof):
        deadline = time.monotonic() + RECONCILE_SECONDS
        if self.broker == "Tradovate":
            return self.snapshot.amend(self.opened, proof, deadline)
        return self.reader.amend_working_protection(self.opened, proof.plan, deadline)

    def closed(self, intent, baseline, parent, child_ids):
        if not self.clean_flat():
            return None
        try:
            history = self.snapshot.orders(history=True, placed_at_or_after=parent.placing_time)
            return self.evidence.prove_closed(baseline, parent, history, side=intent.native_side,
                                               cap=intent.limit, expected_child_ids=child_ids)
        finally:
            self.snapshot.positions()

    def close_at_cutoff(self, baseline, parent, *, child_ids, cutoff_at, before_close):
        return self.cutoff(self.snapshot).close(
            baseline, parent, expected_child_ids=child_ids, cutoff_at=cutoff_at, before_close=before_close)

    def reconcile_cutoff(self, baseline, parent, receipt):
        return self.cutoff(self.snapshot).reconcile(baseline, parent, receipt)

    def probe_cleanup(self, parent, child_ids):
        """Prove a deliberately closed mechanical test is flat with both exits cancelled."""
        if parent.closing_time is None or len(set(child_ids or ())) != 2 or not self.clean_flat():
            return None
        try:
            history = self.snapshot.orders(history=True, placed_at_or_after=parent.placing_time)
        finally:
            self.snapshot.positions()
        rows = {row.order_id: row for row in history.orders}
        children = [rows.get(identity) for identity in child_ids]
        opposite = "sell" if parent.side == "buy" else "buy"
        if not all(row is not None and row.contract == parent.contract and row.quantity == 1
                   and row.side == opposite and row.status == "cancelled" and row.fill_price is None
                   and row.closing_time is not None and parent.closing_time <= row.closing_time
                   for row in children):
            return None
        manual = [row for row in history.orders if row.contract == parent.contract and row.quantity == 1
                  and row.side == opposite and row.order_type == "market" and row.status == "filled"
                  and row.closing_time is not None and parent.closing_time <= row.placing_time
                  and row.fill_price is not None]
        if len(manual) != 1:
            return None
        return {"mechanical_exit_order_id": manual[0].order_id,
                "mechanical_exit_fill_price": manual[0].fill_price,
                "cancelled_child_order_ids": child_ids, "working_orders": 0}

    def recover_baseline(self, state):
        # A restart cannot discover and cancel a different window's order.
        self.snapshot.positions()
        if self.snapshot.window_id != state["window_id"]:
            raise Q24LPaperError("ORIGINAL_PAPER_WINDOW_REQUIRED_FOR_RECONCILIATION")
        return self.evidence.PaperBaseline(
            self.snapshot.account, self.snapshot.contract, self.snapshot.window_id,
            utc(state["baseline_time"]), frozenset(state["baseline_ids"]))


def source_zone(value):
    """Translate the Paper grid's explicitly confirmed clock offset (e.g. +02:00)."""
    matched = re.fullmatch(r"([+-])(0\d|1[0-4]):([0-5]\d)", value)
    if not matched:
        raise argparse.ArgumentTypeError("Paper table offset must look like +02:00")
    sign, hours, minutes = matched.groups()
    delta = timedelta(hours=int(hours), minutes=int(minutes))
    return timezone(delta if sign == "+" else -delta)


def listen(broker, reader, journal, args):
    mode = args.mode
    continuous = getattr(args, "continuous", False)
    sys.path.insert(0, str(ROOT / "analysis" / "q24l_kquant"))
    from q24l_forward_source import NQ_SOURCE, SourceError, mnq_source, read_uia_frame

    research_contract = args.contract if getattr(args, "mnq_research", False) else None
    profile = mnq_source(research_contract) if research_contract else NQ_SOURCE
    source_options = {"profile": profile} if research_contract else {}

    close_at_cutoff = getattr(args, "close_at_source_cutoff", False)
    attempt = PaperAttempt(broker, journal, exit_watch_seconds=args.exit_watch_seconds,
                           close_at_source_cutoff=close_at_cutoff, research_contract=research_contract)
    previous = journal.state()
    if mode == "recover":
        if not previous or previous["status"] != "pending":
            raise Q24LPaperError("NO_UNRESOLVED_Q24L_PAPER_ATTEMPT")
        return attempt.reconcile(previous, broker.recover_baseline(previous))
    if mode in ("execute", "probe") and previous and (
            previous["status"] == "pending" or continuous and previous["status"] != "terminal"):
        raise Q24LPaperError("PREVIOUS_NATIVE_DISPATCH_UNRESOLVED")
    if mode in ("execute", "probe"):
        baseline = broker.baseline()
        journal.record("paper_account_flat_verified", contract=baseline.contract, working_orders=0)
    else:
        view = broker.snapshot._account_view()
        journal.record("paper_account_observed", position=view.position, working_orders=view.working_orders)
    armed_at = time.time()
    ends = time.monotonic() + args.seconds if args.seconds is not None else float("inf")
    last_bar = last_status = None
    last_background_bar = 0
    background_due = 0.0

    def read_source():
        return read_uia_frame(reader, now=time.time(), **source_options)

    def fresh_signal(intent, expected_cutoff):
        try:
            # The selected packet was fresh when received. The transaction may
            # stage through the same eligible minute, while that exact native
            # packet still agrees with the chart that produced it.
            packet = read_source().intent
            return (packet is not None and LimitIntent.from_source(packet) == intent
                    and (expected_cutoff is None or packet.cutoff_at == expected_cutoff))
        except SourceError:
            return False

    def continuous_attempt(intent, meta, cutoff):
        previous = journal.state()
        if previous is not None and previous["status"] != "terminal":
            raise Q24LPaperError("PREVIOUS_NATIVE_DISPATCH_UNRESOLVED")
        if daily_attempt_consumed(previous, intent):
            journal.record("continuous_signal_skipped", signal_id=intent.signal_id,
                           reason="Q24L_PAPER_ATTEMPT_ALREADY_CONSUMED_TODAY")
            return None
        current_baseline = broker.baseline()
        journal.record("paper_account_flat_verified", contract=current_baseline.contract,
                       working_orders=0, signal_id=intent.signal_id, baseline_order_count=len(current_baseline.order_ids))
        if time.monotonic() >= ends:
            return None
        if not 0 <= time.time() - intent.closed_at <= MAX_ENTRY_AGE:
            journal.record("continuous_signal_skipped", signal_id=intent.signal_id,
                           reason="Q24L_INTENT_OUTSIDE_ENTRY_WINDOW")
            return None
        outcome = attempt.start(intent, lambda staged: fresh_signal(staged, cutoff),
                                source_fields=meta, baseline=current_baseline,
                                within_admission_window=lambda: time.monotonic() < ends)
        if attempt.interrupted:
            return outcome
        if outcome not in CONTINUOUS_TERMINAL and outcome != "ENTRY_NOT_DISPATCHED":
            return outcome
        after = journal.state()
        if outcome == "ENTRY_NOT_DISPATCHED":
            verified = after == previous
        else:
            verified = (after is not None and after["status"] == "terminal"
                        and after["outcome"] == outcome and after["intent"]["signal_id"] == intent.signal_id)
        if not verified:
            raise Q24LPaperError("Q24L_CONTINUOUS_ATTEMPT_STATE_UNVERIFIED")
        journal.record("continuous_attempt_completed", signal_id=intent.signal_id, outcome=outcome)
        return None

    def observe_background():
        nonlocal background_due, last_background_bar
        now_mono = time.monotonic()
        if now_mono < background_due:
            return
        background_due = now_mono + BACKGROUND_RETRY_SECONDS
        try:
            background = broker.snapshot.read_background_source(read_source)
        except (SourceError, broker.not_ready):
            return
        now = time.time()
        closed_at = background.bar_closed_at
        if not last_background_bar < closed_at <= now:
            return
        packet = background.intent
        fresh = background.fresh_intent(now) is not None
        status = "idle" if packet is None else "genuine_signal_fresh" if fresh else "genuine_signal_not_fresh"
        journal.record("source_bar_observed_background", source_bar_closed_epoch=closed_at,
                       source_heartbeat_epoch=background.heartbeat, source_epoch=background.epoch,
                       source=profile.name, ticker=profile.ticker, signal_id=packet.signal_id if packet else None,
                       signal_fresh_at_scan=fresh, observation_status=status,
                       eligible_for_entry=False, eligible_coverage=False)
        last_background_bar = closed_at
        background_due = max(background_due, time.monotonic() + closed_at + 59 - now)

    while time.monotonic() < ends:
        try:
            # Recheck the actual account binding before reading any source.
            broker.snapshot._account_view()
            frame = read_source()
        except (SourceError, broker.not_ready) as error:
            if str(error) != last_status:
                last_status = str(error)
                journal.record("source_unavailable", reason=last_status)
            if mode in ("execute", "observe") and isinstance(error, PaperForegroundRequired):
                observe_background()
            time.sleep(POLL_SECONDS)
            continue
        # TradingView's clock can lead the desktop by a fraction of a second.
        # Leave the frame unconsumed until the local dispatch window opens.
        if frame.bar_closed_at > time.time():
            time.sleep(POLL_SECONDS)
            continue
        if frame.bar_closed_at != last_bar and (not continuous or last_bar is None or frame.bar_closed_at > last_bar):
            last_status = None
            last_bar = frame.bar_closed_at
            packet = frame.fresh_intent(time.time())
            journal.record("source_bar_observed", source_bar_closed_epoch=frame.bar_closed_at,
                           source_heartbeat_epoch=frame.heartbeat, source_epoch=frame.epoch,
                           **({"source": profile.name, "ticker": profile.ticker,
                               "eligible_for_entry": bool(packet)} if research_contract else {}),
                           signal_id=frame.intent.signal_id if frame.intent else None,
                           signal_fresh_at_scan=bool(packet))
            if mode == "probe" and frame.bar_closed_at > armed_at:
                ticks = int(args.probe_limit / TICK)
                closed_at = frame.bar_closed_at
                intent = LimitIntent(f"paper-mechanical|{closed_at}", closed_at, closed_at + 60,
                                     args.probe_side, ticks, 0, ticks)

                def confirm_probe(item):
                    try:
                        return item.closed_at == read_source().bar_closed_at
                    except SourceError:
                        return False

                return attempt.start(intent, confirm_probe, source_fields={
                    "source": MECHANICAL_SOURCE, "source_epoch": frame.epoch,
                    "source_emitted_epoch": frame.heartbeat}, baseline=baseline)
            if packet is not None and packet.closed_at > armed_at:
                intent = LimitIntent.from_source(packet)
                meta = {"source": packet.source, "ticker": packet.ticker, "cutoff_at": packet.cutoff_at,
                        "source_emitted_epoch": packet.emitted_at, "source_epoch": packet.epoch}
                if mode == "execute":
                    cutoff = packet.cutoff_at if close_at_cutoff else None
                    if not continuous:
                        return attempt.start(intent, lambda staged: fresh_signal(staged, cutoff),
                                             source_fields=meta, baseline=baseline)
                    if (outcome := continuous_attempt(intent, meta, cutoff)) is not None:
                        return outcome
                else:
                    journal.record("shadow_intent", **asdict(intent), **meta)
            # The Pine transport publishes once at confirmed minute close.
            # Resume rapid verification just before the next possible frame.
            until_next = min(frame.bar_closed_at + 59 - time.time(), ends - time.monotonic())
            if until_next > POLL_SECONDS:
                if continuous:
                    next_poll = time.monotonic() + until_next
                    while (remaining := next_poll - time.monotonic()) > 0:
                        time.sleep(min(remaining, 1))
                else:
                    time.sleep(until_next)
                continue
        time.sleep(POLL_SECONDS)
    if not last_bar:
        return "SOURCE_NOT_VERIFIED"
    return "CONTINUOUS_WINDOW_COMPLETE" if continuous else "SOURCE_OBSERVED_NO_EXECUTED_SIGNAL"


def main(argv=None):
    import uiautomation as auto

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("observe", "execute", "recover", "probe"))
    parser.add_argument("--page", required=True)
    parser.add_argument("--layout", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--paper-clock-offset", type=source_zone, required=True)
    parser.add_argument("--seconds", type=int,
                        help="Source admission window in seconds (default 90, unbounded with --continuous)")
    parser.add_argument("--continuous", action="store_true",
                        help="Continue genuine Paper execution across sessions after resolved attempts")
    parser.add_argument("--exit-watch-seconds", type=int, default=0)
    parser.add_argument("--close-at-source-cutoff", action="store_true",
                        help="Watch a genuine Paper entry through its source cutoff and verify a native Close")
    parser.add_argument("--native-gtd", action="store_true",
                        help="Verify the minute expiry in the preselected native GTD controls")
    parser.add_argument("--mnq-research", action="store_true",
                        help="Use the isolated dated MNQ Paper chart and its dedicated Pine schema")
    parser.add_argument("--probe-side", choices=("LONG", "SHORT"))
    parser.add_argument("--probe-limit", type=Decimal)
    parser.add_argument("--probe-recovery", action="store_true",
                        help="Recover an unresolved mechanical Paper test, without new entries")
    args = parser.parse_args(argv)
    if not args.continuous and args.seconds is None:
        args.seconds = 90
    if (args.seconds is not None and args.seconds <= 0) or args.exit_watch_seconds < 0:
        parser.error("Time windows must be nonnegative and source observation must be positive")
    if args.continuous and args.mode != "execute":
        parser.error("Continuous monitoring applies only to genuine Paper execution")
    if args.native_gtd and args.mode not in ("execute", "probe"):
        parser.error("The native GTD ticket applies to new Paper attempts only")
    if args.close_at_source_cutoff and args.mode != "execute":
        parser.error("A source-cutoff Close can be armed only for new genuine Paper entries")
    if args.mnq_research and (args.mode == "probe" or args.probe_recovery
                              or args.mode == "execute" and not args.native_gtd):
        parser.error("MNQ research execution requires genuine signals and native GTD")
    if args.mode == "probe":
        limit = args.probe_limit
        if (not args.probe_side or limit is None or not limit.is_finite()
                or not 0 < limit < 100000 or limit % TICK or args.probe_recovery):
            parser.error("Probe needs a side and positive quarter-point limit")
    elif args.probe_side is not None or args.probe_limit is not None or (
            args.probe_recovery and args.mode != "recover"):
        parser.error("Probe controls apply only to a mechanical probe or its recovery")
    cfg = paper_binding(args)
    scope = args.page + "|" + args.account + "|" + args.contract
    mechanical = args.mode == "probe" or args.probe_recovery
    journal = PaperJournal(LOGS, scope + ("|probe" if mechanical else ""))
    cutoff_config = {"close_at_source_cutoff": True} if args.close_at_source_cutoff else {}
    ticker = f"CME_MINI:{args.contract}" if args.mnq_research else SOURCE_TICKER
    point_value = point_value_usd(args.contract)
    journal.record("session_start", mode=args.mode, layout=args.layout, execution_contract=args.contract,
                   signal_symbol=None if mechanical else ticker, tick_size_points=TICK,
                   point_value_usd=point_value, tick_value_usd=TICK * point_value,
                   expected_target_ticks=PROTECTION[0], expected_stop_ticks=PROTECTION[1],
                   model_fee_usd_per_side="1.55", exit_watch_seconds=args.exit_watch_seconds,
                   native_gtd_required=args.native_gtd, continuous=args.continuous,
                   source_admission_seconds=args.seconds, **cutoff_config)
    print(f"Q24L Paper journal: {journal.path}", flush=True)
    outcome = "ERROR"
    try:
        with BotInstanceLock(), auto.UIAutomationInitializerInThread():
            if args.mode in ("execute", "probe"):
                assert_no_legacy_paper_reservation(LEGACY_POSITION_STATE_PATH, args.account)
                other = PaperJournal(LOGS, scope + ("" if mechanical else "|probe")).state()
                if other and other["status"] == "pending":
                    raise Q24LPaperError("OTHER_PAPER_TEST_OWNERSHIP_UNRESOLVED")
                assert_no_q24l_paper_reservation(LOGS, args.account)
            reader = WindowsAccountReader(cfg)
            try:
                broker = NativeBroker(reader, args, args.paper_clock_offset, journal)
                outcome = listen(broker, reader, journal, args)
            finally:
                reader.close()
    except (KeyboardInterrupt, Exception) as error:
        name = type(error).__name__
        journal.record("session_interrupted", reason=str(error) or name)
        if args.continuous and isinstance(error, KeyboardInterrupt):
            stopped = journal.state()
            if stopped is None or stopped["status"] == "terminal":
                outcome = "CONTINUOUS_STOPPED"
                print(outcome, flush=True)
                return 0
        print(f"Q24L Paper {name}: {error}", file=sys.stderr, flush=True)
        return 2
    finally:
        journal.record("session_end", outcome=outcome)
    print(outcome, flush=True)
    if args.continuous and outcome == "FILLED_PROTECTED":
        return 2  # An owned protected position still requires reconciliation.
    return 0 if outcome in {"SOURCE_OBSERVED_NO_EXECUTED_SIGNAL", "CONTINUOUS_WINDOW_COMPLETE", "NO_FILL_TERMINAL",
                            "FILLED_PROTECTED", "FILLED_CLOSED", "MECHANICAL_PROBE_CLEARED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
