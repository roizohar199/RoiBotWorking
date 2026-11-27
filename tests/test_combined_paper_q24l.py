from contextlib import ExitStack, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, Mock, patch

import combined_paper_q24l as adapter
from analysis.q24l_kquant.q24l_forward_source import EntryIntent, SourceError, SourceFrame, checksum
from combined_paper import SCALPING_PAGE
from paper_strategy_handoff import PAPER_ACCOUNT_KEY_FIELD, paper_account_key
from position_guard import AccountView
from post_entry_verification import PositionEvidence
from q24l_paper import MNQ_RESEARCH_SOURCE, LimitIntent, PaperAttempt, PaperOrder, Q24LPaperError, paper_binding
from q24l_paper_snapshot import PaperOrderSnapshot, prove_closed, prove_protection


CLOSE = 1795107600
OPTICAL_BOUNDS = (100, 120, 800, 680)
PACKET = EntryIntent(CLOSE, CLOSE + 60, "LONG", 110000, 4, 110004, 410, 80, CLOSE + 120, CLOSE - 60, CLOSE)


class NotReady(RuntimeError):
    pass


class CombinedQ24LTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.profile = SimpleNamespace(page="https://www.tradingview.com/chart/PaperFixture/",
                                       layout=adapter.SCALPING_LAYOUT, account="Exact Paper Fixture",
                                       contract="NQZ2026", paper_clock_offset=timezone.utc)
        self.now = CLOSE - 1
        self.frame = SourceFrame(CLOSE - 120, CLOSE - 60, CLOSE - 60, None)
        self.reader = Mock()
        self.reader._signal_data.return_value = {
            "signal_chart_bounds": {adapter.Q24L_OPTICAL_PROFILE: OPTICAL_BOUNDS},
            "signal_chart_reasons": {},
        }
        self.baseline = SimpleNamespace(account=self.profile.account, contract=self.profile.contract, window_id=42,
                                        observed_at=self.utc(CLOSE), order_ids=frozenset())
        self.broker = Mock()
        self.broker.not_ready = NotReady
        self.broker.baseline.return_value = self.baseline
        self.broker.pending_ids.return_value = None
        self.native = stack.enter_context(patch.object(adapter, "NativeBroker", return_value=self.broker))
        stack.enter_context(patch.object(adapter, "WindowsAccountReader", return_value=self.reader))
        self.read = stack.enter_context(patch.object(adapter, "read_uia_frame", side_effect=lambda *_a, **_kw: self.frame))
        stack.enter_context(patch.object(adapter, "time", SimpleNamespace(time=lambda: self.now, sleep=time.sleep,
                                                                          monotonic=time.monotonic)))
        stack.enter_context(patch.object(adapter, "LOGS", self.root))
        stack.enter_context(patch.object(adapter, "LEGACY_POSITION_STATE_PATH", self.root / "legacy_state.json"))
        stack.enter_context(patch.dict(sys.modules, {"uiautomation": SimpleNamespace(
            UIAutomationInitializerInThread=nullcontext,
        )}))
        binding = f"{self.profile.page}|{self.profile.account}|{self.profile.contract}"
        self.ledger = adapter.PaperJournal(self.root, binding)

    @staticmethod
    def utc(moment):
        return datetime.fromtimestamp(moment, timezone.utc)

    def await_condition(self, predicate):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Combined Q24L worker did not reach the expected state")

    def use_micro_binding(self):
        self.profile.page = SCALPING_PAGE
        self.profile.contract = self.baseline.contract = "MNQZ2026"
        self.ledger = adapter.PaperJournal(
            self.root, f"{self.profile.page}|{self.profile.account}|{self.profile.contract}")
        return replace(PACKET, source=MNQ_RESEARCH_SOURCE, ticker="CME_MINI:MNQZ2026")

    def publish(self, worker, packet=PACKET):
        self.await_condition(lambda: worker.source_ready)
        self.frame = SourceFrame(packet.epoch, packet.emitted_at, packet.closed_at, packet)
        self.now = CLOSE + 1
        self.await_condition(lambda: worker.candidate() == packet)

    def source_words(self, profile, _bounds=OPTICAL_BOUNDS):
        frame = self.frame
        packet = frame.intent
        fields = (0,) * 8 if packet is None else (
            1 if packet.side == "LONG" else 2, packet.expires_at, packet.close_ticks,
            packet.cap_distance_ticks, packet.limit_ticks, packet.tp_ticks, packet.sl_ticks, packet.cutoff_at,
        )
        words = (profile.schema, frame.epoch, frame.heartbeat, frame.bar_closed_at, *fields)
        return (*words, checksum(words))

    def save_pending(self, intent, packet=PACKET):
        state = {"status": "pending", "intent": asdict(intent),
                 "source": packet.source, "source_ticker": packet.ticker, "cutoff_at": packet.cutoff_at,
                 "submitted_at": CLOSE + 1, "baseline_time": self.baseline.observed_at.timestamp(),
                 "window_id": self.baseline.window_id, "baseline_ids": [], "entry_order_id": None,
                 "cancel_requested_at": None, PAPER_ACCOUNT_KEY_FIELD: paper_account_key(self.profile.account)}
        self.ledger.save(state)
        return state

    def verify_no_fill(self, state, baseline, *, cutoff=None):
        self.assertIs(baseline, self.baseline)
        self.assertEqual(state, self.ledger.state())
        self.ledger.save({**state, "status": "terminal", "outcome": "NO_FILL_TERMINAL"})
        return "NO_FILL_TERMINAL"

    def execute_current_packet(self, packet=PACKET):
        self.frame = SourceFrame(packet.epoch, packet.emitted_at, packet.closed_at, packet)
        self.now = CLOSE + 1
        worker = adapter.CombinedQ24L(self.profile, dry=False)

        def real_attempt(*args, **kwargs):
            return PaperAttempt(*args, **kwargs, wall=lambda: self.now)

        with patch.object(adapter, "PaperAttempt", side_effect=real_attempt):
            worker._execute(packet, self.reader, self.broker, self.ledger)
        return worker.status()

    def test_dry_reads_source_without_reserving_and_consumption_is_by_id(self):
        with patch.object(adapter, "PaperAttempt") as attempt, adapter.CombinedQ24L(self.profile, dry=True) as worker:
            self.publish(worker)
            self.assertFalse(worker.reserve(PACKET))
            self.assertFalse(worker.busy)
            self.assertTrue(worker.consume(PACKET))
            self.assertFalse(worker.consume(PACKET))
            self.assertIsNone(worker.candidate())
            self.now += 75
            self.assertFalse(worker.source_ready)
        self.assertFalse(worker._thread.is_alive())
        self.reader.close.assert_called_once_with()
        self.broker.baseline.assert_not_called()
        attempt.assert_not_called()
        self.assertTrue(self.read.call_args.kwargs["scalping_layout"])

    def test_mnq_observation_binds_exact_dated_source_and_uses_micro_tick_value(self):
        packet = self.use_micro_binding()
        with adapter.CombinedQ24L(self.profile, dry=True) as worker:
            self.publish(worker, packet)
            self.assertFalse(worker.reserve(packet))
            self.assertTrue(worker.consume(packet))
        binding = adapter.WindowsAccountReader.call_args.args[0]["position_guard"]
        self.assertEqual(binding["chart_description"], "Chart for CME_MINI:MNQZ2026, 1 minute")
        self.assertEqual(binding["chart_name"], "Chart #1")
        self.assertEqual(binding["q24l_controlling_contract"], "MNQZ2026")
        self.assertTrue(binding["paper_only"])
        source = self.read.call_args.kwargs["profile"]
        self.assertEqual((source.name, source.ticker, source.schema, source.prefix),
                         (packet.source, packet.ticker, 2402, "Q24LMNQV1_MNQZ2026"))
        path, = self.root.glob("*_q24l-paper_*.jsonl")
        session = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual((session["point_value_usd"], session["tick_value_usd"]), (2, "0.50"))
        self.assertEqual((session["execution_contract"], session["signal_symbol"]), ("MNQZ2026", packet.ticker))
        self.broker.submit.assert_not_called()

    def test_optical_words_use_native_packet_and_source_identity_for_both_instruments(self):
        micro_packet = replace(PACKET, source=MNQ_RESEARCH_SOURCE, ticker="CME_MINI:MNQZ2026")
        for contract, packet in (("NQZ2026", PACKET), ("MNQZ2026", micro_packet)):
            with self.subTest(contract=contract):
                self.profile.contract = contract
                self.now = CLOSE + 1
                self.frame = SourceFrame(packet.epoch, packet.emitted_at, packet.closed_at, packet)
                capture = Mock(side_effect=self.source_words)
                worker = adapter.CombinedQ24L(self.profile, dry=True, source_words=capture)
                self.assertEqual(worker._read(self.reader, self.broker), self.frame)
                capture.assert_called_once_with(worker._source_profile, OPTICAL_BOUNDS)
                self.assertEqual(capture.call_args.args[0].ticker, packet.ticker)
        self.assertEqual(self.broker.snapshot._account_view.call_count, 4)
        self.read.assert_not_called()
        self.broker.submit.assert_not_called()

    def test_optical_worker_scopes_read_only_capture_to_exact_chart_one(self):
        packet = self.use_micro_binding()
        with adapter.CombinedQ24L(self.profile, dry=True, source_words=self.source_words) as worker:
            self.publish(worker, packet)
        signal_binding, = adapter.WindowsAccountReader.call_args.args[0]["signal_sources"]
        self.assertEqual(signal_binding["position_guard"], {
            "chart_name": "Chart #1", "chart_description": "Chart for CME_MINI:MNQZ2026, 1 minute",
        })
        self.read.assert_not_called()

    def test_optical_worker_cannot_grab_an_unverified_chart(self):
        self.reader._signal_data.return_value["signal_chart_bounds"][adapter.Q24L_OPTICAL_PROFILE] = None
        capture = Mock()
        worker = adapter.CombinedQ24L(self.profile, dry=True, source_words=capture)
        with self.assertRaisesRegex(SourceError, "optical chart unverified"):
            worker._read(self.reader, self.broker)
        capture.assert_not_called()
        self.read.assert_not_called()

    def test_optical_worker_recovers_from_uia_error_without_replaying_signal(self):
        failure = Event()

        def account_view():
            if failure.is_set():
                raise adapter.COMError(-2147220991, 'UIA event failure', (None, None, None, 0, None))

        self.broker.snapshot._account_view.side_effect = account_view
        with adapter.CombinedQ24L(self.profile, dry=True, source_words=self.source_words) as worker:
            self.publish(worker)
            worker.status()
            failure.set()
            self.now = CLOSE + 2
            self.await_condition(lambda: worker.candidate() is None)
            self.assertFalse(worker.source_ready)
            self.assertIsNone(self.reader.window)
            self.await_condition(lambda: any(event['event'] == 'source_unavailable' and not event['fatal']
                                             for event in worker.status()))
            failure.clear()
            self.now = CLOSE + 3
            self.await_condition(lambda: worker.source_ready)
            self.assertIsNone(worker.candidate())
            self.assertFalse(any(event['fatal'] for event in worker.status()))
            self.broker.submit.assert_not_called()

    def test_unavailable_or_corrupt_optical_source_does_not_fall_back_to_a_different_authority(self):
        self.now = CLOSE + 1
        self.frame = SourceFrame(PACKET.epoch, PACKET.emitted_at, PACKET.closed_at, PACKET)
        words = self.source_words(adapter.scalping_source(self.profile.contract))
        capture = Mock(side_effect=[None, (*words[:-1], words[-1] + 1)])
        worker = adapter.CombinedQ24L(self.profile, dry=True, source_words=capture)
        with self.assertRaisesRegex(SourceError, "slot is unavailable"):
            worker._read(self.reader, self.broker)
        with self.assertRaisesRegex(SourceError, "checksum failed"):
            worker._read(self.reader, self.broker)
        self.read.assert_not_called()

    def test_optical_source_is_recaptured_at_native_dispatch(self):
        self.now = CLOSE + 1
        self.frame = SourceFrame(PACKET.epoch, PACKET.emitted_at, PACKET.closed_at, PACKET)
        capture = Mock(side_effect=self.source_words)
        worker = adapter.CombinedQ24L(self.profile, dry=False, source_words=capture)

        def probe(intent, fresh_signal, **_kwargs):
            self.assertTrue(fresh_signal(intent))
            self.frame = replace(self.frame, intent=None)
            self.assertFalse(fresh_signal(intent))
            return "ENTRY_NOT_DISPATCHED"

        with patch.object(adapter, "PaperAttempt") as attempt:
            attempt.return_value.start.side_effect = probe
            worker._execute(PACKET, self.reader, self.broker, self.ledger)
            attempt.return_value.start.assert_called_once()
        self.assertGreaterEqual(capture.call_count, 2)
        self.read.assert_not_called()
        self.assertIsNone(self.ledger.state())

    def test_mnq_execution_accepts_only_its_dated_source_and_commits_native_attempt(self):
        packet = self.use_micro_binding()
        with self.assertRaisesRegex(Q24LPaperError, "GENUINE_Q24L_SOURCE_CUTOFF_REQUIRED"):
            self.execute_current_packet(PACKET)
        self.broker.submit.assert_not_called()

        def submit(intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            self.assertEqual(intent.signal_id, packet.signal_id)
            before_dispatch()
            self.now = CLOSE + 60
            return "SUBMITTED"

        self.broker.submit.side_effect = submit
        self.broker.find_parent.return_value = PaperOrder(
            "1001", self.profile.contract, "buy", 1, "limit", "expired", self.utc(CLOSE + 1),
            limit_price=Decimal("27501.00"), closing_time=self.utc(CLOSE + 60))
        self.broker.clean_flat.return_value = True
        self.execute_current_packet(packet)
        self.assertEqual(self.ledger.state()["outcome"], "NO_FILL_TERMINAL")
        self.assertEqual(self.ledger.state()["source_ticker"], packet.ticker)
        self.broker.submit.assert_called_once()

    def test_mnq_price_improvement_reanchors_exact_exits_and_scores_micro_dollars(self):
        packet = self.use_micro_binding()
        contract = self.profile.contract
        placed = self.utc(CLOSE + 1)
        closed_at = self.utc(CLOSE + 4)
        cap, fill, fee = Decimal("27501.00"), Decimal("27500.75"), Decimal("1.55")
        parent = PaperOrder("1001", contract, "buy", 1, "limit", "filled", placed,
                            limit_price=cap, fill_price=fill, closing_time=placed, commission_usd=fee)
        target = PaperOrder("1002", contract, "sell", 1, "take profit", "working", placed,
                            limit_price=Decimal("27603.25"))
        stop = PaperOrder("1003", contract, "sell", 1, "stop loss", "working", placed,
                          stop_price=Decimal("27480.75"))
        ids = (target.order_id, stop.order_id)
        self.broker.pending_ids.return_value = ids

        def snapshot(source, *orders):
            return PaperOrderSnapshot(self.profile.account, contract, self.baseline.window_id, closed_at,
                                      source, orders)

        def protection(target, stop):
            position = PositionEvidence(contract, "buy", 1, fill, target.limit_price, stop.stop_price)
            view = AccountView(CLOSE + 2, self.profile.account, "Paper Trading", "open",
                               working_orders=2, foreground=True, page_ok=True, account_type="paper",
                               position_evidence=(position,))
            return prove_protection(self.baseline, parent, view, snapshot("orders", target, stop),
                                    side="buy", cap=cap, expected_child_ids=ids)

        initial = protection(replace(target, limit_price=Decimal("27603.50")),
                             replace(stop, stop_price=Decimal("27481.00")))
        self.broker.prove.side_effect = (initial, protection(target, stop))
        self.broker.find_parent.return_value = parent
        exited = replace(target, status="filled", fill_price=target.limit_price,
                         closing_time=closed_at, commission_usd=fee)
        cancelled = replace(stop, status="cancelled", closing_time=closed_at)
        self.broker.closed.return_value = prove_closed(self.baseline, parent,
            snapshot("history", parent, exited, cancelled), side="buy", cap=cap, expected_child_ids=ids)

        def submit(_intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            before_dispatch()
            self.now = CLOSE + 4
            return "SUBMITTED"

        self.broker.submit.side_effect = submit
        self.execute_current_packet(packet)
        self.broker.amend.assert_called_once_with(initial)
        rows = [json.loads(line) for line in self.ledger.path.read_text(encoding="utf-8").splitlines()]
        protected, = [row for row in rows if row["event"] == "fill_relative_bracket_verified"]
        self.assertEqual((protected["take_profit"], protected["stop_loss"], protected["actual_tp_ticks"],
                          protected["actual_sl_ticks"]), ("27603.25", "27480.75", 410, 80))
        terminal, = [row for row in rows if row["event"] == "attempt_terminal"]
        self.assertEqual((terminal["outcome"], terminal["net_usd"]), ("FILLED_CLOSED", "201.90"))

    def test_mnq_automatic_recovery_verifies_saved_exact_source(self):
        packet = self.use_micro_binding()
        state = self.save_pending(LimitIntent.from_source(packet), packet)
        self.broker.recover_baseline.return_value = self.baseline
        with patch.object(adapter, "PaperAttempt") as attempt:
            attempt.return_value.reconcile.side_effect = self.verify_no_fill
            with adapter.CombinedQ24L(self.profile, dry=False) as worker:
                self.await_condition(lambda: worker.source_ready)
        self.broker.recover_baseline.assert_called_once_with(state)
        self.assertEqual(attempt.call_args.kwargs["research_contract"], "MNQZ2026")
        self.assertEqual(self.ledger.state()["outcome"], "NO_FILL_TERMINAL")
        self.broker.submit.assert_not_called()

    def test_mnq_combined_binding_does_not_widen_isolated_research_or_accept_other_layouts(self):
        self.use_micro_binding()
        for change in ({"page": "https://www.tradingview.com/chart/Other/"},
                       {"layout": "Q24L MNQ Research"}, {"contract": "MNQ1!"},
                       {"contract": "NQZ2026"}, {"mnq_research": True}):
            with self.subTest(change=change), self.assertRaises(Q24LPaperError):
                paper_binding(SimpleNamespace(**(vars(self.profile) | change)), combined_mnq=True)
        with self.assertRaisesRegex(Q24LPaperError, "ISOLATED_RESEARCH_LAYOUT"):
            paper_binding(SimpleNamespace(**vars(self.profile), mnq_research=True))

    def test_focus_restore_holds_source_until_next_verified_read_without_replaying_intent(self):
        entered, release = Event(), Event()

        def restore(reader, snapshot, *, cancelled):
            self.assertIs(reader, self.reader)
            self.assertIs(snapshot, self.broker.snapshot)
            self.assertFalse(cancelled())
            entered.set()
            release.wait(3)
            return "source_ready"

        with patch.object(adapter, "restore_q24l_focus", side_effect=restore) as focus, \
                patch.object(adapter, "close_ib3c_owned_dock", return_value="closed_verified") as dock, \
                adapter.CombinedQ24L(self.profile, dry=False) as worker:
            self.publish(worker)
            worker.request_focus_restore(close_owned_dock=True)
            try:
                self.assertTrue(entered.wait(3))
                self.assertTrue(worker.busy)
                self.assertFalse(worker.source_ready)
                self.assertIsNone(worker.candidate())
                self.assertFalse(worker.reserve(PACKET))
            finally:
                release.set()
            self.await_condition(lambda: worker.source_ready)
            self.assertIsNone(worker.candidate())
            outcomes = [(event["event"], event.get("outcome")) for event in worker.status()]
            self.assertLess(outcomes.index(("ib3c_dock_cleanup", "closed_verified")),
                            outcomes.index(("focus_restore", "source_ready")))
        self.assertEqual(focus.call_count, 1)
        self.assertEqual(dock.call_count, 1)

    def test_reserve_sets_busy_atomically_and_clean_terminal_releases_it(self):
        entered, release = Event(), Event()

        def finish(intent, fresh, *, within_admission_window, baseline, source_fields):
            self.assertTrue(within_admission_window())
            self.assertTrue(fresh(intent))
            self.assertEqual(source_fields["cutoff_at"], PACKET.cutoff_at)
            self.assertIs(baseline, self.baseline)
            entered.set()
            release.wait(3)
            self.ledger.save({"status": "terminal", "outcome": "FILLED_CLOSED",
                              "intent": {"signal_id": intent.signal_id, "closed_at": intent.closed_at}})
            return "FILLED_CLOSED"

        with patch.object(adapter, "PaperAttempt") as attempt, adapter.CombinedQ24L(self.profile, dry=False) as worker:
            attempt.return_value.start.side_effect = finish
            self.publish(worker)
            self.assertTrue(worker.reserve(PACKET))
            try:
                self.assertTrue(worker.busy)
                self.assertFalse(worker.source_ready)
                self.assertFalse(worker.reserve(PACKET))
                self.assertTrue(entered.wait(3))
            finally:
                release.set()
            self.await_condition(lambda: not worker.busy)
            statuses = worker.status()
            self.assertTrue(any(s["event"] == "continuous_attempt_completed" and s["outcome"] == "FILLED_CLOSED"
                                and not s["fatal"] for s in statuses))
        self.assertTrue(self.native.call_args.args[1].native_gtd)
        self.assertTrue(self.native.call_args.args[1].open_ticket_on_demand)
        self.assertTrue(attempt.call_args.kwargs["close_at_source_cutoff"])
        self.broker.baseline.assert_called_once_with()

    def test_retry_of_unsent_ticket_commits_once_after_fresh_flat_baseline(self):
        refreshed = SimpleNamespace(**vars(self.baseline))
        refreshed.observed_at = self.utc(CLOSE + 1)
        self.broker.baseline.side_effect = [self.baseline, refreshed]
        committed = []

        def submit(intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            self.assertIsNone(self.ledger.state())
            if self.broker.submit.call_count == 1:
                return "TICKET_FIELDS_UNVERIFIED"
            before_dispatch()
            committed.append(intent)
            self.assertEqual(self.ledger.state()["baseline_time"], CLOSE + 1)
            self.now = CLOSE + 60
            return "SUBMITTED"

        self.broker.submit.side_effect = submit
        self.broker.find_parent.return_value = PaperOrder(
            "1001", self.profile.contract, "buy", 1, "limit", "expired", self.utc(CLOSE + 1),
            limit_price=Decimal("27501.00"), closing_time=self.utc(CLOSE + 60))
        self.broker.clean_flat.return_value = True

        events = self.execute_current_packet()

        self.assertEqual(len(committed), 1)
        self.assertEqual(self.broker.submit.call_count, 2)
        self.assertEqual(self.broker.baseline.call_count, 2)
        self.assertIs(self.broker.find_parent.call_args.args[1], refreshed)
        self.assertEqual(self.ledger.state()["outcome"], "NO_FILL_TERMINAL")
        rows = [json.loads(line) for line in self.ledger.path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["event"] for row in rows].count("limit_dispatch_committed"), 1)
        self.assertEqual([event["event"] for event in events].count("combined_pre_dispatch_retry_started"), 1)

    def test_retry_stops_at_one_when_ticket_remains_unsent(self):
        self.broker.submit.return_value = "TICKET_FIELDS_UNVERIFIED"

        events = self.execute_current_packet()

        self.assertEqual(self.broker.submit.call_count, 2)
        self.assertEqual(self.broker.baseline.call_count, 2)
        self.broker.find_parent.assert_not_called()
        self.assertIsNone(self.ledger.state())
        self.assertEqual(events[-1]["outcome"], "ENTRY_NOT_DISPATCHED")

    def test_retry_refuses_changed_order_inventory_even_if_account_is_flat(self):
        refreshed = SimpleNamespace(**vars(self.baseline))
        refreshed.order_ids = frozenset({"1001"})
        self.broker.baseline.side_effect = [self.baseline, refreshed]
        self.broker.submit.return_value = "TICKET_FIELDS_UNVERIFIED"

        events = self.execute_current_packet()

        self.broker.submit.assert_called_once()
        self.assertEqual(self.broker.baseline.call_count, 2)
        self.assertIsNone(self.ledger.state())
        self.assertEqual(events[0]["reason"], "COMBINED_Q24L_RETRY_BASELINE_CHANGED")

    def test_retry_refuses_dispatch_if_freshness_expires_during_ticket_staging(self):
        def submit(_intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            if self.broker.submit.call_count == 2:
                self.now = CLOSE + adapter.MAX_ENTRY_AGE + 1
                with self.assertRaisesRegex(Q24LPaperError, "Q24L_DISPATCH_WINDOW_CLOSED"):
                    before_dispatch()
            return "TICKET_FIELDS_UNVERIFIED"

        self.broker.submit.side_effect = submit

        events = self.execute_current_packet()

        self.assertEqual(self.broker.submit.call_count, 2)
        self.broker.find_parent.assert_not_called()
        self.assertIsNone(self.ledger.state())
        self.assertEqual(events[-1]["outcome"], "ENTRY_NOT_DISPATCHED")

    def test_uncertain_result_retains_pending_owner_and_fails_closed(self):
        def unverified(intent, *_args, **_kwargs):
            self.ledger.save({"status": "pending", "intent": {"signal_id": intent.signal_id},
                              PAPER_ACCOUNT_KEY_FIELD: paper_account_key(self.profile.account)})
            return "NATIVE_STATE_UNRESOLVED"

        with patch.object(adapter, "PaperAttempt") as attempt, adapter.CombinedQ24L(self.profile, dry=False) as worker:
            attempt.return_value.start.side_effect = unverified
            self.publish(worker)
            self.assertTrue(worker.reserve(PACKET))
            self.assertTrue(worker._finished.wait(4))
            self.assertTrue(worker.busy)
            self.assertFalse(worker.source_ready)
            self.assertIsNone(worker.candidate())
            self.assertTrue(any(s["fatal"] and s.get("outcome") == "NATIVE_STATE_UNRESOLVED" for s in worker.status()))
        self.assertEqual(self.ledger.state()["status"], "pending")
        with self.assertRaisesRegex(Q24LPaperError, "Q24L_PAPER_RESERVATION_UNRESOLVED"):
            with adapter.CombinedQ24L(self.profile, dry=False):
                self.fail("Pending native ownership must block a replacement runner")

    def test_uncertain_send_reconciles_same_attempt_once_without_resubmitting(self):
        def unverified(intent, *_args, **_kwargs):
            self.save_pending(intent)
            return "NATIVE_STATE_UNRESOLVED"

        with patch.object(adapter, "PaperAttempt") as attempt, adapter.CombinedQ24L(self.profile, dry=False) as worker:
            attempt.return_value.start.side_effect = unverified
            attempt.return_value.reconcile.side_effect = self.verify_no_fill
            self.publish(worker)
            self.assertTrue(worker.reserve(PACKET))
            self.await_condition(lambda: not worker.busy)
            statuses = worker.status()
            self.assertTrue(any(s["event"] == "automatic_recovery_result" and s["outcome"] == "NO_FILL_TERMINAL"
                                for s in statuses))
        attempt.return_value.start.assert_called_once()
        attempt.return_value.reconcile.assert_called_once_with(ANY, self.baseline, cutoff=PACKET.cutoff_at)
        self.broker.submit.assert_not_called()
        self.assertEqual(self.ledger.state()["status"], "terminal")

    def test_combined_start_reconciles_only_its_saved_attempt_before_listening(self):
        state = self.save_pending(LimitIntent.from_source(PACKET))
        self.broker.recover_baseline.return_value = self.baseline
        with patch.object(adapter, "PaperAttempt") as attempt:
            attempt.return_value.reconcile.side_effect = self.verify_no_fill
            with adapter.CombinedQ24L(self.profile, dry=False) as worker:
                self.assertEqual(self.ledger.state()["status"], "terminal")
                self.await_condition(lambda: worker.source_ready)
        self.broker.recover_baseline.assert_called_once_with(state)
        attempt.return_value.reconcile.assert_called_once_with(state, self.baseline)
        attempt.return_value.start.assert_not_called()
        self.broker.submit.assert_not_called()

    def test_start_recovery_cannot_bypass_another_same_account_reservation(self):
        state = self.save_pending(LimitIntent.from_source(PACKET))
        other = adapter.PaperJournal(self.root, "other-layout")
        other.save(state)
        with patch.object(adapter, "PaperAttempt") as attempt:
            with self.assertRaisesRegex(Q24LPaperError, "Q24L_PAPER_RESERVATION_UNRESOLVED"):
                with adapter.CombinedQ24L(self.profile, dry=False):
                    self.fail("Ambiguous Paper ownership must block recovery")
        attempt.assert_not_called()
        self.broker.recover_baseline.assert_not_called()
        self.assertEqual(self.ledger.state(), state)

    def test_stop_reuses_owned_parent_cancel_recovery_and_joins(self):
        submitted, cancelled = Event(), Event()

        def submit(_intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            before_dispatch()
            self.assertEqual(self.ledger.state()["status"], "pending")
            submitted.set()
            return "SUBMITTED"

        def parent(*_args):
            return PaperOrder("1001", self.profile.contract, "buy", 1, "limit",
                              "cancelled" if cancelled.is_set() else "working", self.utc(CLOSE + 1),
                              limit_price=Decimal("27501.00"),
                              closing_time=self.utc(CLOSE + 1) if cancelled.is_set() else None)

        def cancel(_parent, *, before_cancel):
            before_cancel()
            cancelled.set()
            return "CANCEL_SUBMITTED"

        self.broker.submit.side_effect = submit
        self.broker.find_parent.side_effect = parent
        self.broker.cancel.side_effect = cancel
        self.broker.clean_flat.return_value = True

        def real_attempt(*args, **kwargs):
            return PaperAttempt(*args, **kwargs, wall=lambda: self.now)

        with patch.object(adapter, "PaperAttempt", side_effect=real_attempt):
            with adapter.CombinedQ24L(self.profile, dry=False) as worker:
                self.publish(worker)
                self.assertTrue(worker.reserve(PACKET))
                self.assertTrue(submitted.wait(3))
        self.assertFalse(worker._thread.is_alive())
        self.assertFalse(worker.reserve(PACKET))
        self.assertTrue(cancelled.is_set(), worker.status())
        self.broker.cancel.assert_called_once()
        self.assertEqual(self.ledger.state()["outcome"], "NO_FILL_TERMINAL")
        path, = self.root.glob("*_q24l-paper_*.jsonl")
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        cancellation, = [row for row in rows if row["event"] == "cancel_dispatch_committed"]
        self.assertEqual(cancellation["reason"], "operator_interruption")

    def test_stop_during_flat_proof_cannot_submit_the_reserved_packet(self):
        worker = adapter.CombinedQ24L(self.profile, dry=False)
        entered = Event()

        def baseline():
            entered.set()
            self.assertTrue(worker._stop.wait(3))
            return self.baseline

        self.broker.baseline.side_effect = baseline
        with patch.object(adapter, "PaperAttempt") as attempt, worker:
            self.publish(worker)
            self.assertTrue(worker.reserve(PACKET))
            self.assertTrue(entered.wait(3))
        self.assertFalse(worker._thread.is_alive())
        self.assertIsNone(self.ledger.state())
        attempt.assert_not_called()


if __name__ == "__main__":
    unittest.main()
