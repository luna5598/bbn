"""Measure relative strength and volume before the whole impulse candle."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
from statistics import median
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BREADTH = ROOT / "research/alpha_breadth_2026"
sys.path.insert(0, str(BREADTH))
from replay_regime import (ARCHIVE_SOURCE, CLOSE_STRENGTH, NOVEMBER, MODEL, Q, H, DAY,
                           code_revision, digest, evaluate, execution_paths, historical_identity,
                           hourly_from_quarters, load_inputs, load_july, millis, month_inputs,
                           opportunities, parent_signals, read, resampling, write)

ARMS = ("baseline", "relative_only", "volume_only", "joint")


def closed_window(bars, start, cutoff):
    rows = [bars.get(t) for t in range(start, cutoff, Q)]
    if any(row is None for row in rows):
        return None
    assert all(row[6] < cutoff for row in rows)
    return rows


def hourly_returns(bars, cutoff):
    rows = closed_window(bars, cutoff - 2 * H - Q, cutoff)
    if rows is None:
        return None
    left, middle, right = rows[0][4], rows[H // Q][4], rows[-1][4]
    return [middle / left - 1, right / middle - 1]


def volume_ratios(bars, cutoff):
    rows = closed_window(bars, cutoff - 26 * H, cutoff)
    if rows is None:
        return None
    width = H // Q
    hours = [sum(r[7] for r in rows[i:i + width]) for i in range(0, len(rows), width)]
    reference = median(hours[:-2])
    return [value / reference for value in hours[-2:]] if reference > 0 else None


def features(event, series):
    symbol = event["symbol"]
    interval = {"15m": Q, "1h": H}[event["impulse_period"]]
    cutoff = (event["signal_ts"] // interval - 1) * interval
    own = hourly_returns(series[symbol], cutoff)
    peers = []
    for other, bars in series.items():
        if other == symbol or not historical_identity(other, cutoff)["allowed"]:
            continue
        returns = hourly_returns(bars, cutoff)
        if returns is not None:
            peers.append(returns)
    excess = ([own[i] - median(row[i] for row in peers) for i in range(2)]
              if own is not None and len(peers) >= 24 else None)
    volumes = volume_ratios(series[symbol], cutoff)
    relative = None if excess is None else all(r > 0 for r in excess)
    volume = None if volumes is None else all(r > 1 for r in volumes)
    return {
        "symbol": symbol, "signal_ts": event["signal_ts"], "impulse_period": event["impulse_period"],
        "prelaunch_cutoff_ts": cutoff, "peer_count": len(peers), "excess_returns": excess,
        "volume_ratios": volumes, "relative": relative, "volume": volume,
    }


def replay(raw, window, configs, frozen=None):
    plan, config, signal_config = configs
    start, end = map(millis, window["evaluation_utc"])
    if frozen is None:
        hours = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
        parents = parent_signals(raw, hours, start, end, signal_config, plan["purge_minutes"] * 60_000)
        paths, _ = execution_paths(parents, raw, hours, end, {**config, "models": [MODEL]},
                                   signal_config["liquidity_min_quote_24h"])
    else:
        parents = frozen["parents"]
        paths = [e for e in frozen["paths"] if e["model"] == MODEL]
    series = {s: {b[0]: b for b in bars} for s, bars in raw.items()}
    groups = {arm: [] for arm in ARMS}
    decisions = []
    for path in paths:
        assert path["decision_ts"] == path["signal_ts"] and path["entry_ts"] == path["signal_ts"] + Q
        decision = features(path, series)
        decisions.append(decision)
        groups["baseline"].append(path)
        if decision["relative"]:
            groups["relative_only"].append(path)
        if decision["volume"]:
            groups["volume_only"].append(path)
        if decision["relative"] and decision["volume"]:
            groups["joint"].append(path)

    portfolios, summaries = {}, {}
    for arm, events in groups.items():
        for scenario in config["scenarios"]:
            key = f"{arm}/{scenario['name']}"
            value = evaluate(events, series, start, end, config["portfolio"],
                             scenario["fee_pct"], scenario["slippage_pct"])
            if not value["valid"]:
                raise ValueError(f"Invalid portfolio {key}: {value['failures']}")
            portfolios[key] = value
            summaries[key] = {k: v for k, v in value.items() if k not in ("ledger", "equity_curve")}
            summaries[key]["entry_days"] = len({r["entry_ts"] // DAY for r in value["ledger"]})

    labels = opportunities(parents, series, portfolios)
    counts = Counter(arm for label in labels for arm in label["base_fills"])
    retained = sum("baseline" in row["base_fills"] and "joint" in row["base_fills"] for row in labels)
    summary = {
        "symbols": len(raw), "quarters_with_warmup": sum(map(len, raw.values())),
        "parent_signals": len(parents), "admitted_paths": {k: len(v) for k, v in groups.items()},
        "unknown_relative": sum(d["relative"] is None for d in decisions),
        "unknown_volume": sum(d["volume"] is None for d in decisions),
        "summaries": summaries, "large_move_labels": len(labels), "large_move_base_fills": dict(counts),
        "baseline_large_move_fills_retained_by_joint": retained,
    }
    return summary, {"decisions": decisions, "portfolios": portfolios, "large_moves": labels}


def june_inputs(plan, cache):
    inputs = read(HERE / "june_inputs.json")
    assert inputs["plan_sha256"] == digest(HERE / "plan.json")
    nov = read(NOVEMBER / "plan.json")["cohort"]
    assert inputs["alpha_snapshot_sha256"] == digest(ROOT / nov["snapshot"])
    assert inputs["archive_source_sha256"] == digest(ROOT / nov["october_archives"])
    roster = [row["symbol"] for row in inputs["cohort"]]
    records = {(r["symbol"], r["month"]): r for r in inputs["archives"]}
    return month_inputs(cache, roster, plan["validation_window"], records)


def diagnostic_inputs(args):
    windows = read(BREADTH / "plan.json")["windows"]
    july = load_july(read(CLOSE_STRENGTH / "plan.json"), args.july_cache)
    yield "july", july, windows["july_discovery"], None
    records = {(r["symbol"], r["month"]): r for r in read(ARCHIVE_SOURCE)["archive_inputs"]}
    aug = {(r["symbol"], r["month"]): r for r in read(BREADTH / "august_inputs.json")["archives"]}
    aw = read(BREADTH / "mixed_exclusion_plan.json")["window"]
    yield "august", month_inputs(args.august_cache, july, aw, aug), aw, None
    for month in ("september", "october"):
        window = windows[f"{month}_validation"]
        yield month, month_inputs(args.october_cache, july, window, records), window, None
    frozen = json.loads(gzip.decompress((NOVEMBER / "ledgers.json.gz").read_bytes()))
    nov = load_inputs(read(NOVEMBER / "plan.json"), args.october_cache, args.daily_cache)
    yield "november", nov, windows["november_short_check"], frozen


def gate(summary, detailed, window, config):
    portfolios = summary["summaries"]
    joint = portfolios["joint/double_cost"]
    baseline = portfolios["baseline/double_cost"]
    interval = resampling([detailed["portfolios"]["joint/double_cost"]["ledger"]], [window], config)
    checks = {
        "positive_base": portfolios["joint/base"]["return_pct"] > 0,
        "positive_doubled": joint["return_pct"] > 0,
        "higher_doubled_mean_r": joint["mean_R"] is not None and joint["mean_R"] > baseline["mean_R"],
        "at_least_25_trades": joint["trades"] >= 25,
        "at_least_10_days": joint["entry_days"] >= 10,
        "positive_resampling_lower_bound": interval is not None and interval["mean_r_95pct"][0] > 0,
    }
    return {"passes": all(checks.values()), "checks": checks, "joint_doubled_cost_resampling": interval}


def run(args):
    plan = read(HERE / "plan.json")
    nov = read(NOVEMBER / "plan.json")
    signal_path, config_path = ROOT / nov["signal_plan"], ROOT / nov["execution_plan"]
    config, signal_config = read(config_path), read(signal_path)
    configs = (plan, config, signal_config)
    assert plan["purge_minutes"] * 60_000 == (config["max_wait_hours"] + config["max_hold_hours"]) * H + Q
    windows, detailed = {}, {}
    for name, raw, window, frozen in diagnostic_inputs(args):
        windows[name], detailed[name] = replay(raw, window, configs, frozen)
        print(name, {k: (v["trades"], round(v["return_pct"], 3)) for k, v in windows[name]["summaries"].items()},
              flush=True)

    earlier = json.loads(gzip.decompress((BREADTH / "ledgers.json.gz").read_bytes()))
    old_aug = json.loads(gzip.decompress((BREADTH / "august_ledgers.json.gz").read_bytes()))
    for current, previous in (("july", "july_discovery"), ("september", "september_validation"),
                              ("october", "october_validation"), ("november", "november_short_check"),
                              ("august", "august")):
        old = old_aug if current == "august" else earlier[previous]
        for scenario in config["scenarios"]:
            key = f"baseline/{scenario['name']}"
            assert detailed[current]["portfolios"][key] == old["portfolios"][key]

    window = plan["validation_window"]
    windows["june"], detailed["june"] = replay(june_inputs(plan, args.june_cache), window, configs)
    verdict = gate(windows["june"], detailed["june"], window, plan["bootstrap"])
    results = {
        "engine_code_revision": code_revision(), "plan_sha256": digest(HERE / "plan.json"),
        "script_sha256": digest(Path(__file__)), "june_inputs_sha256": digest(HERE / "june_inputs.json"),
        "earlier_breadth_results_sha256": digest(BREADTH / "results.json"),
        "earlier_august_results_sha256": digest(BREADTH / "august_result.json"),
        "signal_plan_sha256": digest(signal_path), "execution_plan_sha256": digest(config_path),
        "all_five_diagnostic_baselines_exact": True, "windows": windows, "june_gate": verdict,
    }
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", results)
    raw_details = json.dumps(detailed, ensure_ascii=False, separators=(",", ":")).encode()
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(raw_details, mtime=0))
    print("June", {k: (v["trades"], round(v["return_pct"], 3)) for k, v in windows["june"]["summaries"].items()},
          flush=True)
    print(verdict, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("october", "daily", "july", "august", "june"):
        parser.add_argument(f"--{name}-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
