#!/usr/bin/env python3
"""One US opening tick for Hermes. S/A entries and optional reference-stop notices."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from itertools import accumulate
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError, URLError

from bn_phase_engine import us_open_risk as risk_engine
from bn_phase_engine.us_open import (ADDED, BENCH, CLOSED, MINUTE, NY, STOCKS,
                                     UNIVERSE, Bar, evaluate, history_days, opening,
                                     opening_break, session)
from hermes_bn_paper import configure_proxy, read_json, save, try_lock
from beijing import stamp
from fetch_market import API, parse_bars
from paper_feed import DATA_ERRORS, PublicFeed, bounded_call, now_ms, retryable

LIVE_WORKERS = 20
LIVE_BUDGET = 8.0
LIVE_TIMEOUT = 2.0
BACKFILL_BUDGET = 2.0
SCAN_RETRY_DELAY = .3


def roster(info):
    allowed = {r["symbol"] for r in info["symbols"]
               if r.get("status") == "TRADING" and r.get("quoteAsset") == "USDT"
               and r.get("contractType") == "TRADIFI_PERPETUAL"
               and r.get("underlyingType") == "EQUITY"}
    return [s for s in UNIVERSE if s in allowed]


def request(feed, endpoint, deadline, live, **params):
    remaining = deadline - time.monotonic()
    if remaining <= 0 or feed.abort.is_set():
        raise TimeoutError("Request paused or deadline reached")
    timeout = min(LIVE_TIMEOUT if live else 4, remaining)

    def load():
        return feed.get(API+endpoint, timeout=timeout, **params)

    # A socket timeout alone cannot bound DNS or a slow stream of bytes.
    return bounded_call(timeout, load) if live else load()


def minutes(feed, symbol, day, count, *, deadline=float("inf"), live=False):
    start = opening(day)
    end = start+count*MINUTE
    rows = request(feed, "klines", deadline, live, symbol=symbol, interval="1m",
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


def metadata(feed, endpoint, deadline, live):
    try:
        return request(feed, endpoint, deadline, live)
    except DATA_ERRORS as exc:
        if not retryable(exc) or feed.abort.is_set() or deadline-time.monotonic() <= .3:
            raise
        time.sleep(.3)
        return request(feed, endpoint, deadline, live)


def collect(feed, jobs, deadline, errors, *, live):
    def fetch(job):
        for attempt in range(2):
            if time.monotonic() >= deadline or feed.abort.is_set():
                return "请求暂停或超时"
            try:
                return minutes(feed, *job, deadline=deadline, live=live)
            except DATA_ERRORS as exc:
                if (attempt or feed.abort.is_set() or deadline-time.monotonic() <= .3
                        or not (retryable(exc) or isinstance(exc, ValueError))):
                    return error_name(exc)
                time.sleep(.3)

    with ThreadPoolExecutor(max_workers=LIVE_WORKERS if live else 8) as pool:
        for job, value in zip(jobs, pool.map(fetch, jobs)):
            if isinstance(value, str):
                errors[f"{job[0]} {job[1]}"] = value
            else:
                yield job, value


def render(alerts, cutoff, at, watches=None, notices=()):
    lines = [f"美股开盘｜{stamp(cutoff)} 北京时间｜输出延迟 {(at-cutoff)/1000:.1f}s｜仅提醒"]
    for a in alerts:
        direction = "多" if a["side"] > 0 else "空"
        peer = "" if a["peer"] is None else f"｜同行 {a['peer']:+.2f}%"
        if a["symbol"] in ADDED:
            peer = f"｜{ADDED[a['symbol']]}" + (peer or "｜同行数据不足")
        flow = "补确认 +1m" if a["wait"] else "即时确认"
        lines.extend([
            f"{a['grade']}级 {a['symbol']} {direction}｜第{a['minute']}分钟首破｜订单流{flow}",
            f"确认收 {a['close']:.8g}｜边界 {a['edge']:.8g}｜结构参考 {a['line']:.8g}",
            f"量比 {a['rvol']:.2f}×｜顺向相对 QQQ {a['relative']:+.2f}pp{peer}",
        ])
        symbol = a["symbol"]
        if watches and symbol in watches:
            w = watches[symbol]
            level = w["initial"]
            lines.append(f"参考 {w['notional']/5:g}U × 5｜4倍ATR初始线 "
                         f"{risk_engine.price(w, level):.8g}（{level:.2f}U）")
            peers = risk_engine.adjacent(symbol, w, watches)
            if peers:
                lines.append(f"同板块同向信号（近10分钟）｜{', '.join(peers)}")
    for symbol, update in notices:
        w = watches[symbol]
        direction = "多" if w["side"] > 0 else "空"
        ending = "｜跟踪结束" if "end" in w["atr"] else ""
        close = f"｜该分钟收 {update['close']:.8g}" if update["close"] else ""
        lines.append(f"风险跟踪 {symbol} {direction}｜{update['reason']}{ending}\n"
                     f"确认收 {w['reference']:.8g}{close}｜参考线 {update['price']:.8g}"
                     f"（{update['stop']:+.2f}U，{w['notional']/5:g}U × 5）")
    if watches and (alerts or notices):
        lines.append("按确认收盘价模拟，未读取持仓，未下单")
    return "\n".join(lines)


def scan(feed, state, day, minute, tick, deadline, panel, tracked):
    live = minute >= 6
    cutoff = opening(day)+minute*MINUTE
    if live:
        # An endTime alone does not make an in-progress candle final.
        server = int(metadata(feed, "time", deadline, live)["serverTime"])
        if not cutoff <= server < cutoff+MINUTE:
            tick["error"] = "交易所时间与本机分钟不一致"
            return []
    errors = tick["errors"]
    symbols = []
    if minute <= 16:
        try:
            symbols = roster(metadata(feed, "exchangeInfo", deadline, live))
        except DATA_ERRORS as exc:
            if not live or not tracked:
                raise
            # A roster outage must not stop monitoring earlier confirmations.
            tick["error"] = "合约列表异常 " + error_name(exc)
            tick["transient"] = retryable(exc)
        tick["missing"] = [s for s in UNIVERSE if s not in symbols]
    if live:
        # Do not leave the common benchmark or active watches in the last batch.
        targets = tracked
        if BENCH in symbols:
            targets = dict.fromkeys([BENCH, *(s for s in tracked if s in symbols), *symbols])
        jobs = [(s, day, minute) for s in targets if s not in panel]
        tick["live_requested"] = len(targets)
        tick["live_reused"] = len(targets)-len(jobs)
        for (s, _, _), bars in collect(feed, jobs, deadline, errors, live=True):
            panel[s] = bars
        tick["live_ok"] = len(panel)
        if minute > 16:
            return []
        if BENCH not in panel:
            tick.setdefault("error", "缺 QQQ 行情")
            reason = errors.get(f"{BENCH} {day}")
            if reason and not reason.startswith("HTTP 4"):
                tick["transient"] = True
            return []

    days = history_days(day)
    cache = state["history"]
    cache = {str(d): cache.get(str(d), {}) for d in days}
    state["history"] = cache
    # Full history belongs in pre-open warmup. A cold/partial cache should
    # delay this minute only for symbols with a fresh, liquid first break.
    jobs = []
    for s in symbols:
        if s == BENCH:
            continue
        missing = [d for d in days if s not in cache[str(d)]]
        if not missing:
            continue
        if live and (s in state["alerts"] or opening_break(s, panel, minute)[0] is None):
            continue
        jobs.extend((s, d, 15) for d in missing)
    tick["history_requested"] = len(jobs)
    if live:
        deadline = min(deadline, time.monotonic()+BACKFILL_BUDGET)
    for (s, d, _), bars in collect(feed, jobs, deadline, errors, live=live):
        cache[str(d)][s] = list(accumulate(b.quote for b in bars))
    history = {s: [cache[str(d)][s] for d in days if s in cache[str(d)]] for s in STOCKS}
    tick["ready"] = sum(len(rows) == 10 for rows in history.values())
    if not live:
        return []

    alerts = []
    for s in STOCKS:
        if s in state["alerts"]:
            continue
        alert, reason = evaluate(s, panel, history[s], minute, listed=symbols)
        tick["results"][s] = reason
        if alert:
            alerts.append(alert)
    return sorted(alerts, key=lambda a: (a["grade"] != "S", -a["rvol"], a["symbol"]))


def scan_attempts(feed, state, day, minute, tick, deadline, panel, tracked):
    """Retry a failed live scan once, before committing alerts or advancing risk."""
    while True:
        tick["attempts"] += 1
        try:
            alerts = scan(feed, state, day, minute, tick, deadline, panel, tracked)
        except DATA_ERRORS as exc:
            alerts = []
            tick["error"] = error_name(exc)
            tick["transient"] = retryable(exc)
        transient = tick.pop("transient", False)
        if (minute < 6 or not transient or alerts or tick["attempts"] >= 2
                or feed.retry_after or feed.abort.is_set()):
            return alerts
        if deadline-time.monotonic() <= SCAN_RETRY_DELAY:
            # A later invocation may still fit in this minute, but never replay
            # a tick that already supplied bars to the risk tracker.
            if not any(s in panel for s in tracked):
                tick["status"] = "retryable"
            return alerts
        time.sleep(SCAN_RETRY_DELAY)
        # Keep only closed bars from this exact minute and reuse the same deadline.
        retry = dict(at=tick["at"], errors={}, results={}, attempts=tick["attempts"],
                     previous_error=tick["error"])
        tick.clear()
        tick.update(retry)


def track(state, panel, alerts, minute, margin, risk_step, tick):
    watches = state.setdefault("risk", {})
    notices = []
    for symbol, watch in watches.items():
        if risk_engine.active(watch) and symbol in panel:
            update = risk_engine.advance(watch, panel[symbol])
            if update:
                notices.append((symbol, update))
    for alert in alerts:
        symbol = alert["symbol"]
        watch = risk_engine.start(alert, panel[symbol], minute, margin, risk_step)
        if watch is None:
            tick["errors"][symbol] = "缺 ATR 分钟成交"
        else:
            watches[symbol] = watch
    return notices


def run(directory, *, warmup=False, status=False, risk="off", margin=250, risk_step=0):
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
    minute = (at-opening(day))//MINUTE
    last = risk_engine.LAST_MINUTE if risk != "off" else 16
    if not warmup and (not -5 <= minute <= last or not session(day)):
        return
    directory.mkdir(parents=True, exist_ok=True)
    with try_lock(directory/"us-open.lock") as locked:
        if not locked:
            if warmup:
                raise RuntimeError("正在扫描，请稍后检查 --status")
            return
        state = read_json(path, {})
        tracked = []
        if (warmup or risk != "off") and state.get("day") == str(day):
            tracked = [s for s, w in state.get("risk", {}).items()
                       if s in STOCKS and risk_engine.active(w)]
        if warmup:
            # Do not archive live references when manually priming the next session.
            if minute > 16 and (not tracked or minute > risk_engine.LAST_MINUTE):
                day += timedelta(days=1)
            while not session(day):
                day += timedelta(days=1)
            minute = (at-opening(day))//MINUTE
        elif minute > 16 and not tracked:
            return
        if state.get("day") != str(day):
            history = state.pop("history", {})
            if state.get("day"):
                previous = date.fromisoformat(state["day"])
                save(directory/f"{previous}.json", state)
            state = dict(day=str(day), history=history, alerts={}, ticks={},
                         retry_after=state.get("retry_after", 0))
        key = "warmup" if warmup else str(minute)
        ticks = state["ticks"]
        # A same-day upgrade may have a warm flag for only the original 20.
        ready = state.get("warm") and state.get("warm_count") == len(STOCKS)
        previous = ticks.get(key)
        resume = (not warmup and minute >= 6 and previous is not None
                  and previous.get("status") == "retryable" and previous.get("attempts") == 1
                  and at < opening(day)+(minute+1)*MINUTE-500)
        if not warmup and ((previous is not None and not resume) or (minute < 6 and ready)):
            return
        # A read-only hint for the optional observer. Never wait for it, or
        # require its state to exist. Only our saved tick proves completion.
        if not warmup:
            try:
                os.utime(directory/"us-open.lock", times=(at/1000, at/1000))
            except OSError:
                pass
        started = time.monotonic()
        tick = dict(at=stamp(at, seconds=True), errors={}, results={}, attempts=int(resume))
        if resume:
            tick["previous_error"] = previous["error"]
        ticks[key] = tick
        alerts, notices, panel = [], [], {}
        cutoff = opening(day)+minute*MINUTE
        live = not warmup and minute >= 6
        if at < state.get("retry_after", 0):
            tick["error"] = "限流冷却"
        else:
            configure_proxy()
            feed = PublicFeed()
            if live and at-cutoff < 1500:
                time.sleep((1500-(at-cutoff))/1000)
            if live:
                # Leave room for state persistence before the minute expires.
                remaining = (cutoff+MINUTE-at)/1000 - .5
                deadline = min(time.monotonic()+LIVE_BUDGET, started+remaining)
            else:
                deadline = time.monotonic()+(90 if warmup and minute < 3 else 20)
                if minute == 5:
                    # A late warmup shares the same lock as the first live tick.
                    deadline = min(deadline, started+(cutoff+MINUTE-at)/1000-1)
            alerts = scan_attempts(feed, state, day, -1 if warmup else minute, tick,
                                   deadline, panel, tracked)
            state["retry_after"] = feed.retry_after
            if "ready" in tick or not live:
                state["warm_count"] = tick.get("ready", 0)
                state["warm"] = tick.get("ready") == len(STOCKS) and not tick.get("missing")
            finished = now_ms()
            tick["scan_ms"] = round((time.monotonic()-started)*1000)
            if live:
                tick["start_delay_ms"] = at-cutoff
                tick["delay_ms"] = finished-cutoff
            tick["finished"] = stamp(finished, seconds=True)
            if tick.get("status") == "retryable" and finished >= cutoff+MINUTE-500:
                tick["status"] = "failed"
            if live and not cutoff <= finished < cutoff+MINUTE:
                tick["status"] = "failed"
                tick["error"] = "已跨分钟，取消输出"
                alerts = []
            elif live and risk != "off":
                updates = track(state, panel, alerts, minute, margin, risk_step, tick)
                if risk == "notify":
                    notices = updates
            for alert in alerts:
                state["alerts"][alert["symbol"]] = dict(alert, confirmed=stamp(cutoff))
        if alerts or notices:
            tick["status"] = "committed"
        elif tick.get("status") != "retryable":
            tick["status"] = "failed" if tick.get("error") else ("partial" if tick["errors"] else "ok")
        # Persist before stdout so overlapping timers and restarts cannot re-emit.
        save(path, state)
        if warmup:
            print(json.dumps(tick, ensure_ascii=False))
            return 0 if state.get("warm") and not tick.get("error") else 1
        if alerts or notices:
            watches = state.get("risk") if risk == "notify" else None
            print(render(alerts, cutoff, finished, watches, notices), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--status", action="store_true", help="查看最近交易日记录，无网络请求")
    mode.add_argument("--warmup", action="store_true", help="仅准备十日基线，不发送提醒")
    parser.add_argument("--risk", choices=("off", "log", "notify"), default="off",
                        help="关闭、仅记录或推送美股风险参考线")
    parser.add_argument("--margin", type=int, default=250, help="模拟保证金 U（默认 250），固定 5 倍")
    parser.add_argument("--risk-step", type=int, choices=(0, 5, 10), default=0,
                        help="亏损侧参考线累计改善多少 U 才调整，默认每次收紧")
    args = parser.parse_args()
    if args.margin <= 0:
        parser.error("--margin 必须是正整数")
    try:
        return run(Path.home()/".hermes/state/bbn/us-open", **vars(args))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(f"BBN 美股开盘失败 | {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
