"""Score only native, verified IB3C forward Paper closures by instrument and arm."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from reconcile_native_paper_history import (
    FUTURE, ORDER_FIELDS, ORDER_ID, TICK, Unverified, amount, classify, journal_claims, need,
    public_row, reconcile, rows, time_at,
)


ARMS = ("control", "filtered")
INSTRUMENTS = ("NQ", "MNQ")
CHILDREN = (
    ("take_profit_order_id", "Take Profit", "Limit price", 40),
    ("stop_loss_order_id", "Stop Loss", "Stop price", -30),
)


def contract(value):
    if isinstance(value, str):
        qualified = value if ":" in value else "CME_MINI:" + value
        if FUTURE.fullmatch(qualified):
            return qualified
    return None


def stamp(row):
    value = datetime.fromisoformat(row["timestamp_utc"])
    need(value.utcoffset() is not None, "journal_timestamp_has_no_offset")
    return value


def journal_sessions(paths):
    sessions = defaultdict(list)
    for path in paths:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    need(row.get("session_id"), "journal_session_id_missing")
                    sessions[row["session_id"]].append(row)
    return sessions


def native_exports(pairs, zone):
    by_exit = defaultdict(list)
    rejected = Counter()
    for orders_path, trades_path in pairs:
        trades, bad, _ = reconcile(orders_path, trades_path, zone)
        rejected.update(bad)
        orders = defaultdict(list)
        for order in rows(orders_path, ORDER_FIELDS | {"Limit price", "Stop price"}):
            orders[order["Order ID"]].append(order)
        for trade in trades:
            by_exit[trade["exit_id"]].append((trade, orders))
    return by_exit, rejected


def route_proof(attempt, eligible, start, symbol, expected_start, expected_end):
    for event in ("signal_selected", "click_attempt", "click_result", "post_entry_verification"):
        need(len(attempt.get(event, ())) == 1, "missing_or_duplicate_" + event)
    selected, click, result, proof = (attempt[event][0] for event in (
        "signal_selected", "click_attempt", "click_result", "post_entry_verification",
    ))
    signal_key = selected.get("signal_id"), selected.get("signal_bar_close")
    need(signal_key[0] and type(signal_key[1]) is int, "selected_signal_identity_missing")
    need(signal_key[0] == f"1|{symbol}|1|{signal_key[1]}|buy", "signal_symbol_or_interval_mismatch")
    publication = datetime.fromtimestamp(signal_key[1], timezone.utc)
    need(expected_start <= publication < expected_end, "signal_outside_forward_window")
    need(all(r.get("mode") == "RUN" and r.get("source") == "ib3c" and r.get("side") == "buy"
             and r.get("signal_mode") == "live-panel"
             and (r.get("signal_id"), r.get("signal_bar_close")) == signal_key
             for r in (selected, click, result, proof)), "route_identity_mismatch")
    need(expected_start <= stamp(click) < expected_end, "dispatch_outside_forward_window")
    candidates = eligible.get(signal_key, ())
    need(len(candidates) == 1 and candidates[0].get("eligible") is True
         and candidates[0].get("arm") == start["arm"]
         and candidates[0].get("session_date") == start["session_date"]
         and candidates[0].get("mode") == "RUN" and candidates[0].get("source") == "ib3c"
         and candidates[0].get("side") == "buy"
         and (start["arm"] == "control" or candidates[0].get("extension_passes") is True),
         "forward_signal_eligibility_unverified")
    need(result.get("automation_completed") is True, "dispatch_unverified")
    need(proof.get("outcome") == "verified" and proof.get("verification_status") == "FILLED_PROTECTED"
         and all(proof.get(key) is True for key in
                 ("fill_verified", "protection_verified", "initial_bracket_verified", "distances_match")),
         "fill_relative_protection_unverified")
    need(proof.get("broker") == "Paper Trading" and proof.get("account_type") == "paper"
         and contract(proof.get("contract")) == symbol
         and contract(proof.get("expected_contract")) == symbol
         and type(proof.get("filled_quantity")) is int and proof["filled_quantity"] == 1,
         "paper_instrument_or_quantity_unverified")
    need(tuple(proof.get(k) for k in ("expected_tp_ticks", "expected_sl_ticks",
                                      "actual_tp_ticks", "actual_sl_ticks")) == (40, 30, 40, 30),
         "verified_bracket_is_not_40_30")
    need(proof.get("take_profit_status") == proof.get("stop_loss_status") == "working",
         "verified_bracket_children_not_working")
    price = amount(proof["fill_price"])
    need(price > 0 and price % TICK == 0, "invalid_verified_entry_price")
    need(amount(proof.get("take_profit")) == price + 40 * TICK
         and amount(proof.get("stop_loss")) == price - 30 * TICK, "quoted_bracket_distance_mismatch")
    child_ids = tuple(proof.get(k) for k, *_ in CHILDREN)
    need(all(isinstance(k, str) and ORDER_ID.fullmatch(k) for k in child_ids)
         and child_ids[0] != child_ids[1], "native_bracket_ids_unverified")
    return proof, price, child_ids


def same_native_bracket(trade, orders, price, ids, zone):
    for (_, reason, price_column, ticks), native_id in zip(CHILDREN, ids):
        group = orders.get(native_id, ())
        need(len(group) == 1, "terminal_bracket_order_missing_or_duplicate")
        child = group[0]
        expected_status = {"Filled"} if native_id == trade["exit_id"] else {"Cancelled", "Canceled"}
        need(child["Symbol"] == trade["symbol"] and child["Side"] == "Sell" and child["Type"] == reason
             and amount(child["Quantity"]) == 1 and child["Status"] in expected_status
             and amount(child[price_column]) == price + ticks * TICK,
             "terminal_bracket_disagrees_with_verified_40_30")
        need(time_at(child["Closing time"], zone) == trade["exit_utc"], "native_oco_closure_unverified")


def link_attempt(attempt, eligible, start, symbol, start_time, end_time, by_exit, claims, zone):
    proof, price, ids = route_proof(attempt, eligible, start, symbol, start_time, end_time)
    possible = [item for child in ids for item in by_exit.get(child, ())]
    need(possible, "native_closed_trade_not_provided")
    first = possible[0][0]
    need(all(trade == first for trade, _ in possible), "conflicting_native_trade_links")
    need(first["symbol"] == symbol and first["side"] == "long" and first["quantity"] == 1
         and first["entry_type"] == "Market" and first["entry_price"] == price
         and first["entry_utc"].astimezone(start_time.tzinfo).date() == start_time.date(),
         "native_trade_does_not_match_verified_entry")
    native_id = proof.get("native_entry_order_id") or proof.get("entry_order_id")
    need(native_id is None or native_id == first["entry_id"], "native_entry_order_id_conflicts")
    need(classify(first, claims) == ("ib3c", "attributed_by_exact_native_order_id"),
         "native_id_attribution_is_missing_or_conflicting")
    for trade, orders in possible:
        same_native_bracket(trade, orders, price, ids, zone)
    return first


def analyze_session(events, by_exit, claims, export_zone, israel):
    starts = [row for row in events if row["event"] == "ib3c_forward_start"]
    if not starts:
        return None
    need(len(starts) == 1, "duplicate_forward_session_start")
    start = starts[0]
    if start.get("all_day") is True:
        return None
    symbol = contract(start.get("execution_contract"))
    need(symbol and start.get("arm") in ARMS, "forward_scope_unverified")
    day = date.fromisoformat(start["session_date"])
    start_time = datetime.combine(day, time(18), israel)
    end_time = start_time + timedelta(hours=1)
    instrument = FUTURE.fullmatch(symbol)[1]
    if "instrument" in start:
        need(start["instrument"] == instrument, "forward_instrument_disagrees_with_contract")
    if "window_start_utc_epoch" in start or "window_end_utc_epoch" in start:
        need((start.get("window_start_utc_epoch"), start.get("window_end_utc_epoch"))
             == (int(start_time.timestamp()), int(end_time.timestamp())), "forward_window_manifest_mismatch")
    coverage = {"scan_unavailable_observations": 0}
    out = {"instrument": instrument, "contract": symbol,
           "date_israel": day.isoformat(), "arm": start["arm"], "mode": start.get("mode"),
           "journal_started_utc": stamp(start).astimezone(timezone.utc).isoformat(),
           "coverage": coverage, "attempts": 0, "unresolved": Counter(), "trades": []}
    if out["mode"] != "RUN":
        out["status"] = "excluded_non_run"
        return out
    bootstrap = [r for r in events if r["event"] == "session_start" and r.get("mode") == "RUN"]
    need(len(bootstrap) == 1 and (start.get("target_ticks"), start.get("stop_ticks")) == (40, 30)
         and start.get("entry_timezone") == "Asia/Jerusalem", "forward_fixed_bracket_scope_unverified")
    config = bootstrap[0].get("config") or {}
    bind = config.get("position_guard") or {}
    need(config.get("ib3c_forward_paper") == start["arm"] and config.get("ib3c_dynamic_stop") is False
         and bind.get("paper_only") is True and contract(bind.get("expected_execution_contract")) == symbol,
         "journal_not_pinned_to_fixed_paper_arm")
    attempts, eligible = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for row in events:
        event = row["event"]
        if event == "click_attempt" and not row.get("attempt_id"):
            out["attempts"] += 1
            out["unresolved"]["dispatch_without_attempt_id"] += 1
        if row.get("attempt_id"):
            attempts[row["attempt_id"]][event].append(row)
        if event == "ib3c_forward_signal":
            eligible[row.get("signal_id"), row.get("signal_bar_close")].append(row)
        if event == "scan_unavailable" and start_time <= stamp(row) < end_time:
            coverage["scan_unavailable_observations"] += 1
    for attempt in attempts.values():
        if not attempt["click_attempt"] and not attempt["post_entry_verification"]:
            continue
        out["attempts"] += 1
        try:
            need(not any(key.startswith("ib3c_dynamic_stop_") for key in attempt),
                 "dynamic_management_detected_on_fixed_arm")
            out["trades"].append(link_attempt(
                attempt, eligible, start, symbol, start_time, end_time, by_exit, claims, export_zone,
            ))
        except Unverified as exc:
            out["unresolved"][str(exc)] += 1
    coverage["feed_ready_by_window_start"] = any(
        row["event"] == "ib3c_forward_feed_ready" and row.get("arm") == start["arm"]
        and row.get("session_date") == start["session_date"] and stamp(row) <= start_time for row in events
    )
    completed = [
        row for row in events if row["event"] == "ib3c_forward_session_complete" and row.get("mode") == "RUN"
        and row.get("arm") == start["arm"] and row.get("session_date") == start["session_date"]
        and row.get("feed_seen") is True and stamp(row) >= end_time
    ]
    coverage["complete_marker"] = len(completed) == 1
    coverage["started_by_window_start"] = stamp(start) <= start_time and start.get("started_before_window") is not False
    if coverage["complete_marker"]:
        marker = completed[0]
        if "instrument" in marker or "execution_contract" in marker:
            need(marker.get("instrument") == instrument and contract(marker.get("execution_contract")) == symbol,
                 "complete_marker_scope_disagrees_with_start")
        if "feed_heartbeats" in marker:
            count = marker["feed_heartbeats"]
            first, last = marker.get("first_window_heartbeat"), marker.get("last_window_heartbeat")
            coverage["window_heartbeat_count"] = count
            coverage["window_boundary_heartbeats"] = (
                type(count) is int and count > 0 and type(first) is int and type(last) is int
                and int(start_time.timestamp()) <= first <= int(start_time.timestamp()) + 3
                and int(end_time.timestamp()) - 3 <= last < int(end_time.timestamp())
            )
    coverage["session_exception"] = any(row["event"] == "session_exception" for row in events)
    complete = (coverage["complete_marker"] and coverage["feed_ready_by_window_start"]
                and coverage["started_by_window_start"] and not coverage["scan_unavailable_observations"]
                and coverage.get("window_boundary_heartbeats", True)
                and not coverage["session_exception"])
    out["status"] = ("complete" if complete and not out["unresolved"]
                     else "pending_reconciliation" if out["unresolved"] else "incomplete_coverage")
    return out


def report(paths, pairs, export_zone):
    native, rejected = native_exports(pairs, export_zone)
    claims = journal_claims(paths)
    israel, sessions, invalid = ZoneInfo("Asia/Jerusalem"), [], Counter()
    for events in journal_sessions(paths).values():
        try:
            session = analyze_session(events, native, claims, export_zone, israel)
        except Unverified as exc:
            invalid[str(exc)] += 1
            continue
        except (KeyError, TypeError, ValueError, OverflowError):
            invalid["invalid_forward_journal_schema"] += 1
            continue
        if session:
            sessions.append(session)
    claimed = Counter((t["symbol"], t["entry_id"], t["exit_id"]) for s in sessions for t in s["trades"])
    for session in sessions:
        trades = []
        for trade in session["trades"]:
            if claimed[trade["symbol"], trade["entry_id"], trade["exit_id"]] > 1:
                session["unresolved"]["native_trade_claimed_multiple_times"] += 1
                session["status"] = "pending_reconciliation"
            else:
                trades.append(trade)
        session["verified_trades"] = [public_row(t) for t in trades]
        session["verified_closed_trades"] = len(trades)
        session["winning_trades"] = sum(t["net_usd"] > 0 for t in trades)
        session["losing_trades"] = sum(t["net_usd"] < 0 for t in trades)
        session["verified_fees_usd"] = str(sum(t["fees_usd"] for t in trades)) if trades else None
        session["verified_net_usd"] = str(sum(t["net_usd"] for t in trades)) if trades else None
        session["complete_net_usd"] = (
            str(sum(t["net_usd"] for t in trades)) if session["status"] == "complete" else None
        )
        del session["trades"]
    by_arm = {}
    for instrument in INSTRUMENTS:
        by_arm[instrument] = {}
        for arm in ARMS:
            chosen = [s for s in sessions if (s["instrument"], s["arm"]) == (instrument, arm)]
            totals = [amount(s["complete_net_usd"]) for s in chosen if s["complete_net_usd"] is not None]
            observed = [amount(s["verified_net_usd"]) for s in chosen if s["verified_net_usd"] is not None]
            fees = [amount(s["verified_fees_usd"]) for s in chosen if s["verified_fees_usd"] is not None]
            by_arm[instrument][arm] = {
                "complete_sessions": len(totals), "complete_net_usd": str(sum(totals)) if totals else None,
                "verified_closed_trades": sum(s["verified_closed_trades"] for s in chosen),
                "winning_trades": sum(s["winning_trades"] for s in chosen),
                "losing_trades": sum(s["losing_trades"] for s in chosen),
                "verified_net_usd": str(sum(observed)) if observed else None,
                "verified_fees_usd": str(sum(fees)) if fees else None,
                "unresolved": sum(sum(s["unresolved"].values()) for s in chosen),
                "sessions": dict(Counter(s["status"] for s in chosen)),
            }
    daily_arms = defaultdict(set)
    for s in sessions:
        if s["mode"] == "RUN":
            daily_arms[s["instrument"], s["date_israel"]].add(s["arm"])
    return {"by_instrument_and_arm": by_arm, "sessions": sessions, "invalid_journal_sessions": invalid,
            "dates_with_both_arms": [{"instrument": instrument, "date_israel": day}
                                    for (instrument, day), arms in sorted(daily_arms.items()) if len(arms) > 1],
            "unresolved_native_export_groups": rejected, "native_export_pairs_supplied": len(pairs)}


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--journal", type=Path, action="append", default=[])
    cli.add_argument("--journal-dir", type=Path, help="Look for named IB3C forward logs in this directory")
    cli.add_argument("--export", type=Path, nargs=2, action="append", default=[],
                     metavar=("ORDER_HISTORY", "TRADE_HISTORY"))
    cli.add_argument("--time-zone", required=True, help="Time zone used by both native exports")
    cli.add_argument("--out", type=Path, help="Optional new JSON output file")
    args = cli.parse_args()
    journal_paths = set(args.journal)
    if args.journal_dir:
        journal_paths.update(args.journal_dir.glob("*ib3c-forward-paper*.jsonl"))
    result = report(sorted(journal_paths), args.export, ZoneInfo(args.time_zone))
    data = json.dumps(result, indent=2, ensure_ascii=False)
    if args.out:
        with args.out.open("x", encoding="utf-8") as stream:
            stream.write(data + "\n")
    else:
        print(data)


if __name__ == "__main__":
    main()
