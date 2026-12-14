"""Isolate first-touch longs and post-rally shorts on a frozen Alpha panel."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
from statistics import mean, median

from fetch_market import FIVE, H, Q, store, unpack
from replay_entries import FOLLOWUP, P, candidate_frames, confirmations, evaluate_sources
from snapshot_study import DAY, jobs_for, merge_frames, read_symbol, utc_day

WAIT = 6 * FIVE
LONG = "first_touch"
SHORT = "failed_rally"
ROUTES = {"retest": "多", LONG: "多", "reversal": "空", "rally_loss": "空", SHORT: "空"}


def decide(source, bars, asof):
    """The first touch and the first breakdown each get a single opportunity."""
    if source["side"] != "多":
        raise ValueError("Expected an upward breakout")
    start, level = source["signal_ts"], source["level"]
    cutoff = start + WAIT
    result = [r for r in confirmations(source, bars, min(cutoff, asof))
              if r["route"] in ("retest", "reversal") and r["wait_min"] == 30]
    states = {}
    high = low = None
    rally = source["change_24h_pct"] >= 10
    if not rally:
        states["rally_loss"] = states[SHORT] = ("below_threshold", start)
    for t in range(start, min(cutoff, asof-FIVE+1), FIVE):
        bar = bars[t]
        now = t+FIVE
        if bar[0] != t or bar[6]+1 != now:
            raise ValueError("Unexpected 5m candle")
        if bar[7] == 0:
            continue
        close = bar[4]
        if LONG not in states:
            if close <= level:
                states[LONG] = ("invalidated", now)
            elif high is None and bar[3] <= level:
                if bar[7] >= source["impulse_quote_per_5m"]:
                    states[LONG] = ("not_contracted", now)
                else:
                    high = bar[2]
            elif high is not None and close > high:
                states[LONG] = ("confirmed", now)
        if SHORT not in states:
            if low is None and close < level:
                low = bar[3]
                states["rally_loss"] = ("confirmed", now)
            elif low is not None:
                if close >= level:
                    states[SHORT] = ("invalidated", now)
                elif close < low:
                    states[SHORT] = ("confirmed", now)
    for name in (LONG, "rally_loss", SHORT):
        fallback = ("expired", cutoff) if asof >= cutoff else ("watch", start)
        status, at = states.get(name, fallback)
        result.append({**source, "route": name, "wait_min": 30, "source_side": "多",
                       "side": ROUTES[name], "status": status, "status_ts": at,
                       "decision_ts": at if status == "confirmed" else None})
    return result


def scan(job):
    symbol, start, end = job[1], job[4], job[5]
    data = read_symbol(job)
    coverage = {symbol: dict(latest="short_history", eligible_quarters=0, bars_5m=len(data[3]))}
    frames = candidate_frames({symbol: data}, start, end-Q, coverage=coverage, include_structure=False)
    return symbol, coverage[symbol], frames


def score(task):
    job, signals = task
    symbol, end = job[1], job[5]
    data = read_symbol(job)
    grid = {b[0]: b for b in data[3]}
    outcomes, events, marks = [], [], {}
    for row, event in evaluate_sources(signals, {symbol: data}, {symbol: grid}, end, {}, decide=decide):
        outcomes.append({k: row.get(k) for k in ("symbol", "signal_ts", "route", "side", "status",
                                                  "decision_ts", "status_ts", "evaluation")})
        if event:
            confirm = grid[event["decision_ts"]-FIVE]
            event["confirm_taker"] = confirm[10] / confirm[7] if confirm[7] > 0 else None
            events.append(event)
            for t in range(event["entry_ts"], event["execution"]["exit_ts_max"], FIVE):
                marks[t] = grid[t][4]
    return symbol, outcomes, events, marks


def prepare(snapshot, cache, start, end, output, workers):
    if end-start != 90*DAY:
        raise ValueError("Use a 90 day window for the three 30 day blocks")
    manifest = cache/"manifest-5m.json"
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, signals = merge_frames(pool.map(scan, jobs.values()), start)
        # The full two-sided top four and dedup were already applied.
        grouped = defaultdict(list)
        for row in signals:
            if row["side"] == "多":
                grouped[row["symbol"]].append(row)
        tasks = [(jobs[s], rows) for s, rows in sorted(grouped.items())]
        outcomes, events, marks = [], [], {}
        for symbol, decisions, orders, closes in pool.map(score, tasks):
            outcomes.extend(decisions)
            events.extend(orders)
            marks[symbol] = closes
    result = dict(start=start, end=end, coverage=coverage, outcomes=outcomes, events=events, closes=marks,
                  snapshot_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                  manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                  membership_basis="retrospective_online_snapshot")
    output.mkdir(parents=True, exist_ok=True)
    store(output/"candidates.json.gz", json.dumps(result, ensure_ascii=False, allow_nan=False).encode())
    return result


FACTORS = ("taker", "oi", "funding", "btc", "market")


def filter_value(event, name):
    long = event["side"] == "多"
    if name == "market":
        if event["market"] == "unknown":
            return None
        return event["market"] == ("broad_up" if long else "broad_down")
    field, threshold = {"taker": ("confirm_taker", .5), "oi": ("oi_change_1h_pct", 0),
                        "btc": ("btc_4h_pct", 0), "funding": ("funding_rate", 0)}[name]
    value = event[field]
    if value is None:
        return None
    if name == "funding":
        return value <= 0 if long else value >= 0
    return value > threshold if long else value < threshold


def groups(events):
    yield "all", events
    for factor in FACTORS:
        flagged = [(e, filter_value(e, factor)) for e in events]
        yield factor+"_observed", [e for e, flag in flagged if flag is not None]
        yield factor, [e for e, flag in flagged if flag]


def account(events, marks, start, end, config, rate_index):
    from funding_sensitivity import concentration, funding_bounds
    result, ledgers = {}, {}
    for cost in config["scenarios"]:
        totals = P.evaluate(events, marks, start, end, config["portfolio"],
                            cost["fee_pct"], cost["slippage_pct"], step_ms=FIVE)
        if not totals["valid"]:
            raise ValueError(f"Invalid entry simulation: {totals['failures']}")
        ledger = ledgers[cost["name"]] = totals["ledger"]
        stats = result[cost["name"]] = {k: totals[k] for k in (
            "trades", "symbols", "mean_R", "win_rate_pct", "profit_factor", "return_pct",
            "max_5m_close_liquidation_equity_drawdown_pct", "counts")}
        stats.update(concentration(ledger))
        stats["median_entry_min"] = median((t["entry_ts"]-t["signal_ts"])/60_000
                                            for t in ledger) if ledger else None
        for trade in ledger:
            low, high = funding_bounds(trade, rate_index[trade["symbol"]])
            trade.update(after_funding_low=trade["R"]+low, after_funding_high=trade["R"]+high)
        for key in ("after_funding_low", "after_funding_high"):
            stats[key] = mean(t[key] for t in ledger) if ledger else None
    return result, ledgers


def paired_entries(ledgers, baseline, alternative):
    """Describe common fills and signals lost to the new rule or account constraints."""
    def indexed(route):
        return {(t["symbol"], t["signal_ts"]): t for t in ledgers[route]["all"]["base"]}
    first, second = indexed(baseline), indexed(alternative)
    dropped = [first[k]["R"] for k in sorted(first.keys() - second.keys())]
    keys = sorted(first.keys() & second.keys())
    delta = [second[k]["R"]-first[k]["R"] for k in keys]
    delays = [(second[k]["entry_ts"]-first[k]["entry_ts"])/60_000 for k in keys]
    prices = [100*(second[k]["entry_fill"]/first[k]["entry_fill"]-1) for k in keys]
    return dict(pairs=len(keys), baseline_only=len(dropped), alternative_only=len(second)-len(keys),
                baseline_only_mean_R=mean(dropped) if dropped else None,
                identical_fill=sum(d == 0 and p == 0 for d, p in zip(delays, prices)),
                median_extra_min=median(delays) if keys else None,
                median_fill_change_pct=median(prices) if keys else None,
                lower_fill=sum(p < 0 for p in prices),
                improved=sum(d > 1e-10 for d in delta),
                tied=sum(abs(d) <= 1e-10 for d in delta),
                first_mean_R=mean(first[k]["R"] for k in keys) if keys else None,
                second_mean_R=mean(second[k]["R"] for k in keys) if keys else None,
                mean_delta_R=mean(delta) if keys else None)


def evaluate(data, funding, btc, oi, output, workers, fetch=False):
    from entry_context import btc_change, change_oi, load_btc, load_oi, load_rates, settled_rate
    start, end, events = data["start"], data["end"], data["events"]
    targets = [e for e in events if e["route"] in (LONG, SHORT)]
    interest, oi_hashes = load_oi(oi, targets, fetch, workers)
    benchmark, btc_hash = load_btc(btc)
    rates, rate_index, rate_hashes = load_rates(funding, events, start, end, fetch)
    for e in targets:
        s, ts = e["symbol"], e["decision_ts"]
        e.update(oi_change_1h_pct=change_oi(interest.get(s, {}), ts),
                 funding_rate=settled_rate(rates[s], ts),
                 btc_4h_pct=btc_change(benchmark, e["signal_ts"]))
    # The existing account engine needs only the close for interim valuation.
    marks = {s: {int(t): (None, None, None, None, close) for t, close in prices.items()}
             for s, prices in data["closes"].items()}
    config = P.read(P.EXECUTION_PLAN)
    windows = {"full": (start, end)}
    for i in range(3):
        windows[f"block_{i+1}"] = (start+i*30*DAY, start+(i+1)*30*DAY)
    tables, long_pairs, short_pairs = {}, {}, {}
    for name, (left, right) in windows.items():
        tables[name], ledgers = {}, {}
        for route in ROUTES:
            arm = [e for e in events if e["route"] == route and left <= e["signal_ts"] <= right-FOLLOWUP]
            sets = groups(arm) if route in (LONG, SHORT) else [("all", arm)]
            tables[name][route], ledgers[route] = {}, {}
            # Identical groups reuse the same independent simulation, never its cash state.
            cached = {}
            for label, subset in sets:
                key = tuple((e["signal_ts"], e["symbol"]) for e in subset)
                if key not in cached:
                    cached[key] = account(subset, marks, left, right, config, rate_index)
                results, trades = cached[key]
                tables[name][route][label] = dict(eligible=len(subset), **results)
                ledgers[route][label] = trades
        long_pairs[name] = paired_entries(ledgers, "retest", LONG)
        short_pairs[name] = paired_entries(ledgers, "rally_loss", SHORT)
        if name == "full":
            full_ledgers = ledgers
    summary = {k: data[k] for k in ("start", "end", "coverage", "snapshot_sha256",
                                     "manifest_sha256", "membership_basis")}
    summary.update(windows=tables, paired_shorts=short_pairs, paired_longs=long_pairs,
                   costs=config["scenarios"], portfolio=config["portfolio"],
                   funding_in_pnl=False, btc_sha256=btc_hash, oi_sha256=oi_hashes,
                   funding_sha256=rate_hashes, status_by_route={
                       route: dict(Counter(r["status"] for r in data["outcomes"] if r["route"] == route))
                       for route in ROUTES})
    output.mkdir(parents=True, exist_ok=True)
    P.dump(output/"validation.json", summary)
    detail = dict(events=events, full_ledgers=full_ledgers)
    store(output/"trades.json.gz", json.dumps(detail, ensure_ascii=False, allow_nan=False).encode())
    return summary


def main():
    from archive_cache import fetch_monthly
    from snapshot_study import WARMUP, month_keys
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="A single frozen online Alpha roster")
    parser.add_argument("directory", type=Path, help="Dedicated directory for this 90 day interval")
    parser.add_argument("--start", type=utc_day, required=True, help="Inclusive UTC day, YYYY-MM-DD")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download", action="store_true", help="Fetch missing public archives and rates")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    root = args.directory
    start, end = args.start, args.start+90*DAY
    cache, btc = root/"klines", root/"btc"
    if args.download:
        jobs = jobs_for(unpack(args.snapshot), cache, [], start, end)
        fetch_monthly(cache, jobs, list(month_keys(start-WARMUP, end)), "5m", args.workers)
        fetch_monthly(btc, ["BTCUSDT"], list(month_keys(start-4*H, end)), "15m", args.workers)
    panel = prepare(args.snapshot, cache, start, end, root, args.workers)
    summary = evaluate(panel, root/"funding", btc, root/"oi", root, args.workers, args.download)
    for route, groups_by_name in summary["windows"]["full"].items():
        print(route, groups_by_name["all"]["base"]["trades"], "trades")
    print(root/"validation.json")


if __name__ == "__main__":
    main()
