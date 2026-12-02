"""Replay the frozen November cohort on three later archive days."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
RESEARCH = HERE.parent
sys.path[:0] = [str(RESEARCH / name) for name in
                ("november_holdout_2026", "alpha_alert_quality_2026", "alpha_alert_rearm_2026")]
from prepare_data import DAY, Q, ROOT, digest, read, write
from replay import execution_paths, opportunities, parent_signals
from audit_alerts import assess, deduplicate_alerts, price_events_and_alert_outcomes, summarize
from replay_rearm import rearm
from alpha_execution_replay import ranked_episode_selection
from archive_cache import hourly_from_quarters
from experiment import code_revision
from historical_replay import millis
from instrument_identity import historical_identity
from market_activity import HOUR as H
from stream_history import parse_archive
from study import evaluate

DIRECT = "quarter_atr_direct_6h"
DELAYED = "quarter_atr_delay30_6h"
MISS_STAGES = ("below_liquidity", "no_long_impulse", "rank_cap", "episode_suppression")


def load_inputs(plan, warmup_cache, evaluation_cache):
    roster_path = ROOT / plan["cohort"]
    previous = read(ROOT / plan["prior_archives"])
    current = read(HERE / "archives.json")
    assert previous["cohort_sha256"] == current["cohort_sha256"] == digest(roster_path)
    assert current["plan_sha256"] == digest(HERE / "plan.json")
    start, end = map(millis, plan["evaluation_window_utc"])
    warmup = millis(plan["warmup_start_utc"])
    raw = {r["symbol"]: [] for r in read(roster_path)["cohort"]}
    for manifest, cache, left, right in ((previous, warmup_cache, warmup, start),
                                         (current, evaluation_cache, start, end)):
        seen = set()
        for record in manifest["archives"]:
            day, symbol = millis(record["day"]), record["symbol"]
            if not left <= day < right:
                continue
            assert symbol in raw and (symbol, day) not in seen
            if record["status"] != "ok":
                raise ValueError(f"Missing archive for {symbol} on {record['day']}")
            path = cache / record["file"]
            assert digest(path) == record["sha256"], path
            raw[symbol].extend(parse_archive(path.read_bytes(), "15m", day, day + DAY))
            seen.add((symbol, day))
        assert seen == {(s, t) for s in raw for t in range(left, right, DAY)}
    for symbol, rows in raw.items():
        rows.sort(key=lambda row: row[0])
        assert [row[0] for row in rows] == list(range(warmup, end, Q)), symbol
    return raw


def without_rank_cap(frames, cutoff):
    episodes = {}
    alerts = []
    for ts, ranked in frames.items():
        if ts > cutoff:
            break
        for offset in range(0, len(ranked), 4):
            selected = ranked_episode_selection(ranked[offset:offset + 4], ts, episodes)
            for item in selected:
                if item["side"] == "多":
                    alerts.append({"symbol": item["symbol"], "signal_ts": ts})
    return alerts


def diagnose_misses(events, series, frames, config, end, cutoff):
    misses = []
    for event in events:
        if event["first_alert"] is not None:
            continue
        symbol = event["symbol"]
        quotes = series[symbol]
        stages = []
        for entry in range(event["reference_ts"], event["first_hit_bar"] + Q, Q):
            ts = entry - Q
            if ts > cutoff or (ts // 60_000) % 60 not in config["scan_minutes"]:
                continue
            if quotes[entry][1] >= event["threshold"] or not historical_identity(symbol, ts)["allowed"]:
                continue
            instrument = historical_identity(symbol, entry)
            boundary = instrument.get("next_announced_boundary")
            deadline = min(end, boundary["settlement_ts"]) if boundary else end
            if not instrument["allowed"] or entry + 6 * H > deadline:
                continue
            quote_volume = sum(quotes[t][7] for t in range(ts - 96 * Q, ts, Q))
            if quote_volume < config["liquidity_min_quote_24h"]:
                stages.append(0)
                continue
            rank = next((i for i, item in enumerate(frames.get(ts, ()), 1)
                         if item["symbol"] == symbol and item["stage"] == "impulse" and item["side"] == "多"), None)
            stages.append(1 if rank is None else 2 if rank > 4 else 3)
        misses.append({**event, "stage": MISS_STAGES[max(stages)]})
    return misses


def run(args):
    plan_path = HERE / "plan.json"
    plan = read(plan_path)
    signal_path, execution_path = ROOT / plan["signal_plan"], ROOT / plan["execution_plan"]
    signal, config = read(signal_path), read(execution_path)
    start, end = map(millis, plan["evaluation_window_utc"])
    purge = plan["purge_minutes"] * 60_000
    assert purge == (config["max_wait_hours"] + config["max_hold_hours"]) * H + 2 * Q
    raw = load_inputs(plan, args.warmup_cache, args.evaluation_cache)
    series = {s: {b[0]: b for b in bars} for s, bars in raw.items()}
    hourly = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
    frames = {}
    parents = parent_signals(raw, hourly, start, end, signal, purge, ranked_frames=frames)
    liquidity = signal["liquidity_min_quote_24h"]
    paths, counts = execution_paths(parents, raw, hourly, end, config, liquidity)
    delayed, delayed_counts = execution_paths(parents, raw, hourly, end, {**config, "models": [DIRECT]},
                                              liquidity, entry_delay=2 * Q)
    by_model = defaultdict(list)
    for event in paths:
        by_model[event["model"]].append(event)
    by_model[DELAYED] = [{**event, "model": DELAYED} for event in delayed]
    counts[DELAYED] = delayed_counts[DIRECT]

    portfolios = {}
    for model in (*config["models"], DELAYED):
        for scenario in config["scenarios"]:
            value = evaluate(by_model[model], series, start, end, config["portfolio"],
                             scenario["fee_pct"], scenario["slippage_pct"])
            if not value["valid"]:
                raise ValueError(f"Invalid portfolio for {model}: {value['failures']}")
            portfolios[f"{model}/{scenario['name']}"] = value

    rearmed, decisions = rearm(parents, raw)
    uncapped = without_rank_cap(frames, end - purge)
    events, outcomes, eligible = price_events_and_alert_outcomes(
        raw, parents + uncapped, start, end, purge, signal,
    )
    alert_sets = {"ranked": parents, "fixed_6h": deduplicate_alerts(parents, 6 * H),
                  "rearm": rearmed, "without_rank_cap": uncapped}
    alerts = {name: assess(group, events, outcomes, start, end) for name, group in alert_sets.items()}
    misses = diagnose_misses(alerts["ranked"]["events"], series, frames, signal, end, end - purge)
    assert len(misses) + sum(e["first_alert"] is not None for e in alerts["ranked"]["events"]) == len(events)
    labels = opportunities(parents, series, portfolios)

    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    result = {
        "evaluation_window_utc": plan["evaluation_window_utc"],
        "plan_sha256": digest(plan_path), "engine_code_revision": code_revision(),
        "inputs_sha256": {str(p.relative_to(ROOT)): digest(p) for p in
                          (ROOT / plan["cohort"], ROOT / plan["prior_archives"],
                           HERE / "archives.json", signal_path, execution_path,
                           RESEARCH / "november_holdout_2026/replay.py", Path(__file__))},
        "symbols": len(raw), "quarter_bars_with_warmup": sum(map(len, raw.values())),
        "parent_signals": len(parents), "parent_large_moves": len(labels), "eligible_price_slots": eligible,
        "execution": {k: {name: data for name, data in v.items() if name not in ("ledger", "equity_curve")}
                      for k, v in portfolios.items()},
        "execution_path_counts": counts,
        "alerts": {k: summarize(v["alerts"], v["events"], v["daily_counts"]) for k, v in alerts.items()},
        "miss_stages": dict(Counter(row["stage"] for row in misses)),
        "rearm_decisions": dict(Counter(row["reason"] for row in decisions)),
    }
    write(output / "results.json", result)
    details = {"parents": parents, "paths": paths + by_model[DELAYED], "portfolios": portfolios,
               "parent_large_moves": labels, "alerts": alerts, "misses": misses, "rearm_decisions": decisions}
    (output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(), mtime=0,
    ))
    print("Parents", len(parents), "price events", len(events), "miss stages", result["miss_stages"])
    for name, row in result["execution"].items():
        print(name, row["trades"], row["return_pct"], row["mean_R"])
    for name, row in result["alerts"].items():
        print(name, row["alerts"], row["alert_hits"], row["captured_events"], row["early_events"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warmup-cache", required=True, type=Path)
    parser.add_argument("--evaluation-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
