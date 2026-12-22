"""Beijing prior-day spike/pullback observations. No ranking or paper orders."""
from http.client import IncompleteRead
from math import isfinite
from statistics import median

from beijing import midnight, stamp
from fetch_market import FIVE, Q
from first_move import DAY, LIQUID, MINUTE, historical_identity
from risk_guide import RiskGuide

BARS = DAY//FIVE
BATCH = 32


def hour_window(bars):
    return [b[1:4] if b[7] > 0 else None for b in bars[-12:]]


def hour_range(row):
    """High-low as a percentage of the first open, using twelve completed bars."""
    window = row.get("hour", [])
    if len(window) != 12 or not all(window) or window[0][0] <= 0:
        return None
    return 100*(max(b[1] for b in window)-min(b[2] for b in window))/window[0][0]


def range_note(item):
    value = item.get("hour_range_pct")
    return "近1小时振幅未知" if value is None else f"近1小时振幅 {value:.2f}%"


def profile(bars, day):
    """Yesterday's first traded open, first peak and strictly later traded trough."""
    if len(bars) != BARS or bars[0][0] != day-DAY or bars[-1][0]+FIVE != day:
        raise ValueError("Incomplete prior Beijing day")
    traded = [b for b in bars if b[7] > 0]
    if not traded:
        return None
    peak = max(traded, key=lambda b: b[2])
    high = peak[2]
    low = min((b[3] for b in traded if b[0] > peak[0]), default=high)
    rise, draw = high/traded[0][1]-1, 1-low/high
    if min(rise, draw) >= .05-1e-12:
        return dict(high=high, rise=rise, draw=draw, volume=sum(b[7] for b in traded))
    return None


def advance(base, bars, end):
    """Walk a contiguous prefix. Once a wick or a first setup occurs, never re-arm."""
    if base["at"]+len(bars)*FIVE != end:
        raise ValueError("Missing restart candles")
    row = dict(base, quotes=base["quotes"].copy())
    row["hour"] = (base.get("hour", [])+hour_window(bars))[-12:]
    high = row["high"]
    for b in bars:
        at = row["at"]+FIVE
        if b[0] != row["at"] or b[6]+1 != at:
            raise ValueError("Misaligned restart candle")
        close, volume = b[4], b[7]
        if volume > 0:
            if b[2] > high:
                row.setdefault("wick", at)
            if close > high:
                row.setdefault("hit", at)
            elif close < high and "hit" in row:
                row.setdefault("back", at)
            if ("wick" not in row and "first" not in row and .98*high <= close < high
                    and close > max(b[1], row["previous_high"]) and b[10] >= .55*volume):
                typical = median(row["quotes"])
                if volume >= 1.5*typical:
                    row["first"] = dict(at=at, price=close, buy=b[10]/volume,
                                        quote=volume, median=typical)
            row["close"] = close
        row.update(at=at, previous_high=b[2])
        row["quotes"].pop(0)
        row["quotes"].append(volume)
    return row


def snapshot(shape, bars, day, quarter):
    """Input has today's closed candles, twelve warm-up bars and a full rolling day."""
    n = (quarter-day)//FIVE
    if not 0 <= n <= BARS or len(bars) < max(BARS, n+12) or bars[-1][0]+FIVE != quarter:
        raise ValueError("Incomplete restart window")
    i = len(bars)-n
    base = dict(shape, at=day, previous_high=bars[i-1][2], quotes=[b[7] for b in bars[i-12:i]],
                hour=hour_window(bars[i-12:i]),
                liquid=sum(b[7] for b in bars[-BARS:]))
    return advance(base, bars[i:], quarter)


def tier(rise):
    # Context for manual review, independent of the A/B entry grade.
    return "S" if rise >= .30-1e-12 else "A" if rise >= .15-1e-12 else "普通"


def render(row):
    ratio = (f"成交额为前12根中位数的 {row['quote']/row['median']:.2f} 倍"
             if row["median"] else "前12根成交额中位数为零")
    return (f"二次启动观察｜{row['symbol']}｜尚未突破昨高 · 昨冲高{tier(row['rise'])}档 · 仅供人工观察\n"
            f"昨日冲高 {row['rise']:+.1%} 后回撤 {row['draw']:.1%} · 昨高 {row['high']:.9g}\n"
            f"5分钟收盘 {row['price']:.9g} · 距昨高 {1-row['price']/row['high']:.2%}"
            f" · 主动买入 {row['buy']:.1%} · {ratio}\n{range_note(row)}")


def confirm_break(state, symbol, row, now):
    """Consume the first traded close above yesterday's high, even if we missed it."""
    info = state["restart"]
    waiting = info.get("pending_break", {})
    if symbol not in waiting or "hit" not in row:
        return
    early = waiting.pop(symbol)
    if (row["hit"] != now or not early["at"] < now <= early["day"]+DAY
            or row["high"] != early["high"]):
        info["break_missed"] = info.get("break_missed", 0)+1
        return
    notify = early["mode"] == state["restart_mode"] == "notify"
    item = dict(symbol=symbol, day=early["day"], high=early["high"], at=now, price=row["close"],
                elapsed_min=(now-early["at"])//MINUTE, excess_pct=100*(row["close"]/early["high"]-1),
                hour_range_pct=hour_range(row),
                early_at=early["at"], early_price=early["price"],
                rise=early.get("rise", row.get("rise")), mode="notify" if notify else "log")
    if item["rise"] is not None:
        item["tier"] = tier(item["rise"])
    info["breaks"] = info.get("breaks", 0)+1
    recent = info.setdefault("recent_breaks", [])
    recent.append(item)
    del recent[:-30]
    if state.get("restart_recheck"):
        info.setdefault("pending_recheck", {})[symbol] = item.copy()
    if notify:
        text = (f"二次启动突破确认｜{symbol}｜仅供人工观察\n"
                f"{stamp(now)} 北京时间 · 5分钟首次收上昨高 {item['high']:.9g}"
                f" · 收盘 {item['price']:.9g}（较昨高 {item['excess_pct']:+.2f}%）\n"
                f"观察至突破 {item['elapsed_min']} 分钟 · {range_note(item)}\n"
                f"前次观察 {stamp(early['at'])} · 观察价 {early['price']:.9g}"
                f" · 至今 {item['price']/early['price']-1:+.2%}")
        event = dict(kind="restart_break", at=now, symbol=symbol, text=text, observation=item.copy())
        if "tier" in item:
            event["text"] += f"\n昨冲高{item['tier']}档 · 昨日涨幅峰值 {item['rise']:+.1%}"
        if state.get("risk_guide"):
            RiskGuide(**state["risk_guide"]).annotate_break(event, item["price"])
        state["outbox"].append(event)


def observe(state, symbol, row, now):
    info = state["restart"]
    confirm_break(state, symbol, row, now)
    if (row["volume"] < LIQUID or row["liquid"] < LIQUID or "wick" in row
            or symbol in info["seen"]):
        return
    if "first" not in row:
        info["watch"].append(symbol)
        return
    # Do not revive an earlier setup after outages, illiquidity or a late bootstrap.
    if row["first"]["at"] != now:
        return
    item = dict(row["first"], symbol=symbol, day=info["day"], high=row["high"], rise=row["rise"],
                hour_range_pct=hour_range(row),
                draw=row["draw"], volume=row["volume"], liquid=row["liquid"], mode=state["restart_mode"])
    info["seen"].append(symbol)
    info.setdefault("pending_break", {})[symbol] = item
    info["selected"] = info.get("selected", 0)+1
    info["recent"].append(item)
    del info["recent"][:-30]
    if item["mode"] == "notify":
        state["outbox"].append(dict(kind="restart", at=now, symbol=symbol, text=render(item),
                                    observation=item.copy()))


def refresh(state, history, quarter, now):
    """Reuse the full panel. The candle ending at 00:00 belongs to the previous Beijing day."""
    info = state.setdefault("restart", dict(recent=[]))
    # Only the next successful panel can fill a missed check. Never emit it late.
    for symbol, item in info.pop("deferred_rechecks", {}).items():
        if symbol in history and 0 <= quarter-item["at"]-FIVE <= Q:
            for b in history[symbol][1][-4:]:
                if b[0] == item["at"]:
                    record_recheck(state, item, b, recovered_at=now)
                    break
    day = midnight(quarter)
    if info.get("day") != day:
        if now == quarter == day and info.get("day") == day-DAY:
            for symbol in sorted(info["pool"].keys() & history.keys()):
                if historical_identity(symbol, quarter)["allowed"]:
                    row = snapshot(info["pool"][symbol], history[symbol][1], day-DAY, quarter)
                    observe(state, symbol, row, now)
        info.update(day=day, pool={}, seen=[], checked=[], pending_break={}, batch=BATCH)
    info.update(quarter=quarter, watch=[], context={}, todo=[], retries={}, batch=BATCH)
    elapsed = (quarter-day)//FIVE
    for symbol, (listed, bars) in history.items():
        if (listed > day-DAY or not historical_identity(symbol, day-DAY)["allowed"]
                or not historical_identity(symbol, quarter)["allowed"]):
            continue
        if symbol not in info["checked"]:
            stop = len(bars)-elapsed
            if stop < BARS:
                info["todo"].append(symbol)
                continue
            shape = profile(bars[stop-BARS:stop], day)
            if shape:
                info["pool"][symbol] = shape
            info["checked"].append(symbol)
        if symbol in info["pool"]:
            row = snapshot(info["pool"][symbol], bars, day, quarter)
            info["context"][symbol] = row
            observe(state, symbol, row, now)
    info["todo"].sort()


def tracking(info):
    return set(info.get("pending_break", {})) & info["context"].keys()


def due(state, now):
    info = state.get("restart", {})
    q = now//Q*Q
    if any(r["at"]+FIVE == now for r in info.get("pending_recheck", {}).values()):
        return True
    if info.get("quarter") != q or info.get("day") != midnight(now) or now == q:
        return False
    if now % FIVE:
        return bool(info["todo"])
    return bool(info["watch"] or tracking(info))


def bootstrap(info, feed, deadline):
    """After 08:00 Beijing, a cold 32h panel cannot cover yesterday. Bound idle work."""
    symbols = info["todo"][:info["batch"]]
    day = info["day"]
    try:
        data = feed.lite_bars(symbols, day, BARS, deadline)
        shapes = {s: profile(data[s], day) for s in symbols}
        info["pool"].update({s: v for s, v in shapes.items() if v})
        info["checked"].extend(symbols)
        del info["todo"][:len(symbols)]
        info["batch"] = min(BATCH, 2*info["batch"])
    except (OSError, ValueError, KeyError, TypeError, IndexError, IncompleteRead):
        # Rotate and split a failed batch so one short history cannot starve the pool.
        todo = info["todo"][len(symbols):]
        for s in symbols:
            info["retries"][s] = info["retries"].get(s, 0)+1
            if info["retries"][s] < 3:
                todo.append(s)
        info["todo"] = todo
        info["batch"] = max(1, len(symbols)//2)
        raise


def scan(state, feed, now, clock, shared, idle):
    info = state["restart"]
    deadline = now+15_000
    if now % FIVE:
        if idle and clock() < deadline:
            bootstrap(info, feed, deadline)
        return
    count = (now-info["quarter"])//FIVE
    data = dict(shared or {})
    # The lite radar excludes busy symbols. A/B may already have their latest close.
    for source in state["queue"]:
        if source.get("checked") == now and source.get("five"):
            data.setdefault(source["symbol"], source["five"][-count:])
    if not info["watch"] and not tracking(info):
        return data

    def consume(batch):
        if clock() >= deadline:
            raise TimeoutError("Late restart scan")
        # At +10 use both bars against the same quarter, even if +5 was missed.
        for symbol in sorted(set(info["watch"]) | tracking(info)):
            if symbol not in batch:
                continue
            row = advance(info["context"][symbol], batch[symbol], now)
            if symbol in info["pending_break"]:
                confirm_break(state, symbol, row, now)
            elif "first" in row or "wick" in row:
                info["watch"].remove(symbol)
                observe(state, symbol, row, now)

    consume(data)
    missing = sorted((set(info["watch"]) | tracking(info))-data.keys())
    if missing and idle and not state["outbox"]:
        extra = feed.lite_bars(missing, now, count, deadline)
        consume(extra)
        data.update(extra)
        missing = set(missing)-extra.keys()
    if missing:
        info["incomplete"] = info.get("incomplete", 0)+1
    return data


def miss_recheck(info, item, reason):
    info["recheck_missed"] = info.get("recheck_missed", 0)+1
    info.setdefault("deferred_rechecks", {})[item["symbol"]] = item
    at = item["at"]+FIVE
    info["last_recheck_miss"] = dict(symbol=item["symbol"], at=at, time_bjt=stamp(at), reason=reason)


def prune_rechecks(state, now):
    info = state.get("restart", {})
    waiting = info.get("pending_recheck", {})
    if not state.get("restart_recheck"):
        info.pop("deferred_rechecks", None)
        if waiting:
            info["recheck_suppressed"] = info.get("recheck_suppressed", 0)+len(waiting)
            waiting.clear()
        return
    for symbol, item in list(waiting.items()):
        if item["at"]+FIVE < now:
            miss_recheck(info, waiting.pop(symbol), "missed_minute")


def recheck(state, feed, now, clock, history, shared, idle):
    """One close exactly five minutes later, against the original Beijing-day level."""
    info = state.get("restart", {})
    waiting = info.get("pending_recheck", {})
    due_now = {s: item for s, item in waiting.items() if item["at"]+FIVE == now}
    if not due_now:
        return
    data = dict(shared or {})
    if now % Q == 0 and history:
        for s in due_now.keys() & history.keys():
            data[s] = history[s][1]
    missing = sorted(due_now.keys()-data.keys())
    deadline = now+15_000
    reason = "unavailable"
    if state["outbox"] or state["pending"]:
        reason = "busy"
    elif feed.retry_after:
        reason = "rate_limit"
    elif clock() >= deadline:
        reason = "late"
    elif missing and now % Q and idle:
        try:
            extra = feed.lite_bars(missing, now, 1, deadline)
            if clock() < deadline:
                data.update(extra)
            else:
                reason = "late"
        except (OSError, ValueError, KeyError, TypeError, IndexError, IncompleteRead) as exc:
            reason = type(exc).__name__
    for symbol, item in due_now.items():
        del waiting[symbol]
        bars = data.get(symbol)
        if not bars:
            miss_recheck(info, item, reason)
            continue
        if not record_recheck(state, item, bars[-1]):
            miss_recheck(info, item, "invalid_bar")


def record_recheck(state, item, bar, *, recovered_at=None):
    now, symbol = item["at"]+FIVE, item["symbol"]
    if (len(bar) < 8 or bar[0] != item["at"] or bar[6]+1 != now or not isfinite(bar[7]) or bar[7] <= 0
            or not isfinite(bar[4]) or bar[4] <= 0):
        return False
    info = state["restart"]
    close, high = bar[4], item["high"]
    notify = recovered_at is None and item["mode"] == state["restart_mode"] == "notify"
    result = dict(symbol=symbol, at=now, break_at=item["at"], break_price=item["price"],
                  high=high, price=close, above=close > high, excess_pct=100*(close/high-1),
                  change_pct=100*(close/item["price"]-1), mode="notify" if notify else "log")
    if recovered_at is not None:
        result["recovered_at"] = recovered_at
        info["recheck_recovered"] = info.get("recheck_recovered", 0)+1
    recent = info.setdefault("recent_rechecks", [])
    recent.append(result)
    del recent[:-30]
    info["rechecks"] = info.get("rechecks", 0)+1
    if notify:
        label = "仍收在昨高上方" if result["above"] else "未站稳昨高"
        text = (f"突破后5分钟复核｜{symbol}｜{label} · 仅供人工观察\n"
                f"{stamp(now)} 北京时间 · 收盘 {close:.9g} · 突破时昨高 {high:.9g}"
                f"（{result['excess_pct']:+.2f}%）\n"
                f"较 {stamp(item['at'])} 突破收盘价 {item['price']:.9g} 变化 {result['change_pct']:+.2f}%")
        state["outbox"].append(dict(kind="restart_recheck", at=now, symbol=symbol,
                                    text=text, observation=result.copy()))
    return True


def freeze(state, now):
    """Capture trend only at confirmation, independent of next minute's opening."""
    info = state.get("restart", {})
    if info.get("quarter") != now//Q*Q or info.get("day") != midnight(now):
        return
    info["confirmed"] = {}
    if not state["pending"]:
        return
    sources = {(s["symbol"], s["signal_ts"]): s for s in state["queue"]}
    for order in state["pending"]:
        symbol = order["symbol"]
        base = info["context"].get(symbol)
        if not base:
            continue
        source = sources[symbol, order["signal_ts"]]
        bars = [b for b in source["five"] if b[0] >= base["at"]]
        row = advance(base, bars, now//FIVE*FIVE)
        keys = ("high", "rise", "draw", "wick", "hit", "back", "close", "at")
        info["confirmed"][symbol] = dict({k: row[k] for k in keys if k in row}, decision_ts=now,
                                         hour_range_pct=hour_range(row))


def annotate(item, row, state):
    ctx = state.get("restart", {}).get("confirmed", {}).get(row["symbol"])
    if not ctx or ctx["decision_ts"] != row["decision_ts"]:
        return
    item["restart_context"] = ctx
    if state["restart_mode"] != "notify":
        return
    high = ctx["high"]
    if "hit" in ctx:
        if ctx["close"] > high:
            trend = "收上后回落又收复" if "back" in ctx else "已收上昨高"
        else:
            trend = "收上后跌回昨高下方" if ctx["close"] < high else "收回昨高处"
    else:
        trend = "盘中上破，未收上" if "wick" in ctx else "今日尚未上破"
    buy = row["context"]["buy"]
    detail = f" · 确认前5分钟主动买入 {buy:.1%}" if buy is not None else ""
    caution = ""
    if row["side"] == "空":
        if row["opened"] >= high:
            caution = " · 首价仍在昨高或上方，留意延续"
        elif "hit" in ctx:
            caution = " · 留意再次收复昨高"
    item["text"] += (f"\n昨冲高 {ctx['rise']:+.1%} 后回撤 {ctx['draw']:.1%} · 昨高 {high:.9g}"
                     f" · {range_note(ctx)}\n5分钟线{trend} · 首价较昨高 {row['opened']/high-1:+.2%}{detail}{caution}")


def status(state, stamp):
    info = state.get("restart", {})
    counters = ("selected", "expired", "incomplete", "failures", "suppressed",
                "breaks", "break_missed", "break_expired", "break_suppressed",
                "rechecks", "recheck_missed", "recheck_recovered", "recheck_expired", "recheck_suppressed")
    return dict(mode=state.get("restart_mode", "off"),
                day_bjt=stamp(info["day"]) if "day" in info else None,
                quarter=info.get("quarter"), profiles=len(info.get("pool", {})),
                pending_history=len(info.get("todo", [])),
                deferred_history=sorted(s for s, n in info.get("retries", {}).items() if n >= 3),
                watching=sorted(info.get("watch", [])),
                tracking=sorted(info.get("pending_break", {})),
                recent_breaks=info.get("recent_breaks", [])[-5:],
                break_output=sum(e["kind"] == "restart_break" for e in state.get("events", [])),
                recheck_enabled=state.get("restart_recheck", False),
                pending_recheck=sorted(info.get("pending_recheck", {})),
                deferred_rechecks=sorted(info.get("deferred_rechecks", {})),
                recent_rechecks=info.get("recent_rechecks", [])[-5:],
                last_recheck_miss=info.get("last_recheck_miss"),
                recheck_output=sum(e["kind"] == "restart_recheck" for e in state.get("events", [])),
                today=len(info.get("seen", [])), recent=info.get("recent", [])[-5:],
                output=sum(e["kind"] == "restart" for e in state.get("events", [])),
                error=info.get("error"), **{k: info.get(k, 0) for k in counters})
