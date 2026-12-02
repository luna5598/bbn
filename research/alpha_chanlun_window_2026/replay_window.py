"""Compare a frozen multi-timeframe Chanlun window on matched Alpha alerts."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import gzip
from itertools import chain
import json
from pathlib import Path
from statistics import mean
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "alpha_rolling_structure_2026"))
from run_structure import (H, NOVEMBER, Q, REENTRY, ROLLING, ROOT, TH,
                           chanlun_route, classify_chanlun_standard, digest, execution,
                           fresh_inputs, frozen_inputs, hourly_from_quarters, load_november,
                           millis, price_routes, quarter_atr, read, write)
from replay_november_11 import validate_and_merge
from run_followup import DAY, RESEARCH, load_inputs as load_followup
from run_study import replay_window as replay_alerts
from stream_history import parse_archive
from trade_costs import price_costs

ARMS = ("direct", "hold_retest", "chanlun_point", "chanlun_window")
POINTS = ("二买", "三买")
PLAN = HERE / "plan.json"


def unpack(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def classified(bars, starts, ts, interval, cache):
    boundary = ts // interval * interval
    if boundary not in cache:
        right = bisect_right(starts, boundary - interval)
        recent = bars[max(0, right - 199):right]
        if not recent or recent[-1][6] >= boundary:
            raise ValueError("Missing causal history")
        cache[boundary] = classify_chanlun_standard(recent, TH, interval_ms=interval, as_of_ts=boundary)
    return cache[boundary]


def window_confirmation(series, source, high, minutes, hour_result, quarter_result):
    if hour_result(source).direction != "up":
        return {"status": "source_hour_not_up"}
    touch = None
    for opened in range(source, source + 3 * H, Q):
        ts = opened + Q
        row = series[opened]
        if row[4] <= high:
            return {"status": "close_below"}
        if ts % H == 0 and hour_result(ts).direction != "up":
            return {"status": "hour_direction_lost"}
        if touch is None:
            if row[3] <= high:
                touch = opened
            continue
        if ts // 60_000 % 60 not in minutes:
            continue
        point = quarter_result(ts)
        if (point.signal in POINTS and point.side == "多"
                and point.structure_ts is not None and touch <= point.structure_ts < ts):
            return {"decision_ts": ts, "point": point.signal, "touch_open_ts": touch,
                    "structure_ts": point.structure_ts}
    return {"status": "no_retest" if touch is None else "no_point_after_retest"}


def point_prices(point):
    return {"limit": point.entry, "stop": point.stop, "target": point.target}


def match_alerts(raw, alerts, end, signal):
    hours = {s: hourly_from_quarters(rows) for s, rows in raw.items()}
    starts = {s: [b[0] for b in rows] for s, rows in raw.items()}
    hour_starts = {s: [b[0] for b in rows] for s, rows in hours.items()}
    quotes = {s: dict(zip(starts[s], rows, strict=True)) for s, rows in raw.items()}
    quarters_cached, hours_cached = defaultdict(dict), defaultdict(dict)
    for alert in alerts:
        if not alert.get("rolling"):
            continue
        symbol, source = alert["symbol"], alert["signal_ts"]
        series = quotes[symbol]
        high = max(series[ts][2] for ts in range(source - 25 * H, source - H, Q))
        if series[source - Q][4] <= high:
            raise ValueError(f"{symbol}: recorded rolling alert does not clear the frozen high")
        atr = quarter_atr(raw[symbol], starts[symbol], source)
        if atr is None or atr <= 0:
            raise ValueError(f"{symbol}: source ATR unavailable")

        def hour_result(ts):
            return classified(hours[symbol], hour_starts[symbol], ts, H, hours_cached[symbol])

        def quarter_result(ts):
            return classified(raw[symbol], starts[symbol], ts, Q, quarters_cached[symbol])

        decisions = {
            "direct": {"decision_ts": source},
            "hold_retest": price_routes(series, source, high, signal["scan_minutes"])["hold_retest"],
            "chanlun_point": chanlun_route(raw[symbol], starts[symbol], source, quarters_cached[symbol]),
            "chanlun_window": window_confirmation(series, source, high, signal["scan_minutes"],
                                                   hour_result, quarter_result),
        }
        for arm, decision in decisions.items():
            if "decision_ts" not in decision:
                continue
            if arm in ("chanlun_point", "chanlun_window"):
                decision["levels"] = point_prices(quarter_result(decision["decision_ts"]))
            path, status = execution(alert, decision, series, atr, end, signal)
            decision["market_status"] = status
            if path is not None:
                decision["market_path"] = path["execution"]
        yield {"alert": alert, "source_atr": atr, "prior_high": high, "decisions": decisions}


def net_trade(path, stop, fee, slip):
    if path is None or path["gross_return"] is None:
        return None
    entry = path["fill_price"]
    risk = -price_costs(entry, stop, "多", fee, slip)["net_before_funding_pct"]
    net = price_costs(entry, path["exit_price"], "多", fee, slip)["net_before_funding_pct"]
    return {**path, "risk_pct": risk, "net_pct": net, "R": net / risk}


def summary(rows, arm, scenario):
    statuses, symbols = Counter(), defaultdict(list)
    hits = entered = held = 0
    for row in rows:
        alert = row["alert"]
        decision = row["decisions"][arm]
        trade = decision["trades"][scenario]
        statuses[decision.get("market_status", decision.get("status"))] += 1
        target = alert.get("first_ten_bar")
        hits += target is not None
        if trade is None:
            continue
        symbols[alert["symbol"]].append(trade["R"])
        if target is not None and trade["fill_ts_max"] <= target and trade["fill_price"] < alert["reference_open"] * 1.10:
            entered += 1
            held += trade["exit_ts_min"] >= target + Q
    fills = list(chain.from_iterable(symbols.values()))
    top = max((s for s in sorted(symbols) if sum(symbols[s]) > 0),
              key=lambda s: sum(symbols[s]), default=None)
    excluded = [r for s, trades in symbols.items() if s != top for r in trades]
    return {"opportunities": len(rows), "known_outcomes": sum(r["alert"]["outcome_known"] for r in rows),
            "confirmations": sum("decision_ts" in r["decisions"][arm] for r in rows),
            "fills": len(fills), "symbols_filled": len(symbols), "mean_r": mean(fills) if fills else None,
            "r_per_opportunity": sum(fills) / len(rows) if rows else None,
            "top_symbol": top, "mean_r_without_top": mean(excluded) if excluded else None,
            "large_moves": hits, "entered_before_target": entered, "held_through_hit": held,
            "statuses": dict(statuses)}


def stage_one(rows, scenarios):
    for row in rows:
        for decision in row["decisions"].values():
            path = decision.get("market_path")
            stop = path["fill_price"] - 2 * row["source_atr"] if path and path["fill_price"] else None
            decision["trades"] = {
                cost["name"]: net_trade(path, stop, cost["fee_pct"], cost["slippage_pct"])
                for cost in scenarios
            }
    return {arm: {cost["name"]: summary(rows, arm, cost["name"]) for cost in scenarios}
            for arm in ARMS}


def stage_one_review(plan, windows, all_rows):
    groups = {}
    for group in ("historical_context", "historical_validation"):
        names = plan["windows"][group]
        rows = [row for name in names for row in all_rows[name]]
        groups[group] = {arm: summary(rows, arm, "double_cost") for arm in ARMS}
    metrics = groups["historical_validation"]["chanlun_window"]
    validation = plan["validation"]
    beats = sum(
        arms["chanlun_window"]["double_cost"]["fills"] > 0 and
        arms["chanlun_window"]["double_cost"]["r_per_opportunity"]
        > arms["direct"]["double_cost"]["r_per_opportunity"]
        for name, arms in windows.items() if name in plan["windows"]["historical_validation"]
    )
    checks = {
        "minimum_fills": metrics["fills"] >= validation["minimum_fills"],
        "positive_mean_r": (metrics["mean_r"] or 0) > 0,
        "positive_without_top_symbol": (metrics["mean_r_without_top"] or 0) > 0,
        "beats_direct_in_multiple_windows": beats >= validation["minimum_windows_beating_direct"],
        "retains_large_moves": metrics["entered_before_target"] >=
        validation["minimum_large_move_fraction"] * metrics["large_moves"],
    }
    return groups, {"checks": checks, "passed": all(checks.values()), "windows_beating_direct": beats}


def october_tail(cache, previous, dates):
    start, end = map(millis, dates)
    entries = read(cache / "manifest.json")
    expected = {(s, ts) for s in previous for ts in range(start, end, DAY)}
    index = {(r["symbol"], millis(r["day"])): r for r in entries}
    if len(entries) != len(expected) or set(index) != expected:
        raise ValueError("October tail does not match the frozen roster and date grid")
    raw = {}
    for symbol, warmup in previous.items():
        rows = [row for row in warmup if row[0] >= start - 7 * DAY]
        for ts in range(start, end, DAY):
            record = index[symbol, ts]
            path = cache / record["file"]
            if record["status"] != "ok" or digest(path) != record["sha256"]:
                raise ValueError(f"Invalid archive: {path}")
            rows.extend(parse_archive(path.read_bytes(), "15m", ts, ts + DAY))
        if [row[0] for row in rows] != list(range(start - 7 * DAY, end, Q)):
            raise ValueError(f"October tail grid incomplete: {symbol}")
        raw[symbol] = rows
    return raw


def inputs(args, plan, signal, config):
    nov = read(NOVEMBER / "plan.json")
    prior = unpack(ROLLING / "observations.json.gz")["windows"]
    history = chain(frozen_inputs(args, read(REENTRY / "plan.json")), fresh_inputs(args),
                    (("november", {"evaluation_utc": nov["evaluation_window_utc"]},
                      load_november(nov, args.autumn_cache, args.november_cache)),))
    for name, window, raw in history:
        yield name, window["evaluation_utc"], raw, prior[name]["rolling_24h"]["alerts"]
        if name == "october_validation":
            dates = plan["windows"]["supplemental_october"]
            tail = october_tail(args.october_tail_cache, raw, dates)
            start, end = map(millis, dates)
            variant = {"alternatives": {"rolling_24h": read(ROLLING / "plan.json")["alternatives"]["rolling_24h"]}}
            _, details = replay_alerts(tail, start, end, 510 * 60_000, variant, signal, config)
            yield "october_tail", dates, tail, details["rolling_24h"]["alerts"]
    followup = read(RESEARCH / "november_followup_2026" / "plan.json")
    raw = load_followup(followup, args.november_cache, args.followup_cache)
    yield "discovery", followup["evaluation_window_utc"], raw, prior["discovery"]["rolling_24h"]["alerts"]
    for name, folder in (("november_11", args.recent_holdout), ("november_post_freeze", args.post_freeze)):
        dates = read(folder / "results.json")["evaluation_window_utc"]
        rest = validate_and_merge(raw, unpack(folder / "rest_responses.json.gz"), millis(dates[1]))
        yield name, dates, rest, unpack(folder / "ledgers.json.gz")["rolling_24h"]["alerts"]


def run(args):
    plan, prior = read(PLAN), read(NOVEMBER / "plan.json")
    signal, config = (read(ROOT / prior[key]) for key in ("signal_plan", "execution_plan"))
    windows, all_rows, evaluation_windows = {}, {}, {}
    for name, dates, raw, alerts in inputs(args, plan, signal, config):
        rows = list(match_alerts(raw, alerts, millis(dates[1]), signal))
        all_rows[name] = rows
        evaluation_windows[name] = dates
        windows[name] = stage_one(rows, config["scenarios"])
        print(name, {arm: (m["double_cost"]["fills"], m["double_cost"]["mean_r"])
                     for arm, m in windows[name].items()}, flush=True)
    groups, review = stage_one_review(plan, windows, all_rows)
    args.output.mkdir(parents=True, exist_ok=True)
    write(args.output / "stage_one.json", {"plan_sha256": digest(PLAN), "runner_sha256": digest(Path(__file__)),
          "source_alerts_sha256": digest(ROLLING / "observations.json.gz"),
          "october_tail_manifest_sha256": digest(args.october_tail_cache / "manifest.json"),
          "evaluation_windows": evaluation_windows, "windows": windows, "groups": groups, "review": review})
    (args.output / "stage_one_ledger.json.gz").write_bytes(gzip.compress(
        json.dumps(all_rows, ensure_ascii=False, allow_nan=False).encode(), mtime=0,
    ))


def arguments(description):
    parser = argparse.ArgumentParser(description=description)
    for name in ("january", "february", "march", "april-may", "june", "july", "august",
                 "autumn", "november", "followup", "october-tail"):
        parser.add_argument(f"--{name}-cache", type=Path, required=True)
    for name in ("recent-holdout", "post-freeze", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    return parser


if __name__ == "__main__":
    run(arguments(__doc__).parse_args())
