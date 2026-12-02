"""Frozen exploratory entry comparison; never changes forward ledgers or rules."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
import gzip
import hashlib
from itertools import chain
import json
from pathlib import Path
from statistics import mean
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "alpha_chanlun_window_2026"))
from replay_window import (H, Q, REENTRY, ROOT, TH, classify_chanlun_standard,
                           digest, execution, fresh_inputs, frozen_inputs,
                           hourly_from_quarters, millis, quarter_atr, read)
from study import evaluate
from instrument_identity import historical_identity
from audit_alerts import assess, price_events_and_alert_outcomes, summarize

ARMS = ("point_only", "hour_up")
PLAN = HERE / "plan.json"
EXECUTION_PLAN = ROOT / "research/short_term_2026/plan.json"


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def observe_point(point, ts, close, high, atr, watermark, plan):
    """Consume an endpoint before admission; filtered points cannot be retried."""
    cfg = plan["signal"]
    if point.signal not in cfg["points"] or point.side != "多" or point.structure_ts is None:
        return watermark, None, "no_buy_point"
    endpoint = point.structure_ts
    if endpoint >= ts:
        raise ValueError("Structure endpoint is not from closed history")
    if watermark is not None and endpoint <= watermark:
        return watermark, None, "repeated_or_older_point"
    watermark = endpoint
    if ts - endpoint > cfg["max_structure_age_hours"] * H:
        return watermark, None, "stale_point"
    if close > high:
        return watermark, None, "already_above_prior_high"
    if point.stop is None or not 0 < point.stop < close:
        return watermark, None, "invalid_structural_stop"
    if atr is None or atr <= 0:
        return watermark, None, "invalid_atr"
    return watermark, {"signal_ts": ts, "decision_ts": ts, "point": point.signal,
                       "structure_ts": endpoint, "structure_age_minutes": (ts - endpoint) / 60000,
                       "structural_stop": point.stop, "signal_close": close,
                       "prior_high": high, "distance_to_high_atr": (high - close) / atr,
                       "atr": atr}, "candidate"


def hourly_direction(hours, starts, ts, cache, plan):
    boundary = ts // H * H
    if boundary not in cache:
        right = bisect_right(starts, boundary - H)
        recent = hours[max(0, right - plan["signal"]["history_bars"]):right]
        if not recent:
            cache[boundary] = "none"
        else:
            assert recent[-1][6] < boundary <= ts
            cache[boundary] = classify_chanlun_standard(
                recent, TH, interval_ms=H, as_of_ts=boundary).direction
    return cache[boundary]


def scan_symbol(symbol, bars, start, cutoff, plan):
    cfg = plan["signal"]
    starts = [b[0] for b in bars]
    assert starts == list(range(starts[0], starts[-1] + Q, Q)), symbol
    assert all(b[6] == b[0] + Q - 1 for b in bars), symbol
    hours = hourly_from_quarters(bars)
    hour_starts = [b[0] for b in hours]
    hour_cache, watermark = {}, None
    candidates, counts = [], Counter()
    for i, latest in enumerate(bars):
        ts = latest[0] + Q
        if ts > cutoff:
            break
        if i + 1 < cfg["minimum_closed_quarters"] or ts // 60000 % 60 not in cfg["scan_minutes"]:
            continue
        quote = sum(b[7] for b in bars[i - 95:i + 1])
        if quote < cfg["liquidity_min_quote_24h"] or not historical_identity(symbol, ts)["allowed"]:
            continue
        recent = bars[max(0, i + 1 - cfg["history_bars"]):i + 1]
        assert recent[-1][6] < ts
        point = classify_chanlun_standard(recent, TH, interval_ms=Q, as_of_ts=ts)
        high = max(b[2] for b in bars[i - 99:i - 3])
        assert bars[i - 99][0] == ts - 25 * H and bars[i - 4][0] == ts - H - Q
        atr = quarter_atr(bars, starts, ts)
        watermark, candidate, status = observe_point(point, ts, latest[4], high, atr, watermark, plan)
        if ts < start:
            continue
        counts["classified_scans"] += 1
        counts[status] += 1
        if candidate is not None:
            direction = hourly_direction(hours, hour_starts, ts, hour_cache, plan)
            candidates.append({**candidate, "symbol": symbol, "quote_24h": quote,
                               "hour_direction": direction})
            counts["hour_" + direction] += 1
    return candidates, dict(counts)


def select(candidates, arm):
    frames = defaultdict(list)
    for row in candidates:
        if arm == "point_only" or row["hour_direction"] == "up":
            frames[row["signal_ts"]].append(row)
    alerts, dropped = [], 0
    for ts, rows in sorted(frames.items()):
        ranked = sorted(rows, key=lambda r: (-r["quote_24h"], r["symbol"]))
        dropped += max(0, len(ranked) - 4)
        alerts.extend({**r, "order": i} for i, r in enumerate(ranked[:4]))
    return alerts, dropped


def filled_event_coverage(events, ledger):
    by_symbol = defaultdict(list)
    for trade in ledger:
        by_symbol[trade["symbol"]].append(trade)
    entered, early, held = 0, 0, 0
    for event in events:
        # Keep the established event reference-to-hit interval; an earlier entry
        # outside that interval is not silently added to this coverage measure.
        before = [t for t in by_symbol[event["symbol"]]
                  if event["reference_ts"] <= t["entry_ts"] <= event["first_hit_bar"]
                  and t["entry_fill"] < event["threshold"]]
        entered += bool(before)
        early += any(event["first_hit_bar"] - t["entry_ts"] >= H
                     and event["threshold"] / t["entry_fill"] - 1 >= .03 for t in before)
        held += any(t["exit_ts_min"] >= event["first_hit_bar"] + Q for t in before)
    return {"events": len(events), "accepted_entries_before_hit": entered,
            "early_accepted_entries": early, "held_entire_first_hit_bar": held}


def run_window(name, window, raw, plan, config):
    started = time.monotonic()
    start, end = map(millis, window["evaluation_utc"])
    purge = plan["execution"]["purge_minutes"] * 60000
    candidates, counts = [], Counter()
    for symbol, bars in sorted(raw.items()):
        rows, stats = scan_symbol(symbol, bars, start, end - purge, plan)
        candidates.extend(rows)
        counts.update(stats)
    selected = {arm: select(candidates, arm) for arm in ARMS}
    all_alerts = list(chain.from_iterable(pair[0] for pair in selected.values()))
    signal = plan["signal"]
    events, outcomes, eligible = price_events_and_alert_outcomes(raw, all_alerts, start, end, purge, signal)
    series = {s: {b[0]: b for b in bars} for s, bars in raw.items()}
    summaries, details = {}, {"candidates": candidates, "events": events, "arms": {}}
    for arm, (alerts, dropped) in selected.items():
        observation = assess(alerts, events, outcomes, start, ((end - purge) // (24 * H) + 1) * 24 * H)
        paths, rejected = [], Counter()
        for alert in alerts:
            path, status = execution(alert, {"decision_ts": alert["signal_ts"]}, series[alert["symbol"]],
                                     alert["atr"], end, signal)
            if path is not None:
                paths.append(path)
            else:
                rejected[status] += 1
        costs, ledgers = {}, {}
        for scenario in config["scenarios"]:
            portfolio = evaluate(paths, series, start, end, config["portfolio"],
                                 scenario["fee_pct"], scenario["slippage_pct"])
            if not portfolio["valid"]:
                raise ValueError((name, arm, scenario["name"], portfolio["failures"]))
            ledger = portfolio["ledger"]
            costs[scenario["name"]] = {k: v for k, v in portfolio.items() if k not in ("ledger", "equity_curve")}
            costs[scenario["name"]]["event_coverage"] = filled_event_coverage(events, ledger)
            ledgers[scenario["name"]] = ledger
        summaries[arm] = {"observation": summarize(observation["alerts"], observation["events"], observation["daily_counts"]), "rank_rejections": dropped,
                          "execution_rejections": dict(rejected), "costs": costs}
        details["arms"][arm] = {"alerts": observation["alerts"], "paths": paths, "ledgers": ledgers}
    source_sha = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return name, {"evaluation_utc": window["evaluation_utc"], "roster": sorted(raw),
                  "source_rows_sha256": source_sha, "source_rows": sum(map(len, raw.values())),
                  "eligible_symbol_scans": eligible, "scan_counts": dict(counts), "arms": summaries}, details, time.monotonic() - started


def pooled(names, windows, details, arm):
    rows = [t for name in names for t in details[name]["arms"][arm]["ledgers"]["double_cost"]]
    by_symbol = defaultdict(list)
    for row in rows:
        by_symbol[row["symbol"]].append(row["R"])
    best = max(by_symbol, key=lambda s: sum(by_symbol[s])) if by_symbol else None
    others = [r["R"] for r in rows if r["symbol"] != best]
    obs = [windows[n]["arms"][arm]["observation"] for n in names]
    event_count = sum(o["events"] for o in obs)
    return {"trades": len(rows), "symbols": len(by_symbol), "mean_R": mean(t["R"] for t in rows) if rows else None,
            "positive_windows": sum(windows[n]["arms"][arm]["costs"]["double_cost"]["return_pct"] > 0 for n in names),
            "positive_trades": sum(t["R"] > 0 for t in rows), "best_symbol_by_total_R": best,
            "mean_R_excluding_best_symbol": mean(others) if others else None,
            "by_symbol": {s: {"trades": len(rs), "mean_R": mean(rs), "sum_R": sum(rs)} for s, rs in sorted(by_symbol.items())},
            "alerts": sum(o["alerts"] for o in obs), "hits": sum(o["alert_hits"] for o in obs),
            "unknown_outcomes": sum(o["unobserved_alerts"] for o in obs), "events": event_count,
            "captured_events": sum(o["captured_events"] for o in obs), "early_events": sum(o["early_events"] for o in obs),
            "early_event_fraction": sum(o["early_events"] for o in obs) / event_count if event_count else None,
            "accepted_event_coverage": {k: sum(windows[n]["arms"][arm]["costs"]["double_cost"]["event_coverage"][k] for n in names)
                                        for k in ("accepted_entries_before_hit", "early_accepted_entries", "held_entire_first_hit_bar")}}


def screening(plan, groups):
    rule = plan["review"]
    candidate = groups["comparison"][rule["arm"]]
    checks = {"enough_trades": candidate["trades"] >= rule["minimum_comparison_trades"],
              "enough_symbols": candidate["symbols"] >= rule["minimum_comparison_symbols"],
              "positive_windows": candidate["positive_windows"] >= rule["minimum_positive_comparison_windows"],
              "positive_context": (groups["context"][rule["arm"]]["mean_R"] or 0) > 0,
              "stress_mean_R": (candidate["mean_R"] or 0) >= rule["minimum_double_cost_mean_r"],
              "not_one_symbol": (candidate["mean_R_excluding_best_symbol"] or 0) > 0,
              "early_coverage": (candidate["early_event_fraction"] or 0) >= rule["minimum_comparison_early_event_fraction"]}
    return {"passes": all(checks.values()), "checks": checks, "promotion": "none"}


def input_args(root):
    names = {"january": "nov09_january_retest", "february": "nov09_alpha_latency_5m/february",
             "march": "nov09_march_early_exit", "april_may": "nov09_april_may_volume",
             "june": "nov09_june_prelaunch", "july": "nov09_july_close_strength",
             "august": "nov09_august_breadth", "autumn": "alpha_execution_archives"}
    return argparse.Namespace(**{k + "_cache": root / v for k, v in names.items()})


def code_manifest():
    # Pin every locally imported dependency, including classifier and loaders.
    paths = {Path(m.__file__).resolve() for m in list(sys.modules.values()) if getattr(m, "__file__", None)
             and str(Path(m.__file__).resolve()).startswith(str(ROOT) + "/")
             and str(m.__file__).endswith(".py")}
    paths.update((PLAN, EXECUTION_PLAN))
    return {str(p.relative_to(ROOT)): digest(p) for p in sorted(paths)}


def run(args):
    plan, config = read(PLAN), read(EXECUTION_PLAN)
    frozen_hashes = code_manifest()
    expected = plan["windows"]["context"] + plan["windows"]["comparison"]
    windows, details = {}, {}
    args.output.mkdir(parents=True, exist_ok=True)
    # Persist the declared protocol and hash before any outcome evaluation.
    dump(args.output / "protocol.json", {"plan": plan, "code_sha256": frozen_hashes})
    data_args = input_args(args.cache_root)
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = []
        for name, window, raw in chain(frozen_inputs(data_args, read(REENTRY / "plan.json")), fresh_inputs(data_args)):
            assert name in expected
            print(f"loaded {name}: {len(raw)} symbols, {sum(map(len, raw.values()))} quarters", flush=True)
            futures.append(pool.submit(run_window, name, window, raw, plan, config))
        for future in as_completed(futures):
            name, result, ledger, seconds = future.result()
            windows[name], details[name] = result, ledger
            print(name, {arm: (result["arms"][arm]["costs"]["double_cost"]["trades"],
                               result["arms"][arm]["costs"]["double_cost"]["mean_R"]) for arm in ARMS},
                  f"seconds={seconds:.1f}", flush=True)
            dump(args.output / (name + ".json"), result)
    assert set(windows) == set(expected)
    assert code_manifest() == frozen_hashes, "Dependencies changed during evaluation"
    windows = {name: windows[name] for name in expected}
    details = {name: details[name] for name in expected}
    groups = {group: {arm: pooled(names, windows, details, arm) for arm in ARMS}
              for group, names in plan["windows"].items()}
    output = {"plan_sha256": digest(PLAN), "code_sha256": frozen_hashes, "windows": windows,
              "groups": groups, "review": screening(plan, groups), "actual_funding_included": False}
    dump(args.output / "results.json", output)
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(), mtime=0))
    print(json.dumps({"review": output["review"], "output": str(args.output)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    parser.add_argument("--workers", type=int, default=4)
    run(parser.parse_args())
