"""Offline Tradovate correction flows with position and Working-order receipts."""

import time
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock, patch

from position_guard import AccountView, WindowsAccountReader
from post_entry_verification import PositionEvidence, WorkingOrderEvidence, fill_relative_bracket, verify_post_entry


class TradovateReanchorTests(unittest.TestCase):
    def setUp(self):
        cfg = {"position_guard": {"tradovate_demo_only": True, "tradovate_demo_account": "Dedicated simulator"}}
        self.reader = WindowsAccountReader(cfg)
        self.reader.manager = object()
        position = PositionEvidence("NQZ6", "buy", 1, Decimal("27700.00"))
        self.target = WorkingOrderEvidence("NQZ6", "sell", 1, "limit", "working", "501",
                                           limit_price=Decimal("27708.75"))
        self.stop = WorkingOrderEvidence("NQZ6", "sell", 1, "stop", "working", "502",
                                         stop_price=Decimal("27691.25"))
        self.opened = AccountView(time.monotonic(), "Dedicated simulator", "Tradovate", "open", 1, 2,
                                  page_ok=True, execution_contract="NQZ2026", position_evidence=(position,),
                                  working_order_evidence=(self.target, self.stop),
                                  broker_environment="DEMO", broker_account_origin="INDEPENDENT_DEMO")
        self.plan = fill_relative_bracket(position.fill_price, "buy", 40, 30)
        self.reader.read = Mock(return_value=self.opened)
        self.reader._select_account_tab = Mock(return_value=True)

    def test_tighten_stop_first_then_verify_exact_pair_and_order_ids(self):
        stop = replace(self.stop, stop_price=self.plan.stop_loss)
        target = replace(self.target, limit_price=self.plan.take_profit)
        after_stop = replace(self.opened, working_order_evidence=(self.target, stop))
        after_both = replace(self.opened, working_order_evidence=(target, stop))
        self.reader.inspect_working_protection = Mock(side_effect=(after_stop, after_both))
        with patch("position_guard.edit_tradovate_working_order", return_value="SUBMITTED") as edit:
            result = self.reader.amend_working_protection(self.opened, self.plan, time.monotonic() + 10)
        self.assertEqual(result, "SUBMITTED")
        self.assertEqual([(call.args[1].order_id, call.args[2]) for call in edit.call_args_list],
                         [("502", Decimal("27692.50")), ("501", Decimal("27710.00"))])
        self.assertEqual(self.reader.inspect_working_protection.call_count, 2)
        evidence = verify_post_entry(after_both.position_evidence, after_both.working_order_evidence,
                                     contract="NQZ2026", contract_alias="NQZ6", side="buy",
                                     broker="Tradovate", expected_tp_ticks=40, expected_sl_ticks=30).journal_fields()
        self.assertEqual((evidence["actual_tp_ticks"], evidence["actual_sl_ticks"]), (40, 30))
        self.assertTrue(evidence["protection_verified"])
        self.assertTrue(evidence["distances_match"])
        self.assertEqual((evidence["take_profit_order_id"], evidence["stop_loss_order_id"]), ("501", "502"))

    def test_unconfirmed_first_edit_never_reaches_second_leg(self):
        self.reader.inspect_working_protection = Mock(return_value=None)
        with patch("position_guard.edit_tradovate_working_order", return_value="POSITION_EDITOR_SUBMISSION_UNCERTAIN") as edit:
            result = self.reader.amend_working_protection(self.opened, self.plan, time.monotonic() + 10)
        self.assertEqual(result, "TRADOVATE_EXIT_UPDATE_UNVERIFIED")
        edit.assert_called_once()
        self.assertEqual(edit.call_args.args[1].order_id, "502")

    def test_prop_or_unknown_environment_cannot_open_editor(self):
        with patch("position_guard.edit_tradovate_working_order") as edit:
            for view in (replace(self.opened, account="PAAPEX12345"),
                         replace(self.opened, broker_environment=None),
                         replace(self.opened, broker_account_origin=None)):
                self.assertEqual(self.reader.amend_working_protection(view, self.plan, time.monotonic() + 10),
                                 "TRADOVATE_INDEPENDENT_DEMO_REQUIRED")
        edit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
