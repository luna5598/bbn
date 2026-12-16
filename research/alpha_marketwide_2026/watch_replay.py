"""Count opt-in B observations against completed regime_check segments, offline."""
import argparse
from itertools import groupby
import json
from pathlib import Path

import entry_grade as G
import first_move as F
from paper_runner import watch_candidates
import regime_check as R


def replay(rows):
    """Only A fills use slots. Apply the same ordering and per-symbol cooldown as tick."""
    active, last = {}, {}
    entries, observations = [], []
    ordered = sorted(rows, key=lambda r: (r["entry_ts"], r["order"], r["symbol"], r["signal_ts"], r["route"]))
    for now, batch in groupby(ordered, key=lambda r: r["entry_ts"]):
        active = {s: end for s, end in active.items() if end > now}
        candidates = []
        for row in batch:
            symbol = row["symbol"]
            if symbol in active or len(active) >= 4:
                continue
            if row["side"] == "空" and (R.vote_label(row) == "unknown" or R.skip_short(row)):
                continue
            if row["grade"] == "A":
                entries.append(row)
                active[symbol] = now+row["outcomes"][G.POLICY]["minute"]*F.MINUTE
            else:
                candidates.append(row)
        observations.extend(watch_candidates(candidates, active, last, now))
    return entries, observations


def summarize(rows):
    return dict(count=len(rows), long=sum(r["side"] == "多" for r in rows),
                short=sum(r["side"] == "空" for r in rows),
                first_15m=sum(F.within(r, "race", 15) for r in rows))


def evaluate(folders):
    entries, observations = [], []
    start = end = snapshot = None
    for folder in folders:
        meta = json.loads((folder/"regime_summary.json").read_text(encoding="utf-8"))
        path = folder/"regime_trades.json.gz"
        if meta["policy"] != G.POLICY or R.digest(path) != meta["trades_sha256"]:
            raise ValueError(f"Unexpected policy or ledger checksum in {folder}")
        if start is None:
            start, snapshot = meta["start"], meta["snapshot_sha256"]
        elif end != meta["start"] or snapshot != meta["snapshot_sha256"]:
            raise ValueError("Expected consecutive segments from one snapshot in date order")
        end = meta["end"]
        a, b = replay(R.unpack(path))
        entries.extend(a)
        observations.extend(b)
    return dict(days=(end-start)/F.DAY, paper_a=summarize(entries), watch_b=summarize(observations))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", type=Path, nargs="+", help="Consecutive regime output folders")
    print(json.dumps(evaluate(parser.parse_args().folders), indent=2))
