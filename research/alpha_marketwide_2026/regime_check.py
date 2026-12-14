"""Offline Alpha regime tests on confirmed entries. No portfolio decision uses a path label."""
import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
import json
from pathlib import Path

import entry_grade as G
import first_move as F
from entry_context import change_oi, load_oi
from fetch_market import FIVE, H, Q, store, unpack
from first_move import MINUTE, P
from replay_entries import regime
from snapshot_study import jobs_for, read_symbol


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def lagged(decision):
    """The most recent five-minute boundary with at least five minutes to publish."""
    return decision//FIVE*FIVE-FIVE


def history(task):
    job, boundaries, quotes = task
    symbol = job[1]
    listed, quarters, _, five = read_symbol(job)
    closes = {b[0]+Q: b[4] for b in quarters if b[7] > 0}
    up = {}
    for t in boundaries:
        if (t >= listed and t in closes and t-4*H in closes and
                F.historical_identity(symbol, t)["allowed"]):
            up[t] = closes[t] > closes[t-4*H]
    prices = {b[0]+FIVE: b[4] for b in five if b[0]+FIVE in quotes and b[7] > 0}
    return symbol, up, prices


def minute_inputs(fill, grid):
    """Return the pre-decision buy share and a separate post-entry diagnostic."""
    t = fill["decision_ts"]
    bars = [grid[m] for m in range(t-FIVE, t, MINUTE)]
    quote = sum(b[7] for b in bars)
    share = sum(b[10] for b in bars)/quote if quote else None
    held = None
    if F.within(fill, "race", 15):
        bar = grid[fill["entry_ts"]+(fill["moves"]["race"]-1)*MINUTE]
        normalized, = F.normalized([bar], fill["side"], fill["opened"], fill["risk"])
        if normalized is None or normalized[1] < .5:
            raise ValueError("First touch does not match the minute archive")
        held = normalized[3] >= .5
    return share, held


def minute_features(task):
    cache, records, symbol, rows = task
    grid = F.minute_grid(cache, records, symbol, rows)
    return [minute_inputs(row, grid) for row in rows]


def context(symbol, at, peers, prices, oi, buy):
    """Features as of confirmation, with the signal symbol removed from breadth."""
    t = lagged(at)
    price = None
    if prices.get(t) and prices.get(t-H):
        price = 100*(prices[t]/prices[t-H]-1)
    others = len(peers)-int(symbol in peers)
    rising = sum(peers.values())-int(peers.get(symbol, False))
    return dict(quarter=at//Q*Q, peers=others, up=rising, market=regime(rising, others),
                lagged_ts=t, price_pct=price, oi_pct=change_oi(oi, t+FIVE), buy=buy)


def collect(snapshot, five, minutes, grade, oi, workers, download=False):
    meta = P.read(grade/"grade_summary.json")
    trades = grade/"grade_trades.json.gz"
    manifest = five/"manifest-5m.json"
    if (meta["policy"] != G.POLICY or meta["entry_delay_min"] != 1 or
            meta["snapshot_sha256"] != digest(snapshot) or meta["manifest_sha256"] != digest(manifest)
            or meta["trades_sha256"] != digest(trades)):
        raise ValueError("Mismatched grade inputs")
    rows = [r for r in unpack(trades) if r["arm"] == "baseline"]
    if G.metrics(F.constrained(rows, G.POLICY)) != meta["arms"]["baseline"]["all"]:
        raise ValueError("Baseline does not reproduce the input ledger")
    start, end = meta["start"], meta["end"]
    jobs = jobs_for(unpack(snapshot), five, P.read(manifest), start, end)
    groups, quotes = defaultdict(list), defaultdict(set)
    for r in rows:
        symbol, t = r["symbol"], r["decision_ts"]
        if (symbol not in jobs or not start <= r["signal_ts"] < t < end or
                r["entry_ts"] != t+MINUTE or r["clock"] != F.MIXED[r["route"]]):
            raise ValueError("Unexpected confirmation or fill")
        groups[symbol].append(r)
        quotes[symbol].update((lagged(t), lagged(t)-H))
    tasks, hashes = F.minute_tasks(dict(watches=groups), minutes)
    if any(meta["minute_sha256"].get(k) != v for k, v in hashes.items()):
        raise ValueError("Mismatched minute archives")
    boundaries = sorted({r["decision_ts"]//Q*Q for r in rows})
    peers, prices = defaultdict(dict), {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for symbol, up, series in pool.map(history, [(j, boundaries, quotes[s]) for s, j in jobs.items()]):
            for t, rising in up.items():
                peers[t][symbol] = rising
            prices[symbol] = series
        for task, observations in zip(tasks, pool.map(minute_features, tasks), strict=True):
            for row, (buy, held) in zip(task[-1], observations, strict=True):
                row["buy"], row["held_first"] = buy, held
    requests = [dict(symbol=r["symbol"], decision_ts=lagged(r["decision_ts"])+FIVE) for r in rows]
    interest, oi_hashes = load_oi(oi, requests, download, workers)
    for r in rows:
        symbol, t = r["symbol"], r["decision_ts"]
        r["context"] = context(symbol, t, peers[t//Q*Q], prices[symbol],
                               interest.get(symbol, {}), r.pop("buy"))
    header = dict(start=start, end=end, contracts=len(jobs), snapshot_sha256=meta["snapshot_sha256"],
                  grade_sha256=digest(grade/"grade_summary.json"), oi_sha256=oi_hashes)
    return header, rows


def adverse(c):
    """Short-side diagnostics. Unknown never counts as an opposing or favorable vote."""
    price, oi = c["price_pct"], c["oi_pct"]
    return dict(breadth=None if c["market"] == "unknown" else c["market"] == "broad_up",
                expansion=None if price is None or oi is None else price > 0 and oi > 0,
                buying=None if c["buy"] is None else c["buy"] >= .5)


def skip_short(row, rule="guard"):
    if row["side"] != "空":
        return False
    votes = adverse(row["context"])
    if rule == "guard":
        return None not in votes.values() and sum(votes.values()) >= 2
    return votes[rule] is True


def ledgers(rows):
    """Filter before capacity. The A-only book is a diagnostic, not the baseline."""
    def book(candidates):
        return F.constrained(candidates, G.POLICY)
    graded = [r for r in rows if r["grade"] == "A"]
    books = dict(baseline=book(rows), grade_a=book(graded),
                 grade_guard=book([r for r in graded if not skip_short(r)]))
    for rule in ("guard", "breadth", "expansion", "buying"):
        books[rule] = book([r for r in rows if not skip_short(r, rule)])
    return books


def key(r):
    return r["symbol"], r["signal_ts"], r["route"]


def changes(before, after):
    left, right = {key(r): r for r in before}, {key(r): r for r in after}
    if len(left) != len(before) or len(right) != len(after):
        raise ValueError("Duplicate entry in ledger")
    return dict(removed=G.metrics([r for k, r in left.items() if k not in right]),
                added=G.metrics([r for k, r in right.items() if k not in left]))


def groups(rows, classify):
    by_group = defaultdict(list)
    for r in rows:
        by_group[classify(r)].append(r)
    return {label: G.metrics(items) for label, items in sorted(by_group.items())}


def flow_label(row):
    c = row["context"]
    if None in (c["price_pct"], c["oi_pct"], c["buy"]):
        return "unknown"
    price = "price_up" if c["price_pct"] > 0 else "price_nonpositive"
    interest = "oi_up" if c["oi_pct"] > 0 else "oi_nonpositive"
    return price+"_"+interest+("_buy" if c["buy"] >= .5 else "_sell")


def vote_label(r):
    votes = list(adverse(r["context"]).values())
    return "unknown" if None in votes else str(sum(votes))


def touch_label(r):
    if r["held_first"] is None:
        return "no_first"
    return "held" if r["held_first"] else "faded"


def first_close_label(row):
    """Separate instant protection from smaller open profits. For reporting only."""
    if row["held_first"] is None:
        return "no_first"
    race = row["moves"]["race"]
    outcome = row["outcomes"][G.POLICY]
    if outcome["minute"] <= race:
        return "exited"
    if outcome["armed"] == race:
        return "immediate"
    return touch_label(row)


def evaluate(rows, start, end):
    books = ledgers(rows)
    original, guarded = books["baseline"], books["guard"]
    shorts = [r for r in original if r["side"] == "空"]
    diagnostics = {}
    for direction, side in (("short", "空"), ("long", "多")):
        selected = [r for r in original if r["side"] == side]
        diagnostics[direction] = dict(market=groups(selected, lambda r: r["context"]["market"]),
                                      flow=groups(selected, flow_label), first=groups(selected, touch_label),
                                      first_close=groups(selected, first_close_label))
    return dict(books={name: G.splits(book) for name, book in books.items()},
                votes=groups(shorts, vote_label), diagnostics=diagnostics,
                first=groups(original, touch_label), first_close=groups(original, first_close_label),
                changed=changes(original, guarded),
                paired_95=G.paired_interval(original, guarded, start, end))


def save(header, rows, output):
    output.mkdir(parents=True, exist_ok=True)
    path = output/"regime_trades.json.gz"
    store(path, json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
    summary = evaluate(rows, header["start"], header["end"])
    summary.update(header, policy=G.POLICY, trades_sha256=digest(path), fee_pct=0, slippage_pct=0,
                   funding_in_pnl=False, membership_basis="retrospective_online_snapshot")
    P.dump(output/"regime_summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "cache_5m", "cache_1m", "grade", "oi", "output"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--download-oi", action="store_true")
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("Expected positive workers")
    header, rows = collect(args.snapshot, args.cache_5m, args.cache_1m, args.grade, args.oi,
                           args.workers, args.download_oi)
    result = save(header, rows, args.output)
    for name in ("baseline", "guard"):
        m = result["books"][name]["all"]
        print(name, m["first_15m"], "/", m["n"], "mean R", m["mean_R"])


if __name__ == "__main__":
    main()
