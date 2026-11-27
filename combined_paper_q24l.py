"""Own the Q24L Paper route inside the combined single-instance runner."""

from queue import Empty, SimpleQueue
from threading import Event, Lock, Thread
from types import SimpleNamespace
import time

from analysis.q24l_kquant.q24l_forward_source import (
    MAX_CLOCK_LEAD, MAX_HEARTBEAT_AGE, SCALPING_LAYOUT, SourceError, decode_frame, read_uia_frame, scalping_source,
)
from combined_paper_focus import COMError, close_ib3c_owned_dock, restore_q24l_focus
from paper_strategy_handoff import (
    LEGACY_POSITION_STATE_PATH, PAPER_ACCOUNT_KEY_FIELD, PAPER_BROKER, assert_no_legacy_paper_reservation,
    assert_no_q24l_paper_reservation, paper_account_key,
)
from q24l_paper import (
    CONTINUOUS_TERMINAL, LOGS, MAX_ENTRY_AGE, POLL_SECONDS, PROTECTION, RECONCILE_SECONDS,
    TICK, LimitIntent, NativeBroker, PaperAttempt, PaperJournal, Q24LPaperError,
    WindowsAccountReader, daily_attempt_consumed, paper_binding, point_value_usd, source_cutoff,
)


Q24L_OPTICAL_PROFILE = "q24l-mux"


class CombinedQ24L:
    """Read Q24L in its own UIA apartment and execute only a caller-reserved intent."""

    def __init__(self, profile, *, dry, source_words=None):
        """Read pinned Logs or call source_words(source_profile, verified_chart_bounds)."""
        self._profile = profile
        self._broker = getattr(profile, "broker", PAPER_BROKER)
        self._scope = {} if self._broker == PAPER_BROKER else {"broker_name": self._broker}
        self._source_profile = scalping_source(profile.contract)
        self._source_words = source_words
        self._research_contract = profile.contract if profile.contract.startswith("MNQ") else None
        self._dry = dry
        self._lock = Lock()
        self._stop = Event()
        self._wake = Event()
        self._ready = Event()
        self._finished = Event()
        self._focus_restore = Event()
        self._close_owned_dock = False
        self._events = SimpleQueue()
        self._thread = None
        self._pending = self._reserved = None
        self._heartbeat = self._failure = None
        self._busy = False

    def __enter__(self):
        if self._thread is not None:
            raise Q24LPaperError("COMBINED_Q24L_WORKER_ALREADY_STARTED")
        self._thread = Thread(target=self._run, name="combined-q24l-paper", daemon=False)
        self._thread.start()
        try:
            self._ready.wait()
            if self._failure is not None:
                raise Q24LPaperError(self._failure)
        except BaseException:
            self._shutdown()
            raise
        return self

    def __exit__(self, *_exc):
        self._shutdown()

    def _shutdown(self):
        self._stop.set()
        with self._lock:
            if self._reserved is not None:
                self._busy = False
                self._reserved = None
            self._pending = None
        self._wake.set()
        # The caller's process lock stays held until this route releases native ownership.
        interrupted = False
        while not self._finished.is_set():
            try:
                self._finished.wait(POLL_SECONDS)
            except KeyboardInterrupt:
                interrupted = True
        self._thread.join()
        if interrupted:
            raise KeyboardInterrupt

    @staticmethod
    def _fresh(packet):
        now = time.time()
        return (packet is not None and 0 <= now - packet.closed_at <= MAX_ENTRY_AGE
                and -MAX_CLOCK_LEAD <= now - packet.emitted_at <= MAX_ENTRY_AGE)

    @property
    def busy(self):
        with self._lock:
            return self._busy or self._focus_restore.is_set()

    @property
    def source_ready(self):
        with self._lock:
            return (not self._busy and not self._stop.is_set() and self._failure is None
                    and not self._focus_restore.is_set()
                    and self._heartbeat is not None
                    and -MAX_CLOCK_LEAD <= time.time() - self._heartbeat <= MAX_HEARTBEAT_AGE)

    def request_focus_restore(self, *, close_owned_dock=False):
        """Requalify the Q24L source after the runner's acknowledged IB3C action."""
        with self._lock:
            if self._dry or self._busy or self._stop.is_set() or self._failure is not None:
                return
            self._heartbeat = self._pending = None
            self._close_owned_dock |= close_owned_dock
            self._focus_restore.set()
            self._wake.set()

    def candidate(self):
        with self._lock:
            if not self._busy and not self._stop.is_set() and self._failure is None and self._fresh(self._pending):
                return self._pending
            return None

    def consume(self, packet):
        with self._lock:
            if packet is None or self._pending is None or self._pending.signal_id != packet.signal_id:
                return False
            self._pending = None
            return True

    def reserve(self, packet):
        with self._lock:
            if (self._dry or self._busy or self._stop.is_set() or self._failure is not None
                    or self._focus_restore.is_set()
                    or self._pending != packet or not self._fresh(packet)):
                return False
            self._reserved, self._pending = self._pending, None
            self._busy = True
            self._wake.set()
            return True

    def status(self):
        """Drain events with `event` and `fatal` fields. A fatal event must stop trading."""
        ready = []
        while True:
            try:
                ready.append(self._events.get_nowait())
            except Empty:
                return tuple(ready)

    def _status(self, event, *, fatal=False, **details):
        self._events.put({"event": event, "fatal": fatal, **details})

    def _fail(self, error):
        reason = str(error) or type(error).__name__
        with self._lock:
            self._failure = reason
            self._pending = None
        self._status("session_interrupted", fatal=True, reason=reason)
        return reason

    def _run(self):
        profile = self._profile
        journal = None
        outcome = "COMBINED_Q24L_ERROR"
        try:
            if profile.layout != SCALPING_LAYOUT:
                raise Q24LPaperError("COMBINED_Q24L_EXACT_SCALPING_LAYOUT_REQUIRED")
            cfg = paper_binding(profile, combined_mnq=self._research_contract is not None)
            if self._broker != PAPER_BROKER:
                cfg["position_guard"].update(
                    paper_only=False, broker=self._broker, account_detection="active",
                    pin_selected_account=True, expected_execution_contract=profile.contract,
                )
            cfg["position_guard"]["q24l_controlling_contract"] = profile.contract
            if self._source_words is not None:
                cfg["signal_sources"] = [{
                    "indicator_profile": Q24L_OPTICAL_PROFILE,
                    "signal_mode": "live-panel",
                    "scan_bound_chart": True,
                    "position_guard": {"chart_name": "Chart #1", "chart_description": self._source_profile.chart},
                }]
            scope = f"{profile.page}|{profile.account}|{profile.contract}"
            if self._scope:
                scope = f"{self._broker}|{scope}"
            journal = PaperJournal(LOGS, scope, **self._scope)
            point_value = point_value_usd(profile.contract)
            journal.record("session_start", mode="observe" if self._dry else "execute", combined=True,
                           layout=profile.layout, execution_contract=profile.contract,
                           signal_symbol=self._source_profile.ticker,
                           signal_transport="optical" if self._source_words is not None else "pine_logs",
                           tick_size_points=TICK, point_value_usd=point_value, tick_value_usd=TICK * point_value,
                           expected_target_ticks=PROTECTION[0], expected_stop_ticks=PROTECTION[1],
                           model_fee_usd_per_side="1.55", native_gtd_required=not self._dry,
                           open_ticket_on_demand=not self._dry, close_at_source_cutoff=not self._dry,
                           continuous=not self._dry)
            import uiautomation as auto

            with auto.UIAutomationInitializerInThread():
                reader = WindowsAccountReader(cfg)
                try:
                    args = SimpleNamespace(account=profile.account, contract=profile.contract,
                                           native_gtd=not self._dry, open_ticket_on_demand=not self._dry)
                    adapter_options = {"broker": self._broker} if self._scope else {}
                    broker = NativeBroker(reader, args, profile.paper_clock_offset, journal, **adapter_options)
                    if not self._dry and not self._recover_startup(broker, journal):
                        outcome = "COMBINED_Q24L_STOPPED"
                        return
                    armed_at = time.time()
                    self._status("session_started", journal=str(journal.path))
                    self._ready.set()
                    self._listen(reader, broker, journal, armed_at)
                    outcome = "COMBINED_Q24L_STOPPED"
                finally:
                    reader.close()
        except BaseException as error:
            outcome = "COMBINED_Q24L_ERROR"
            reason = self._fail(error)
            if journal is not None:
                try:
                    journal.record("session_interrupted", reason=reason)
                except OSError:
                    pass
        finally:
            try:
                if journal is not None:
                    journal.record("session_end", outcome=outcome)
            except Exception as error:
                self._fail(error)
            finally:
                self._ready.set()
                self._finished.set()

    def _recover_startup(self, broker, journal):
        state = journal.state()
        account = self._profile.account
        if state is None or state.get("status") != "pending":
            assert_no_q24l_paper_reservation(LOGS, account, **self._scope)
            return True

        error_code = "Q24L_PAPER_RESERVATION_UNRESOLVED"
        try:
            intent = LimitIntent(**state["intent"])
            intent.validate()
            source_cutoff(intent, source=state["source"], ticker=state["source_ticker"], cutoff_at=state["cutoff_at"],
                          research_contract=self._research_contract)
            if (state[PAPER_ACCOUNT_KEY_FIELD] != paper_account_key(account, **self._scope)
                    or not intent.can_submit(state["submitted_at"])
                    or not 0 < state["baseline_time"] <= state["submitted_at"]
                    or type(state["window_id"]) is not int or state["window_id"] <= 0
                    or not isinstance(state["baseline_ids"], list)):
                raise ValueError("Saved execution scope is invalid")
        except (KeyError, TypeError, ValueError, Q24LPaperError) as error:
            raise Q24LPaperError(f"{error_code}: saved combined attempt could not be verified") from error

        assert_no_legacy_paper_reservation(LEGACY_POSITION_STATE_PATH, account, **self._scope)
        assert_no_q24l_paper_reservation(LOGS, account, recovering_path=journal.state_path, **self._scope)
        journal.record("automatic_recovery_started", signal_id=intent.signal_id, reason="startup_pending_attempt")
        print("Q24L: checking the previous limit before arming the strategies. Keep TradingView in front.",
              flush=True)
        deadline = time.monotonic() + RECONCILE_SECONDS
        while not self._stop.is_set():
            try:
                baseline = broker.recover_baseline(state)
                break
            except broker.not_ready as error:
                if time.monotonic() >= deadline:
                    raise Q24LPaperError(f"{error_code}: {error}") from error
                self._stop.wait(POLL_SECONDS)
        else:
            return False

        def pause(seconds):
            if self._stop.wait(seconds):
                raise InterruptedError

        try:
            attempt = PaperAttempt(broker, journal, pause=pause, research_contract=self._research_contract,
                                   **self._scope)
            outcome = attempt.reconcile(state, baseline)
        except InterruptedError:
            if self._stop.is_set():
                return False
            raise
        journal.record("automatic_recovery_result", signal_id=intent.signal_id, outcome=outcome)
        if self._stop.is_set():
            return False
        if not self._terminal(journal.state(), intent, outcome):
            raise Q24LPaperError(f"{error_code}: {outcome}")
        assert_no_q24l_paper_reservation(LOGS, account, **self._scope)
        print(f"Q24L: previous limit reconciled ({outcome}).", flush=True)
        return True

    @staticmethod
    def _terminal(state, intent, outcome):
        return (outcome in CONTINUOUS_TERMINAL and state is not None and state["status"] == "terminal"
                and state["outcome"] == outcome and state["intent"]["signal_id"] == intent.signal_id)

    def _read(self, reader, broker):
        try:
            broker.snapshot._account_view()
            if self._source_words is None:
                frame = read_uia_frame(reader, now=time.time(), scalping_layout=True, profile=self._source_profile)
            else:
                scope = reader._signal_data()
                bounds = scope["signal_chart_bounds"].get(Q24L_OPTICAL_PROFILE)
                if bounds is None:
                    reason = scope["signal_chart_reasons"].get(Q24L_OPTICAL_PROFILE, "Chart #1 unavailable")
                    raise SourceError(f"Q24L optical chart unverified: {reason}")
                words = self._source_words(self._source_profile, bounds)
                if words is None:
                    raise SourceError("Q24L optical source slot is unavailable")
                frame = decode_frame(words, now=time.time(), profile=self._source_profile)
            broker.snapshot._account_view()
        except COMError as error:
            # Rebind UIA on the next read. The snapshot still pins the original HWND and account.
            reader.window = None
            raise SourceError(f"Q24L source UIA read failed: {error}") from error
        return frame

    def _listen(self, reader, broker, journal, armed_at):
        last_bar = 0
        last_error = None
        next_scan = 0.0
        while not self._stop.is_set():
            with self._lock:
                self._wake.clear()
                packet, self._reserved = self._reserved, None
            if packet is not None:
                self._execute(packet, reader, broker, journal)
                with self._lock:
                    self._busy = False
                next_scan = 0.0
                continue
            if self._focus_restore.is_set():
                if self._close_owned_dock and self._broker == PAPER_BROKER:
                    dock_outcome = close_ib3c_owned_dock(reader, broker.snapshot, cancelled=self._stop.is_set)
                    journal.record("ib3c_dock_cleanup", outcome=dock_outcome)
                    self._status("ib3c_dock_cleanup", outcome=dock_outcome)
                focus_options = {}
                if self._source_words is not None:
                    focus_options["source_check"] = lambda: self._read(reader, broker)
                outcome = restore_q24l_focus(reader, broker.snapshot, cancelled=self._stop.is_set, **focus_options)
                journal.record("focus_restore", outcome=outcome)
                self._status("focus_restore", outcome=outcome)
                with self._lock:
                    self._close_owned_dock = False
                    self._focus_restore.clear()
                next_scan = 0.0
                continue
            now = time.time()
            if now < next_scan:
                self._wake.wait(min(next_scan - now, POLL_SECONDS))
                continue
            next_scan = now + POLL_SECONDS
            try:
                frame = self._read(reader, broker)
                if frame.bar_closed_at < last_bar:
                    raise SourceError("COMBINED_Q24L_SOURCE_BAR_REGRESSED")
            except (broker.not_ready, SourceError) as error:
                with self._lock:
                    self._heartbeat = None
                    self._pending = None
                reason = str(error)
                if reason != last_error:
                    journal.record("source_unavailable", reason=reason)
                    self._status("source_unavailable", reason=reason)
                    last_error = reason
                continue
            now = time.time()
            if frame.bar_closed_at > now:
                continue
            last_error = None
            is_new = frame.bar_closed_at > last_bar
            packet = frame.fresh_intent(now) if is_new else None
            if is_new:
                journal.record("source_bar_observed", source_bar_closed_epoch=frame.bar_closed_at,
                               source_heartbeat_epoch=frame.heartbeat, source_epoch=frame.epoch,
                               signal_id=frame.intent.signal_id if frame.intent else None,
                               signal_fresh_at_scan=packet is not None)
                last_bar = frame.bar_closed_at
            with self._lock:
                if self._focus_restore.is_set():
                    continue
                restored = self._heartbeat is None
                self._heartbeat = frame.heartbeat
                if is_new:
                    self._pending = (packet if not self._busy and not self._stop.is_set()
                                     and not restored and packet is not None and packet.closed_at > armed_at else None)
            if restored:
                self._status("source_ready", source_bar_closed_epoch=frame.bar_closed_at,
                             source_heartbeat_epoch=frame.heartbeat)
            # A read-only scope check every second keeps the legacy gate current.
            next_minute = last_bar + 59
            next_scan = now + POLL_SECONDS if now >= next_minute else min(now + 1.0, next_minute)

    def _execute(self, packet, reader, broker, journal):
        def skipped(reason):
            fields = {"signal_id": packet.signal_id, "reason": reason}
            journal.record("combined_signal_skipped", **fields)
            self._status("combined_signal_skipped", **fields)

        def admission_open():
            return not self._stop.is_set() and self._fresh(packet)

        def flat_baseline():
            assert_no_legacy_paper_reservation(LEGACY_POSITION_STATE_PATH, self._profile.account, **self._scope)
            assert_no_q24l_paper_reservation(LOGS, self._profile.account, **self._scope)
            try:
                verified = broker.baseline()
            except broker.not_ready as error:
                skipped(str(error))
                return None
            journal.record("paper_account_flat_verified", contract=verified.contract, working_orders=0,
                           signal_id=intent.signal_id, baseline_order_count=len(verified.order_ids))
            return verified

        if not admission_open():
            skipped("COMBINED_Q24L_NO_FRESH_ADMISSION")
            return
        previous = journal.state()
        if previous is not None and previous["status"] != "terminal":
            raise Q24LPaperError("PREVIOUS_NATIVE_DISPATCH_UNRESOLVED")
        intent = LimitIntent.from_source(packet)
        if daily_attempt_consumed(previous, intent):
            skipped("Q24L_PAPER_ATTEMPT_ALREADY_CONSUMED_TODAY")
            return
        baseline = flat_baseline()
        if baseline is None:
            return
        if not admission_open():
            skipped("COMBINED_Q24L_NO_FRESH_ADMISSION")
            return

        def fresh_signal(_intent):
            if self._stop.is_set():
                return False
            try:
                return self._read(reader, broker).intent == packet and not self._stop.is_set()
            except (broker.not_ready, SourceError):
                return False

        def baseline_for_retry():
            if not admission_open() or not fresh_signal(intent):
                skipped("COMBINED_Q24L_RETRY_SOURCE_UNVERIFIED")
                return None
            refreshed = flat_baseline()
            if refreshed is None:
                return None
            if (refreshed.account, refreshed.contract, refreshed.window_id, refreshed.order_ids) != (
                    baseline.account, baseline.contract, baseline.window_id, baseline.order_ids):
                skipped("COMBINED_Q24L_RETRY_BASELINE_CHANGED")
                return None
            return refreshed

        interrupted = False

        def pause(seconds):
            nonlocal interrupted
            if interrupted:
                time.sleep(seconds)
            elif self._stop.wait(seconds):
                interrupted = True
                raise KeyboardInterrupt

        attempt = PaperAttempt(broker, journal, close_at_source_cutoff=True, pause=pause,
                               research_contract=self._research_contract, **self._scope)
        meta = {"source": packet.source, "ticker": packet.ticker, "cutoff_at": packet.cutoff_at,
                "source_emitted_epoch": packet.emitted_at, "source_epoch": packet.epoch}
        outcome = attempt.start(intent, fresh_signal, source_fields=meta, baseline=baseline,
                                within_admission_window=lambda: not self._stop.is_set())
        # The native Submit can only be invoked after the commit callback saves a pending attempt.
        if outcome == "ENTRY_NOT_DISPATCHED" and journal.state() == previous:
            retry_baseline = baseline_for_retry()
            if retry_baseline is not None and journal.state() == previous:
                if admission_open():
                    journal.record("combined_pre_dispatch_retry_started", signal_id=intent.signal_id)
                    self._status("combined_pre_dispatch_retry_started", signal_id=intent.signal_id)
                    try:
                        baseline = retry_baseline
                        outcome = attempt.start(intent, fresh_signal, source_fields=meta, baseline=baseline,
                                                within_admission_window=admission_open)
                    except Q24LPaperError as error:
                        if str(error) != "Q24L_INTENT_OUTSIDE_ENTRY_WINDOW":
                            raise
                        skipped("COMBINED_Q24L_NO_FRESH_ADMISSION")
                else:
                    skipped("COMBINED_Q24L_NO_FRESH_ADMISSION")
        after = journal.state()
        if (outcome == "NATIVE_STATE_UNRESOLVED" and not self._stop.is_set()
                and after is not None and after.get("status") == "pending"
                and after.get("intent", {}).get("signal_id") == intent.signal_id
                and after.get(PAPER_ACCOUNT_KEY_FIELD) == paper_account_key(baseline.account, **self._scope)
                and after.get("window_id") == baseline.window_id
                and after.get("baseline_time") == baseline.observed_at.timestamp()):
            journal.record("automatic_recovery_started", signal_id=intent.signal_id, reason=outcome)
            self._status("automatic_recovery_started", signal_id=intent.signal_id, reason=outcome)
            outcome = attempt.reconcile(after, baseline, cutoff=packet.cutoff_at)
            journal.record("automatic_recovery_result", signal_id=intent.signal_id, outcome=outcome)
            self._status("automatic_recovery_result", signal_id=intent.signal_id, outcome=outcome)
            after = journal.state()
        if outcome == "ENTRY_NOT_DISPATCHED":
            verified = after == previous
        else:
            verified = self._terminal(after, intent, outcome)
        if not verified:
            self._status("combined_attempt_unresolved", fatal=True, signal_id=intent.signal_id, outcome=outcome)
            raise Q24LPaperError(f"COMBINED_Q24L_ATTEMPT_UNRESOLVED: {outcome}")
        journal.record("continuous_attempt_completed", signal_id=intent.signal_id, outcome=outcome, combined=True)
        self._status("continuous_attempt_completed", signal_id=intent.signal_id, outcome=outcome)
