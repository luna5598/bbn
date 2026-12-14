"""Compare price, taker flow, open interest and exits on every mature early alert."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
import hashlib
import json
from math import sqrt
from pathlib import Path
from random import Random
from statistics import mean, quantiles

from fetch_market import FIVE, H, Q, store, unpack
from early_signals import LONG, SHORT, BREAK, LOSS, WAIT, decisions, scan, select
from entry_context import change_oi, load_oi, load_rates
from entry_validation import account
from replay_entries import FOLLOWUP, P, evaluate_sources
from snapshot_study import DAY, WARMUP, jobs_for, month_keys, read_symbol, utc_day
from baseline_execution import simulate_next_open
from entry_timing import HOLD

PHASES = ("first", "second", "repeat")
EXITS = ("base", "blend", "target")


def phase(times, signal, start):
    """Count prior reported impulses. Never count the source itself."""
    if signal < start+DAY:
        return None
    count = bisect_left(times, signal)-bisect_left(times, signal-DAY)
    return PHASES[min(count, 2)]


def price_inputs(grid, decision):
    # Bars are keyed by OPEN time. The latest price aligned to OI is lagged one close.
    three = [grid[decision-i*FIVE] for i in (3, 2, 1)]
    ratios = [b[10]/b[7] if b[7] > 0 else None for b in three]
    recent = three[1]
    prior = grid[decision-2*FIVE-H]
    change = None
    if recent[7] > 0 and prior[7] > 0:
        change = 100*(recent[4]/prior[4]-1)
    return ratios, change


def slow_atr(quarters, ends, decision):
    right = bisect_right(ends, decision)
    bars = quarters[max(0, right-97):right]
    if len(bars) < 97 or bars[-1][0]+Q != decision//Q*Q:
        raise ValueError("Need 97 closed quarters for ATR96")
    return mean(max(b[2]-b[3], abs(b[2]-a[4]), abs(b[3]-a[4])) for a, b in zip(bars, bars[1:]))


def features(row, grid, quarters, ends, radar, start):
    t = row["decision_ts"]
    ratios, change = price_inputs(grid, t)
    high = max(grid[ts][2] for ts in range(t-DAY, t, FIVE))
    return dict(symbol=row["symbol"], side=row["side"], signal_ts=row["signal_ts"], decision_ts=t,
                level=row["level"], close=row["decision_close"], high_24h=high, atr14=row["atr"],
                atr96=slow_atr(quarters, ends, t), taker_shares=ratios, price_1h_pct=change,
                phase=phase(radar, row["signal_ts"], start))


def entry_flags(f):
    """Only pre-entry information. The confirmation label is deliberately separate."""
    a, b, c = f["taker_shares"]
    price, oi = f["price_1h_pct"], f["oi_1h_pct"]
    chosen = ["all"]
    if None in (a, b, c, price, oi):
        return chosen
    chosen.append("observed")
    if f["phase"]:
        chosen.append(f["phase"])
    if price <= 0:
        return chosen
    chosen.append("price")
    long = f["side"] == "多"
    taker_ok = a < b < c if long else a > b > c
    oi_ok = oi > 0 if long else oi < 0
    if taker_ok:
        chosen.append("taker")
    if oi_ok:
        chosen.append("oi")
    if taker_ok and oi_ok:
        chosen.append("joint")
        if not long and f["phase"] == "repeat" and f["high_24h"]-f["close"] <= f["atr14"]:
            chosen.append("at_high")
    return chosen


def label(f, confirmed_at, grid):
    """After-the-fact path label only. Missing terminal volume is never a failed break."""
    if confirmed_at is None:
        return "unconfirmed"
    deadline = f["signal_ts"]+WAIT
    if not f["decision_ts"] < confirmed_at <= deadline:
        raise ValueError("Confirmation outside the original alert window")
    end = grid[deadline-FIVE]
    if not end[7]:
        return "unknown_end"
    held = end[4] > f["level"] if f["side"] == "多" else end[4] < f["level"]
    return "held" if held else "failed"


def alternative(event, f, path, end, mode):
    """Blend 14 and 96 completed ranges. Fix any target before the simulated fill."""
    if mode not in ("blend", "target"):
        raise ValueError("Unknown exit")
    scale = sqrt(f["atr14"]*f["atr96"])
    target = None
    if mode == "target":
        target = f["close"]+(4 if f["side"] == "多" else -4)*scale
        if target <= 0:
            return None, "invalid_target"
    result = simulate_next_open(event["entry_ts"], path, event["side"], 2*scale, target_price=target,
                                trail_distance=3*scale, horizon_candles=HOLD//FIVE, as_of_ts=end, step_ms=FIVE)
    if result.reason in ("invalid_levels", "gap_invalid_target"):
        return None, result.reason
    if result.gross_return is None:
        raise ValueError("Incomplete alternate path: "+result.reason)
    return dict(event, execution=asdict(result), stop_distance=2*scale, trail_distance=3*scale,
                target_price=target), "evaluated"


def score(task):
    job, sources, radar = task
    symbol, start, end = job[1], job[4], job[5]
    data = read_symbol(job)
    grid = {b[0]: b for b in data[3]}
    ends = [b[0]+Q for b in data[1]]
    records, confirmations, closes = [], {}, {}
    for row, event in evaluate_sources(sources, {symbol: data}, {symbol: grid}, end, {}, decide=decisions):
        if row["signal_ts"] > end-FOLLOWUP:
            continue
        route = row["route"]
        if route in (BREAK, LOSS):
            confirmations[row["side"], row["signal_ts"]] = row["decision_ts"]
        if route not in (LONG, SHORT):
            continue
        f = features(row, grid, data[1], ends, radar, start)
        variants, status = {}, {"base": row["evaluation"]}
        if event:
            entry = event["entry_ts"]
            path = [grid[t] for t in range(entry, entry+HOLD, FIVE)]
            variants["base"] = event
            for mode in EXITS[1:]:
                order, status[mode] = alternative(event, f, path, end, mode)
                if order:
                    variants[mode] = order
            last = max(o["execution"]["exit_ts_max"] for o in variants.values())
            closes.update({t: grid[t][4] for t in range(entry, last, FIVE)})
        records.append(dict(inputs=f, orders=variants, status=status))
    for record in records:
        f = record["inputs"]
        at = confirmations.get((f["side"], f["signal_ts"]))
        record.update(confirmed_at=at, outcome=label(f, at, grid))
    return symbol, records, closes


def prepare(snapshot, root, start, workers):
    end = start+90*DAY
    cache = root/"klines"
    manifest = cache/"manifest-5m.json"
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, groups, _, radar = select(pool.map(scan, jobs.values()), start)
        tasks = [(jobs[s], sources, radar[s]) for s, sources in sorted(groups.items())]
        records, closes = [], {}
        for symbol, rows, prices in pool.map(score, tasks):
            records.extend(rows)
            closes[symbol] = prices
    return dict(start=start, end=end, records=records, closes=closes, coverage=coverage,
                membership_basis="retrospective_online_snapshot",
                snapshot_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())


def outcomes(rows):
    counts = Counter(row["outcome"] for row in rows)
    confirmed = len(rows)-counts["unconfirmed"]
    known = counts["held"]+counts["failed"]
    return dict(alerts=len(rows), confirmed=confirmed, unconfirmed=counts["unconfirmed"],
                failed=counts["failed"], held=counts["held"], unknown_end=counts["unknown_end"],
                confirm_pct=100*confirmed/len(rows) if rows else None,
                failure_pct=100*counts["failed"]/known if known else None)


def cohorts(rows, side):
    panel = [r for r in rows if r["inputs"]["side"] == side]
    labels = ["all", "observed", "price", "taker", "oi", "joint", *PHASES]
    if side == "空":
        labels.append("at_high")
    for name in labels:
        subset = [r for r in panel if name in r["flags"]]
        yield name, subset, "base"
        if name in ("all", "joint"):
            for mode in EXITS[1:]:
                yield name+"_"+mode, subset, mode


def run_window(rows, marks, left, right, config, rates, keep_trades):
    rows = [r for r in rows if left <= r["inputs"]["signal_ts"] <= right-FOLLOWUP]
    tables, ledgers = {}, {}
    for side in ("多", "空"):
        tables[side], ledgers[side] = {}, {}
        for name, subset, mode in cohorts(rows, side):
            orders = [r["orders"][mode] for r in subset if mode in r["orders"]]
            results, trades = account(orders, marks, left, right, config, rates)
            rejected = Counter(r["status"].get(mode, r["status"]["base"]) for r in subset
                               if mode not in r["orders"])
            tables[side][name] = dict(**outcomes(subset), eligible=len(orders),
                                      unavailable=dict(rejected), **results)
            if keep_trades:
                ledgers[side][name] = trades
    return dict(start=left, end=right, tables=tables), ledgers


def block_deltas(books, start, draws=2000):
    """Resample the same three-day groups for all fixed ledgers, keeping cross-asset clustering."""
    names = ("observed", "taker", "oi", "joint")
    totals = {}
    for name in names:
        blocks = [[0., 0] for _ in range(30)]
        for trade in books[name]["base"]:
            i = (trade["signal_ts"]-start)//(3*DAY)
            if not 0 <= i < len(blocks):
                raise ValueError("Trade outside 90 day window")
            blocks[i][0] += trade["R"]
            blocks[i][1] += 1
        totals[name] = blocks

    def averages(indices):
        means = {}
        for name, blocks in totals.items():
            n = sum(blocks[i][1] for i in indices)
            means[name] = sum(blocks[i][0] for i in indices)/n if n else None
        return {name: means["joint"]-means[name] if None not in (means[name], means["joint"]) else None
                for name in names[:-1]}

    actual = averages(range(30))
    sampled = {name: [] for name in actual}
    rng = Random(20261214)
    for _ in range(draws):
        for name, delta in averages(rng.choices(range(30), k=30)).items():
            if delta is not None:
                sampled[name].append(delta)
    result = {}
    for name, values in sampled.items():
        low = high = None
        if len(values) >= max(2, .95*draws):
            q = quantiles(values, n=40, method="inclusive")
            low, high = q[0], q[-1]
        result[name] = dict(delta_R=actual[name], low_R=low, high_R=high, valid=len(values), draws=draws)
    return result


def evaluate(data, funding, oi, output, workers, fetch=False):
    start, end = data["start"], data["end"]
    rows = data["records"]
    interest, hashes = load_oi(oi, [r["inputs"] for r in rows], fetch, workers)
    for r in rows:
        f = r["inputs"]
        f["oi_1h_pct"] = change_oi(interest.get(f["symbol"], {}), f["decision_ts"])
        r["flags"] = entry_flags(f)
    del interest
    orders = [e for r in rows for e in r["orders"].values()]
    _, rate_index, rate_hashes = load_rates(funding, orders, start, end, fetch)
    marks = {s: {int(t): (None, None, None, None, c) for t, c in v.items()}
             for s, v in data["closes"].items()}
    config = P.read(P.EXECUTION_PLAN)
    summary = {k: data[k] for k in ("start", "end", "snapshot_sha256", "manifest_sha256",
                                    "coverage", "membership_basis")}
    windows = {}
    windows["full"], ledgers = run_window(rows, marks, start, end, config, rate_index, True)
    for i in range(3):
        left = start+i*30*DAY
        windows[f"block_{i+1}"], _ = run_window(rows, marks, left, left+30*DAY, config, rate_index, False)
    summary["joint_minus"] = {side: block_deltas(books, start) for side, books in ledgers.items()}
    summary.update(windows=windows, costs=config["scenarios"], portfolio=config["portfolio"],
                   oi_sha256=hashes, funding_sha256=rate_hashes, funding_in_pnl=False)
    detail = dict(signals=[{k: v for k, v in r.items() if k != "orders"} for r in rows],
                  ledgers=ledgers)
    output.mkdir(parents=True, exist_ok=True)
    store(output/"flow_trades.json.gz", json.dumps(detail, ensure_ascii=False, allow_nan=False).encode())
    P.dump(output/"flow_summary.json", summary)
    return summary


def main():
    from archive_cache import fetch_monthly
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Single frozen online Alpha roster")
    parser.add_argument("directory", type=Path, help="A dedicated directory per 90 days, as in early_signals")
    parser.add_argument("--start", type=utc_day, required=True, help="UTC start day, inclusive")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--oi-cache", type=Path, help="Optional shared cache of daily metrics archives")
    parser.add_argument("--download", action="store_true", help="Fetch missing public data")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    root, start = args.directory, args.start
    if args.download:
        cache = root/"klines"
        jobs = jobs_for(unpack(args.snapshot), cache, [], start, start+90*DAY)
        fetch_monthly(cache, jobs, list(month_keys(start-WARMUP, start+90*DAY)), "5m", args.workers)
    data = prepare(args.snapshot, root, start, args.workers)
    result = evaluate(data, root/"funding", args.oi_cache or root/"oi", root, args.workers, args.download)
    for side, tables in result["windows"]["full"]["tables"].items():
        print(side, tables["all"]["alerts"], "alerts,", tables["observed"]["alerts"],
              "fully observed,", tables["joint"]["base"]["trades"], "joint fills")
    print(root/"flow_summary.json")


if __name__ == "__main__":
    main()
