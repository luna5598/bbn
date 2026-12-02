"""Validate the original volume gate and replay exclusions with fresh cash paths."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PRELAUNCH = ROOT / "research/alpha_prelaunch_2026"
sys.path.insert(0, str(PRELAUNCH))
from replay_prelaunch import (DAY, H, Q, MODEL, NOVEMBER, code_revision, digest, evaluate,
                              execution_paths, hourly_from_quarters, june_inputs, millis,
                              month_inputs, opportunities, parent_signals, read, resampling,
                              volume_ratios, write)

JUNE_EXCLUDED = ("INUSDT", "MAGMAUSDT", "UBUSDT")


def summarize(portfolio):
    return {**{k: v for k, v in portfolio.items() if k not in ("ledger", "equity_curve")},
            "entry_days": len({r["entry_ts"] // DAY for r in portfolio["ledger"]})}


def run_window(raw, window, plan, config, signal_config, *, leave_one=False, exclude_group=()):
    start, end = map(millis, window["evaluation_utc"])
    hours = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
    parents = parent_signals(raw, hours, start, end, signal_config, plan["purge_minutes"] * 60_000)
    paths, _ = execution_paths(parents, raw, hours, end, {**config, "models": [MODEL]},
                               signal_config["liquidity_min_quote_24h"])
    series = {s: {b[0]: b for b in bars} for s, bars in raw.items()}
    decisions, admitted = [], []
    for event in paths:
        assert event["decision_ts"] == event["signal_ts"] and event["entry_ts"] == event["signal_ts"] + Q
        interval = {"15m": Q, "1h": H}[event["impulse_period"]]
        cutoff = (event["signal_ts"] // interval - 1) * interval
        ratios = volume_ratios(series[event["symbol"]], cutoff)
        passes = ratios is not None and all(x > 1 for x in ratios)
        decisions.append({"symbol": event["symbol"], "signal_ts": event["signal_ts"],
                          "impulse_period": event["impulse_period"], "cutoff_ts": cutoff,
                          "volume_ratios": ratios, "passes": passes})
        if passes:
            admitted.append(event)

    def portfolio(events, scenario):
        result = evaluate(events, series, start, end, config["portfolio"],
                          scenario["fee_pct"], scenario["slippage_pct"])
        if not result["valid"]:
            raise ValueError(f"Incomplete portfolio: {result['failures']}")
        return result

    groups = {"baseline": paths, "volume_only": admitted}
    if exclude_group:
        groups["exclude_june_top_three"] = [event for event in admitted if event["symbol"] not in exclude_group]
    portfolios = {}
    for arm, events in groups.items():
        for scenario in config["scenarios"]:
            portfolios[f"{arm}/{scenario['name']}"] = portfolio(events, scenario)
    stress = next(scenario for scenario in config["scenarios"] if scenario["name"] == "double_cost")
    exclusions = {}
    if leave_one:
        for symbol in sorted(raw):
            result = portfolio([e for e in admitted if e["symbol"] != symbol], stress)
            assert all(trade["symbol"] != symbol for trade in result["ledger"])
            exclusions[symbol] = {k: result[k] for k in ("return_pct", "trades", "mean_R", "win_rate_pct")}
    labels = opportunities(parents, series, portfolios)
    counts = Counter(arm for label in labels for arm in label["base_fills"])
    summary = {
        "symbols": len(raw), "quarters_with_warmup": sum(map(len, raw.values())),
        "parent_signals": len(parents), "paths": len(paths), "volume_admitted_paths": len(admitted),
        "unknown_volume": sum(d["volume_ratios"] is None for d in decisions),
        "summaries": {k: summarize(p) for k, p in portfolios.items()},
        "large_move_labels": len(labels), "large_move_base_fills": dict(counts),
        "leave_one_symbol_doubled": exclusions,
    }
    if exclusions:
        worst = min(exclusions, key=lambda s: exclusions[s]["return_pct"])
        summary["leave_one_summary"] = {
            "positive_runs": sum(p["return_pct"] > 0 for p in exclusions.values()),
            "runs": len(exclusions), "worst_exclusion": worst,
            "worst_return_pct": exclusions[worst]["return_pct"],
        }
    return summary, {"decisions": decisions, "portfolios": portfolios, "large_moves": labels}


def review(windows, summaries, details, bootstrap):
    checks = {}
    for name in windows:
        s = summaries[name]
        base, stress = s["summaries"]["volume_only/base"], s["summaries"]["volume_only/double_cost"]
        loo = s["leave_one_summary"]
        checks[name] = {
            "positive_base": base["return_pct"] > 0, "positive_doubled": stress["return_pct"] > 0,
            "at_least_40_doubled_trades": stress["trades"] >= 40,
            "at_least_12_entry_days": stress["entry_days"] >= 12,
            "all_exclusion_reruns_positive": loo["positive_runs"] == loo["runs"],
        }
    band = resampling([details[name]["portfolios"]["volume_only/double_cost"]["ledger"] for name in windows],
                      list(windows.values()), bootstrap)
    interval_passes = band is not None and band["mean_r_95pct"][0] > 0
    return {"passes": interval_passes and all(all(v.values()) for v in checks.values()),
            "per_window_checks": checks, "positive_pooled_lower_bound": interval_passes,
            "pooled_two_day_resampling": band}


def run(args):
    plan_path = HERE / "plan.json"
    plan = read(plan_path)
    nov = read(NOVEMBER / "plan.json")
    config_path, signal_path = ROOT / nov["execution_plan"], ROOT / nov["signal_plan"]
    config, signal_config = read(config_path), read(signal_path)
    manifest_path = HERE / "inputs.json"
    manifest = read(manifest_path)
    assert manifest["plan_sha256"] == digest(plan_path)
    assert manifest["archive_source_sha256"] == digest(ROOT / nov["cohort"]["october_archives"])
    assert manifest["alpha_snapshot_sha256"] == digest(ROOT / nov["cohort"]["snapshot"])
    assert plan["purge_minutes"] * 60_000 == (config["max_wait_hours"] + config["max_hold_hours"]) * H + Q
    records = {(r["symbol"], r["month"]): r for r in manifest["archives"]}
    summaries, details = {}, {}
    for name, window in plan["windows"].items():
        roster = [row["symbol"] for row in manifest["windows"][name]["roster"]]
        raw = month_inputs(args.monthly_cache, roster, window, records)
        summaries[name], details[name] = run_window(raw, window, plan, config, signal_config, leave_one=True)
        print(name, {k: (v["trades"], round(v["return_pct"], 4)) for k, v in summaries[name]["summaries"].items()},
              summaries[name]["leave_one_summary"], flush=True)
    gate = review(plan["windows"], summaries, details, plan["bootstrap"])
    prelaunch_plan = read(PRELAUNCH / "plan.json")
    june, june_detail = run_window(june_inputs(prelaunch_plan, args.june_cache),
                                   prelaunch_plan["validation_window"], plan, config, signal_config,
                                   exclude_group=JUNE_EXCLUDED)
    old = json.loads(gzip.decompress((PRELAUNCH / "ledgers.json.gz").read_bytes()))["june"]["portfolios"]
    for arm in ("baseline", "volume_only"):
        for scenario in config["scenarios"]:
            key = f"{arm}/{scenario['name']}"
            assert june_detail["portfolios"][key] == old[key]
    summaries["june_diagnostic"], details["june_diagnostic"] = june, june_detail
    result = {
        "engine_code_revision": code_revision(), "plan_sha256": digest(plan_path),
        "script_sha256": digest(Path(__file__)), "archive_manifest_sha256": digest(manifest_path),
        "prior_june_results_sha256": digest(PRELAUNCH / "results.json"),
        "signal_plan_sha256": digest(signal_path), "execution_plan_sha256": digest(config_path),
        "windows": summaries, "review_gate": gate, "june_exclusions": JUNE_EXCLUDED,
        "june_original_baseline_and_volume_exact": True,
    }
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", result)
    raw_details = json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode()
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(raw_details, mtime=0))
    print("June rerun", {k: (v["trades"], round(v["return_pct"], 4)) for k, v in june["summaries"].items()},
          flush=True)
    print(gate, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monthly-cache", type=Path, required=True)
    parser.add_argument("--june-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
