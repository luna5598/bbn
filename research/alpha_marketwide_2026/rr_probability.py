"""Estimate 2.5R frequencies with a frozen, immediately preceding 90-day candle-stop sample."""
from collections import Counter, defaultdict
from hashlib import sha256
from heapq import nsmallest
from math import log
from statistics import mean, pstdev

from fetch_market import unpack
from replay_entries import P
from snapshot_study import DAY
from trade_costs import price_costs

K = 100
MIN_HITS = 30


def features(order):
    """Every input is observable by the delayed entry open, before the exit path."""
    opened = order["execution"]["fill_price"]
    atr = order["atr"]
    sign = 1 if order["side"] == "多" else -1
    return (log(atr/opened), log(order["quote_24h"]), order["taker_buy_ratio"],
            sign*(opened-order["level"])/atr, abs(order["target_price"]-opened)/atr)


def stress_R(order, cost):
    x = order["execution"]

    def net(price):
        return price_costs(x["fill_price"], price, order["side"], cost["fee_pct"],
                           cost["slippage_pct"])["net_before_funding_pct"]

    return net(x["exit_price"])/-net(order["stop_price"])


def fit(history, cost, cutoff):
    """Historical outcomes are labels only. Ties use stable order of the prior file."""
    by_route = defaultdict(list)
    for order in history:
        x = order["execution"]
        if not cutoff-90*DAY <= order["signal_ts"] <= order["entry_ts"] < x["exit_ts_max"] <= cutoff:
            raise ValueError("Order outside training window")
        by_route[order["route"]].append((features(order), x["reason"] == "tp", stress_R(order, cost)))
    model = {}
    for route, rows in by_route.items():
        if len(rows) >= K:
            scales = [pstdev(col) or 1 for col in zip(*(r[0] for r in rows))]
            model[route] = (scales, rows)
    return model


def estimate(model, order):
    if order["route"] not in model:
        return None
    scales, rows = model[order["route"]]
    point = features(order)

    def distance(row):
        return sum(((x-y)/sd)**2 for x, y, sd in zip(point, row[0], scales))

    nearest = nsmallest(K, rows, key=distance)
    hits = sum(row[1] for row in nearest)
    average = mean(row[2] for row in nearest)
    return dict(hits=hits, sample=K, stress_mean_R=average,
                accepted=hits >= MIN_HITS and average > 0)


def screen(data, prior):
    """Use all eligible prior paths, including those blocked by account capacity."""
    meta = P.read(prior/"rr_summary.json")
    if (data["stop_mode"] != "candle" or meta["stop_mode"] != "candle" or "screen" in meta
            or meta["start"] != data["start"]-90*DAY or meta["end"] != data["start"]
            or meta["snapshot_sha256"] != data["snapshot_sha256"] or meta["config"] != data["config"]
            or meta["target_R"] != 2.5):
        raise ValueError("Expected the preceding unfiltered 90-day candle-stop run with the same roster and plan")
    cost = next(c for c in data["config"]["scenarios"] if c["name"] == "double_cost")
    path = prior/"rr_trades.json.gz"
    digest = sha256(path.read_bytes()).hexdigest()
    if digest != meta["trades_sha256"]:
        raise ValueError("Prior trade file does not match its summary")
    model = fit(unpack(path)["orders"], cost, data["start"])
    counts = {route: Counter() for route in data["counts"]}
    selected = []
    for event in data["events"]:
        result = estimate(model, event)
        if result and result["accepted"]:
            selected.append(dict(event, prior_estimate=result))
            status = "selected"
        else:
            status = "below_threshold" if result else "insufficient_history"
        counts[event["route"]][status] += 1
    return dict(data, events=selected, screen=dict(prior_trades_sha256=digest,
                prior_start=meta["start"], min_hits=MIN_HITS, neighbors=K, counts=counts))
