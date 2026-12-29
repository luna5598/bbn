"""Manual 2x trend observations and one follow-up after a simulated breakeven exit."""
from dataclasses import asdict

from beijing import midnight, stamp
from buy_flow_watch import next_sample, summary
from daily_moves import log, reached
from first_move import FIVE, HOLD, MINUTE, Q
from paper_feed import DATA_ERRORS, bounded_call
from risk_guide import RiskGuide
from surge_watch import HOUR, settle

LIMIT = 4
POOL_LIMIT = 20
KINDS = ("trend", "trend_reentry")


def breakout(symbol, bar, previous, quote24):
    """Use closed 5m bars only. The previous hour excludes the trigger bar."""
    volume, buy = bar[7], bar[10]
    if (len(previous) != 12 or volume < 100_000 or bar[4] <= bar[1]
            or (quote24 is not None and quote24 < 500_000)
            or bar[4] <= max(p[0] for p in previous)):
        return None
    hourly = sum(p[1] for p in previous)
    if hourly <= 0 or not reached(volume*12, hourly, 2):
        return None
    # Each tuple is (traded high, quote, open, close, taker buy quote).
    window = previous[-2:]+[(bar[2], volume, bar[1], bar[4], buy)]
    if any(p[1] <= 0 for p in window) or not reached(bar[4], window[0][2], 1.04):
        return None
    green = sum(p[3] > p[2] for p in window)
    buying = sum(reached(p[4], p[1], .5) for p in window)
    total, taker = sum(p[1] for p in window), sum(p[4] for p in window)
    if green < 2 or buying < 2 or not reached(taker, total, .55):
        return None
    return dict(symbol=symbol, at=bar[0]+FIVE, close=bar[4], volume=volume,
                ratio=volume*12/hourly, rise15=bar[4]/window[0][2]-1,
                green=green, buying=buying, buy15=taker/total)


def begin(state, now, mode):
    info = state.setdefault("trend", dict(samples=[], pool={}, seen=[]))
    if mode == "off" and info.get("mode") != "off":
        for p in focused(state):
            if p.get("follow") in ("pending", "open", "watch"):
                p["follow"] = "disabled"
    info["mode"] = mode
    if info.get("day") != midnight(now):
        # On a midday upgrade count already selected control signals against today's cap.
        info.update(day=midnight(now), supplement=None)
    if mode == "off":
        info.update(pool={}, quarter=None)
    if not info["supplement"]:
        info["slots"] = list(state["burst"]["slots"])


def merged(info):
    # A supplement already sent today still counts if the switch is removed midday.
    return info["mode"] != "off" or info["supplement"] is not None


def admit(info, sample, *, supplement):
    slots, symbol = info["slots"], sample["symbol"]
    if len(slots) >= LIMIT or symbol in slots:
        return False
    if supplement:
        if info["supplement"] or sample["at"]-info["day"] < 15*HOUR:
            return False
        info["supplement"] = symbol
    slots.append(symbol)
    sample["focus_slot"] = len(slots)
    if info["mode"] != "off":
        sample["follow"] = "pending"
    return True


def record(state, row, settings, text):
    info = state["trend"]
    info["samples"].append(dict(row, checked=row["at"]+MINUTE, settings=settings,
                                stop=-settings["risk_u"], peak=0., race="neither"))
    del info["samples"][:-1200]
    log(info, row["at"], row["symbol"], "signal_"+row["tier"])
    if info["mode"] == "notify":
        state["outbox"].append(dict(kind="trend_reentry" if row["tier"] == "reentry" else "trend",
                                    symbol=row["symbol"], at=row["at"], observation=row, text=text))


def observe(state, hits, now, guide):
    info = state["trend"]
    for row in hits:
        if admit(info, row, supplement=True):
            title = f"持续拉升 · 重点补充 {row['focus_slot']}/{LIMIT}"
            row["tier"] = "supplement"
        else:
            title = "持续拉升 · 全天观察"
            row["tier"] = "trend"
        text = (f"Alpha {title}｜{row['symbol']} 多 · 仅人工观察\n"
                f"{stamp(now)} 北京时间 · 收盘 {row['close']:.9g} · 观察序号 {row['rank']}\n"
                f"5 分钟成交额 {row['volume']:,.0f} U · 放量 {row['ratio']:.2f} 倍 · 突破前 1 小时高点\n"
                f"15 分钟 {row['rise15']:+.2%} · 阳线 {row['green']}/3 · 主动买入 {row['buy15']:.1%}"
                f" · 买盘过半 {row['buying']}/3")
        record(state, row, asdict(guide or RiskGuide()), text)


def focused(state):
    return [p for key in ("burst", "trend") for p in state[key]["samples"] if "focus_slot" in p]


def due(state, now):
    info = state.get("trend", {})
    if not info:
        return False
    if next_sample(info, now) is not None:
        return True
    if now % FIVE:
        return False
    if info.get("quarter") == now//Q*Q and info["pool"] and len(info["seen"]) < POOL_LIMIT:
        return True
    return any(p.get("follow") in ("pending", "open", "watch") for p in focused(state))


def confirm(bars, cost):
    last = bars[-1]
    volume = sum(b[7] for b in bars[-5:])
    buy = sum(b[10] for b in bars[-5:])
    if (last[7] > 0 and last[4] > max(cost, last[1], *(b[2] for b in bars[:-1]))
            and reached(buy, volume, .55)):
        return buy/volume


def recheck(state, p, now, feed, clock, deadline):
    """Replay missed boundaries in order. A missed first confirmation cannot be chased."""
    info = state["trend"]
    symbol, exit_at = p["symbol"], p["exit_at"]
    end = exit_at+HOUR
    if now > end:
        p["follow"] = "expired"
        log(info, now, symbol, "expired")
        return
    first = (p.get("through", exit_at)//FIVE+1)*FIVE
    if first > now or feed.retry_after or clock() >= deadline:
        return
    n = (now-first)//MINUTE+6
    bars = bounded_call(min(2, (deadline-clock())/1000), feed.bars, symbol, MINUTE, now, n)
    if len(bars) != n or any(b[0] != now-(n-i)*MINUTE or b[6]+1 != b[0]+MINUTE
                             for i, b in enumerate(bars)):
        raise ValueError("Incomplete reentry history")
    for i in range(0, n-5, 5):
        at = first+i*MINUTE
        flow = confirm(bars[i:i+6], p["opened"])
        p["through"] = at
        if flow is None:
            continue
        if at != now or clock() >= now+50_000:
            p["follow"] = "missed"
            log(info, at, symbol, "missed_reentry")
            return
        p["follow"] = "confirmed"
        row = dict(symbol=symbol, at=now, close=bars[-1][4], tier="reentry", buy5=flow,
                   parent_at=p["at"], cost=p["opened"], breakeven_exit=exit_at,
                   ambiguous=p.get("ambiguous", False))
        note = " · 分钟内路径不确定" if row["ambiguous"] else ""
        text = (f"Alpha 保本后二次确认｜{symbol} 多 · 仅人工观察，不占重点名额\n"
                f"{stamp(now)} 北京时间 · 收盘 {row['close']:.9g} · 5 分钟主动买入 {flow:.1%}\n"
                f"首次信号 {stamp(p['at'])} · 模拟成本 {p['opened']:.9g} · "
                f"模拟保本退出 {stamp(exit_at)}{note}\n末分钟收阳，收复成本并突破此前 5 分钟高点")
        record(state, row, p["settings"].copy(), text)
        return


def follow(state, feed, now, clock, deadline, busy):
    info = state["trend"]
    if busy or feed.retry_after:
        return
    if state["outbox"]:
        deadline = min(deadline, clock()+1500)
    if now % FIVE == 0:
        # Only one simulated first position at a time. A recheck never reserves one.
        rows = sorted((p for p in focused(state) if p.get("follow") in ("pending", "open", "watch")),
                      key=lambda p: (p["at"], p["symbol"]))
        for p in rows:
            if p["at"] >= now:
                continue
            if p["follow"] == "pending":
                if p["at"]+MINUTE < info.get("free", 0):
                    p["follow"] = "overlap"
                    continue
                p["follow"] = "open"
            if p["follow"] == "open":
                if "exit_at" not in p:
                    settle(info, feed, now, clock, deadline, samples=[p])
                if "exit_at" not in p:
                    if "result" in p:
                        # Missing open means no trade. Failed history cannot prove
                        # when a possible position was released, so bound it by HOLD.
                        if p["result"] == "unresolved":
                            info["free"] = p["at"]+MINUTE+HOLD
                        p["follow"] = "unresolved"
                        continue
                    break  # Do not infer that the single slot is free.
                info["free"] = p["exit_at"]
                be = (p["pnl_u"] == 0 and p["stop"] == 0
                      and p["peak"] >= p["settings"]["breakeven_u"] and not p.get("half"))
                p["follow"] = "watch" if be else "done"
            if p["follow"] == "watch":
                try:
                    recheck(state, p, now, feed, clock, deadline)
                except DATA_ERRORS as exc:
                    log(info, now, p["symbol"], "recheck_error")
                    info["error"] = dict(at=now, symbol=p["symbol"], message=str(exc))
    if not state["outbox"]:
        sample = next_sample(info, now)
        if sample:
            settle(info, feed, now, clock, deadline, samples=[sample])


def status(state):
    info = state.get("trend")
    if not info:
        return dict(mode="off")
    rows = info["samples"]
    focus = sorted(focused(state), key=lambda p: (p["at"], p["symbol"]))
    return dict(mode=info["mode"], day_bjt=stamp(info["day"]), slots=info["slots"], limit=LIMIT,
                supplement=info["supplement"], candidates=info["seen"], latest=rows[-5:],
                recent=info.get("recent", [])[-10:], error=info.get("error"),
                failures={k: info.get(k, 0) for k in ("scan_error", "late", "missed", "sample_error",
                                                     "recheck_error", "missed_reentry", "stale", "suppressed")},
                sustained=summary([p for p in rows if p["tier"] != "reentry"]),
                supplements=summary([p for p in rows if p["tier"] == "supplement"]),
                combined=summary(focus), reentries=summary([p for p in rows if p["tier"] == "reentry"]),
                watching=[p["symbol"] for p in focus if p.get("follow") == "watch"])
