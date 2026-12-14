"""Bound funding on fixed Alpha simulation ledgers. Does not resize or rerank trades."""
import argparse
from bisect import bisect_left, bisect_right
from collections import defaultdict
import hashlib
import json
from math import isfinite
from pathlib import Path
from statistics import mean, median
import time
from urllib.parse import urlencode

from fetch_market import API, H, request, store, unpack

MINUTE = 60_000
MAX_GAP = 8 * H + MINUTE


def download(symbol, start, end):
    rows = []
    cursor = start
    while cursor < end:
        query = urlencode(dict(symbol=symbol, startTime=cursor, endTime=end-1, limit=200))
        # Serial requests. Stay below 500 calls per five minutes, even with fast responses.
        page = json.loads(request(API + "fundingRate?" + query))
        time.sleep(.8)
        if not isinstance(page, list) or len(page) > 200:
            raise ValueError("Invalid funding response")
        for r in page:
            if r["symbol"] != symbol or not cursor <= r["fundingTime"] < end:
                raise ValueError("Invalid funding page order or range")
            cursor = r["fundingTime"] + 1
            rows.append(r)
        if len(page) < 200:
            break
    return rows


def funding_index(symbol, records, first, last):
    """Validate coverage over the trade range, including settlement timestamps."""
    times, rates = [], []
    for row in records:
        ts = row["fundingTime"]
        rate, mark = float(row["fundingRate"]), float(row["markPrice"])
        if (row["symbol"] != symbol or not isfinite(mark) or not mark > 0 or not isfinite(rate)
                or not isinstance(ts, int) or (times and ts <= times[-1])):
            raise ValueError("Invalid funding record for " + symbol)
        times.append(ts)
        rates.append(rate * mark)
    if (not times or times[0] > first + MAX_GAP or times[-1] < last - MAX_GAP
            or any(b-a > MAX_GAP and b > first and a < last for a, b in zip(times, times[1:]))):
        raise ValueError("Incomplete funding coverage for " + symbol)
    return times, rates


def funding_bounds(trade, index):
    """Return lower/upper signed payments in R. Boundary settlements are uncertain."""
    times, rates = index
    entry, earliest, latest = trade["entry_ts"], trade["exit_ts_min"], trade["exit_ts"]
    quantity = trade["notional"] / trade["entry_fill"]
    signed = (-1 if trade["side"] == "多" else 1) * quantity / trade["risk_budget"]
    low = high = 0.0
    for i in range(bisect_left(times, entry-MINUTE), bisect_right(times, latest+MINUTE)):
        payment = rates[i] * signed
        if entry+MINUTE < times[i] < earliest-MINUTE:
            low += payment
            high += payment
        else:
            low += min(0, payment)
            high += max(0, payment)
    return low, high


def concentration(rows):
    """Fixed-ledger sensitivity before funding. Do not backfill freed capacity."""
    ranked = sorted(rows, key=lambda t: t["R"], reverse=True)
    by_symbol = defaultdict(float)
    for t in ranked:
        by_symbol[t["symbol"]] += t["R"]
    top = max(by_symbol, key=by_symbol.get, default=None)
    other = [t["R"] for t in ranked if t["symbol"] != top]
    return dict(median_R=median(t["R"] for t in ranked) if ranked else None,
                mean_R_ex_top3=mean(t["R"] for t in ranked[3:]) if len(ranked) > 3 else None,
                top3=[{k: t[k] for k in ("symbol", "signal_ts", "R")} for t in ranked[:3]],
                top_symbol=top, mean_R_ex_top_symbol=mean(other) if other else None)


def sensitivity(study_dir, cache, fetch=False):
    summary_path = study_dir / "entry_summary.json"
    ledger_path = study_dir / "entries.json.gz"
    summary = json.loads(summary_path.read_text())
    ledgers = unpack(ledger_path)["ledgers"]
    trades = defaultdict(list)
    for window in ledgers.values():
        for groups in window.values():
            for rows in groups["all"].values():
                for row in rows:
                    trades[row["symbol"]].append(row)
    indexes, hashes = {}, {}
    if fetch:
        cache.mkdir(exist_ok=True, parents=True)
    for symbol, rows in sorted(trades.items()):
        path = cache / (symbol + ".json.gz")
        first, last = min(t["entry_ts"] for t in rows), max(t["exit_ts"] for t in rows)
        cached = path.exists()
        if not cached and not fetch:
            raise ValueError("Missing funding file: " + path.name)
        records = unpack(path) if cached else download(symbol, summary["start_ms"], summary["end_ms"])
        indexes[symbol] = funding_index(symbol, records, first, last)
        if not cached:
            store(path, json.dumps(records, allow_nan=False).encode())
        hashes[symbol] = hashlib.sha256(path.read_bytes()).hexdigest()
    results = {}
    for name, window in ledgers.items():
        results[name] = {}
        for arm, groups in window.items():
            results[name][arm] = {}
            for cost, rows in groups["all"].items():
                bounds = [funding_bounds(t, indexes[t["symbol"]]) for t in rows]
                after = [mean(t["R"] + b[i] for t, b in zip(rows, bounds)) if rows else None
                         for i in (0, 1)]
                results[name][arm][cost] = dict(trades=len(rows), uncertain=sum(a != b for a, b in bounds),
                                                mean_R_low=after[0], mean_R_high=after[1],
                                                before_funding=concentration(rows))
    report = dict(fixed_ledger=True, boundary_ms=MINUTE, funding_files=hashes, windows=results,
                  ledger_sha256=hashlib.sha256(ledger_path.read_bytes()).hexdigest())
    (study_dir / "funding_sensitivity.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    parser.add_argument("cache", type=Path, help="Separate funding cache per evaluation date range.")
    parser.add_argument("--download", action="store_true", help="Fetch uncached settlement histories.")
    args = parser.parse_args()
    sensitivity(args.study, args.cache, args.download)
    print(args.study / "funding_sensitivity.json")
