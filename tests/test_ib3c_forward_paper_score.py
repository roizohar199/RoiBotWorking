import csv
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo


RESEARCH = Path(__file__).resolve().parents[1] / "outputs" / "annual-backtest" / "native" / "ib3c"
sys.path.insert(0, str(RESEARCH))
from score_ib3c_forward_paper import report  # noqa: E402


ZONE = ZoneInfo("Asia/Jerusalem")
OPEN = datetime(2026, 11, 25, 18, tzinfo=ZONE)
CLOSE = OPEN + timedelta(hours=1)
SIGNAL = OPEN + timedelta(minutes=10)
DAY = OPEN.date().isoformat()


def log(event, moment, session_id, *, mode="RUN", **fields):
    return {"event": event, "timestamp_utc": moment.isoformat(), "session_id": session_id, "mode": mode, **fields}


def forward_run(symbol, arm, *, mode="RUN", complete=True, first_heartbeat=None):
    instrument = "MNQ" if symbol.startswith("MNQ") else "NQ"
    identity = f"{symbol}-{arm}-{mode}"
    pre = OPEN - timedelta(seconds=5)
    result = [
        log("session_start", pre, identity, mode=mode, config={
            "ib3c_forward_paper": arm, "ib3c_dynamic_stop": False,
            "position_guard": {"paper_only": True, "expected_execution_contract": symbol},
        }),
        log("ib3c_forward_start", pre, identity, mode=mode, arm=arm, session_date=DAY,
            instrument=instrument, execution_contract=symbol, entry_timezone="Asia/Jerusalem",
            window_start_utc_epoch=int(OPEN.timestamp()), window_end_utc_epoch=int(CLOSE.timestamp()),
            started_before_window=True, target_ticks=40, stop_ticks=30),
        log("ib3c_forward_feed_ready", pre, identity, mode=mode, arm=arm, session_date=DAY),
    ]
    if complete:
        result.append(log("ib3c_forward_session_complete", CLOSE, identity, mode=mode, arm=arm, session_date=DAY,
                          instrument=instrument, execution_contract=symbol, feed_seen=True, feed_heartbeats=3520,
                          first_window_heartbeat=first_heartbeat if first_heartbeat is not None else int(OPEN.timestamp()),
                          last_window_heartbeat=int(CLOSE.timestamp()) - 1))
    return result


def attach_trade(journal, start_id, *, target_won, source="ib3c", final_sibling_price=None):
    start = journal[1]
    symbol = "CME_MINI:" + start["execution_contract"]
    entry_id, target_id, stop_id = map(str, (start_id, start_id + 1, start_id + 2))
    entry = SIGNAL + timedelta(seconds=1)
    exit_ = SIGNAL + timedelta(seconds=20)
    epoch = int(SIGNAL.timestamp())
    signal = {"source": source, "side": "buy", "signal_mode": "live-panel",
              "signal_id": f"1|{symbol}|1|{epoch}|buy", "signal_bar_close": epoch}
    attempt = {"attempt_id": f"entry-{start_id}", **signal}
    metadata = {"session_id": start["session_id"]}
    journal.extend((
        log("ib3c_forward_signal", SIGNAL, **metadata, **signal, eligible=True, arm=start["arm"],
            session_date=DAY, extension_passes=True),
        log("signal_selected", SIGNAL, **metadata, **attempt),
        log("click_attempt", SIGNAL, **metadata, **attempt),
        log("click_result", entry, **metadata, **attempt, automation_completed=True),
        log("post_entry_verification", entry, **metadata, **attempt, outcome="verified",
            verification_status="FILLED_PROTECTED", fill_verified=True, protection_verified=True,
            initial_bracket_verified=True, distances_match=True, broker="Paper Trading", account_type="paper",
            contract=start["execution_contract"], expected_contract=start["execution_contract"],
            filled_quantity=1, expected_tp_ticks=40, expected_sl_ticks=30, actual_tp_ticks=40, actual_sl_ticks=30,
            fill_price="20000.00", take_profit="20010.00", stop_loss="19992.50", take_profit_order_id=target_id,
            stop_loss_order_id=stop_id, take_profit_status="working", stop_loss_status="working"),
    ))
    journal.sort(key=lambda row: row["timestamp_utc"])
    fee = Decimal("1.55")
    closing_price = Decimal("20010.25" if target_won else "19992.00")
    multiplier = 2 if ":MNQ" in symbol else 20
    net = (closing_price - 20000) * multiplier - 2 * fee
    exit_id = target_id if target_won else stop_id
    orders = [
        {"Order ID": entry_id, "Symbol": symbol, "Side": "Buy", "Type": "Market", "Quantity": 1, "Status": "Filled",
         "Fill price": "20000.00", "Commission": fee, "Placing time": entry.isoformat(),
         "Closing time": entry.isoformat(), "Limit price": "", "Stop price": ""},
    ]
    for order_id, reason, requested in ((target_id, "Take Profit", "20010.00"), (stop_id, "Stop Loss", "19992.50")):
        filled = order_id == exit_id
        levels = {"Limit price": "", "Stop price": ""}
        levels["Limit price" if reason == "Take Profit" else "Stop price"] = (
            final_sibling_price if not filled and final_sibling_price is not None else requested
        )
        orders.append({"Order ID": order_id, "Symbol": symbol, "Side": "Sell", "Type": reason, "Quantity": 1,
                       "Status": "Filled" if filled else "Cancelled", "Fill price": closing_price if filled else "",
                       "Commission": fee if filled else "", "Placing time": entry.isoformat(),
                       "Closing time": exit_.isoformat(), **levels})
    trades = [
        {"Order ID": order_id, "Symbol": symbol, "Trade number": start_id, "Type": phase,
         "Date and time": when.strftime("%b %d, %Y, %H:%M"), "Price": price, "Size (qty)": 1,
         "Commission USD": 2 * fee, "Net PnL USD": net}
        for order_id, phase, price, when in (
            (entry_id, "Entry long", "20000.00", entry), (exit_id, "Exit long", closing_price, exit_),
        )
    ]
    return orders, trades


class Ib3cForwardPaperScoreTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def score(self, journals, export_parts=()):
        paths = []
        for index, journal in enumerate(journals):
            path = self.root / f"journal-{index}.jsonl"
            path.write_text("".join(json.dumps(row) + "\n" for row in journal), encoding="utf-8")
            paths.append(path)
        exports = []
        if export_parts:
            for name, index in (("orders", 0), ("trades", 1)):
                path = self.root / (name + ".csv")
                records = [row for part in export_parts for row in part[index]]
                with path.open("w", newline="", encoding="utf-8") as stream:
                    writer = csv.DictWriter(stream, fieldnames=list(records[0]))
                    writer.writeheader()
                    writer.writerows(records)
                exports.append(path)
        return report(paths, [exports] if exports else [], ZONE)

    def test_scores_exact_actual_closures_without_pooling_dollar_multipliers(self):
        nq, mnq = forward_run("NQZ2026", "control"), forward_run("MNQZ2026", "filtered")
        result = self.score([nq, mnq], [attach_trade(nq, 100000, target_won=True),
                                       attach_trade(mnq, 200000, target_won=False)])
        arms = result["by_instrument_and_arm"]
        self.assertEqual(arms["NQ"]["control"]["complete_net_usd"], "201.90")
        self.assertEqual(arms["MNQ"]["filtered"]["complete_net_usd"], "-19.10")
        self.assertEqual(arms["NQ"]["control"]["verified_closed_trades"], 1)
        self.assertEqual(arms["NQ"]["control"]["verified_fees_usd"], "3.10")
        self.assertIsNone(arms["MNQ"]["control"]["complete_net_usd"])
        self.assertTrue(all("exit_id" not in trade for session in result["sessions"]
                            for trade in session["verified_trades"]))

    def test_manual_all_day_session_is_outside_the_timed_experiment(self):
        manual = forward_run("NQZ2026", "control", complete=False)
        manual[1].update(all_day=True, window_start_utc_epoch=None, window_end_utc_epoch=None,
                         started_before_window=None)
        timed = forward_run("NQZ2026", "filtered")
        result = self.score([manual, timed])
        self.assertEqual([session["arm"] for session in result["sessions"]], ["filtered"])

    def test_counts_missing_history_separately_from_proved_zero_and_test(self):
        active = forward_run("NQZ2026", "control")
        attach_trade(active, 100000, target_won=True)
        empty = forward_run("MNQZ2026", "filtered")
        diagnostic = forward_run("NQZ2026", "filtered", mode="TEST")
        result = self.score([active, empty, diagnostic])
        pending, zero, test = result["sessions"]
        self.assertEqual(pending["status"], "pending_reconciliation")
        self.assertEqual(pending["unresolved"], {"native_closed_trade_not_provided": 1})
        self.assertIsNone(pending["complete_net_usd"])
        self.assertEqual(zero["status"], "complete")
        self.assertEqual(zero["complete_net_usd"], "0")
        self.assertEqual(test["status"], "excluded_non_run")
        self.assertIsNone(test["complete_net_usd"])

    def test_rejects_foreign_route_and_changed_terminal_bracket(self):
        foreign, changed = forward_run("NQZ2026", "control"), forward_run("MNQZ2026", "filtered")
        result = self.score([foreign, changed], [attach_trade(foreign, 100000, target_won=True, source="lh-1-5-15"),
                            attach_trade(changed, 200000, target_won=True, final_sibling_price="19992.25")])
        sessions = result["sessions"]
        self.assertEqual(sessions[0]["unresolved"], {"route_identity_mismatch": 1})
        self.assertEqual(sessions[1]["unresolved"], {"terminal_bracket_disagrees_with_verified_40_30": 1})
        self.assertTrue(all(session["verified_closed_trades"] == 0 for session in sessions))

    def test_late_boundary_heartbeat_cannot_prove_zero_trade_session(self):
        incomplete = forward_run("NQZ2026", "control", first_heartbeat=int(OPEN.timestamp()) + 60)
        session = self.score([incomplete])["sessions"][0]
        self.assertEqual(session["status"], "incomplete_coverage")
        self.assertIsNone(session["complete_net_usd"])

    def test_cannot_count_the_same_native_closure_for_both_arms(self):
        control, filtered = forward_run("NQZ2026", "control"), forward_run("NQZ2026", "filtered")
        native = attach_trade(control, 100000, target_won=True)
        attach_trade(filtered, 100000, target_won=True)
        result = self.score([control, filtered], [native])
        self.assertEqual(result["dates_with_both_arms"], [{"instrument": "NQ", "date_israel": DAY}])
        for session in result["sessions"]:
            self.assertEqual(session["verified_closed_trades"], 0)
            self.assertEqual(session["unresolved"], {"native_trade_claimed_multiple_times": 1})


if __name__ == "__main__":
    unittest.main()
