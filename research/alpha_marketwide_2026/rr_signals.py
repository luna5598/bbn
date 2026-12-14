"""Replay Alpha signals at 2.5R with modeled costs or pure price distances. Research only."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
import hashlib
import json
from math import isclose, isfinite
from pathlib import Path
from statistics import mean

from fetch_market import FIVE, store, unpack
from early_signals import BREAK, LONG, LOSS, RETEST, SHORT, WAIT, decisions, scan, select
from entry_context import load_rates
from entry_validation import account
from replay_entries import FOLLOWUP, P, prepare_sources
from snapshot_study import DAY, jobs_for, read_symbol, utc_day
from baseline_execution import simulate_next_open
from entry_timing import HOLD
from instrument_identity import historical_identity
from trade_costs import price_costs

REJECT = "failed_reclaim"
ROUTES = (LONG, BREAK, RETEST, SHORT, LOSS, REJECT)
DOWNSIDE = ("seller_fade", "low_reclaim")
REWARD = 2.5


def downside_longs(source, bars, asof):
    """After a ranked downside impulse, compare easing selling with a confirmed reclaim."""
    start, level = source["signal_ts"], source["level"]
    if source["side"] != "空" or start % FIVE or start > asof:
        raise ValueError("Expected a closed downside impulse")
    warned = False
    for t in range(start, min(start+WAIT, asof)-FIVE+1, FIVE):
        b = bars[t]
        if b[0] != t or b[6]+1 != t+FIVE:
            raise ValueError("Invalid downside clock")
        if b[7] <= 0:
            continue
        now = t+FIVE
        row = dict(source, side="多", source_side="空", status="confirmed",
                   decision_ts=now, status_ts=now)
        if b[4] > level:
            # Only the first close back above support can qualify, even if it fails.
            if b[4] > b[1] and b[10] > .5*b[7]:
                yield dict(row, route="low_reclaim")
            break
        if (not warned and source["change_24h_pct"] <= -10 and now < start+WAIT
                and b[4] < level and b[4] > b[1]):
            prev = bars[t-FIVE]
            if (prev[7] > 0 and b[4] > prev[4] and
                    b[10]/b[7] > max(.5, prev[10]/prev[7])):
                warned = True
                yield dict(row, route="seller_fade")


def execution_plan(zero_cost):
    config = P.read(P.EXECUTION_PLAN)
    if zero_cost:
        config = dict(config, scenarios=[dict(name="base", fee_pct=0., slippage_pct=0.)])
    return config


def result_dir(root, mode, zero_cost, downside):
    if zero_cost:
        root = root/"zero_cost"
    if downside:
        root = root/"downside_longs"
    return root/mode


def candidates(source, bars, asof):
    """After the first loss of support, allow one rejection before the original deadline."""
    if source["kind"] == "downside":
        yield from downside_longs(source, bars, asof)
        return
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
    if side not in ("多", "空") or not all(isfinite(v) and v > 0 for v in (opened, distance)):
        raise ValueError("Invalid risk geometry")
    sign = 1 if side == "多" else -1
    stop = opened-sign*distance
    if stop <= 0:
        return None

    if cost["fee_pct"] == cost["slippage_pct"] == 0:
        target = opened+sign*REWARD*distance
        return (stop, target) if target > 0 else None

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


def entry_candidate(row, grid, end, delay):
    """Check the fill before choosing a stop. Do not impose a 2 ATR stop on other modes."""
    if delay not in (0, 5):
        raise ValueError("Invalid entry delay")
    entry = row["decision_ts"]+delay*60_000
    if not row["atr"] or row["atr"] <= 0:
        return None, "missing_atr"
    if entry+HOLD > end:
        return None, "immature"
    identity = historical_identity(row["symbol"], entry)
    boundary = identity.get("next_announced_boundary")
    if not identity["allowed"] or (boundary and boundary["settlement_ts"] < entry+HOLD):
        return None, "identity_blocked"
    if grid[entry][7] <= 0:
        return None, "no_entry_volume"
    return dict(row, entry_ts=entry, evaluation="evaluated"), "evaluated"


def score(task):
    job, sources, cost, mode, routes = task
    symbol, end = job[1], job[5]
    data = read_symbol(job)
    grid = {b[0]: b for b in data[3]}
    orders, closes, counts = [], {}, {name: Counter() for name in routes}
    for row, ready in prepare_sources(sources, {symbol: data}, {symbol: grid}, end, {}, decide=candidates):
        bucket = counts[row["route"]]
        if not ready:
            bucket[row["evaluation"]] += 1
            continue
        event, status = entry_candidate(row, grid, end, 5)
        if event is None:
            bucket[status] += 1
            continue
        entry = event["entry_ts"]
        distance = 2*row["atr"]
        if mode == "candle":
            distance = candle_distance(event, grid[event["decision_ts"]-FIVE], grid[entry][1])
            if distance is None:
                bucket["outside_risk_band"] += 1
                continue
        event["stop_distance"] = distance
        path = [grid[t] for t in range(entry, entry+HOLD, FIVE)]
        order = fixed_exit(event, path, end, cost)
        if order is None:
            bucket["invalid_target"] += 1
            continue
        bucket["evaluated"] += 1
        orders.append(order)
        closes.update({t: grid[t][4] for t in range(entry, order["execution"]["exit_ts_max"], FIVE)})
    return symbol, orders, closes, counts


def prepare(snapshot, root, start, workers, mode="atr", *, zero_cost=False, downside=False):
    if mode not in ("atr", "candle"):
        raise ValueError("Unknown stop mode")
    end = start+90*DAY
    cache = root/"klines"
    manifest = cache/"manifest-5m.json"
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    config = execution_plan(zero_cost)
    routes = ROUTES+DOWNSIDE if downside else ROUTES
    cost = next(c for c in config["scenarios"] if c["name"] == "base")
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, groups, _, _ = select(pool.map(scan, jobs.values()), start, include_downside=downside)
        tasks = [(jobs[s], sources, cost, mode, routes) for s, sources in sorted(groups.items())]
        events, closes, counts = [], {}, {name: Counter() for name in routes}
        for symbol, orders, prices, reasons in pool.map(score, tasks):
            events.extend(orders)
            closes[symbol] = prices
            for route in routes:
                counts[route].update(reasons[route])
    return dict(start=start, end=end, events=events, closes=closes, coverage=coverage,
                membership_basis="retrospective_online_snapshot", stop_mode=mode, counts=counts, config=config,
                zero_cost=zero_cost, downside_longs=downside,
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
    routes = tuple(data["counts"])
    if "screen" in data:
        routes += ("combined",)
        if data.get("downside_longs"):
            routes += ("original_six",)
    for name, left, right in [("full", start, end)]+[
            (f"block_{i+1}", start+i*30*DAY, start+(i+1)*30*DAY) for i in range(3)]:
        table = windows[name] = {}
        eligible = [e for e in events if left <= e["signal_ts"] <= right-FOLLOWUP]
        for route in routes:
            if route == "combined":
                orders = eligible
            elif route == "original_six":
                orders = [e for e in eligible if e["route"] in ROUTES]
            else:
                orders = [e for e in eligible if e["route"] == route]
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
    parser.add_argument("--frozen-from", type=Path, help="Reprice selections from a cost-aware screened directory")
    parser.add_argument("--zero-cost", action="store_true", help="No fees or slippage in targets, screen or ledger")
    parser.add_argument("--downside-longs", action="store_true", help="Also test seller fade and low reclaim")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download", action="store_true", help="Fetch missing public data")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    if args.prior and args.stop != "candle":
        parser.error("--prior requires --stop candle")
    if args.frozen_from and not (args.zero_cost and args.stop == "candle"):
        parser.error("--frozen-from requires --zero-cost --stop candle")
    root, start = args.directory, args.start
    if args.prior and args.prior.resolve() == root.resolve():
        parser.error("Use separate directories for the prior and evaluation periods")
    if args.download:
        cache = root/"klines"
        jobs = jobs_for(unpack(args.snapshot), cache, [], start, start+90*DAY)
        fetch_monthly(cache, jobs, list(month_keys(start-WARMUP, start+90*DAY)), "5m", args.workers)
    data = prepare(args.snapshot, root, start, args.workers, args.stop,
                   zero_cost=args.zero_cost, downside=args.downside_longs)
    output = result_dir(root, args.stop, args.zero_cost, args.downside_longs)
    summary = evaluate(data, root/"funding", output, args.download)
    if args.frozen_from:
        from rr_probability import frozen_selection
        matched = frozen_selection(data, args.frozen_from)
        summary = evaluate(matched, root/"funding", output/"frozen", args.download)
    if args.prior:
        from rr_probability import screen
        prior = result_dir(args.prior, args.stop, args.zero_cost, args.downside_longs)
        selected = screen(data, prior)
        summary = evaluate(selected, root/"funding", output/"screened", args.download)
    for route, table in summary["windows"]["full"].items():
        base = table["base"]
        print(route, "fills", base["trades"], "targets", base["tp"], "mean R", base["mean_R"])


if __name__ == "__main__":
    main()
