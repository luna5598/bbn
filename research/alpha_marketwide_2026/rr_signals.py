"""Replay Alpha entry signals with a fixed cost-adjusted 2.5R target. Research only."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
import hashlib
import json
from math import isclose
from pathlib import Path
from statistics import mean

from fetch_market import FIVE, store, unpack
from early_signals import BREAK, LONG, LOSS, RETEST, SHORT, WAIT, decisions, scan, select
from entry_context import load_rates
from entry_validation import account
from replay_entries import FOLLOWUP, P, evaluate_sources
from snapshot_study import DAY, jobs_for, read_symbol, utc_day
from baseline_execution import simulate_next_open
from entry_timing import HOLD
from trade_costs import price_costs

REJECT = "failed_reclaim"
ROUTES = (LONG, BREAK, RETEST, SHORT, LOSS, REJECT)
REWARD = 2.5


def candidates(source, bars, asof):
    """After the first loss of support, allow one rejection before the original deadline."""
    for row in decisions(source, bars, asof):
        yield row
        if row["route"] != LOSS:
            continue
        level = row["level"]
        deadline = min(asof, source["signal_ts"]+WAIT)
        for t in range(row["decision_ts"], deadline-FIVE+1, FIVE):
            b = bars[t]
            if b[0] != t or b[6]+1 != t+FIVE:
                raise ValueError("Invalid rejection clock")
            if b[7] <= 0:
                continue
            if b[4] >= level:
                break
            if b[2] >= level and b[4] < b[1] and b[10] < .5*b[7]:
                yield dict(row, route=REJECT, decision_ts=t+FIVE, status_ts=t+FIVE)
                break


def levels(opened, side, distance, cost):
    """Solve the linear net P&L for +2.5 times the loss at the raw price stop."""
    if side not in ("多", "空") or distance <= 0:
        raise ValueError("Invalid risk geometry")
    sign = 1 if side == "多" else -1
    stop = opened-sign*distance
    if stop <= 0:
        return None

    def net(price):
        return price_costs(opened, price, side, cost["fee_pct"],
                           cost["slippage_pct"])["net_before_funding_pct"]

    flat, risk = net(opened), -net(stop)
    slope = (flat+risk)/distance
    if risk <= 0 or slope <= 0:
        raise ValueError("Invalid net risk")
    target = opened+sign*(REWARD*risk-flat)/slope
    if target <= 0:
        return None
    if not isclose(net(target)/risk, REWARD, abs_tol=1e-9):
        raise ValueError("Target mismatch")
    return stop, target


def fixed_exit(event, path, end, cost):
    entry, side, distance = event["entry_ts"], event["side"], event["stop_distance"]
    if path[0][0] != entry:
        raise ValueError("Missing entry bar")
    prices = levels(path[0][1], side, distance, cost)
    if prices is None:
        return None
    stop, target = prices
    result = simulate_next_open(entry, path, side, distance, target_price=target,
                                horizon_candles=HOLD//FIVE, as_of_ts=end, step_ms=FIVE)
    if result.reason not in ("tp", "stop", "hold"):
        raise ValueError("Unresolved path: "+result.reason)
    return dict(event, execution=asdict(result), trail_distance=None,
                stop_price=stop, target_price=target)


def candle_distance(event, bar, opened):
    """Use the already completed 5m confirmation candle. Reject gaps or excessive risk."""
    atr = event["atr"]
    if bar[0]+FIVE != event["decision_ts"] or bar[6]+1 != event["decision_ts"]:
        raise ValueError("Expected the confirmation candle")
    if bar[7] <= 0:
        return None
    raw = opened-bar[3] if event["side"] == "多" else bar[2]-opened
    distance = raw+.25*atr
    return distance if .5*atr <= distance <= 2*atr else None


def score(task):
    job, sources, cost, mode = task
    symbol, end = job[1], job[5]
    data = read_symbol(job)
    grid = {b[0]: b for b in data[3]}
    orders, closes, counts = [], {}, {name: Counter() for name in ROUTES}
    for row, event in evaluate_sources(sources, {symbol: data}, {symbol: grid}, end, {}, decide=candidates):
        bucket = counts[row["route"]]
        if not event:
            bucket[row["evaluation"]] += 1
            continue
        entry = event["entry_ts"]
        if mode == "candle":
            distance = candle_distance(event, grid[event["decision_ts"]-FIVE], grid[entry][1])
            if distance is None:
                bucket["outside_risk_band"] += 1
                continue
            event = dict(event, stop_distance=distance)
        path = [grid[t] for t in range(entry, entry+HOLD, FIVE)]
        order = fixed_exit(event, path, end, cost)
        if order is None:
            bucket["invalid_target"] += 1
            continue
        bucket["evaluated"] += 1
        orders.append(order)
        closes.update({t: grid[t][4] for t in range(entry, order["execution"]["exit_ts_max"], FIVE)})
    return symbol, orders, closes, counts


def prepare(snapshot, root, start, workers, mode="atr"):
    if mode not in ("atr", "candle"):
        raise ValueError("Unknown stop mode")
    end = start+90*DAY
    cache = root/"klines"
    manifest = cache/"manifest-5m.json"
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    config = P.read(P.EXECUTION_PLAN)
    cost = next(c for c in config["scenarios"] if c["name"] == "base")
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, groups, _, _ = select(pool.map(scan, jobs.values()), start)
        tasks = [(jobs[s], sources, cost, mode) for s, sources in sorted(groups.items())]
        events, closes, counts = [], {}, {name: Counter() for name in ROUTES}
        for symbol, orders, prices, reasons in pool.map(score, tasks):
            events.extend(orders)
            closes[symbol] = prices
            for route in ROUTES:
                counts[route].update(reasons[route])
    return dict(start=start, end=end, events=events, closes=closes, coverage=coverage,
                membership_basis="retrospective_online_snapshot", stop_mode=mode, counts=counts, config=config,
                snapshot_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())


def outcomes(ledger):
    """Keep time exits in the denominator and separate them from target fills."""
    groups = {r: [t["R"] for t in ledger if t["reason"] == r] for r in ("tp", "stop", "hold")}
    n = len(ledger)
    counts = {k: len(v) for k, v in groups.items()}
    if sum(counts.values()) != n:
        raise ValueError("Unexpected exit")
    resolved = counts["tp"]+counts["stop"]
    return dict(**counts, tp_pct=100*counts["tp"]/n if n else None,
                resolved_tp_pct=100*counts["tp"]/resolved if resolved else None,
                hold_wins=sum(r > 0 for r in groups["hold"]),
                **{k+"_mean_R": mean(v) if v else None for k, v in groups.items()})


def evaluate(data, funding, output, fetch=False):
    start, end, events = data["start"], data["end"], data["events"]
    _, index, hashes = load_rates(funding, events, start, end, fetch)
    marks = {s: {int(t): (None, None, None, None, c) for t, c in v.items()}
             for s, v in data["closes"].items()}
    windows, ledgers = {}, {}
    routes = (*ROUTES, "combined") if "screen" in data else ROUTES
    for name, left, right in [("full", start, end)]+[
            (f"block_{i+1}", start+i*30*DAY, start+(i+1)*30*DAY) for i in range(3)]:
        table = windows[name] = {}
        for route in routes:
            orders = [e for e in events if (route == "combined" or e["route"] == route)
                      and left <= e["signal_ts"] <= right-FOLLOWUP]
            stats, books = account(orders, marks, left, right, data["config"], index)
            for scenario, trades in books.items():
                stats[scenario].update(outcomes(trades))
            table[route] = stats
            if name == "full":
                ledgers[route] = books
    summary = {k: v for k, v in data.items() if k not in ("events", "closes")}
    summary.update(windows=windows, target_R=REWARD, funding_sha256=hashes, funding_in_pnl=False)
    output.mkdir(parents=True, exist_ok=True)
    detail = dict(orders=events, ledgers=ledgers)
    trades_path = output/"rr_trades.json.gz"
    store(trades_path, json.dumps(detail, ensure_ascii=False, allow_nan=False).encode())
    summary["trades_sha256"] = hashlib.sha256(trades_path.read_bytes()).hexdigest()
    P.dump(output/"rr_summary.json", summary)
    return summary


def main():
    from archive_cache import fetch_monthly
    from snapshot_study import WARMUP, month_keys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Frozen online Alpha roster")
    parser.add_argument("directory", type=Path, help="One directory per 90-day period")
    parser.add_argument("--start", type=utc_day, required=True, help="UTC date, inclusive")
    parser.add_argument("--stop", choices=("atr", "candle"), default="atr")
    parser.add_argument("--prior", type=Path, help="Previous 90-day directory for the candle-stop screen")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download", action="store_true", help="Fetch missing public data")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    if args.prior and args.stop != "candle":
        parser.error("--prior requires --stop candle")
    root, start = args.directory, args.start
    if args.prior and args.prior.resolve() == root.resolve():
        parser.error("Use separate directories for the prior and evaluation periods")
    if args.download:
        cache = root/"klines"
        jobs = jobs_for(unpack(args.snapshot), cache, [], start, start+90*DAY)
        fetch_monthly(cache, jobs, list(month_keys(start-WARMUP, start+90*DAY)), "5m", args.workers)
    data = prepare(args.snapshot, root, start, args.workers, args.stop)
    summary = evaluate(data, root/"funding", root/args.stop, args.download)
    if args.prior:
        from rr_probability import screen
        selected = screen(data, args.prior/args.stop)
        summary = evaluate(selected, root/"funding", root/args.stop/"screened", args.download)
    for route, table in summary["windows"]["full"].items():
        base = table["base"]
        print(route, "fills", base["trades"], "targets", base["tp"], "mean R", base["mean_R"])


if __name__ == "__main__":
    main()
