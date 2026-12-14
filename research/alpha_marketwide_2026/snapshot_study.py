"""Retrospective Alpha entry study using one current roster and closed monthly archives."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

from fetch_market import FIVE, H, Q, HOUR_HISTORY, store, unpack
from replay_entries import (FOLLOWUP, P, candidate_frames, compare, evaluate_sources,
                            load_month, rank_frames)
from archive_cache import fetch_monthly

DAY = 24 * H
WARMUP = HOUR_HISTORY * H


def month_keys(left, end):
    """UTC archive months intersecting [left, end)."""
    cursor = datetime.fromtimestamp(left / 1000, timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)
    while int(cursor.timestamp() * 1000) < end:
        yield cursor.strftime("%Y-%m")
        cursor = (cursor.replace(year=cursor.year + 1, month=1) if cursor.month == 12
                  else cursor.replace(month=cursor.month + 1))


def listing(inst, available):
    onboard = int(inst["perp_onboard_ts"])
    active = [t for t in inst["tokens"] if t["offline"] is False and t["fullyDelisted"] is False
              and 0 < int(t["listingTime"]) <= available]
    if not 0 < onboard <= available or len({t["alphaId"] for t in active}) != 1:
        raise ValueError("Expected a listed contract with one online Alpha identity")
    return onboard, max(onboard, min(int(t["listingTime"]) for t in active))


def aggregate(five, step):
    """Use traded prices only. Skip partial calendar buckets at listing."""
    size = step // FIVE
    offset = (-five[0][0] % step) // FIVE
    result = []
    for i in range(offset, len(five) - size + 1, size):
        block = five[i:i + size]
        traded = [b for b in block if b[7] > 0] or block
        result.append([block[0][0], traded[0][1], max(b[2] for b in traded), min(b[3] for b in traded),
                       traded[-1][4], 0, block[-1][6], sum(b[7] for b in block), 0, 0,
                       sum(b[10] for b in block)])
    return result


def read_symbol(job):
    cache, symbol, onboard, listed, start, end, records = job
    left = max(start - WARMUP, onboard // FIVE * FIVE)
    five = []
    for month in month_keys(left, end):
        record = records.get(month)
        expected = f"{symbol}-5m-{month}.zip"
        if (not record or record["status"] != "ok" or record["symbol"] != symbol
                or record["month"] != month or record["interval"] != "5m" or record["file"] != expected):
            raise ValueError("Missing or inconsistent archive: " + expected)
        five.extend(b for b in load_month(cache, record) if left <= b[0] < end)
    # The first trade can be one bucket after the advertised launch. Do not
    # fabricate the opening bar or allow the same exception on warmup edges.
    if five and left == onboard // FIVE * FIVE and five[0][0] == left + FIVE:
        left = five[0][0]
    if not five or len(five) * FIVE != end-left or any(b[0] != left+i*FIVE for i, b in enumerate(five)):
        raise ValueError(f"Incomplete or overlapping 5m history for {symbol}")
    return listed, aggregate(five, Q), aggregate(five, H), five


def scan_symbol(job):
    _, symbol, _, _, start, end, _ = job
    data = read_symbol(job)
    coverage = {symbol: dict(latest="short_history", eligible_quarters=0, bars_5m=len(data[3]),
                             onboard_ms=job[2], listed_ms=job[3], first_bar_ms=data[3][0][0])}
    # Do not evaluate the first signal of the next period at the exclusive end.
    frames = candidate_frames({symbol: data}, start, end-Q, coverage=coverage)
    return symbol, coverage[symbol], frames


def jobs_for(snapshot, cache, records, start, end):
    if not start % DAY == end % DAY == 0 or end-start <= FOLLOWUP:
        raise ValueError("Expected complete UTC days")
    if snapshot["scope"] != "online" or not snapshot["matches"] or end > snapshot["available_ms"]:
        raise ValueError("Need an online Alpha snapshot at or after the evaluation end")
    months = defaultdict(dict)
    for r in records:
        if r["month"] in months[r["symbol"]]:
            raise ValueError("Duplicate archive record")
        months[r["symbol"]][r["month"]] = r
    jobs = {}
    for s, inst in sorted(snapshot["matches"].items()):
        onboard, listed = listing(inst, snapshot["available_ms"])
        if listed < end:
            jobs[s] = (cache, s, onboard, listed, start, end, months[s])
    if not jobs:
        raise ValueError("No contracts listed during the evaluation")
    return jobs


def merge_frames(parts, start):
    impulses, structures, returns = defaultdict(list), defaultdict(list), defaultdict(dict)
    coverage = {}
    for symbol, info, (moves, points, changes) in parts:
        coverage[symbol] = info
        for ts, group in moves.items():
            impulses[ts].extend(group)
        for ts, group in points.items():
            structures[ts].extend(group)
        for ts, group in changes.items():
            returns[ts].update(group)
    return coverage, list(rank_frames(impulses, structures, returns, start))


def score_symbol(args):
    """Reload one symbol after ranking. Retain valuation bars only for simulated paths."""
    job, signals = args
    symbol, end = job[1], job[5]
    data = read_symbol(job)
    bars = {b[0]: b for b in data[3]}
    marks, rows, events = {}, [], []
    for row, event in evaluate_sources(signals, {symbol: data}, {symbol: bars}, end, {}):
        rows.append(row)
        if event:
            events.append(event)
            for t in range(event["entry_ts"], event["execution"]["exit_ts_max"], FIVE):
                marks[t] = bars[t]
    return symbol, marks, rows, events


def evaluate_panel(jobs, signals, executor):
    grouped = defaultdict(list)
    for row in signals:
        grouped[row["symbol"]].append(row)
    tasks = [(jobs[s], group) for s, group in sorted(grouped.items())]
    grids, decisions, events = {}, [], []
    for symbol, marks, rows, trades in executor.map(score_symbol, tasks):
        grids[symbol] = marks
        decisions.extend(rows)
        events.extend(trades)
    decisions.sort(key=lambda r: (r["signal_ts"], r["order"], r["symbol"]))
    return grids, decisions, events


def evaluate_windows(start, end, days, events, grids):
    from compare_scopes import paired_continuation
    config = P.read(P.EXECUTION_PLAN)
    windows = {"full": (start, end)}
    if days:
        span = days * DAY
        if days < 1 or (end-start) % span:
            raise ValueError("Window length must divide the complete study")
        if span < end-start:
            for i, left in enumerate(range(start, end, span), 1):
                windows[f"block_{i}"] = (left, left+span)
    results, ledgers = {}, {}
    for name, (left, right) in windows.items():
        cohort = [e for e in events if left <= e["signal_ts"] <= right-FOLLOWUP]
        arms, ledger = compare(cohort, grids, left, right, config, None)
        pairs = {side: paired_continuation(ledger, side) for side in ("多", "空")}
        results[name] = dict(start_ms=left, end_ms=right, arms=arms, paired_continuation=pairs)
        ledgers[name] = ledger
    return results, ledgers


def study(snapshot_path, cache, output, start, end, block_days=30, workers=4):
    snapshot = unpack(snapshot_path)
    manifest = cache / "manifest-5m.json"
    jobs = jobs_for(snapshot, cache, P.read(manifest), start, end)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        parts = pool.map(scan_symbol, jobs.values())
        coverage, signals = merge_frames(parts, start)
        grids, rows, events = evaluate_panel(jobs, signals, pool)
    windows, ledgers = evaluate_windows(start, end, block_days, events, grids)
    config = P.read(P.EXECUTION_PLAN)
    summary = dict(membership_basis="retrospective_online_snapshot",
                   roster_observed_ms=snapshot["available_ms"], roster=len(snapshot["matches"]),
                   online_at_snapshot_only=True, listed_before_end=len(jobs),
                   contracts_eligible=sum(v["eligible_quarters"] > 0 for v in coverage.values()),
                   coverage=coverage, start_ms=start, end_ms=end, followup_ms=FOLLOWUP,
                   snapshot_sha256=hashlib.sha256(snapshot_path.read_bytes()).hexdigest(),
                   manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                   funding_in_pnl=False, portfolio=config["portfolio"], costs=config["scenarios"],
                   source_signals=dict(Counter("chanlun" if "point" in r else r["side"] for r in signals)),
                   windows=windows)
    output.mkdir(parents=True, exist_ok=True)
    detail = {"observations": rows, "ledgers": ledgers}
    store(output / "entries.json.gz", json.dumps(detail, ensure_ascii=False, allow_nan=False).encode())
    P.dump(output / "entry_summary.json", summary)
    return summary


def utc_day(day):
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="One alpha_roster.py online snapshot (.json.gz).")
    parser.add_argument("cache", type=Path, help="Dedicated monthly 5m archive directory.")
    parser.add_argument("output", type=Path)
    parser.add_argument("--start", required=True, type=utc_day, help="First UTC day, inclusive (YYYY-MM-DD).")
    parser.add_argument("--end", required=True, type=utc_day, help="First excluded UTC day (YYYY-MM-DD).")
    parser.add_argument("--block-days", type=int, default=30, help="Independent equal windows. 0 disables.")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download", action="store_true", help="Fetch missing monthly archives before replay.")
    args = parser.parse_args()
    if args.workers < 1 or args.start >= args.end or args.block_days < 0 or (
            args.block_days and (args.end-args.start) % (args.block_days*DAY)):
        parser.error("Require positive workers, increasing days and equal-length blocks")
    if args.download:
        jobs = jobs_for(unpack(args.snapshot), args.cache, [], args.start, args.end)
        fetch_monthly(args.cache, jobs, list(month_keys(args.start-WARMUP, args.end)), "5m", args.workers)
    report = study(args.snapshot, args.cache, args.output, args.start, args.end, args.block_days, args.workers)
    print("Roster", report["roster"], "ever eligible", report["contracts_eligible"], args.output)


if __name__ == "__main__":
    main()
