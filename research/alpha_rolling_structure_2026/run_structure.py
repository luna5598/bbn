"""Replay post-alert retests, reclaims and standard Chanlun buy points."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter
from dataclasses import asdict
import gzip
from itertools import chain
import json
from pathlib import Path
from statistics import mean
import sys

HERE = Path(__file__).resolve().parent
ROLLING = HERE.parent / "alpha_rolling_breakout_2026"
sys.path.insert(0, str(ROLLING))
from run_study import (DIRECT, H, NOVEMBER, Q, REENTRY, ROOT, digest, evaluate,
                       execution_paths, fresh_inputs, frozen_inputs, hourly_from_quarters,
                       load_november, millis, read, write)
from baseline_execution import simulate_next_open
from instrument_identity import historical_identity
from strategies.chanlun_core import classify_chanlun_standard
from strategies.chanlun_standard import TH
from study import quarter_atr

ROUTES = ("hold_retest", "close_reclaim", "chanlun_point")
VALIDATION = ("july", "august", "september_validation", "october_validation")


def price_routes(quotes, source, high, minutes):
    held_touch, below_touch, low = None, None, None
    held_cancelled = False
    results = {}
    for opened in range(source, source + 3 * H, Q):
        row = quotes[opened]
        ts = row[6] + 1
        assert ts == opened + Q
        scan = ts // 60_000 % 60 in minutes
        if "hold_retest" not in results and not held_cancelled:
            if row[4] <= high:
                held_cancelled = True
            elif held_touch is None and row[3] <= high:
                held_touch = row
            elif held_touch is not None and row[4] > held_touch[2] and scan:
                results["hold_retest"] = {"decision_ts": ts, "touch_ts": held_touch[6] + 1,
                                          "touch_high": held_touch[2]}
        if "close_reclaim" not in results:
            if below_touch is None and row[4] <= high:
                below_touch, low = ts, row[3]
            elif below_touch is not None:
                low = min(low, row[3])
                if row[4] > high and scan:
                    results["close_reclaim"] = {"decision_ts": ts, "touch_ts": below_touch, "low": low}
    results.setdefault("hold_retest", {"status": "close_below" if held_cancelled else
                                        "no_retest" if held_touch is None else "no_confirmation"})
    results.setdefault("close_reclaim", {"status": "no_close_below" if below_touch is None else "no_reclaim"})
    return results


def chanlun_route(bars, starts, source, cache):
    old_point = False
    for ts in range(source + 2 * Q, source + 3 * H + 1, 2 * Q):
        if ts not in cache:
            right = bisect_right(starts, ts - Q)
            recent = bars[max(0, right - 199):right]
            assert recent[-1][6] < ts
            cache[ts] = classify_chanlun_standard(recent, TH, interval_ms=Q, as_of_ts=ts)
        result = cache[ts]
        if result.signal not in ("二买", "三买") or result.side != "多":
            continue
        if result.structure_ts is None or result.structure_ts < source:
            old_point = True
            continue
        assert result.structure_ts < ts
        return {"decision_ts": ts, "point": result.signal, "structure_ts": result.structure_ts}
    return {"status": "only_pre_source_point" if old_point else "no_new_point"}


def execution(alert, decision, quotes, atr, end, signal, *, side="多"):
    ts, symbol = decision["decision_ts"], alert["symbol"]
    entry = ts + Q
    if sum(quotes[t][7] for t in range(ts - 96 * Q, ts, Q)) < signal["liquidity_min_quote_24h"]:
        return None, "liquidity_at_confirmation"
    identity = historical_identity(symbol, entry)
    if not historical_identity(symbol, ts)["allowed"] or not identity["allowed"]:
        return None, "identity_blocked"
    boundary = identity.get("next_announced_boundary")
    deadline = min(end, alert["signal_ts"] + Q + 6 * H)
    if boundary:
        deadline = min(deadline, boundary["settlement_ts"])
    hold = (deadline - entry) // Q
    if hold <= 0:
        return None, "no_holding_time"
    stop = 2 * atr
    trail = 3 * atr
    result = simulate_next_open(entry, [quotes[t] for t in range(entry, entry + hold * Q, Q)],
                                side, stop, trail_distance=trail, horizon_candles=hold, as_of_ts=deadline)
    assert result.gross_return is not None or result.reason == "invalid_levels", result.reason
    if result.gross_return is not None:
        assert result.fill_ts == entry and result.exit_ts_max <= deadline
    path = {**alert, **decision, "entry_ts": entry, "order": 4 + alert["order"],
            "side": side, "stop_distance": stop, "trail_distance": trail, "execution": asdict(result)}
    return path, result.reason


def big_move_labels(alerts, ledger):
    filled = {(t["symbol"], t["signal_ts"]) for t in ledger}
    return {(a["symbol"], a["signal_ts"]): a for a in alerts if a.get("rolling")
            and a.get("first_ten_bar") is not None and (a["symbol"], a["signal_ts"]) in filled}


def coverage(labels, paths, ledger):
    filled = {(t["symbol"], t["signal_ts"]): t for t in ledger}
    by_source = {(p["symbol"], p["signal_ts"]): p for p in paths}
    entries = held = 0
    for key, alert in labels.items():
        trade = filled.get(key)
        if trade is None:
            continue
        hit = alert["first_ten_bar"]
        if trade["entry_ts"] > hit or by_source[key]["execution"]["fill_price"] >= alert["reference_open"] * 1.10:
            continue
        entries += 1
        held += trade["exit_ts_min"] >= hit + Q
    return {"denominator": len(labels), "entered_before_target": entries, "held_first_hit_bar": held}


def run_window(raw, window, archived, signal, config):
    start, end = map(millis, window["evaluation_utc"])
    hours = {s: hourly_from_quarters(rows) for s, rows in raw.items()}
    quotes = {s: {row[0]: row for row in rows} for s, rows in raw.items()}
    starts = {s: list(grid) for s, grid in quotes.items()}
    point_cache = {s: {} for s in raw}
    baseline = archived["baseline"]["alerts"]
    rolled = archived["rolling_24h"]["alerts"]
    direct_config = {**config, "models": [DIRECT]}
    liquidity = signal["liquidity_min_quote_24h"]
    native, _ = execution_paths(baseline, raw, hours, end, direct_config, liquidity)
    combined, _ = execution_paths(rolled, raw, hours, end, direct_config, liquidity)
    fixed_native = [p for p in combined if not p["rolling"]]
    new_paths = {name: [] for name in ROUTES}
    decisions = {name: [] for name in ROUTES}
    for alert in rolled:
        if not alert["rolling"]:
            continue
        symbol, source = alert["symbol"], alert["signal_ts"]
        series = quotes[symbol]
        prior_high = max(series[t][2] for t in range(source - 25 * H, source - H, Q))
        assert series[source - Q][4] > prior_high
        atr = quarter_atr(raw[symbol], starts[symbol], source)
        assert atr is not None and atr > 0
        routed = price_routes(series, source, prior_high, signal["scan_minutes"])
        routed["chanlun_point"] = chanlun_route(raw[symbol], starts[symbol], source, point_cache[symbol])
        for name, decision in routed.items():
            path, status = execution(alert, decision, series, atr, end, signal) if "decision_ts" in decision else (None, decision["status"])
            if path is not None:
                new_paths[name].append(path)
            decisions[name].append({"symbol": symbol, "source_ts": source, "prior_high": prior_high,
                                    "source_atr": atr, **decision, "execution_status": status})

    arms = {"native": native, "combined_direct": combined, "fixed_rank_native": fixed_native,
            **{name: fixed_native + new_paths[name] for name in ROUTES}}
    labels = big_move_labels(rolled, archived["rolling_24h"]["trades"]["double_cost"])
    assert set(labels).issubset({(r["symbol"], r["signal_ts"]) for r in combined})
    summaries, ledgers = {}, {}
    for arm, paths in arms.items():
        rolling_keys = {(p["symbol"], p["signal_ts"]) for p in paths if p.get("rolling")}
        costs = {}
        ledgers[arm] = {}
        for scenario in config["scenarios"]:
            cost = scenario["name"]
            result = evaluate(paths, quotes, start, end, config["portfolio"], scenario["fee_pct"], scenario["slippage_pct"])
            if not result["valid"]:
                raise ValueError(f"{arm}/{cost}: {result['failures']}")
            ledger = result["ledger"]
            if arm in ("native", "combined_direct"):
                prior = "baseline" if arm == "native" else "rolling_24h"
                assert ledger == archived[prior]["trades"][cost]
            rolling = [t for t in ledger if (t["symbol"], t["signal_ts"]) in rolling_keys]
            costs[cost] = {**{k: result[k] for k in ("trades", "return_pct", "mean_R")},
                           "rolling_trades": len(rolling), "rolling_mean_r": mean(t["R"] for t in rolling) if rolling else None}
            if cost == "double_cost":
                costs[cost]["large_moves"] = coverage(labels, paths, ledger)
            ledgers[arm][cost] = ledger
        summaries[arm] = costs
    routes = {name: {"source_alerts": len(rows), "confirmations": sum("decision_ts" in r for r in rows),
                     "status_counts": dict(Counter(r["execution_status"] for r in rows)),
                     "point_counts": dict(Counter(r["point"] for r in rows if "point" in r))}
              for name, rows in decisions.items()}
    return {"evaluation_utc": window["evaluation_utc"], "arms": summaries, "routes": routes}, {
        "decisions": decisions, "ledgers": ledgers,
    }


def pooled(windows, names):
    result = {}
    fixed = [windows[name]["arms"]["fixed_rank_native"]["double_cost"]["return_pct"] for name in names]
    for arm in windows[names[0]]["arms"]:
        rows = [windows[name]["arms"][arm]["double_cost"] for name in names]
        count = sum(r["rolling_trades"] for r in rows)
        average = sum(r["rolling_mean_r"] * r["rolling_trades"] for r in rows if r["rolling_trades"]) / count if count else None
        coverage_total = {k: sum(r["large_moves"][k] for r in rows) for k in rows[0]["large_moves"]}
        result[arm] = {"rolling_trades": count, "rolling_mean_r": average, **coverage_total,
                       "positive_windows": sum(r["return_pct"] > 0 for r in rows),
                       "better_than_fixed_rank_native": sum(r["return_pct"] > b for r, b in zip(rows, fixed, strict=True))}
    return result


def run(args):
    plan_path = HERE / "plan.json"
    plan = read(plan_path)
    prior = read(NOVEMBER / "plan.json")
    signal, config = (read(ROOT / prior[key]) for key in ("signal_plan", "execution_plan"))
    assert signal["scan_minutes"] == [15, 45]
    assert (config["stop_multiple"], config["trail_multiple"], config["max_hold_hours"]) == (2, 3, 6)
    archived_path = ROLLING / "observations.json.gz"
    archived = json.loads(gzip.decompress(archived_path.read_bytes()))["windows"]
    inputs = chain(frozen_inputs(args, read(REENTRY / "plan.json")), fresh_inputs(args), (
        ("november", {"evaluation_utc": prior["evaluation_window_utc"]},
         load_november(prior, args.autumn_cache, args.november_cache)),
    ))
    windows, details = {}, {}
    for name, window, raw in inputs:
        windows[name], details[name] = run_window(raw, window, archived[name], signal, config)
        print(name, {arm: (r["double_cost"]["rolling_trades"], round(r["double_cost"]["return_pct"], 3))
                     for arm, r in windows[name]["arms"].items()}, flush=True)
    early = pooled(windows, ("january", "february", "march", "april", "may", "june"))
    late = pooled(windows, VALIDATION)
    gate = plan["validation_review"]
    checks = {}
    for name in ROUTES:
        row = late[name]
        checks[name] = {
            "minimum_fills": row["rolling_trades"] >= gate["minimum_rolling_fills"],
            "positive_rolling_r": row["rolling_mean_r"] is not None and row["rolling_mean_r"] > 0,
            "beats_fixed_rank_native": row["better_than_fixed_rank_native"] >= gate["minimum_windows_better_than_fixed_rank_native"],
            "covers_large_moves": row["entered_before_target"] >= gate["minimum_baseline_large_move_entry_fraction"] * row["denominator"],
        }
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", {
        "plan_sha256": digest(plan_path), "runner_sha256": digest(Path(__file__)),
        "prior_alerts_and_ledgers_sha256": digest(archived_path),
        "windows": windows, "january_june": early, "july_october": late,
        "validation_checks": checks, "qualified": [name for name in ROUTES if all(checks[name].values())],
    })
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(), mtime=0,
    ))
    print("Review", checks, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "june", "july", "august", "autumn", "november"):
        parser.add_argument(f"--{name}-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
