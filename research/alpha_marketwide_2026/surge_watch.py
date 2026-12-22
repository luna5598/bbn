"""Opt-in Beijing-day Alpha watch. No order or paper-position access."""
from dataclasses import asdict
from math import isfinite
from statistics import median

from beijing import DAY, midnight, stamp
from first_move import FIVE, HOLD, LIQUID, MINUTE, Q, historical_identity
from paper_feed import DATA_ERRORS, bounded_call
from risk_guide import RiskGuide
from paper_timing import fresh_quote

HOUR = 60*MINUTE
LIMIT = 3
KINDS = ("surge_early", "surge_confirm")


def count(info, key):
    info[key] = info.get(key, 0)+1


def log(info, at, symbol, reason):
    count(info, reason)
    info.setdefault("recent", []).append(dict(at=at, time_bjt=stamp(at), symbol=symbol, reason=reason))
    del info["recent"][:-20]


def due(state, now):
    info = state.get("surge", {})
    if any("result" not in p and now >= p["checked"]+MINUTE for p in info.get("samples", [])):
        return True
    return now % FIVE == 0 and bool(info.get("active") or info.get("pool"))


def publish(state, row, at, text, *, confirmed=False):
    info = state["surge"]
    if info["mode"] == row["mode"] == "notify":
        state["outbox"].append(dict(kind=KINDS[int(confirmed)], symbol=row["symbol"], at=at,
                                    text=text, observation=row.copy()))


def select(state, day, candidates, now):
    """Spend slots in causal order, even when a close was missed. Never notify late."""
    info = state["surge"]
    for at, symbol, opening, price in sorted(candidates):
        if len(info["slots"]) >= LIMIT:
            break
        if symbol in info["slots"]:
            continue
        if price is None:
            # The cold panel lacks the earlier rolling turnover. Do not promote a later coin.
            info["uncertain"] = True
            log(info, at, symbol, "unknown_rank")
            break
        info["slots"].append(symbol)
        if at != now:
            log(info, at, symbol, "missed_early")
            continue
        row = dict(symbol=symbol, day=day, slot=len(info["slots"]), alert=at, checked=at,
                   reference=price, opening=opening, mode=info["mode"], box=[])
        info["active"][f"{day}:{symbol}"] = row
        log(info, at, symbol, "early")
        publish(state, row, at,
                f"日内大涨观察｜{symbol} · 当日第 {row['slot']} 只 · 仅人工观察\n"
                f"{stamp(at)} 北京时间 · 日涨幅 {price/opening-1:+.2%} · 收盘 {price:.9g}\n"
                f"截至 {stamp(at+HOUR)} 等待横盘放量突破和增仓确认")


def refresh(state, history, quarter, now):
    """Use the complete panel to recover missed rankings, including the 00:00 close."""
    info = state["surge"]
    day = midnight(quarter)
    previous = info.get("day")
    if previous == day-DAY and quarter == day:
        rank_panel(state, history, previous, quarter, now)
    if previous != day:
        info.update(day=day, slots=[], uncertain=False, through=day)
    rank_panel(state, history, day, quarter, now)


def rank_panel(state, history, day, quarter, now):
    info = state["surge"]
    pool, hits = {}, []
    info.update(quarter=quarter, pool=pool)
    if len(info["slots"]) == LIMIT or info["uncertain"]:
        return
    for symbol, (listed, bars) in history.items():
        if (listed > day or symbol in info["slots"] or not historical_identity(symbol, day)["allowed"]
                or len(bars) < 288 or bars[0][0] > day):
            continue
        opening = None
        for i in range(len(bars)-(quarter-day)//FIVE, len(bars)):
            b = bars[i]
            if b[7] <= 0:
                continue
            opening = opening or b[1]
            if b[2] >= opening*1.2:
                break
            at = int(b[0])+FIVE
            if at <= info["through"] or b[4] < opening*1.08:
                continue
            end = i+1-(at % Q)//FIVE
            if end < 288:
                if listed > at-at%Q-DAY:
                    continue
                hits.append((at, symbol, opening, None))
                break
            if sum(v[7] for v in bars[end-288:end]) >= LIQUID:
                hits.append((at, symbol, opening, b[4]))
                break
        else:
            if sum(v[7] for v in bars[-288:]) >= LIQUID:
                pool[symbol] = opening
    select(state, day, hits, now)
    info["through"] = quarter
    if info["uncertain"] or len(info["slots"]) == LIMIT:
        pool.clear()


def rank_partial(state, bars, now):
    info = state["surge"]
    hits = []
    for symbol, opening in list(info["pool"].items()):
        for b in bars[symbol]:
            if b[7] <= 0:
                continue
            opening = opening or b[1]
            if b[2] >= opening*1.2:
                del info["pool"][symbol]
                break
            if b[4] >= opening*1.08:
                hits.append((int(b[0])+FIVE, symbol, opening, b[4]))
                del info["pool"][symbol]
                break
    select(state, info["day"], hits, now)
    info["through"] = now
    if len(info["slots"]) == LIMIT:
        info["pool"].clear()


def advance(row, b):
    """Only the first qualifying candle consumes the OI check."""
    if b[0] != row["checked"] or b[6]+1 != b[0]+FIVE:
        raise ValueError("Incomplete surge window")
    row["checked"] += FIVE
    if b[3] < .96*row["reference"]:
        return "invalidated"
    box = row["box"]
    if len(box) == 3:
        high, low = max(x[0] for x in box), min(x[1] for x in box)
        typical = median(x[2] for x in box)
        if (min(x[2] for x in box) > 0 and high/low <= 1.04
                and b[4] > max(b[1], high, row["reference"]) and b[7] >= 1.5*typical):
            row.update(high=high, width=high/low-1, close=b[4], ratio=b[7]/typical)
            return "break"
    box.append([b[2], b[3], b[7]])
    del box[:-3]
    if row["checked"] >= row["alert"]+HOUR:
        return "expired"


def confirm(state, row, feed, now, clock, deadline, guide):
    info = state["surge"]
    end = now-FIVE
    try:
        if feed.retry_after or clock() >= deadline:
            raise TimeoutError
        data = bounded_call(min(4, (deadline-clock())/1000), feed.interest, row["symbol"], end)
        old, new = data[end-HOUR], data[end]
        if not all(isfinite(v) and v > 0 for v in (old, new)) or clock() >= deadline:
            raise ValueError("No timely OI pair")
    except DATA_ERRORS:
        return "oi_missing"
    row["oi"] = new/old-1
    if row["oi"] < .02-1e-12:
        return "oi_low"
    g = guide or RiskGuide()
    info["samples"].append(dict(symbol=row["symbol"], at=now, checked=now+MINUTE,
                                settings=asdict(g), stop=-g.risk_u, peak=0., race="neither",
                                slot=row["slot"], oi=row["oi"], width=row["width"], ratio=row["ratio"]))
    del info["samples"][:-200]
    text = (f"日内放量突破｜{row['symbol']} 多 · 仅人工观察\n"
            f"{stamp(now)} 北京时间 · 距初筛 {(now-row['alert'])//MINUTE} 分钟 · "
            f"日涨幅 {row['close']/row['opening']-1:+.2%} · 收盘 {row['close']:.9g}\n"
            f"横盘振幅 {row['width']:.2%} · 成交额 {row['ratio']:.2f} 倍 · "
            f"1 小时增仓 {row['oi']:+.2%} · 收盘高于箱顶 {row['close']/row['high']-1:.2%}")
    if row["mode"] == info["mode"] == "notify" and hasattr(feed, "book"):
        # A quote is for display only. Never use it for confirmation or simulated entry.
        note = "未取得新鲜卖一价"
        try:
            left = min(1, (deadline-clock())/1000)
            if left > 0 and not feed.retry_after:
                book = bounded_call(left, feed.book, row["symbol"])
                seen = clock()
                if (seen < deadline and fresh_quote(now, seen, book["time"])
                        and 0 < book["bid"] <= book["ask"] and isfinite(book["ask"])):
                    row["ask"] = book["ask"]
                    row["quote_at"] = book["time"]
                    note = (f"{stamp(book['time'], seconds=True)} 卖一 {book['ask']:.9g} · "
                            f"较突破收盘 {book['ask']/row['close']-1:+.2%}")
        except DATA_ERRORS:
            pass
        text += "\n"+note
    if guide:
        text += (f"\n模拟参考 {g.margin_u:g}U × {g.leverage:g} · +{g.breakeven_u:g}U 保本 · "
                 f"+{g.lock_trigger_u:g}U 后跟踪峰值 60% · +{g.reduce_u:g}U 减半")
    publish(state, row, now, text, confirmed=True)
    return "confirmed"


def follow(state, data, feed, now, clock, deadline, guide):
    info = state["surge"]
    for key, row in list(info["active"].items()):
        symbol = row["symbol"]
        reason = None
        if now > row["alert"]+HOUR:
            reason = "expired"
        else:
            for b in data.get(symbol, []):
                if b[0] < row["checked"]:
                    continue
                if b[0] > row["checked"]:
                    break  # The next full panel can recover the gap.
                reason = advance(row, b)
                if reason == "break":
                    reason = ("missed_break" if row["checked"] != now else
                              confirm(state, row, feed, now, clock, deadline, guide))
                if reason:
                    break
        if reason:
            log(info, row["checked"], symbol, reason)
            del info["active"][key]


def scan(state, feed, now, clock, history, shared, guide, deadline):
    info = state["surge"]
    quarter = now//Q*Q
    data = {}
    if history:
        refresh(state, history, quarter, now)
        data = {s: bars for s, (_, bars) in history.items()}
    if now % FIVE:
        return
    if now != quarter and info.get("quarter") == quarter:
        symbols = set(info["pool"]) | {w["symbol"] for w in info["active"].values()}
        n = (now-quarter)//FIVE
        data = dict(shared or {})
        missing = sorted(symbols-data.keys())
        if missing and not feed.retry_after and clock() < deadline:
            data.update(feed.lite_bars(missing, now, n, deadline))
        def valid(bars):
            return len(bars) == n and all(b[0] == quarter+i*FIVE and b[6]+1 == b[0]+FIVE
                                          for i, b in enumerate(bars))

        if not all(valid(data.get(s, ())) for s in symbols) or clock() >= deadline:
            raise ValueError("Incomplete or late surge batch")
        rank_partial(state, data, now)
    follow(state, data, feed, now, clock, deadline, guide)


def track(p, bar):
    """Closed-minute reference only. Flag ambiguous bars, never claim an actual fill."""
    if bar[0] != p["checked"] or bar[6]+1 != p["checked"]+MINUTE:
        raise ValueError("Missing reference minute")
    g = RiskGuide(**p["settings"])
    if "opened" not in p:
        if bar[7] <= 0:
            p["result"] = "missing_open"
            return
        p["opened"] = bar[1]
    p["checked"] += MINUTE
    elapsed = p["checked"]-p["at"]-MINUTE
    if bar[7] > 0:
        op, high, low, close = [round(g.margin_u*g.leverage*(price/p["opened"]-1), 8)
                                for price in bar[1:5]]
        p["last_u"] = close
        if elapsed <= 30*MINUTE and p["race"] == "neither":
            up, down = high >= g.breakeven_u, low <= -g.breakeven_u
            if up or down:
                p["race"] = ("up" if op >= g.breakeven_u or not down else
                             "down" if op <= -g.breakeven_u or not up else "both")
                p["race_minutes"] = elapsed//MINUTE
        if "pnl_u" not in p:
            if ((p["stop"] < 0 and high >= g.breakeven_u and low <= 0)
                    or (p["stop"] < g.lock_u and high >= g.lock_trigger_u and low <= g.lock_u)
                    or (not p.get("half") and high >= g.reduce_u and low <= p["stop"])):
                p["ambiguous"] = True
            # Use open, low, high, close in that order when only minute bars are available.
            for i, value in enumerate((op, low, high, close)):
                if value <= p["stop"]:
                    p["exit_u"] = value if i == 0 else p["stop"]
                    break
                p["peak"] = max(p["peak"], value)
                if value >= g.breakeven_u:
                    p["stop"] = max(p["stop"], 0.)
                if value >= g.lock_trigger_u:
                    p["stop"] = max(p["stop"], g.lock_u)
                if value >= g.reduce_u:
                    p["half"] = True
            if p["peak"] >= g.lock_trigger_u and "exit_u" not in p:
                p["stop"] = max(p["stop"], .6*p["peak"])
            p["stop_price"] = p["opened"]*(1+p["stop"]/(g.margin_u*g.leverage))
    if elapsed >= HOLD:
        p.setdefault("exit_u", p["last_u"])
    if "exit_u" in p:
        p["pnl_u"] = (p["exit_u"]+g.reduce_u)/2 if p.get("half") else p["exit_u"]
        p.setdefault("exit_at", p["checked"])
        if elapsed >= 30*MINUTE:
            p["result"] = "closed"


def settle(info, feed, now, clock, deadline):
    for p in info["samples"]:
        if "result" in p or p["checked"] >= now:
            continue
        if feed.retry_after or clock() >= deadline:
            return
        end = min(now, p["at"]+MINUTE+HOLD)
        n = (end-p["checked"])//MINUTE
        try:
            bars = bounded_call(min(2, (deadline-clock())/1000), feed.bars, p["symbol"], MINUTE, end, n)
            if len(bars) != n:
                raise ValueError("Short reference history")
            for bar in bars:
                track(p, bar)
                if "result" in p:
                    break
            p.pop("failures", None)
        except DATA_ERRORS:
            log(info, now, p["symbol"], "sample_error")
            p["failures"] = p.get("failures", 0)+1
            if p["failures"] >= 3:
                p["result"] = "unresolved"


def tick(state, feed, now, clock, mode, history, shared, guide, idle):
    if mode == "off" and "surge" not in state:
        return
    info = state.setdefault("surge", dict(active={}, samples=[], pool={}))
    info["mode"] = mode
    if mode == "off":
        info["active"].clear()
        info["pool"].clear()
        info.pop("quarter", None)
        return
    # Primary paper entries always take priority over optional public requests.
    busy = not idle or state["pending"] or any(e["kind"] == "entry" for e in state["outbox"])
    deadline = 0 if busy else min(now+50_000, clock()+6000)
    try:
        if history or (not now % FIVE and due(state, now)):
            scan(state, feed, now, clock, history, shared, guide, deadline)
    except DATA_ERRORS as exc:
        log(info, now, None, "scan_error")
        info["error"] = dict(at=now, message=str(exc))
    if not state["outbox"]:
        settle(info, feed, now, clock, deadline)


def status(state):
    info = state.get("surge", {})
    samples = info.get("samples", [])
    measured = [p for p in samples if p.get("result") == "closed" or p["checked"] >= p["at"]+31*MINUTE]
    return dict(mode=info.get("mode", "off"), slots=info.get("slots", []),
                day_bjt=stamp(info["day"]) if "day" in info else None,
                uncertain=info.get("uncertain", False), active=list(info.get("active", {})),
                early=info.get("early", 0), confirmed=info.get("confirmed", 0),
                stale=info.get("stale", 0), suppressed=info.get("suppressed", 0),
                error=info.get("error"), recent=info.get("recent", [])[-8:],
                failures={k: info.get(k, 0) for k in ("scan_error", "sample_error", "missed_early",
                          "missed_break", "oi_missing", "oi_low", "invalidated", "expired", "unknown_rank")},
                samples=len(samples), measured_30m=len(measured),
                first_30m=sum(p["race"] == "up" for p in measured),
                closed=sum(p.get("result") == "closed" for p in samples),
                ambiguous=sum(bool(p.get("ambiguous")) for p in samples),
                pnl_u=sum(p["pnl_u"] for p in samples if p.get("result") == "closed"),
                latest=samples[-5:])
