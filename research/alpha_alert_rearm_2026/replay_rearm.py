"""Compare fixed alert cooldown with a closed-price pullback and recovery."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
from itertools import chain
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
ALERTS = HERE.parent / "alpha_alert_quality_2026"
sys.path.insert(0, str(ALERTS))
from audit_alerts import H, NOVEMBER, Q, REENTRY, assess, digest, fresh_inputs, frozen_inputs, load_inputs, millis, read, summarize, unpack, write
from study import quarter_atr

ALERT_FIELDS = ("symbol", "signal_ts", "order", "first_seen_ts", "impulse_period")
EVENT_FIELDS = ("symbol", "reference_ts", "reference_open", "threshold", "first_hit_bar")


def pullback_peak(quotes, sent, next_alert, atr):
    """Lock the preceding peak at the first qualifying, already closed drawdown."""
    origin = quotes.get(sent - Q)
    if atr is None or atr <= 0 or origin is None or origin[6] + 1 != sent:
        return None
    peak, pullback = origin[4], None
    for open_ts in range(sent, next_alert - Q, Q):
        row = quotes.get(open_ts)
        if row is None or row[6] + 1 != open_ts + Q:
            return None
        close = row[4]
        if pullback is None and peak - close >= atr:
            pullback = {"peak": peak, "pullback_close_ts": open_ts + Q, "pullback_close": close}
        peak = max(peak, close)
    return pullback


def rearm(alerts, raw):
    grid = {s: {bar[0]: bar for bar in bars} for s, bars in raw.items()}
    opens = {s: list(quotes) for s, quotes in grid.items()}
    state, emitted, decisions = {}, [], []
    for alert in alerts:
        symbol, ts = alert["symbol"], alert["signal_ts"]
        previous = state.get(symbol)
        prior_ts, atr = previous if previous else (None, None)
        price = grid[symbol].get(ts - Q)
        pullback = None
        if previous is None:
            reason = "first"
        elif ts - prior_ts >= 6 * H:
            reason = "expired"
        else:
            pullback = pullback_peak(grid[symbol], prior_ts, ts, atr)
            reason = ("rearmed" if pullback is not None and price is not None and
                      price[6] + 1 == ts and price[4] > pullback["peak"] else "suppressed")
        decisions.append({**alert, "reason": reason, "previous_sent_ts": prior_ts, "frozen_atr": atr,
                          "pullback": pullback, "latest_close": price[4] if price is not None else None})
        if reason != "suppressed":
            emitted.append(alert)
            state[symbol] = (ts, quarter_atr(raw[symbol], opens[symbol], ts))
    return emitted, decisions


def recovered_events(fixed, challenger):
    counts = Counter()
    for old, new in zip(fixed, challenger, strict=True):
        assert all(old[k] == new[k] for k in EVENT_FIELDS)
        for tag, kind in (("first_alert", "any"), ("early_alert", "early")):
            counts[f"recovered_{kind}"] += old[tag] is None and new[tag] is not None
            counts[f"lost_{kind}"] += old[tag] is not None and new[tag] is None
    return dict(counts)


def compare(raw, window, archived, prior):
    start, end = map(millis, window["evaluation_utc"])
    baseline = archived["ranked"]
    alerts = [{k: row[k] for k in ALERT_FIELDS} for row in baseline["alerts"]]
    events = [{k: row[k] for k in EVENT_FIELDS} for row in baseline["events"]]
    outcomes = {(r["symbol"], r["signal_ts"]): {"reference_open": r["reference_open"], "first_ten_bar": r["first_ten_bar"]}
                for r in baseline["alerts"] if r["outcome_known"]}
    assert assess(alerts, events, outcomes, start, end) == baseline
    for arm in ("ranked", "cooldown_6h"):
        data = archived[arm]
        assert summarize(data["alerts"], data["events"], data["daily_counts"]) == prior[arm]
    selected, decisions = rearm(alerts, raw)
    replay = assess(selected, events, outcomes, start, end)
    counts = Counter(d["reason"] for d in decisions)
    differences = recovered_events(archived["cooldown_6h"]["events"], replay["events"])
    return {**summarize(replay["alerts"], replay["events"], replay["daily_counts"]),
            "decisions": dict(counts), "changes_vs_fixed": differences}, {"replay": replay, "decisions": decisions}


def run(args):
    plan_path, prior_path = HERE / "plan.json", ALERTS / "results.json"
    prior = read(prior_path)
    original = read(REENTRY / "plan.json")
    nov = read(NOVEMBER / "plan.json")
    stored_path = ALERTS / "observations.json.gz"
    archived = unpack(stored_path)
    extra = {"evaluation_utc": nov["evaluation_window_utc"]}
    inputs = chain(frozen_inputs(args, original), fresh_inputs(args),
                   [("november", extra, load_inputs(nov, args.autumn_cache, args.november_cache))])
    results, details = {}, {}
    for name, window, raw in inputs:
        results[name], details[name] = compare(raw, window, archived[name], prior["windows"][name])
        print(name, results[name], flush=True)
    main = prior["main_windows"]
    pooled = summarize(*[[x for n in main for x in details[n]["replay"][key]]
                         for key in ("alerts", "events", "daily_counts")])
    previous = prior["pooled"]["ranked"]
    fixed = prior["pooled"]["cooldown_6h"]
    changes, decisions = Counter(), Counter()
    for name in main:
        changes.update(results[name]["changes_vs_fixed"])
        decisions.update(results[name]["decisions"])
    checks = {"at_least_10pct_fewer_alerts": 10 * pooled["alerts"] <= 9 * previous["alerts"],
              "retains_90pct_any_events": 10 * pooled["captured_events"] >= 9 * previous["captured_events"],
              "retains_90pct_early_events": 10 * pooled["early_events"] >= 9 * previous["early_events"],
              "hit_rate_within_one_point": pooled["alert_hit_rate"] >= previous["alert_hit_rate"] - 0.01}
    out = {"plan_sha256": digest(plan_path), "script_sha256": digest(Path(__file__)),
           "prior_summary_sha256": digest(prior_path), "prior_labels_sha256": digest(stored_path),
           "main_windows": main, "windows": results,
           "pooled": {"ranked": previous, "fixed_6h": fixed, "rearm": pooled},
           "decision_counts": dict(decisions), "changes_vs_fixed": dict(changes),
           "review": {"passes": all(checks.values()), "checks": checks}}
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", out)
    (args.output / "observations.json.gz").write_bytes(gzip.compress(
        json.dumps(details, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
    print("Pooled", pooled, "Changes", dict(changes), "Review", checks, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "june", "july", "august", "autumn", "november"):
        parser.add_argument(f"--{name}-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
