"""Follow fixed zero-cost 6h ledger entries to 24h without reselecting or resizing."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
from statistics import mean

from fetch_market import FIVE, store, unpack
from replay_entries import P
from rr_probability import checked_replay
from snapshot_study import DAY, jobs_for, read_symbol
from baseline_execution import simulate_next_open
from entry_timing import HOLD
from instrument_identity import historical_identity


def extend(order, trade, grid, end):
    """Apply the same 24h availability rule to every fill, including early exits."""
    entry = order["entry_ts"]
    if entry+DAY > end:
        return None, "incomplete"
    identity = historical_identity(order["symbol"], entry)
    boundary = identity.get("next_announced_boundary")
    if not identity["allowed"] or (boundary and boundary["settlement_ts"] < entry+DAY):
        return None, "identity"
    x = order["execution"]
    opened, distance = x["fill_price"], order["stop_distance"]
    sign = 1 if order["side"] == "多" else -1
    if (x["reason"] != trade["reason"] or trade["entry_fill"] != opened
            or not isclose(sign*(x["exit_price"]-opened)/distance, trade["R"], abs_tol=1e-9)):
        raise ValueError("Expected the matching zero-cost entry")
    reason, value = trade["reason"], trade["R"]
    if reason == "hold":
        # Only the last 18 hours are new. Replaying from entry preserves the original stop.
        path = [grid[t] for t in range(entry, entry+DAY, FIVE)]
        if path[0][1] != opened or path[HOLD//FIVE-1][4] != x["exit_price"]:
            raise ValueError("Price history changed")
        result = simulate_next_open(entry, path, order["side"], distance, target_price=order["target_price"],
                                    horizon_candles=DAY//FIVE, as_of_ts=end, step_ms=FIVE)
        if result.reason not in ("tp", "stop", "hold") or result.exit_ts_min < entry+HOLD:
            raise ValueError("Inconsistent continuation: "+result.reason)
        reason, value = result.reason, sign*(result.exit_price-opened)/distance
    return dict(symbol=order["symbol"], entry_ts=entry, reason_6h=trade["reason"],
                R_6h=trade["R"], reason_24h=reason, R_24h=value), "matched"


def follow_symbol(task):
    job, pairs = task
    grid = {}
    if any(t["reason"] == "hold" for _, t in pairs):
        grid = {bar[0]: bar for bar in read_symbol(job)[3]}
    return [(o["route"], *extend(o, t, grid, job[5])) for o, t in pairs]


def stats(rows):
    held = [row for row in rows if row["reason_6h"] == "hold"]
    summary = dict(matched=len(rows), timeouts=len(held),
                   timeout_outcomes=dict(Counter(row["reason_24h"] for row in held)))
    for horizon in ("6h", "24h"):
        summary[horizon] = dict(reasons=dict(Counter(row["reason_"+horizon] for row in rows)),
                                mean_R=mean(row["R_"+horizon] for row in rows) if rows else None)
    return summary


def follow(snapshot, root, folder, workers):
    meta = P.read(folder/"rr_summary.json")
    manifest = root/"klines"/"manifest-5m.json"
    if (not meta.get("zero_cost") or "screen" in meta
            or meta["snapshot_sha256"] != sha256(snapshot.read_bytes()).hexdigest()
            or meta["manifest_sha256"] != sha256(manifest.read_bytes()).hexdigest()):
        raise ValueError("Expected original unfiltered zero-cost history, roster and archives")
    jobs = jobs_for(unpack(snapshot), root/"klines", P.read(manifest), meta["start"], meta["end"])

    def key(route, row):
        return route, row["symbol"], row["signal_ts"], row["entry_ts"]

    replay = checked_replay(folder, meta)
    orders = {key(o["route"], o): o for o in replay["orders"]}
    ledgers = replay["ledgers"]
    pairs = defaultdict(list)
    for route, books in ledgers.items():
        for trade in books["base"]:
            pairs[trade["symbol"]].append((orders.pop(key(route, trade)), trade))
    results = {route: [] for route in ledgers}
    excluded = {route: Counter() for route in ledgers}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        tasks = [(jobs[s], pairs[s]) for s in sorted(pairs)]
        for part in pool.map(follow_symbol, tasks):
            for route, row, status in part:
                if row:
                    results[route].append(row)
                else:
                    excluded[route][status] += 1
    summary = {r: dict(stats(rows), excluded=excluded[r]) for r, rows in results.items()}
    store(folder/"followup_trades.json.gz", json.dumps(results, allow_nan=False).encode())
    P.dump(folder/"followup_summary.json", dict(fixed_entries=True, funding_in_pnl=False,
           trades_sha256=meta["trades_sha256"], routes=summary))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("directory", type=Path, help="90-day directory containing klines")
    parser.add_argument("results", type=Path, help="Unfiltered zero-cost rr_signals output directory")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Workers must be positive")
    follow(args.snapshot, args.directory, args.results, args.workers)
