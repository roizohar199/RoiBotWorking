"""Offline verification of the opt-in structural Market ticket adapters."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from combined_paper_focus import COMError
from position_guard import AccountView, EntryDispatchBlocked, PositionGate
from post_entry_verification import FillRelativeBracket, PositionEvidence, WorkingOrderEvidence
from q24l_paper_ticket import PaperLimitTicket
from video_strategy_broker import (
    PaperVideoMarketTicket, TradovateVideoMarketTicket, VideoMarketPlan, VideoProtectionCheck, VideoTargetAdjustment,
    enter_video_market,
)


def config(broker, contract):
    binding = {"account": "Chosen account", "broker": broker, "chart_name": "Chart #4",
               "expected_execution_contract": contract, "page_url": "https://www.tradingview.com/chart/testing/",
               "window_title": "Testing", "chart_description": f"Chart for CME_MINI:{contract}, 1 second"}
    if broker == "Paper Trading":
        binding.update(paper_only=True, expected_quote_preset="ROI MARKET40/30")
    else:
        binding.update(account_detection="active", pin_selected_account=True, tradovate_market_ticket=True)
    return {"position_guard": binding}


def market_plan(contract="NQZ2026", side="buy", strategy="mamba"):
    return VideoMarketPlan(strategy, f"CME_MINI:{contract}", side, 120, 39960 if side == "buy" else 40040,
                           3 if strategy == "mamba" else 2)


def native_button(label):
    return Mock(Name=label, ControlTypeName="ButtonControl", IsEnabled=True)


def field(value):
    return SimpleNamespace(GetValuePattern=lambda: SimpleNamespace(Value=str(value)))


class VideoPlanTests(unittest.TestCase):
    def test_actual_market_fill_changes_target_but_keeps_structural_stop(self):
        for contract, strategy, side, fill, expected in (
                ("NQZ2026", "mamba", "buy", "10000.25", "10031.00"),
                ("MNQZ2026", "ict", "sell", "9999.75", "9979.25"),
                ("MNQZ2026", "sweep15", "buy", "10000.25", "10020.75")):
            with self.subTest(strategy=strategy, contract=contract):
                plan = market_plan(contract, side, strategy)
                self.assertTrue(plan.valid(contract))
                self.assertEqual(plan.bracket_at(Decimal(fill)), FillRelativeBracket(Decimal(expected), plan.stop))
                self.assertIsNone(plan.bracket_at(plan.stop))
                self.assertIsNone(plan.bracket_at(Decimal("10000.05")))

    def test_dated_identity_tick_and_strategy_reward_are_required(self):
        plan = market_plan()
        for invalid in (replace(plan, ticker="CME_MINI:NQ1!"), replace(plan, stop_ticks=True),
                        replace(plan, reward=2), replace(plan, close=121), replace(plan, side="long")):
            with self.subTest(invalid=invalid):
                self.assertFalse(invalid.valid("NQZ2026"))

    def test_expired_market_signal_never_reserves_or_reads_the_account(self):
        guard = Mock()
        with patch("video_strategy_broker.time.time", return_value=130), patch(
                "video_strategy_broker.WindowsAccountReader") as reader:
            self.assertIsNone(enter_video_market(
                config("Paper Trading", "NQZ2026"), market_plan(), guard, source_profile="video",
                source_bounds=(1, 2, 3, 4), signal_check=lambda: True, ticket_signal_check=lambda _: True))
        guard.claim.assert_not_called()
        reader.assert_not_called()


class StructuralMarketTicketTests(unittest.TestCase):
    def _ticket(self, broker, contract, side):
        cfg = config(broker, contract)
        reader = Mock(cfg=cfg, binding=cfg["position_guard"])
        reader._visible.return_value = True
        reader.window = SimpleNamespace(NativeWindowHandle=42)
        reader.broker_control = SimpleNamespace(Name=broker)
        reader.read.return_value = AccountView(15.1, "Chosen account", broker, "flat", None, 0, True, True,
                                               account_type="paper" if broker == "Paper Trading" else "unknown")
        klass = PaperVideoMarketTicket if broker == "Paper Trading" else TradovateVideoMarketTicket
        ticket = klass(reader, "Chosen account", contract, clock=lambda: 15.2, sleep=Mock())
        plan = market_plan(contract, side)
        mark = Decimal("10000.25") if side == "buy" else Decimal("10000.00")
        bracket = plan.bracket_at(mark)
        button = native_button(f"{side.upper()} 1 {contract} MARKET")
        buy, sell = native_button("BUY 10,000.25"), native_button("SELL 10,000.00")
        nodes = [button, buy, sell]
        ticket._routed_contract = Mock(return_value=contract)
        ticket._trade_opener = Mock(return_value=native_button("Trade"))
        selected = SimpleNamespace(Name="1 second", GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=True))
        ticket._intervals = Mock(return_value=[selected])
        ticket._owned_ticket = Mock(return_value=(object(), ((1,), (2,)), object()))
        ticket._close_owned_ticket = Mock()
        ticket._nodes = Mock(return_value=nodes)
        ticket._ticket_nodes = Mock(return_value=nodes)
        ticket._quantity = Mock(return_value=field(1))
        ticket._market_tab = Mock(return_value=SimpleNamespace(
            IsEnabled=True, GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=True)))
        ticket._exit_controls = Mock(return_value=[SimpleNamespace(mode="price", enabled=lambda: True,
                                      field=field(price)) for price in (bracket.take_profit, bracket.stop_loss)])
        ticket._stage_absolute_exits = Mock(return_value=None)
        ticket._wait_for = Mock(side_effect=lambda probe, **_: probe())
        reader._signal_data.return_value = {"signal_chart_bounds": {"video": (5, 10, 450, 520)}}
        guard = Mock()

        def commit(_contract, _bounds, _signal_check, command, refresh_account):
            value, failure = command()
            if value is None:
                raise EntryDispatchBlocked(failure)
            refresh_account()
            return value

        guard.mark_video_market_ticket_dispatch.side_effect = commit
        return ticket, plan, guard, button, bracket

    def test_market_dispatch_uses_exact_attached_prices_for_both_contracts_and_brokers(self):
        for broker in ("Paper Trading", "Tradovate"):
            for contract, side in (("NQZ2026", "buy"), ("MNQZ2026", "sell")):
                with self.subTest(broker=broker, contract=contract, side=side):
                    ticket, plan, guard, button, bracket = self._ticket(broker, contract, side)
                    dispatched = ticket.submit_structural_market(plan, guard, Mock(return_value=True))
                    self.assertEqual(dispatched.initial_target, bracket.take_profit)
                    ticket._stage_absolute_exits.assert_called_once_with(bracket)
                    button.GetInvokePattern.return_value.Invoke.assert_called_once_with(waitTime=0)

    def test_paper_price_mode_accepts_a_legacy_only_popup_group(self):
        ticket, _, _, _, _ = self._ticket("Paper Trading", "NQZ2026", "sell")
        mode = native_button("Take profit ticks")
        rebuilt_mode = native_button("Take profit ticks")
        legacy = Mock()
        choice = SimpleNamespace(GetLegacyIAccessiblePattern=lambda: legacy)
        ticket._popup_option = Mock(side_effect=(None, choice))
        price_exits = ticket._exit_controls.return_value
        ticket._exit_controls.side_effect = (
            [SimpleNamespace(mode="ticks", mode_control=rebuilt_mode), price_exits[1]], price_exits,
        )

        self.assertIs(ticket._prepare_exit(SimpleNamespace(mode="ticks", mode_control=mode), 0), price_exits[0])
        self.assertIs(ticket._popup_option.call_args.args[0], rebuilt_mode)
        mode.GetInvokePattern.return_value.Invoke.assert_called_once_with(waitTime=0)
        legacy.DoDefaultAction.assert_called_once_with(waitTime=0)

    def test_exit_staging_logs_the_failed_leg_and_does_not_commit(self):
        ticket, plan, guard, button, _ = self._ticket("Paper Trading", "NQZ2026", "sell")
        ticket._stage_absolute_exits.return_value = "SL Price mode or toggle could not be verified"

        self.assertIsNone(ticket.submit_structural_market(plan, guard, Mock()))
        self.assertIn("SL Price mode", guard.reason)
        guard.mark_video_market_ticket_dispatch.assert_not_called()
        button.GetInvokePattern.return_value.Invoke.assert_not_called()

    def test_unverified_bracket_or_market_button_never_invokes_parent(self):
        for mismatch, reason in (("mode", "TP is in ticks mode"), ("stop", "SL price is 9989.75"),
                                 ("symbol", "BUY 1 NQZ2026 Market submit button"),
                                 ("quantity", "quantity is 2, expected 1")):
            ticket, plan, guard, button, _ = self._ticket("Paper Trading", "NQZ2026", "buy")
            if mismatch == "mode":
                ticket._exit_controls.return_value[0].mode = "ticks"
            if mismatch == "stop":
                ticket._exit_controls.return_value[1].field = field("9989.75")
            if mismatch == "symbol":
                button.Name = "BUY 1 MNQZ2026 Market"
            if mismatch == "quantity":
                ticket._quantity.side_effect = (field(1), field(2))
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(EntryDispatchBlocked, reason):
                ticket.submit_structural_market(plan, guard, Mock(return_value=True))
            button.GetInvokePattern.return_value.Invoke.assert_not_called()

    def test_quote_through_the_structural_stop_before_dispatch_refuses_entry(self):
        ticket, plan, guard, button, _ = self._ticket("Tradovate", "MNQZ2026", "sell")
        ticket._quote = Mock(side_effect=((Decimal("10000"), Decimal("10000.25")),
                                         (Decimal("10010"), Decimal("10010.25"))))
        with self.assertRaisesRegex(EntryDispatchBlocked, "Bid/Ask .* is outside TP .* and SL"):
            ticket.submit_structural_market(plan, guard, Mock(return_value=True))
        button.GetInvokePattern.return_value.Invoke.assert_not_called()

    def test_execution_chart_read_retries_transient_uia_error_before_submission(self):
        ticket, plan, guard, button, bracket = self._ticket("Paper Trading", "NQZ2026", "sell")
        ticket._wait_for = PaperLimitTicket._wait_for.__get__(ticket)
        error = COMError(-2147220991, "UIA event failure", (None, None, None, 0, None))
        ticket._routed_contract.side_effect = [error, ticket.contract, ticket.contract]

        dispatched = ticket.submit_structural_market(plan, guard, Mock(return_value=True))

        self.assertEqual(dispatched.initial_target, bracket.take_profit)
        self.assertEqual(ticket._routed_contract.call_count, 3)
        button.GetInvokePattern.return_value.Invoke.assert_called_once_with(waitTime=0)


class StructuralDispatchGuardTests(unittest.TestCase):
    def prepare(self, broker, contract):
        cfg = config(broker, contract)
        monitor = Mock()
        now = [15.0]
        gate = PositionGate(cfg, monitor, state_path=None, clock=lambda: now[0])
        account_type = "paper" if broker == "Paper Trading" else "unknown"
        preset = "ROI MARKET40/30" if broker == "Paper Trading" else None
        before = AccountView(14.7, "Chosen account", broker, "flat", 1, 0, True, True,
                             buy_point=(900, 240), sell_point=(840, 240), entry_surface_clear=True,
                             chart_bounds=(600, 140, 1100, 500), execution_contract=contract,
                             entry_observed_at=14.7, quote_preset=preset, account_type=account_type,
                             signal_chart_bounds={"video": (100, 140, 600, 500)})
        monitor.fresh.side_effect = (replace(before, observed_at=14.55), before)
        self.assertTrue(gate.claim(source_profile="video", source_bounds=(100, 140, 600, 500),
                                   before_reserve=lambda: True), gate.reason)
        now[0] = 15.2
        return gate, replace(before, observed_at=15.2, signal_chart_bounds={"video": (100, 140, 530, 500)}), now

    def test_native_market_commit_accepts_resized_verified_signal(self):
        for broker in ("Paper Trading", "Tradovate"):
            with self.subTest(broker=broker):
                contract = "MNQZ2026"
                gate, fresh, now = self.prepare(broker, contract)
                button, recheck = object(), Mock(return_value=True)

                def verify_ticket():
                    now[0] += 1.0
                    return button, None

                def refresh_account():
                    observed_at = now[0]
                    now[0] += .15
                    return replace(fresh, observed_at=observed_at)

                self.assertIs(gate.mark_video_market_ticket_dispatch(
                    contract, fresh.signal_chart_bounds, recheck, verify_ticket, refresh_account), button)
                recheck.assert_called_once_with((100, 140, 530, 500))
                self.assertEqual(gate.dispatched_at, now[0])

    def test_foreign_account_nonempty_orders_replaced_signal_or_stale_proof_refuses_dispatch(self):
        for changes, active_signal, reason in (
                ({"account": "Different"}, True, "selected account and broker"),
                ({"working_orders": 1}, True, "working order count is 1, expected 0"),
                ({"position": "open"}, True, "position is open, expected flat"),
                ({"foreground": False}, True, "left the foreground"),
                ({"observed_at": 14.9}, True, "account read predates the ticket verification"),
                ({}, False, "signal changed or expired")):
            with self.subTest(changes=changes, active_signal=active_signal):
                contract = "NQZ2026"
                gate, fresh, _ = self.prepare("Paper Trading", contract)
                with self.assertRaisesRegex(EntryDispatchBlocked, reason):
                    gate.mark_video_market_ticket_dispatch(
                        contract, fresh.signal_chart_bounds, lambda _: active_signal,
                        lambda: (object(), None), lambda: replace(fresh, **changes))
                self.assertIsNone(gate.dispatched_at)
                self.assertEqual(gate.phase, "flat")

    def test_final_ticket_and_account_failures_have_distinct_reasons(self):
        contract = "NQZ2026"
        gate, fresh, _ = self.prepare("Paper Trading", contract)
        refresh = Mock()
        with self.assertRaisesRegex(EntryDispatchBlocked, "final Market ticket TP is disabled"):
            gate.mark_video_market_ticket_dispatch(
                contract, fresh.signal_chart_bounds, Mock(), lambda: (None, "final Market ticket TP is disabled"), refresh)
        refresh.assert_not_called()

        gate, fresh, now = self.prepare("Paper Trading", contract)

        def slow_refresh():
            now[0] += .9
            return fresh

        with self.assertRaisesRegex(EntryDispatchBlocked, "final account read expired before dispatch"):
            gate.mark_video_market_ticket_dispatch(
                contract, fresh.signal_chart_bounds, lambda _: True, lambda: (object(), None), slow_refresh)
        self.assertIsNone(gate.dispatched_at)


class StructuralProtectionTests(unittest.TestCase):
    def test_only_the_exact_target_is_reanchored_and_both_legs_must_be_read_back(self):
        for broker, contract in (("Paper Trading", "NQZ2026"), ("Tradovate", "MNQZ2026")):
            with self.subTest(broker=broker):
                plan = market_plan(contract, strategy="ict")
                initial = plan.bracket_at(Decimal("10000.00"))
                fill = Decimal("10000.25")
                desired = plan.bracket_at(fill)
                account_type = "paper" if broker == "Paper Trading" else "unknown"
                baseline = AccountView(10.0, "Chosen account", broker, "flat", 1, 0, True, True,
                                       execution_contract=contract, account_type=account_type)
                position = PositionEvidence(contract, "buy", 1, fill, initial.take_profit, initial.stop_loss)
                target = WorkingOrderEvidence(contract, "sell", 1, "limit", "working", "1", limit_price=initial.take_profit)
                stop = WorkingOrderEvidence(contract, "sell", 1, "stop", "working", "2", stop_price=initial.stop_loss)
                opened = replace(baseline, observed_at=11.1, position="open", working_orders=2,
                                 position_evidence=(position,), working_order_evidence=(target, stop))
                check = VideoProtectionCheck(plan, baseline, 11.0, initial.take_profit, {"source": "ict"})
                monitor, journal = Mock(), Mock()
                self.assertFalse(check.poll(opened, monitor, journal, 11.2))
                edited = monitor.amend_working_protection.call_args.args[1]
                self.assertEqual(edited, VideoTargetAdjustment(desired.take_profit, plan.stop, plan, fill,
                                                               initial.take_profit, "1", "2"))
                adjusted = replace(opened, observed_at=11.5,
                                   position_evidence=(replace(position, take_profit=desired.take_profit),),
                                   working_order_evidence=(replace(target, limit_price=desired.take_profit), stop))
                self.assertTrue(check.poll(adjusted, monitor, journal, 11.6))
                self.assertEqual(check.outcome, "verified")
                monitor.amend_working_protection.assert_called_once()
