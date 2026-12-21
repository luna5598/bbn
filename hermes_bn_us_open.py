#!/usr/bin/env python3
"""One US opening tick for Hermes. Only confirmed S/A alerts go to stdout."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from itertools import accumulate
import json
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError

from bn_phase_engine.us_open import (BENCH, CLOSED, MINUTE, NY, STOCKS, UNIVERSE, Bar,
                                     evaluate, history_days, opening, session)
from hermes_bn_paper import configure_proxy, read_json, save, try_lock
from beijing import stamp
from fetch_market import API, parse_bars
from paper_feed import DATA_ERRORS, PublicFeed, now_ms, retryable


def roster(info):
    allowed = {r["symbol"] for r in info["symbols"]
               if r.get("status") == "TRADING" and r.get("quoteAsset") == "USDT"
               and r.get("contractType") == "TRADIFI_PERPETUAL"
               and r.get("underlyingType") == "EQUITY"}
    return [s for s in UNIVERSE if s in allowed]


def minutes(feed, symbol, day, count):
    start = opening(day)
    end = start+count*MINUTE
    rows = feed.get(API+"klines", timeout=4, symbol=symbol, interval="1m",
                    startTime=start, endTime=end-1, limit=count)
    # The shared parser validates prices, time alignment and quote amounts but
    # discards trade counts. Keep the original counts for the liquidity checks.
    clean = parse_bars(rows, MINUTE, end, minimum=count)
    if len(rows) != count:
        raise ValueError("Unexpected window")
    result = []
    for raw, row in zip(rows, clean):
        trades = int(raw[8])
        if trades < 0 or bool(trades) != bool(row[7]):
            raise ValueError("Inconsistent trades")
        result.append(Bar(*row[1:5], row[7], trades, row[10]))
    return result


def error_name(exc):
    if isinstance(exc, HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, URLError):
        return f"URLError: {type(exc.reason).__name__}"
    return type(exc).__name__


def metadata(feed, endpoint):
    try:
        return feed.get(API+endpoint, timeout=4)
    except DATA_ERRORS as exc:
        if not retryable(exc) or feed.abort.is_set():
            raise
        time.sleep(.3)
        return feed.get(API+endpoint, timeout=4)


def collect(feed, jobs, deadline, errors):
    def fetch(job):
        for attempt in range(2):
            if time.monotonic() >= deadline or feed.abort.is_set():
                return "请求暂停或超时"
            try:
                return minutes(feed, *job)
            except DATA_ERRORS as exc:
                if attempt or not (retryable(exc) or isinstance(exc, ValueError)):
                    return error_name(exc)
                time.sleep(.3)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for job, value in zip(jobs, pool.map(fetch, jobs)):
            if isinstance(value, str):
                errors[f"{job[0]} {job[1]}"] = value
            else:
                yield job, value


def render(alerts, cutoff, at):
    lines = [f"美股开盘｜{stamp(cutoff)} 北京时间｜输出延迟 {(at-cutoff)/1000:.1f}s｜仅提醒"]
    for a in alerts:
        direction = "多" if a["side"] > 0 else "空"
        peer = "" if a["peer"] is None else f"｜同行 {a['peer']:+.2f}%"
        flow = "补确认 +1m" if a["wait"] else "即时确认"
        lines.extend([
            f"{a['grade']}级 {a['symbol']} {direction}｜第{a['minute']}分钟首破｜订单流{flow}",
            f"确认收 {a['close']:.8g}｜边界 {a['edge']:.8g}｜结构参考 {a['line']:.8g}",
            f"量比 {a['rvol']:.2f}×｜顺向相对 QQQ {a['relative']:+.2f}pp{peer}",
        ])
    return "\n".join(lines)


def scan(feed, state, day, minute, tick, deadline):
    live = minute >= 6
    cutoff = opening(day)+minute*MINUTE
    if live:
        # An endTime alone does not make an in-progress candle final.
        server = int(metadata(feed, "time")["serverTime"])
        if not cutoff <= server < cutoff+MINUTE:
            tick["error"] = "交易所时间与本机分钟不一致"
            return []
    symbols = roster(metadata(feed, "exchangeInfo"))
    tick["missing"] = [s for s in UNIVERSE if s not in symbols]
    errors = tick["errors"]
    panel = {}
    if live and BENCH in symbols:
        jobs = [(s, day, minute) for s in symbols]
        panel = {s: bars for (s, _, _), bars in collect(feed, jobs, deadline, errors)}

    days = history_days(day)
    cache = state["history"]
    cache = {str(d): cache.get(str(d), {}) for d in days}
    state["history"] = cache
    jobs = [(s, d, 15) for s in symbols if s != BENCH for d in days if s not in cache[str(d)]]
    for (s, d, _), bars in collect(feed, jobs, deadline, errors):
        cache[str(d)][s] = list(accumulate(b.quote for b in bars))
    history = {s: [cache[str(d)][s] for d in days if s in cache[str(d)]] for s in STOCKS}
    tick["ready"] = sum(len(rows) == 10 for rows in history.values())
    if not live or BENCH not in panel:
        if live:
            tick["error"] = "缺 QQQ 行情"
        return []

    alerts = []
    for s in STOCKS:
        if s in state["alerts"]:
            continue
        alert, reason = evaluate(s, panel, history[s], minute)
        tick["results"][s] = reason
        if alert:
            alerts.append(alert)
    return sorted(alerts, key=lambda a: (a["grade"] != "S", -a["rvol"], a["symbol"]))


def run(directory, *, warmup=False, status=False):
    at = now_ms()
    day = datetime.fromtimestamp(at/1000, NY).date()
    path = directory/"us-open.json"
    if status:
        state = read_json(path, {})
        state.pop("history", None)
        state["calendar_through"] = max(CLOSED)
        state["now_bjt"] = stamp(at, seconds=True)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return
    if warmup:
        if at >= opening(day)+17*MINUTE:
            day += timedelta(days=1)
        while not session(day):
            day += timedelta(days=1)
    minute = (at-opening(day))//MINUTE
    if not warmup and (not -5 <= minute <= 16 or not session(day)):
        return
    directory.mkdir(parents=True, exist_ok=True)
    with try_lock(directory/"us-open.lock") as locked:
        if not locked:
            if warmup:
                raise RuntimeError("正在扫描，请稍后检查 --status")
            return
        state = read_json(path, {})
        if state.get("day") != str(day):
            history = state.pop("history", {})
            if state.get("day"):
                previous = date.fromisoformat(state["day"])
                save(directory/f"{previous}.json", state)
            state = dict(day=str(day), history=history, alerts={}, ticks={},
                         retry_after=state.get("retry_after", 0))
        key = "warmup" if warmup else str(minute)
        ticks = state["ticks"]
        if not warmup and (key in ticks or (minute < 6 and state.get("warm"))):
            return
        tick = dict(at=stamp(at, seconds=True), errors={}, results={})
        ticks[key] = tick
        alerts = []
        cutoff = opening(day)+minute*MINUTE
        live = not warmup and minute >= 6
        if at < state.get("retry_after", 0):
            tick["error"] = "限流冷却"
        else:
            configure_proxy()
            feed = PublicFeed()
            if live and at-cutoff < 1500:
                time.sleep((1500-(at-cutoff))/1000)
            try:
                budget = 90 if warmup and minute < 3 else 20
                alerts = scan(feed, state, day, -1 if warmup else minute, tick,
                              time.monotonic()+budget)
            except DATA_ERRORS as exc:
                tick["error"] = error_name(exc)
            state["retry_after"] = feed.retry_after
            if "ready" in tick or not live:
                state["warm"] = tick.get("ready") == len(STOCKS) and not tick.get("missing")
            finished = now_ms()
            tick["finished"] = stamp(finished, seconds=True)
            if live and not cutoff <= finished < cutoff+MINUTE:
                tick["error"] = "已跨分钟，取消输出"
                alerts = []
            for alert in alerts:
                state["alerts"][alert["symbol"]] = dict(alert, confirmed=stamp(cutoff))
        # Persist before stdout so overlapping timers and restarts cannot re-emit.
        save(path, state)
        if warmup:
            print(json.dumps(tick, ensure_ascii=False))
            return 0 if state.get("warm") and not tick.get("error") else 1
        if alerts:
            print(render(alerts, cutoff, finished), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="查看最近交易日记录，无网络请求")
    mode.add_argument("--warmup", action="store_true", help="仅准备十日基线，不发送提醒")
    args = parser.parse_args()
    try:
        return run(Path.home()/".hermes/state/bbn/us-open", **vars(args))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(f"BBN 美股开盘失败 | {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
