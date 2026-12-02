"""Run the fixed intraday models on the frozen November cohort."""
from __future__ import annotations

import argparse
import bisect
from collections import Counter, defaultdict
from dataclasses import asdict
import gzip
import json
from pathlib import Path
import sys

from prepare_data import HERE, ROOT, Q, DAY, digest, read, write

sys.path.insert(0, str(ROOT / "research/short_term_2026"))
from study import evaluate, first_trigger, quarter_atr
from alpha_execution_replay import atr_at, ranked_episode_selection
from archive_cache import hourly_from_quarters, load_month
from baseline_execution import simulate_next_open
from experiment import code_revision
from historical_replay import millis
from instrument_identity import historical_identity
from market_activity import HOUR as H, closed_activity
from strategies import chanlun_standard as S
from strategies.chanlun_core import classify_chanlun_standard
from stream_history import parse_archive


def load_inputs(plan, october_cache, daily_cache):
    roster_path = HERE / "cohort.json"
    roster = read(roster_path)
    manifest = read(HERE / "archives.json")
    assert roster["plan_sha256"] == digest(HERE / "plan.json")
    assert manifest["cohort_sha256"] == digest(roster_path)
    assert roster["alpha_snapshot_sha256"] == digest(ROOT / plan["cohort"]["snapshot"])
    assert roster["prior_archive_manifest_sha256"] == digest(ROOT / plan["cohort"]["october_archives"])
    start, end = map(millis, plan["evaluation_window_utc"])
    warmup = millis(plan["warmup_start_utc"])
    raw = {}
    for item in roster["cohort"]:
        symbol = item["symbol"]
        previous = {"symbol": symbol, "interval": "15m", "month": "2026-10",
                    "status": "ok", "file": item["october_file"], "sha256": item["october_sha256"]}
        raw[symbol] = [bar for bar in load_month(october_cache, previous) if warmup <= bar[0] < start]
    seen = set()
    for record in manifest["archives"]:
        symbol = record["symbol"]
        day = millis(record["day"])
        if record["status"] != "ok":
            raise ValueError(f"Incomplete frozen cohort: {symbol} {record['day']} {record['status']}")
        assert start <= day < end and (symbol, day) not in seen
        seen.add((symbol, day))
        path = daily_cache / record["file"]
        assert digest(path) == record["sha256"], path.name
        raw[symbol].extend(parse_archive(path.read_bytes(), "15m", day, day + DAY))
    assert seen == {(symbol, day) for symbol in raw for day in range(start, end, DAY)}
    for symbol, bars in raw.items():
        bars.sort(key=lambda b: b[0])
        assert [b[0] for b in bars] == list(range(warmup, end, Q)), symbol
    return raw


def parent_signals(raw, hourly, start, end, config, purge, *, ranked_frames=None):
    candidates = defaultdict(list)
    for symbol, bars in raw.items():
        hours = hourly[symbol]
        hour_ends = [bar[0] + H for bar in hours]
        for i, bar in enumerate(bars):
            ts = bar[0] + Q
            if not start <= ts < end or (ts // 60_000) % 60 not in config["scan_minutes"]:
                continue
            if not historical_identity(symbol, ts)["allowed"]:
                continue
            recent = bars[i - 96:i + 1]
            quote = sum(b[7] for b in recent[-96:])
            if quote < config["liquidity_min_quote_24h"]:
                continue
            hr = bisect.bisect_right(hour_ends, ts)
            features = closed_activity(hours[hr - 25:hr], H, ts, "1h")
            features.update(closed_activity(bars[i - 24:i + 1], Q, ts, "15m"))
            row = {"quote_vol_24h": quote, "change_24h": (bar[4] / recent[0][4] - 1) * 100}
            candidates[ts].extend(S.build_radar({symbol: row}, {symbol: features}, 20_000_000, 1))
    episodes = {}
    signals = []
    for ts in sorted(candidates):
        ranked = sorted(candidates[ts], key=S.radar_rank_key, reverse=True)
        if ranked_frames is not None:
            ranked_frames[ts] = ranked
        selected = ranked_episode_selection(ranked, ts, episodes)
        if ts + purge > end:
            continue
        for order, item in enumerate(selected):
            if item["stage"] == "impulse" and item["side"] == "多":
                signals.append({"symbol": item["symbol"], "signal_ts": ts, "order": order,
                                "first_seen_ts": item["first_seen_ts"],
                                "impulse_period": item["impulse_period"]})
    return signals


def execution_paths(signals, raw, hourly, end, config, liquidity_min, *, entry_delay=Q):
    counts = defaultdict(Counter)
    events = []
    times = {symbol: [b[0] for b in bars] for symbol, bars in raw.items()}
    hour_ends = {symbol: [b[0] + H for b in bars] for symbol, bars in hourly.items()}
    holding = int(config["max_hold_hours"] * H)
    for signal in signals:
        symbol, ts = signal["symbol"], signal["signal_ts"]
        bars, hours, starts = raw[symbol], hourly[symbol], times[symbol]
        pullback, p_status = first_trigger(signal, bars, hours, starts, hour_ends[symbol], "pullback")
        failure, f_status = first_trigger(signal, bars, hours, starts, hour_ends[symbol], "failure")
        for model in config["models"]:
            audit = counts[model]
            audit["parent_signals"] += 1
            decision = ts
            if model.startswith("pullback"):
                if pullback is None:
                    audit[p_status] += 1
                    continue
                decision = pullback["decision_ts"]
                if model == "pullback_fractal_cn15_6h":
                    right = bisect.bisect_right(starts, decision - Q)
                    direction = classify_chanlun_standard(
                        bars[max(0, right - 199):right], S.TH, interval_ms=Q, as_of_ts=decision,
                    ).direction
                    if direction != "up":
                        audit["cn15_direction_rejected"] += 1
                        continue
            elif model == "failed_break_short_6h":
                if failure is None:
                    audit[f_status] += 1
                    continue
                decision = failure["decision_ts"]

            right = bisect.bisect_right(starts, decision - Q)
            recent = bars[max(0, right - 97):right]
            assert len(recent) == 97 and recent[-1][0] - recent[0][0] == 96 * Q
            if sum(b[7] for b in recent[-96:]) < liquidity_min:
                audit["liquidity_rejected"] += 1
                continue
            atr = (atr_at(hours, decision) if model == "hour_atr_direct_6h"
                   else quarter_atr(bars, starts, decision))
            if not atr or atr <= 0:
                audit["missing_atr"] += 1
                continue
            entry = decision + entry_delay
            identity = historical_identity(symbol, entry)
            if not identity["allowed"]:
                audit["closed_to_new_positions"] += 1
                continue
            boundary = identity.get("next_announced_boundary")
            deadline = min(end, boundary["settlement_ts"]) if boundary else end
            side = "空" if model == "failed_break_short_6h" else "多"
            stop = atr * config["stop_multiple"]
            trail = atr * config["trail_multiple"]
            left = bisect.bisect_left(starts, entry)
            last = bisect.bisect_left(starts, min(entry + holding, deadline))
            result = simulate_next_open(entry, bars[left:last], side, stop, trail_distance=trail,
                                        horizon_candles=holding // Q, as_of_ts=deadline)
            audit[result.reason] += 1
            if result.gross_return is not None:
                assert result.fill_ts == entry and result.exit_ts_max <= deadline
            events.append({**signal, "model": model, "decision_ts": decision, "entry_ts": entry,
                           "stop_distance": stop, "trail_distance": trail, "side": side,
                           "execution": asdict(result)})
    return events, counts


def opportunities(signals, series, portfolios):
    base_ledgers = {
        key.split("/")[0]: {(row["symbol"], row["signal_ts"]): row for row in value["ledger"]}
        for key, value in portfolios.items() if key.endswith("/base")
    }
    labels = []
    for parent in signals:
        symbol, ts = parent["symbol"], parent["signal_ts"]
        start = ts + Q
        identity = historical_identity(symbol, start)
        boundary = identity.get("next_announced_boundary")
        if not identity["allowed"] or (boundary and boundary["settlement_ts"] < start + 6 * H):
            continue
        path = [series[symbol][t] for t in range(start, start + 6 * H, Q)]
        excursion = 100 * (max(b[2] for b in path) / path[0][1] - 1)
        if excursion >= 10:
            fills = {}
            for model, ledger in base_ledgers.items():
                row = ledger.get((symbol, ts))
                if row is not None:
                    fills[model] = {"entry_ts": row["entry_ts"], "net_pct": row["net_before_funding_pct"]}
            labels.append({**parent, "reference_6h_high_return_pct": excursion, "base_fills": fills})
    return labels


def run(october_cache, daily_cache, output):
    plan = read(HERE / "plan.json")
    signal_path = ROOT / plan["signal_plan"]
    config_path = ROOT / plan["execution_plan"]
    signal_config, config = read(signal_path), read(config_path)
    start, end = map(millis, plan["evaluation_window_utc"])
    purge = plan["purge_minutes"] * 60_000
    assert purge == (config["max_wait_hours"] + config["max_hold_hours"]) * H + Q
    raw = load_inputs(plan, october_cache, daily_cache)
    hourly = {s: hourly_from_quarters(bars) for s, bars in raw.items()}
    parents = parent_signals(raw, hourly, start, end, signal_config, purge)
    events, counts = execution_paths(parents, raw, hourly, end, config,
                                    signal_config["liquidity_min_quote_24h"])
    series = {s: {b[0]: b for b in bars} for s, bars in raw.items()}
    grouped = defaultdict(list)
    for event in events:
        grouped[event["model"]].append(event)
    plain = {(e["symbol"], e["signal_ts"]): e for e in grouped["pullback_fractal_6h"]}
    for event in grouped["pullback_fractal_cn15_6h"]:
        other = plain[event["symbol"], event["signal_ts"]]
        assert event["entry_ts"] == other["entry_ts"] and event["execution"] == other["execution"]

    portfolios = {}
    for model in config["models"]:
        for scenario in config["scenarios"]:
            key = model + "/" + scenario["name"]
            value = evaluate(grouped[model], series, start, end, config["portfolio"],
                             scenario["fee_pct"], scenario["slippage_pct"])
            if not value["valid"]:
                raise ValueError(f"Incomplete portfolio {key}: {value['failures']}")
            portfolios[key] = value

    labels = opportunities(parents, series, portfolios)
    summary = {key: {k: v for k, v in value.items() if k not in ("ledger", "equity_curve")}
               for key, value in portfolios.items()}
    output.mkdir(parents=True, exist_ok=True)
    result = {
        "engine_code_revision": code_revision(),
        "plan_sha256": digest(HERE / "plan.json"), "cohort_sha256": digest(HERE / "cohort.json"),
        "archive_manifest_sha256": digest(HERE / "archives.json"),
        "prior_signal_plan_sha256": digest(signal_path), "prior_execution_plan_sha256": digest(config_path),
        "replay_sha256": digest(Path(__file__)), "prior_study_sha256": digest(ROOT / "research/short_term_2026/study.py"),
        "evaluation_window_utc": plan["evaluation_window_utc"], "symbols": len(raw),
        "quarter_bars_with_warmup": sum(map(len, raw.values())),
        "parent_signals": len(parents), "parent_symbols": len({p["symbol"] for p in parents}),
        "path_counts": {k: dict(v) for k, v in counts.items()}, "summaries": summary,
        "large_move_labels": labels,
    }
    write(output / "results.json", result)
    detailed = {"parents": parents, "paths": events, "portfolios": portfolios}
    (output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(detailed, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0,
    ))
    print(json.dumps({"parents": len(parents), "large_moves": len(labels),
        "summaries": {k: [v["trades"], v["return_pct"], v["mean_R"]] for k, v in summary.items()}},
        ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--october-cache", type=Path, required=True)
    parser.add_argument("--daily-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=HERE)
    args = parser.parse_args()
    run(args.october_cache, args.daily_cache, args.output)
