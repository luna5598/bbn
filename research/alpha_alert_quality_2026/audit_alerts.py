"""Measure the frozen impulse alert stream against independent price events."""
from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
import gzip
from itertools import chain
import json
import math
from pathlib import Path
from statistics import mean, median
import sys

HERE = Path(__file__).resolve().parent
COST = HERE.parent / "alpha_cost_attribution_2026"
sys.path.insert(0, str(COST))
from analyze_costs import NOVEMBER, REENTRY, ROOT, digest, fresh_inputs, frozen_inputs, load_inputs, millis, parent_signals, read, unpack, write
from replay_reentry import H, Q, hourly_from_quarters
from instrument_identity import historical_identity

DAY = 24 * H
ARMS = ("ranked", "cooldown_6h")


def deduplicate_alerts(alerts, duration):
    last = {}
    result = []
    for alert in alerts:
        s, ts = alert["symbol"], alert["signal_ts"]
        if s not in last or ts - last[s] >= duration:
            result.append(alert)
            last[s] = ts
    return result


def first_ten(series, entry, opening):
    return next((t for t in range(entry, entry + 6 * H, Q) if 100 * (series[t][2] / opening - 1) >= 10), None)


def price_events_and_alert_outcomes(raw, alerts, start, end, purge, signal_config):
    by_symbol = defaultdict(set)
    for a in alerts:
        by_symbol[a["symbol"]].add(a["signal_ts"])
    events, outcomes = [], {}
    eligible = 0
    for symbol, bars in raw.items():
        quarters = {b[0]: b for b in bars}
        after_hit = start
        own_alerts = by_symbol[symbol]
        for i, b in enumerate(bars):
            ts = b[0] + Q
            if not start <= ts <= end - purge or ts // 60_000 % 60 not in signal_config["scan_minutes"]:
                continue
            entry = ts + Q
            if i < 95 or not historical_identity(symbol, ts)["allowed"]:
                continue
            if sum(q[7] for q in bars[i - 95:i + 1]) < signal_config["liquidity_min_quote_24h"]:
                continue
            instrument = historical_identity(symbol, entry)
            boundary = instrument.get("next_announced_boundary")
            deadline = min(end, boundary["settlement_ts"]) if boundary else end
            if not instrument["allowed"] or entry + 6 * H > deadline:
                continue
            eligible += 1
            if entry < after_hit and ts not in own_alerts:
                continue
            opening = quarters[entry][1]
            first = first_ten(quarters, entry, opening)
            if ts in own_alerts:
                outcomes[symbol, ts] = {"reference_open": opening, "first_ten_bar": first}
            if entry >= after_hit and first is not None:
                events.append({"symbol": symbol, "reference_ts": entry, "reference_open": opening,
                               "threshold": opening * 1.10, "first_hit_bar": first})
                after_hit = first + Q
    return events, outcomes, eligible


def assess_event(event, candidates, reference_times):
    left = bisect_left(reference_times, event["reference_ts"])
    right = bisect_right(reference_times, event["first_hit_bar"])
    first, early = None, None
    for alert in candidates[left:right]:
        if alert["reference_open"] >= event["threshold"]:
            continue
        lead = (event["first_hit_bar"] - alert["reference_ts"]) / 60_000
        room = 100 * (event["threshold"] / alert["reference_open"] - 1)
        value = {"signal_ts": alert["signal_ts"], "reference_ts": alert["reference_ts"],
                 "lead_minutes": lead, "remaining_pct": room}
        if first is None:
            first = value
        if lead >= 60 and room >= 3:
            early = value
            break
    return {**event, "first_alert": first, "early_alert": early}


def assess(alerts, events, outcomes, start, end):
    by_symbol = defaultdict(list)
    rows = []
    for alert in alerts:
        row = {**alert, "reference_ts": alert["signal_ts"] + Q}
        known = outcomes.get((alert["symbol"], alert["signal_ts"]))
        if known is not None:
            row.update(known)
            by_symbol[alert["symbol"]].append(row)
        row["outcome_known"] = known is not None
        rows.append(row)
    ref_times = {s: [a["reference_ts"] for a in group] for s, group in by_symbol.items()}
    captures = [assess_event(e, by_symbol.get(e["symbol"], []), ref_times.get(e["symbol"], [])) for e in events]
    daily = Counter(a["signal_ts"] // DAY for a in rows)
    daily_counts = [daily[day] for day in range(start // DAY, end // DAY)]
    return {"alerts": rows, "events": captures, "daily_counts": daily_counts}


def summarize(alerts, events, daily):
    known = sum(a["outcome_known"] for a in alerts)
    hits = sum(a.get("first_ten_bar") is not None for a in alerts)
    captured = [e for e in events if e["first_alert"] is not None]
    early = [e for e in events if e["early_alert"] is not None]
    lead = [e["first_alert"]["lead_minutes"] for e in captured]
    return {"alerts": len(alerts), "known_alerts": known, "unobserved_alerts": len(alerts) - known,
            "alert_hits": hits, "alert_misses": known - hits, "alert_hit_rate": hits / known if known else None,
            "events": len(events), "captured_events": len(captured), "early_events": len(early),
            "event_recall": len(captured) / len(events) if events else None,
            "early_event_recall": len(early) / len(events) if events else None,
            "first_capture_median_lead_minutes": median(lead) if lead else None,
            "evaluated_utc_days": len(daily), "alert_days": sum(n > 0 for n in daily),
            "alerts_per_day": mean(daily) if daily else None,
            "median_daily_alerts": median(daily) if daily else None,
            "p90_daily_alerts": sorted(daily)[math.ceil(0.9 * len(daily)) - 1] if daily else None}


def run(args):
    plan_path, old_path = HERE / "plan.json", COST / "results.json"
    plan, previous = read(plan_path), read(old_path)
    original = read(REENTRY / "plan.json")
    nov = read(NOVEMBER / "plan.json")
    signal_path = ROOT / nov["signal_plan"]
    assert previous["signal_plan_sha256"] == digest(signal_path)
    signal_config = read(signal_path)
    nov_ledger = NOVEMBER / "ledgers.json.gz"
    known_nov = unpack(nov_ledger)
    extra = {"evaluation_utc": nov["evaluation_window_utc"]}
    inputs = chain(frozen_inputs(args, original), fresh_inputs(args),
                   [("november", extra, load_inputs(nov, args.autumn_cache, args.november_cache))])
    per_window, details = {}, {}
    for name, window, raw in inputs:
        assert window == previous["windows"][name]
        start, end = map(millis, window["evaluation_utc"])
        assert start % DAY == end % DAY == 0
        purge = original["purge_minutes"] * 60_000
        hourly = {s: hourly_from_quarters(group) for s, group in raw.items()}
        alerts = parent_signals(raw, hourly, start, end, signal_config, purge)
        if name == "november":
            assert alerts == known_nov["parents"]
        assert len(alerts) == previous["results"][name]["parent_signals"]
        assert alerts == sorted(alerts, key=lambda a: (a["signal_ts"], a["order"]))
        events, outcomes, eligible = price_events_and_alert_outcomes(raw, alerts, start, end, purge, signal_config)
        details[name] = {"ranked": assess(alerts, events, outcomes, start, end),
                         "cooldown_6h": assess(deduplicate_alerts(alerts, 6 * H), events, outcomes, start, end)}
        per_window[name] = {"eligible_price_slots": eligible, **{k: summarize(v["alerts"], v["events"], v["daily_counts"])
                                                                for k, v in details[name].items()}}
        print(name, per_window[name], flush=True)
    pooled = {}
    for arm in ARMS:
        groups = [details[n][arm] for n in previous["main_windows"]]
        pooled[arm] = summarize(*[[item for group in groups for item in group[key]]
                                  for key in ("alerts", "events", "daily_counts")])
    b, c = (pooled[arm] for arm in ARMS)
    checks = {"at_least_25pct_fewer_alerts": 4 * c["alerts"] <= 3 * b["alerts"],
              "retains_90pct_any_events": b["captured_events"] > 0 and 10 * c["captured_events"] >= 9 * b["captured_events"],
              "retains_90pct_early_events": b["early_events"] > 0 and 10 * c["early_events"] >= 9 * b["early_events"],
              "hit_rate_not_reduced": c["alert_hit_rate"] is not None and
              b["alert_hit_rate"] is not None and c["alert_hit_rate"] >= b["alert_hit_rate"]}
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", {"plan_sha256": digest(plan_path), "script_sha256": digest(Path(__file__)),
          "prior_replay_sha256": digest(old_path), "original_november_ledger_sha256": digest(nov_ledger),
          "main_windows": previous["main_windows"], "windows": per_window, "pooled": pooled,
          "cooldown_review": {"passes": all(checks.values()), "checks": checks}})
    (args.output / "observations.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
    print("Pooled", pooled, "Review", checks, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "june", "july", "august", "autumn", "november"):
        parser.add_argument(f"--{name}-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
