"""Paired replay of direct entries with a fixed impulse-candle close filter."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
NOVEMBER = ROOT / "research/november_holdout_2026"
MODEL = "quarter_atr_direct_6h"
sys.path.insert(0, str(NOVEMBER))
from replay import (Q, H, code_revision, evaluate, execution_paths, historical_identity,
                    hourly_from_quarters, load_inputs, load_month, millis, opportunities, parent_signals)
from prepare_data import digest, read, write


def load_july(plan, cache):
    manifest = read(HERE / "july_inputs.json")
    assert manifest["plan_sha256"] == digest(HERE / "plan.json")
    source = read(NOVEMBER / "plan.json")["cohort"]
    assert manifest["alpha_snapshot_sha256"] == digest(ROOT / source["snapshot"])
    assert manifest["symbol_source_sha256"] == digest(ROOT / source["october_archives"])
    records = {r["symbol"]: r for r in manifest["archives"]}
    begin = millis(plan["july_window"]["selection_utc"][0])
    end = millis(plan["july_window"]["evaluation_utc"][1])
    expected = list(range(begin, end, Q))
    raw = {}
    for item in manifest["cohort"]:
        symbol = item["symbol"]
        bars = load_month(cache, records[symbol])
        if [b[0] for b in bars] != expected:
            absent = len(set(expected) - {b[0] for b in bars})
            raise ValueError(f"Frozen July roster has incomplete history: {symbol}, {absent} quarters")
        raw[symbol] = bars
    return raw


def impulse_close_location(event, series, hour_index):
    ts = event["signal_ts"]
    symbol = event["symbol"]
    period = event["impulse_period"]
    if period == "15m":
        step, index = Q, series[symbol]
    elif period == "1h":
        step, index = H, hour_index[symbol]
    else:
        raise ValueError(f"Unknown impulse period {period}")
    opened = (ts // step - 1) * step
    bar = index[opened]
    assert bar[0] == opened and bar[6] + 1 == opened + step <= ts
    high, low, close = bar[2:5]
    return opened, (close - low) / (high - low) if high > low else None


def key(row):
    return row["symbol"], row["signal_ts"]


def compare(raw, parents, paths, start, end, config, minimum):
    series = {symbol: {b[0]: b for b in bars} for symbol, bars in raw.items()}
    hourly = {symbol: {b[0]: b for b in hourly_from_quarters(bars)}
              for symbol, bars in raw.items()}
    decisions = []
    admitted = []
    rejected = set()
    for event in paths:
        assert event["model"] == MODEL
        assert event["decision_ts"] == event["signal_ts"] and event["entry_ts"] == event["decision_ts"] + Q
        opened, location = impulse_close_location(event, series, hourly)
        passes = location is not None and location >= minimum
        decisions.append({"symbol": event["symbol"], "signal_ts": event["signal_ts"],
                          "period": event["impulse_period"], "impulse_open_ts": opened,
                          "close_location": location, "passes": passes})
        if passes:
            admitted.append(event)
        else:
            rejected.add(key(event))

    portfolios = {}
    diagnostics = {}
    for scenario in config["scenarios"]:
        name = scenario["name"]
        fee, slip = scenario["fee_pct"], scenario["slippage_pct"]
        baseline = evaluate(paths, series, start, end, config["portfolio"], fee, slip)
        filtered = evaluate(admitted, series, start, end, config["portfolio"], fee, slip)
        if not baseline["valid"] or not filtered["valid"]:
            raise ValueError(f"Invalid portfolio: {name}, {baseline['failures']}, {filtered['failures']}")
        portfolios[f"baseline/{name}"] = baseline
        portfolios[f"close_strength/{name}"] = filtered
        baseline_fills = {key(row): row for row in baseline["ledger"]}
        filtered_fills = {key(row): row for row in filtered["ledger"]}
        skipped = [row for k, row in baseline_fills.items() if k in rejected]
        diagnostics[name] = {
            "baseline_fills_rejected_by_gate": len(skipped),
            "losing_baseline_fills_rejected": sum(r["pnl"] < 0 for r in skipped),
            "winning_baseline_fills_rejected": sum(r["pnl"] > 0 for r in skipped),
            "rejected_baseline_fixed_ledger_pnl": sum(r["pnl"] for r in skipped),
            "baseline_fills_lost_despite_gate_pass": len(set(baseline_fills) - set(filtered_fills) - rejected),
            "new_fills_after_portfolio_resizing": len(set(filtered_fills) - set(baseline_fills)),
        }
    labels = opportunities(parents, series, portfolios)
    baseline_big = {key(x) for x in labels if "baseline" in x["base_fills"]}
    filtered_big = {key(x) for x in labels if "close_strength" in x["base_fills"]}
    retained = len(baseline_big & filtered_big)
    sums = {name: {k: v for k, v in p.items() if k not in ("ledger", "equity_curve")}
            for name, p in portfolios.items()}
    out = {
        "symbols": len(raw), "quarters": sum(map(len, raw.values())),
        "parent_signals": len(parents), "direct_paths": len(paths), "admitted_paths": len(admitted),
        "decision_periods": dict(Counter(f"{x['period']}/{x['passes']}" for x in decisions)),
        "summaries": sums, "trade_attribution": diagnostics,
        "large_move_labels": len(labels), "baseline_large_move_fills": len(baseline_big),
        "filtered_large_move_fills": len(filtered_big), "retained_baseline_large_move_fills": retained,
        "retained_fraction": retained / len(baseline_big) if baseline_big else None,
    }
    return out, {"decisions": decisions, "portfolios": portfolios, "large_moves": labels}


def november(plan, config, october_cache, daily_cache):
    frozen = read(NOVEMBER / "plan.json")
    raw = load_inputs(frozen, october_cache, daily_cache)
    previous = json.loads(gzip.decompress((NOVEMBER / "ledgers.json.gz").read_bytes()))
    paths = [e for e in previous["paths"] if e["model"] == MODEL]
    start, end = map(millis, frozen["evaluation_window_utc"])
    comparison = compare(raw, previous["parents"], paths, start, end, config,
                         plan["filter"]["minimum_close_location"])
    for scenario in config["scenarios"]:
        name = scenario["name"]
        assert comparison[1]["portfolios"][f"baseline/{name}"] == previous["portfolios"][f"{MODEL}/{name}"]
    return comparison


def july(plan, config, signal_config, cache):
    raw = load_july(plan, cache)
    hours = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
    window = plan["july_window"]
    start, end = map(millis, window["evaluation_utc"])
    parents = parent_signals(raw, hours, start, end, signal_config, window["purge_minutes"] * 60_000)
    paths, _ = execution_paths(parents, raw, hours, end, {**config, "models": [MODEL]},
                               signal_config["liquidity_min_quote_24h"])
    return compare(raw, parents, paths, start, end, config, plan["filter"]["minimum_close_location"])


def run(args):
    plan = read(HERE / "plan.json")
    frozen = read(NOVEMBER / "plan.json")
    config_path = ROOT / frozen["execution_plan"]
    signals_path = ROOT / frozen["signal_plan"]
    config = read(config_path)
    nov, nov_details = november(plan, config, args.october_cache, args.daily_cache)
    jul, jul_details = july(plan, config, read(signals_path), args.july_cache)
    returns = {k: v["return_pct"] for k, v in jul["summaries"].items()}
    criteria = {
        "beats_baseline_base": returns["close_strength/base"] > returns["baseline/base"],
        "beats_baseline_double": returns["close_strength/double_cost"] > returns["baseline/double_cost"],
        "positive_double": returns["close_strength/double_cost"] > 0,
        "retains_80pct_large_move_fills": (jul["retained_fraction"] or 0) >= 0.8,
    }
    results = {
        "engine_code_revision": code_revision(), "plan_sha256": digest(HERE / "plan.json"),
        "july_inputs_sha256": digest(HERE / "july_inputs.json"),
        "november_archives_sha256": digest(NOVEMBER / "archives.json"),
        "november_ledger_sha256": digest(NOVEMBER / "ledgers.json.gz"),
        "replay_sha256": digest(Path(__file__)), "signal_plan_sha256": digest(signals_path),
        "execution_plan_sha256": digest(config_path), "november": nov, "july": jul,
        "july_review_gate": criteria, "passes_gate": all(criteria.values()),
    }
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", results)
    detailed = json.dumps({"november": nov_details, "july": jul_details},
                          ensure_ascii=False, separators=(",", ":")).encode()
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(detailed, mtime=0))
    for name, summary in (("November", nov), ("July", jul)):
        print(name, summary["parent_signals"], "parents", summary["admitted_paths"], "passed")
        for k, v in summary["summaries"].items():
            print(k, v["trades"], round(v["return_pct"], 4), flush=True)
        print("Large moves", summary["baseline_large_move_fills"], summary["filtered_large_move_fills"],
              "retained", summary["retained_baseline_large_move_fills"], flush=True)
    print("Research gate", criteria, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--october-cache", type=Path, required=True)
    parser.add_argument("--daily-cache", type=Path, required=True)
    parser.add_argument("--july-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
