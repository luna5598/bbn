"""Causal early alerts and their price confirmations on a retrospective Alpha panel."""
import argparse
from bisect import bisect_right
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
from statistics import mean, median

from fetch_market import FIVE, H, Q, store, unpack
from replay_entries import (FOLLOWUP, LIQUID, P, candidate_frames, confirmations, evaluate_sources,
                            rank_frames, ranked_episode_selection, regime)
from entry_validation import WAIT, account, paired_entries
from entry_context import load_rates
from snapshot_study import DAY, WARMUP, jobs_for, month_keys, read_symbol, utc_day

LONG, BREAK = "near_high", "break_high"
SHORT, LOSS = "buyer_fade", "rally_loss"
RETEST, AFTER_FADE = "retest", "loss_after_fade"
MINUTE = 60_000


def near_high(five, i, atr):
    """Inspect a single completed candle. Its high and volume never enter the baselines."""
    if i < 72 or not atr or atr <= 0:
        return None
    b = five[i]
    if b[7] <= 0 or b[4] <= max(b[1], five[i-1][4]) or b[10] < .60*b[7]:
        return None
    baseline = median(v[7] for v in five[i-24:i])
    if baseline <= 0 or b[7] < 2*baseline:
        return None
    level = max(v[2] for v in five[i-72:i])
    if b[2] > level or level-b[4] > .5*atr:
        return None
    return dict(level=level, volume_ratio=b[7]/baseline, taker_buy_ratio=b[10]/b[7])


def warnings(symbol, data, start, end):
    listed, quarters, hours, five = data
    times = [q[0] for q in quarters]
    hour_starts = [b[0] for b in hours]
    for i, b in enumerate(five):
        ts = b[0]+FIVE
        if ts < max(start-WARMUP, listed) or ts >= end:
            continue
        if not b[7] or b[4] <= b[1] or b[10] < .60*b[7]:
            continue
        closed = ts//Q*Q
        right = bisect_right(times, closed-Q)
        if right < 100 or bisect_right(hour_starts, closed//H*H-H) < 25:
            continue
        alert = near_high(five, i, P.quarter_atr(quarters, times, closed))
        if not alert or not P.historical_identity(symbol, ts)["allowed"]:
            continue
        quote = sum(q[7] for q in quarters[right-96:right])
        if quote >= LIQUID:
            yield dict(symbol=symbol, stage="impulse", signal_ts=ts, side="多", close=b[4],
                       quote_24h=quote, **alert)


def scan(job):
    symbol, start, end = job[1], job[4], job[5]
    data = read_symbol(job)
    coverage = {symbol: dict(latest="short_history", eligible_quarters=0, bars_5m=len(data[3]))}
    moves, _, changes = candidate_frames({symbol: data}, start, end-Q, coverage=coverage,
                                          include_structure=False)
    return symbol, coverage[symbol], moves, changes, list(warnings(symbol, data, start, end))


def rank_warnings(frames, start):
    episodes = {}
    for ts in sorted(frames):
        ranked = sorted(frames[ts], key=lambda a: (a["volume_ratio"], a["taker_buy_ratio"], a["symbol"]),
                        reverse=True)
        fresh = ranked_episode_selection(ranked, ts, episodes)
        if ts >= start:
            for order, row in enumerate(fresh):
                yield dict(row, order=order, kind="long")


def select(parts, start, *, include_downside=False):
    impulses, alerts, changes = defaultdict(list), defaultdict(list), defaultdict(dict)
    coverage = {}
    for symbol, info, moves, returns, candidates in parts:
        coverage[symbol] = info
        for ts, rows in moves.items():
            impulses[ts].extend(rows)
        for ts, peers in returns.items():
            changes[ts].update(peers)
        for row in candidates:
            alerts[row["signal_ts"]].append(row)
    grouped, radar = defaultdict(list), defaultdict(list)
    for row in rank_frames(impulses, defaultdict(list), changes, start):
        if row["side"] == "多":
            radar[row["symbol"]].append(row["signal_ts"])
            grouped[row["symbol"]].append(dict(row, kind="radar"))
        elif include_downside and row["side"] == "空":
            grouped[row["symbol"]].append(dict(row, kind="downside"))
    for row in rank_warnings(alerts, start):
        grouped[row["symbol"]].append(row)
    return coverage, grouped, changes, radar


def decision(source, route, at):
    return dict(source, route=route, status="confirmed", status_ts=at, decision_ts=at,
                side="多" if route in (LONG, BREAK) else "空", source_side="多")


def decisions(source, bars, asof):
    if source["kind"] == "radar":
        cutoff = min(asof, source["signal_ts"]+WAIT)
        for r in confirmations(source, bars, cutoff):
            if r["route"] == RETEST and r["wait_min"] == 30 and r["status"] == "confirmed":
                yield r
        if source["change_24h_pct"] < 10:
            return
        source = dict(source, kind="short")
    yield from alerts_and_prices(source, bars, asof)


def alerts_and_prices(source, bars, asof):
    start, level = source["signal_ts"], source["level"]
    if start > asof or start % FIVE or source["kind"] not in ("long", "short"):
        raise ValueError("Invalid signal clock or kind")
    long = source["kind"] == "long"
    if long:
        yield decision(source, LONG, start)
    warned = False
    for t in range(start, min(start+WAIT, asof-FIVE+1), FIVE):
        b = bars[t]
        if b[0] != t or b[6]+1 != t+FIVE:
            raise ValueError("Invalid candle clock")
        if b[7] <= 0:
            continue
        now = t+FIVE
        if long:
            if b[4] > level:
                yield decision(source, BREAK, now)
                break
        elif b[4] < level:
            yield decision(source, LOSS, now)
            break
        elif not warned and now < start+WAIT and b[4] > level:
            prev = bars[t-FIVE]
            if (prev[7] > 0 and b[4] < min(b[1], prev[4]) and
                    b[10]/b[7] < min(.5, prev[10]/prev[7])):
                warned = True
                yield decision(source, SHORT, now)


def score(task):
    job, sources = task
    symbol, end = job[1], job[5]
    data = read_symbol(job)
    grid = {b[0]: b for b in data[3]}
    rows, events, marks = [], [], {}
    for row, event in evaluate_sources(sources, {symbol: data}, {symbol: grid}, end, {}, decide=decisions):
        rows.append({key: row[key] for key in ("symbol", "signal_ts", "decision_ts", "route", "evaluation")})
        if event:
            events.append(event)
            for ts in range(event["entry_ts"], event["execution"]["exit_ts_max"], FIVE):
                marks[ts] = grid[ts][4]
    return symbol, rows, events, marks


def market_at(changes, symbol, ts):
    """Most recent closed quarter, not the one still forming at the warning."""
    peers = changes.get(ts//Q*Q, {})
    other = [value for name, value in peers.items() if name != symbol]
    return regime(sum(value > 0 for value in other), len(other))


def prepare(snapshot, cache, start, end, workers):
    manifest = cache/"manifest-5m.json"
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, grouped, changes, radar = select(pool.map(scan, jobs.values()), start)
        tasks = [(jobs[s], rows) for s, rows in sorted(grouped.items())]
        outcomes, events, marks = [], [], {}
        for symbol, rows, orders, closes in pool.map(score, tasks):
            outcomes.extend(rows)
            for event in orders:
                event["market"] = market_at(changes, symbol, event["decision_ts"])
            events.extend(orders)
            marks[symbol] = closes
    return dict(start=start, end=end, coverage=coverage, outcomes=outcomes, events=events,
                closes=marks, radar=radar, membership_basis="retrospective_online_snapshot",
                snapshot_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())


def key(row):
    return row["symbol"], row["signal_ts"]


def diagnostics(rows, early, late, ledger, radar):
    """Unconfirmed alerts stay in the denominator even if no position was opened."""
    warnings = {key(r): r["decision_ts"] for r in rows if r["route"] == early}
    confirmed = {key(r): r["decision_ts"] for r in rows if r["route"] == late}
    shared = sorted(warnings.keys() & confirmed.keys())
    leads = [(confirmed[k]-warnings[k])/MINUTE for k in shared]
    if any(lead <= 0 for lead in leads):
        raise ValueError("Alert must precede confirmation")
    missing = [t["R"] for t in ledger if key(t) not in confirmed]
    result = dict(alerts=len(warnings), confirmations=len(confirmed), matched=len(shared),
                  unconfirmed=len(warnings)-len(shared), median_lead_min=median(leads) if leads else None,
                  unconfirmed_trades=len(missing), unconfirmed_mean_R=mean(missing) if missing else None)
    if early == LONG:
        leads = []
        for (symbol, _), ts in warnings.items():
            times = radar.get(symbol, [])
            i = bisect_right(times, ts)
            if i < len(times) and times[i] <= ts+WAIT:
                leads.append((times[i]-ts)/MINUTE)
        result.update(radar_matches=len(leads), radar_lead_min=median(leads) if leads else None)
    return result


def groups(events, decisions_in_window):
    for route in (LONG, BREAK, SHORT, LOSS, RETEST):
        yield route, [e for e in events if e["route"] == route]
    # Use prior warnings even if the early account could not fill them.
    fades = {key(r): r["decision_ts"] for r in decisions_in_window if r["route"] == SHORT}
    yield AFTER_FADE, [e for e in events if e["route"] == LOSS and key(e) in fades
                       and fades[key(e)] < e["decision_ts"]]
    combined = [e for e in events if e["route"] in (LONG, SHORT)]
    yield "combined", combined
    yield "switch", [e for e in combined if e["market"] == ("broad_up" if e["side"] == "多" else "broad_down")]


def evaluate(data, funding, output, fetch=False):
    start, end, events = data["start"], data["end"], data["events"]
    _, rate_index, hashes = load_rates(funding, events, start, end, fetch)
    config = P.read(P.EXECUTION_PLAN)
    marks = {s: {int(t): (None, None, None, None, price) for t, price in prices.items()}
             for s, prices in data["closes"].items()}
    summary = {k: data[k] for k in ("start", "end", "coverage", "snapshot_sha256",
                                    "manifest_sha256", "membership_basis")}
    windows = {"full": (start, end)}
    for i in range(3):
        windows[f"block_{i+1}"] = start+i*30*DAY, start+(i+1)*30*DAY
    tables = {}
    for window, (left, right) in windows.items():
        rows = [r for r in data["outcomes"] if left <= r["signal_ts"] <= right-FOLLOWUP]
        orders = [e for e in events if left <= e["signal_ts"] <= right-FOLLOWUP]
        accounts, ledgers, pairs, signals = {}, {}, {}, {}
        for route, subset in groups(orders, rows):
            result, books = account(subset, marks, left, right, config, rate_index)
            accounts[route] = dict(eligible=len(subset), **result)
            ledgers[route] = {"all": books}
        for side, early, late in (("long", LONG, BREAK), ("short", SHORT, LOSS)):
            pairs[side] = paired_entries(ledgers, late, early)
            signals[side] = diagnostics(rows, early, late, ledgers[early]["all"]["base"], data["radar"])
        tables[window] = dict(start=left, end=right, accounts=accounts, pairs=pairs, signals=signals)
        if window == "full":
            full_ledgers = {k: v["all"] for k, v in ledgers.items()}
    summary.update(windows=tables, portfolio=config["portfolio"], costs=config["scenarios"],
                   funding_sha256=hashes, funding_in_pnl=False)
    output.mkdir(parents=True, exist_ok=True)
    detail = dict(events=events, outcomes=data["outcomes"], radar=data["radar"], ledgers=full_ledgers)
    store(output/"early_trades.json.gz", json.dumps(detail, ensure_ascii=False, allow_nan=False).encode())
    P.dump(output/"early_summary.json", summary)
    return summary


def main():
    from archive_cache import fetch_monthly
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("directory", type=Path, help="Dedicated input/output directory per 90-day window")
    parser.add_argument("--start", type=utc_day, required=True, help="Inclusive UTC day")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download", action="store_true", help="Download missing public archives and rates")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    start, end = args.start, args.start+90*DAY
    root = args.directory
    cache = root/"klines"
    if args.download:
        jobs = jobs_for(unpack(args.snapshot), cache, [], start, end)
        fetch_monthly(cache, jobs, list(month_keys(start-WARMUP, end)), "5m", args.workers)
    data = prepare(args.snapshot, cache, start, end, args.workers)
    result = evaluate(data, root/"funding", root, args.download)
    for name, stats in result["windows"]["full"]["accounts"].items():
        print(name, stats["base"]["trades"], "trades")
    print(root/"early_summary.json")


if __name__ == "__main__":
    main()
