"""Minute-resolution timing and profit protection on causal Alpha alerts. Research only."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean, median

from fetch_market import FIVE, Q, store, unpack
from early_signals import SHORT, WAIT, market_at, scan, select
from replay_entries import FOLLOWUP, LIQUID, P
from rr_signals import candle_distance
from rr_timing import FADE, RECLAIM, LOSS, RETEST, signals
from snapshot_study import DAY, jobs_for, month_keys, read_symbol, utc_day
from archive_cache import load_month
from entry_timing import HOLD, MINUTE
from instrument_identity import historical_identity

ROUTES = ("fade_loss", "fade_reclaim", "weak_retest")
CLOCKS = ("warning", "minute", "close", "wait")
# Confirmation and entry boundaries are always distinct.
DELAYS = dict(warning=1, minute=1, close=1, wait=5)
# Exploratory combination chosen after comparing the individual clocks.
MIXED = dict(fade_loss="minute", fade_reclaim="close", weak_retest="close")


def touch(source, grid, *, asof=None):
    """First low-volume support test that closes above the breakout. No later rally required."""
    ts, level = source["signal_ts"], source["level"]
    end = ts+WAIT if asof is None else min(ts+WAIT, asof//FIVE*FIVE)
    for t in range(ts, end, FIVE):
        b = grid[t]
        if b[4] <= level:
            break
        if b[3] <= level and 0 < b[7] < source["impulse_quote_per_5m"]:
            return t+FIVE, b[2]
    return None


def watches(source, grid, *, asof=None):
    ts = source["signal_ts"]
    end = ts+WAIT if asof is None else min(ts+WAIT, asof)
    rows = {r["route"]: r for r in signals(source, grid, end)}
    if source["kind"] == "radar":
        hit = touch(source, grid, asof=end)
        if hit:
            yield "weak_retest", hit[0], hit[1], rows.get(RETEST)
        if SHORT in rows:
            yield "fade_loss", rows[SHORT]["decision_ts"], source["level"], rows.get(LOSS)
    elif FADE in rows:
        yield "fade_reclaim", rows[FADE]["decision_ts"], source["level"], rows.get(RECLAIM)


def collect_symbol(task):
    job, sources = task
    _, quarters, _, five = read_symbol(job)
    grid = {b[0]: b for b in five}
    times = [q[0] for q in quarters]
    result = []
    for source in sources:
        ts = source["signal_ts"]
        if ts+FOLLOWUP > job[5]:
            continue
        for route, at, line, confirmation in watches(source, grid):
            states = {}
            for closed in range(at//Q*Q, ts+WAIT+1, Q):
                right = bisect_right(times, closed-Q)
                atr = P.quarter_atr(quarters, times, closed)
                if atr and atr > 0 and right >= 96 and sum(q[7] for q in quarters[right-96:right]) >= LIQUID:
                    states[str(closed)] = atr
            result.append(dict(symbol=job[1], signal_ts=ts, warning_ts=at, line=line,
                               level=source["level"], side="空" if route == "fade_loss" else "多",
                               route=route, order=source["order"], states=states,
                               confirm_ts=confirmation["decision_ts"] if confirmation else None))
    return job[1], result


def collect(snapshot, cache, start, workers, *, days=90):
    manifest = cache/"manifest-5m.json"
    end = start+days*DAY
    jobs = jobs_for(unpack(snapshot), cache, P.read(manifest), start, end)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        coverage, groups, changes, _ = select(pool.map(scan, jobs.values()), start, include_downside=True)
        tasks = [(jobs[s], [row for row in rows if row["kind"] != "long"]) for s, rows in sorted(groups.items())]
        watches_by_symbol = {}
        for symbol, rows in pool.map(collect_symbol, tasks):
            active = []
            for row in rows:
                # Evaluate the weak-market condition at each possible decision, not afterwards.
                if row["route"] == "weak_retest":
                    row["states"] = {t: v for t, v in row["states"].items()
                                     if market_at(changes, symbol, int(t)) == "broad_down"}
                if row["states"]:
                    active.append(row)
            if active:
                watches_by_symbol[symbol] = active
    return dict(start=start, end=end, watches=watches_by_symbol, coverage=coverage,
                snapshot_sha256=sha256(snapshot.read_bytes()).hexdigest(),
                manifest_sha256=sha256(manifest.read_bytes()).hexdigest())


def months_for(rows):
    return sorted({month for r in rows for month in month_keys(
        r["warning_ts"]-FIVE, r["signal_ts"]+WAIT+FIVE+HOLD)})


def minute_grid(cache, records, symbol, rows):
    needed = {ts for row in rows for ts in range(row["warning_ts"]-FIVE,
              row["signal_ts"]+WAIT+FIVE+HOLD, MINUTE)}
    grid = {}
    for month in months_for(rows):
        name = f"{symbol}-1m-{month}.zip"
        record = records[month]
        if (record["file"] != name or record["interval"] != "1m" or record["month"] != month
                or record["symbol"] != symbol or record["status"] != "ok"):
            raise ValueError("Missing or inconsistent 1m archive: "+name)
        grid.update((b[0], b) for b in load_month(cache, record, needed=needed))
    if grid.keys() != needed:
        raise ValueError(f"Incomplete minute path for {symbol} at {min(needed-grid.keys())}")
    return grid


def confirmation(row, grid, *, asof=None):
    """First one-minute close back through the frozen level after the warning."""
    end = row["signal_ts"]+WAIT
    if asof is not None:
        end = min(end, asof//MINUTE*MINUTE)
    for t in range(row["warning_ts"], end, MINUTE):
        b = grid[t]
        if b[7] <= 0:
            continue
        if row["route"] == "weak_retest" and b[4] <= row["level"]:
            break
        if row["side"] == "空":
            crossed = b[4] < row["line"]
        else:
            crossed = b[4] > row["line"]
        if crossed:
            if row["route"] == "fade_reclaim" and (b[4] <= b[1] or b[10] <= .5*b[7]):
                break
            return t+MINUTE
    return None


def risk_at(row, grid, decision, entry, *, opening=None):
    """Use only the five minutes ending at the decision for the structural stop."""
    atr = row["states"].get(str(decision//Q*Q))
    if not atr:
        return None, "ineligible"
    identity = historical_identity(row["symbol"], entry)
    boundary = identity.get("next_announced_boundary")
    if not identity["allowed"] or (boundary and boundary["settlement_ts"] < entry+HOLD):
        return None, "identity_blocked"
    if opening is None:
        if grid[entry][7] <= 0:
            return None, "no_fill"
        opening = grid[entry][1]
    last = [grid[t] for t in range(decision-FIVE, decision, MINUTE) if grid[t][7] > 0]
    if not last:
        return None, "no_confirmation"
    bar = [decision-FIVE, last[0][1], max(b[2] for b in last), min(b[3] for b in last),
           last[-1][4], 0, decision-1, sum(b[7] for b in last)]
    event = dict(side=row["side"], decision_ts=decision, atr=atr)
    risk = candle_distance(event, bar, opening)
    if not risk:
        return None, "risk_band"
    if row["side"] == "多" and opening <= risk:
        return None, "invalid_stop"
    return risk, "eligible"


# target R, first close to trigger protection, advance stop in half-R steps
POLICIES = {f"fixed_{i/2:g}": (i/2, None, False) for i in range(2, 7)}
POLICIES.update(be_half=(2., .5, False), be_one=(2., 1., False),
                trail_half=(None, .5, True), trail_one=(None, 1., True))


def normalized(path, side, opened, risk):
    """Favorable moves are positive for both directions. Preserve empty minutes."""
    if side not in ("多", "空") or risk <= 0 or opened <= 0:
        raise ValueError("Invalid price or risk")
    sign = 1 if side == "多" else -1
    bars = []
    for b in path:
        if b[7] <= 0:
            bars.append(None)
            continue
        o, h, l, c = (round(sign*(p-opened)/risk, 10) for p in b[1:5])
        bars.append((o, max(h, l), min(h, l), c))
    return bars


def first_moves(bars):
    """Minute of each observable move. Track symmetric and original-stop races separately."""
    race = touch_half = close_half = close_one = positive = None
    ambiguous = False
    for i, bar in enumerate(bars, 1):
        if bar is None:
            continue
        op, best, worst, close = bar
        if race is None:
            if op >= .5:
                race = i
            elif worst <= -.5:
                race = -i
                ambiguous = op > -.5 and best >= .5
            elif best >= .5:
                race = i
        if op >= .5 and touch_half is None:
            touch_half = i
        if worst <= -1:
            break
        if touch_half is None and best >= .5:
            touch_half = i
        if close > 0 and positive is None:
            positive = i
        if close >= .5 and close_half is None:
            close_half = i
        if close >= 1 and close_one is None:
            close_one = i
        if close_one is not None:
            break
    return dict(race=race, ambiguous=ambiguous, half_touch=touch_half, half_close=close_half,
                first_green=positive, one_close=close_one)


def next_stop_R(stop, close, arm, trail):
    """Signed R from entry. On the next minute, protect cost or lock half-R increments."""
    if arm is None or close < arm:
        return stop
    level = int(close*2)/2-arm if trail else 0.
    return max(stop, level)


def exit_path(bars, target, arm, trail, *, final=True):
    """Use the existing stop throughout each minute. Ratchet only after the close."""
    stop, armed, last = -1., None, None
    for i, bar in enumerate(bars, 1):
        if bar is None:
            continue
        op, best, worst, close = bar
        last = close
        if op <= stop:
            reason, value = "gap_stop", op
        elif target is not None and op >= target:
            reason, value = "target", op
        elif worst <= stop:
            reason, value = ("initial" if stop < 0 else "cost" if stop == 0 else "lock"), stop
        elif target is not None and best >= target:
            reason, value = "target", target
        else:
            if i < len(bars) or not final:
                stop = next_stop_R(stop, close, arm, trail)
                if stop >= 0 and armed is None:
                    armed = i
            continue
        return dict(R=value, minute=i, reason=reason, armed=armed, stop=stop)
    if last is None:
        raise ValueError("Untraded holding period")
    return dict(R=last, minute=len(bars), reason="hold" if final else "open", armed=armed, stop=stop)


def simulate(row, grid, clock, decision):
    if decision is None:
        return None, "no_confirmation"
    entry = decision+DELAYS[clock]*MINUTE
    risk, status = risk_at(row, grid, decision, entry)
    if risk is None:
        return None, status
    path = [grid[t] for t in range(entry, entry+HOLD, MINUTE)]
    opened = path[0][1]
    bars = normalized(path, row["side"], opened, risk)
    outcomes = {}
    for name, (target, arm, trail) in POLICIES.items():
        if target is not None and row["side"] == "空" and opened <= target*risk:
            continue
        outcomes[name] = exit_path(bars, target, arm, trail)
    fields = {k: row[k] for k in ("symbol", "route", "side", "order", "signal_ts", "warning_ts")}
    return dict(fields, clock=clock, decision_ts=decision, entry_ts=entry, opened=opened, risk=risk,
                moves=first_moves(bars), outcomes=outcomes), status


def replay_rows(rows, grid):
    records, counts = [], Counter()
    for row in rows:
        times = (row["warning_ts"], confirmation(row, grid), row["confirm_ts"], row["confirm_ts"])
        for clock, at in zip(CLOCKS, times):
            fill, status = simulate(row, grid, clock, at)
            counts[(row["route"], clock, status)] += 1
            if fill is not None:
                records.append(fill)
    return records, counts


def score(task):
    cache, index, symbol, rows = task
    return replay_rows(rows, minute_grid(cache, index, symbol, rows))


def within(row, key, limit):
    value = row["moves"][key]
    return (value is not None and value > 0 and
            value*MINUTE+row["entry_ts"]-row["decision_ts"] <= limit*MINUTE)


def timing_stats(rows):
    """Deadlines start at signal emission, including the wait until entry."""
    totals = dict(fills=len(rows), ambiguous=sum(x["moves"]["ambiguous"] for x in rows))
    for key in ("race", "half_touch", "half_close", "one_close", "first_green"):
        for limit in (5, 15, 30):
            totals[f"{key}_{limit}m"] = sum(within(x, key, limit) for x in rows)
    for name, origin in (("warning_to_entry", "warning_ts"), ("impulse_to_entry", "signal_ts")):
        totals[name+"_min"] = median((x["entry_ts"]-x[origin])/MINUTE for x in rows) if rows else None
    return totals


def constrained(rows, policy, capacity=4):
    """Fixed 1R observations at most four concurrent, no re-entry while symbol is busy."""
    active, accepted = {}, []
    ordered = sorted(rows, key=lambda r: (r["entry_ts"], r["order"], r["symbol"], r["signal_ts"], r["route"]))
    for row in ordered:
        if policy not in row["outcomes"]:
            continue
        entry, symbol = row["entry_ts"], row["symbol"]
        active = {s: t for s, t in active.items() if t > entry}
        if symbol in active or len(active) >= capacity:
            continue
        accepted.append(row)
        active[symbol] = entry+row["outcomes"][policy]["minute"]*MINUTE
    return accepted


def exit_stats(rows, policy):
    sample = [r for r in rows if policy in r["outcomes"]]
    exits = [r["outcomes"][policy] for r in sample]
    values = [x["R"] for x in exits]
    counts = Counter(x["reason"] for x in exits)
    stats = dict(n=len(values), wins=sum(x > 0 for x in values), flat=values.count(0.),
                 losses=sum(x < 0 for x in values), mean_R=mean(values) if values else None,
                 locked=counts["lock"], armed=sum(x["armed"] is not None for x in exits),
                 at_least_1R=sum(x >= 1 for x in values), at_least_3R=sum(x >= 3 for x in values),
                 reasons=dict(counts))
    if policy in ("be_half", "be_one"):
        protected = [r["outcomes"]["fixed_2"] for r in sample if r["outcomes"][policy]["reason"] == "cost"]
        stats.update(avoided_initial=sum(x["reason"] in ("initial", "gap_stop") for x in protected),
                     missed_targets=sum(x["reason"] == "target" for x in protected),
                     would_expire=sum(x["reason"] == "hold" for x in protected))
    return stats


def evaluate(data, parts, hashes, output):
    events, counts = [], Counter()
    for rows, c in parts:
        events.extend(rows)
        counts.update(c)
    tables = {}
    for route in ROUTES:
        table = tables[route] = {}
        for clock in CLOCKS:
            items = [x for x in events if (x["route"], x["clock"]) == (route, clock)]
            table[clock] = dict(timing=timing_stats(items), counts={
                k[2]: v for k, v in counts.items() if k[:2] == (route, clock)},
                policies={p: exit_stats(items, p) for p in POLICIES})
    combined = {}
    for clock in (*CLOCKS, "exploratory_mix"):
        if clock == "exploratory_mix":
            items = [x for x in events if x["clock"] == MIXED[x["route"]]]
        else:
            items = [x for x in events if x["clock"] == clock]
        combined[clock] = {p: exit_stats(constrained(items, p), p) for p in POLICIES}
    output.mkdir(parents=True, exist_ok=True)
    path = output/"first_trades.json.gz"
    store(path, json.dumps(events, ensure_ascii=False, allow_nan=False).encode())
    summary = {k: v for k, v in data.items() if k != "watches"}
    summary.update(tables=tables, combined=combined, delays=DELAYS, policies=POLICIES, fee_pct=0,
                   exploratory_mix=MIXED, membership_basis="retrospective_online_snapshot",
                   slippage_pct=0, funding_in_pnl=False, minute_sha256=hashes,
                   trades_sha256=sha256(path.read_bytes()).hexdigest())
    P.dump(output/"first_summary.json", summary)
    return summary


def minute_tasks(data, cache):
    lookup, hashes = defaultdict(dict), {}
    for record in P.read(cache/"manifest-1m.json"):
        s, month = record["symbol"], record["month"]
        if month in lookup[s]:
            raise ValueError("Duplicate minute archive")
        lookup[s][month] = record
    tasks = []
    for symbol, rows in sorted(data["watches"].items()):
        index = {m: lookup[symbol][m] for m in months_for(rows)}
        hashes.update({r["file"]: r["sha256"] for r in index.values()})
        tasks.append((cache, index, symbol, rows))
    return tasks, hashes


def run(data, cache, output, workers):
    tasks, hashes = minute_tasks(data, cache)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return evaluate(data, pool.map(score, tasks), hashes, output)


def main():
    from snapshot_study import WARMUP
    from archive_cache import fetch_monthly
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("directory", type=Path, help="A separate directory for each 90-day run")
    parser.add_argument("--start", type=utc_day, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--minute-cache", type=Path, help="Shared read-only cache for offline replay")
    parser.add_argument("--download", action="store_true", help="Download public archives into the run directory")
    args = parser.parse_args()
    if args.workers < 1 or (args.minute_cache and args.download):
        parser.error("Use positive workers and a separate cache per period when downloading")
    root, start = args.directory, args.start
    end, five, minute = start+90*DAY, root/"klines", args.minute_cache or root/"minutes"
    if args.download:
        jobs = jobs_for(unpack(args.snapshot), five, [], start, end)
        fetch_monthly(five, jobs, list(month_keys(start-WARMUP, end)), "5m", args.workers)
    data = collect(args.snapshot, five, start, args.workers)
    if args.download:
        fetch_monthly(minute, data["watches"], list(month_keys(start, end)), "1m", args.workers)
    result = run(data, minute, root/"first_move", args.workers)
    for route, table in result["tables"].items():
        for clock, stats in table.items():
            t = stats["timing"]
            print(route, clock, "first +0.5R within 15m", t["race_15m"], "/", t["fills"])


if __name__ == "__main__":
    main()
