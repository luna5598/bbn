"""Evaluate one breakout reclaim after a realized early initial stop."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
import gzip
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
EARLY = ROOT / "research/alpha_early_exit_2026"
RETEST = ROOT / "research/alpha_breakout_retest_2026"
LATENCY = ROOT / "research/alpha_stop_diagnosis_2026"
BREADTH = ROOT / "research/alpha_breadth_2026"
CLOSE_STRENGTH = ROOT / "research/close_strength_2026"
ARCHIVES = ROOT / "research/alpha_execution_2026/results.json"
sys.path.insert(0, str(EARLY))
from replay_exit import (H, Q, MODEL, NOVEMBER, VOLUME, breakout_level, code_revision, digest, evaluate,
                         execution_paths, hourly_from_quarters, millis, month_inputs, opportunities,
                         parent_key, parent_signals, read, resampling, summarize, write)
from baseline_execution import simulate_next_open
from instrument_identity import historical_identity


def early_stop(path):
    execution = path["execution"]
    return execution["reason"] == "stop" and execution["exit_ts_max"] <= path["entry_ts"] + H


def first_reclaim(bars, stop_ts, stop_price, level, last_close):
    below = stop_price <= level
    for t in range(stop_ts, last_close, Q):
        if t + Q > last_close:
            break
        row = bars.get(t)
        if row is None:
            return None, "confirmation_gap"
        assert row[6] + 1 == t + Q
        if row[4] <= level:
            below = True
        elif below:
            return t + Q, "confirmed"
    return None, "not_reclaimed" if below else "never_below"


def retry_order(path, bars, level, end, wait, liquidity_min, priority):
    symbol, ts = parent_key(path)
    entry = path["entry_ts"]
    execution = path["execution"]
    stopped = execution["exit_ts_max"]
    boundary = historical_identity(symbol, entry).get("next_announced_boundary")
    deadline = min(end, entry + 6 * H, boundary["settlement_ts"] if boundary else end)
    decision, status = first_reclaim(bars, stopped, execution["exit_price"], level, min(stopped + wait, deadline))
    audit = {"symbol": symbol, "signal_ts": ts, "primary_entry_ts": entry, "primary_open": execution["fill_price"],
             "stop_latest_ts": stopped, "raw_stop_price": execution["exit_price"], "breakout_high": level,
             "deadline_ts": deadline, "decision_ts": decision, "status": status}
    if decision is None:
        return None, audit
    retry = decision + Q
    audit["retry_entry_ts"] = retry
    if retry + Q > deadline:
        return None, {**audit, "status": "outside_original_hold"}
    if not historical_identity(symbol, retry)["allowed"]:
        return None, {**audit, "status": "entry_disallowed"}
    if sum(bars[t][7] for t in range(decision - 96 * Q, decision, Q)) < liquidity_min:
        return None, {**audit, "status": "liquidity_rejected"}
    result = simulate_next_open(retry, [bars[t] for t in range(retry, deadline, Q) if t + Q <= deadline],
                                path["side"], path["stop_distance"], trail_distance=path["trail_distance"],
                                horizon_candles=(deadline - retry) // Q, as_of_ts=deadline)
    audit.update({"status": "order_planned", "retry_open": result.fill_price, "path_reason": result.reason})
    return {**path, "decision_ts": decision, "entry_ts": retry, "order": priority + path["order"],
            "reentry": True, "execution": asdict(result)}, audit


def first_tail_after_stop(path, bars):
    entry = path["entry_ts"]
    opening = path["execution"]["fill_price"]
    first = next((t for t in range(entry, entry + 6 * H, Q) if 100 * (bars[t][2] / opening - 1) >= 10), None)
    return first if first is not None and first >= path["execution"]["exit_ts_max"] else None


def legs(ledger):
    primary, retry = {}, {}
    for row in ledger:
        target = primary if row["decision_ts"] == row["signal_ts"] else retry
        key = parent_key(row)
        assert key not in target
        target[key] = row
    assert retry.keys() <= primary.keys()
    return primary, retry


def tail_capture(key, retry, audits, series, tail_time):
    if key not in retry:
        return False, False
    filled = retry[key]
    first = tail_time[key]
    raw = series[key[0]][filled["entry_ts"]][1]
    ahead = filled["entry_ts"] <= first and 100 * (raw / audits[key]["primary_open"] - 1) < 10
    return ahead, ahead and filled["exit_ts_min"] >= first + Q


def compare_cost(base, candidate, audits, paths, series, labels, initial_risk):
    old, old_retry = legs(base["ledger"])
    new, retry = legs(candidate["ledger"])
    assert not old_retry and retry.keys() <= audits.keys()
    assert all(new[key]["reason"] == "stop" and new[key]["exit_ts"] == audits[key]["stop_latest_ts"] for key in retry)
    tail_times = {}
    base_stopped_tail, new_stopped_tail = set(), set()
    for key in old.keys() | new.keys():
        event = paths[key]
        if not early_stop(event) or key not in labels:
            continue
        first = first_tail_after_stop(event, series[key[0]])
        if first is not None:
            tail_times[key] = first
            if key in old:
                base_stopped_tail.add(key)
            if key in new:
                new_stopped_tail.add(key)
    ahead, covered = set(), set()
    for key in new_stopped_tail:
        got_ahead, held = tail_capture(key, retry, audits, series, tail_times)
        if got_ahead:
            ahead.add(key)
        if held:
            covered.add(key)
    episode_rows = []
    for key, path in paths.items():
        old_pnl = old.get(key, {}).get("pnl", 0.0)
        new_pnl = new.get(key, {}).get("pnl", 0.0)
        retry_pnl = retry.get(key, {}).get("pnl", 0.0)
        episode_rows.append({"symbol": key[0], "signal_ts": key[1], "entry_ts": path["entry_ts"],
                             "baseline_pnl": old_pnl, "candidate_primary_pnl": new_pnl, "retry_pnl": retry_pnl,
                             "R": (new_pnl + retry_pnl - old_pnl) / initial_risk})
    retry_pnl = sum(row["pnl"] for row in retry.values())
    primary_pnl = sum(row["pnl"] for row in new.values())
    first_of_retry = sum(new[key]["pnl"] for key in retry)
    coverage = [{**audits[key], "first_10pct_bar_open_ts": tail_times[key], "entered_ahead": key in ahead,
                 "covered_first_hit_bar": key in covered, "reentry_pnl": retry[key]["pnl"] if key in retry else None}
                for key in sorted(new_stopped_tail)]
    summary = {"baseline_primary_fills": len(old), "candidate_primary_fills": len(new),
               "baseline_primary_fills_displaced": len(old.keys() - new.keys()),
               "candidate_primary_fills_added": len(new.keys() - old.keys()),
               "reentries": len(retry), "repeat_initial_stops": sum(t["reason"] == "stop" for t in retry.values()),
               "positive_retries": sum(t["pnl"] > 0 for t in retry.values()),
               "positive_two_leg_episodes": sum(new[k]["pnl"] + t["pnl"] > 0 for k, t in retry.items()),
               "primary_pnl": primary_pnl, "retry_pnl": retry_pnl, "retry_episode_primary_pnl": first_of_retry,
               "retry_episode_combined_pnl": first_of_retry + retry_pnl,
               "baseline_large_move_primary_fills": len(old.keys() & labels),
               "retained_baseline_large_move_primary_fills": len(old.keys() & new.keys() & labels),
               "baseline_stopped_then_large": len(base_stopped_tail),
               "candidate_stopped_then_large": len(new_stopped_tail),
               "reentered_before_first_large_bar": len(ahead), "held_through_first_large_bar": len(covered),
               "covered_baseline_stopped_large": len(covered & base_stopped_tail)}
    return summary, episode_rows, coverage


def compare(raw, window, plan, config, signal_config):
    start, end = map(millis, window["evaluation_utc"])
    hours = {s: hourly_from_quarters(rows) for s, rows in raw.items()}
    parents = parent_signals(raw, hours, start, end, signal_config, plan["purge_minutes"] * 60_000)
    paths, _ = execution_paths(parents, raw, hours, end, {**config, "models": [MODEL]},
                               signal_config["liquidity_min_quote_24h"])
    path_index = {parent_key(path): path for path in paths}
    series = {s: {r[0]: r for r in rows} for s, rows in raw.items()}
    hour_index = {s: {r[0]: r for r in rows} for s, rows in hours.items()}
    labels = {parent_key(r) for r in opportunities(parents, series, {})}
    priority = 1 + max((p["order"] for p in paths), default=0)
    risk = config["portfolio"]["initial_equity"] * config["portfolio"]["risk_fraction"]
    detail, summary = {}, {}
    for scenario in config["scenarios"]:
        cost = scenario["name"]
        audits = {}

        def after_exit(event, trade):
            if event.get("reentry") or not early_stop(event):
                return None
            key = parent_key(event)
            assert key not in audits and trade["exit_ts"] == event["execution"]["exit_ts_max"]
            order, audits[key] = retry_order(
                event, series[event["symbol"]], breakout_level(event, series, hour_index), end,
                plan["max_wait_after_stop_minutes"] * 60_000, signal_config["liquidity_min_quote_24h"], priority,
            )
            return order

        opts = config["portfolio"], scenario["fee_pct"], scenario["slippage_pct"]
        base = evaluate(paths, series, start, end, *opts)
        candidate = evaluate(paths, series, start, end, *opts, after_exit=after_exit)
        if not base["valid"] or not candidate["valid"]:
            raise ValueError(f"Invalid cash replay: {base['failures']}, {candidate['failures']}")
        attribution, episodes, coverage = compare_cost(base, candidate, audits, path_index, series, labels, risk)
        _, filled_retries = legs(candidate["ledger"])
        statuses = Counter("filled" if key in filled_retries else "planned_unfilled" if row["status"] == "order_planned"
                           else row["status"] for key, row in audits.items())
        summary[cost] = {"baseline": summarize(base), "reentry": summarize(candidate), "attribution": attribution,
                         "after_stop_outcomes": dict(statuses)}
        detail[cost] = {"baseline": base, "reentry": candidate, "audits": list(audits.values()),
                        "episode_deltas": episodes, "large_moves_after_stop": coverage}
    return {"parent_signals": len(parents), "direct_paths": len(paths), "costs": summary}, detail


def review(windows, summaries, details, plan):
    per_window = {}
    for name in plan["validation"]:
        costs = summaries[name]["costs"]
        base, double = costs["base"], costs["double_cost"]
        a = double["attribution"]
        per_window[name] = {"positive_at_both_costs": base["reentry"]["return_pct"] > 0 and double["reentry"]["return_pct"] > 0,
                            "improves_doubled_cost": double["reentry"]["return_pct"] > double["baseline"]["return_pct"],
                            "at_least_8_reentries": a["reentries"] >= 8,
                            "retains_80pct_large_primaries": a["baseline_large_move_primary_fills"] > 0 and
                            5 * a["retained_baseline_large_move_primary_fills"] >= 4 * a["baseline_large_move_primary_fills"]}
    names = plan["validation"]
    band = resampling([details[name]["double_cost"]["episode_deltas"] for name in names],
                      [windows[name] for name in names], plan["bootstrap"])
    if band is not None:
        band["positive_delta_pct_95pct"] = band.pop("win_rate_pct_95pct")
    covered = sum(summaries[n]["costs"]["double_cost"]["attribution"]["held_through_first_large_bar"] for n in names)
    shared = {"positive_pooled_delta_lower_bound": band is not None and band["mean_r_95pct"][0] > 0,
              "covers_at_least_two_post_stop_large_moves": covered >= 2}
    return {"passes": all(shared.values()) and all(all(r.values()) for r in per_window.values()),
            "window_checks": per_window, "pooled_checks": shared, "episode_delta_two_day_resampling": band}


def frozen_inputs(args, plan):
    retest = read(RETEST / "inputs.json")
    latency = read(LATENCY / "latency_inputs.json")
    volumes = read(VOLUME / "inputs.json")
    march = read(EARLY / "march_inputs.json")
    breadth_windows = read(BREADTH / "plan.json")["windows"]
    breadth = read(BREADTH / "results.json")
    july = CLOSE_STRENGTH / "july_inputs.json"
    assert breadth["july_inputs_sha256"] == digest(july)
    assert breadth["monthly_archive_source_sha256"] == digest(ARCHIVES)
    common_roster = [r["symbol"] for r in read(july)["cohort"]]
    windows = {"january": read(RETEST / "plan.json")["window"], "february": read(LATENCY / "latency_plan.json")["window"],
               "march": read(EARLY / "plan.json")["validation_window"], **read(VOLUME / "plan.json")["windows"],
               **breadth_windows}
    for name in (*plan["diagnostics"], *plan["validation"]):
        if name == "january":
            archive, roster, cache = retest["quarter_archives"], retest["selection"]["roster"], args.january_cache
        elif name == "february":
            archive, roster, cache = latency["february_15m_archives"], latency["rosters"][name], args.february_cache
        elif name == "march":
            archive, roster, cache = march["archives"], march["selection"]["roster"], args.march_cache
        elif name in ("april", "may"):
            archive, roster, cache = volumes["archives"], volumes["windows"][name]["roster"], args.april_may_cache
        else:
            archive, roster, cache = read(ARCHIVES)["archive_inputs"], common_roster, args.autumn_cache
        roster = [r["symbol"] if isinstance(r, dict) else r for r in roster]
        records = {(r["symbol"], r["month"]): r for r in archive}
        yield name, windows[name], month_inputs(cache, roster, windows[name], records)


def run(args):
    plan_path = HERE / "plan.json"
    plan = read(plan_path)
    nov = read(NOVEMBER / "plan.json")
    config_path, signal_path = ROOT / nov["execution_plan"], ROOT / nov["signal_plan"]
    config, signals = read(config_path), read(signal_path)
    assert config["max_hold_hours"] == 6 and config["stop_multiple"] == 2 and config["trail_multiple"] == 3
    assert plan["purge_minutes"] * 60_000 == (config["max_wait_hours"] + config["max_hold_hours"]) * H + Q
    previous = {}
    prior_paths = [folder / "ledgers.json.gz" for folder in (RETEST, EARLY, BREADTH)]
    for filename in prior_paths:
        previous.update(json.loads(gzip.decompress(filename.read_bytes())))
    windows, summaries, details = {}, {}, {}
    for name, window, raw in frozen_inputs(args, plan):
        windows[name] = window
        summaries[name], details[name] = compare(raw, window, plan, config, signals)
        base_arm = "direct" if name in ("january", "february") else "baseline"
        for scenario in config["scenarios"]:
            c = scenario["name"]
            assert details[name][c]["baseline"]["ledger"] == previous[name]["portfolios"][f"{base_arm}/{c}"]["ledger"]
        s = summaries[name]["costs"]["double_cost"]
        print(name, "doubled", round(s["baseline"]["return_pct"], 4), round(s["reentry"]["return_pct"], 4),
              s["attribution"], s["after_stop_outcomes"], flush=True)
    gate = review(windows, summaries, details, plan)
    args.output.mkdir(parents=True, exist_ok=True)
    archive_inputs = (RETEST / "inputs.json", LATENCY / "latency_inputs.json", VOLUME / "inputs.json",
                      EARLY / "march_inputs.json", CLOSE_STRENGTH / "july_inputs.json", ARCHIVES)
    write(args.output / "results.json", {"plan_sha256": digest(plan_path), "replay_sha256": digest(Path(__file__)),
          "engine_code_revision": code_revision(), "prior_ledgers_sha256": {p.parent.name: digest(p) for p in prior_paths},
          "archive_input_sha256": {str(p.relative_to(ROOT)): digest(p) for p in archive_inputs},
          "portfolio_replay_sha256": digest(ROOT / "research/short_term_2026/study.py"),
          "signal_plan_sha256": digest(signal_path), "execution_plan_sha256": digest(config_path),
          "windows": windows, "results": summaries, "validation": gate})
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
    print("Validation", gate, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "autumn"):
        parser.add_argument(f"--{name}-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
