"""Describe decision-time reclaim features in the frozen reentry ledger."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
from statistics import median
import sys

HERE = Path(__file__).resolve().parent
REENTRY = HERE.parent / "alpha_stop_reentry_2026"
sys.path.insert(0, str(REENTRY))
from replay_reentry import H, Q, ROOT, digest, frozen_inputs, legs, parent_key, read, write
from study import quarter_atr

FEATURES = {"reclaim_margin_atr": 1, "reclaim_volume_ratio": 1, "reclaim_close_location": 1, "breach_depth_atr": -1}
WINNER, STOP, OTHER, UNFILLED = "two_leg_winner", "repeat_initial_stop", "other_fill", "unfilled"


def decision_features(bars, stop, decision, level, stop_price, atr):
    if not 0 < decision - stop <= 2 * H:
        raise ValueError("Reclaim must follow the realized stop within two hours")
    confirmation = bars[decision - Q]
    assert confirmation[6] + 1 == decision and confirmation[4] > level
    previous = median(bars[t][7] for t in range(decision - 9 * Q, decision - Q, Q))
    high, low, close = confirmation[2:5]
    below = min(stop_price, *(bars[t][3] for t in range(stop, decision, Q)))
    return {"reclaim_margin_atr": (close - level) / atr,
            "reclaim_volume_ratio": confirmation[7] / previous if previous > 0 else None,
            "reclaim_close_location": (close - low) / (high - low) if high > low else 0.5,
            "breach_depth_atr": max(0.0, level - below) / atr}


def outcome(first, retry):
    if retry is None:
        return UNFILLED, None
    pnl = first["pnl"] + retry["pnl"]
    stopped = retry["reason"] == "stop"
    assert not (pnl > 0 and stopped)
    return (WINNER if pnl > 0 else STOP if stopped else OTHER), pnl


def reconstruct(raw, detail):
    primary, retries = legs(detail["reentry"]["ledger"])
    planned = {parent_key(a): a for a in detail["audits"] if a["status"] == "order_planned"}
    assert retries.keys() <= planned.keys() <= primary.keys()
    tails = {parent_key(a) for a in detail["large_moves_after_stop"] if a["covered_first_hit_bar"]}
    series = {s: {r[0]: r for r in bars} for s, bars in raw.items()}
    records = []
    for key, audit in sorted(planned.items()):
        symbol, ts = key
        bars, first, retry = series[symbol], primary[key], retries.get(key)
        atr = quarter_atr(raw[symbol], list(bars), ts)
        assert atr is not None and atr > 0
        stop, decision = audit["stop_latest_ts"], audit["decision_ts"]
        assert first["reason"] == "stop" and stop == first["exit_ts"] <= first["entry_ts"] + H
        assert audit["retry_entry_ts"] == decision + Q
        if retry is not None:
            assert retry["decision_ts"] == decision and retry["entry_ts"] == decision + Q
        features = decision_features(bars, stop, decision, audit["breakout_high"], audit["raw_stop_price"], atr)
        label, pnl = outcome(first, retry)
        records.append({"symbol": symbol, "signal_ts": ts, "stop_ts": stop, "decision_ts": decision,
                        "planned_entry_ts": audit["retry_entry_ts"], "breakout_high": audit["breakout_high"],
                        "raw_stop_price": audit["raw_stop_price"], "source_atr": atr, "features": features,
                        "outcome": label, "first_net_pnl": first["pnl"],
                        "retry_net_pnl": retry["pnl"] if retry is not None else None, "two_leg_net_pnl": pnl,
                        "covered_large_move": key in tails})
    return records


def directional_auc(positive, negative, direction):
    if not positive or not negative:
        return None
    wins = sum(1.0 if direction * (p - n) > 0 else 0.5 if p == n else 0.0 for p in positive for n in negative)
    return wins / (len(positive) * len(negative))


def metrics(rows, feature, direction):
    groups = {label: [r["features"][feature] for r in rows if r["outcome"] == label and
                     r["features"][feature] is not None] for label in (WINNER, STOP, OTHER)}
    positive, stopped, other = groups[WINNER], groups[STOP], groups[OTHER]
    return {"extreme_auc": directional_auc(positive, stopped, direction),
            "all_fills_auc": directional_auc(positive, stopped + other, direction),
            "counts": {k: len(v) for k, v in groups.items()},
            "medians": {k: median(v) if v else None for k, v in groups.items()}}


def summarize(rows):
    return {"outcomes": dict(Counter(r["outcome"] for r in rows)),
            "features": {name: metrics(rows, name, sign) for name, sign in FEATURES.items()}}


def symbol_sensitivity(rows, feature, direction):
    symbols = sorted({r["symbol"] for r in rows if r["outcome"] in (WINNER, STOP)})
    checks = {s: metrics([r for r in rows if r["symbol"] != s], feature, direction)["extreme_auc"] for s in symbols}
    known = [(auc, s) for s, auc in checks.items() if auc is not None]
    if not known:
        return {"defined_exclusions": 0, "tested_symbols": len(symbols)}
    lo, hi = min(known), max(known)
    return {"defined_exclusions": len(known), "tested_symbols": len(symbols), "min_auc": lo[0],
            "max_auc": hi[0], "min_when_excluding": lo[1], "max_when_excluding": hi[1]}


def select(windows):
    by_month = {k: summarize(rows) for k, rows in windows.items()}
    pooled_rows = [r for rows in windows.values() for r in rows]
    pooled = summarize(pooled_rows)
    eligible = []
    for feature, direction in FEATURES.items():
        x = pooled["features"][feature]
        supported = sum(m["extreme_auc"] is not None and m["extreme_auc"] > 0.5 and
                        min(m["counts"][WINNER], m["counts"][STOP]) >= 2
                        for m in (s["features"][feature] for s in by_month.values()))
        x["supported_months"] = supported
        x["leave_one_symbol_out"] = symbol_sensitivity(pooled_rows, feature, direction)
        if ((x["extreme_auc"] or 0) >= 0.65 and (x["all_fills_auc"] or 0) >= 0.60 and supported >= 3):
            eligible.append(feature)
    chosen = None
    if eligible:
        feature = max(eligible, key=lambda f: pooled["features"][f]["extreme_auc"])
        cutoff = median(r["features"][feature] for r in pooled_rows if
                        r["outcome"] != UNFILLED and r["features"][feature] is not None)
        chosen = {"feature": feature, "direction": FEATURES[feature], "cutoff": cutoff}
    return {"by_month": by_month, "pooled": pooled, "selected": chosen}


def fixed_split(rows, chosen):
    feature, direction, cutoff = chosen["feature"], chosen["direction"], chosen["cutoff"]
    rows = [r for r in rows if r["outcome"] != UNFILLED]
    kept = [r for r in rows if r["features"][feature] is not None and direction * (r["features"][feature] - cutoff) >= 0]
    return {"fills": len(kept), "two_leg_winners": sum(r["outcome"] == WINNER for r in kept),
            "repeat_initial_stops": sum(r["outcome"] == STOP for r in kept),
            "retry_net_pnl": sum(r["retry_net_pnl"] for r in kept),
            "covered_large_moves": sum(r["covered_large_move"] for r in kept),
            "total_fills": len(rows), "total_retry_net_pnl": sum(r["retry_net_pnl"] for r in rows),
            "total_covered_large_moves": sum(r["covered_large_move"] for r in rows)}


def validate(windows, chosen):
    by_month = {k: summarize(rows) for k, rows in windows.items()}
    rows = [r for group in windows.values() for r in group]
    pooled = summarize(rows)
    for name, direction in FEATURES.items():
        pooled["features"][name]["leave_one_symbol_out"] = symbol_sensitivity(rows, name, direction)
    result = {"by_month": by_month, "pooled": pooled}
    if chosen is None:
        return {**result, "gate": {"passes": False, "status": "no_discovery_feature_qualified"}}
    feature = chosen["feature"]
    x = pooled["features"][feature]
    gate = {"pooled_extreme_auc": (x["extreme_auc"] or 0) >= 0.65, "pooled_all_fills_auc": (x["all_fills_auc"] or 0) >= 0.60,
            "direction_replicates_each_month": all((s["features"][feature]["extreme_auc"] or 0) > 0.5 for s in by_month.values()),
            "minimum_class_support": min(x["counts"][WINNER], x["counts"][STOP]) >= 8}
    return {**result, "gate": {"passes": all(gate.values()), "checks": gate}, "fixed_ledger_split": fixed_split(rows, chosen)}


def run(args):
    plan_path, old_path = HERE / "plan.json", REENTRY / "results.json"
    plan, old = read(plan_path), read(old_path)
    assert tuple(plan["features"]) == tuple(FEATURES)
    for p, checksum in old["archive_input_sha256"].items():
        assert digest(ROOT / p) == checksum
    ledger_path = REENTRY / "ledgers.json.gz"
    original = json.loads(gzip.decompress(ledger_path.read_bytes()))
    months, later = {}, {}
    original_plan = read(REENTRY / "plan.json")
    for name, _, raw in frozen_inputs(args, original_plan):
        if name == original_plan["validation"][0]:
            discovery = select(months)
        rows = reconstruct(raw, original[name]["double_cost"])
        s = old["results"][name]["costs"]["double_cost"]["attribution"]
        counts = Counter(r["outcome"] for r in rows)
        assert len(rows) - counts[UNFILLED] == s["reentries"]
        assert counts[WINNER] == s["positive_two_leg_episodes"] and counts[STOP] == s["repeat_initial_stops"]
        assert sum(r["covered_large_move"] for r in rows) == s["held_through_first_large_bar"]
        (months if name in original_plan["diagnostics"] else later)[name] = rows
    validation = validate(later, discovery["selected"])
    print("Discovery", discovery["pooled"], discovery["selected"], flush=True)
    print("Later", validation["pooled"], validation["gate"], flush=True)
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "results.json", {"plan_sha256": digest(plan_path), "script_sha256": digest(Path(__file__)),
          "prior_results_sha256": digest(old_path), "prior_ledger_sha256": digest(ledger_path),
          "discovery": discovery, "validation": validation})
    (args.output / "observations.json.gz").write_bytes(gzip.compress(
        json.dumps({**months, **later}, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("january", "february", "march", "april-may", "autumn"):
        parser.add_argument(f"--{name}-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
