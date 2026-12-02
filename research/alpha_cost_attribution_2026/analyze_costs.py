"""Replay the fixed direct strategy and attribute its modeled execution costs."""
from __future__ import annotations

import argparse
from collections import defaultdict
import gzip
from itertools import chain
import json
import math
from pathlib import Path
from statistics import mean, median
import sys

HERE = Path(__file__).resolve().parent
REENTRY = HERE.parent / "alpha_stop_reentry_2026"
sys.path.insert(0, str(HERE.parent / "alpha_reentry_confirmation_2026"))
from followup_depth import PRELAUNCH, fresh_inputs
from replay_reentry import (H, MODEL, NOVEMBER, ROOT, digest, evaluate, execution_paths, frozen_inputs,
                            hourly_from_quarters, millis, parent_key, parent_signals, read, resampling, summarize, write)
from replay import load_inputs
from trade_costs import price_costs


def unpack(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def decompose(trade, path, fee, slippage):
    x = path["execution"]
    assert trade["side"] == path["side"] == "多"
    assert trade["reason"] == x["reason"] and trade["entry_ts"] == x["fill_ts"] and trade["exit_ts"] == x["exit_ts_max"]
    notional = trade["notional"]
    costs = price_costs(x["fill_price"], x["exit_price"], trade["side"], fee, slippage)
    assert costs["entry_fill"] == trade["entry_fill"]
    raw = x["exit_price"] / x["fill_price"] - 1
    executed = costs["exit_fill"] / costs["entry_fill"] - 1
    gross = notional * raw
    slip_drag = notional * (raw - executed)
    fees = notional * costs["fees_pct_of_entry_notional"] / 100
    net = trade["pnl"]
    assert math.isclose(net, gross - slip_drag - fees, rel_tol=1e-12, abs_tol=1e-9)
    return {"symbol": trade["symbol"], "signal_ts": trade["signal_ts"], "entry_ts": trade["entry_ts"],
            "exit_reason": x["reason"], "first_hour_initial_stop": x["reason"] == "stop" and
            trade["exit_ts"] <= trade["entry_ts"] + H, "notional": notional, "raw_entry": x["fill_price"],
            "raw_exit": x["exit_price"], "raw_price_return_pct": 100 * raw,
            "net_price_return_pct": trade["net_before_funding_pct"], "gross_price_pnl": gross,
            "slippage_drag": slip_drag, "fees": fees, "net_pnl": net}


def amounts(rows):
    return {"fills": len(rows), **{k: sum(r[k] for r in rows)
                                  for k in ("notional", "gross_price_pnl", "slippage_drag", "fees", "net_pnl")}}


def attribution(rows):
    result = amounts(rows)
    assert math.isclose(result["net_pnl"], result["gross_price_pnl"] - result["slippage_drag"] - result["fees"], abs_tol=1e-7)
    by_exit, by_symbol = defaultdict(list), defaultdict(list)
    for r in rows:
        by_exit["first_hour_initial_stop" if r["first_hour_initial_stop"] else r["exit_reason"]].append(r)
        by_symbol[r["symbol"]].append(r)
    gross_symbol = {s: sum(r["gross_price_pnl"] for r in rows) for s, rows in by_symbol.items()}
    exclusions = {s: result["gross_price_pnl"] - pnl for s, pnl in gross_symbol.items()}
    lowest = min(exclusions, key=exclusions.get) if exclusions else None
    return {**result, "gross_winners": sum(r["gross_price_pnl"] > 0 for r in rows),
            "net_winners": sum(r["net_pnl"] > 0 for r in rows),
            "gross_winners_no_longer_positive": sum(r["gross_price_pnl"] > 0 >= r["net_pnl"] for r in rows),
            "mean_raw_price_return_pct": mean(r["raw_price_return_pct"] for r in rows) if rows else None,
            "median_raw_price_return_pct": median(r["raw_price_return_pct"] for r in rows) if rows else None,
            "by_exit": {k: amounts(v) for k, v in sorted(by_exit.items())},
            "gross_leave_one_symbol_out": {"symbols": len(exclusions), "positive_exclusions": sum(v > 0 for v in exclusions.values()),
                                           "worst_gross_pnl": exclusions.get(lowest), "excluded_symbol": lowest}}


def window_replay(raw, window, plan, config, signal_config, original_plan, frozen=None):
    start, end = map(millis, window["evaluation_utc"])
    if frozen is None:
        hourly = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
        parents = parent_signals(raw, hourly, start, end, signal_config, original_plan["purge_minutes"] * 60_000)
        paths, _ = execution_paths(parents, raw, hourly, end, {**config, "models": [MODEL]},
                                   signal_config["liquidity_min_quote_24h"])
    else:
        parents, paths = frozen["parents"], [p for p in frozen["paths"] if p["model"] == MODEL]
    series = {s: {bar[0]: bar for bar in bars} for s, bars in raw.items()}
    index = {parent_key(p): p for p in paths}
    assert len(index) == len(paths)
    ports, fixed = {}, {}
    for label, costs in plan["scenarios"].items():
        fee, slip = costs["fee_pct"], costs["slippage_pct"]
        portfolio = evaluate(paths, series, start, end, config["portfolio"], fee, slip)
        if not portfolio["valid"]:
            raise ValueError(f"Invalid portfolio {label}: {portfolio['failures']}")
        ports[label] = portfolio
        if label in ("base", "double_cost"):
            fixed[label] = [decompose(t, index[parent_key(t)], fee, slip) for t in portfolio["ledger"]]
            assert math.isclose(sum(t["net_pnl"] for t in fixed[label]), portfolio["final_equity"] -
                                config["portfolio"]["initial_equity"], abs_tol=1e-7)
    return ({"parent_signals": len(parents), "paths": len(paths), "portfolios": {k: summarize(v) for k, v in ports.items()},
             "fixed_notional": {k: attribution(v) for k, v in fixed.items()}}, {"portfolios": ports, "fixed": fixed})


def run(args):
    plan_path = HERE / "plan.json"
    plan, original = read(plan_path), read(REENTRY / "plan.json")
    nov = read(NOVEMBER / "plan.json")
    cfg, signals = ROOT / nov["execution_plan"], ROOT / nov["signal_plan"]
    config, signal_config = read(cfg), read(signals)
    assert all({k: c[k] for k in ("fee_pct", "slippage_pct")} == plan["scenarios"][c["name"]] for c in config["scenarios"])
    assert config["max_hold_hours"] == 6 and config["stop_multiple"] == 2 and config["trail_multiple"] == 3
    prior_paths = [d / "ledgers.json.gz" for d in (REENTRY, PRELAUNCH, NOVEMBER)]
    reentry, prelaunch, november = map(unpack, prior_paths)
    november_raw = load_inputs(nov, args.autumn_cache, args.november_cache)
    november_window = {"evaluation_utc": nov["evaluation_window_utc"]}
    inputs = chain(frozen_inputs(args, original), fresh_inputs(args), [("november", november_window, november_raw)])
    summaries, details, windows = {}, {}, {}
    for name, window, raw in inputs:
        frozen = november if name == "november" else None
        summary, detail = window_replay(raw, window, plan, config, signal_config, original, frozen)
        for cost in ("base", "double_cost"):
            if name in reentry:
                old = reentry[name][cost]["baseline"]
            elif frozen:
                old = frozen["portfolios"][f"{MODEL}/{cost}"]
            else:
                old = prelaunch[name]["portfolios"][f"baseline/{cost}"]
            assert detail["portfolios"][cost]["ledger"] == old["ledger"]
        summaries[name], details[name], windows[name] = summary, detail, window
        print(name, {k: (p["trades"], round(p["return_pct"], 4)) for k, p in summary["portfolios"].items()}, flush=True)
    main = sorted(set(windows) - {"november"}, key=lambda n: windows[n]["evaluation_utc"][0])
    assert len(main) == 10
    initial = config["portfolio"]["initial_equity"]
    risk = initial * config["portfolio"]["risk_fraction"]
    pooled = {}
    for label in plan["scenarios"]:
        portfolios = [details[n]["portfolios"][label] for n in main]
        scaled = [[{"entry_ts": t["entry_ts"], "R": t["pnl"] / risk} for t in p["ledger"]] for p in portfolios]
        band = resampling(scaled, [windows[n] for n in main], plan["bootstrap"])
        pooled[label] = {"positive_windows": sum(p["return_pct"] > 0 for p in portfolios),
                         "mean_window_return_pct": mean(p["return_pct"] for p in portfolios),
                         "total_net_pnl_independent_windows": sum(p["final_equity"] - initial for p in portfolios),
                         "total_fills": sum(p["trades"] for p in portfolios), "two_day_fill_pnl_in_initial_risk": band}
        if label in ("base", "double_cost"):
            pooled[label]["fixed_notional"] = attribution([r for n in main for r in details[n]["fixed"][label]])
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", {"plan_sha256": digest(plan_path), "script_sha256": digest(Path(__file__)),
          "source_ledger_sha256": {p.parent.name: digest(p) for p in prior_paths}, "signal_plan_sha256": digest(signals),
          "execution_plan_sha256": digest(cfg), "evaluator_sha256": digest(ROOT / "research/short_term_2026/study.py"),
          "prior_baseline_ledgers_matched": 2 * len(windows), "main_windows": main, "windows": windows,
          "results": summaries, "pooled": pooled})
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
    print("Pooled", {k: {j: v for j, v in row.items() if j != "fixed_notional"} for k, row in pooled.items()}, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "june", "july", "august", "autumn", "november"):
        parser.add_argument(f"--{name}-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
