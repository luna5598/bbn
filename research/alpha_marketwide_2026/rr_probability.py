"""Estimate 2.5R frequencies with a frozen, immediately preceding 90-day candle-stop sample."""
from collections import Counter, defaultdict
import gzip
from hashlib import sha256
from heapq import nsmallest
import json
from math import log
from statistics import mean, pstdev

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


def outcome_R(order, cost):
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
        by_route[order["route"]].append((features(order), x["reason"] == "tp", outcome_R(order, cost)))
    model = {}
    for route, rows in by_route.items():
        if len(rows) >= K:
            scales = [pstdev(col) or 1 for col in zip(*(r[0] for r in rows))]
            model[route] = (scales, rows)
    return model


def estimate(model, order, *, zero_cost=False):
    if order["route"] not in model:
        return None
    scales, rows = model[order["route"]]
    point = features(order)

    def distance(row):
        return sum(((x-y)/sd)**2 for x, y, sd in zip(point, row[0], scales))

    nearest = nsmallest(K, rows, key=distance)
    hits = sum(row[1] for row in nearest)
    average = mean(row[2] for row in nearest)
    result = dict(hits=hits, sample=K, accepted=hits >= MIN_HITS and average > 0)
    result["mean_R" if zero_cost else "stress_mean_R"] = average
    return result


def checked_replay(directory, meta):
    raw = (directory/"rr_trades.json.gz").read_bytes()
    if sha256(raw).hexdigest() != meta["trades_sha256"]:
        raise ValueError("Prior trade file does not match its summary")
    return json.loads(gzip.decompress(raw))


def checked_orders(directory, meta):
    return checked_replay(directory, meta)["orders"]


def frozen_selection(data, reference):
    """Reprice the original selections without using either run's realized outcomes."""
    meta = P.read(reference/"rr_summary.json")
    if (not data["zero_cost"] or data["stop_mode"] != "candle" or meta.get("zero_cost")
            or "screen" not in meta or meta["target_R"] != 2.5
            or meta["config"]["portfolio"] != data["config"]["portfolio"]
            or any(meta[k] != data[k] for k in ("start", "end", "snapshot_sha256", "stop_mode"))):
        raise ValueError("Expected a screened cost-aware reference from the same window and roster")

    def key(e):
        return tuple(e[k] for k in ("symbol", "route", "side", "signal_ts", "decision_ts", "entry_ts"))

    previous = checked_orders(reference, meta)
    index = {key(e): e for e in previous}
    selected = []
    for event in data["events"]:
        old = index.pop(key(event), None)
        if old is None:
            continue
        if (old["execution"]["fill_price"] != event["execution"]["fill_price"]
                or old["stop_price"] != event["stop_price"]):
            raise ValueError("Reference entry or stop changed")
        selected.append(event)
    if index or len(selected) != len(previous):
        raise ValueError("Could not match every reference selection exactly once")
    return dict(data, events=selected, screen=dict(frozen_trades_sha256=meta["trades_sha256"],
                selections=len(selected)))


def screen(data, prior):
    """Use all eligible prior paths, including those blocked by account capacity."""
    meta = P.read(prior/"rr_summary.json")
    if (data["stop_mode"] != "candle" or meta["stop_mode"] != "candle" or "screen" in meta
            or meta["start"] != data["start"]-90*DAY or meta["end"] != data["start"]
            or meta["snapshot_sha256"] != data["snapshot_sha256"] or meta["config"] != data["config"]
            or meta.get("zero_cost", False) != data.get("zero_cost", False)
            or meta.get("downside_longs", False) != data.get("downside_longs", False)
            or meta["target_R"] != 2.5):
        raise ValueError("Expected the preceding unfiltered 90-day candle-stop run with the same roster and plan")
    scenario = "base" if data.get("zero_cost") else "double_cost"
    cost = next(c for c in data["config"]["scenarios"] if c["name"] == scenario)
    if data.get("zero_cost") and (cost["fee_pct"] or cost["slippage_pct"]):
        raise ValueError("Nonzero cost in zero-cost history")
    model = fit(checked_orders(prior, meta), cost, data["start"])
    counts = {route: Counter() for route in data["counts"]}
    selected = []
    for event in data["events"]:
        result = estimate(model, event, zero_cost=data.get("zero_cost", False))
        if result and result["accepted"]:
            selected.append(dict(event, prior_estimate=result))
            status = "selected"
        else:
            status = "below_threshold" if result else "insufficient_history"
        counts[event["route"]][status] += 1
    settings = dict(prior_trades_sha256=meta["trades_sha256"], prior_start=meta["start"],
                    min_hits=MIN_HITS, neighbors=K, counts=counts, scenario=scenario)
    return dict(data, events=selected, screen=settings)
