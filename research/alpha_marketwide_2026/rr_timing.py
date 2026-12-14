"""Paired Alpha entry clocks and confirmation rules, zero fees/slippage, fixed 2.5R."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean

from early_signals import LOSS, RETEST, SHORT, decisions, market_at, scan, select
from fetch_market import FIVE, store, unpack
from replay_entries import P, prepare_sources
from rr_signals import (DOWNSIDE, REWARD, candle_distance, downside_longs, entry_candidate,
                        execution_plan, fixed_exit, outcomes)
from snapshot_study import DAY, WARMUP, jobs_for, month_keys, read_symbol, utc_day
from entry_timing import HOLD

FADE, RECLAIM = DOWNSIDE
FILTERS = {LOSS: "fade_loss", RETEST: "retest_buy", RECLAIM: "fade_reclaim"}
ROUTES = (SHORT, LOSS, RETEST, FADE, RECLAIM, *FILTERS.values())
STOPS = ("candle", "atr1", "atr2")
CLOCKS = (0, 5)
MARKETS = ("aligned", "mixed", "opposed")
ZERO = dict(fee_pct=0., slippage_pct=0.)


def signals(source, grid, asof):
    """The earlier warning must belong to the same impulse and precede the decision."""
    if source["kind"] == "downside":
        rows = downside_longs(source, grid, asof)
    elif source["kind"] == "radar":
        rows = decisions(source, grid, asof)
    else:
        return
    warning = None
    for row in rows:
        route, at = row["route"], row["decision_ts"]
        if route in (SHORT, FADE):
            warning = at
        if route == RETEST:
            last, prior = grid[at-FIVE], grid[at-2*FIVE]
            passed = (last[7] > 0 and prior[7] > 0 and last[10]/last[7] > max(.5, prior[10]/prior[7]))
        else:
            passed = route in (LOSS, RECLAIM) and warning is not None and warning < at
        yield dict(row, confirmed_filter=passed, warning_ts=warning)


def market_group(side, mood):
    if mood in ("mixed", "unknown"):
        return mood
    if mood not in ("broad_up", "broad_down"):
        raise ValueError("Unknown market state")
    return "aligned" if (side == "多") == (mood == "broad_up") else "opposed"


def fills(row, grid, end, delay):
    """Evaluate each clock independently. A failed late fill cannot erase an early one."""
    candidate, status = entry_candidate(row, grid, end, delay)
    if candidate is None:
        return {}, status
    entry, atr = candidate["entry_ts"], row["atr"]
    path = [grid[t] for t in range(entry, entry+HOLD, FIVE)]
    distance = candle_distance(row, grid[row["decision_ts"]-FIVE], path[0][1])
    orders = {}
    for stop, risk in (("candle", distance), ("atr1", atr), ("atr2", 2*atr)):
        if risk is None:
            continue
        event = dict(candidate, stop_distance=risk, clock_min=delay, stop_mode=stop)
        order = fixed_exit(event, path, end, ZERO)
        if order is not None:
            orders[stop] = order
    return orders, "evaluated"


def score(task):
    job, sources = task
    symbol, end = job[1], job[5]
    data = read_symbol(job)
    grid = {b[0]: b for b in data[3]}
    events, marks, counts = [], {}, Counter()
    for row, ready in prepare_sources(sources, {symbol: data}, {symbol: grid}, end, {}, decide=signals):
        if not ready:
            counts[row["evaluation"]] += 1
            continue
        for delay in CLOCKS:
            orders, status = fills(row, grid, end, delay)
            counts[f"{delay}_{status}"] += 1
            if not orders:
                continue
            events.extend(orders.values())
            last = max(e["execution"]["exit_ts_max"] for e in orders.values())
            first = min(e["entry_ts"] for e in orders.values())
            marks.update({t: grid[t][4] for t in range(first, last, FIVE)})
    return symbol, events, marks, counts


def prepare(snapshot, cache, start, workers):
    end = start+90*DAY
    manifest = cache/"manifest-5m.json"
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, groups, changes, _ = select(pool.map(scan, jobs.values()), start, include_downside=True)
        tasks = [(jobs[s], [r for r in sources if r["kind"] != "long"]) for s, sources in sorted(groups.items())]
        events, closes, counts = [], {}, Counter()
        for symbol, orders, marks, reasons in pool.map(score, tasks):
            counts.update(reasons)
            closes[symbol] = marks
            for event in orders:
                mood = market_at(changes, symbol, event["decision_ts"])
                event.update(market=mood, market_group=market_group(event["side"], mood))
            events.extend(orders)
    return dict(start=start, end=end, events=events, closes=closes, coverage=coverage,
                counts=counts, membership_basis="retrospective_online_snapshot",
                snapshot_sha256=sha256(snapshot.read_bytes()).hexdigest(),
                manifest_sha256=sha256(manifest.read_bytes()).hexdigest())


def trade_key(row):
    return tuple(row[k] for k in ("symbol", "signal_ts", "decision_ts", "side"))


def pairs(first, delayed):
    """Match only after both portfolios have closed. Never use overlap as a filter."""
    left = {trade_key(t): t for t in first}
    right = {trade_key(t): t for t in delayed}
    if len(left) != len(first) or len(right) != len(delayed):
        raise ValueError("Duplicate decision in account")
    both = sorted(left.keys() & right.keys())
    if any(right[k]["entry_ts"] != left[k]["entry_ts"]+FIVE for k in both):
        raise ValueError("Mismatched entry clocks")
    delta = [left[k]["R"]-right[k]["R"] for k in both]
    return dict(matched=len(both), immediate_only=len(first)-len(both), delayed_only=len(delayed)-len(both),
                mean_delta_R=mean(delta) if delta else None,
                immediate_tp=sum(left[k]["reason"] == "tp" for k in both),
                delayed_tp=sum(right[k]["reason"] == "tp" for k in both))


def run_account(orders, marks, data, plan):
    index = {trade_key(e): e for e in orders}
    if len(index) != len(orders):
        raise ValueError("Duplicate order in account")
    totals = P.evaluate(orders, marks, data["start"], data["end"], plan, 0., 0., step_ms=FIVE)
    if not totals["valid"]:
        raise ValueError(f"Incomplete account: {totals['failures']}")
    ledger = totals["ledger"]
    for row in ledger:
        event = index[trade_key(row)]
        row.update({k: event[k] for k in ("market_group", "route", "stop_price", "target_price")})
    stats = {k: totals[k] for k in ("trades", "symbols", "counts", "mean_R", "win_rate_pct",
                                    "return_pct", "max_5m_close_liquidation_equity_drawdown_pct")}
    stats.update(outcomes(ledger))
    return stats, ledger


def arms(events, include_markets):
    for route in ROUTES:
        if route in FILTERS.values():
            subset = [e for e in events if FILTERS.get(e["route"]) == route and e["confirmed_filter"]]
        else:
            subset = [e for e in events if e["route"] == route]
        yield route, subset
        if include_markets and route in FILTERS:
            for group in MARKETS:
                yield f"{route}_{group}", [e for e in subset if e["market_group"] == group]
    yield "combined", [e for e in events if e["confirmed_filter"]]


def evaluate(data, output):
    plan = execution_plan(True)["portfolio"]
    marks = {s: {int(t): (None, None, None, None, c) for t, c in prices.items()}
             for s, prices in data["closes"].items()}
    summary = {k: v for k, v in data.items() if k not in ("events", "closes")}
    tables, ledgers, comparisons = {}, {}, {}
    for stop in STOPS:
        tables[stop], ledgers[stop] = {}, {}
        for delay in CLOCKS:
            name = str(delay)
            table = tables[stop][name] = {}
            books = ledgers[stop][name] = {}
            orders = [e for e in data["events"] if e["stop_mode"] == stop and e["clock_min"] == delay]
            for route, subset in arms(orders, stop == "candle"):
                table[route], books[route] = run_account(subset, marks, data, plan)
        comparisons[stop] = {r: pairs(early, ledgers[stop]["5"][r]) for r, early in ledgers[stop]["0"].items()}
    output.mkdir(parents=True, exist_ok=True)
    path = output/"timing_trades.json.gz"
    store(path, json.dumps(ledgers, ensure_ascii=False, allow_nan=False).encode())
    summary.update(tables=tables, immediate_minus_delayed=comparisons, plan=plan, costs=ZERO,
                   funding_in_pnl=False, target_R=REWARD, trades_sha256=sha256(path.read_bytes()).hexdigest())
    P.dump(output/"timing_summary.json", summary)
    return summary


def main():
    from archive_cache import fetch_monthly
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("directory", type=Path, help="A dedicated directory per 90 days")
    parser.add_argument("--start", required=True, type=utc_day)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download", action="store_true", help="Download public kline archives")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    start, cache = args.start, args.directory/"klines"
    if args.download:
        jobs = jobs_for(unpack(args.snapshot), cache, [], start, start+90*DAY)
        fetch_monthly(cache, jobs, list(month_keys(start-WARMUP, start+90*DAY)), "5m", args.workers)
    result = evaluate(prepare(args.snapshot, cache, start, args.workers), args.directory/"timing")
    for name, stats in result["tables"]["candle"]["5"].items():
        print(name, "fills", stats["trades"], "targets", stats["tp"], "mean R", stats["mean_R"])


if __name__ == "__main__":
    main()
