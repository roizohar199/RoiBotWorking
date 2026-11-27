"""Offline native-ticket and selected-account dispatch checks."""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from position_guard import AccountView, EntryDispatchBlocked, PositionGate, account_allowed, approved_brokers
from tradovate_market_ticket import TradovateMarketTicket


def binding(account, contract):
    return {"position_guard": {
        "account_detection": "active", "pin_selected_account": True, "account": account, "broker": "Tradovate",
        "tradovate_market_ticket": True, "expected_execution_contract": contract,
        "chart_name": "Chart #4", "chart_description": f"Chart for CME_MINI:{contract}, 1 second",
        "page_url": "https://www.tradingview.com/chart/testing/", "window_title": "Testing",
    }, "fill_bracket_ticks": {"take_profit": 40, "stop_loss": 30}}


class SelectedTradovateGuardTests(unittest.TestCase):
    def setUp(self):
        self.account = "User-selected account without an Apex prefix"
        self.cfg = binding(self.account, "MNQZ2026")
        self.now = 15.0
        self.monitor = Mock()
        self.gate = PositionGate(self.cfg, self.monitor, state_path=None, clock=lambda: self.now)
        self.before = AccountView(
            14.7, self.account, "Tradovate", "flat", 1, 0, True, True,
            buy_point=(900, 240), sell_point=(840, 240), entry_surface_clear=True,
            chart_bounds=(600, 140, 1100, 500), execution_contract="MNQZ2026", entry_observed_at=14.7,
            signal_chart_bounds={"lh-1-5-15": (100, 140, 600, 500)}, account_type="unknown",
        )

    def claim(self, **kwargs):
        self.monitor.fresh.side_effect = (replace(self.before, observed_at=14.55), self.before)
        self.assertTrue(self.gate.claim(source_profile="lh-1-5-15", source_bounds=(100, 140, 600, 500), **kwargs))
        self.now = 15.2

    def test_active_pin_accepts_names_without_classifying_and_requires_bound_identity(self):
        for account in ("PA-APEX-123-01", "APEX-456-01", self.account):
            cfg = binding(account, "NQZ2026")
            with self.subTest(account=account):
                self.assertTrue(account_allowed(account, "Tradovate", cfg))
                self.assertFalse(account_allowed("Another account", "Tradovate", cfg))
                self.assertFalse(account_allowed(account, "Paper Trading", cfg))
                self.assertEqual(approved_brokers(cfg), {"Tradovate"})

    def test_quote_click_bypass_never_dispatches_selected_tradovate_market(self):
        self.claim()
        with self.assertRaises(EntryDispatchBlocked):
            self.gate.mark_order_dispatch()
        self.assertIsNone(self.gate.dispatched_at)
        self.assertEqual(self.gate.phase, "flat")

    def test_ticket_revalidates_relocated_signal_and_exact_account_before_native_dispatch(self):
        signal = Mock(return_value=True)
        self.claim(before_market_ticket_dispatch=signal)
        shifted = (100, 140, 520, 500)
        view = replace(self.before, observed_at=15.1, quantity=None, signal_chart_bounds={"lh-1-5-15": shifted})
        self.gate.mark_market_ticket_dispatch(view)
        signal.assert_called_once_with(shifted)
        self.assertEqual(self.gate.dispatched_at, 15.2)

    def test_changed_account_orders_expired_signal_or_wrong_contract_refuses_ticket(self):
        for changes in ({"account": "Other"}, {"working_orders": 1}, {"position": "open"},
                        {"foreground": False}, {"execution_contract": "NQZ2026"},
                        {"observed_at": 14.8}, {"signal_chart_bounds": None}):
            with self.subTest(changes=changes):
                self.claim(before_market_ticket_dispatch=Mock(return_value=True))
                defaults = replace(self.before, observed_at=15.1)
                with self.assertRaises(EntryDispatchBlocked):
                    self.gate.mark_market_ticket_dispatch(replace(defaults, **changes))
                self.assertIsNone(self.gate.dispatched_at)
                self.assertEqual(self.gate.phase, "flat")
                self.gate.flat_reads, self.gate.last_seen, self.gate.last_flat_at, self.now = 0, -1, -1, 15.0


class TradovateMarketTicketTests(unittest.TestCase):
    def setup_ticket(self, account, contract, side):
        cfg = binding(account, contract)
        reader = Mock(cfg=cfg, binding=cfg["position_guard"])
        reader._visible.return_value = True
        reader.window = SimpleNamespace(NativeWindowHandle=42)
        reader.broker_control = SimpleNamespace(Name="Tradovate")
        ticket = TradovateMarketTicket(reader, account, contract, clock=lambda: 15.2, sleep=Mock())
        view = AccountView(15.1, account, "Tradovate", "flat", None, 0, True, True)
        reader.read.return_value = view
        native = Mock()
        button = Mock(ControlTypeName="ButtonControl", IsEnabled=True)
        button.Name = f"{side.upper()} 1 {contract[:-4]}6 MARKET"
        button.GetInvokePattern.return_value = native
        button.GetRuntimeId.return_value = [1, 2]
        ticket._routed_contract = Mock(return_value=contract)
        ticket._trade_opener = Mock(return_value=object())
        selected = SimpleNamespace(Name="1 second", GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=True))
        ticket._intervals = Mock(return_value=[selected])
        ticket._owned_ticket = Mock(return_value=(object(), ((1,), (2,)), object()))
        ticket._close_owned_ticket = Mock()
        ticket._nodes = Mock(return_value=[button])
        ticket._ticket_nodes = Mock(return_value=[button])
        ticket._side_button = Mock(return_value=object())
        quantity = SimpleNamespace(GetValuePattern=lambda: SimpleNamespace(Value="1"))
        ticket._quantity = Mock(return_value=quantity)
        ticket._market_tab = Mock(return_value=SimpleNamespace(
            IsEnabled=True, GetSelectionItemPattern=lambda: SimpleNamespace(IsSelected=True),
        ))
        exits = tuple(SimpleNamespace(mode="ticks", enabled=lambda: True, field=SimpleNamespace(
            GetValuePattern=lambda value=str(ticks): SimpleNamespace(Value=value))) for ticks in (40, 30))
        ticket._stage_exits = Mock(return_value=True)
        ticket._exit_controls = Mock(return_value=exits)
        ticket._wait_for = Mock(side_effect=lambda probe, **_: probe())
        return ticket, button, native, view, Mock()

    def test_market_native_invocation_requires_attached_readback_and_handles_long_short(self):
        for account, contract, side in (("PA-APEX-123-01", "NQZ2026", "buy"),
                                        ("APEX-456-01", "MNQZ2026", "sell")):
            with self.subTest(account=account, contract=contract, side=side):
                ticket, _, native, view, guard = self.setup_ticket(account, contract, side)
                with patch("tradovate_market_ticket._invoke", return_value=True):
                    self.assertTrue(ticket.submit_market(side, guard))
                guard.mark_market_ticket_dispatch.assert_called_once_with(replace(view, execution_contract=contract))
                native.Invoke.assert_called_once_with(waitTime=0)
                ticket._close_owned_ticket.assert_called_once_with(((1,), (2,)))

    def test_wrong_symbol_order_type_side_or_exit_never_commits(self):
        for bad_title in ("BUY 1 NQZ6 MARKET", "BUY 1 MNQH7 MARKET", "SELL 1 MNQZ6 MARKET",
                          "BUY 1 MNQZ6 LIMIT", "BUY 2 MNQZ6 MARKET", "BUY 1 MNQ1! MARKET"):
            with self.subTest(bad_title=bad_title):
                ticket, button, native, _, guard = self.setup_ticket("Selected", "MNQZ2026", "buy")
                button.Name = bad_title
                with patch("tradovate_market_ticket._invoke", return_value=True):
                    self.assertFalse(ticket.submit_market("buy", guard))
                guard.mark_market_ticket_dispatch.assert_not_called()
                native.Invoke.assert_not_called()
                ticket._close_owned_ticket.assert_called_once()
        ticket, _, native, _, guard = self.setup_ticket("Selected", "MNQZ2026", "buy")
        ticket._exit_controls.return_value[1].mode = "price"
        with patch("tradovate_market_ticket._invoke", return_value=True):
            self.assertFalse(ticket.submit_market("buy", guard))
        guard.mark_market_ticket_dispatch.assert_not_called()
        native.Invoke.assert_not_called()

    def test_uncertain_native_invocation_retains_durable_reservation_and_does_not_retry(self):
        ticket, _, native, _, guard = self.setup_ticket("Selected", "MNQZ2026", "buy")
        native.Invoke.side_effect = OSError("native completion unknown")
        with patch("tradovate_market_ticket._invoke", return_value=True):
            self.assertTrue(ticket.submit_market("buy", guard))
        guard.mark_market_ticket_dispatch.assert_called_once()
        native.Invoke.assert_called_once()
        self.assertIn("reconciliation", guard.reason)

    def test_rejected_final_guard_never_invokes_market_submit(self):
        ticket, _, native, _, guard = self.setup_ticket("Selected", "MNQZ2026", "buy")
        guard.mark_market_ticket_dispatch.side_effect = EntryDispatchBlocked("Account changed")
        with patch("tradovate_market_ticket._invoke", return_value=True), self.assertRaises(EntryDispatchBlocked):
            ticket.submit_market("buy", guard)
        native.Invoke.assert_not_called()
        ticket._close_owned_ticket.assert_called_once()


if __name__ == "__main__":
    unittest.main()
