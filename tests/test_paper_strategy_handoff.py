"""Exercise Paper account handoff from both strategy entry paths without desktop use."""

from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock

from paper_strategy_handoff import (
    PAPER_ACCOUNT_KEY_FIELD, PAPER_BROKER, PaperStrategyHandoffBlocked,
    assert_no_legacy_paper_reservation, assert_no_q24l_paper_reservation, paper_account_key,
)
from position_guard import AccountView
import test_ticket_guard as ticket_tests


class OwnershipRecordTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.legacy = self.root / "position.json"
        self.q24l = self.root / "q24l-paper-state_1234567890abcdef.json"

    def put(self, path, **fields):
        path.write_text(json.dumps(fields), encoding="utf-8")

    def test_matching_ib3c_paper_reservations_block_q24l_for_any_nonflat_phase(self):
        for phase in ("pending", "working", "open"):
            self.put(self.legacy, phase=phase, account="exact", broker=PAPER_BROKER)
            with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "LEGACY_PAPER_RESERVATION_UNRESOLVED"):
                assert_no_legacy_paper_reservation(self.legacy, "exact")
            assert_no_legacy_paper_reservation(self.legacy, "different")
        self.put(self.legacy, phase="open", account="exact", broker="Tradovate")
        assert_no_legacy_paper_reservation(self.legacy, "exact")

    def test_flat_absent_and_non_state_files_do_not_own_paper(self):
        assert_no_legacy_paper_reservation(self.legacy, "exact")
        assert_no_q24l_paper_reservation(self.root / "new", "exact")
        self.put(self.legacy, phase="flat")
        self.put(self.q24l, status="terminal")
        self.q24l.with_suffix(".writing").write_bytes(b"incomplete")
        assert_no_legacy_paper_reservation(self.legacy, "exact")
        assert_no_q24l_paper_reservation(self.root, "exact")

    def test_legacy_pending_q24l_owner_unknown_blocks_any_paper_but_exact_key_is_account_scoped(self):
        self.put(self.q24l, status="pending", window_id=41)
        with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "PENDING_OWNER_UNKNOWN"):
            assert_no_q24l_paper_reservation(self.root, "exact")
        self.put(self.q24l, status="pending", **{PAPER_ACCOUNT_KEY_FIELD: paper_account_key("exact")})
        with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "Q24L_PAPER_RESERVATION_UNRESOLVED"):
            assert_no_q24l_paper_reservation(self.root, "exact")
        assert_no_q24l_paper_reservation(self.root, "separate")
        self.assertNotEqual(paper_account_key("Exact"), paper_account_key("exact"))
        with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "EXACT_PAPER_ACCOUNT_REQUIRED"):
            paper_account_key(" exact")

    def test_corrupt_ownership_records_fail_closed_even_with_duplicate_terminal_field(self):
        for data in (b"broken", b"[]", b'{"phase":"pending", "phase":"flat"}', b'{"phase":[]}'):
            self.legacy.write_bytes(data)
            with self.assertRaises(PaperStrategyHandoffBlocked):
                assert_no_legacy_paper_reservation(self.legacy, "exact")
        self.put(self.legacy, phase="open", account="exact")
        with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "SCOPE_UNKNOWN"):
            assert_no_legacy_paper_reservation(self.legacy, "exact")
        for data in (b"broken", b"[]", b'{"status":"pending", "status":"terminal"}', b'{"status":[]}'):
            self.q24l.write_bytes(data)
            with self.assertRaises(PaperStrategyHandoffBlocked):
                assert_no_q24l_paper_reservation(self.root, "exact")

    def test_tradovate_q24l_reservations_are_isolated_by_broker_and_account(self):
        tradovate = self.root / "q24l-tradovate-state_1234567890abcdef.json"
        scope = {"broker_name": "Tradovate"}
        owner = paper_account_key("exact", **scope)
        self.put(tradovate, status="pending", **{PAPER_ACCOUNT_KEY_FIELD: owner})
        assert_no_q24l_paper_reservation(self.root, "exact")
        assert_no_q24l_paper_reservation(self.root, "other", **scope)
        with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "RESERVATION_UNRESOLVED"):
            assert_no_q24l_paper_reservation(self.root, "exact", **scope)
        assert_no_q24l_paper_reservation(self.root, "exact", recovering_path=tradovate, **scope)


class GenericRunnerHandoffTests(unittest.TestCase):
    pixel = ticket_tests.TicketGuardTests.pixel
    click = ticket_tests.TicketGuardTests.click

    def setUp(self):
        ticket_tests.TicketGuardTests.setUp(self)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state_path = self.root / "position.json"
        self.q24l = self.root / "q24l-paper-state_1234567890abcdef.json"
        self.q24l.write_text('{"status":"pending"}', encoding="utf-8")
        self.cfg["use_ticket"] = False
        self.now = 100.0
        self.holds_lock = False
        self.monitor = MagicMock()
        self.monitor.fresh.side_effect = self.fresh
        self.bot.Q24L_JOURNAL_DIR = self.root
        self.bot.BotInstanceLock = self.lock
        self.bot.AccountMonitor = MagicMock()
        self.bot.AccountMonitor.return_value.__enter__.return_value = self.monitor
        self.bot.position_session = self.actual_position_session
        self.bot.load = Mock(return_value=self.cfg)
        self.gate_type = self.bot.PositionGate
        self.bot.PositionGate = self.make_gate

    @contextmanager
    def lock(self):
        self.assertFalse(self.holds_lock)
        self.holds_lock = True
        try:
            yield
        finally:
            self.holds_lock = False

    def make_gate(self, cfg, monitor, *, dry):
        return self.gate_type(cfg, monitor, self.state_path, dry=dry, clock=lambda: self.now)

    def fresh(self):
        self.now += .15
        binding = self.cfg["position_guard"]
        return AccountView(self.now, binding["account"], binding["broker"], "flat", 1, 0,
                           True, True, "fixture", (10, 20), (30, 20), entry_observed_at=self.now,
                           account_type="paper" if binding["broker"] == PAPER_BROKER else "pa")

    def tracked_lookup(self, directory, account, **scope):
        self.assertTrue(self.holds_lock)
        return assert_no_q24l_paper_reservation(directory, account, **scope)

    def test_direct_paper_reset_checks_q24l_before_persisting_flat(self):
        original = b'{"phase":"pending", "account":"test", "broker":"Paper Trading"}'
        self.state_path.write_bytes(original)
        self.bot.assert_no_q24l_paper_reservation = Mock(side_effect=self.tracked_lookup)
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(self.bot.StartupResetError, "PENDING_OWNER_UNKNOWN"):
            with self.bot.position_session(self.cfg, dry=False, reset_on_start=True):
                self.fail("Generic runner must not start after an unresolved Paper handoff")
        self.bot.assert_no_q24l_paper_reservation.assert_called_once_with(self.root, "test")
        self.assertEqual(self.state_path.read_bytes(), original)
        self.bot.pyautogui.click.assert_not_called()

    def test_direct_paper_claim_checks_q24l_before_reservation_or_order_button(self):
        self.bot.assert_no_q24l_paper_reservation = Mock(side_effect=self.tracked_lookup)
        with self.bot.position_session(self.cfg, dry=False) as gate:
            with self.assertRaisesRegex(PaperStrategyHandoffBlocked, "PENDING_OWNER_UNKNOWN"):
                gate.claim()
            self.assertEqual(gate.phase, "flat")
            self.assertIsNone(gate.claimed_view)
        self.bot.assert_no_q24l_paper_reservation.assert_called_once_with(self.root, "test")
        self.assertFalse(self.state_path.exists())
        self.bot.pyautogui.click.assert_not_called()

    def test_paper_observe_cannot_adopt_q24l_open_position_into_generic_state(self):
        self.bot.assert_no_q24l_paper_reservation = Mock(side_effect=self.tracked_lookup)
        with self.bot.position_session(self.cfg, dry=False) as gate:
            with self.assertRaises(PaperStrategyHandoffBlocked):
                gate.observe(replace(self.fresh(), position="open"))
        self.assertFalse(self.state_path.exists())

    def test_read_only_does_not_read_q24l_state_but_tradovate_dispatch_does(self):
        self.bot.assert_no_q24l_paper_reservation = Mock(side_effect=AssertionError("unexpected ownership lookup"))
        self.bot.keyboard.is_pressed.return_value = True
        with redirect_stdout(io.StringIO()):
            self.bot.check_position(reset=False)
        self.bot.assert_no_q24l_paper_reservation.assert_not_called()
        self.bot.assert_no_q24l_paper_reservation = Mock(side_effect=self.tracked_lookup)
        self.cfg["position_guard"].update(account="fixture-pa", broker="Tradovate")
        with self.bot.position_session(self.cfg, dry=False) as gate:
            gate.observe(self.fresh())
            self.assertTrue(gate.observe(self.fresh()))
            self.assertTrue(gate.claim())
        self.bot.assert_no_q24l_paper_reservation.assert_called_once_with(self.root, "fixture-pa",
                                                                        broker_name="Tradovate")
        self.assertEqual(json.loads(self.state_path.read_text(encoding="utf-8"))["phase"], "pending")
        self.bot.pyautogui.click.assert_not_called()


if __name__ == "__main__":
    unittest.main()
