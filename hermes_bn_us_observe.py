#!/usr/bin/env python3
"""Independent US open research tick. Only low-volume watches may reach stdout."""
import argparse
from datetime import datetime, timedelta
from itertools import accumulate
import json
from pathlib import Path
import sys
import time

import hermes_bn_us_open as live
from bn_phase_engine import us_open_risk as risk
from bn_phase_engine.us_open import (BENCH, MINUTE, NY, STOCKS, evaluate,
                                     history_days, opening, session)
from bn_phase_engine.us_observe import MARKET, activity, classify, first_move

# Keep room for the next formal tick even after a late scheduler start.
OFFSET_MS = 10_000
WARM_BATCH = 120
MANUAL_BATCH = 500
BUDGET = 25
STOP_MS = 50_000
START_GRACE = .4
PRIMARY_WAIT = 10.
MIN_COVERAGE = .90


def wait_for_primary(directory, day, minute, at, tick, manual=False):
    """Never take the formal lock, even briefly. A busy lock would drop its tick."""
    cutoff = opening(day)+minute*MINUTE
    started = time.monotonic()
    # Limit polling when a single-worker scheduler dispatched us first.
    limit = min(PRIMARY_WAIT, (cutoff+STOP_MS-at)/1000)
    while True:
        try:
            state = live.read_json(directory/"us-open.json", {})
            if state.get("retry_after", 0) > at:
                return "正式任务限流冷却"
            if manual or minute < -5:
                return None
            same = state.get("day") == str(day)
            current = state.get("ticks", {}).get(str(minute)) if same else None
            if current:
                status = tick["primary_status"] = current.get("status")
                if status not in ("ok", "partial", "committed"):
                    return "正式任务失败或待重试"
                return None
            if (minute < 6 and same and state.get("warm")
                    and state.get("warm_count") == len(STOCKS)):
                return None
            try:
                stamp = (directory/"us-open.lock").stat().st_mtime_ns//1_000_000
            except FileNotFoundError:
                stamp = 0
            running = cutoff <= stamp < cutoff+MINUTE
            # Risk monitoring is optional. No formal tick is due if it is off.
            if minute > 16 and not running:
                return None
        except (OSError, ValueError, TypeError, AttributeError):
            return "正式任务状态不可读"
        elapsed = time.monotonic()-started
        if elapsed >= limit or (not running and elapsed >= START_GRACE):
            return "未等到正式任务完成"
        time.sleep(min(.1, limit-elapsed))


def universe(info, days):
    listed = {r["symbol"]: int(r.get("onboardDate") or 0) for r in info["symbols"]
              if r.get("status") == "TRADING" and r.get("quoteAsset") == "USDT"
              and r.get("contractType") == "TRADIFI_PERPETUAL"
              and r.get("underlyingType") == "EQUITY"}
    stocks = [s for s in MARKET if s in listed]
    eligible = [s for s in stocks if listed[s] <= opening(days[-1])]
    return stocks, eligible, BENCH in listed


def warm(feed, cache, days, eligible, tick, deadline, manual):
    jobs = [(s, d, 15) for s in eligible for d in days if s not in cache[str(d)]]
    jobs = jobs[:MANUAL_BATCH if manual else WARM_BATCH]
    tick["requested"] = len(jobs)
    for (s, d, _), bars in live.collect(feed, jobs, deadline, tick["errors"], live=True):
        cache[str(d)][s] = list(accumulate(b.quote for b in bars))


def pending(record):
    return "first15" not in record or risk.active(record["risk"])


def follow(records, panel):
    for s, item in records.items():
        if s not in panel or not pending(item):
            continue
        bars = panel[s]
        if risk.active(item["risk"]):
            risk.advance(item["risk"], bars)
        if "first15" not in item:
            result = first_move(item["signal"], bars, item["risk"]["notional"]/5)
            if result:
                item["first15"] = result


def scan(feed, state, day, minute, tick, deadline, manual):
    days = history_days(day)
    cache = state["history"] = {str(d): state["history"].get(str(d), {}) for d in days}
    records = state["records"]
    targets = [s for s, item in records.items() if pending(item)]
    panel = {}

    def fetch(symbols):
        jobs = [(s, day, minute) for s in dict.fromkeys(symbols) if s not in panel]
        tick["requested"] = tick.get("requested", 0)+len(jobs)
        for (s, _, _), bars in live.collect(feed, jobs, deadline, tick["errors"], live=True):
            panel[s] = bars
        tick["live_ok"] = len(panel)

    if not manual and minute >= 6:
        cutoff = opening(day)+minute*MINUTE
        server = int(live.metadata(feed, "time", deadline, True)["serverTime"])
        if not cutoff <= server < cutoff+MINUTE:
            tick["error"] = "交易所时间与本机分钟不一致"
            return []
        # A metadata outage must not prevent catch-up for existing references.
        fetch(targets)
        follow(records, panel)
        if minute > 16:
            return []
    info = live.metadata(feed, "exchangeInfo", deadline, True)
    listed, eligible, benchmark = universe(info, days)
    tick.update(listed=len(listed), eligible=len(eligible), benchmark=benchmark)
    if manual or minute < 6:
        warm(feed, cache, days, eligible, tick, deadline, manual)
    history = {s: [cache[str(d)][s] for d in days] for s in eligible
               if all(s in cache[str(d)] for d in days)}
    tick["ready"] = len(history)
    if not benchmark or len(history) < MIN_COVERAGE*len(MARKET):
        tick["error"] = "缺 QQQ 或十日基线覆盖不足"
        return []
    if manual or minute < 6:
        state["warm"] = len(history) == len(eligible)
        return []

    fetch([BENCH]+[s for s in STOCKS if s in listed])
    if BENCH not in panel:
        tick["error"] = "缺 QQQ 行情"
        return []
    candidates = []
    for s in STOCKS:
        if s in records:
            continue
        if s not in history:
            tick["results"][s] = "缺十日基线或不在交易"
            continue
        signal, reason = evaluate(s, panel, history[s], minute, listed=listed, min_rvol=.5)
        tick["results"][s] = reason
        if signal:
            candidates.append(signal)
    if not candidates:
        return []

    # Do not request the other equities on minutes without a due candidate.
    fetch(listed)
    ratios = {t: activity(panel, history, t) for t in {a["minute"] for a in candidates}}
    tick["samples"] = {str(t): len(r) for t, r in ratios.items()}
    found = []
    for a in candidates:
        s = a["symbol"]
        sample = ratios[a["minute"]]
        if len(sample) < MIN_COVERAGE*len(MARKET):
            tick["error"] = "有效量比覆盖不足"
            continue
        entry = classify(a, panel, sample, listed)
        if not entry:
            tick["results"][s] = "缺有效市场基线"
            continue
        if not (entry["formal"] or entry["low"] or entry["shadow"]):
            tick["results"][s] = "未达观察条件"
            continue
        watch = risk.start(entry, panel[s], minute, state["margin"], 0)
        if watch is not None:
            found.append(dict(signal=entry, risk=watch))
        else:
            tick["results"][s] = "缺 ATR 成交"
    return found


def render(items, cutoff, delay_ms=0):
    lines = [f"美股低量共振观察｜{live.stamp(cutoff)} 北京时间｜扫描延迟 {delay_ms/1000:.1f}s｜仅观察，未下单"]
    for a in items:
        direction = "多" if a["side"] > 0 else "空"
        lines.extend([
            f"{a['symbol']} {direction}｜确认收 {a['close']:.8g}｜观察评分 {a['score']}/5",
            f"量比 {a['rvol']:.3f}×｜市场 M {a['market']:.3f}×（{a['sample']}只）"
            f"｜观察门槛 {a['low_floor']:.3f}×",
            f"顺向相对 QQQ {a['relative']:+.2f}pp｜{a['sector']} 同向 {a['breadth']:.0%}"
            f"｜主动成交持续｜未达正式2倍门槛",
        ])
    return "\n".join(lines)


def run(directory, *, mode="log", margin=250, warmup=False, status=False):
    path = directory/"observe.json"
    if status:
        state = live.read_json(path, {})
        state.pop("history", None)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return
    at = live.now_ms()
    day = datetime.fromtimestamp(at/1000, NY).date()
    minute = (at-opening(day))//MINUTE
    if warmup and -7 <= minute <= 16 and session(day):
        print(json.dumps({"error": "正式扫描时段暂停手动预热"}, ensure_ascii=False))
        return 1
    if not warmup and (not -25 <= minute <= risk.LAST_MINUTE or not session(day)):
        return
    directory.mkdir(parents=True, exist_ok=True)
    with live.try_lock(directory/"observe.lock") as locked:
        if not locked:
            return 1 if warmup else None
        state = live.read_json(path, {})
        if warmup:
            if minute > 16 and (minute > risk.LAST_MINUTE or state.get("day") != str(day)
                                or not any(map(pending, state.get("records", {}).values()))):
                day += timedelta(days=1)
            while not session(day):
                day += timedelta(days=1)
        elif minute > 16 and (state.get("day") != str(day)
                              or not any(map(pending, state["records"].values()))):
            return
        if state.get("day") != str(day):
            history = state.pop("history", {})
            if state.get("day"):
                previous = datetime.fromisoformat(state["day"]).date()
                live.save(directory/f"{previous}.json", state)
            state = dict(day=str(day), history=history, records={}, ticks={},
                         retry_after=state.get("retry_after", 0))
        key = "warmup" if warmup else str(minute)
        if not warmup and (key in state["ticks"] or (minute < 6 and state.get("warm"))):
            return
        state["margin"] = margin
        tick = state["ticks"][key] = dict(errors={}, results={}, mode=mode)
        cutoff = opening(day)+minute*MINUTE
        found = []
        primary = directory.parent/"us-open"
        started = time.monotonic()
        if at < state["retry_after"]:
            tick["error"] = "限流冷却"
        elif not warmup and at >= cutoff+STOP_MS:
            tick["error"] = "启动过晚，预留下一分钟"
        else:
            error = wait_for_primary(primary, day, minute, at, tick, warmup)
            tick["primary_wait_ms"] = round((time.monotonic()-started)*1000)
            if error:
                tick["error"] = error
        if "error" not in tick:
            if not warmup:
                delay = (cutoff+OFFSET_MS-at-tick["primary_wait_ms"])/1000
                if delay > 0:
                    time.sleep(delay)
            now = live.now_ms()
            budget = 90 if warmup else min(BUDGET, (cutoff+STOP_MS-now)/1000)
            if not warmup:
                tick["start_delay_ms"] = now-cutoff
            if budget <= 0:
                tick["error"] = "启动过晚，预留下一分钟"
            else:
                deadline = time.monotonic()+budget
                live.configure_proxy()
                feed = live.PublicFeed()
                try:
                    found = scan(feed, state, day, minute, tick, deadline, warmup)
                except live.DATA_ERRORS as exc:
                    tick["error"] = live.error_name(exc)
                state["retry_after"] = feed.retry_after
                if feed.abort.is_set():
                    tick["error"] = "行情请求暂停"
                    found = []
        finished = live.now_ms()
        tick["finished"] = live.stamp(finished, seconds=True)
        if not warmup:
            tick["delay_ms"] = finished-cutoff
            if not cutoff <= finished < cutoff+MINUTE:
                tick["error"] = "跨分钟取消"
                found = []
        notices = []
        for item in found:
            signal = item["signal"]
            state["records"][signal["symbol"]] = item
            if mode == "notify" and signal["low"]:
                notices.append(signal)
        tick["committed"] = [a["symbol"] for a in notices]
        live.save(path, state)
        if warmup:
            print(json.dumps(tick, ensure_ascii=False))
            return 0 if state.get("warm") and not tick.get("error") else 1
        if notices:
            print(render(notices, cutoff, tick["delay_ms"]), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--warmup", action="store_true")
    options.add_argument("--status", action="store_true")
    parser.add_argument("--mode", choices=("log", "notify"), default="log")
    parser.add_argument("--margin", type=int, default=250)
    args = parser.parse_args()
    if args.margin <= 0:
        parser.error("--margin 必须为正整数")
    return run(Path.home()/".hermes/state/bbn/us-observe", **vars(args))


if __name__ == "__main__":
    sys.exit(main())
