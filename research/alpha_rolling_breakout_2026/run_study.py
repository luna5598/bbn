"""Compare two fixed rolling-hour breakout rules on pinned archive windows."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import gzip
from itertools import chain
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "november_followup_2026"))
from run_followup import (DAY, DIRECT, H, Q, RESEARCH, ROOT, assess, digest, evaluate,
                          execution_paths, hourly_from_quarters, load_inputs, millis,
                          parent_signals, price_events_and_alert_outcomes, ranked_episode_selection,
                          read, summarize, write)
from audit_alerts import NOVEMBER, REENTRY, fresh_inputs, frozen_inputs, load_inputs as load_november
from instrument_identity import historical_identity
from market_activity import closed_activity
from strategies import chanlun_standard as strategy

ARMS = ("rolling_24h", "rolling_6h")


def rolling_hours(quarters, phase):
    shifted = [[b[0] - phase, *b[1:6], b[6] - phase, *b[7:]] for b in quarters]
    return {row[0]: row for row in hourly_from_quarters(shifted)}


def activity(blocks, end, step, period):
    rows = [blocks[t] for t in range(end - 25 * step, end, step) if t in blocks]
    return closed_activity(rows, step, end, period), rows


def additions(raw, native, start, cutoff, config, alternatives):
    active_impulses = {(ts, row["symbol"]) for ts, rows in native.items()
                       for row in rows if row["stage"] == "impulse"}
    result = {name: defaultdict(list) for name in alternatives}
    for symbol, quarters in raw.items():
        blocks = {m: rolling_hours(quarters, m * 60_000) for m in config["scan_minutes"]}
        for i, latest in enumerate(quarters):
            ts = latest[0] + Q
            minute = ts // 60_000 % 60
            if not start <= ts <= cutoff or minute not in blocks or (ts, symbol) in active_impulses:
                continue
            if i < 96 or not historical_identity(symbol, ts)["allowed"]:
                continue
            shifted = blocks[minute]
            end = ts - minute * 60_000
            last, previous = shifted.get(end - H), shifted.get(end - 2 * H)
            if last is None or previous is None or round(100 * (last[4] / previous[4] - 1), 6) < 3:
                continue
            quote = sum(row[7] for row in quarters[i - 95:i + 1])
            if quote < config["liquidity_min_quote_24h"]:
                continue
            feature, history = activity(shifted, end, H, "1h")
            if (feature["volume_ratio_1h"] or 0) < 2:
                continue
            for name, lookback in alternatives.items():
                if last[4] <= max(row[2] for row in history[-lookback - 1:-1]):
                    continue
                rows = strategy.build_radar({symbol: {"quote_vol_24h": quote}},
                                             {symbol: {**feature, "range_breakout_1h": "up"}},
                                             20_000_000, 1)
                assert len(rows) == 1 and rows[0]["side"] == "多" and rows[0]["stage"] == "impulse"
                result[name][ts].append({**rows[0], "rolling": True})
    return result


def merge_and_select(native, extra, cutoff):
    episodes, selected = {}, []
    for ts in sorted(native.keys() | extra.keys()):
        if ts > cutoff:
            break
        replacements = {row["symbol"]: row for row in extra.get(ts, ())}
        rows = [row for row in native.get(ts, ()) if row["symbol"] not in replacements]
        ranked = sorted(chain(rows, replacements.values()), key=strategy.radar_rank_key, reverse=True)
        for order, item in enumerate(ranked_episode_selection(ranked, ts, episodes)):
            if item["stage"] == "impulse" and item["side"] == "多":
                selected.append({"symbol": item["symbol"], "signal_ts": ts, "order": order,
                                 "first_seen_ts": item["first_seen_ts"], "impulse_period": item["impulse_period"],
                                 "rolling": item.get("rolling", False)})
    return selected


def coverage_delta(baseline, alternate):
    changes = {}
    for field in ("first_alert", "early_alert"):
        pairs = [(bool(a[field]), bool(b[field])) for a, b in zip(baseline, alternate, strict=True)]
        changes[field] = {"added": pairs.count((False, True)), "lost": pairs.count((True, False))}
    return changes


def replay_window(raw, start, end, purge, plan, signal, config):
    frames = {}
    hourly = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
    baseline = parent_signals(raw, hourly, start, end, signal, purge, ranked_frames=frames)
    extra = additions(raw, frames, start, end - purge, signal, plan["alternatives"])
    alert_sets = {
        "baseline": baseline,
        **{name: merge_and_select(frames, rows, end - purge) for name, rows in extra.items()},
    }
    events, outcomes, eligible = price_events_and_alert_outcomes(
        raw, list(chain.from_iterable(alert_sets.values())), start, end, purge, signal,
    )
    series = {s: {row[0]: row for row in bars} for s, bars in raw.items()}
    summary, details = {}, {}
    last_scan_day_end = ((end - purge) // DAY + 1) * DAY
    for name, alerts in alert_sets.items():
        detail = assess(alerts, events, outcomes, start, last_scan_day_end)
        paths, _ = execution_paths(alerts, raw, hourly, end, {**config, "models": [DIRECT]},
                                   signal["liquidity_min_quote_24h"])
        trades = {}
        for scenario in config["scenarios"]:
            portfolio = evaluate(paths, series, start, end, config["portfolio"],
                                 scenario["fee_pct"], scenario["slippage_pct"])
            if not portfolio["valid"]:
                raise ValueError(portfolio["failures"])
            trades[scenario["name"]] = portfolio
        stats = summarize(detail["alerts"], detail["events"], detail["daily_counts"])
        stats["rolling_alerts"] = sum(row.get("rolling", False) for row in alerts)
        summary[name] = {
            "alerts": stats,
            "coverage_delta": coverage_delta(details["baseline"]["events"], detail["events"]) if name != "baseline" else {},
            "execution": {cost: {k: result[k] for k in
                          ("trades", "return_pct", "mean_R", "max_15m_close_liquidation_equity_drawdown_pct", "symbol_pnl")}
                          for cost, result in trades.items()},
        }
        details[name] = {**detail, "trades": {cost: result["ledger"] for cost, result in trades.items()}}
    return {"eligible_price_slots": eligible, "symbols": len(raw), **summary}, details


def diagnosis(raw, misses, end, purge, config):
    detail = []
    for event in misses:
        s = event["symbol"]
        quarters = {b[0]: b for b in raw[s]}
        hours = {b[0]: b for b in hourly_from_quarters(raw[s])}
        shifted = {m: rolling_hours(raw[s], m * 60_000) for m in config["scan_minutes"]}
        gates = []
        for entry in range(event["reference_ts"], event["first_hit_bar"] + Q, Q):
            ts = entry - Q
            minute = ts // 60_000 % 60
            if ts > end - purge or minute not in shifted or quarters[entry][1] >= event["threshold"]:
                continue
            if sum(quarters[t][7] for t in range(ts - 96 * Q, ts, Q)) < config["liquidity_min_quote_24h"]:
                continue
            instrument = historical_identity(s, entry)
            boundary = instrument.get("next_announced_boundary")
            if not historical_identity(s, ts)["allowed"] or not instrument["allowed"] or (
                    boundary and entry + 6 * H > boundary["settlement_ts"]):
                continue
            row = {"signal_ts": ts}
            for name, source, stop, step, period, volume, move in (
                ("native_15m", quarters, ts, Q, "15m", 3, 2),
                ("native_1h", hours, ts // H * H, H, "1h", 2, 3),
                ("rolling_1h", shifted[minute], ts - minute * 60_000, H, "1h", 2, 3),
            ):
                features, _ = activity(source, stop, step, period)
                row[name] = [k for k, passed in (
                    ("volume", (features["volume_ratio_" + period] or 0) >= volume),
                    ("return", (features["price_change_" + period] or 0) >= move),
                    ("prior_high", features["range_breakout_" + period] == "up"),
                ) if not passed]
            gates.append(row)
        detail.append({"symbol": s, "reference_ts": event["reference_ts"],
                       "first_hit_bar": event["first_hit_bar"], "eligible_scans": gates})
    counts = {}
    for mode in ("native_15m", "native_1h", "rolling_1h"):
        total = Counter()
        for event in detail:
            total.update({"+".join(slot[mode]) or "passes" for slot in event["eligible_scans"]
                          if len(slot[mode]) <= 1})
        counts[mode] = dict(sorted(total.items()))
    return counts, detail


def review(plan, windows, details):
    names = plan["validation"]
    pooled = {}
    for arm in ("baseline", *ARMS):
        groups = [details[n][arm] for n in names]
        metrics = summarize(*[list(chain.from_iterable(g[k] for g in groups))
                              for k in ("alerts", "events", "daily_counts")])
        stress = [trade for group in groups for trade in group["trades"]["double_cost"]]
        metrics["double_cost_trades"] = len(stress)
        metrics["double_cost_mean_r"] = sum(row["R"] for row in stress) / len(stress)
        pooled[arm] = metrics
    baseline = pooled["baseline"]
    alert_gate, trade_gate = plan["alert_review"], plan["execution_review"]
    checks = {}
    for arm in ARMS:
        candidate = pooled[arm]
        early_windows = sum(windows[n][arm]["alerts"]["early_events"] > windows[n]["baseline"]["alerts"]["early_events"] for n in names)
        stress_returns = [windows[n][arm]["execution"]["double_cost"]["return_pct"] for n in names]
        improvements = sum(value > windows[n]["baseline"]["execution"]["double_cost"]["return_pct"]
                           for n, value in zip(names, stress_returns))
        alert = {
            "early_gain": candidate["early_events"] >= baseline["early_events"] * (1 + alert_gate["minimum_pooled_early_gain_fraction"]),
            "alert_load": candidate["alerts"] <= baseline["alerts"] * (1 + alert_gate["maximum_pooled_alert_growth_fraction"]),
            "hit_rate": candidate["alert_hit_rate"] >= baseline["alert_hit_rate"] - alert_gate["maximum_pooled_hit_rate_drop"],
            "early_windows": early_windows >= alert_gate["minimum_early_improvement_windows"],
        }
        positive = sum(value > 0 for value in stress_returns)
        trade = {"positive_windows": positive >= trade_gate["minimum_positive_stress_windows"],
                 "improved_windows": improvements >= trade_gate["minimum_stress_improvement_windows"],
                 "positive_mean_r": candidate["double_cost_mean_r"] > 0}
        checks[arm] = {"alert": alert, "alert_passes": all(alert.values()), "early_improvement_windows": early_windows,
                       "trade": trade, "trade_passes": all(trade.values()),
                       "positive_stress_windows": positive, "stress_improvement_windows": improvements}
    return pooled, checks


def run(args):
    plan_path = HERE / "plan.json"
    plan = read(plan_path)
    previous = read(NOVEMBER / "plan.json")
    followup_dir = RESEARCH / "november_followup_2026"
    recent = read(followup_dir / "plan.json")
    signal, config = (read(ROOT / previous[key]) for key in ("signal_plan", "execution_plan"))
    old_plan = read(REENTRY / "plan.json")
    previous_alerts = read(RESEARCH / "alpha_alert_quality_2026/results.json")
    followup = load_inputs(recent, args.november_cache, args.followup_cache)
    ledger_path = followup_dir / "ledgers.json.gz"
    misses = json.loads(gzip.decompress(ledger_path.read_bytes()))["misses"]
    diagnosis_counts, diagnosis_rows = diagnosis(followup, misses, millis(recent["evaluation_window_utc"][1]),
                                                 recent["purge_minutes"] * 60_000, signal)
    inputs = chain(frozen_inputs(args, old_plan), fresh_inputs(args), (
        ("november", {"evaluation_utc": previous["evaluation_window_utc"]},
         load_november(previous, args.autumn_cache, args.november_cache)),
        ("discovery", {"evaluation_utc": recent["evaluation_window_utc"]}, followup),
    ))
    windows, details = {}, {}
    for name, window, raw in inputs:
        start, end = map(millis, window["evaluation_utc"])
        purge = (recent["purge_minutes"] if name == "discovery" else old_plan["purge_minutes"]) * 60_000
        windows[name], details[name] = replay_window(raw, start, end, purge, plan, signal, config)
        reference = (read(followup_dir / "results.json")["alerts"]["ranked"] if name == "discovery"
                     else previous_alerts["windows"][name]["ranked"])
        actual = windows[name]["baseline"]["alerts"]
        assert {k: actual[k] for k in reference} == reference, name
        print(name, [(arm, value["alerts"]["alerts"], value["alerts"]["early_events"],
                      round(value["execution"]["double_cost"]["return_pct"], 3))
                     for arm, value in windows[name].items() if arm in ("baseline", *ARMS)], flush=True)
    pooled, checks = review(plan, windows, details)
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", {
        "plan_sha256": digest(plan_path), "runner_sha256": digest(Path(__file__)),
        "discovery_ledger_sha256": digest(ledger_path),
        "discovery_gate_counts": diagnosis_counts, "windows": windows, "pooled": pooled, "review": checks,
    })
    (args.output / "observations.json.gz").write_bytes(gzip.compress(json.dumps(
        {"diagnosis": diagnosis_rows, "windows": details}, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode(), mtime=0))
    print("Review", json.dumps(checks, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "june", "july", "august", "autumn", "november", "followup"):
        parser.add_argument(f"--{name}-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
