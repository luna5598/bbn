"""Closed five-minute Alpha breakouts. A separate observation ledger, never orders."""
from dataclasses import asdict
from math import isfinite

import trend_watch as TW

from beijing import DAY, midnight, stamp
from buy_flow_watch import next_sample, recover, summary
from daily_moves import log, partial_bars, reached
from first_move import FIVE, MINUTE, Q, historical_identity
from paper_feed import DATA_ERRORS, bounded_call
from risk_guide import RiskGuide
from surge_watch import HOUR, settle

KIND = "burst"
LIMIT = TW.LIMIT
POOL_LIMIT = TW.POOL_LIMIT
LABELS = {"A+": "🟢 A+ 优先观察", "A": "🟡 A 观察", "extra": "🔵 补充观察"}


def breakout(symbol, bar, previous, quote24):
    """previous contains (traded high, quote volume) for the prior hour only."""
    t, op, close, volume, buy = bar[0], bar[1], bar[4], bar[7], bar[10]
    if (volume < 100_000 or not reached(close, op, 1.03) or not reached(buy, volume, .55)
            or len(previous) < 12 or close <= max(h for h, _ in previous)
            or (quote24 is not None and quote24 < 500_000)):
        return None
    hourly = sum(v for _, v in previous)
    if hourly <= 0 or volume*12 < 5*hourly:
        return None
    return dict(symbol=symbol, at=t+FIVE, close=close, volume=volume,
                rise=close/op-1, ratio=volume*12/hourly, buy=buy/volume)


def pair(bar, detector=breakout):
    # Preserve the legacy two-field burst cache for upgrades and rollbacks.
    baseline = (bar[2] if bar[7] else 0, bar[7])
    return baseline if detector is breakout else baseline+(bar[1], bar[4], bar[10])


def build(history, day, quarter, through, seen, detector=breakout):
    """Reconstruct missed first hits, and compact baselines for the next two closes."""
    hits, pool, missing = [], {}, []
    for symbol, (listed, bars) in history.items():
        if (symbol in seen or listed > day or len(bars) < 288
                or not historical_identity(symbol, day)["allowed"]):
            continue
        opening = None
        for i in range(len(bars)-(quarter-day)//FIVE, len(bars)):
            b = bars[i]
            if not b[7]:
                continue
            opening = opening or b[1]
            if reached(b[2], opening, 1.20):
                break
            if b[0]+FIVE <= through or b[0] < listed+DAY or b[7] < 100_000:
                continue
            row = detector(symbol, b, [pair(v, detector) for v in bars[i-12:i]],
                           sum(v[7] for v in bars[i-288:i]) if i >= 288 else None)
            if row:
                if i < 288:
                    missing.append((row["at"], symbol, opening, None))
                else:
                    hits.append(row)
                break
        else:
            # Each suffix excludes the future partial-quarter bars, added at scan time.
            pool[symbol] = dict(opening=opening, tail=[pair(v, detector) for v in bars[-12:]],
                                totals=[sum(v[7] for v in bars[-n:])
                                        if listed <= quarter-n*FIVE else None for n in (288, 287)])
    return hits, pool, missing


def partial(pool, data, detector=breakout):
    hits = []
    for symbol, ctx in pool.items():
        previous = ctx["tail"].copy()
        opening, added = ctx["opening"], 0
        for i, b in enumerate(data[symbol]):
            if b[7]:
                opening = opening or b[1]
                if reached(b[2], opening, 1.20):
                    break
                total = ctx["totals"][i]
                if total is not None:
                    row = detector(symbol, b, previous[-12:], total+added)
                    if row:
                        hits.append(row)
                        break
            previous.append(pair(b, detector))
            added += b[7]
    return hits


def refresh(info, history, day, quarter, feed, clock, deadline, detector=breakout):
    if info.get("pool_day") != day:
        info.update(pool_day=day, seen=[], through=day, pool={}, quarter=None)
    hits, pool, missing = build(history, day, quarter, info["through"], info["seen"], detector)
    if missing:
        # Only extend symbols with a plausible pre-start breakout. Never guess ranks.
        full = recover(history, missing, day, feed, clock, deadline)
        hits, pool, missing = build(full, day, quarter, info["through"], info["seen"], detector)
        if missing:
            raise ValueError("Incomplete burst warmup")
    info.update(pool=pool, quarter=quarter, through=quarter)
    return hits


def scan(info, history, shared, now, feed, clock, deadline, detector=breakout):
    quarter = now//Q*Q
    live = []
    if history:
        info.update(pool={}, quarter=None)
        day = midnight(quarter)
        if quarter == day:
            # Last candle still uses yesterday's open. Notification quotas use T.
            hits = refresh(info, history, day-DAY, quarter, feed, clock, deadline, detector)
            live.extend(rank(info, hits, now))
        hits = refresh(info, history, day, quarter, feed, clock, deadline, detector)
        live.extend(rank(info, hits, now))
    if (now % FIVE == 0 and now != quarter and info.get("quarter") == quarter
            and info["pool"] and len(info["seen"]) < POOL_LIMIT):
        data = partial_bars(set(info["pool"]), feed, now, clock, shared, deadline)
        if shared is not None:
            shared.update(data)
        live.extend(rank(info, partial(info["pool"], data, detector), now))
        info["through"] = now
    return live


def rank(info, hits, now):
    live = []
    for row in sorted(hits, key=lambda r: (r["at"], r["symbol"])):
        symbol = row["symbol"]
        if len(info["seen"]) >= POOL_LIMIT:
            break
        if symbol in info["seen"]:
            continue
        info["seen"].append(symbol)
        info["pool"].pop(symbol, None)
        if row["at"] != now:
            log(info, row["at"], symbol, "missed")
            continue
        row["rank"] = len(info["seen"])
        live.append(row)
    return live


def context(minutes, at, oi):
    if len(minutes) != 245 or any(b[0] != at-(245-i)*MINUTE or b[6]+1 != b[0]+MINUTE
                                  for i, b in enumerate(minutes)):
        raise ValueError("Incomplete burst minute history")
    last = minutes[-1]
    if not last[7] or last[2] <= last[3]:
        raise ValueError("No measurable final minute")
    wick = (last[2]-max(last[1], last[4]))/(last[2]-last[3])
    prior = minutes[:-5]
    before = [b for b in prior if b[7]]
    if not before:
        raise ValueError("No trades before breakout")
    change = before[-1][4]/before[0][1]-1
    high, low, box = 0, float("inf"), 0
    for b in reversed(prior):
        if b[7]:
            high, low = max(high, b[2]), min(low, b[3])
            if high > low*1.03:
                break
        box += 1
    end = at-FIVE
    start, finish = oi[end-Q], oi[end]
    if not (start > 0 and finish > 0 and all(map(isfinite, (start, finish, finish/start)))):
        raise ValueError("Invalid burst OI")
    change_oi = finish/start-1
    tier = "ordinary"
    if round(wick, 12) <= .40 and finish < start:
        tier = "A+" if change >= 0 or box >= 30 else "A"
    return dict(wick=wick, box=box, change=change, oi=change_oi, tier=tier)


def score(row, market):
    return sum((row["box"] >= 30, .0005 <= round(-row["oi"], 12) < .005,
                round(row["change"], 12) <= .05,
                market is not None and round(market, 12) >= -.003))


def render(row):
    market = "缺失" if row["market"] is None else f'{row["market"]:+.2%}'
    return (f"Alpha 突发启动｜{row['symbol']} 多 · {LABELS[row['tier']]} · 仅人工观察\n"
            f"{stamp(row['at'])} 北京时间 · 当日重点 {row['slot']}/{LIMIT} · 收盘 {row['close']:.9g}\n"
            f"5 分钟 {row['rise']:+.2%} · 成交额 {row['volume']:,.0f} U · 放量 {row['ratio']:.1f} 倍"
            f" · 主动买入 {row['buy']:.1%}\n"
            f"末分钟上影 {row['wick']:.1%} · 启动前 OI15 {row['oi']:+.3%} · 横盘 {row['box']} 分钟\n"
            f"前 4 小时 {row['change']:+.2%} · 大盘 1 小时 {market} · 补充条件 {row['score']}/4")


def market_change(feed, end, clock, deadline):
    changes = []
    for symbol in ("BTCUSDT", "ETHUSDT"):
        if feed.retry_after:
            raise TimeoutError("Paused")
        bars = bounded_call((deadline-clock())/1000, feed.bars, symbol, FIVE, end, 12)
        if len(bars) != 12 or bars[0][0] != end-HOUR or bars[-1][6]+1 != end:
            raise ValueError("Incomplete benchmark")
        changes.append(bars[-1][4]/bars[0][1]-1)
    return sum(changes)/2


def observe(state, rows, now, market, guide):
    info = state[KIND]
    # At the same close a supplement cannot displace a qualifying priority alert.
    for row in sorted(rows, key=lambda r: (r["tier"] == "ordinary", r["symbol"])):
        symbol = row["symbol"]
        row.update(market=market, score=score(row, market))
        slots = info["slots"]
        if (row["tier"] == "ordinary" and now-info["day"] >= 15*HOUR
                and len(slots) < 2 and row["score"] >= 2):
            row["tier"] = "extra"
        selected = row["tier"] in LABELS and len(slots) < LIMIT and symbol not in slots
        if selected:
            slots.append(symbol)
            row["slot"] = len(slots)
        reason = row["tier"] if selected or row["tier"] == "ordinary" else "skipped_limit"
        log(info, now, symbol, reason)
        g = guide or RiskGuide()
        # Keep rejected candidates too, so selection and control use the same prices.
        info["samples"].append(dict(row, checked=now+MINUTE, settings=asdict(g),
                                    stop=-g.risk_u, peak=0., race="neither"))
        del info["samples"][:-1200]
        if not selected:
            continue
        sample = info["samples"][-1]
        if "trend" in state and TW.merged(state["trend"]):
            # Retain original slot and grading even if the merged quota is full.
            if not TW.admit(state["trend"], sample, supplement=False):
                continue
            row = dict(row, slot=sample["focus_slot"])
        if info["mode"] == "notify":
            state["outbox"].append(dict(kind=KIND, symbol=symbol, at=now,
                                        observation=row, text=render(row)))


def evaluate(state, feed, hits, now, clock, deadline, guide):
    info = state[KIND]
    rows = []
    for row in hits:
        symbol = row["symbol"]
        try:
            if feed.retry_after or clock() >= deadline:
                raise TimeoutError("Late burst data")
            bars = bounded_call((deadline-clock())/1000, feed.bars, symbol, MINUTE, now, 245)
            if bars[-1][4] != row["close"] or feed.retry_after:
                raise ValueError("Inconsistent burst close or paused feed")
            oi = bounded_call((deadline-clock())/1000, feed.interest, symbol, now-FIVE)
            row.update(context(bars, now, oi))
            rows.append(row)
        except DATA_ERRORS as exc:
            log(info, now, symbol, "context_error")
            info["error"] = dict(at=now, symbol=symbol, message=str(exc))
    if not rows:
        return
    try:
        market = market_change(feed, now-FIVE, clock, min(deadline, clock()+1500))
    except DATA_ERRORS:
        market = None  # Unknown earns no point. It never changes an A+ or A.
        log(info, now, None, "market_missing")
    if clock() >= now+50_000:
        log(info, now, None, "late")
        return
    observe(state, rows, now, market, guide)


def annotate_book(event, book):
    if not book:
        event["text"] += "\n无新鲜盘口，偏离未知"
        return
    row = event["observation"]
    drift = round(book["ask"]/row["close"]-1, 10)
    note = " · 留意追价" if drift > .02 else " · 快速回落" if drift < -.02 else ""
    row.update(ask=book["ask"], quote_at=book["time"], drift=drift)
    event["text"] += f"\n卖一 {book['ask']:.9g} · 较信号收盘 {drift:+.2%}{note}"


def due(state, now, trend=False):
    info = state.get(KIND, {})
    return ((trend and TW.due(state, now))
            or now % FIVE == 0 and info.get("quarter") == now//Q*Q
            and bool(info["pool"]) and len(info["seen"]) < POOL_LIMIT
            or next_sample(info, now) is not None)


def tick(state, feed, now, clock, mode, history, shared, guide, idle, trend=False):
    if mode == "off" and KIND not in state:
        return
    info = state.setdefault(KIND, dict(samples=[], pool={}, seen=[]))
    info["mode"] = mode
    if info.get("day") != midnight(now):
        info.update(day=midnight(now), slots=[])
    if trend or "trend" in state:
        TW.begin(state, now, mode if trend else "off")
    if mode == "off":
        info.update(pool={}, quarter=None)
        return
    busy = not idle or state["pending"] or any(e["kind"] == "entry" for e in state["outbox"])
    deadline = min(now+50_000, clock()+(0 if busy else 2500 if state["outbox"] else 12_000))
    try:
        if history or now % FIVE == 0:
            hits = scan(info, history, shared, now, feed, clock, deadline)
            if hits:
                evaluate(state, feed, hits, now, clock, deadline, guide)
    except DATA_ERRORS as exc:
        log(info, now, None, "scan_error")
        info["error"] = dict(at=now, message=str(exc))
    if trend:
        extra = state["trend"]
        if history or now % FIVE == 0:
            try:
                # Zero permits fresh complete shared bars, without any optional I/O.
                hits = scan(extra, history, shared, now, feed, clock, 0 if busy else deadline,
                            TW.breakout)
                if clock() < now+50_000:
                    TW.observe(state, hits, now, guide)
                elif hits:
                    log(extra, now, None, "late")
            except DATA_ERRORS as exc:
                log(extra, now, None, "scan_error")
                extra["error"] = dict(at=now, message=str(exc))
        TW.follow(state, feed, now, clock, deadline, busy)
    if not busy and not state["outbox"]:
        sample = next_sample(info, now)
        if sample:
            settle(info, feed, now, clock, deadline, samples=[sample])


def status(state):
    info = state.get(KIND, {})
    rows = info.get("samples", [])
    selected = [p for p in rows if "slot" in p]
    return dict(mode=info.get("mode", "off"), day_bjt=stamp(info["day"]) if "day" in info else None,
                slots=info.get("slots", []), limit=LIMIT, candidates=info.get("seen", []),
                recent=info.get("recent", [])[-10:], latest=selected[-5:], error=info.get("error"),
                failures={k: info.get(k, 0) for k in ("missed", "scan_error", "context_error", "late",
                                                     "market_missing", "sample_error", "stale", "suppressed")},
                all_breakouts=summary(rows),
                original_priority=summary([p for p in rows if p["tier"] in ("A+", "A")]),
                selected=summary(selected),
                by_tier={t: summary([p for p in selected if p["tier"] == t]) for t in LABELS})
