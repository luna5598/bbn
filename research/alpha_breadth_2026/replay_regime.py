"""Freeze a breadth window on July and check it on later historical windows."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path
import random
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NOVEMBER = ROOT / "research/november_holdout_2026"
CLOSE_STRENGTH = ROOT / "research/close_strength_2026"
ARCHIVE_SOURCE = ROOT / "research/alpha_execution_2026/results.json"
sys.path.insert(0, str(CLOSE_STRENGTH))
from replay_filter import MODEL, load_july
from replay import (Q, H, DAY, code_revision, evaluate, execution_paths, historical_identity,
                    hourly_from_quarters, load_inputs, load_month, millis, opportunities, parent_signals)
from prepare_data import digest, read, write

STATES = ("broad_up", "mixed", "broad_down")


def month_inputs(cache, symbols, window, records):
    begin = millis(window["warmup_utc"])
    end = millis(window["evaluation_utc"][1])
    month = window["warmup_utc"][:7]
    expected = list(range(begin, end, Q))
    raw = {}
    for symbol in symbols:
        source = records[symbol, month]
        bars = [b for b in load_month(cache, source) if begin <= b[0] < end]
        if [b[0] for b in bars] != expected:
            raise ValueError(f"Incomplete frozen roster: {symbol} {month}")
        raw[symbol] = bars
    return raw


def breadth(event, series, config):
    decision = event["signal_ts"]
    last = decision - Q
    before = last - config["lookback_hours"] * H
    rising = peers = 0
    for symbol, bars in series.items():
        if symbol == event["symbol"] or not historical_identity(symbol, decision)["allowed"]:
            continue
        current, prior = bars.get(last), bars.get(before)
        if current is None or prior is None:
            continue
        assert current[6] < decision and prior[6] < decision
        peers += 1
        rising += current[4] > prior[4]
    if peers < config["minimum_peers"]:
        state = "unknown"
    elif 5 * rising >= 3 * peers:
        state = "broad_up"
    elif 5 * rising <= 2 * peers:
        state = "broad_down"
    else:
        state = "mixed"
    return state, rising, peers


def window_run(raw, window, plan, config, signal_config, frozen=None):
    start, end = map(millis, window["evaluation_utc"])
    if frozen is None:
        hours = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
        parents = parent_signals(raw, hours, start, end, signal_config, plan["purge_minutes"] * 60_000)
        paths, _ = execution_paths(parents, raw, hours, end, {**config, "models": [MODEL]},
                                   signal_config["liquidity_min_quote_24h"])
    else:
        parents = frozen["parents"]
        paths = [event for event in frozen["paths"] if event["model"] == MODEL]
    series = {s: {b[0]: b for b in bars} for s, bars in raw.items()}
    tagged = []
    grouped = defaultdict(list)
    for path in paths:
        assert path["decision_ts"] == path["signal_ts"] and path["entry_ts"] == path["signal_ts"] + Q
        state, rising, peers = breadth(path, series, plan["breadth"])
        tagged.append({"symbol": path["symbol"], "signal_ts": path["signal_ts"],
                       "state": state, "rising_peers": rising, "peers": peers})
        grouped[state].append(path)
    portfolios = {}
    summaries = {}
    for state, events in [("baseline", paths), *((s, grouped[s]) for s in STATES)]:
        for scenario in config["scenarios"]:
            key = f"{state}/{scenario['name']}"
            result = evaluate(events, series, start, end, config["portfolio"],
                              scenario["fee_pct"], scenario["slippage_pct"])
            if not result["valid"]:
                raise ValueError(f"Invalid portfolio {key}: {result['failures']}")
            portfolios[key] = result
            summaries[key] = {k: v for k, v in result.items() if k not in ("ledger", "equity_curve")}
            summaries[key]["entry_days"] = len({row["entry_ts"] // DAY for row in result["ledger"]})
    labels = opportunities(parents, series, portfolios)
    big_fills = Counter(state for label in labels for state in label["base_fills"])
    summary = {
        "symbols": len(raw), "quarters_including_warmup": sum(map(len, raw.values())),
        "parent_signals": len(parents), "direct_paths": len(paths),
        "regime_path_counts": dict(Counter(row["state"] for row in tagged)),
        "large_move_labels": len(labels), "large_move_base_fills": dict(big_fills),
        "portfolios": summaries,
    }
    return summary, {"decisions": tagged, "portfolios": portfolios, "large_moves": labels}


def choose(summary):
    portfolios = summary["portfolios"]
    checks = {}
    for state in STATES:
        base, stress = portfolios[f"{state}/base"], portfolios[f"{state}/double_cost"]
        checks[state] = {
            "base_positive": base["return_pct"] > 0,
            "doubled_positive": stress["return_pct"] > 0,
            "doubled_mean_r_positive": (stress["mean_R"] or 0) > 0,
            "at_least_25_trades": stress["trades"] >= 25,
            "at_least_10_days": stress["entry_days"] >= 10,
        }
    eligible = [s for s in STATES if all(checks[s].values())]
    selected = max(eligible, key=lambda s: portfolios[f"{s}/double_cost"]["mean_R"], default=None)
    return {"selected_state": selected, "july_checks": checks, "plan_sha256": digest(HERE / "plan.json")}


def resampling(ledgers, windows, config):
    """Resample entire two-day entry blocks within each validation window."""
    blocks = []
    size = DAY * config["block_days"]
    for ledger, window in zip(ledgers, windows):
        start, end = map(millis, window["evaluation_utc"])
        groups = [[] for _ in range((end - start + size - 1) // size)]
        for row in ledger:
            groups[(row["entry_ts"] - start) // size].append(row["R"])
        blocks.append([(sum(group), len(group), sum(r > 0 for r in group)) for group in groups])
    rng = random.Random(config["seed"])
    means, wins = [], []
    for _ in range(config["replicates"]):
        samples = [row for block in blocks for row in rng.choices(block, k=len(block))]
        count = sum(row[1] for row in samples)
        if count:
            means.append(sum(row[0] for row in samples) / count)
            wins.append(100 * sum(row[2] for row in samples) / count)
    if not means:
        return None

    def bounds(values):
        values.sort()
        return [values[int((len(values) - 1) * p)] for p in (0.025, 0.975)]

    return {"mean_r_95pct": bounds(means), "win_rate_pct_95pct": bounds(wins),
            "total_blocks": sum(map(len, blocks)), "replicates_with_trades": len(means)}


def confirmation(selected, summaries, detailed, plan):
    if selected is None:
        return {"status": "no_eligible_july_state"}
    names = ("september_validation", "october_validation")
    checks = {}
    ledgers = []
    for name in names:
        portfolios = summaries[name]["portfolios"]
        base, stress = portfolios[f"{selected}/base"], portfolios[f"{selected}/double_cost"]
        checks[name] = {"base_positive": base["return_pct"] > 0,
                        "doubled_positive": stress["return_pct"] > 0,
                        "at_least_20_trades": stress["trades"] >= 20}
        ledgers.append(detailed[name]["portfolios"][f"{selected}/double_cost"]["ledger"])
    bands = resampling(ledgers, [plan["windows"][name] for name in names], plan["bootstrap"])
    passes = all(all(x.values()) for x in checks.values()) and bands is not None and bands["mean_r_95pct"][0] > 0
    return {"status": "passed_research_gate" if passes else "failed_research_gate",
            "per_window_checks": checks, "pooled_doubled_cost_resampling": bands}


def run(args):
    plan = read(HERE / "plan.json")
    nov_plan = read(NOVEMBER / "plan.json")
    config_path = ROOT / nov_plan["execution_plan"]
    signal_path = ROOT / nov_plan["signal_plan"]
    config, signal_config = read(config_path), read(signal_path)
    assert plan["purge_minutes"] * 60_000 == (config["max_wait_hours"] + config["max_hold_hours"]) * H + Q
    raw_july = load_july(read(CLOSE_STRENGTH / "plan.json"), args.july_cache)
    source = read(ARCHIVE_SOURCE)
    records = {(r["symbol"], r["month"]): r for r in source["archive_inputs"]}
    summaries, details = {}, {}
    windows = plan["windows"]
    summaries["july_discovery"], details["july_discovery"] = window_run(
        raw_july, windows["july_discovery"], plan, config, signal_config,
    )
    choice = choose(summaries["july_discovery"])
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "july_choice.json", choice)
    print("July locked selection:", choice["selected_state"], flush=True)

    for name in ("september_validation", "october_validation"):
        raw = month_inputs(args.october_cache, raw_july, windows[name], records)
        summaries[name], details[name] = window_run(raw, windows[name], plan, config, signal_config)
        print(name, summaries[name]["parent_signals"], "signals", flush=True)
    nov_frozen = json.loads(gzip.decompress((NOVEMBER / "ledgers.json.gz").read_bytes()))
    raw_nov = load_inputs(nov_plan, args.october_cache, args.daily_cache)
    name = "november_short_check"
    summaries[name], details[name] = window_run(raw_nov, windows[name], plan, config, signal_config, nov_frozen)

    old = json.loads(gzip.decompress((CLOSE_STRENGTH / "ledgers.json.gz").read_bytes()))
    for name, prior in (("july_discovery", "july"), ("november_short_check", "november")):
        for scenario in config["scenarios"]:
            key = f"baseline/{scenario['name']}"
            assert details[name]["portfolios"][key] == old[prior]["portfolios"][key]
    results = {
        "engine_code_revision": code_revision(), "plan_sha256": digest(HERE / "plan.json"),
        "replay_sha256": digest(Path(__file__)), "july_inputs_sha256": digest(CLOSE_STRENGTH / "july_inputs.json"),
        "monthly_archive_source_sha256": digest(ARCHIVE_SOURCE),
        "november_archive_manifest_sha256": digest(NOVEMBER / "archives.json"),
        "prior_signal_plan_sha256": digest(signal_path), "prior_execution_plan_sha256": digest(config_path),
        "discovery": choice, "windows": summaries,
        "confirmation": confirmation(choice["selected_state"], summaries, details, plan),
        "prior_july_and_november_baselines_exact": True,
    }
    write(args.output / "results.json", results)
    raw_details = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode()
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(raw_details, mtime=0))
    for name, summary in summaries.items():
        print(name, {k: (v["trades"], round(v["return_pct"], 3)) for k, v in summary["portfolios"].items()},
              flush=True)
    print(results["confirmation"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--october-cache", type=Path, required=True)
    parser.add_argument("--daily-cache", type=Path, required=True)
    parser.add_argument("--july-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
