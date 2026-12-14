"""Compare earlier pressure alerts and fixed, side-specific grades on Alpha entries."""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import median

import first_move as F
from first_move import DAY, FIVE, MINUTE, Q, WAIT, P, store, utc_day

POLICY = "trail_one"
DEADLINES = (5, 15, 30)


def thrust(side, prev, last):
    """Two consecutive traded minutes, with the last body breaking the previous extreme."""
    if prev[0]+MINUTE != last[0] or min(prev[7], last[7]) <= 0:
        return False
    if side == "多":
        return last[4] > max(last[1], prev[2])
    return last[4] < min(last[1], prev[3])


def pressure(side, bars):
    """Compare the last minute with the previous four, weighting by quote volume."""
    prior, last = bars[:-1], bars[-1]
    volume = sum(b[7] for b in prior)
    if last[7] <= 0 or volume <= 0:
        return False
    previous = sum(b[10] for b in prior)/volume
    current = last[10]/last[7]
    return current > max(.5, previous) if side == "多" else current < min(.5, previous)


def advance(row, grid, *, asof=None):
    """One alert before any 1m breach. Never consult the later confirmation or its fill."""
    side = row["side"]
    sign = 1 if side == "多" else -1
    end = row["signal_ts"]+WAIT
    if asof is not None:
        end = min(end, asof//MINUTE*MINUTE)
    for t in range(row["warning_ts"], end, MINUTE):
        b = grid[t]
        if b[7] <= 0:
            continue
        if row["route"] == "weak_retest" and b[4] <= row["level"]:
            return None
        remaining = sign*(row["line"]-b[4])
        if remaining < 0:
            return None
        at = t+MINUTE
        atr = row["states"].get(str(at//Q*Q))
        if atr and remaining <= .25*atr and thrust(side, grid[t-MINUTE], b):
            if pressure(side, [grid[u] for u in range(at-FIVE, at, MINUTE)]):
                return at
    return None


def grade(fill, atr, grid):
    """Short eligibility uses the actual opening price. No part of the entry bar after open."""
    if fill["side"] == "空":
        passed = .5*atr <= fill["risk"] <= atr
    else:
        at = fill["decision_ts"]
        passed = thrust("多", grid[at-2*MINUTE], grid[at-MINUTE])
    return "A" if passed else "B"


def fixed_race(fill, grid):
    """A stop-independent price diagnostic with a common 0.5% distance and a 15m clock."""
    start = fill["entry_ts"]
    end = fill["decision_ts"]+15*MINUTE
    bars = [grid[t] for t in range(start, end, MINUTE)]
    return F.first_moves(F.normalized(bars, fill["side"], fill["opened"], .01*fill["opened"]))["race"]


def replay(rows, grid):
    events, counts = [], Counter()
    for row in rows:
        clock = F.MIXED[row["route"]]
        at = F.confirmation(row, grid) if clock == "minute" else row["confirm_ts"]
        alert = advance(row, grid)
        for arm, timing, decision in (("baseline", clock, at), ("early", "minute", alert)):
            fill, status = F.simulate(row, grid, timing, decision)
            counts[(arm, status)] += 1
            if fill is None:
                continue
            atr = row["states"][str(decision//Q*Q)]
            fill.update(arm=arm, risk_atr=fill["risk"]/atr, fixed_race=fixed_race(fill, grid),
                        grade=grade(fill, atr, grid) if arm == "baseline" else None,
                        outcomes={POLICY: fill["outcomes"][POLICY]})
            events.append(fill)
        if alert is not None:
            counts["early", "alerts"] += 1
            if at is not None and at > alert:
                counts["early", "later_confirmed"] += 1
                counts["lead_minutes", (at-alert)//MINUTE] += 1
    return events, counts


def score(task):
    cache, index, symbol, rows = task
    return replay(rows, F.minute_grid(cache, index, symbol, rows))


def accounts(events):
    """Apply capacity separately. Never filter a ledger after rejected trades were discarded."""
    base = [r for r in events if r["arm"] == "baseline"]
    early = [r for r in events if r["arm"] == "early"]
    return dict(baseline=F.constrained(base, POLICY),
                grade_a=F.constrained([r for r in base if r["grade"] == "A"], POLICY),
                early=F.constrained(early, POLICY))


def metrics(rows):
    result = F.exit_stats(rows, POLICY)
    times = F.timing_stats(rows)
    result.update({f"first_{m}m": times[f"race_{m}m"] for m in DEADLINES})
    result.update(fixed_first=sum((r["fixed_race"] or 0) > 0 for r in rows),
                  warning_min=times["warning_to_entry_min"], ambiguous=times["ambiguous"],
                  total_R=sum(r["outcomes"][POLICY]["R"] for r in rows))
    return result


def splits(rows):
    return dict(all=metrics(rows), long=metrics([r for r in rows if r["side"] == "多"]),
                short=metrics([r for r in rows if r["side"] == "空"]),
                routes={route: metrics([r for r in rows if r["route"] == route]) for route in F.ROUTES})


def paired_interval(base, graded, start, end, draws=3000):
    """Resample matched UTC weeks with replacement, preserving trades on the same day."""
    if end-start < 4*7*DAY:
        return None
    weeks = [[0]*6 for _ in range((end-start+7*DAY-1)//(7*DAY))]
    for offset, rows in ((0, base), (3, graded)):
        for r in rows:
            block = weeks[(r["entry_ts"]-start)//(7*DAY)]
            block[offset] += 1
            block[offset+1] += F.within(r, "race", 15)
            block[offset+2] += r["outcomes"][POLICY]["R"]
    rng = Random(20261214)
    diff = []
    for _ in range(draws):
        n, h, v, a, b, c = map(sum, zip(*rng.choices(weeks, k=len(weeks))))
        if n and a:
            diff.append((100*(b/a-h/n), c/a-v/n))
    if len(diff) < draws*.95:
        return None
    def bounds(column):
        values = sorted(row[column] for row in diff)
        return [values[int(q*(len(values)-1))] for q in (.025, .975)]
    return dict(blocks=len(weeks), valid=len(diff), first_15m_pp=bounds(0), mean_R=bounds(1))


def evaluate(parts, start, end):
    events, counts = [], Counter()
    for rows, c in parts:
        events.extend(rows)
        counts.update(c)
    ledgers = accounts(events)
    leads = [m for (arm, m), count in counts.items() if arm == "lead_minutes" for _ in range(count)]
    result = dict(start=start, end=end, policy=POLICY, entry_delay_min=1, max_concurrent=4,
                  fee_pct=0, slippage_pct=0, funding_in_pnl=False, clocks=F.MIXED,
                  membership_basis="retrospective_online_snapshot",
                  arms={k: splits(v) for k, v in ledgers.items()},
                  baseline_grades={g: splits([r for r in ledgers["baseline"] if r["grade"] == g])
                                   for g in ("A", "B")},
                  counts={a: {k: n for (arm, k), n in counts.items() if arm == a}
                          for a in ("early", "baseline")},
                  lead_min=median(leads) if leads else None,
                  paired_95=paired_interval(ledgers["baseline"], ledgers["grade_a"], start, end))
    return result, events


def run(snapshot, cache, minutes, start, days, workers, output):
    data = F.collect(snapshot, cache, start, workers, days=days)
    tasks, hashes = F.minute_tasks(data, minutes)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        result, events = evaluate(pool.map(score, tasks), start, data["end"])
    output.mkdir(exist_ok=True, parents=True)
    ledger = output/"grade_trades.json.gz"
    store(ledger, json.dumps(events, ensure_ascii=False, allow_nan=False).encode())
    result.update(snapshot_sha256=data["snapshot_sha256"], manifest_sha256=data["manifest_sha256"],
                  minute_sha256=hashes, contracts=len(data["coverage"]),
                  trades_sha256=sha256(ledger.read_bytes()).hexdigest())
    P.dump(output/"grade_summary.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("snapshot", "cache_5m", "cache_1m", "output"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--start", type=utc_day, required=True)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if min(args.workers, args.days) < 1:
        parser.error("Expected positive workers and days")
    result = run(args.snapshot, args.cache_5m, args.cache_1m, args.start, args.days, args.workers, args.output)
    for arm, table in result["arms"].items():
        s = table["all"]
        print(arm, s["first_15m"], "/", s["n"], "mean R", s["mean_R"])


if __name__ == "__main__":
    main()
