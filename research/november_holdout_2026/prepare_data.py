"""Freeze the roster using October only, then obtain the declared daily files."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
from pathlib import Path
import statistics
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "bn_phase_engine"))

from alpha_universe import membership
from archive_cache import load_month
from historical_replay import millis
from instrument_identity import historical_identity
from stream_history import DAY, HistoryLoader

Q = 900_000


def read(path):
    return json.loads(path.read_text())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def freeze(plan, cache):
    selection_start, selection_end = map(millis, plan["selection_window_utc"])
    evaluation_start = millis(plan["evaluation_window_utc"][0])
    config = plan["cohort"]
    snapshot = ROOT / config["snapshot"]
    previous = ROOT / config["october_archives"]
    groups, _ = membership(read(snapshot), evaluation_start)
    expected = list(range(selection_start, selection_end, Q))
    candidates = []
    for record in read(previous)["archive_inputs"]:
        symbol = record["symbol"]
        if (record["month"] != "2026-10" or record["status"] != "ok"
                or symbol in config["exclude"] or symbol[:-4] not in groups
                or not historical_identity(symbol, evaluation_start)["allowed"]):
            continue
        bars = [b for b in load_month(cache, record) if selection_start <= b[0] < selection_end]
        if [b[0] for b in bars] != expected:
            continue
        daily = Counter()
        for bar in bars:
            daily[bar[0] // DAY] += bar[7]
        volume = statistics.median(daily.values())
        if volume >= config["min_median_daily_quote"]:
            candidates.append({
                "symbol": symbol, "oct_median_daily_quote": volume,
                "october_file": record["file"], "october_sha256": record["sha256"],
                "alpha_id": groups[symbol[:-4]][0]["alphaId"],
            })
    candidates.sort(key=lambda c: (-c["oct_median_daily_quote"], c["symbol"]))
    count = config["count"]
    if len(candidates) < count:
        raise ValueError(f"Only {len(candidates)} roster candidates passed October preflight")
    ranks = [(2 * i + 1) * len(candidates) // (2 * count) for i in range(count)]
    return {
        "plan_sha256": digest(HERE / "plan.json"),
        "alpha_snapshot_sha256": digest(snapshot),
        "prior_archive_manifest_sha256": digest(previous),
        "selection_eligible_count": len(candidates),
        "cohort": [{"liquidity_rank": i + 1, **candidates[i]} for i in ranks],
    }


def fetch(plan, cohort, cache, workers):
    start, end = map(millis, plan["evaluation_window_utc"])
    days = [dt.datetime.fromtimestamp(t / 1000, dt.timezone.utc).date().isoformat()
            for t in range(start, end, DAY)]
    jobs = [(item["symbol"], "15m", day) for item in cohort for day in days]
    loader = HistoryLoader(cache, rest_enabled=False, timeout=12)
    records = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for source in pool.map(loader.archive, jobs):
            records.append({k: v for k, v in source.items() if k != "rows"})
            if len(records) % 32 == 0:
                print("Archives", len(records), "/", len(jobs),
                      dict(Counter(r["status"] for r in records)), flush=True)
    return records


def pin_manifest(path, roster_hash, records):
    if path.exists():
        previous = read(path)
        if previous["cohort_sha256"] != roster_hash:
            raise ValueError("Archive manifest belongs to another roster")
        pinned = {(r["symbol"], r["day"]): r for r in previous["archives"]}
        for i, record in enumerate(records):
            old = pinned.get((record["symbol"], record["day"]))
            if old and old["status"] == record["status"] == "ok":
                if old["sha256"] != record["sha256"]:
                    raise ValueError(f"Publisher archive changed: {record['file']}")
                records[i] = old
        if all(r["status"] == "ok" for r in previous["archives"]):
            return
    write(path, {"cohort_sha256": roster_hash, "archives": records})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--october-cache", type=Path, required=True)
    parser.add_argument("--daily-cache", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--freeze-only", action="store_true")
    args = parser.parse_args()
    plan = read(HERE / "plan.json")
    roster = freeze(plan, args.october_cache)
    path = HERE / "cohort.json"
    if path.exists() and read(path) != roster:
        raise SystemExit("Frozen roster changed")
    if not path.exists():
        write(path, roster)
    print("Eligible", roster["selection_eligible_count"],
          "frozen", [r["symbol"] for r in roster["cohort"]], flush=True)
    if not args.freeze_only:
        records = fetch(plan, roster["cohort"], args.daily_cache, args.workers)
        pin_manifest(HERE / "archives.json", digest(path), records)
        print(dict(Counter(r["status"] for r in records)), flush=True)
        raise SystemExit(0 if all(r["status"] == "ok" for r in records) else 2)
