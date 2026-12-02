"""Replay a fixed first-hour failed-breakout exit on unchanged parent orders."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
import json
import math
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
VOLUME = ROOT / "research/alpha_volume_holdout_2026"
sys.path.insert(0, str(VOLUME))
from replay_holdout import (DAY, H, Q, MODEL, NOVEMBER, PRELAUNCH, code_revision, digest,
                            evaluate, execution_paths, hourly_from_quarters, june_inputs, millis,
                            month_inputs, opportunities, parent_signals, read, resampling, summarize, write)
from replay_prelaunch import load_inputs


def parent_key(row):
    return row["symbol"], row["signal_ts"]


def breakout_level(event, series, hourly):
    symbol = event["symbol"]
    period = event["impulse_period"]
    step, bars = {"15m": (Q, series), "1h": (H, hourly)}[period]
    impulse = (event["signal_ts"] // step - 1) * step
    prior = [bars[symbol][t] for t in range(impulse - 24 * step, impulse, step)]
    assert len(prior) == 24 and all(row[6] < impulse for row in prior)
    high = max(row[2] for row in prior)
    assert bars[symbol][impulse][4] > high
    return high


def apply_exit(event, bars, level):
    """Use the old path only to enforce protective exits before the new order."""
    old = event["execution"]
    decision = event["entry_ts"] + H
    scheduled = decision + Q
    audit = {"symbol": event["symbol"], "signal_ts": event["signal_ts"], "entry_ts": event["entry_ts"],
             "reference_high": level, "check_ts": decision, "scheduled_open_ts": scheduled,
             "original_exit_ts": old["exit_ts_max"], "original_reason": old["reason"]}
    if old["gross_return"] is None:
        return event, {**audit, "status": "unresolved_baseline"}
    if old["exit_ts_max"] <= decision:
        return event, {**audit, "status": "closed_before_check"}
    row = bars[decision - Q]
    assert row[6] == decision - 1
    audit["check_close"] = row[4]
    if row[4] >= level:
        return event, {**audit, "status": "reference_held"}
    if old["exit_ts_max"] <= scheduled:
        return event, {**audit, "status": "protective_exit_has_priority"}
    if old["exit_ts_min"] < scheduled:
        raise ValueError("Baseline exit bounds straddle the scheduled open")
    opening = bars[scheduled][1]
    assert event["side"] == "多" and old["fill_ts"] == event["entry_ts"]
    updated = {**old, "reason": "first_hour_failed_breakout", "exit_price": opening,
               "exit_ts": scheduled, "exit_ts_min": scheduled, "exit_ts_max": scheduled,
               "gross_return": (opening / old["fill_price"] - 1) * 100}
    return {**event, "execution": updated}, {**audit, "status": "exit_changed", "exit_open_price": opening}


def attribution(base, candidate, audits, later_large_moves):
    by_old = {parent_key(row): row for row in base["ledger"]}
    by_new = {parent_key(row): row for row in candidate["ledger"]}
    paired = []
    exits = defaultdict(lambda: {"trades": 0, "pnl": 0.0, "wins": 0})
    for trade in base["ledger"]:
        group = exits[trade["reason"]]
        group["trades"] += 1
        group["pnl"] += trade["pnl"]
        group["wins"] += trade["pnl"] > 0
    for key in sorted(by_old.keys() & by_new.keys()):
        old, new = by_old[key], by_new[key]
        changed = audits[key]["status"] == "exit_changed"
        delta = new["R"] - old["R"]
        if math.isclose(new["R"], old["R"], rel_tol=0, abs_tol=1e-12):
            delta = 0.0
        if not changed and delta:
            raise ValueError("Unchanged execution altered per-risk return")
        paired.append({"symbol": key[0], "signal_ts": key[1], "entry_ts": old["entry_ts"],
                       "R": delta, "changed": changed,
                       "large_move_after_exit": key in later_large_moves})
    changed = [p for p in paired if p["changed"]]
    large = [p for p in changed if p["large_move_after_exit"]]
    summary = {
        "baseline_exit_groups": dict(exits), "matched_fills": len(paired), "changed_matched_fills": len(changed),
        "matched_mean_delta_R": sum(p["R"] for p in paired) / len(paired) if paired else None,
        "changed_mean_delta_R": sum(p["R"] for p in changed) / len(changed) if changed else None,
        "changed_improved": sum(p["R"] > 0 for p in changed),
        "changed_worsened": sum(p["R"] < 0 for p in changed),
        "changed_large_moves": len(large), "changed_large_moves_worsened": sum(p["R"] < 0 for p in large),
        "baseline_only_fills": len(by_old.keys() - by_new.keys()), "candidate_only_fills": len(by_new.keys() - by_old.keys()),
    }
    return summary, paired


def run_window(raw, window, plan, config, signal_config, frozen=None):
    start, end = map(millis, window["evaluation_utc"])
    hours = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
    if frozen is None:
        parents = parent_signals(raw, hours, start, end, signal_config, plan["purge_minutes"] * 60_000)
        paths, _ = execution_paths(parents, raw, hours, end, {**config, "models": [MODEL]},
                                   signal_config["liquidity_min_quote_24h"])
    else:
        parents = frozen["parents"]
        paths = [event for event in frozen["paths"] if event["model"] == MODEL]
    series = {s: {row[0]: row for row in bars} for s, bars in raw.items()}
    hourly = {s: {row[0]: row for row in bars} for s, bars in hours.items()}
    adjusted, decisions = [], []
    for event in paths:
        level = breakout_level(event, series, hourly)
        changed, audit = apply_exit(event, series[event["symbol"]], level)
        adjusted.append(changed)
        decisions.append(audit)

    portfolios = {}
    for arm, orders in (("baseline", paths), ("early_exit", adjusted)):
        for scenario in config["scenarios"]:
            value = evaluate(orders, series, start, end, config["portfolio"],
                             scenario["fee_pct"], scenario["slippage_pct"])
            if not value["valid"]:
                raise ValueError(f"Invalid portfolio {arm}: {value['failures']}")
            portfolios[f"{arm}/{scenario['name']}"] = value
    labels = opportunities(parents, series, portfolios)
    audits = {parent_key(d): d for d in decisions}
    later_large_moves = set()
    for label in labels:
        key = parent_key(label)
        audit = audits.get(key)
        if audit is None or audit["status"] != "exit_changed":
            continue
        entry = audit["entry_ts"]
        bars = series[audit["symbol"]]
        highest = max(bars[t][2] for t in range(audit["scheduled_open_ts"], entry + 6 * H, Q))
        if highest / bars[entry][1] - 1 >= 0.10:
            later_large_moves.add(key)
    joined, paired = attribution(portfolios["baseline/double_cost"], portfolios["early_exit/double_cost"],
                                 audits, later_large_moves)
    summary = {
        "symbols": len(raw), "quarters_with_warmup": sum(map(len, raw.values())),
        "parent_signals": len(parents), "paths": len(paths),
        "decision_counts": dict(Counter(d["status"] for d in decisions)),
        "summaries": {k: summarize(p) for k, p in portfolios.items()},
        "large_move_labels": len(labels),
        "large_move_base_fills": dict(Counter(arm for row in labels for arm in row["base_fills"])),
        "stress_attribution": joined,
    }
    return summary, {"decisions": decisions, "portfolios": portfolios, "paired_stress": paired,
                     "large_moves": labels}


def inputs(args, plan):
    plan_path = HERE / "plan.json"
    manifest = read(HERE / "march_inputs.json")
    cohort = read(NOVEMBER / "plan.json")["cohort"]
    assert manifest["plan_sha256"] == digest(plan_path)
    assert manifest["archive_source_sha256"] == digest(ROOT / cohort["october_archives"])
    assert manifest["alpha_snapshot_sha256"] == digest(ROOT / cohort["snapshot"])
    records = {(r["symbol"], r["month"]): r for r in manifest["archives"]}
    roster = [x["symbol"] for x in manifest["selection"]["roster"]]
    window = plan["validation_window"]
    yield "march", month_inputs(args.march_cache, roster, window, records), window, None
    previous = read(VOLUME / "inputs.json")
    volumes = read(VOLUME / "plan.json")["windows"]
    records = {(r["symbol"], r["month"]): r for r in previous["archives"]}
    for name, window in volumes.items():
        roster = [x["symbol"] for x in previous["windows"][name]["roster"]]
        yield name, month_inputs(args.april_may_cache, roster, window, records), window, None
    jp = read(PRELAUNCH / "plan.json")
    yield "june", june_inputs(jp, args.june_cache), jp["validation_window"], None
    nov = read(NOVEMBER / "plan.json")
    frozen = json.loads(gzip.decompress((NOVEMBER / "ledgers.json.gz").read_bytes()))
    yield ("november", load_inputs(nov, args.october_cache, args.daily_cache),
           {"evaluation_utc": nov["evaluation_window_utc"]}, frozen)


def gate(summary, details, plan):
    portfolios = summary["summaries"]
    stress = portfolios["early_exit/double_cost"]
    band = resampling([details["paired_stress"]], [plan["validation_window"]], plan["bootstrap"])
    if band is not None:
        band["positive_delta_pct_95pct"] = band.pop("win_rate_pct_95pct")
    checks = {"positive_base": portfolios["early_exit/base"]["return_pct"] > 0,
              "positive_doubled": stress["return_pct"] > 0,
              "improves_doubled_return": stress["return_pct"] > portfolios["baseline/double_cost"]["return_pct"],
              "at_least_20_changed_matched": summary["stress_attribution"]["changed_matched_fills"] >= 20,
              "positive_paired_lower_bound": band is not None and band["mean_r_95pct"][0] > 0}
    return {"passes": all(checks.values()), "checks": checks, "paired_delta_R_resampling": band}


def run(args):
    plan_path = HERE / "plan.json"
    plan, nov = read(plan_path), read(NOVEMBER / "plan.json")
    cfg, signals = ROOT / nov["execution_plan"], ROOT / nov["signal_plan"]
    config, signal_config = read(cfg), read(signals)
    assert plan["purge_minutes"] * 60_000 == (config["max_wait_hours"] + config["max_hold_hours"]) * H + Q
    results, details = {}, {}
    for name, raw, window, frozen in inputs(args, plan):
        results[name], details[name] = run_window(raw, window, plan, config, signal_config, frozen)
        print(name, {k: (v["trades"], round(v["return_pct"], 4)) for k, v in results[name]["summaries"].items()},
              results[name]["stress_attribution"], flush=True)
    old_volume = json.loads(gzip.decompress((VOLUME / "ledgers.json.gz").read_bytes()))
    old_prelaunch = json.loads(gzip.decompress((PRELAUNCH / "ledgers.json.gz").read_bytes()))
    for name in ("april", "may", "june", "november"):
        old = old_volume[name] if name in ("april", "may") else old_prelaunch[name]
        for scenario in config["scenarios"]:
            key = f"baseline/{scenario['name']}"
            assert details[name]["portfolios"][key] == old["portfolios"][key]
    verdict = gate(results["march"], details["march"], plan)
    output = {
        "engine_code_revision": code_revision(), "plan_sha256": digest(plan_path),
        "script_sha256": digest(Path(__file__)), "march_inputs_sha256": digest(HERE / "march_inputs.json"),
        "prior_volume_results_sha256": digest(VOLUME / "results.json"),
        "prior_prelaunch_results_sha256": digest(PRELAUNCH / "results.json"),
        "prior_signal_plan_sha256": digest(signals), "prior_execution_plan_sha256": digest(cfg),
        "diagnostic_baselines_exact": True, "windows": results, "march_gate": verdict,
    }
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", output)
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0,
    ))
    print(verdict, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("march", "april-may", "june", "october", "daily"):
        parser.add_argument(f"--{name}-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
