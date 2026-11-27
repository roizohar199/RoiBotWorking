"""Read-only exact linking of matching TradingView native Paper history exports.

Use Order ID to link both legs, never price/time proximity for strategy.
Confirmed journal entry-order IDs are strongest. An exact terminal TP/SL
child ID also qualifies when the journal verified ownership and fill.
Missing, ambiguous and foreign provenance remain separately reported.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

ORDER_FIELDS = {
    "Order ID", "Symbol", "Side", "Type", "Status", "Quantity", "Fill price",
    "Commission", "Placing time", "Closing time",
}
TRADE_FIELDS = {
    "Order ID", "Symbol", "Trade number", "Type", "Date and time", "Price",
    "Size (qty)", "Net PnL USD", "Commission USD",
}
FUTURE = re.compile(r"CME_MINI:(M?NQ)[HMUZ]20[0-9]{2}")
ORDER_ID = re.compile(r"[0-9]{5,20}")
TICK = Decimal(".25")
COMPONENT = Decimal(".01")
VALUE = {"NQ": Decimal(20), "MNQ": Decimal(2)}
VALID_ORDER_TYPES = {"Market", "Limit", "Stop", "Stop Limit", "Take Profit", "Stop Loss"}
ENTRY_ID_KEYS = ("entry_order_id", "native_entry_order_id")
CHILD_KEYS = {"take_profit_order_id": "Take Profit", "stop_loss_order_id": "Stop Loss"}
CONTRACT_EVENTS = {"post_entry_verification", "ib3c_dynamic_stop_verified"}


class Unverified(ValueError):
    pass


def need(check, issue):
    if not check:
        raise Unverified(issue)


def rows(path, fields):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        need(fields.issubset(reader.fieldnames or ()), "required_native_columns_missing")
        return list(reader)


def amount(value):
    try:
        result = Decimal(str(value))
        need(result.is_finite(), "nonfinite_amount")
        return result
    except InvalidOperation as exc:
        raise Unverified("invalid_amount") from exc


def position(value):
    result = amount(value)
    need(result == int(result) and result > 0, "nonpositive_or_fractional_quantity")
    return int(result)


def time_at(value, zone):
    try:
        stamp = datetime.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise Unverified("invalid_timestamp") from exc
    if stamp.tzinfo is None:
        local = stamp.replace(tzinfo=zone)
        need(local.utcoffset() == local.replace(fold=1).utcoffset(), "ambiguous_export_time")
        stamp = local
    return stamp.astimezone(timezone.utc)


def trade_time_at(value, zone):
    try:
        return time_at(value, zone), bool(re.search(r"[ T]\d{2}:\d{2}:\d{2}", value))
    except Unverified as exc:
        if str(exc) != "invalid_timestamp":
            raise
    for layout, seconds in (("%b %d, %Y, %H:%M:%S", True), ("%b %d, %Y, %H:%M", False)):
        try:
            local = datetime.strptime(value, layout)
        except (ValueError, TypeError):
            continue
        return time_at(local.isoformat(), zone), seconds
    raise Unverified("invalid_trade_timestamp")


def trade_key(row):
    return row["Symbol"], row["Trade number"]


def same(a, b, issue):
    need(a == b, issue)


def exact_trade(key, legs, order_map, used_order_ids, zone):
    symbol, trade_number = key
    valid = FUTURE.fullmatch(symbol)
    need(valid, "unsupported_dated_contract")
    need(len(legs) == 2, "incomplete_or_duplicate_trade_legs")
    grouped = {}
    sides = set()
    for row in legs:
        parts = row["Type"].split()
        need(len(parts) == 2 and parts[0] in ("Entry", "Exit") and parts[1] in ("long", "short"),
             "trade_leg_invalid")
        need(parts[0] not in grouped, "trade_leg_duplicate")
        grouped[parts[0]] = row
        sides.add(parts[1])
    need(len(sides) == 1, "trade_legs_direction_mismatch")
    entry, exit_ = grouped["Entry"], grouped["Exit"]
    direction = sides.pop()
    side = 1 if direction == "long" else -1
    expected = ("Buy", "Sell") if side == 1 else ("Sell", "Buy")
    quantity = position(entry["Size (qty)"])
    same(quantity, position(exit_["Size (qty)"]), "trade_leg_quantity_mismatch")
    details = {}
    for name, row, order_side in zip(("entry", "exit"), (entry, exit_), expected):
        identifier = row["Order ID"]
        need(ORDER_ID.fullmatch(identifier or "") and used_order_ids[identifier] == 1,
             "ambiguous_or_invalid_trade_order_id")
        linked = order_map.get(identifier, ())
        need(len(linked) == 1, "order_missing_or_duplicate")
        order = linked[0]
        same(order["Symbol"], symbol, "order_contract_mismatch")
        same(order["Status"], "Filled", "order_not_filled")
        same(order["Side"], order_side, "order_direction_mismatch")
        same(position(order["Quantity"]), quantity, "order_quantity_mismatch")
        need(order["Type"] in VALID_ORDER_TYPES, "unsupported_native_order_type")
        price, fee = amount(row["Price"]), amount(order["Commission"])
        need(price > 0 and price % TICK == 0 and fee >= 0, "invalid_fill_tick_or_fee")
        same(amount(order["Fill price"]), price, "fill_price_mismatch")
        stamp = time_at(order["Closing time"], zone)
        reported, exact_seconds = trade_time_at(row["Date and time"], zone)
        shown = stamp if exact_seconds else stamp.replace(second=0, microsecond=0)
        same(reported, shown, "native_fill_timestamp_mismatch")
        need(time_at(order["Placing time"], zone) <= stamp, "fill_precedes_order")
        details[name] = identifier, price, fee, stamp, order["Type"]
    first, last = details["entry"], details["exit"]
    need(first[3] <= last[3], "exit_precedes_entry")
    total_fee = first[2] + last[2]
    for row in (entry, exit_):
        same(amount(row["Commission USD"]), total_fee, "commission_mismatch")
    net = ((last[1] - first[1]) * quantity * VALUE[valid[1]] * side - total_fee).quantize(COMPONENT)
    same(amount(entry["Net PnL USD"]), net, "entry_net_disagrees")
    same(amount(exit_["Net PnL USD"]), net, "exit_net_disagrees")
    return {
        "symbol": symbol, "trade_number": trade_number, "side": direction,
        "quantity": quantity, "entry_id": first[0], "exit_id": last[0], "entry_price": first[1],
        "exit_price": last[1], "entry_utc": first[3], "exit_utc": last[3], "entry_type": first[4],
        "exit_type": last[4], "fees_usd": total_fee, "net_usd": net,
    }


def journal_claims(paths):
    claims = defaultdict(list)
    for path in paths:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if not line.strip():
                    continue
                r = json.loads(line)
                event = r.get("event")
                if (event not in CONTRACT_EVENTS or not r.get("attempt_id") or not r.get("source")
                    or r.get("account_type") != "paper" or r.get("broker") != "Paper Trading"
                    or r.get("fill_verified") is not True):
                    continue
                for field in ENTRY_ID_KEYS:
                    if ORDER_ID.fullmatch(str(r.get(field) or "")):
                        claims[str(r[field])].append(("entry", None, r))
                if r.get("protection_verified") is True:
                    for field, reason in CHILD_KEYS.items():
                        if ORDER_ID.fullmatch(str(r.get(field) or "")):
                            claims[str(r[field])].append(("exit", reason, r))
    return claims


def classify(trade, claims):
    identifiers = set()
    if not claims:
        return None, "no_exact_journal_link"
    for leg in ("entry", "exit"):
        for claimed_leg, reason, row in claims.get(trade[leg + "_id"], ()):
            if claimed_leg != leg:
                continue
            contract = str(row.get("contract") or "")
            if contract not in (trade["symbol"], trade["symbol"].split(":")[1]):
                return None, "conflicting_journal_contract"
            wanted = "buy" if trade["side"] == "long" else "sell"
            if (row.get("side") != wanted or amount(row.get("fill_price")) != trade["entry_price"]
               or position(row.get("filled_quantity")) != trade["quantity"]):
                return None, "conflicting_journal_fill"
            if reason and reason != trade["exit_type"]:
                return None, "conflicting_journal_exit_role"
            identifiers.add((row["attempt_id"], row["source"]))
    if not identifiers:
        return None, "no_exact_journal_link"
    if len(identifiers) != 1:
        return None, "multiple_journal_attempts_or_sources"
    return identifiers.pop()[1], "attributed_by_exact_native_order_id"


def reconcile(orders_path, trades_path, zone, *, contract=None, journals=()):
    export_orders = rows(orders_path, ORDER_FIELDS)
    export_trades = rows(trades_path, TRADE_FIELDS)
    all_ids = Counter(row["Order ID"] for row in export_trades)
    order_map = defaultdict(list)
    for row in export_orders:
        order_map[row["Order ID"]].append(row)
    grouped = defaultdict(list)
    for row in export_trades:
        if not contract or row["Symbol"] == contract:
            grouped[trade_key(row)].append(row)
    claims = journal_claims(journals)
    rejected, attribution = Counter(), Counter()
    proved = []
    for key, group in grouped.items():
        try:
            trade = exact_trade(key, group, order_map, all_ids, zone)
        except Unverified as exc:
            rejected[str(exc)] += 1
            continue
        try:
            trade["strategy_source"], status = classify(trade, claims)
        except Unverified:
            trade["strategy_source"], status = None, "incomplete_journal_proof"
        attribution[status] += 1
        proved.append(trade)
    return proved, rejected, attribution


def public_row(native):
    item = {key: value for key, value in native.items() if key not in ("entry_id", "exit_id")}
    return {key: value.isoformat() if isinstance(value, datetime)
            else str(value) if isinstance(value, Decimal) else value for key, value in item.items()}


def main():
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--orders", type=Path, required=True)
    cli.add_argument("--trades", type=Path, required=True)
    cli.add_argument("--time-zone", required=True, help="Zone used by both native exports, e.g. Asia/Jerusalem")
    cli.add_argument("--contract", help="Exact fully qualified contract, e.g. CME_MINI:NQZ2026")
    cli.add_argument("--journal", type=Path, action="append", default=[])
    cli.add_argument("--source", help="Exact journal strategy label; unattributed trades excluded from scored net")
    cli.add_argument("--out", type=Path, help="Optional new output file for verified rows without native order IDs")
    args = cli.parse_args()
    actual, rejected, attribution = reconcile(args.orders, args.trades, ZoneInfo(args.time_zone),
                                               contract=args.contract, journals=args.journal)
    scored = [row for row in actual if not args.source or row["strategy_source"] == args.source]
    summary = {"fully_linked_native_trades": len(actual), "unresolved_native_groups": sum(rejected.values()),
               "rejected": rejected, "attribution": attribution, "exact_requested_source": args.source,
               "scored_trades": len(scored), "net_usd": str(sum(row["net_usd"] for row in scored)),
               "fees_usd": str(sum(row["fees_usd"] for row in scored))}
    if args.out:
        with args.out.open("x", encoding="utf-8") as handle:
            json.dump({"summary": summary, "verified_trades": [public_row(row) for row in scored]},
                      handle, ensure_ascii=False, indent=2)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
