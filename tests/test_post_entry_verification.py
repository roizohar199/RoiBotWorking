import unittest
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

from post_entry_verification import fill_relative_bracket, read_position_evidence, read_working_order_evidence, verify_post_entry


POSITIONS = ("Symbol", "Side", "Quantity", "Avg fill price", "Take profit", "Stop loss", "Last price")
ORDERS = ("Symbol", "Side", "Type", "Quantity", "Limit price", "Stop price", "Status", "Order ID")
LONG_POSITION = ("CME_MINI:NQZ2026", "Long", "1", "27,109.25", "27,119.25", "27,101.75", "27117.00")
LONG_ORDERS = (("CME_MINI:NQZ2026", "Sell", "Take Profit", "1", "27,119.25", "", "Working", "301"),
               ("CME_MINI:NQZ2026", "Sell", "Stop Loss", "1", "", "27,101.75", "Working", "302"))
TRADOVATE_POSITIONS = ("Symbol", "Side", "Qty", "Avg Fill Price", "Profit", "Update Time", "Position ID")
TRADOVATE_POSITION_IDS = ("symbol", "side", "qty", "avgPrice", "unrealizedPl", "updateTime", "id")
TRADOVATE_ORDERS = ("Symbol", "Side", "Type", "Qty", "Remaining Qty", "Filled Qty", "Limit Price", "Stop Price", "Status", "Order ID")
TRADOVATE_ORDER_IDS = ("symbol", "side", "type", "qty", "remainingQty", "filledQty", "limitPrice", "stopPrice", "status", "id")
TRADOVATE_LONG_POSITION = ("NQZ6", "Long", "1", "27,109.25", "$0.00", "01:23:00", "200")
TRADOVATE_LONG_ORDERS = (("NQZ6", "Sell", "Limit", "1", "1", "0", "27,119.25", "", "Working", "301"),
                         ("NQZ6", "Sell", "Stop", "1", "1", "0", "", "27,101.75", "Working", "302"))


def grid(headers, rows, *, header_ids=(), include_header=False, header_cell_type="HeaderItemControl"):
    def node(name, column, header=False):
        return SimpleNamespace(Name=name, shown=True,
                               AutomationId=header_ids[column] if header and header_ids else "",
                               ControlTypeName="HeaderItemControl" if header else "DataItemControl",
                               GetGridItemPattern=lambda: SimpleNamespace(Column=column))

    header_controls = [node(name, i, header=True) for i, name in enumerate(headers)]

    def cell(row, column):
        if include_header and row == 0:
            header = header_controls[column]
            return SimpleNamespace(**(vars(header) | {"ControlTypeName": header_cell_type}))
        return node(rows[row - include_header][column], column)

    return SimpleNamespace(shown=True,
                           GetGridPattern=lambda: SimpleNamespace(ColumnCount=len(headers),
                                                                   RowCount=len(rows) + include_header, GetItem=cell),
                           GetTablePattern=lambda: SimpleNamespace(GetColumnHeaders=lambda: header_controls[::-1]))


def has_layout(control):
    return control.shown


class PostEntryVerificationTests(unittest.TestCase):
    def setUp(self):
        self.positions = read_position_evidence(grid(POSITIONS, [LONG_POSITION]), has_layout)
        self.orders = read_working_order_evidence(grid(ORDERS, LONG_ORDERS), has_layout)

    def verify(self, positions=None, orders=None, contract="NQZ2026", side="buy"):
        return verify_post_entry(self.positions if positions is None else positions,
                                 self.orders if orders is None else orders, contract=contract, side=side)

    def test_multiple_paper_fills_use_valid_ticks_and_full_quantity_on_both_exits(self):
        for contract, side, quantity, target, stop in (
            ("NQZ2026", "buy", 4, "27119.50", "27102.00"),
            ("MNQZ2026", "sell", 8, "27099.25", "27116.75"),
        ):
            with self.subTest(contract=contract):
                price, target, stop = Decimal("27109.38"), Decimal(target), Decimal(stop)
                position = replace(self.positions[0], contract=contract, side=side, quantity=quantity,
                                   fill_price=price, take_profit=target, stop_loss=stop)
                opposite = "sell" if side == "buy" else "buy"
                target_order, stop_order = self.orders
                target_order = replace(target_order, contract=contract, side=opposite, quantity=quantity,
                                       limit_price=target)
                stop_order = replace(stop_order, contract=contract, side=opposite, quantity=quantity, stop_price=stop)
                kwargs = dict(contract=contract, side=side, quantity=quantity, broker="Paper Trading",
                              expected_tp_ticks=40, expected_sl_ticks=30, allow_paper_reanchor=True)
                verified = verify_post_entry((position,), (target_order, stop_order), **kwargs)
                self.assertEqual(verified.status, "FILLED_PROTECTED")
                distances = verified.journal_fields()
                self.assertGreaterEqual(distances["actual_tp_ticks"], 40)
                self.assertLessEqual(distances["actual_sl_ticks"], 30)
                partial_exit = replace(stop_order, quantity=quantity - 1)
                refused = verify_post_entry((position,), (target_order, partial_exit), **kwargs)
                self.assertFalse(refused.journal_fields()["protection_verified"])

    def test_journal_records_actual_avg_fill_and_exact_working_bracket(self):
        result = self.verify()
        self.assertEqual(result.status, "FILLED_PROTECTED")
        self.assertEqual(result.journal_fields(), {
            "verification_status": "FILLED_PROTECTED",
            "verification_reason": "POSITION_AND_TWO_WORKING_EXIT_ORDERS_MATCH",
            "fill_verified": True,
            "protection_verified": True,
            "contract": "NQZ2026",
            "filled_quantity": 1,
            "fill_price": "27109.25",
            "take_profit": "27119.25",
            "stop_loss": "27101.75",
            "take_profit_order_id": "301",
            "stop_loss_order_id": "302",
        })

    def test_short_reverses_required_exit_side_and_level_geometry(self):
        position = replace(self.positions[0], side="sell", take_profit=Decimal("27101.75"), stop_loss=Decimal("27119.25"))
        limit = replace(self.orders[0], side="buy", limit_price=position.take_profit)
        stop = replace(self.orders[1], side="buy", stop_price=position.stop_loss)
        self.assertEqual(self.verify((position,), (limit, stop), side="sell").status, "FILLED_PROTECTED")
        self.assertEqual(self.verify((position,), self.orders, side="sell").status, "PROTECTION_UNVERIFIED")

    def test_fill_relative_prices_use_execution_price_for_both_directions(self):
        price = Decimal("27706.75")
        buy = fill_relative_bracket(price, "buy", 40, 30)
        sell = fill_relative_bracket(price, "short", 40, 30)
        self.assertEqual((buy.take_profit, buy.stop_loss), (Decimal("27716.75"), Decimal("27699.25")))
        self.assertEqual((sell.take_profit, sell.stop_loss), (Decimal("27696.75"), Decimal("27714.25")))
        for invalid in (None, True, 0, -1, 40.5, "40"):
            self.assertIsNone(fill_relative_bracket(price, "buy", invalid, 30))
        self.assertIsNone(fill_relative_bracket(Decimal("27706.77"), "buy", 40, 30))
        self.assertIsNone(fill_relative_bracket(Decimal("3.25"), "buy", 40, 30))
        self.assertIsNone(fill_relative_bracket(price, "buy", 40, 30, tick_size=Decimal("0")))

    def test_confirmed_paper_exit_prices_log_34_36_and_detect_distance_mismatch(self):
        position = replace(self.positions[0], fill_price=Decimal("27706.75"),
                           take_profit=Decimal("27715.25"), stop_loss=Decimal("27697.75"))
        target = replace(self.orders[0], limit_price=position.take_profit)
        stop = replace(self.orders[1], stop_price=position.stop_loss)
        result = verify_post_entry((position,), (target, stop), contract="NQZ2026", side="buy",
                                   expected_tp_ticks=40, expected_sl_ticks=30)
        self.assertEqual(result.status, "FILLED_PROTECTED_DISTANCE_MISMATCH")
        self.assertEqual(result.reason, "WORKING_EXIT_DISTANCES_DO_NOT_MATCH_FILL")
        journal = result.journal_fields()
        self.assertTrue(journal["protection_verified"])
        self.assertFalse(journal["distances_match"])
        self.assertEqual((journal["actual_tp_ticks"], journal["actual_sl_ticks"]), (34, 36))
        self.assertEqual((journal["desired_take_profit"], journal["desired_stop_loss"]), ("27716.75", "27699.25"))

    def test_exact_short_bracket_requires_matching_active_exits_and_logs_distances(self):
        position = replace(self.positions[0], side="sell", take_profit=Decimal("27099.25"), stop_loss=Decimal("27116.75"))
        target = replace(self.orders[0], side="buy", limit_price=position.take_profit)
        stop = replace(self.orders[1], side="buy", stop_price=position.stop_loss)
        args = dict(contract="NQZ2026", side="sell", expected_tp_ticks=40, expected_sl_ticks=30)
        result = verify_post_entry((position,), (target, stop), **args)
        self.assertEqual(result.status, "FILLED_PROTECTED")
        journal = result.journal_fields()
        self.assertTrue(journal["distances_match"])
        self.assertTrue(journal["protection_verified"])
        self.assertEqual((journal["actual_tp_ticks"], journal["actual_sl_ticks"]), (40, 30))
        missing_order = verify_post_entry((position,), (stop,), **args).journal_fields()
        self.assertFalse(missing_order["protection_verified"])
        self.assertEqual(missing_order["actual_sl_ticks"], 30)

    def test_quote_relative_bracket_can_be_repaired_only_with_both_active_paper_orders(self):
        position = replace(self.positions[0], stop_loss=Decimal("27110.00"))
        target, original_stop = self.orders
        stop = replace(original_stop, stop_price=position.stop_loss)
        expected = dict(contract="NQZ2026", side="buy", expected_tp_ticks=40, expected_sl_ticks=30)
        self.assertEqual(verify_post_entry((position,), (target, stop), **expected).status, "PROTECTION_UNVERIFIED")
        paper = dict(expected, broker="Paper Trading", allow_paper_reanchor=True)
        self.assertEqual(verify_post_entry((position,), (target, stop), **paper).status,
                         "FILLED_PROTECTED_DISTANCE_MISMATCH")
        self.assertEqual(verify_post_entry((position,), (target,), **paper).status, "PROTECTION_UNVERIFIED")

    def test_missing_distance_config_or_price_cannot_verify_expected_protection(self):
        result = verify_post_entry(self.positions, self.orders, contract="NQZ2026", side="buy", expected_tp_ticks=40)
        self.assertEqual(result.reason, "FILL_RELATIVE_BRACKET_UNAVAILABLE")
        self.assertIsNone(result.journal_fields()["distances_match"])
        self.assertFalse(result.journal_fields()["protection_verified"])
        incomplete = replace(self.positions[0], take_profit=None)
        result = verify_post_entry((incomplete,), self.orders, contract="NQZ2026", side="buy",
                                   expected_tp_ticks=40, expected_sl_ticks=30)
        self.assertTrue(result.journal_fields()["fill_verified"])
        self.assertIsNone(result.journal_fields()["actual_tp_ticks"])
        self.assertEqual(result.journal_fields()["actual_sl_ticks"], 30)

    def test_working_badge_or_incomplete_orders_cannot_verify_protection(self):
        for orders in (None, (), self.orders[:1], self.orders + self.orders[:1]):
            result = verify_post_entry(self.positions, orders, contract="NQZ2026", side="buy")
            self.assertTrue(result.journal_fields()["fill_verified"])
            self.assertFalse(result.journal_fields()["protection_verified"])

    def test_exact_contract_side_quantity_and_on_tick_fill(self):
        for kwargs in ({"contract": "NQ1!"}, {"contract": "NQH2027"}, {"contract": "MNQZ2026"}, {"contract": None}, {"side": "sell"}):
            self.assertEqual(self.verify(**kwargs).status, "FILL_UNVERIFIED")
        for change in ({"quantity": 2}, {"fill_price": Decimal("27109.23")}, {"fill_price": Decimal("NaN")}):
            result = self.verify((replace(self.positions[0], **change),))
            self.assertEqual(result.status, "FILL_UNVERIFIED")

    def test_wrong_exit_status_order_id_type_or_price_is_unverified(self):
        cases = ({"status": "filled"}, {"status": "inactive"}, {"order_id": "301"}, {"order_id": ""}, {"order_type": "stop limit"},
                 {"stop_price": Decimal("27100")}, {"quantity": 2}, {"side": "buy"}, {"contract": "NQH2027"})
        for change in cases:
            with self.subTest(change=change):
                orders = (self.orders[0], replace(self.orders[1], **change))
                self.assertEqual(self.verify(orders=orders).status, "PROTECTION_UNVERIFIED")

    def test_hidden_exit_headers_can_yield_fill_but_never_protection(self):
        positions = read_position_evidence(grid(POSITIONS[:4], [LONG_POSITION[:4]]), has_layout)
        self.assertEqual(self.verify(positions).reason, "POSITION_BRACKET_LEVELS_UNVERIFIED")
        self.assertIsNone(read_working_order_evidence(grid(ORDERS[:-1], [LONG_ORDERS[0][:-1]]), has_layout))

    def test_header_order_independent_and_duplicate_header_rejected(self):
        self.assertEqual(read_position_evidence(grid(POSITIONS[::-1], [LONG_POSITION[::-1]]), has_layout), self.positions)
        duplicate = grid(POSITIONS + ("Symbol",), [LONG_POSITION + ("CME_MINI:NQZ2026",)])
        self.assertIsNone(read_position_evidence(duplicate, has_layout))

    def test_compact_paper_uses_native_header_ids_and_skips_the_typed_header_row(self):
        ids = ("symbol", "side", "qty", "avgPrice", "takeProfit", "stopLoss", "lastPrice")
        compact = ("Symbol", "", "", "", "", "", "")
        positions = read_position_evidence(grid(compact, [LONG_POSITION], header_ids=ids, include_header=True), has_layout)
        order_ids = ("symbol", "side", "type", "qty", "limitPrice", "stopPrice", "status", "id")
        orders = read_working_order_evidence(grid(("Symbol",) + ("",) * 7, LONG_ORDERS, header_ids=order_ids,
                                                  include_header=True), has_layout)
        self.assertEqual(self.verify(positions, orders).status, "FILLED_PROTECTED")
        self.assertEqual(positions, self.positions)
        self.assertEqual(orders, self.orders)

        contradictory = ("Symbol", "Quantity", "", "", "", "", "")
        self.assertIsNone(read_position_evidence(grid(contradictory, [LONG_POSITION], header_ids=ids,
                                                      include_header=True), has_layout))

    def test_native_compact_rows_and_working_filter_without_status_column(self):
        # Captured from Windows UIA on Paper: row zero is DataItem cells with
        # the header IDs, and the selected Working filter omits Status.
        ids = ("symbol", "side", "qty", "avgPrice", "takeProfit", "stopLoss", "lastPrice")
        positions = read_position_evidence(grid(("Symbol",) + ("",) * 6, [LONG_POSITION], header_ids=ids,
                                                        include_header=True, header_cell_type="DataItemControl"), has_layout)
        order_ids = ("symbol", "side", "type", "qty", "limitPrice", "stopPrice", "id")
        orders = [row[:6] + row[7:] for row in LONG_ORDERS]
        table = grid(("Symbol",) + ("",) * 6, orders, header_ids=order_ids,
                     include_header=True, header_cell_type="DataItemControl")
        self.assertEqual(positions, self.positions)
        self.assertIsNone(read_working_order_evidence(table, has_layout))
        active = read_working_order_evidence(table, has_layout, working_filter_selected=True)
        self.assertEqual(active, self.orders)
        self.assertEqual(self.verify(positions, active).status, "FILLED_PROTECTED")
        inactive = (LONG_ORDERS[0], LONG_ORDERS[1][:6] + ("Inactive",) + LONG_ORDERS[1][7:])
        active = read_working_order_evidence(grid(ORDERS, inactive), has_layout, working_filter_selected=True)
        self.assertEqual(self.verify(positions, active).status, "PROTECTION_UNVERIFIED")

    def test_unreadable_ui_and_flattened_rows_are_not_trade_evidence(self):
        node = SimpleNamespace(shown=True, Name="CME_MINI:NQZ2026 Long 1 27109.25 27119.25 27101.75")
        self.assertIsNone(read_position_evidence(node, has_layout))
        table = grid(POSITIONS, [LONG_POSITION])
        table.shown = False
        self.assertIsNone(read_position_evidence(table, has_layout))
        mixed = grid(ORDERS, [LONG_ORDERS[0][:-1] + ("unknown",), LONG_ORDERS[1]])
        self.assertIsNone(read_working_order_evidence(mixed, has_layout))


class TradovatePostEntryVerificationTests(unittest.TestCase):
    def setUp(self):
        positions = grid(TRADOVATE_POSITIONS, [TRADOVATE_LONG_POSITION], header_ids=TRADOVATE_POSITION_IDS,
                         include_header=True, header_cell_type="DataItemControl")
        self.positions = read_position_evidence(positions, has_layout, broker="Tradovate")
        self.orders = self.read_orders(TRADOVATE_LONG_ORDERS)
        self.args = dict(contract="NQZ2026", contract_alias="NQZ6", side="buy", broker="Tradovate",
                         expected_tp_ticks=40, expected_sl_ticks=30)

    def read_orders(self, orders):
        return read_working_order_evidence(grid(TRADOVATE_ORDERS, orders, header_ids=TRADOVATE_ORDER_IDS,
                                                include_header=True, header_cell_type="DataItemControl"),
                                           has_layout, broker="Tradovate")

    def test_tradovate_uses_working_prices_when_positions_have_no_exit_columns(self):
        self.assertIsNone(self.positions[0].take_profit)
        self.assertIsNone(self.positions[0].stop_loss)
        result = verify_post_entry(self.positions, self.orders, **self.args)
        self.assertEqual(result.status, "FILLED_PROTECTED")
        journal = result.journal_fields()
        self.assertTrue(journal["protection_verified"])
        self.assertTrue(journal["distances_match"])
        self.assertEqual((journal["actual_tp_ticks"], journal["actual_sl_ticks"]), (40, 30))
        self.assertEqual((journal["take_profit_order_id"], journal["stop_loss_order_id"]), ("301", "302"))

    def test_tradovate_keeps_mismatch_verified_separately_from_distance_plan(self):
        target = replace(self.orders[0], limit_price=Decimal("27118.25"))
        stop = replace(self.orders[1], stop_price=Decimal("27100.75"))
        result = verify_post_entry(self.positions, (target, stop), **self.args)
        self.assertEqual(result.status, "FILLED_PROTECTED_DISTANCE_MISMATCH")
        journal = result.journal_fields()
        self.assertTrue(journal["protection_verified"])
        self.assertFalse(journal["distances_match"])
        self.assertEqual((journal["actual_tp_ticks"], journal["actual_sl_ticks"]), (36, 34))
        self.assertEqual((result.plan.take_profit, result.plan.stop_loss), (Decimal("27119.25"), Decimal("27101.75")))

    def test_tradovate_short_working_exits_reverse_price_directions(self):
        position = replace(self.positions[0], side="sell")
        target = replace(self.orders[0], side="buy", limit_price=Decimal("27099.25"))
        stop = replace(self.orders[1], side="buy", stop_price=Decimal("27116.75"))
        result = verify_post_entry((position,), (target, stop), **dict(self.args, side="sell"))
        self.assertEqual(result.status, "FILLED_PROTECTED")
        journal = result.journal_fields()
        self.assertEqual((journal["actual_tp_ticks"], journal["actual_sl_ticks"]), (40, 30))

    def test_tradovate_requires_exact_identity_or_explicit_matching_short_alias(self):
        for alias in (None, "MNQZ6", "NQH6", "NQZ7", "NQZ2025", "NQ1!"):
            args = dict(self.args, contract_alias=alias)
            self.assertEqual(verify_post_entry(self.positions, self.orders, **args).status, "FILL_UNVERIFIED")
        exact_position = replace(self.positions[0], contract="NQZ2026")
        exact_orders = tuple(replace(order, contract="NQZ2026") for order in self.orders)
        self.assertEqual(verify_post_entry((exact_position,), exact_orders, **dict(self.args, contract_alias=None)).status,
                         "FILLED_PROTECTED")
        off_contract = replace(self.orders[1], contract="NQZ2025")
        self.assertFalse(verify_post_entry(self.positions, (self.orders[0], off_contract), **self.args).journal_fields()["protection_verified"])

    def test_tradovate_requires_two_distinct_working_orders_and_matching_visible_exit_price(self):
        for stop in (replace(self.orders[1], order_id="301"), replace(self.orders[1], stop_price=Decimal("27120.50")),
                     replace(self.orders[1], quantity=2), replace(self.orders[1], stop_price=Decimal("27101.20")),
                     replace(self.orders[1], status="inactive")):
            self.assertFalse(verify_post_entry(self.positions, (self.orders[0], stop), **self.args).journal_fields()["protection_verified"])
        position = replace(self.positions[0], take_profit=Decimal("27118.25"))
        self.assertEqual(verify_post_entry((position,), self.orders, **self.args).status, "PROTECTION_UNVERIFIED")
        empty = verify_post_entry(self.positions, None, **self.args)
        self.assertEqual(empty.reason, "TWO_WORKING_EXIT_ORDERS_REQUIRED")
        self.assertFalse(empty.journal_fields()["protection_verified"])

    def test_tradovate_order_grid_ignores_terminal_history_and_requires_explicit_full_working_status(self):
        history = tuple(("ESZ6", "Buy", "Market", "1", "0", "1", "", "", "Filled", str(i)) for i in range(100, 130))
        self.assertEqual(self.read_orders(history + TRADOVATE_LONG_ORDERS), self.orders)
        for status in ("Pending", "Inactive", "Partially Filled", ""):
            row = TRADOVATE_LONG_ORDERS[0][:8] + (status, "399")
            self.assertIsNone(self.read_orders(TRADOVATE_LONG_ORDERS + (row,)))
        partial = TRADOVATE_LONG_ORDERS[0][:4] + ("1", "1") + TRADOVATE_LONG_ORDERS[0][6:]
        self.assertIsNone(self.read_orders((partial, TRADOVATE_LONG_ORDERS[1])))
        duplicate = history[0][:-1] + ("301",)
        self.assertIsNone(self.read_orders(TRADOVATE_LONG_ORDERS + (duplicate,)))
        status_less = grid(TRADOVATE_ORDERS[:-2] + TRADOVATE_ORDERS[-1:], [TRADOVATE_LONG_ORDERS[0][:-2] + ("301",)])
        self.assertIsNone(read_working_order_evidence(status_less, has_layout, broker="Tradovate",
                                                      working_filter_selected=True))


if __name__ == "__main__":
    unittest.main()
