"""Rebuild early observations and compare them with the next full Alpha scan."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from itertools import groupby
import json
from pathlib import Path
from statistics import median

from first_move import DAY, FIVE, LIQUID, MINUTE, P, Q, historical_identity, within
from beijing import day_number
from lite_radar import DAILY_LIMIT, baseline, measure, select
from replay_entries import FOLLOWUP, candidate_frames, ranked_episode_selection, strategy
import entry_grade as G
import regime_check as R
from snapshot_study import jobs_for, read_symbol, unpack
from watch_replay import replay

RULES = {"breakout": (False, False), "flow": (True, False), "daily": (False, True),
         "both": (True, True)}


def scan_symbol(job):
    _, symbol, _, _, start, end, _ = job
    data = read_symbol(job)
    listed, quarters, _, five = data
    impulses, _, _ = candidate_frames({symbol: data}, start, end-Q, include_structure=False)
    times = [q[0] for q in quarters]
    rows = []
    eligible = 0
    for i, bar in enumerate(quarters):
        t = bar[0]+Q
        if (t < max(start, listed) or t+Q > end or i < 95
                or sum(b[7] for b in quarters[i-95:i+1]) < LIQUID
                or not historical_identity(symbol, t)["allowed"] or not P.quarter_atr(quarters, times, t)):
            continue
        eligible += 1
        j = (t-five[0][0])//FIVE
        base = baseline(quarters[i-23:i+1], five[j-288:j])
        for count in (1, 2):
            row = measure(symbol, base, five[j:j+count], t+count*FIVE)
            if row:
                rows.append(row)
    return impulses, rows, eligible


def collect(snapshot, cache, start, end, workers):
    jobs = jobs_for(unpack(snapshot), cache, P.read(cache/"manifest-5m.json"), start, end)
    impulses = defaultdict(list)
    rows, eligible = [], 0
    with ProcessPoolExecutor(workers) as pool:
        for moves, events, n in pool.map(scan_symbol, jobs.values()):
            for t, group in moves.items():
                impulses[t].extend(group)
            rows.extend(events)
            eligible += n
    sources, episodes = [], {}
    for t, frame in sorted(impulses.items()):
        ranked = sorted(frame, key=strategy.radar_rank_key, reverse=True)
        fresh = ranked_episode_selection(ranked, t, episodes)
        if t >= start:
            sources.extend((t, r["symbol"], r["side"]) for r in fresh
                           if r["side"] == "多" or r["change_24h_pct"] <= -10)
    return dict(start=start, end=end, eligible=eligible, rows=rows, sources=sources)


def evaluate(data, entries, rule, *, quota=None):
    sources = set(map(tuple, data["sources"]))
    busy = {(t, s) for t, s, _ in sources}
    trades = defaultdict(list)
    for row in entries:
        side = "空" if row["route"] == "fade_reclaim" else "多"
        key = row["signal_ts"], row["symbol"], side
        if key not in sources:
            raise ValueError("A/B entry missing its original impulse")
        trades[key].append(row)
    flow, daily = RULES[rule]
    last, results = {}, []
    for at, batch in groupby(sorted(data["rows"], key=lambda r: r["at"]), key=lambda r: r["at"]):
        if quota is not None and quota[day_number(at)] >= DAILY_LIMIT:
            continue
        q = at//Q*Q
        candidates = [r for r in batch if (q, r["symbol"]) not in busy and (q-Q, r["symbol"]) not in busy]
        pick = select(candidates, last, flow=flow, daily=daily)
        if not pick:
            continue
        last[pick["symbol"]] = at
        if quota is not None:
            quota[day_number(at)] += 1
        # Future outcomes are joined only after selecting the notification.
        key = q+Q, pick["symbol"], pick["side"]
        results.append(dict(at=at, lead=(q+Q-at)//MINUTE, source=key in sources,
                            full=q+Q < data["end"], mature=q+Q+FOLLOWUP <= data["end"],
                            entries=trades.get(key, [])))
    return results


def metrics(results, start, end, n_entries):
    days = (end-start)//DAY
    counts = Counter(day_number(r["at"]) for r in results)
    daily = sorted(counts[i] for i in range(day_number(start), day_number(end-1)+1))
    full = [r for r in results if r["full"]]
    hits = [r for r in full if r["source"]]
    mature = [r for r in results if r["mature"]]
    pairs = [(r, e) for r in mature for e in r["entries"]]
    leads = [(e["entry_ts"]-r["at"])//MINUTE for r, e in pairs]
    return dict(days=days, alerts=len(results), per_day=round(len(results)/days, 3),
                median_daily=median(daily), p90_daily=daily[(9*len(daily)-1)//10], max_daily=max(daily),
                comparable=len(full), next_impulse=len(hits), lead_10m=sum(r["lead"] == 10 for r in hits),
                mature=len(mature), to_entry=sum(bool(r["entries"]) for r in mature),
                total_ab=n_entries, covered_a=sum(e["grade"] == "A" for _, e in pairs),
                covered_b=sum(e["grade"] == "B" for _, e in pairs),
                median_to_ab=median(leads) if leads else None,
                first_15m=sum(within(e, "race", 15) for _, e in pairs))


def compare(snapshot, segments, workers):
    """Validate each existing ledger against its archival inputs before joining it."""
    all_results = {rule: [] for rule in (*RULES, "trial")}
    quota, details = Counter(), []
    start = end = None
    total = 0
    for cache, grade, regime in segments:
        meta = P.read(regime/"regime_summary.json")
        trades = regime/"regime_trades.json.gz"
        if (R.digest(snapshot) != meta["snapshot_sha256"] or meta["policy"] != G.POLICY
                or R.digest(trades) != meta["trades_sha256"]
                or R.digest(grade/"grade_summary.json") != meta["grade_sha256"]
                or R.digest(cache/"manifest-5m.json") != P.read(grade/"grade_summary.json")["manifest_sha256"]):
            raise ValueError(f"Inconsistent segment inputs at {regime}")
        if start is None:
            start = meta["start"]
        elif end != meta["start"]:
            raise ValueError("Supply adjacent segments in date order")
        end = meta["end"]
        data = collect(snapshot, cache, meta["start"], end, workers)
        a, b = replay(unpack(trades))
        total += len(a)+len(b)
        for rule, results in all_results.items():
            if rule == "trial":
                observations = evaluate(data, a+b, "daily", quota=quota)
                details.append(dict(start=meta["start"], end=end,
                                    **metrics(observations, meta["start"], end, len(a)+len(b))))
            else:
                observations = evaluate(data, a+b, rule)
            results.extend(observations)
    return dict(trial_segments=details,
                rules={k: metrics(rows, start, end, total) for k, rows in all_results.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--segment", nargs=3, action="append", required=True, type=Path,
                        metavar=("KLINES", "GRADE", "REGIME"))
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    print(json.dumps(compare(args.snapshot, args.segment, args.workers), indent=2))
