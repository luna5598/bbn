"""Closed five-minute observations between the regular Alpha panels."""
from statistics import median

from beijing import day_number, day_start
from fetch_market import FIVE, Q

COOLDOWN = 2*Q
DAILY_LIMIT = 20
MINUTE = 60_000


def baseline(quarters, five):
    """Freeze the six-hour range and both exact 24h comparison closes at the quarter."""
    bars = quarters[-24:]
    return dict(at=bars[-1][0]+Q, previous=bars[-1][4], high=max(b[2] for b in bars),
                low=min(b[3] for b in bars), volume=median(b[7] for b in bars),
                day=[five[-288][4], five[-287][4]])


def measure(symbol, base, bars, now):
    """Use the actually traded amount so far, with no extrapolation to quarter end."""
    start = base["at"]
    if (len(bars) not in (1, 2) or now != start+len(bars)*FIVE or start % Q
            or any(b[0] != start+i*FIVE or b[6]+1 != b[0]+FIVE for i, b in enumerate(bars))):
        raise ValueError("Wrong lite radar window")
    close = bars[-1][4]
    move = 100*(close/base["previous"]-1)
    up = move > 0
    level = base["high"] if up else base["low"]
    if (abs(move) < 2 or (close <= level if up else close >= level)
            or base["volume"] <= 0 or bars[-1][7] <= 0):
        return None
    quote = sum(b[7] for b in bars)
    ratio = quote/base["volume"]
    if ratio < 3:
        return None
    buy = sum(b[10] for b in bars)/quote
    return dict(symbol=symbol, at=now, quarter=start, side="多" if up else "空",
                price=close, level=level, move=move, ratio=ratio, share=buy if up else 1-buy,
                daily=100*(close/base["day"][len(bars)-1]-1))


def select(rows, last, *, flow=False, daily=True):
    """At most one new observation per round. Never suppress subsequent A or B events."""
    eligible = [r for r in rows if r["at"]-last.get(r["symbol"], -COOLDOWN) >= COOLDOWN
                and (not flow or r["share"] >= .60)
                and (not daily or (r["daily"] if r["side"] == "多" else -r["daily"]) >= 10)]
    return min(eligible, key=lambda r: (-r["ratio"], -abs(r["move"]), r["symbol"]), default=None)


def render(row, stamp):
    action, boundary, flow = ("上破", "前高", "买入") if row["side"] == "多" else ("下破", "前低", "卖出")
    minutes = (row["at"]-row["quarter"])//MINUTE
    return (f"轻量雷达｜{row['symbol']}｜放量{action} · 仅观察，方向未确认\n"
            f"前{minutes}分钟 {row['move']:+.2f}% · 收盘 {row['price']:.9g} · 6小时{boundary} {row['level']:.9g}\n"
            f"累计成交额为常规15分钟的 {row['ratio']:.2f} 倍 · 主动{flow} {row['share']:.1%}"
            f" · 24小时 {row['daily']:+.2f}%\n下一次完整扫描 {stamp(row['quarter']+Q)} 北京时间")


def due(state, now):
    q = now//Q*Q
    panel = state["panels"].get(str(q), {})
    if not panel.get("lite_base"):
        return False
    lite = state.get("lite", {})
    return (any(r["quarter"] == q and r["at"] < now and "fade_at" not in r
                for r in lite.get("recent", [])) or
            (now % FIVE == 0 and now != q and
             (lite.get("day") != day_number(now) or lite["count"] < DAILY_LIMIT)))


def track(row, bar, now):
    """Mark the first closed-minute pullback with weakening directional flow."""
    if bar[0]+MINUTE != now or bar[7] <= 0:
        return
    up = row["side"] == "多"
    share = bar[10]/bar[7] if up else 1-bar[10]/bar[7]
    retracing = bar[4] < min(bar[1], row["price"]) if up else bar[4] > max(bar[1], row["price"])
    if retracing and share < min(.5, row["share"]):
        row.update(fade_at=now, fade_share=share, fade_price=bar[4])


def rollover(lite, now):
    if lite.get("day") != day_number(now):
        lite.update(day=day_number(now), count=0)


def scan(state, feed, now, mode, clock, stamp):
    """Best-effort work after the paper tick. On incomplete coverage skip the ranking."""
    lite = state["lite"]
    q = now//Q*Q
    rollover(lite, now)
    if now % FIVE or now == q or lite["count"] >= DAILY_LIMIT:
        return
    deadline = now+15_000
    if clock() >= deadline:
        raise TimeoutError("Late lite scan")
    panels = state["panels"]
    base = panels[str(q)]["lite_base"]
    busy = {r["symbol"] for t in (q-Q, q) for r in panels.get(str(t), {}).get("sources", [])}
    symbols = sorted(set(base)-busy)
    lite.update(scan_at=now, symbols=len(symbols))
    if not symbols:
        return
    count = (now-q)//FIVE
    data = feed.lite_bars(symbols, now, count, deadline)
    if set(data) != set(symbols) or clock() >= deadline:
        raise ValueError("Incomplete or late lite data")
    rows = [measure(s, base[s], data[s], now) for s in symbols]
    pick = select([r for r in rows if r], lite["last"])
    lite["completed"] = lite.get("completed", 0)+1
    if not pick:
        return data
    lite["last"][pick["symbol"]] = now
    lite["count"] += 1
    lite["selected"] = lite.get("selected", 0)+1
    pick["mode"] = mode
    lite["recent"].append(pick)
    del lite["recent"][:-30]
    if mode == "notify":
        state["outbox"].append(dict(kind="lite", at=now, symbol=pick["symbol"],
                                    text=render(pick, stamp), observation=pick.copy()))
    return data


def resolve(lite, panel):
    """Count only observed full panels. A missing panel is not a failed prediction."""
    sources = {(s["symbol"], s["side"]) for s in panel["sources"]}
    for r in lite["recent"]:
        if r["quarter"]+Q == panel["at"] and "next_impulse" not in r:
            r["next_impulse"] = (r["symbol"], r["side"]) in sources
            lite["checked"] = lite.get("checked", 0)+1
            if r["next_impulse"]:
                lite["matched"] = lite.get("matched", 0)+1


def annotate(item, row, state, stamp):
    """Use the exact next impulse only. The early direction need not match the entry."""
    side = "空" if row["route"] == "fade_reclaim" else "多"
    lite = state.get("lite", {})
    for r in reversed(lite.get("recent", [])):
        if (r["symbol"], r["quarter"]+Q, r["side"]) == (row["symbol"], row["signal_ts"], side):
            if not r.get("followed_by"):
                lite["to_ab"] = lite.get("to_ab", 0)+1
            r.setdefault("followed_by", []).append(item["kind"])
            if r["mode"] != "notify" or state["lite_mode"] != "notify":
                return
            item["lite_at"] = r["at"]
            item["text"] += f"\n轻量雷达 {stamp(r['at'])} 北京时间 · 提前 {(row['signal_ts']-r['at'])//MINUTE} 分钟发现异动"
            if "fade_at" in r:
                flow = "买入" if side == "多" else "卖出"
                item["text"] += f" · {stamp(r['fade_at'])} 单分钟主动{flow}降至 {r['fade_share']:.1%}"
            return


def status(state, stamp):
    info = state.get("lite", {})
    counters = ("completed", "failures", "track_failures", "selected", "checked", "matched", "to_ab", "expired", "suppressed")
    return dict(mode=state.get("lite_mode", "off"), daily_limit=DAILY_LIMIT, last_scan=info.get("scan_at"),
                symbols=info.get("symbols"), error=info.get("error"), track_error=info.get("track_error"),
                last_day_bjt=stamp(day_start(info["day"])) if "day" in info else None,
                last_day_count=info.get("count", 0), recent=info.get("recent", [])[-5:],
                output=sum(e["kind"] == "lite" for e in state.get("events", [])),
                **{k: info.get(k, 0) for k in counters})
