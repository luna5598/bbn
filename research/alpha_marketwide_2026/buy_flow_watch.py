"""Independent manual Alpha observations. Rank first, then grade the closed buy flow."""
from dataclasses import asdict
from math import isfinite

from beijing import DAY, midnight, stamp
from daily_moves import count, log, panel_hits, partial_bars, partial_hits
from first_move import FIVE, HOLD, MINUTE, Q
from paper_feed import DATA_ERRORS, bounded_call
from risk_guide import RiskGuide
from surge_watch import HOUR, settle

LIMIT = 20
FACTOR = 1.06
KIND = "buy_flow"
LABELS = {"ordinary": "普通观察", "focus": "🟡 重点观察", "priority": "🟢 优先观察"}


def notify(mode, tier):
    return mode == "all" or (mode == "notify" and tier in ("focus", "priority"))


def grade(window, at):
    """Three consecutive 5m bars, oldest first. Missing volume never counts as buying."""
    if len(window) != 3 or any(t != at-Q+i*FIVE or not (0 <= buy <= volume)
                               or not isfinite(volume)
                               for i, (t, volume, buy) in enumerate(window)):
        raise ValueError("Invalid buy-flow window")
    shares = [buy/volume if volume else 0. for _, volume, buy in window]
    total = sum(volume for _, volume, _ in window)
    share = sum(buy for _, _, buy in window)/total if total else 0.
    tier = "ordinary"
    if min(shares) >= .50:
        tier = "priority" if share >= .55 else "focus"
    return dict(shares=shares, buy=share, tier=tier)


def flow(bars):
    return [(b[0], b[7], b[10]) for b in bars]


def render(row):
    parts = " → ".join(f"{x:.1%}" for x in row["shares"])
    return (f"日涨 6%｜{row['symbol']} 多 · {LABELS[row['tier']]} · 仅人工观察\n"
            f"{stamp(row['at'])} 北京时间 · 当日第 {row['slot']}/{LIMIT} 只 · "
            f"日涨幅 {row['close']/row['opening']-1:+.2%} · 收盘 {row['close']:.9g}\n"
            f"主动买入 15 分钟 {row['buy']:.1%} · 近三根 5 分钟 {parts}")


def observe(state, hits, now, windows, guide):
    info = state["buy_flow"]
    for at, symbol, opening, price in sorted(hits):
        if len(info["slots"]) >= LIMIT:
            break
        if symbol in info["slots"]:
            continue
        info["slots"].append(symbol)
        if at != now:
            log(info, at, symbol, "missed")
            continue
        row = dict(symbol=symbol, day=info["day"], at=at, slot=len(info["slots"]),
                   opening=opening, close=price, **grade(windows(symbol), at))
        tier = row["tier"]
        log(info, at, symbol, tier)
        g = guide or RiskGuide()
        info["samples"].append(dict(row, checked=at+MINUTE, settings=asdict(g),
                                    stop=-g.risk_u, peak=0., race="neither"))
        del info["samples"][:-1200]
        if notify(info["mode"], tier):
            state["outbox"].append(dict(kind=KIND, symbol=symbol, at=at, observation=row,
                                        text=render(row)))
    if len(info["slots"]) == LIMIT:
        info["pool"].clear()
        info["tail"].clear()


def recover(history, hits, day, feed, clock, deadline):
    """On late start only, extend short histories for otherwise unrankable candidates."""
    groups = {}
    for _, symbol, _, price in hits:
        if price is not None:
            continue
        listed, bars = history[symbol]
        end = bars[0][0]
        begin = max(day-DAY, listed)
        n = (end-begin)//FIVE
        groups.setdefault((end, n), []).append(symbol)
    full = history.copy()
    for (end, n), symbols in groups.items():
        if feed.retry_after or clock() >= deadline or n <= 0:
            raise TimeoutError("Buy-flow cold start deferred")
        data = feed.lite_bars(sorted(symbols), end, n, deadline)
        for symbol in symbols:
            older = data[symbol]
            if len(older) != n or any(b[0] != end-(n-i)*FIVE or b[6]+1 != b[0]+FIVE
                                     for i, b in enumerate(older)):
                raise ValueError("Incomplete buy-flow warmup")
            listed, bars = history[symbol]
            full[symbol] = listed, older+bars
    return full


def panel(state, history, now, quarter, day, guide, feed, clock, deadline):
    info = state["buy_flow"]
    info.update(pool={}, tail={}, quarter=quarter)
    if len(info["slots"]) >= LIMIT:
        return
    args = info["slots"], info["through"], day, quarter, FACTOR
    pool, hits = panel_hits(history, *args)
    if any(price is None for _, _, _, price in hits):
        info["uncertain"] = True
        history = recover(history, hits, day, feed, clock, deadline)
        pool, hits = panel_hits(history, *args)
        if any(price is None for _, _, _, price in hits):
            raise ValueError("Cannot rank earlier buy-flow signals")
    info.update(uncertain=False, pool=pool, through=quarter,
                tail={s: flow(history[s][1][-2:]) for s in pool})
    observe(state, hits, now, lambda s: flow(history[s][1][-3:]), guide)


def scan(state, feed, now, clock, history, shared, guide, deadline):
    info = state["buy_flow"]
    quarter = now//Q*Q
    if history:
        day = midnight(quarter)
        previous = info.get("day")
        if previous == day-DAY and quarter == day:
            panel(state, history, now, quarter, previous, guide, feed, clock, deadline)
        if previous != day:
            info.update(day=day, through=day, slots=[], uncertain=False)
        panel(state, history, now, quarter, day, guide, feed, clock, deadline)
    if now % FIVE or now == quarter or info.get("quarter") != quarter or not info["pool"]:
        return
    data = partial_bars(set(info["pool"]), feed, now, clock, shared, deadline)
    if shared is not None:
        shared.update(data)
    hits = partial_hits(info["pool"], data, FACTOR)
    info["through"] = now
    observe(state, hits, now, lambda s: (info["tail"][s]+flow(data[s]))[-3:], guide)


def add_interest(state, feed, now, clock, deadline):
    """Optional lagged OI context, with one shared time budget. Never gate an alert."""
    end = now-FIVE
    for event in state["outbox"]:
        left = (deadline-clock())/1000
        if event["kind"] != KIND or feed.retry_after or left <= 0:
            continue
        try:
            values = bounded_call(left, feed.interest, event["symbol"], end)
            old, new = values[end-HOUR], values[end]
            if min(old, new) <= 0 or not all(map(isfinite, (old, new, new/old))):
                raise ValueError("Invalid OI")
            event["observation"]["oi"] = new/old-1
            event["text"] += f"\n截至 {stamp(end)} · 1 小时持仓量 {new/old-1:+.2%}"
        except DATA_ERRORS:
            count(state["buy_flow"], "oi_missing")


def next_sample(info, now):
    # Two catch-up requests per signal instead of one every minute for six hours.
    for p in info.get("samples", []):
        if "result" in p:
            continue
        start = p["at"]+MINUTE
        # Trend follow-up can advance the same sample before the 30m measurement.
        target = start+(30*MINUTE if p["checked"] < start+30*MINUTE else HOLD)
        if now >= target:
            return p


def due(state, now):
    info = state.get("buy_flow", {})
    return (now % FIVE == 0 and bool(info.get("pool"))) or next_sample(info, now) is not None


def tick(state, feed, now, clock, mode, history, shared, guide, idle):
    if mode == "off" and "buy_flow" not in state:
        return
    info = state.setdefault("buy_flow", dict(pool={}, tail={}, samples=[]))
    info["mode"] = mode
    if mode == "off":
        info.update(pool={}, tail={})
        return
    busy = not idle or state["pending"] or any(e["kind"] == "entry" for e in state["outbox"])
    deadline = 0 if busy else min(now+50_000, clock()+6000)
    try:
        scan(state, feed, now, clock, history, shared, guide, deadline)
    except DATA_ERRORS as exc:
        log(info, now, None, "scan_error")
        info["error"] = dict(at=now, message=str(exc))
    if state["outbox"]:
        add_interest(state, feed, now, clock, min(deadline, clock()+800))
    elif not busy:
        sample = next_sample(info, now)
        if sample:
            settle(info, feed, now, clock, deadline, samples=[sample])


def summary(rows):
    measured = [p for p in rows if p["checked"] >= p["at"]+31*MINUTE]
    closed = [p for p in rows if p.get("result") == "closed"]
    return dict(samples=len(rows), measured_30m=len(measured),
                first_30m=sum(p["race"] == "up" for p in measured),
                adverse_30m=sum(p["race"] == "down" for p in measured),
                both_30m=sum(p["race"] == "both" for p in measured),
                closed=len(closed), pnl_u=sum(p["pnl_u"] for p in closed),
                ambiguous=sum(bool(p.get("ambiguous")) for p in rows),
                unresolved=sum(p.get("result") in ("unresolved", "missing_open") for p in rows))


def status(state):
    info = state.get("buy_flow", {})
    rows = info.get("samples", [])
    return dict(mode=info.get("mode", "off"), limit=LIMIT, slots=info.get("slots", []),
                day_bjt=stamp(info["day"]) if "day" in info else None,
                uncertain=info.get("uncertain", False), recent=info.get("recent", [])[-10:],
                latest=rows[-5:], error=info.get("error"),
                failures={k: info.get(k, 0) for k in ("missed", "scan_error", "sample_error",
                                                     "oi_missing", "stale", "suppressed")},
                total=summary(rows),
                sustained=summary([p for p in rows if p["tier"] != "ordinary"]),
                by_tier={k: summary([p for p in rows if p["tier"] == k]) for k in LABELS},
                first_ten=summary([p for p in rows if p["slot"] <= 10]),
                first_ten_priority=summary([p for p in rows if p["slot"] <= 10 and p["tier"] == "priority"]))
