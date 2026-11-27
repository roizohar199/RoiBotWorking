"""Synthetic observations only: no browser, mouse, broker or account access."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from position_guard import AccountView, EMPTY, EntryDispatchBlocked, PositionGate, WindowsAccountReader, parse_view, configuration_errors, badge_count, BotInstanceLock, is_position_row, intersect_scan, region_probes, money_value
import test_ticket_guard as ticket_tests

CFG = {"position_guard": {"account": "test-account", "broker": "Paper Trading",
                          "window_title": "test", "page_url": "https://www.tradingview.com/chart/test/"}}


class PositionPolicyTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "position.json"
        self.now = 100.0
        self.monitor = Mock()
        self.gate = PositionGate(CFG, self.monitor, self.path, clock=lambda: self.now)

    def view(self, position="flat", **changes):
        self.now += 0.15
        return replace(AccountView(self.now, "test-account", "Paper Trading", position,
                                   1, 0, True, True, "fixture", (10, 20), (30, 20)), **changes)

    def arm(self):
        self.assertFalse(self.gate.observe(self.view()))
        self.assertTrue(self.gate.observe(self.view()))

    def claim(self):
        self.monitor.fresh.side_effect = lambda: self.view()
        return self.gate.claim()

    def test_independent_flat_reads_required(self):
        view = self.view()
        for _ in range(20):
            self.assertFalse(self.gate.observe(view))
        self.assertEqual(self.gate.flat_reads, 1)
        self.assertTrue(self.gate.observe(self.view()))

    def test_forward_paper_caps_and_rechecks_the_reserved_quantity(self):
        for contract, cap in (("NQZ2026", 4), ("MNQZ2026", 8)):
            with self.subTest(contract=contract):
                binding = dict(CFG["position_guard"], paper_only=True, entry_requires_foreground=True,
                               expected_quote_preset="ROI MARKET40/30", expected_execution_contract=contract,
                               chart_description=f"Chart for CME_MINI:{contract}, 1 second")
                cfg = dict(CFG, position_guard=binding, ib3c_forward_paper="control")
                gate = PositionGate(cfg, self.monitor, None, clock=lambda: self.now)

                def read(quantity, position="flat", realized_pnl="100"):
                    return self.view(position, quantity=quantity, account_type="paper", execution_contract=contract,
                                     quote_preset="ROI MARKET40/30", chart_bounds=(0, 0, 100, 100),
                                     entry_surface_clear=True, entry_observed_at=self.now + .15,
                                     realized_pnl=realized_pnl)

                self.assertFalse(gate.observe(read(cap + 1)))
                self.assertIn(f"between 1 and {cap}", gate.reason)
                self.assertTrue(gate.observe(read(cap)))
                self.monitor.fresh.side_effect = lambda: read(cap - 1)
                self.assertFalse(gate.claim(expected_quantity=cap))
                self.assertIn("quantity changed before reservation", gate.reason)
                self.monitor.fresh.side_effect = lambda: read(cap)
                self.assertTrue(gate.claim(expected_quantity=cap))
                self.monitor.fresh.side_effect = lambda: read(cap - 1)
                with self.assertRaisesRegex(EntryDispatchBlocked, "quantity changed before dispatch"):
                    gate.mark_order_dispatch()
                self.assertEqual(gate.phase, "flat")
                self.assertIsNone(gate.dispatched_at)
                gate.observe(read(cap))
                self.monitor.fresh.side_effect = lambda: read(cap)
                self.assertTrue(gate.claim(expected_quantity=cap))
                gate.mark_order_dispatch()
                self.assertEqual(gate.claimed_view.quantity, cap)
                for _ in range(2):
                    self.assertFalse(gate.observe(read(cap, realized_pnl="98.45")))
                self.assertEqual(gate.phase, "pending")
                self.assertIsNone(gate.order_acknowledgment)
                self.assertFalse(gate.observe(read(cap, "open", realized_pnl="98.45")))
                self.assertEqual(gate.order_acknowledgment.source, "position_open")
                self.assertFalse(gate.observe(read(cap, realized_pnl="80.90")))
                self.assertTrue(gate.observe(read(cap, realized_pnl="80.90")))

    def test_open_at_start_is_persisted_and_blocks(self):
        self.assertFalse(self.gate.observe(self.view("open")))
        self.assertEqual(json.loads(self.path.read_text())["phase"], "open")

    def test_welcome_cannot_clear_already_open_or_working_reservation(self):
        for phase in ("open", "working", "pending"):
            with self.subTest(phase=phase):
                self.gate.phase = phase
                for _ in range(2):
                    self.assertFalse(self.gate.observe(self.view(paper_empty_welcome=True)))
                self.assertEqual(self.gate.phase, phase)
                self.assertEqual(self.gate.flat_reads, 0)

    def test_claim_persists_and_blocks_second_claim(self):
        self.arm()
        self.assertTrue(self.claim())
        self.assertEqual(json.loads(self.path.read_text())["phase"], "pending")
        self.assertFalse(self.claim())

    def test_pending_never_expires_by_time(self):
        self.arm()
        self.claim()
        self.now += 100000
        for _ in range(10):
            self.assertFalse(self.gate.observe(self.view()))
        self.assertEqual(self.gate.phase, "pending")

    def test_open_then_two_flat_reads_releases(self):
        self.arm()
        self.claim()
        self.assertFalse(self.gate.observe(self.view("open")))
        self.assertFalse(self.gate.observe(self.view()))
        self.assertTrue(self.gate.observe(self.view()))
        self.assertTrue(self.claim())

    def test_existing_manual_position_closes(self):
        self.gate.observe(self.view("open"))
        self.assertFalse(self.gate.observe(self.view()))
        self.assertTrue(self.gate.observe(self.view()))

    def test_restart_preserves_pending(self):
        self.arm()
        self.claim()
        other = PositionGate(CFG, self.monitor, self.path, clock=lambda: self.now)
        for _ in range(3):
            self.assertFalse(other.observe(self.view()))
        self.assertEqual(other.phase, "pending")

    def test_quantity_orders_account_page_foreground(self):
        for changes in ({"quantity": 2}, {"quantity": 0}, {"quantity": None},
                        {"working_orders": 1}, {"working_orders": None},
                        {"account": "other"}, {"broker": "other"},
                        {"page_ok": False}, {"foreground": False}):
            with self.subTest(changes=changes):
                self.gate = PositionGate(CFG, self.monitor, None, clock=lambda: self.now)
                self.arm()
                self.assertFalse(self.gate.observe(self.view(**changes)))
                if any(key in changes for key in ("working_orders", "account", "broker", "page_ok")):
                    self.assertEqual(self.gate.flat_reads, 0)

    def test_unknown_stale_and_future_block(self):
        self.arm()
        self.assertFalse(self.gate.observe(self.view("unknown")))
        self.assertFalse(self.gate.observe(self.view(observed_at=self.now - 5)))
        self.assertFalse(self.gate.observe(self.view(observed_at=self.now + 10)))

    def test_final_fresh_check_can_block_claim(self):
        self.arm()
        self.monitor.fresh.side_effect = lambda: self.view("open")
        self.assertFalse(self.gate.claim())

    def test_expired_optical_signal_refuses_before_durable_reservation(self):
        self.arm()
        self.monitor.fresh.side_effect = lambda: self.view()
        validate = Mock(return_value=False)
        self.assertFalse(self.gate.claim(before_reserve=validate))
        validate.assert_called_once_with()
        self.assertEqual(self.gate.phase, "flat")
        self.assertFalse(self.path.exists())
        self.assertIn("signal", self.gate.reason)

    def test_failed_write_cannot_reserve(self):
        self.arm()
        self.path.mkdir()
        self.monitor.fresh.side_effect = lambda: self.view()
        with self.assertRaises(OSError):
            self.gate.claim()
        self.assertEqual(self.gate.phase, "flat")

    def test_corrupt_or_wrong_account_state_blocks_start(self):
        self.path.write_text("not json")
        with self.assertRaises(RuntimeError):
            PositionGate(CFG, self.monitor, self.path)
        self.path.write_text(json.dumps(dict(phase="pending", account="other", broker="Paper Trading")))
        with self.assertRaises(RuntimeError):
            PositionGate(CFG, self.monitor, self.path)

    def test_test_mode_does_not_modify_state(self):
        self.arm()
        self.claim()
        before = self.path.read_bytes()
        dry = PositionGate(CFG, self.monitor, self.path, dry=True, clock=lambda: self.now)
        dry.observe(self.view("open"))
        dry.observe(self.view())
        dry.observe(self.view())
        self.assertEqual(self.path.read_bytes(), before)

    def test_confirmation_requires_still_flat(self):
        self.arm()
        self.claim()
        self.monitor.fresh.side_effect = lambda: self.view()
        self.assertTrue(self.gate.still_flat())
        self.monitor.fresh.side_effect = lambda: self.view("open")
        self.assertFalse(self.gate.still_flat())

    def test_explicit_reset_cannot_override_open_or_unknown(self):
        self.arm()
        self.claim()
        for state in ("open", "unknown"):
            self.monitor.fresh.side_effect = lambda state=state: self.view(state)
            with self.assertRaises(RuntimeError):
                self.gate.reset()
            self.assertEqual(self.gate.phase, "pending")

    def test_explicit_reset_requires_flat(self):
        self.arm()
        self.claim()
        self.monitor.fresh.side_effect = lambda: self.view()
        self.gate.reset()
        self.assertEqual(self.gate.phase, "flat")

    def test_open_observation_before_reservation_cannot_release_pending(self):
        self.arm()
        old = self.view("open")
        self.claim()
        self.assertFalse(self.gate.observe(old))
        self.assertEqual(self.gate.phase, "pending")
        self.assertFalse(self.gate.observe(self.view()))

    def test_unknown_quote_coordinates_and_ticket_mode_block_claim(self):
        self.arm()
        self.monitor.fresh.side_effect = lambda: self.view(buy_point=None)
        self.assertFalse(self.gate.claim())
        self.gate.cfg = dict(CFG, use_ticket=True)
        self.monitor.fresh.side_effect = lambda: self.view()
        self.assertFalse(self.gate.claim())

    def test_current_ui_coordinates_override_old_calibrated_buttons(self):
        self.arm()
        self.claim()
        original = dict(CFG, buy_btn=[999, 999], sell_btn=[888, 888])
        execution = self.gate.entry_config(original)
        self.assertEqual(execution["buy_btn"], (10, 20))
        self.assertEqual(execution["sell_btn"], (30, 20))
        self.assertEqual(original["buy_btn"], [999, 999])

    def test_both_accounts_bind_once_per_run_and_switching_blocks(self):
        multi = {"position_guard": {"accounts": [dict(account="test-account", broker="Paper Trading"),
                                                 dict(account="apex", broker="Tradovate")]}}
        gate = PositionGate(multi, self.monitor, None, clock=lambda: self.now)
        gate.observe(self.view())
        self.assertEqual((gate.account, gate.broker), ("test-account", "Paper Trading"))
        self.assertFalse(gate.observe(self.view(account="apex", broker="Tradovate")))
        new = PositionGate(multi, self.monitor, None, clock=lambda: self.now)
        new.observe(self.view(account="apex", broker="Tradovate"))
        self.assertEqual((new.account, new.broker), ("apex", "Tradovate"))

    def test_background_open_observation_still_locks_account(self):
        self.assertFalse(self.gate.observe(self.view("open", foreground=False)))
        self.assertEqual(self.gate.phase, "open")

    def test_two_run_instances_cannot_hold_same_os_lock(self):
        import sys
        if sys.platform != "win32":
            self.skipTest("Windows byte lock")
        path = Path(self.folder.name) / "instance.lock"
        with BotInstanceLock(path):
            with self.assertRaises(RuntimeError):
                with BotInstanceLock(path):
                    self.fail("Second RUN acquired the lock")
        with BotInstanceLock(path):
            pass

    def test_uncovered_window_can_enter_without_keyboard_focus(self):
        self.assertFalse(self.gate.observe(self.view(foreground=False, entry_surface_clear=True)))
        self.assertTrue(self.gate.observe(self.view(foreground=False, entry_surface_clear=True)))
        self.monitor.fresh.side_effect = lambda: self.view(foreground=False, entry_surface_clear=True)
        self.assertTrue(self.gate.claim())

    def test_keyboard_focus_cannot_override_a_covered_surface(self):
        self.arm()
        self.monitor.fresh.side_effect = lambda: self.view(foreground=True, entry_surface_clear=False)
        self.assertFalse(self.gate.claim())

    def test_explicit_background_reset_does_not_grant_entry_permission(self):
        self.arm()
        self.claim()
        self.monitor.fresh.side_effect = lambda: self.view(foreground=False, entry_surface_clear=False)
        self.gate.reset()
        self.assertEqual(self.gate.phase, "flat")
        self.assertEqual(self.gate.flat_reads, 0)
        self.assertFalse(self.gate.claim())

    def test_account_closure_releases_open_lock_while_buttons_are_covered(self):
        self.gate.observe(self.view("open", entry_surface_clear=False))
        self.assertFalse(self.gate.observe(self.view(entry_surface_clear=False)))
        self.assertFalse(self.gate.observe(self.view(entry_surface_clear=False)))
        self.assertEqual(self.gate.phase, "flat")
        self.assertEqual(json.loads(self.path.read_text())["phase"], "flat")
        self.monitor.fresh.side_effect = lambda: self.view(entry_surface_clear=False)
        self.assertFalse(self.gate.claim())
        self.assertTrue(self.gate.observe(self.view(entry_surface_clear=True)))

    def test_account_closure_does_not_depend_on_entry_quantity_widget(self):
        self.gate.observe(self.view("open", quantity=None))
        for _ in range(2):
            self.assertFalse(self.gate.observe(self.view(quantity=None)))
        self.assertEqual(self.gate.phase, "flat")
        self.assertIn("quantity", self.gate.reason)

    def test_orders_prevent_closure_even_with_empty_positions(self):
        self.gate.observe(self.view("open"))
        for _ in range(3):
            self.assertFalse(self.gate.observe(self.view(working_orders=2, entry_surface_clear=False)))
        self.assertEqual(self.gate.phase, "open")

    def test_covered_flat_account_cannot_clear_unobserved_pending(self):
        self.arm()
        self.claim()
        for _ in range(3):
            self.assertFalse(self.gate.observe(self.view(entry_surface_clear=False)))
        self.assertEqual(self.gate.phase, "pending")

    def claim_with_pnl(self, amount="100"):
        self.arm()
        self.monitor.fresh.side_effect = lambda: self.view(realized_pnl=amount)
        self.assertTrue(self.gate.claim())

    def test_fast_closed_trade_requires_two_changed_pnl_flat_reads(self):
        self.claim_with_pnl()
        self.gate.mark_order_dispatch()
        changed = self.view(realized_pnl="120")
        self.assertFalse(self.gate.observe(changed))
        self.assertIsNone(self.gate.order_acknowledgment)
        for _ in range(5):
            self.assertFalse(self.gate.observe(changed))
        self.assertTrue(self.gate.observe(self.view(realized_pnl="120")))
        self.assertEqual(self.gate.phase, "flat")
        self.assertEqual(self.gate.release_evidence, "realized_pnl_changed_and_two_flat_reads")
        self.assertEqual(self.gate.order_acknowledgment.source, self.gate.release_evidence)
        self.assertEqual(json.loads(self.path.read_text())["phase"], "flat")
        self.monitor.fresh.side_effect = lambda: self.view(realized_pnl="120")
        self.assertTrue(self.gate.claim())
        self.assertEqual(self.gate.reservation_realized_pnl, "120")
        self.assertFalse(self.gate.claim())

    def test_loss_also_proves_closure_but_unchanged_pnl_does_not(self):
        self.claim_with_pnl()
        for _ in range(4):
            self.assertFalse(self.gate.observe(self.view(realized_pnl="100")))
        self.assertEqual(self.gate.flat_reads, 0)
        self.assertFalse(self.gate.observe(self.view(realized_pnl="-50")))
        self.assertTrue(self.gate.observe(self.view(realized_pnl="-50")))

    def test_pnl_closure_proof_cannot_override_open_position_or_orders(self):
        self.claim_with_pnl()
        self.assertFalse(self.gate.observe(self.view(working_orders=2, realized_pnl="120")))
        self.assertEqual(self.gate.phase, "working")
        self.assertFalse(self.gate.observe(self.view("open", realized_pnl="120")))
        self.assertEqual(self.gate.phase, "open")

    def test_pending_without_pnl_baseline_stays_locked(self):
        self.arm()
        self.claim()
        for _ in range(4):
            self.assertFalse(self.gate.observe(self.view(realized_pnl="120")))
        self.assertEqual(self.gate.phase, "pending")

    def test_changed_pnl_wrong_account_unknown_and_stale_cannot_release(self):
        self.claim_with_pnl()
        for changes in ({"account": "other"}, {"broker": "other"}, {"page_ok": False},
                        {"observed_at": self.now - 10}, {"position": "unknown"},
                        {"realized_pnl": None}):
            payload = dict(realized_pnl="120")
            payload.update(changes)
            self.assertFalse(self.gate.observe(self.view(**payload)))
            self.assertEqual(self.gate.phase, "pending")

    def test_old_pnl_change_from_before_click_cannot_release(self):
        self.arm()
        old = self.view(realized_pnl="120")
        self.monitor.fresh.side_effect = lambda: self.view(realized_pnl="100")
        self.assertTrue(self.gate.claim())
        self.assertFalse(self.gate.observe(old))
        self.assertEqual(self.gate.phase, "pending")

    def test_order_acknowledgement_then_flat_releases_if_open_was_missed(self):
        self.arm()
        self.claim()
        self.assertFalse(self.gate.observe(self.view(working_orders=2)))
        self.assertEqual(self.gate.phase, "working")
        self.assertFalse(self.gate.observe(self.view()))
        self.assertTrue(self.gate.observe(self.view()))
        self.assertEqual(self.gate.release_evidence, "working_orders_cleared_and_two_flat_reads")

    def test_slow_open_observation_still_acknowledges_but_never_allows_entry(self):
        self.arm()
        self.claim()
        opening = self.view("open")
        self.now += 2
        self.assertFalse(self.gate.observe(opening))
        self.assertEqual(self.gate.phase, "open")
        self.assertFalse(self.gate.observe(self.view()))
        self.assertTrue(self.gate.observe(self.view()))

    def test_restart_preserves_pnl_baseline_and_closes_after_confirmation(self):
        self.claim_with_pnl()
        self.assertEqual(json.loads(self.path.read_text())["reservation_realized_pnl"], "100")
        other = PositionGate(CFG, self.monitor, self.path, clock=lambda: self.now)
        self.assertFalse(other.observe(self.view(realized_pnl="120")))
        self.assertTrue(other.observe(self.view(realized_pnl="120")))

    def test_restart_preserves_acknowledged_orders_and_blocks_until_flat(self):
        self.arm()
        self.claim()
        self.gate.observe(self.view(working_orders=2))
        other = PositionGate(CFG, self.monitor, self.path, clock=lambda: self.now)
        self.assertFalse(other.observe(self.view(working_orders=1)))
        self.assertFalse(other.observe(self.view()))
        self.assertTrue(other.observe(self.view()))

    def test_pnl_closure_can_clear_lock_but_cannot_authorize_covered_click(self):
        self.claim_with_pnl()
        for _ in range(2):
            self.assertFalse(self.gate.observe(self.view(realized_pnl="120", entry_surface_clear=False)))
        self.assertEqual(self.gate.phase, "flat")
        self.monitor.fresh.side_effect = lambda: self.view(entry_surface_clear=False)
        self.assertFalse(self.gate.claim())

    def test_new_signal_refreshes_visual_failure_without_reserving(self):
        self.arm()
        cached = self.view(entry_surface_clear=False)
        self.assertFalse(self.gate.observe(cached))
        self.monitor.fresh.side_effect = [self.view(entry_surface_clear=False), self.view(entry_surface_clear=True)]
        self.assertTrue(self.gate.refresh_for_signal(cached))
        self.assertEqual(self.monitor.fresh.call_count, 2)
        self.assertEqual(self.gate.phase, "flat")
        self.assertFalse(self.path.exists())

    def test_cached_flat_between_fresh_reads_blocks_entry_without_resetting_quorum(self):
        first = self.view()
        self.assertFalse(self.gate.observe(first))
        self.now += .85
        self.assertFalse(self.gate.observe(first))
        self.assertEqual(self.gate.flat_reads, 1)
        self.assertTrue(self.gate.observe(self.view()))

    def test_signal_can_refresh_first_flat_observation_without_reserving(self):
        first = self.view()
        self.assertFalse(self.gate.observe(first))
        self.monitor.fresh.side_effect = self.view
        self.assertTrue(self.gate.refresh_for_signal(first))
        self.assertEqual(self.gate.phase, "flat")
        self.assertFalse(self.path.exists())

    def test_lagging_flat_view_triggers_a_refresh_but_never_authorizes_entry(self):
        self.arm()
        last = self.view()
        self.assertTrue(self.gate.observe(last))
        self.now += .85
        self.assertFalse(self.gate.observe(last))
        self.monitor.fresh.side_effect = [last, self.view()]
        self.assertTrue(self.gate.refresh_for_signal(last))
        self.assertEqual(self.monitor.fresh.call_count, 2)
        self.assertFalse(self.path.exists())

    def test_claim_retries_transient_visual_failure_before_reserving(self):
        self.arm()
        self.monitor.fresh.side_effect = [self.view(entry_surface_clear=False), self.view(entry_surface_clear=True)]
        self.assertTrue(self.gate.claim())
        self.assertEqual(self.gate.phase, "pending")
        self.assertEqual(self.monitor.fresh.call_count, 2)

    def test_persistent_cover_is_not_overridden_by_signal_refresh(self):
        self.arm()
        cached = self.view(entry_surface_clear=False)
        self.gate.observe(cached)
        self.monitor.fresh.side_effect = lambda: self.view(entry_surface_clear=False)
        self.assertFalse(self.gate.refresh_for_signal(cached))
        self.assertEqual(self.monitor.fresh.call_count, 2)
        self.assertEqual(self.gate.phase, "flat")

    def test_open_pending_orders_unknown_and_stale_signals_are_never_retried(self):
        self.arm()
        for changes in ({"position": "open"}, {"working_orders": 1}, {"quantity": 2},
                        {"position": "unknown"}, {"account": "other"},
                        {"observed_at": self.now - 10}):
            self.monitor.fresh.reset_mock()
            payload = dict(entry_surface_clear=False)
            payload.update(changes)
            self.assertFalse(self.gate.refresh_for_signal(self.view(**payload)))
            self.monitor.fresh.assert_not_called()
        self.claim()
        self.monitor.fresh.reset_mock()
        self.assertFalse(self.gate.refresh_for_signal(self.view(entry_surface_clear=False)))
        self.monitor.fresh.assert_not_called()

    def test_position_opening_during_visual_refresh_blocks_both_directions(self):
        self.arm()
        cached = self.view(entry_surface_clear=False)
        self.gate.observe(cached)
        self.monitor.fresh.side_effect = lambda: self.view("open")
        self.assertFalse(self.gate.refresh_for_signal(cached))
        self.assertEqual(self.gate.phase, "open")


class IndependentAccountReaderTests(unittest.TestCase):
    def test_exact_money_parser(self):
        for source, expected in (("\u221211,300.00", "-11300"), ("+1,234.50", "1234.5"),
                                 ("0.00", "0"), ("-0.00", "0")):
            self.assertEqual(money_value(source), expected)
        for source in (None, "", "••••", "Unrealized PnL 12", "1,23.45", "NaN"):
            self.assertIsNone(money_value(source))

    def test_realized_label_reads_only_its_following_value_not_unrealized(self):
        from types import SimpleNamespace
        def node(name, children=()):
            return SimpleNamespace(Name=name, GetChildren=lambda: list(children),
                                   BoundingRectangle=SimpleNamespace(left=0, top=0, right=100, bottom=20))
        label = node("Realized PnL")
        group = node("", [node("\u221211,300.00")])
        parent = node("", [label, group, node("Unrealized PnL"), node("", [node("50.00")])])
        label.GetParentControl = lambda: parent
        reader = WindowsAccountReader(CFG)
        self.assertEqual(reader._realized_value(label), "-11300")

    def test_entry_hit_test_failure_preserves_quantity_and_blocks_clicks(self):
        reader = WindowsAccountReader(CFG)
        reader.chart = object()
        reader._quote_widget = Mock(return_value=(1, (10, 20), (30, 20)))
        reader._surface_clear = Mock(side_effect=RuntimeError("transient accessibility failure"))
        result = reader._entry_data()
        self.assertEqual(result["quantity"], 1)
        self.assertFalse(result["entry_surface_clear"])
        payload = dict(account="test-account", broker="Paper Trading", page_ok=True,
                       positions_selected=True, table_readable=True, empty_text=EMPTY,
                       position_count=0, position_rows=[], working_orders=0)
        payload.update(result)
        self.assertEqual(parse_view(payload, 100, CFG).position, "flat")

    def test_account_discovery_does_not_require_entry_chart(self):
        from types import SimpleNamespace
        def node(name, kind="GroupControl"):
            return SimpleNamespace(Name=name, ControlTypeName=kind, IsOffscreen=False,
                                   BoundingRectangle=SimpleNamespace(left=-1800, top=800, right=1900, bottom=1000))
        manager = node("Account manager")
        address = node("Address and search bar", "EditControl")
        broker = node("Paper Trading", "ButtonControl")
        window = SimpleNamespace(Name="test TradingView", ClassName="Chrome_WidgetWin_1")
        reader = WindowsAccountReader(CFG)
        reader.auto = SimpleNamespace(GetRootControl=lambda: SimpleNamespace(GetChildren=lambda: [window]))
        reader._walk = Mock(return_value=iter([manager, address, broker]))
        reader._bind()
        self.assertIs(reader.manager, manager)
        self.assertIsNone(reader.chart)

    def test_missing_quote_widget_does_not_change_open_account_evidence(self):
        reader = WindowsAccountReader(CFG)
        reader.chart = object()
        reader._quote_widget = Mock(side_effect=RuntimeError("header missing"))
        result = reader._entry_data()
        payload = dict(account="test-account", broker="Paper Trading", page_ok=True,
                       positions_selected=True, table_readable=True, empty_text="",
                       position_count=1, position_rows=["NQZ6 Long 1 27000 Close"], working_orders=2)
        payload.update(result)
        self.assertEqual(parse_view(payload, 100, CFG).position, "open")
        self.assertFalse(result["entry_surface_clear"])


class ViewParsingTests(unittest.TestCase):
    def test_native_paper_and_tradovate_row_examples_are_open(self):
        self.assertTrue(is_position_row("CME_MINI:NQ1! Long 1 27,109.25 0.00 Close"))
        self.assertTrue(is_position_row("NQZ6 Short 1 27044.5 3267315 Close"))
        self.assertTrue(is_position_row("ESZ6 Buy 2 6000.00 Close"))

    def test_empty_invitation_header_and_zero_quantity_are_not_positions(self):
        self.assertFalse(is_position_row("Make a trade to get started Buy or sell — choose your pill. Sell or Buy"))
        self.assertFalse(is_position_row("Symbol Side Qty Avg Fill Price Column setup"))
        self.assertFalse(is_position_row("NQZ6 Short 0 27044.5 Close"))

    def test_tab_badges_support_child_text_and_reject_conflicts(self):
        self.assertEqual(badge_count("Orders", ["Orders", "3"], "Orders", absent=0), 3)
        self.assertEqual(badge_count("Orders 3", ["3"], "Orders", absent=0), 3)
        self.assertEqual(badge_count("Orders", ["Orders"], "Orders", absent=0), 0)
        self.assertIsNone(badge_count("Orders 2", ["3"], "Orders", absent=0))

    def data(self, **changes):
        data = dict(account="test-account", broker="Paper Trading", foreground=True,
                    page_ok=True, quantity=1, working_orders=0, positions_selected=True,
                    table_readable=True, position_count=None, empty_text=EMPTY, position_rows=[])
        data.update(changes)
        return parse_view(data, 100, CFG)

    def test_positive_empty_is_flat(self):
        self.assertEqual(self.data().position, "flat")

    def test_native_paper_welcome_confirms_zero_orders_only_for_pinned_page(self):
        config = {"position_guard": dict(CFG["position_guard"], paper_only=True)}
        welcome = dict(account="test-account", broker="Paper Trading", page_ok=True, tab_stable=True,
                       paper_empty_welcome=True, working_orders=None)
        view = parse_view(welcome, 100, config)
        self.assertEqual((view.position, view.working_orders, view.paper_empty_welcome), ("flat", 0, True))
        for override in ({"broker": "Tradovate"}, {"account": "unknown"}, {"page_ok": False},
                         {"tab_stable": False}, {"working_orders": 1}, {"table_readable": True}):
            unsafe = parse_view(dict(welcome, **override), 100, config)
            self.assertNotEqual(unsafe.position, "flat")
            self.assertFalse(unsafe.paper_empty_welcome)
        self.assertEqual(parse_view(welcome, 100, CFG).position, "unknown")

    def test_hidden_missing_or_other_tab_is_unknown(self):
        for changes in ({"positions_selected": False}, {"table_readable": False}, {"empty_text": ""}):
            self.assertEqual(self.data(**changes).position, "unknown")

    def test_open_and_conflicting_evidence(self):
        self.assertEqual(self.data(empty_text="", position_count=1).position, "open")
        self.assertEqual(self.data(empty_text="", position_rows=["NQ Long 1 27000"]).position, "open")
        self.assertEqual(self.data(position_count=1).position, "unknown")

    def test_wrong_account_and_missing_binding(self):
        self.assertEqual(self.data(account="other").position, "unknown")
        self.assertTrue(configuration_errors({}))

    def test_empty_trade_invitation_is_not_an_open_position(self):
        self.assertEqual(self.data(empty_text="Make a trade to get started Buy or sell — choose your pill.").position, "flat")
        self.assertEqual(self.data(empty_text="Make a trade to get started Buy or sell — choose your pill. Sell or Buy").position, "flat")


class ClippedTableTests(unittest.TestCase):
    def node(self, name="", kind="DataGridControl", children=(), area=True):
        from types import SimpleNamespace
        return SimpleNamespace(Name=name, ControlTypeName=kind, IsOffscreen=True,
                               BoundingRectangle=SimpleNamespace(left=0, top=1200,
                                                                 right=800 if area else 0,
                                                                 bottom=1300 if area else 1200),
                               GetChildren=lambda: list(children))

    def view(self, table, selected=True):
        reader = WindowsAccountReader(CFG)
        data = dict(account="test-account", broker="Paper Trading", foreground=True,
                    page_ok=True, quantity=1, working_orders=0,
                    positions_selected=selected, position_count=None)
        data.update(reader._table_data(table))
        return parse_view(data, 100, CFG)

    def test_native_paper_welcome_checks_three_values_with_grouped_margin_label(self):
        reader = WindowsAccountReader(CFG)
        reader._visible = reader._has_layout

        def group(*children):
            parent = self.node(kind="GroupControl", children=children)
            for child in children:
                child.GetParentControl = lambda: parent
            return parent

        realized = self.node("Realized PnL", "TextControl")
        unrealized = self.node("Unrealized PnL", "TextControl")
        margin = self.node("Account margin", "TextControl")
        margin_value = self.node("0.00", "TextControl")
        group(unrealized, self.node("0.00", "TextControl"), realized, self.node("0.00", "TextControl"),
              group(margin), margin_value)
        title = self.node("Make a trade to get started", "TextControl")
        group(group(title), group(self.node("Red or blue — choose your pill.", "TextControl")),
              group(self.node("Sell", "ButtonControl"), self.node("Buy", "ButtonControl")))
        metrics = {node.Name: [node] for node in (realized, unrealized, margin)}
        self.assertTrue(reader._empty_paper_welcome(title, metrics))
        margin_value.Name = "25.00"
        self.assertFalse(reader._empty_paper_welcome(title, metrics))

    def test_clipped_empty_grid_is_read_as_flat(self):
        table = self.node(children=[self.node(EMPTY, "TextControl")])
        self.assertEqual(self.view(table).position, "flat")

    def test_clipped_position_grid_is_read_as_open(self):
        table = self.node(children=[self.node("CME_MINI:NQ1! Short 1 27,100.00 Close", "DataItemControl")])
        self.assertEqual(self.view(table).position, "open")

    def test_css_hidden_grid_cannot_authorize_entry(self):
        table = self.node(children=[self.node(EMPTY, "TextControl")], area=False)
        self.assertEqual(self.view(table).position, "unknown")

    def test_other_selected_tab_cannot_authorize_entry(self):
        table = self.node(children=[self.node(EMPTY, "TextControl")])
        self.assertEqual(self.view(table, selected=False).position, "unknown")

    def test_hidden_empty_placeholder_cannot_conflict_with_real_position(self):
        table = self.node(children=[self.node(EMPTY, "TextControl", area=False),
                                    self.node("NQZ6 Long 1 27000 Close", "DataItemControl")])
        self.assertEqual(self.view(table).position, "open")

    def test_conflicting_grid_evidence_blocks(self):
        table = self.node(children=[self.node(EMPTY, "TextControl"),
                                    self.node("NQZ6 Long 1 27000 Close", "DataItemControl")])
        self.assertEqual(self.view(table).position, "unknown")


class DualMonitorSurfaceTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        self.handle = 66548
        self.chart = SimpleNamespace(BoundingRectangle=SimpleNamespace(left=-1900, top=200, right=1900, bottom=800))
        self.reader = WindowsAccountReader(dict(region=dict(left=1683, top=288, width=74, height=564)))
        self.reader.chart = self.chart
        self.reader.window = SimpleNamespace(NativeWindowHandle=self.handle)
        def control():
            return SimpleNamespace(IsEnabled=True, IsOffscreen=False,
                                   BoundingRectangle=SimpleNamespace(left=0, top=0, right=120, bottom=34))
        self.buy, self.sell, self.qty = control(), control(), control()
        self.reader._quote_surface = Mock(return_value=(True, "card verified"))
        self.reader.quote_controls = [((1064, 188), self.buy), ((904, 188), self.sell), ((984, 188), self.qty)]
        self.covered = set()
        self.modal_at = set()
        controls = dict(self.reader.quote_controls)
        self.reader.auto = SimpleNamespace(
            WindowFromPoint=lambda x, y: 99 if (x, y) in self.covered else 77,
            GetAncestor=lambda handle, flag: 999 if handle == 99 else self.handle,
            ControlFromPoint=lambda x, y: SimpleNamespace(GetParentControl=lambda: None) if (x, y) in self.modal_at else controls.get((x, y), self.chart),
            ControlsAreSame=lambda a, b: a is b)

    def test_spanning_two_monitors_is_supported_and_region_is_clipped(self):
        clear, bounds, detail = self.reader._surface_clear()
        self.assertTrue(clear)
        self.assertEqual(bounds[0], -1900)
        self.assertEqual(intersect_scan(self.reader.cfg["region"], bounds), (1683, 288, 1757, 800))

    def test_other_window_covering_an_order_button_blocks(self):
        self.covered.add((1064, 188))
        self.assertFalse(self.reader._surface_clear()[0])

    def test_other_window_covering_scan_area_blocks(self):
        self.covered.add((1683, 288))
        self.assertFalse(self.reader._surface_clear()[0])

    def test_modal_inside_same_chrome_window_still_blocks(self):
        self.reader._quote_surface.return_value = (False, "dimmed or covered quote pixels")
        self.assertFalse(self.reader._surface_clear()[0])

    def test_chrome_element_from_point_is_never_used(self):
        self.reader.auto.ControlFromPoint = Mock(side_effect=AssertionError("Unstable UIA point lookup"))
        self.assertTrue(self.reader._surface_clear()[0])
        self.reader.auto.ControlFromPoint.assert_not_called()

    def test_missing_positive_pixel_evidence_never_grants_entry(self):
        self.reader._quote_surface.return_value = (False, "unrecognized quote appearance")
        self.assertFalse(self.reader._surface_clear()[0])

    def test_window_covering_button_during_pixel_capture_blocks(self):
        def cover(control, point, side):
            self.covered.add(point)
            return True, "previous pixels clear"
        self.reader._quote_surface.side_effect = cover
        self.assertFalse(self.reader._surface_clear()[0])

    def test_disabled_quote_control_cannot_authorize_entry(self):
        self.buy.IsEnabled = False
        self.assertFalse(self.reader._surface_clear()[0])

    def test_missing_scan_overlap_and_negative_coordinates(self):
        self.reader.cfg["region"]["left"] = 3000
        self.assertFalse(self.reader._surface_clear()[0])
        points = region_probes((-1800, 200, -1700, 400))
        self.assertTrue(all(-1800 <= x < -1700 and 200 <= y < 400 for x, y in points))


class EntryIntegrationTests(unittest.TestCase):
    setUp = ticket_tests.TicketGuardTests.setUp
    prepare_run_frames = ticket_tests.TicketGuardTests.prepare_run_frames
    pixel = ticket_tests.TicketGuardTests.pixel
    click = ticket_tests.TicketGuardTests.click
    assert_no_confirmation = ticket_tests.TicketGuardTests.assert_no_confirmation

    def test_selected_tradovate_fill_starts_dynamic_stop_for_exact_contract_and_account(self):
        from decimal import Decimal
        from post_entry_verification import PositionEvidence, WorkingOrderEvidence

        baseline = AccountView(999, "Operator selected", "Tradovate", "flat", 1, 0,
                               foreground=True, page_ok=True, execution_contract="MNQZ2026")
        position = PositionEvidence("MNQZ6", "buy", 1, Decimal("27000.00"), None, None)
        exits = (
            WorkingOrderEvidence("MNQZ6", "sell", 1, "limit", "working", "51", limit_price=Decimal("27010.00")),
            WorkingOrderEvidence("MNQZ6", "sell", 1, "stop", "working", "52", stop_price=Decimal("26992.50")),
        )
        observed = replace(baseline, observed_at=1001, position="open", working_orders=2,
                           position_evidence=(position,), working_order_evidence=exits)
        for options, starts_at in (({"dynamic_paper_stop": True}, 1000), ({"lh_dynamic_stop": True}, 1001.1)):
            with self.subTest(options=options):
                check = self.bot.PostEntryCheck("buy", {}, baseline, 1000, {"take_profit": 40, "stop_loss": 30},
                                                selected_tradovate=True, **options)
                monitor, journal = Mock(), Mock()
                self.assertFalse(check.poll(replace(observed, execution_contract="NQZ2026"), monitor, journal, 1001.1))
                self.assertFalse(check.poll(replace(observed, account="Other account"), monitor, journal, 1001.1))
                journal.record.assert_not_called()
                self.assertFalse(check.poll(observed, monitor, journal, 1001.1))
                self.assertEqual(check.paper_stop.execution_contract, "MNQZ2026")
                self.assertEqual(check.paper_stop.bracket.stop.order_id, "52")
                self.assertEqual(check.paper_stop.started_at, starts_at)
                monitor.amend_working_protection.assert_not_called()

    def test_guard_required(self):
        self.assertFalse(self.bot.enter(self.cfg, "buy"))
        self.bot.pyautogui.click.assert_not_called()

    def test_guard_blocks_both_directions(self):
        self.guard.claim.return_value = False
        for side in ("buy", "sell"):
            self.assertIsNone(self.bot.enter(self.cfg, side, guard=self.guard))
        self.bot.pyautogui.click.assert_not_called()

    def test_reservation_before_click(self):
        self.cfg.update(use_ticket=False)
        events = []
        self.guard.claim.side_effect = lambda: events.append("reserve") or True
        self.bot.pyautogui.click.side_effect = lambda *args: events.append("click")
        self.assertTrue(self.bot.enter(self.cfg, "buy", guard=self.guard))
        self.assertEqual(events, ["reserve", "click"])

    def test_order_timeout_is_logged_once_and_late_evidence_can_confirm(self):
        from position_guard import OrderAcknowledgment

        pending = self.bot.PendingOrderCheck("buy", {"signal_id": "sample"}, 10.)
        self.assertFalse(pending.poll(None, self.journal, 14.9))
        self.journal.record.assert_not_called()
        self.assertFalse(pending.poll(None, self.journal, 15.))
        self.assertFalse(pending.poll(None, self.journal, 16.))
        self.journal.record.assert_called_once_with("order_unverified", side="buy",
                                                    reason="acknowledgment_timeout", signal_id="sample")
        view = AccountView(14.95, broker="Paper Trading", position="open", account_type="paper")
        self.assertTrue(pending.poll(OrderAcknowledgment("position_open", view), self.journal, 16.2))
        self.journal.record.assert_called_with("order_acknowledged", side="buy", evidence="position_open",
                                               observed_at=14.95, account_type="paper", broker="Paper Trading",
                                               position="open", working_orders=None, after_timeout=True, signal_id="sample")

    def test_post_entry_requires_same_account_fresh_proof_and_journals_it_once(self):
        from decimal import Decimal
        from post_entry_verification import PositionEvidence, WorkingOrderEvidence

        at = self.bot.time.monotonic() - 1
        baseline = AccountView(at - .2, "test-account", "Paper Trading", "flat", 1, 0,
                               page_ok=True, execution_contract="NQZ2026")
        position = PositionEvidence("NQZ2026", "buy", 1, Decimal("27706.75"), Decimal("27715.25"), Decimal("27697.75"))
        exits = (WorkingOrderEvidence("NQZ2026", "sell", 1, "take profit", "working", "101", limit_price=position.take_profit),
                 WorkingOrderEvidence("NQZ2026", "sell", 1, "stop loss", "working", "102", stop_price=position.stop_loss))
        opened = replace(baseline, observed_at=at + .2, position="open", working_orders=2,
                         position_evidence=(position,))
        proof = replace(opened, observed_at=at + .3, working_order_evidence=exits)
        monitor = Mock()
        monitor.verify_working_protection.return_value = proof
        check = self.bot.PostEntryCheck("buy", {"attempt_id": "one"}, baseline, at)
        self.assertFalse(check.poll(replace(opened, account="other"), monitor, self.journal, self.bot.time.monotonic()))
        self.assertFalse(check.poll(replace(opened, observed_at=at), monitor, self.journal, self.bot.time.monotonic()))
        monitor.verify_working_protection.assert_not_called()
        self.assertTrue(check.poll(opened, monitor, self.journal, self.bot.time.monotonic()))
        self.assertTrue(check.finish(self.journal, "stopped_before_verification"))
        self.journal.record.assert_called_once()
        record = self.journal.record.call_args
        self.assertEqual(record.args, ("post_entry_verification",))
        self.assertEqual(record.kwargs["attempt_id"], "one")
        self.assertTrue(record.kwargs["protection_verified"])
        self.assertEqual(record.kwargs["fill_price"], "27706.75")
        self.assertEqual(record.kwargs["stop_loss_order_id"], "102")

    def test_post_entry_timeout_preserves_priced_fill_without_asserting_protection(self):
        from decimal import Decimal
        from post_entry_verification import PositionEvidence

        baseline = AccountView(10.0, "test-account", "Paper Trading", "flat", 1, 0,
                               page_ok=True, execution_contract="NQZ2026")
        position = PositionEvidence("NQZ2026", "sell", 1, Decimal("27000.00"))
        opened = replace(baseline, observed_at=11.1, position="open", working_orders=0,
                         position_evidence=(position,))
        monitor = Mock()
        check = self.bot.PostEntryCheck("sell", {}, baseline, 11.0)
        self.assertFalse(check.poll(opened, monitor, self.journal, 11.2))
        self.assertTrue(check.poll(opened, monitor, self.journal, 19.0))
        monitor.verify_working_protection.assert_not_called()
        record = self.journal.record.call_args.kwargs
        self.assertTrue(record["fill_verified"])
        self.assertFalse(record["protection_verified"])
        self.assertEqual(record["outcome"], "observation_timeout")

    def test_post_entry_reanchors_once_and_waits_for_exact_working_prices(self):
        from decimal import Decimal
        from post_entry_verification import PositionEvidence, WorkingOrderEvidence

        clock = self.bot.time
        baseline = AccountView(999.0, "test-account", "Paper Trading", "flat", 1, 0,
                               page_ok=True, execution_contract="NQZ2026")
        initial = PositionEvidence("NQZ2026", "buy", 1, Decimal("27706.75"), Decimal("27715.25"), Decimal("27697.75"))
        corrected = replace(initial, take_profit=Decimal("27716.75"), stop_loss=Decimal("27699.25"))

        def view(position, when, active=False):
            orders = (WorkingOrderEvidence("NQZ2026", "sell", 1, "take profit", "working", "101", limit_price=position.take_profit),
                      WorkingOrderEvidence("NQZ2026", "sell", 1, "stop loss", "working", "102", stop_price=position.stop_loss))
            return replace(baseline, observed_at=when, position="open", working_orders=2,
                           position_evidence=(position,), working_order_evidence=orders if active else None)

        monitor = Mock()
        monitor.verify_working_protection.side_effect = [view(initial, 1000.3, True), view(corrected, 1001.3, True)]
        monitor.amend_working_protection.return_value = "SUBMITTED"
        check = self.bot.PostEntryCheck("buy", {"attempt_id": "one"}, baseline, 1000.0,
                                       {"take_profit": 40, "stop_loss": 30})
        clock.now = 1000.5
        self.assertFalse(check.poll(view(initial, 1000.2), monitor, self.journal, clock.monotonic()))
        monitor.amend_working_protection.assert_called_once()
        plan = monitor.amend_working_protection.call_args.args[1]
        self.assertEqual((plan.take_profit, plan.stop_loss), (corrected.take_profit, corrected.stop_loss))
        clock.now = 1001.5
        self.assertTrue(check.poll(view(corrected, 1001.2), monitor, self.journal, clock.monotonic()))
        monitor.amend_working_protection.assert_called_once()
        records = self.journal.record.call_args_list
        self.assertEqual([record.args[0] for record in records], ["post_entry_bracket_before_reanchor",
                         "post_entry_bracket_reanchor", "post_entry_verification"])
        self.assertEqual((records[0].kwargs["actual_tp_ticks"], records[0].kwargs["actual_sl_ticks"]), (34, 36))
        self.assertEqual((records[-1].kwargs["actual_tp_ticks"], records[-1].kwargs["actual_sl_ticks"]), (40, 30))
        self.assertTrue(records[-1].kwargs["protection_verified"])

    def test_tradovate_exact_working_pair_is_written_to_local_journal(self):
        from decimal import Decimal
        from bot_journal import RunJournal
        from post_entry_verification import PositionEvidence, WorkingOrderEvidence

        baseline = AccountView(999.0, "fixture simulator", "Tradovate", "flat", 1, 0,
                               page_ok=True, execution_contract="NQZ2026", account_type="tradovate_demo",
                               broker_environment="DEMO", broker_account_origin="INDEPENDENT_DEMO")
        position = PositionEvidence("NQZ6", "sell", 1, Decimal("27692.00"))
        working = (WorkingOrderEvidence("NQZ6", "buy", 1, "limit", "working", "901", limit_price=Decimal("27682.00")),
                   WorkingOrderEvidence("NQZ6", "buy", 1, "stop", "working", "902", stop_price=Decimal("27699.50")))
        opened = replace(baseline, observed_at=1000.2, position="open", position_evidence=(position,))
        monitor = Mock()
        monitor.verify_working_protection.return_value = replace(opened, observed_at=1000.3,
                            working_order_evidence=working, working_orders=2)
        clock = self.bot.time
        clock.now = 1000.5
        check = self.bot.PostEntryCheck("sell", {"attempt_id": "offline-fixture"}, baseline, 1000.0,
                                        {"take_profit": 40, "stop_loss": 30})

        with tempfile.TemporaryDirectory() as folder:
            with RunJournal("offline-tradovate-bracket", True, {}, folder=folder) as journal:
                self.assertFalse(check.poll(replace(opened, broker_environment=None), monitor, journal, clock.monotonic()))
                monitor.verify_working_protection.assert_not_called()
                self.assertTrue(check.poll(opened, monitor, journal, clock.monotonic()))
                path = journal.path
            records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        record, = (event for event in records if event["event"] == "post_entry_verification")
        self.assertEqual(record["attempt_id"], "offline-fixture")
        self.assertEqual((record["actual_tp_ticks"], record["actual_sl_ticks"]), (40, 30))
        self.assertTrue(record["protection_verified"])
        self.assertTrue(record["distances_match"])
        self.assertEqual((record["take_profit_order_id"], record["stop_loss_order_id"]), ("901", "902"))
        monitor.amend_working_protection.assert_not_called()

    def test_ib3c_retains_initial_adverse_quote_while_reanchoring_original_exits(self):
        from decimal import Decimal
        from post_entry_verification import PaperStopAdjustment, PositionEvidence, WorkingOrderEvidence
        from unittest.mock import patch

        clock = self.bot.time
        baseline = AccountView(999.0, "test-account", "Paper Trading", "flat", 1, 0, foreground=True,
                               page_ok=True, execution_contract="NQZ2026", account_type="paper")
        initial = PositionEvidence("NQZ2026", "buy", 1, Decimal("27000.00"), Decimal("27008.50"), Decimal("26991.00"))
        corrected = replace(initial, take_profit=Decimal("27010.00"), stop_loss=Decimal("26992.50"))
        tightened = replace(corrected, stop_loss=Decimal("26996.00"))

        def view(position, when, mark, *, orders=False):
            active = (WorkingOrderEvidence("NQZ2026", "sell", 1, "take profit", "working", "101", limit_price=position.take_profit),
                      WorkingOrderEvidence("NQZ2026", "sell", 1, "stop loss", "working", "102", stop_price=position.stop_loss))
            return replace(baseline, observed_at=when, position="open", working_orders=2, position_evidence=(position,),
                           paper_quote=(Decimal(mark), Decimal(mark) + Decimal("0.25")), paper_quote_at=when,
                           working_order_evidence=active if orders else None)

        monitor = Mock()
        monitor.verify_working_protection.side_effect = [view(initial, 1002.2, "26998", orders=True),
                                                          view(initial, 1003.2, "26999", orders=True),
                                                          view(corrected, 1006.2, "26999", orders=True)]
        monitor.amend_working_protection.side_effect = ["POSITION_EDITOR_CONFIRM_UNAVAILABLE", "SUBMITTED", "SUBMITTED"]
        check = self.bot.PostEntryCheck("buy", {}, baseline, 1000.0, {"take_profit": 40, "stop_loss": 30},
                                        dynamic_paper_stop=True)
        # The test loader gives the runner its own import scope.
        with patch.dict(self.bot.Ib3cPaperStop.poll.__globals__, {"time": clock}):
            clock.now = 1002.5
            self.assertFalse(check.poll(view(initial, 1002.1, "26998"), monitor, self.journal, clock.monotonic()))
            clock.now = 1003.5
            self.assertFalse(check.poll(view(initial, 1003.1, "26999"), monitor, self.journal, clock.monotonic()))
            clock.now = 1006.5
            self.assertFalse(check.poll(view(corrected, 1006.1, "26999"), monitor, self.journal, clock.monotonic()))
            request = monitor.amend_working_protection.call_args.args[1]
            self.assertEqual(request, PaperStopAdjustment(tightened.take_profit, tightened.stop_loss))
            self.assertFalse(check.poll(view(tightened, 1012.0, "26998", orders=True), monitor, self.journal, 1012.1))
        self.assertEqual(monitor.amend_working_protection.call_count, 3)
        verification, = (call for call in self.journal.record.call_args_list if call.args == ("post_entry_verification",))
        self.assertTrue(verification.kwargs["initial_bracket_verified"])
        self.assertEqual((verification.kwargs["actual_tp_ticks"], verification.kwargs["actual_sl_ticks"]), (40, 30))
        self.assertEqual(self.journal.record.call_args.args, ("ib3c_dynamic_stop_verified",))
        self.assertEqual(self.journal.record.call_args.kwargs["step"], "cut_loss")

    def test_ib3c_reanchors_initial_bracket_and_journals_both_working_orders(self):
        from decimal import Decimal
        from bot_journal import RunJournal
        from post_entry_verification import FillRelativeBracket, PositionEvidence, WorkingOrderEvidence

        clock = self.bot.time
        for side in ("buy", "sell"):
            with self.subTest(side=side), tempfile.TemporaryDirectory() as folder:
                sign = 1 if side == "buy" else -1
                fill = Decimal("25236.00")
                baseline = AccountView(999, "test-account", "Paper Trading", "flat", 1, 0,
                                       foreground=True, page_ok=True, execution_contract="NQZ2026", account_type="paper")
                initial = PositionEvidence("NQZ2026", side, 1, fill, fill + sign * Decimal("14.75"),
                                           fill - sign * Decimal("2.75"))
                wanted = replace(initial, take_profit=fill + sign * 10, stop_loss=fill - sign * Decimal("7.50"))

                def view(position, at, has_orders=False):
                    orders = (WorkingOrderEvidence("NQZ2026", "sell" if sign == 1 else "buy", 1, "take profit",
                                                   "working", "501", limit_price=position.take_profit),
                              WorkingOrderEvidence("NQZ2026", "sell" if sign == 1 else "buy", 1, "stop loss",
                                                   "working", "502", stop_price=position.stop_loss))
                    return replace(baseline, observed_at=at, position="open", working_orders=2 if has_orders else 0,
                                   position_evidence=(position,), working_order_evidence=orders if has_orders else None)

                monitor = Mock()
                monitor.verify_working_protection.side_effect = [view(initial, 1002.3, True),
                                                                  view(wanted, 1003.3, True)]
                monitor.amend_working_protection.return_value = "SUBMITTED"
                check = self.bot.PostEntryCheck(side, {"attempt_id": "offline-fixture"}, baseline, 1000,
                                                {"take_profit": 40, "stop_loss": 30}, dynamic_paper_stop=True)
                with RunJournal("offline-ib3c-paper-bracket", True, {}, folder=folder) as journal:
                    clock.now = 1002.5
                    self.assertFalse(check.poll(view(initial, 1002.1), monitor, journal, clock.monotonic()))
                    clock.now = 1003.5
                    self.assertFalse(check.poll(view(wanted, 1003.1), monitor, journal, clock.monotonic()))
                    path = journal.path
                monitor.amend_working_protection.assert_called_once()
                plan = monitor.amend_working_protection.call_args.args[1]
                self.assertEqual(plan, FillRelativeBracket(wanted.take_profit, wanted.stop_loss))
                recorded = {record["event"]: record for record in map(json.loads, path.read_text(encoding="utf-8").splitlines())}
                before = recorded["post_entry_bracket_before_reanchor"]
                self.assertEqual((before["actual_tp_ticks"], before["actual_sl_ticks"]), (59, 11))
                proof = recorded["post_entry_verification"]
                self.assertEqual(proof["attempt_id"], "offline-fixture")
                self.assertEqual((proof["actual_tp_ticks"], proof["actual_sl_ticks"]), (40, 30))
                self.assertEqual((Decimal(proof["fill_price"]), Decimal(proof["take_profit"]), Decimal(proof["stop_loss"])),
                                 (fill, wanted.take_profit, wanted.stop_loss))
                self.assertTrue(proof["initial_bracket_verified"])
                self.assertTrue(proof["protection_verified"])
                self.assertEqual((proof["take_profit_status"], proof["stop_loss_status"]), ("working", "working"))
                self.assertEqual((proof["take_profit_order_id"], proof["stop_loss_order_id"]), ("501", "502"))

    def test_ticket_rechecks_position(self):
        self.guard.still_flat.return_value = False
        self.assertFalse(self.bot.enter(self.cfg, "buy", guard=self.guard))
        self.assert_no_confirmation()

    def test_run_discards_when_open(self):
        self.guard.observe.return_value = False
        self.guard.reason = "BLOCKED: open position"
        self.bot.load = Mock(return_value=self.cfg)
        self.bot.enter = Mock()
        self.prepare_run_frames()
        self.bot.run()
        self.bot.enter.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()

    def test_full_test_loop_with_real_gate_blocks_buy_and_sell_from_clipped_position(self):
        from contextlib import contextmanager
        from signal_tracker import Marker
        import numpy as np
        table = ClippedTableTests().node(children=[ClippedTableTests().node(
            "CME_MINI:NQ1! Short 1 27,100.00 Close", "DataItemControl")])
        table_data = WindowsAccountReader(self.cfg)._table_data(table)
        outer = self

        class Monitor:
            @property
            def latest(self):
                payload = dict(account="test", broker="Paper Trading", foreground=True,
                               page_ok=True, quantity=1, working_orders=0,
                               positions_selected=True, position_count=None)
                payload.update(table_data)
                return parse_view(payload, outer.bot.time.now, outer.cfg)

        gate = PositionGate(self.cfg, Monitor(), None, dry=True, clock=lambda: self.bot.time.now)

        @contextmanager
        def session(cfg, dry):
            yield gate

        self.bot.position_session = session
        self.bot.load = Mock(return_value=self.cfg)
        self.bot.keyboard.is_pressed.side_effect = [False, False, False, True]
        capture = self.bot.mss.MSS.return_value.__enter__ = Mock()
        self.bot.mss.MSS.return_value.__exit__ = Mock(return_value=False)
        capture.return_value.grab = Mock(return_value=np.zeros((120, 80, 4), dtype=np.uint8))
        self.bot.find_markers = Mock(return_value=[])
        buy = Marker("buy", 20, 30, 15, 20, 26, 31, 60)
        sell = Marker("sell", 20, 30, 15, 20, 26, 31, 60)
        self.bot.choose_signal = Mock(side_effect=[(buy, []), (sell, []), (buy, [])])
        self.bot.run(dry=True)
        events = self.journal.record.call_args_list
        skipped = [call.kwargs["reason"] for call in events if call.args[0] == "signal_skipped"]
        self.assertEqual(len(skipped), 3)
        self.assertTrue(all("open position" in reason for reason in skipped))
        self.assertFalse(any(call.args[0] in ("signal_selected", "test_signal", "click_attempt") for call in events))
        self.assertEqual(gate.phase, "open")
        self.bot.pyautogui.click.assert_not_called()

    def test_full_test_loop_refreshes_negative_visual_snapshot_for_new_signal(self):
        from contextlib import contextmanager
        from signal_tracker import Marker
        import numpy as np
        outer = self
        class Monitor:
            calls = 0
            def view(self, clear):
                outer.bot.time.now += .15
                return AccountView(outer.bot.time.now, "test", "Paper Trading", "flat",
                                   1, 0, True, True, "fixture", (10, 20), (30, 20), clear)
            @property
            def latest(self):
                return self.view(False)
            def fresh(self):
                self.calls += 1
                return self.view(self.calls >= 2)
        monitor = Monitor()
        gate = PositionGate(self.cfg, monitor, None, dry=True, clock=lambda: self.bot.time.now)
        gate.observe(monitor.view(True))
        gate.observe(monitor.view(True))
        @contextmanager
        def session(cfg, dry):
            yield gate
        self.bot.position_session = session
        self.bot.load = Mock(return_value=self.cfg)
        self.cfg["use_ticket"] = False
        self.bot.keyboard.is_pressed.side_effect = [False, False, True]
        capture = self.bot.mss.MSS.return_value.__enter__ = Mock()
        self.bot.mss.MSS.return_value.__exit__ = Mock(return_value=False)
        capture.return_value.grab = Mock(return_value=np.zeros((120, 80, 4), dtype=np.uint8))
        buy = Marker("buy", 20, 30, 15, 20, 26, 31, 60)
        self.bot.find_markers = Mock(side_effect=[[], [], [buy], []])
        self.bot.choose_signal = Mock(side_effect=[(None, []), (buy, [])])
        self.bot.run(dry=True)
        events = self.journal.record.call_args_list
        self.assertTrue(any(c.args[0] == "test_signal" for c in events))
        rechecks = [c for c in events if c.args[0] == "signal_guard_recheck"]
        self.assertEqual(len(rechecks), 1)
        self.assertTrue(rechecks[0].kwargs["entry_allowed"])
        self.assertEqual(monitor.calls, 2)
        self.assertEqual(gate.phase, "flat")
        self.bot.pyautogui.click.assert_not_called()

    def test_timed_diagnostic_is_test_only(self):
        self.bot.run = Mock()
        self.bot.main(["test", "--test-seconds", "3", "--strategy", "1sec-after-3bars"])
        self.bot.run.assert_called_once_with(dry=True, strategy_tag="1sec-after-3bars", test_seconds=3.0)
        self.bot.run.reset_mock()
        import contextlib, io
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.bot.main(["run", "--test-seconds", "3"])
        self.bot.run.assert_not_called()

    def test_timed_test_stops_without_clicks(self):
        self.bot.load = Mock(return_value=self.cfg)
        self.bot.keyboard.is_pressed.return_value = False
        self.bot.enter = Mock()
        capture = self.bot.mss.MSS.return_value.__enter__ = Mock()
        self.bot.mss.MSS.return_value.__exit__ = Mock(return_value=False)
        import numpy as np
        capture.return_value.grab = Mock(return_value=np.zeros((120, 80, 4), dtype=np.uint8))
        self.bot.find_markers = Mock(return_value=[])
        self.bot.run(dry=True, test_seconds=0.05)
        self.bot.enter.assert_not_called()
        self.bot.pyautogui.click.assert_not_called()
