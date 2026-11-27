"""Exact permitted chart descriptions; simulated accessibility controls."""
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from position_guard import (AccountMonitor, AccountView, EntryDispatchBlocked, PositionGate, WindowsAccountReader,
                            _PaperPositionSnapshot, configuration_errors)
from post_entry_verification import FillRelativeBracket, PaperStopAdjustment, PositionEvidence, WorkingOrderEvidence


PRESET = "ROI MARKET40/30"
SCOPED_CFG = {"position_guard": {"account": "test-account", "broker": "Paper Trading", "paper_only": True,
                                "window_title": "test", "page_url": "https://www.tradingview.com/chart/test/",
                                "chart_name": "Chart #4", "chart_description": "Chart for CME_MINI:NQZ2026, 1 second",
                                "expected_quote_preset": PRESET, "expected_execution_contract": "NQZ2026"}}


class QuoteDescriptionTests(unittest.TestCase):
    def reader(self, description, quantity="1"):
        def node(name, kind, x, y, w, h):
            return SimpleNamespace(Name=name, ControlTypeName=kind, IsOffscreen=False,
                                   BoundingRectangle=SimpleNamespace(left=x, top=y, right=x+w, bottom=y+h),
                                   GetChildren=lambda: [])
        text = node(quantity, "TextControl", 976, 265, 10, 16)
        group = node("", "GroupControl", 971, 263, 25, 22)
        sell = node("", "GroupControl", 844, 251, 120, 34)
        buy = node("", "GroupControl", 1003, 251, 121, 34)
        parent = node("", "GroupControl", 844, 251, 280, 34)
        parent.GetChildren = lambda: [sell, group, buy]
        group.GetChildren = lambda: [text]
        group.GetParentControl = lambda: parent
        text.GetParentControl = lambda: group
        image = node(description, "ImageControl", 835, 219, 1018, 500)
        cfg = dict(position_guard=dict(chart_description="Chart for CME_MINI:NQ1!, 1 second",
                                       chart_descriptions=["Chart for CME_MINI:NQZ2026, 1 second"]))
        reader = WindowsAccountReader(cfg)
        reader.chart = node("Chart #4", "GroupControl", 835, 219, 1018, 500)
        reader.chart.GetChildren = lambda: [image, parent]
        return reader

    def test_both_explicit_nq_symbols_are_recognized_on_one_second_chart(self):
        for symbol in ("NQ1!", "NQZ2026"):
            reader = self.reader(f"Chart for CME_MINI:{symbol}, 1 second")
            self.assertEqual(reader._quote_widget(), (1, (1009, 268), (850, 268)))

    def test_other_contract_or_timeframe_is_not_silently_accepted(self):
        for description in ("Chart for CME_MINI:MNQZ2026, 1 second", "Chart for CME_MINI:NQZ2026, 5 seconds"):
            reader = self.reader(description)
            self.assertEqual(reader._quote_widget(), (None, None, None))
            self.assertIn("Unexpected chart", reader.quantity_detail)

    def test_quantity_is_read_as_displayed_instead_of_coerced_to_one(self):
        reader = self.reader("Chart for CME_MINI:NQZ2026, 1 second", quantity="2")
        self.assertEqual(reader._quote_widget()[0], 2)

    def preset_reader(self):
        reader = self.reader("Chart for CME_MINI:NQZ2026, 1 second")
        reader.binding["expected_quote_preset"] = PRESET
        reader._surface_clear = Mock(return_value=(True, (835, 219, 1853, 719), "visible"))
        reader._quote_widget()
        return reader, tuple(control for _, control in reader.quote_controls[:2])

    def label(self, control, text, *, offscreen=False):
        return SimpleNamespace(Name=text, ControlTypeName="TextControl", IsOffscreen=offscreen,
                               BoundingRectangle=control.BoundingRectangle, GetChildren=lambda: [])

    def test_quote_preset_proof_requires_both_cards_and_survives_aggregated_names(self):
        reader, (buy, sell) = self.preset_reader()
        buy.GetChildren = lambda: [self.label(buy, "26,516.00"), self.label(buy, PRESET)]
        sell.GetChildren = lambda: [self.label(sell, "26,472.00 ROI MARKET40/30 44.00")]
        result = reader._entry_data()
        self.assertTrue(result["entry_surface_clear"])
        self.assertEqual(result["quote_preset"], PRESET)
        self.assertEqual(result["paper_quote"], (Decimal("26472.00"), Decimal("26516.00")))
        buy.GetChildren = lambda: [self.label(buy, "26,516.00"), self.label(buy, "26,516.25"), self.label(buy, PRESET)]
        self.assertIsNone(reader._entry_data()["paper_quote"])

    def test_operator_preset_is_discovered_from_both_visible_quote_cards(self):
        reader, (buy, sell) = self.preset_reader()
        reader.binding.pop("expected_quote_preset")
        reader.binding["use_selected_quote_preset"] = True
        buy.GetChildren = lambda: [self.label(buy, "26,516.00 My preset 2")]
        sell.GetChildren = lambda: [self.label(sell, "26,515.25 My preset 2 0.75")]
        self.assertEqual(reader._entry_data()["quote_preset"], "My preset 2")
        for label in ("26,515.25", "26,515.25 Different preset"):
            sell.GetChildren = lambda: [self.label(sell, label)]
            view = reader._entry_data()
            self.assertFalse(view["entry_surface_clear"])
            self.assertIsNone(view["quote_preset"])

    def test_wrong_missing_hidden_conflicting_or_other_chart_preset_is_blocked(self):
        for invalid in ("different", "missing", "hidden", "conflicting", "different pane"):
            with self.subTest(invalid=invalid):
                reader, (buy, sell) = self.preset_reader()
                buy.GetChildren = lambda: [self.label(buy, PRESET)]
                sell.GetChildren = lambda: [self.label(sell, PRESET)]
                if invalid == "different":
                    sell.GetChildren = lambda: [self.label(sell, "ROI LIMIT410/80")]
                if invalid == "missing":
                    sell.Name = PRESET  # A generic/ARIA label supplies no visible text proof.
                    sell.GetChildren = lambda: []
                if invalid == "hidden":
                    sell.GetChildren = lambda: [self.label(sell, PRESET, offscreen=True)]
                if invalid == "conflicting":
                    sell.GetChildren = lambda: [self.label(sell, PRESET), self.label(sell, "ROI LIMIT410/80")]
                if invalid == "different pane":
                    reader.chart.Name = "Chart #1"
                result = reader._entry_data()
                self.assertFalse(result["entry_surface_clear"])
                self.assertIsNone(result["quote_preset"])
                self.assertEqual(result["quantity"], 1)

    def test_reads_timed_exit_quote_independently_of_entry_hit_test_and_preset(self):
        reader, (buy, sell) = self.preset_reader()
        reader._surface_clear.return_value = (False, (835, 219, 1853, 719), "entry covered")
        buy.GetChildren = lambda: [self.label(buy, "26,516.25")]
        sell.GetChildren = lambda: [self.label(sell, "26,516.00")]
        result = reader._entry_data()
        self.assertFalse(result["entry_surface_clear"])
        self.assertIsNone(result["quote_preset"])
        self.assertEqual(result["paper_quote"], (Decimal("26516.00"), Decimal("26516.25")))
        self.assertIsNotNone(result["paper_quote_at"])

    def test_unconfigured_reader_does_not_require_a_preset_label(self):
        reader, _ = self.preset_reader()
        del reader.binding["expected_quote_preset"]
        self.assertTrue(reader._entry_data()["entry_surface_clear"])

    def test_dynamic_confirmation_reads_bound_prices_without_entry_hit_test(self):
        reader, (buy, sell) = self.preset_reader()
        reader.binding["paper_only"] = True
        buy.GetChildren = lambda: [self.label(buy, "26,516.25")]
        sell.GetChildren = lambda: [self.label(sell, "26,516.00")]
        contract, quote, observed_at = reader._paper_stop_quote()
        self.assertEqual((contract, quote), ("NQZ2026", (Decimal("26516.00"), Decimal("26516.25"))))
        self.assertIsNotNone(observed_at)
        reader._surface_clear.assert_not_called()

    def test_paper_exit_reads_fresh_prices_without_walking_an_unchanged_chart_again(self):
        reader, (buy, sell) = self.preset_reader()
        reader.binding.update(paper_only=True, expected_execution_contract="NQZ2026")
        buy.GetChildren = lambda: [self.label(buy, "26,516.25")]
        sell.GetChildren = lambda: [self.label(sell, "26,516.00")]
        image = reader.chart.GetChildren()[0]
        with patch.object(reader, "_quote_widget", wraps=reader._quote_widget) as discover:
            first = reader._paper_stop_quote()
            buy.GetChildren = lambda: [self.label(buy, "26,516.50")]
            second = reader._paper_stop_quote()
            self.assertEqual((first[1][1], second[1][1]), (Decimal("26516.25"), Decimal("26516.50")))
            discover.assert_called_once()
            image.Name = "Chart for CME_MINI:NQH2027, 1 second"
            self.assertEqual(reader._paper_stop_quote(), (None, None, None))
            self.assertEqual(discover.call_count, 2)

    def test_selected_tradovate_reads_both_semantic_quote_sides_on_the_exact_dated_pane(self):
        for contract in ("NQZ2026", "MNQZ2026"):
            with self.subTest(contract=contract):
                description = f"Chart for CME_MINI:{contract}, 1 second"
                reader = self.reader(description)
                reader.binding.update(account_detection="active", pin_selected_account=True,
                                      account="Selected account", broker="Tradovate", tradovate_market_ticket=True,
                                      expected_execution_contract=contract, chart_description=description,
                                      chart_descriptions=[description])
                reader._quote_widget()
                buy, sell = (control for _, control in reader.quote_controls[:2])
                buy.GetChildren = lambda: [self.label(buy, "Buy 26,516.25")]
                sell.GetChildren = lambda: [self.label(sell, "Sell"), self.label(sell, "26,516.00")]
                observed = reader._execution_stop_quote()
                self.assertEqual(observed[:2], (contract, (Decimal("26516.00"), Decimal("26516.25"))))
                self.assertIsNotNone(observed[2])
                buy.GetChildren = lambda: [self.label(buy, "26,516.25")]
                self.assertEqual(reader._execution_stop_quote(), (contract, None, None))
                buy.GetChildren = lambda: [self.label(buy, "Buy 26,516.13")]
                self.assertEqual(reader._execution_stop_quote(), (contract, None, None))
                reader.chart.GetChildren()[0].Name = "Chart for CME_MINI:NQH2027, 1 second"
                self.assertEqual(reader._execution_stop_quote(), (None, None, None))

    def test_paper_monitor_prioritizes_exit_quotes_then_refreshes_entry_when_flat(self):
        reader = Mock()
        monitor = AccountMonitor(SCOPED_CFG, reader_factory=lambda _: reader)
        monitor.inspect_trade_details = True
        opened = AccountView(100, "test-account", "Paper Trading", "open", 1, 2, True, True, account_type="paper")
        closed = replace(opened, observed_at=101, position="flat", working_orders=0)
        monitor._publish(opened)

        def read(*, include_entry, **kwargs):
            if include_entry:
                monitor.stopped.set()
            return closed

        reader.read.side_effect = read
        automation = SimpleNamespace(UIAutomationInitializerInThread=nullcontext)
        with patch.dict("sys.modules", {"uiautomation": automation}):
            monitor._worker()
        self.assertIsNone(monitor.failure)
        self.assertEqual([call.kwargs for call in reader.read.call_args_list], [
            {"include_entry": False, "include_trade_details": True, "include_paper_stop_quote": True},
            {"include_entry": True, "include_trade_details": True},
        ])

    def test_dynamic_confirmation_refuses_crossed_stop_after_initial_safe_quote(self):
        reader = WindowsAccountReader(SCOPED_CFG)
        reader.window = SimpleNamespace(NativeWindowHandle=42)
        reader.auto = SimpleNamespace(GetForegroundWindow=lambda: 42)
        position = PositionEvidence("NQZ2026", "sell", 1, Decimal("27000.00"), Decimal("26990.00"), Decimal("27007.50"))
        opened = AccountView(10, "test-account", "Paper Trading", "open", 1, 2, True, True,
                             execution_contract="NQZ2026", position_evidence=(position,),
                             working_order_evidence=(object(), object()), account_type="paper", paper_quote_at=10,
                             paper_quote=(Decimal("26994.00"), Decimal("26994.25")))
        crossed = replace(opened, paper_quote=(Decimal("26997.00"), Decimal("26997.25")))
        reader.read = Mock(side_effect=(opened, crossed))

        def editor(*_, can_submit, **kwargs):
            self.assertTrue(can_submit())
            self.assertFalse(can_submit())
            return "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED"

        with patch("position_guard.time.monotonic", return_value=10.3), \
             patch("position_guard.amend_paper_bracket", side_effect=editor):
            result = reader.amend_working_protection(opened, PaperStopAdjustment(position.take_profit, Decimal("26997.00")), 12.0)
        self.assertEqual(result, "PAPER_DYNAMIC_STOP_QUOTE_OR_WINDOW_UNVERIFIED:market_at_or_through_stop")
        reader.read.assert_called_with(include_entry=False, include_trade_details=True, include_paper_stop_quote=True)

    def test_fast_account_tabs_wait_for_native_selection_without_the_default_delay(self):
        reader = WindowsAccountReader(SCOPED_CFG)
        old = SimpleNamespace(IsSelected=False, Select=Mock())
        new = SimpleNamespace(IsSelected=True)
        reader._account_tab = Mock(side_effect=(None, old, new))
        with patch("position_guard.time.sleep") as pause:
            self.assertTrue(reader._select_account_tab("orderstatus-working", immediate=True))
        old.Select.assert_called_once_with(waitTime=0)
        pause.assert_called_once_with(.025)

    def test_nq_proof_reuses_fresh_position_but_rereads_working_orders_and_restored_position(self):
        reader = WindowsAccountReader(dict(SCOPED_CFG, ib3c_dynamic_stop=True))
        position = PositionEvidence("NQZ2026", "buy", 1, Decimal("27000"), Decimal("27010"), Decimal("26992.50"))
        orders = (
            WorkingOrderEvidence(position.contract, "sell", 1, "take profit", "working", "501",
                                 limit_price=position.take_profit),
            WorkingOrderEvidence(position.contract, "sell", 1, "stop loss", "working", "502",
                                 stop_price=position.stop_loss),
        )
        view = AccountView(10, "test-account", "Paper Trading", "open", 1, 2, True, True,
                           execution_contract=position.contract, position_evidence=(position,), account_type="paper")
        reader.manager = object()
        ready = SimpleNamespace(IsSelected=True)
        tab = SimpleNamespace(GetSelectionItemPattern=lambda: ready)
        account = SimpleNamespace(Name="test-account")
        reader.broker_control = SimpleNamespace(Name="Paper Trading")
        reader.window = SimpleNamespace(NativeWindowHandle=42)
        reader.auto = SimpleNamespace(GetForegroundWindow=lambda: 42)
        reader._visible = Mock(return_value=True)
        address = SimpleNamespace(Value=SCOPED_CFG["position_guard"]["page_url"])
        reader.address = SimpleNamespace(GetValuePattern=lambda: address)
        reader.paper_position_snapshot = _PaperPositionSnapshot(view, reader.manager, account, tab, address.Value)
        reader._select_account_tab = Mock(return_value=True)
        reader.read = Mock(side_effect=(replace(view, position_evidence=None, working_order_evidence=orders),
                                        replace(view, observed_at=10.4)))
        with patch("position_guard.time.monotonic", return_value=10.3):
            result = reader.inspect_working_protection(view)
            self.assertEqual(result.working_order_evidence, orders)
            account.Name = "other-account"
            self.assertIsNone(reader._recent_paper_position(view))
        self.assertEqual(reader.read.call_count, 2)
        self.assertEqual([c.args[0] for c in reader._select_account_tab.call_args_list],
                         ["orders", "orderstatus-working", "positions"])
        self.assertTrue(all(c.kwargs == {"immediate": True} for c in reader._select_account_tab.call_args_list))

    def test_initial_reanchor_requires_exact_prices_and_live_paper_exits(self):
        reader = WindowsAccountReader(dict(SCOPED_CFG, ib3c_dynamic_stop=True))
        reader.window = SimpleNamespace(NativeWindowHandle=42)
        reader.auto = SimpleNamespace(GetForegroundWindow=lambda: 42)
        position = PositionEvidence("NQZ2026", "buy", 1, Decimal("27000"), Decimal("27012"), Decimal("26994.50"))
        orders = (
            WorkingOrderEvidence("NQZ2026", "sell", 1, "take profit", "working", "501",
                                 limit_price=position.take_profit),
            WorkingOrderEvidence("NQZ2026", "sell", 1, "stop loss", "working", "502",
                                 stop_price=position.stop_loss),
        )
        opened = AccountView(10, "test-account", "Paper Trading", "open", 1, 0, True, True,
                             execution_contract="NQZ2026", position_evidence=(position,), account_type="paper",
                             working_order_evidence=orders, paper_quote_at=10,
                             paper_quote=(Decimal("27001"), Decimal("27001.25")))
        plan = FillRelativeBracket(Decimal("27010"), Decimal("26992.50"))
        reader.read = Mock(side_effect=(opened, replace(opened, paper_quote=(Decimal("27010"), Decimal("27010.25")))))

        def amend(*_, can_submit, initial_ib3c, **kwargs):
            self.assertTrue(initial_ib3c)
            self.assertTrue(can_submit())
            self.assertFalse(can_submit())
            return "PAPER_INITIAL_BRACKET_WINDOW_UNVERIFIED"

        with patch("position_guard.time.monotonic", return_value=10.3), \
             patch("position_guard.amend_paper_bracket", side_effect=amend) as editor:
            self.assertEqual(reader.amend_working_protection(opened, plan, 11),
                             "PAPER_INITIAL_BRACKET_WINDOW_UNVERIFIED:market_at_or_through_target")
            for unsafe_plan in (replace(plan, take_profit=Decimal("27009")), replace(plan, stop_loss=Decimal("26996"))):
                self.assertEqual(reader.amend_working_protection(opened, unsafe_plan, 11),
                                 "PAPER_WORKING_BRACKET_REQUIRED")
            self.assertEqual(reader.amend_working_protection(replace(opened, working_order_evidence=orders[:1]), plan, 11),
                             "PAPER_WORKING_BRACKET_REQUIRED")
        editor.assert_called_once()


class QuotePresetDispatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "position.json"
        self.now = 100.0
        self.monitor = Mock()
        self.monitor.fresh.side_effect = self.view
        self.gate = PositionGate(SCOPED_CFG, self.monitor, self.path, clock=lambda: self.now)

    def view(self, **changes):
        self.now += .15
        return replace(AccountView(self.now, "test-account", "Paper Trading", "flat", 1, 0, True, True,
                                   buy_point=(10, 20), sell_point=(30, 20), entry_surface_clear=True,
                                   chart_bounds=(0, 0, 150, 150), entry_observed_at=self.now, account_type="paper",
                                   execution_contract="NQZ2026", quote_preset=PRESET), **changes)

    def reserve(self, signal_check=None):
        self.assertFalse(self.gate.observe(self.view()))
        self.assertTrue(self.gate.observe(self.view()))
        self.assertTrue(self.gate.claim(before_reserve=signal_check))
        self.assertEqual(json.loads(self.path.read_text())["phase"], "pending")

    def test_new_native_generation_with_same_scope_and_optical_signal_allows_dispatch(self):
        signal_check = Mock(return_value=True)
        self.reserve(signal_check)
        self.assertIsNone(self.gate.paper_dispatch_quote)
        quote = (Decimal("26858.75"), Decimal("26859.25"))
        fresh = self.view(paper_quote=quote, paper_quote_at=self.now + .1)
        self.monitor.fresh.side_effect = [fresh]
        self.gate.mark_order_dispatch()
        self.assertEqual(signal_check.call_count, 2)
        self.assertEqual(self.gate.dispatched_at, self.now)
        self.assertEqual(self.gate.paper_dispatch_quote, (quote, fresh.paper_quote_at))
        self.assertTrue(self.monitor.inspect_trade_details)
        self.assertEqual(json.loads(self.path.read_text())["phase"], "pending")

    def test_missing_preset_proof_blocks_initial_claim(self):
        self.assertFalse(self.gate.observe(self.view(quote_preset=None)))
        self.assertFalse(self.gate.observe(self.view(quote_preset=None)))
        self.monitor.fresh.side_effect = lambda: self.view(quote_preset=None)
        self.assertFalse(self.gate.claim())
        self.assertFalse(self.path.exists())
        self.assertIn("unverified on both Paper quote controls", self.gate.reason)

    def test_matching_preset_on_wrong_dated_contract_blocks_initial_claim(self):
        for _ in range(2):
            self.assertFalse(self.gate.observe(self.view(execution_contract="NQH2027")))
        self.monitor.fresh.side_effect = lambda: self.view(execution_contract="NQH2027")
        self.assertFalse(self.gate.claim())
        self.assertFalse(self.path.exists())

    def test_unverified_mutated_or_reused_proof_after_claim_cancels_only_undispatched_claim(self):
        for changes in ({"quote_preset": "ROI LIMIT410/80"}, {"quote_preset": None},
                        {"execution_contract": "NQH2027"}, {"chart_bounds": (0, 0, 151, 150)},
                        {"buy_point": (11, 20)}, {"account": "other"}, {"page_ok": False},
                        {"entry_observed_at": None}, {"entry_observed_at": "reuse"}):
            with self.subTest(changes=changes):
                self.gate = PositionGate(SCOPED_CFG, self.monitor, self.path, clock=lambda: self.now)
                self.monitor.fresh.side_effect = self.view
                self.reserve()
                if changes.get("entry_observed_at") == "reuse":
                    changes = {"entry_observed_at": self.gate.claimed_view.entry_observed_at}
                self.monitor.fresh.side_effect = lambda: self.view(**changes)
                with self.assertRaisesRegex(EntryDispatchBlocked, "changed before dispatch"):
                    self.gate.mark_order_dispatch()
                self.assertIsNone(self.gate.dispatched_at)
                self.assertIsNone(self.gate.claimed_view)
                self.assertEqual(json.loads(self.path.read_text())["phase"], "flat")

    def test_signal_expiring_during_extra_native_read_rejects_dispatch(self):
        self.reserve(Mock(side_effect=[True, False]))
        with self.assertRaisesRegex(EntryDispatchBlocked, "signal changed or expired"):
            self.gate.mark_order_dispatch()
        self.assertEqual(json.loads(self.path.read_text())["phase"], "flat")

    def test_operator_preset_can_change_between_entries_but_not_during_dispatch(self):
        binding = dict(SCOPED_CFG["position_guard"], account_detection="configured", account_type="paper",
                       entry_requires_foreground=True, use_selected_quote_preset=True)
        binding.pop("expected_quote_preset")
        cfg = {"position_guard": binding}
        self.gate = PositionGate(cfg, self.monitor, self.path, clock=lambda: self.now)
        self.monitor.fresh.side_effect = lambda: self.view(quote_preset="My first preset")
        self.reserve()
        self.monitor.fresh.side_effect = lambda: self.view(quote_preset="My second preset")
        with self.assertRaisesRegex(EntryDispatchBlocked, "quote preset or bound chart changed"):
            self.gate.mark_order_dispatch()
        self.assertIsNone(self.gate.dispatched_at)
        self.reserve()
        self.gate.mark_order_dispatch()
        self.assertEqual(self.gate.claimed_view.quote_preset, "My second preset")

    def test_final_check_can_recover_one_missing_preset_on_same_flat_account(self):
        signal_check = Mock(return_value=True)
        self.reserve(signal_check)
        self.monitor.fresh.side_effect = [self.view(quote_preset=None), self.view()]
        self.gate.mark_order_dispatch()
        self.assertEqual(signal_check.call_count, 2)
        self.assertIsNotNone(self.gate.dispatched_at)
        self.assertIsNone(self.gate.paper_dispatch_quote)

    def test_opt_in_requires_nonempty_exact_paper_binding(self):
        self.assertEqual(configuration_errors(SCOPED_CFG), [])
        for changes in ({"paper_only": False}, {"expected_quote_preset": None},
                        {"expected_quote_preset": " " + PRESET}, {"chart_description": None},
                        {"expected_execution_contract": "NQ1!"}):
            with self.subTest(changes=changes):
                cfg = {"position_guard": dict(SCOPED_CFG["position_guard"], **changes)}
                self.assertIn("expected_quote_preset", configuration_errors(cfg)[0])
                with self.assertRaisesRegex(ValueError, "exact Paper chart binding"):
                    PositionGate(cfg, self.monitor, self.path, clock=lambda: self.now)
