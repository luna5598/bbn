"""Check the fixed breach-depth direction on three new reentry windows."""
from __future__ import annotations

import argparse
from collections import Counter
import gzip
import json
from pathlib import Path

from study_confirmation import HERE, REENTRY, STOP, UNFILLED, WINNER, digest, metrics, read, reconstruct, symbol_sensitivity, write
from replay_reentry import BREADTH, CLOSE_STRENGTH, NOVEMBER, ROOT, compare, month_inputs
from replay_exit import PRELAUNCH, june_inputs
from replay_filter import load_july


def fresh_inputs(args):
    june = read(PRELAUNCH / "plan.json")
    yield "june", june["validation_window"], june_inputs(june, args.june_cache)
    july = load_july(read(CLOSE_STRENGTH / "plan.json"), args.july_cache)
    yield "july", read(BREADTH / "plan.json")["windows"]["july_discovery"], july
    august_plan = BREADTH / "mixed_exclusion_plan.json"
    manifest = read(BREADTH / "august_inputs.json")
    assert manifest["plan_sha256"] == digest(august_plan)
    assert manifest["roster_source_sha256"] == digest(CLOSE_STRENGTH / "july_inputs.json")
    august = read(august_plan)["window"]
    records = {(r["symbol"], r["month"]): r for r in manifest["archives"]}
    yield "august", august, month_inputs(args.august_cache, july, august, records)


def run(args):
    plan_path, initial_path = HERE / "followup_plan.json", HERE / "results.json"
    plan, initial = read(plan_path), read(initial_path)
    assert initial["discovery"]["selected"] is None
    reentry = read(REENTRY / "plan.json")
    assert set(plan["months"]).isdisjoint(reentry["diagnostics"] + reentry["validation"])
    nov = read(NOVEMBER / "plan.json")
    cfg, signal_cfg = read(ROOT / nov["execution_plan"]), read(ROOT / nov["signal_plan"])
    old_path = PRELAUNCH / "ledgers.json.gz"
    old = json.loads(gzip.decompress(old_path.read_bytes()))
    feature, direction = plan["feature"], plan["direction"]
    data, by_month = {}, {}
    for name, window, raw in fresh_inputs(args):
        stats, detail = compare(raw, window, reentry, cfg, signal_cfg)
        for cost in cfg["scenarios"]:
            c = cost["name"]
            assert detail[c]["baseline"]["ledger"] == old[name]["portfolios"][f"baseline/{c}"]["ledger"]
        rows = reconstruct(raw, detail["double_cost"])
        counts = Counter(r["outcome"] for r in rows)
        stress = stats["costs"]["double_cost"]
        attr = stress["attribution"]
        assert len(rows) - counts[UNFILLED] == attr["reentries"]
        assert counts[WINNER] == attr["positive_two_leg_episodes"] and counts[STOP] == attr["repeat_initial_stops"]
        by_month[name] = {"outcomes": dict(counts), "breach_depth": metrics(rows, feature, direction),
                          "baseline_double_cost_return_pct": stress["baseline"]["return_pct"],
                          "unfiltered_reentry_double_cost_return_pct": stress["reentry"]["return_pct"]}
        data[name] = rows
    assert list(data) == plan["months"]
    rows = [r for group in data.values() for r in group]
    pooled = metrics(rows, feature, direction)
    pooled["leave_one_symbol_out"] = symbol_sensitivity(rows, feature, direction)
    support = sum((s["breach_depth"]["extreme_auc"] or 0) > 0.5 and
                  min(s["breach_depth"]["counts"][WINNER], s["breach_depth"]["counts"][STOP]) >= 2
                  for s in by_month.values())
    checks = {"extreme_auc": (pooled["extreme_auc"] or 0) >= 0.65, "all_fills_auc": (pooled["all_fills_auc"] or 0) >= 0.60,
              "at_least_8_per_class": min(pooled["counts"][WINNER], pooled["counts"][STOP]) >= 8,
              "direction_in_two_months": support >= 2}
    result = {"plan_sha256": digest(plan_path), "script_sha256": digest(Path(__file__)),
              "initial_study_sha256": digest(initial_path), "reentry_replay_sha256": digest(REENTRY / "replay_reentry.py"),
              "baseline_ledgers_sha256": digest(old_path), "by_month": by_month, "pooled": pooled,
              "supported_months": support, "gate": {"passes": all(checks.values()), "checks": checks}}
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "followup_results.json", result)
    (args.output / "followup_observations.json.gz").write_bytes(gzip.compress(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), mtime=0))
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("june", "july", "august"):
        parser.add_argument(f"--{name}-cache", required=True, type=Path)
    parser.add_argument("--output", type=Path, default=HERE)
    run(parser.parse_args())
