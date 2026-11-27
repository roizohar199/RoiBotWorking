from dataclasses import replace
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

import q24l_paper
from post_entry_verification import PositionEvidence, WorkingOrderEvidence, verify_post_entry
from q24l_paper import (GENUINE_SOURCE, MECHANICAL_SOURCE, SOURCE_TICKER, LimitIntent, PaperAttempt,
                        PaperJournal, Q24LPaperError, paper_binding)
from q24l_paper_cutoff import CLOSE_SUBMITTED, PaperCutoffAttempt, PaperCutoffClosure
from q24l_paper_snapshot import PaperBaseline, PaperClosedTrade, PaperForegroundRequired, PaperOrder, SnapshotUnverified
from q24l_paper_ticket import PostCommitRefusal


ANCHOR = 1795091700


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc)


class Clock:
    def __init__(self):
        self.now = ANCHOR + 1

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Ledger:
    def __init__(self):
        self.events = []
        self.current = None

    def record(self, event, **fields):
        self.events.append((event, fields))

    def state(self):
        return self.current

    def save(self, state):
        self.current = dict(state)


def parent(status, *, side="buy", cap="27508.00", fill=None, at=None):
    return PaperOrder("1001", "NQZ2026", side, 1, "limit", status, utc(ANCHOR + 1),
                      limit_price=Decimal(cap), fill_price=Decimal(fill) if fill else None,
                      closing_time=utc(at) if at else None)


class Broker:
    not_ready = SnapshotUnverified

    def __init__(self, clock):
        self.clock = clock
        self.order = parent("working")
        self.submit_calls = 0
        self.cancel_calls = []
        self.amend_calls = 0
        self.amended = False
        self.protection = None
        self.closure = None
        self.disappear = False
        self.cutoff_calls = []
        self.cutoff_reads = []
        self.cutoff_exit = None
        self.on_cutoff_commit = None

    def baseline(self):
        return PaperBaseline("paper", "NQZ2026", 4, utc(ANCHOR - 2), frozenset(("1",)))

    def pending_ids(self):
        return None

    def submit(self, intent, *, admission, before_dispatch):
        if not admission():
            return "SOURCE_UNAVAILABLE"
        before_dispatch()
        self.submit_calls += 1
        return "SUBMITTED"

    def find_parent(self, intent, baseline, submitted_at, order_id):
        if self.disappear and self.clock() >= intent.expires_at:
            return None
        return self.order

    def clean_flat(self):
        return True

    def cancel(self, order, *, before_cancel):
        before_cancel()
        self.cancel_calls.append((order.order_id, self.clock()))
        self.order = parent("cancelled", at=self.clock())
        return "CANCEL_SUBMITTED"

    def prove(self, intent, baseline, order, *, child_ids):
        position, target, stop = self.protection
        if self.amended:
            self.asserted_child_ids = child_ids
            position = PositionEvidence("NQZ2026", "buy", 1, Decimal("27500"),
                                        Decimal("27602.50"), Decimal("27480"))
            target = WorkingOrderEvidence("NQZ2026", "sell", 1, "take profit", "working",
                                          "2001", limit_price=position.take_profit)
            stop = WorkingOrderEvidence("NQZ2026", "sell", 1, "stop loss", "working",
                                        "2002", stop_price=position.stop_loss)
        return verify_post_entry((position,), (target, stop), contract="NQZ2026", side="buy",
                                 broker="Paper Trading", expected_tp_ticks=410, expected_sl_ticks=80)

    def amend(self, proof):
        self.amend_calls += 1
        self.amended = True
        return "SUBMITTED"

    def closed(self, intent, baseline, order, child_ids):
        return self.closure

    def close_at_cutoff(self, baseline, order, *, child_ids, cutoff_at, before_close):
        self.cutoff_calls.append(self.clock())
        moment = utc(self.clock())
        receipt = PaperCutoffAttempt(baseline.account, baseline.contract, baseline.window_id,
                                     order.order_id, child_ids, frozenset((order.order_id, *child_ids, "1")),
                                     moment, moment, cutoff_at)
        before_close(receipt)
        if self.on_cutoff_commit:
            self.on_cutoff_commit(receipt)
        return CLOSE_SUBMITTED

    def reconcile_cutoff(self, baseline, order, receipt):
        self.cutoff_reads.append(receipt)
        if self.cutoff_exit is None:
            raise SnapshotUnverified("Waiting for Paper cutoff history")
        closed_at = self.cutoff_exit.closing_time
        target = PaperOrder("2001", order.contract, "sell", 1, "take profit", "cancelled", order.closing_time,
                            limit_price=Decimal("27602.50"), closing_time=closed_at)
        stop = PaperOrder("2002", order.contract, "sell", 1, "stop loss", "cancelled", order.closing_time,
                          stop_price=Decimal("27480"), closing_time=closed_at)
        return PaperCutoffClosure(order, self.cutoff_exit, (target, stop), receipt)


class PaperAttemptTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.broker = Broker(self.clock)
        self.ledger = Ledger()
        self.attempt = PaperAttempt(self.broker, self.ledger, wall=self.clock, pause=self.clock.advance)
        self.intent = LimitIntent("Q24L-2026-11-19", ANCHOR, ANCHOR + 60, "LONG", 110000, 32, 110032)
        self.source = {"source": "Q24L_U30_PAPER_V1", "cutoff_at": ANCHOR + 1800}

    def run_attempt(self):
        return self.attempt.start(self.intent, lambda _intent: True, source_fields=self.source)

    def prepare_fill(self, epoch):
        filled = parent("filled", fill="27500", at=epoch)
        self.broker.order = filled
        self.broker.protection = (
            PositionEvidence("NQZ2026", "buy", 1, Decimal("27500"),
                             Decimal("27610.50"), Decimal("27488")),
            WorkingOrderEvidence("NQZ2026", "sell", 1, "take profit", "working",
                                 "2001", limit_price=Decimal("27610.50")),
            WorkingOrderEvidence("NQZ2026", "sell", 1, "stop loss", "working",
                                 "2002", stop_price=Decimal("27488")),
        )
        target = PaperOrder("2001", "NQZ2026", "sell", 1, "take profit", "filled", utc(epoch),
                            fill_price=Decimal("27602.50"), closing_time=utc(epoch + 20))
        sibling = PaperOrder("2002", "NQZ2026", "sell", 1, "stop loss", "cancelled", utc(epoch),
                             closing_time=utc(epoch + 20))
        self.broker.closure = PaperClosedTrade(filled, target, sibling)

    def test_one_working_limit_is_cancelled_after_next_bar_and_terminal_confirmed(self):
        self.assertEqual(self.run_attempt(), "NO_FILL_TERMINAL")
        self.assertEqual(self.broker.submit_calls, 1)
        self.assertEqual([key for key, _ in self.broker.cancel_calls], ["1001"])
        self.assertGreaterEqual(self.broker.cancel_calls[0][1], self.intent.expires_at)
        self.assertLess(self.broker.cancel_calls[0][1] - self.intent.expires_at, .21)
        self.assertEqual(self.ledger.state()["status"], "terminal")
        self.assertIn("cancel_dispatch_committed", [event for event, _ in self.ledger.events])

    def test_post_commit_refusal_durably_finishes_without_reconciling_or_retrying(self):
        def decline(intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            before_dispatch()
            return PostCommitRefusal.SCOPE_CHANGED

        self.broker.submit = Mock(side_effect=decline)
        self.broker.find_parent = Mock(side_effect=AssertionError("No native invoke to reconcile"))
        with TemporaryDirectory() as folder:
            journal = PaperJournal(folder, "fixture-account", broker_name="Tradovate")
            self.attempt = PaperAttempt(self.broker, journal, broker_name="Tradovate",
                                       wall=self.clock, pause=self.clock.advance)
            self.assertEqual(self.run_attempt(), "NO_DISPATCH_TERMINAL")
            restarted = PaperJournal(folder, "fixture-account", broker_name="Tradovate")
            state = restarted.state()
            self.assertEqual((state["status"], state["outcome"], state["entry_order_id"]),
                             ("terminal", "NO_DISPATCH_TERMINAL", None))
            self.attempt = PaperAttempt(self.broker, restarted, broker_name="Tradovate",
                                       wall=self.clock, pause=self.clock.advance)
            with self.assertRaisesRegex(Q24LPaperError, "ATTEMPT_ALREADY_CONSUMED"):
                self.run_attempt()
        self.broker.submit.assert_called_once()
        self.broker.find_parent.assert_not_called()

    def test_same_text_without_typed_refusal_keeps_the_attempt_pending(self):
        def unknown(intent, *, admission, before_dispatch):
            before_dispatch()
            return PostCommitRefusal.DRAFT_CHANGED.value

        self.broker.submit = Mock(side_effect=unknown)
        self.broker.find_parent = Mock(return_value=None)
        self.assertEqual(self.run_attempt(), "NATIVE_STATE_UNRESOLVED")
        self.assertEqual(self.ledger.state()["status"], "pending")
        self.broker.find_parent.assert_called()

    def test_price_improved_fill_reanchors_both_exact_ids_and_scores_closed_net(self):
        self.prepare_fill(ANCHOR + 3)
        self.assertEqual(self.run_attempt(), "FILLED_CLOSED")
        self.assertEqual(self.broker.amend_calls, 1)
        self.assertEqual(self.broker.asserted_child_ids, ["2001", "2002"])
        self.assertFalse(self.broker.cancel_calls)
        verified = next(row for event, row in self.ledger.events if event == "fill_relative_bracket_verified")
        self.assertEqual((verified["actual_tp_ticks"], verified["actual_sl_ticks"]), (410, 80))
        closed = next(row for event, row in self.ledger.events if event == "attempt_terminal")
        self.assertTrue(closed["scorable"])
        self.assertEqual(closed["net_usd"], Decimal("2046.90"))
        self.assertEqual(closed["pnl_basis"], "paper_actual_fills_with_assumed_commission")
        self.assertEqual(closed["exit_order_type"], "take profit")

    def test_late_fill_gets_protected_and_excluded_from_results(self):
        self.prepare_fill(ANCHOR + 60)
        self.assertEqual(self.run_attempt(), "FILLED_CLOSED")
        closed = next(row for event, row in self.ledger.events if event == "attempt_terminal")
        self.assertFalse(closed["scorable"])

    def test_missing_history_keeps_attempt_pending_and_never_retries_entry(self):
        self.broker.disappear = True
        self.assertEqual(self.run_attempt(), "NATIVE_STATE_UNRESOLVED")
        self.assertEqual(self.ledger.state()["status"], "pending")
        with self.assertRaisesRegex(Q24LPaperError, "PREVIOUS_NATIVE"):
            self.run_attempt()
        self.assertEqual(self.broker.submit_calls, 1)
        self.assertEqual(self.broker.cancel_calls, [])

    def test_wrong_cap_and_old_intent_never_dispatch(self):
        wrong = LimitIntent("wrong", ANCHOR, ANCHOR + 60, "SHORT", 110000, 32, 110032)
        with self.assertRaisesRegex(Q24LPaperError, "CAP_MISMATCH"):
            self.attempt.start(wrong, lambda _: True)
        self.clock.advance(20)
        with self.assertRaisesRegex(Q24LPaperError, "OUTSIDE_ENTRY_WINDOW"):
            self.run_attempt()
        self.assertEqual(self.broker.submit_calls, 0)

    def test_admission_window_is_rechecked_at_the_durable_dispatch_boundary(self):
        deadline = self.clock() + 3
        def after_staging(_intent, *, admission, before_dispatch):
            self.assertTrue(admission())
            self.clock.advance(3)
            with self.assertRaisesRegex(Q24LPaperError, "DISPATCH_WINDOW_CLOSED"):
                before_dispatch()
            return "TICKET_PRE_DISPATCH_Q24LPAPERERROR"

        self.broker.submit = after_staging
        self.assertEqual(self.attempt.start(self.intent, lambda _: True, source_fields=self.source,
                                           within_admission_window=lambda: self.clock() < deadline),
                         "ENTRY_NOT_DISPATCHED")
        self.assertIsNone(self.ledger.state())

    def test_explicit_paper_only_binding_is_required(self):
        args = SimpleNamespace(page="https://www.tradingview.com/chart/test123/", layout="Q24L Paper",
                               account="exact-account", contract="NQZ2026")
        self.assertTrue(paper_binding(args)["position_guard"]["paper_only"])
        args.page += "?unbound=true"
        with self.assertRaises(Q24LPaperError):
            paper_binding(args)

    def test_durable_state_reloads_within_same_scope(self):
        with TemporaryDirectory() as folder:
            first = PaperJournal(folder, "page|account|contract")
            first.record("dispatch", limit=Decimal("27508"))
            first.save({"status": "pending", "entry_order_id": "1"})
            second = PaperJournal(folder, "page|account|contract")
            self.assertEqual(second.state()["entry_order_id"], "1")
            self.assertIn('"limit": "27508"', first.path.read_text(encoding="utf-8"))
            self.assertIsNone(PaperJournal(folder, "another-scope").state())

    def prepare_cutoff(self):
        cutoff = ANCHOR + 120
        self.source = {"source": GENUINE_SOURCE, "ticker": SOURCE_TICKER, "cutoff_at": cutoff}
        self.intent = replace(self.intent, signal_id=f"{GENUINE_SOURCE}|{SOURCE_TICKER}|{ANCHOR}")
        self.prepare_fill(ANCHOR + 3)
        self.broker.closure = None
        self.attempt = PaperAttempt(self.broker, self.ledger, close_at_source_cutoff=True,
                                    wall=self.clock, pause=self.clock.advance)
        return cutoff

    def cutoff_exit(self, cutoff):
        return PaperOrder("3001", "NQZ2026", "sell", 1, "market", "filled", utc(cutoff),
                          fill_price=Decimal("27502.50"), closing_time=utc(cutoff + 1))

    def test_opt_in_waits_until_cutoff_and_scores_only_reconciled_native_market_fill(self):
        cutoff = self.prepare_cutoff()

        def native_close(receipt):
            self.assertEqual(self.ledger.state()["cutoff_close_attempt"]["entry_order_id"], "1001")
            self.assertEqual(self.ledger.events[-1][0], "cutoff_close_dispatch_committed")
            self.assertNotIn("account", self.ledger.events[-1][1])
            self.assertEqual(receipt.submitted_at, utc(cutoff))
            self.broker.cutoff_exit = self.cutoff_exit(cutoff)

        self.broker.on_cutoff_commit = native_close
        self.assertEqual(self.run_attempt(), "FILLED_CLOSED")
        self.assertEqual(self.broker.cutoff_calls, [cutoff])
        self.assertEqual(len(self.broker.cutoff_reads), 1)
        self.assertEqual(self.broker.submit_calls, 1)
        stored = self.ledger.state()
        self.assertEqual(stored["status"], "terminal")
        self.assertEqual(stored["cutoff_close_attempt"]["pre_close_order_ids"], ["1", "1001", "2001", "2002"])
        closed = next(row for event, row in self.ledger.events if event == "attempt_terminal")
        self.assertTrue(closed["scorable"])
        self.assertEqual(closed["net_usd"], Decimal("46.90"))
        self.assertEqual(closed["exit_reason"], "strategy_time_cutoff")
        self.assertEqual(closed["exit_order_type"], "market")
        self.assertEqual(closed["cancelled_child_order_ids"], ["2001", "2002"])
        self.assertEqual(closed["cutoff_exit_delay_ms"], 1000)

    def test_cutoff_option_off_keeps_default_protected_result_without_close(self):
        cutoff = self.prepare_cutoff()
        self.attempt = PaperAttempt(self.broker, self.ledger, exit_watch_seconds=cutoff - ANCHOR + 1,
                                    wall=self.clock, pause=self.clock.advance)
        self.assertEqual(self.run_attempt(), "FILLED_PROTECTED")
        self.assertFalse(self.broker.cutoff_calls)
        self.assertNotIn("cutoff_close_attempt", self.ledger.state())

    def test_opt_in_requires_exact_genuine_source_ticker_sig_id_and_cutoff(self):
        cutoff = self.prepare_cutoff()
        source = self.source.copy()
        for changed in ({"source": MECHANICAL_SOURCE}, {"ticker": "CME_MINI:MNQ1!"},
                        {"cutoff_at": cutoff + 1}, {"cutoff_at": ANCHOR}):
            self.source = {**source, **changed}
            with self.assertRaisesRegex(Q24LPaperError, "GENUINE_Q24L_SOURCE_CUTOFF_REQUIRED"):
                self.run_attempt()
        self.source = source
        self.intent = replace(self.intent, signal_id="unrelated")
        with self.assertRaisesRegex(Q24LPaperError, "GENUINE_Q24L_SOURCE_CUTOFF_REQUIRED"):
            self.run_attempt()
        self.assertEqual(self.broker.submit_calls, 0)

    def test_late_cutoff_watch_has_no_native_close(self):
        cutoff = self.prepare_cutoff()

        def late_watch(*_):
            self.clock.now = cutoff + 15

        self.broker.closed = late_watch
        self.assertEqual(self.run_attempt(), "CUTOFF_CLOSE_NOT_VERIFIED")
        self.assertFalse(self.broker.cutoff_calls)
        request = next(row for event, row in self.ledger.events if event == "cutoff_close_request_result")
        self.assertEqual(request["native_result"], "CUTOFF_CLOSE_ACTION_WINDOW_EXPIRED")

    def test_durable_cutoff_after_lost_native_result_reconciles_after_restart_without_reclick(self):
        cutoff = self.prepare_cutoff()
        with TemporaryDirectory() as folder:
            first = PaperJournal(folder, "test-paper")
            self.attempt.journal = first

            def lose_receipt(_):
                raise RuntimeError("Native call may have run")

            self.broker.on_cutoff_commit = lose_receipt
            self.assertEqual(self.run_attempt(), "CUTOFF_CLOSE_RECONCILIATION_REQUIRED")
            self.assertEqual(first.state()["status"], "pending")
            self.assertEqual(self.broker.cutoff_calls, [cutoff])
            self.broker.cutoff_exit = self.cutoff_exit(cutoff)
            reopened = PaperJournal(folder, "test-paper")
            restarted = PaperAttempt(self.broker, reopened, wall=self.clock, pause=self.clock.advance)
            self.assertEqual(restarted.reconcile(reopened.state(), self.broker.baseline()), "FILLED_CLOSED")
            self.assertEqual(self.broker.cutoff_calls, [cutoff])
            self.assertEqual(self.broker.cutoff_reads[-1].submitted_at, utc(cutoff))
            self.assertEqual(reopened.state()["status"], "terminal")

    def test_recover_an_uncommitted_attempt_at_cutoff_does_not_dispatch(self):
        cutoff = self.prepare_cutoff()
        self.attempt.close_at_source_cutoff = False
        self.assertEqual(self.run_attempt(), "FILLED_PROTECTED")
        saved = self.ledger.state()
        saved["source_ticker"] = SOURCE_TICKER
        self.clock.now = cutoff
        recovered = PaperAttempt(self.broker, self.ledger, close_at_source_cutoff=True,
                                 wall=self.clock, pause=self.clock.advance)
        self.assertEqual(recovered.reconcile(saved, self.broker.baseline()), "FILLED_PROTECTED")
        self.assertFalse(self.broker.cutoff_calls)
        self.assertFalse(self.broker.cutoff_reads)

    def test_bracket_exit_that_wins_cutoff_race_is_classified_as_bracket(self):
        cutoff = self.prepare_cutoff()

        def bracket_closes(_):
            target = PaperOrder("2001", "NQZ2026", "sell", 1, "take profit", "filled", utc(ANCHOR + 3),
                                fill_price=Decimal("27602.50"), closing_time=utc(cutoff))
            stop = PaperOrder("2002", "NQZ2026", "sell", 1, "stop loss", "cancelled", utc(ANCHOR + 3),
                              closing_time=utc(cutoff))
            self.broker.closure = PaperClosedTrade(self.broker.order, target, stop)

        self.broker.on_cutoff_commit = bracket_closes
        self.assertEqual(self.run_attempt(), "FILLED_CLOSED")
        closed = next(row for event, row in self.ledger.events if event == "attempt_terminal")
        self.assertEqual(closed["exit_order_type"], "take profit")
        self.assertEqual(closed["cancelled_sibling_order_id"], "2002")
        self.assertFalse(closed["scorable"])


class PaperBackgroundListenerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = q24l_paper.ROOT / "analysis" / "q24l_kquant"
        with patch.object(sys, "path", [str(directory), *sys.path]):
            import q24l_forward_source
        cls.source = q24l_forward_source

    def setUp(self):
        self.clock = Clock()
        self.clock.now = ANCHOR - .1
        self.time = SimpleNamespace(time=self.clock, monotonic=lambda: self.clock() - ANCHOR,
                                    sleep=self.clock.advance)
        self.journal = Ledger()
        self.snapshot = Mock()
        self.snapshot._account_view.side_effect = PaperForegroundRequired("PAPER_WINDOW_NOT_FOREGROUND")
        self.snapshot.read_background_source.side_effect = lambda read_frame: read_frame()
        self.broker = Mock(not_ready=SnapshotUnverified, snapshot=self.snapshot)
        self.broker.baseline.return_value = PaperBaseline("paper", "NQZ2026", 4, utc(ANCHOR - 2), frozenset())
        self.genuine = self.source.EntryIntent(ANCHOR, ANCHOR + 60, "LONG", 110000, 32, 110032,
                                               410, 80, ANCHOR + 120, ANCHOR - 60, ANCHOR)
        self.start = Mock(return_value="GENUINE_ATTEMPT_STARTED")

    def frame(self, _reader, *, now):
        if now >= ANCHOR + 60:
            return self.source.SourceFrame(ANCHOR - 60, ANCHOR + 60, ANCHOR + 60, None)
        return self.source.SourceFrame(ANCHOR - 60, ANCHOR, ANCHOR, self.genuine)

    def listen(self, *, mode="execute", seconds=3, read_frame=None):
        args = SimpleNamespace(mode=mode, exit_watch_seconds=0, seconds=seconds)
        with (patch.object(sys, "path", list(sys.path)), patch.object(q24l_paper, "time", self.time),
              patch.object(self.source, "read_uia_frame", side_effect=read_frame or self.frame),
              patch.object(q24l_paper.PaperAttempt, "start", self.start)):
            return q24l_paper.listen(self.broker, None, self.journal, args)

    def background_events(self):
        return [row for event, row in self.journal.events if event == "source_bar_observed_background"]

    def test_background_journals_one_fresh_signal_and_one_idle_without_any_eligible_reads(self):
        self.assertEqual(self.listen(seconds=63), "SOURCE_NOT_VERIFIED")
        signal, idle = self.background_events()
        self.assertEqual((signal["signal_id"], signal["observation_status"]),
                         (self.genuine.signal_id, "genuine_signal_fresh"))
        self.assertEqual((idle["signal_id"], idle["observation_status"]), (None, "idle"))
        for row in (signal, idle):
            self.assertIs(row["eligible_for_entry"], False)
            self.assertIs(row["eligible_coverage"], False)
        self.assertFalse(any(event == "source_bar_observed" for event, _ in self.journal.events))
        self.start.assert_not_called()
        self.broker.submit.assert_not_called()
        self.broker.cancel.assert_not_called()
        self.broker.close_at_cutoff.assert_not_called()

    def test_foreground_regains_and_rechecks_same_bar_before_dispatch_is_possible(self):
        def scope():
            if self.clock() < ANCHOR + 2:
                raise PaperForegroundRequired("PAPER_WINDOW_NOT_FOREGROUND")
            return SimpleNamespace(position="flat", working_orders=0)

        self.snapshot._account_view.side_effect = scope
        self.assertEqual(self.listen(seconds=5), "GENUINE_ATTEMPT_STARTED")
        self.assertEqual(self.background_events()[0]["signal_id"], self.genuine.signal_id)
        foreground = [row for event, row in self.journal.events if event == "source_bar_observed"]
        self.assertEqual(foreground[0]["signal_id"], self.genuine.signal_id)
        self.start.assert_called_once()
        intent, _ = self.start.call_args.args
        self.assertEqual(intent.signal_id, self.genuine.signal_id)

    def test_generic_scope_failure_or_mechanical_probe_cannot_read_background(self):
        self.snapshot._account_view.side_effect = SnapshotUnverified("PAPER_ACCOUNT_PAGE_OR_FOREGROUND_UNVERIFIED")
        self.assertEqual(self.listen(), "SOURCE_NOT_VERIFIED")
        self.snapshot._account_view.side_effect = PaperForegroundRequired("PAPER_WINDOW_NOT_FOREGROUND")
        self.assertEqual(self.listen(mode="probe"), "SOURCE_NOT_VERIFIED")
        self.snapshot.read_background_source.assert_not_called()
        self.start.assert_not_called()

    def test_stale_genuine_signal_stays_background_and_ineligible(self):
        self.clock.now = ANCHOR + 12
        self.assertEqual(self.listen(), "SOURCE_NOT_VERIFIED")
        stale, = self.background_events()
        self.assertEqual(stale["observation_status"], "genuine_signal_not_fresh")
        self.assertFalse(stale["signal_fresh_at_scan"])
        self.assertFalse(stale["eligible_for_entry"])
        self.start.assert_not_called()

    def test_rejected_capture_contributes_no_journal_evidence(self):
        self.snapshot.read_background_source.side_effect = SnapshotUnverified("PAPER_BACKGROUND_OBSERVATION_SCOPE_CHANGED")
        self.assertEqual(self.listen(), "SOURCE_NOT_VERIFIED")
        self.assertFalse(self.background_events())
        self.start.assert_not_called()


class PaperContinuousListenerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = q24l_paper.ROOT / "analysis" / "q24l_kquant"
        with patch.object(sys, "path", [str(directory), *sys.path]):
            import q24l_forward_source
        cls.source = q24l_forward_source

    def setUp(self):
        self.clock = Clock()
        self.clock.now = ANCHOR - .1
        self.time = SimpleNamespace(time=self.clock, monotonic=lambda: self.clock() - ANCHOR,
                                    sleep=self.clock.advance)
        self.journal = Ledger()
        self.broker = Mock(not_ready=SnapshotUnverified)
        self.broker.baseline.side_effect = lambda: PaperBaseline(
            "paper", "NQZ2026", 4, utc(self.clock()), frozenset((str(self.broker.baseline.call_count),)))
        self.attempt = Mock(interrupted=False)

    def listen(self, *closes, seconds=125, continuous=True):
        def read(_reader, *, now):
            closed = max((stamp for stamp in closes if stamp <= now), default=None)
            if closed is None:
                raise self.source.SourceError("Awaiting new source minute")
            packet = self.source.EntryIntent(closed, closed + 60, "LONG", 110000, 32, 110032,
                                             410, 80, closed + 120, closed - 60, closed)
            return self.source.SourceFrame(packet.epoch, closed, closed, packet)

        args = SimpleNamespace(mode="execute", continuous=continuous, exit_watch_seconds=0, seconds=seconds,
                               close_at_source_cutoff=True)
        with (patch.object(sys, "path", list(sys.path)), patch.object(q24l_paper, "time", self.time),
              patch.object(self.source, "read_uia_frame", side_effect=read),
              patch.object(q24l_paper, "PaperAttempt", return_value=self.attempt)):
            return q24l_paper.listen(self.broker, None, self.journal, args)

    def settle(self, intent, fresh_signal, *, source_fields, baseline, within_admission_window=None):
        self.assertTrue(fresh_signal(intent))
        if within_admission_window is not None:
            self.assertTrue(within_admission_window())
        self.assertEqual(source_fields["cutoff_at"], intent.closed_at + 120)
        self.journal.save({"status": "terminal", "outcome": "NO_FILL_TERMINAL",
                           "intent": {"closed_at": intent.closed_at, "signal_id": intent.signal_id}})
        return "NO_FILL_TERMINAL"

    def test_continuous_refreshes_baselines_and_skips_second_same_day_commit(self):
        tomorrow = ANCHOR + 86400

        def skip_market_break(seconds):
            self.clock.advance(seconds)
            if ANCHOR + 61 < self.clock() < tomorrow - 1:
                self.clock.now = tomorrow - .1

        self.time.sleep = skip_market_break
        self.attempt.start.side_effect = self.settle
        self.assertEqual(self.listen(ANCHOR, ANCHOR + 60, tomorrow, seconds=86403), "CONTINUOUS_WINDOW_COMPLETE")
        calls = self.attempt.start.call_args_list
        self.assertEqual([call.args[0].closed_at for call in calls], [ANCHOR, tomorrow])
        self.assertEqual([call.kwargs["baseline"].order_ids for call in calls], [{"2"}, {"3"}])
        skipped, = [row for event, row in self.journal.events if event == "continuous_signal_skipped"]
        self.assertEqual(skipped["reason"], "Q24L_PAPER_ATTEMPT_ALREADY_CONSUMED_TODAY")

    def test_no_dispatch_allows_another_fresh_signal_same_day(self):
        self.attempt.start.return_value = "ENTRY_NOT_DISPATCHED"
        self.assertEqual(self.listen(ANCHOR, ANCHOR + 60), "CONTINUOUS_WINDOW_COMPLETE")
        self.assertEqual(self.attempt.start.call_count, 2)
        self.assertEqual(self.broker.baseline.call_count, 3)
        self.assertIsNone(self.journal.state())

    def test_ownership_not_terminal_stops_without_a_second_attempt(self):
        for outcome in ("FILLED_PROTECTED", "NATIVE_STATE_UNRESOLVED", "CUTOFF_CLOSE_NOT_VERIFIED"):
            with self.subTest(outcome=outcome):
                self.clock.now = ANCHOR - .1
                self.attempt.start.reset_mock(return_value=True, side_effect=True)
                self.attempt.start.return_value = outcome
                self.assertEqual(self.listen(ANCHOR, ANCHOR + 60), outcome)
                self.attempt.start.assert_called_once()

    def test_reported_safe_result_cannot_rearm_without_matching_durable_state(self):
        self.attempt.start.return_value = "NO_FILL_TERMINAL"
        with self.assertRaisesRegex(Q24LPaperError, "CONTINUOUS_ATTEMPT_STATE_UNVERIFIED"):
            self.listen(ANCHOR, ANCHOR + 60)
        self.attempt.start.assert_called_once()

    def test_interruption_cancels_an_owned_working_order_without_rearming(self):
        self.broker = Broker(self.clock)
        self.broker.snapshot = Mock()
        self.broker.find_parent = Mock(side_effect=[KeyboardInterrupt(), self.broker.order,
                                                    parent("cancelled", at=ANCHOR + 1)])
        self.attempt = PaperAttempt(self.broker, self.journal, close_at_source_cutoff=True,
                                    wall=self.clock, pause=self.clock.advance)
        self.assertEqual(self.listen(ANCHOR, ANCHOR + 60, seconds=None), "NO_FILL_TERMINAL")
        self.assertTrue(self.attempt.interrupted)
        self.assertEqual(self.broker.submit_calls, 1)
        self.assertEqual(len(self.broker.cancel_calls), 1)
        self.assertEqual(self.journal.state()[q24l_paper.PAPER_ACCOUNT_KEY_FIELD], q24l_paper.paper_account_key("paper"))
        self.assertFalse(any(event == "continuous_attempt_completed" for event, _ in self.journal.events))

    def test_continuous_pacing_stops_promptly_without_scanning_between_minute_closes(self):
        self.attempt.start.return_value = "ENTRY_NOT_DISPATCHED"

        def interrupt_long_wait(seconds):
            self.assertLessEqual(seconds, 1)
            if self.clock() >= ANCHOR + 2:
                raise KeyboardInterrupt()
            self.clock.advance(seconds)

        self.time.sleep = interrupt_long_wait
        with self.assertRaises(KeyboardInterrupt):
            self.listen(ANCHOR, ANCHOR + 60, seconds=None)
        self.attempt.start.assert_called_once()
        self.assertLess(self.broker.snapshot._account_view.call_count, 4)

    def test_default_one_shot_stops_after_first_safe_result(self):
        self.attempt.start.side_effect = self.settle
        self.assertEqual(self.listen(ANCHOR, ANCHOR + 60, continuous=False), "NO_FILL_TERMINAL")
        self.attempt.start.assert_called_once()
        self.broker.baseline.assert_called_once()

    def test_native_baseline_clears_old_child_ids_and_opened_position(self):
        broker = object.__new__(q24l_paper.NativeBroker)
        broker.snapshot = Mock()
        broker.opened = object()
        broker.seen_pending = {"old-parent"}
        broker.verified_pending_exits = ["old-target", "old-stop"]
        self.assertIs(broker.baseline(), broker.snapshot.baseline.return_value)
        self.assertIsNone(broker.opened)
        self.assertFalse(broker.seen_pending)
        self.assertIsNone(broker.pending_ids())

    def test_cli_defaults_unbounded_only_for_continuous_execute(self):
        bindings = ["--page", "https://www.tradingview.com/chart/paper/", "--layout", "Test Paper",
                    "--account", "paper", "--contract", "NQZ2026", "--paper-clock-offset", "+02:00"]
        fake_auto = SimpleNamespace(UIAutomationInitializerInThread=nullcontext)
        with (patch.dict(sys.modules, {"uiautomation": fake_auto}),
              patch.object(q24l_paper, "BotInstanceLock", nullcontext),
              patch.object(q24l_paper, "assert_no_legacy_paper_reservation"),
              patch.object(q24l_paper, "assert_no_q24l_paper_reservation"),
              patch.object(q24l_paper, "WindowsAccountReader"),
              patch.object(q24l_paper, "NativeBroker"), patch.object(q24l_paper, "PaperJournal") as journal,
              patch.object(q24l_paper, "listen", return_value="SOURCE_OBSERVED_NO_EXECUTED_SIGNAL") as listen,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            journal.return_value.state.return_value = None
            for extra, expected in (([], 90), (["--continuous"], None),
                                    (["--continuous", "--seconds", "30"], 30)):
                self.assertEqual(q24l_paper.main(["execute", *bindings, *extra]), 0)
                self.assertEqual(listen.call_args.args[-1].seconds, expected)
            with self.assertRaises(SystemExit) as error:
                q24l_paper.main(["observe", *bindings, "--continuous"])
            self.assertEqual(error.exception.code, 2)

    def test_cross_route_pending_paper_ownership_blocks_entry_but_not_recovery(self):
        bindings = ["--page", "https://www.tradingview.com/chart/paper/", "--layout", "Test Paper",
                    "--account", "paper", "--contract", "NQZ2026", "--paper-clock-offset", "+02:00"]
        fake_auto = SimpleNamespace(UIAutomationInitializerInThread=nullcontext)
        with (TemporaryDirectory() as folder, patch.dict(sys.modules, {"uiautomation": fake_auto}),
              patch.object(q24l_paper, "BotInstanceLock", nullcontext),
              patch.object(q24l_paper, "assert_no_legacy_paper_reservation"),
              patch.object(q24l_paper, "LOGS", Path(folder)),
              patch.object(q24l_paper, "WindowsAccountReader") as reader,
              patch.object(q24l_paper, "NativeBroker"),
              patch.object(q24l_paper, "listen", return_value="NO_FILL_TERMINAL") as listen,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            pending = Path(folder) / "q24l-paper-state_other-layout.json"
            for owner in ({}, {q24l_paper.PAPER_ACCOUNT_KEY_FIELD: q24l_paper.paper_account_key("paper")}):
                pending.write_text(json.dumps({"status": "pending", **owner}), encoding="utf-8")
                self.assertEqual(q24l_paper.main(["execute", *bindings, "--continuous"]), 2)
                self.assertEqual(q24l_paper.main(["probe", *bindings, "--probe-side", "LONG", "--probe-limit", "27500"]), 2)
                reader.assert_not_called()
                listen.assert_not_called()
            self.assertEqual(q24l_paper.main(["recover", *bindings]), 0)
            listen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
