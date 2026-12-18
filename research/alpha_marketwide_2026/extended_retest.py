"""Optional long observations on the extra volume band. Never create orders."""
from dataclasses import asdict
from http.client import IncompleteRead
from statistics import mean

from beijing import stamp
from first_move import FIVE, HOLD, MINUTE, Q, WAIT
from paper_feed import bounded_call
from replay_entries import regime
from risk_guide import RiskGuide

KINDS = ("extended_touch", "extended_confirm")
DATA_ERRORS = (ValueError, OSError, KeyError, TypeError, IndexError, OverflowError, IncompleteRead)


def eligible(panel, symbol):
    if symbol not in panel.get("atr", {}):
        return False
    others = [up for s, up in panel["rising"].items() if s != symbol]
    return regime(sum(others), len(others)) == "broad_down"


def first_touch(source, grid, now):
    """Only a fresh first test under 1.2x can qualify. The <1x band belongs to the original rule."""
    ts, level = source["signal_ts"], source["level"]
    baseline = source["impulse_quote_per_5m"]
    if now >= ts+WAIT or baseline <= 0:
        return
    for t in range(ts, now, FIVE):
        b = grid[t]
        if b[7] <= 0:
            continue
        if b[4] <= level:
            return
        if b[3] <= level and b[7] < 1.2*baseline:
            if t+FIVE != now or b[7] < baseline:
                return
            prev = grid[t-FIVE][7]
            return dict(symbol=source["symbol"], signal_ts=ts, level=level, high=b[2],
                        quote_ratio=b[7]/baseline, vs_prev=b[7]/prev-1 if prev else None,
                        touch=dict(at=now, close=b[4]), result="waiting")


def publish(state, key, row, stage, guide):
    sample = row[stage]
    sample["settings"] = asdict(guide)
    if not row["notify"]:
        return
    at, close = sample["at"], sample["close"]
    symbol, high = row["symbol"], row["high"]
    title = "观察 · 待确认" if stage == "touch" else "突破确认"
    text = (f"扩展回踩｜{symbol} 多 · {title} · {stamp(at)} 北京时间 · 仅人工观察"
            f"\n收盘 {close:.9g} · 原突破位 {row['level']:.9g} · 回踩高点 {high:.9g}")
    if stage == "touch":
        change = "无成交" if row["vs_prev"] is None else f"{row['vs_prev']:+.2%}"
        text += (f"\n成交额为突破均额的 {row['quote_ratio']:.3f} 倍 · 较上根 {change}"
                 f"\n截至 {stamp(row['signal_ts']+WAIT)} 等待 5 分钟收盘突破回踩高点，收回原突破位或以下失效")
    else:
        text += f"\n距回踩 {(at-row['touch']['at'])//MINUTE} 分钟 · 5 分钟收盘已突破回踩高点"
    item = dict(kind="extended_"+stage, symbol=symbol, at=at, text=text, observation=key, reference=close)
    if stage == "confirm" and state.get("risk_guide"):
        guide.annotate_break(item, close)
    state["outbox"].append(item)


def observe(state, source, now, panel, mode, guide):
    symbol, ts = source["symbol"], source["signal_ts"]
    if source["kind"] != "radar" or source.get("checked") != now or not ts < now <= ts+WAIT:
        return
    rows = state["extended_retest"]["rows"]
    key = f"{symbol}:{ts}"
    grid = {b[0]: b for b in source["five"]}
    row = rows.get(key)
    if row is None:
        if eligible(panel, symbol):
            row = first_touch(source, grid, now)
            if row:
                row["notify"] = mode == "notify"
                rows[key] = row
                publish(state, key, row, "touch", guide)
        return
    if row["result"] != "waiting":
        return
    # Review missed bars in order against the frozen touch. Never chase a stale breakout.
    for t in range(row["touch"]["at"], now, FIVE):
        b = grid[t]
        if b[7] <= 0:
            continue
        if b[4] <= row["level"]:
            row.update(result="invalidated", end=t+FIVE)
            return
        if b[4] > row["high"]:
            if t+FIVE != now:
                row.update(result="missed", end=t+FIVE)
            elif not eligible(panel, symbol):
                row.update(result="ineligible", end=now)
            else:
                row.update(result="confirmed", end=now, confirm=dict(at=now, close=b[4]))
                publish(state, key, row, "confirm", guide)
            return
    if now == ts+WAIT:
        row.update(result="expired", end=now)


def allow_output(state, item, ready, mode):
    info = state.get("extended_retest", {})
    row = info.get("rows", {}).get(item["observation"])
    if not row:
        return False
    expired = ready >= item["at"]+MINUTE
    if not expired and (mode if mode is not None else info["mode"]) == "notify" and row["notify"]:
        return True
    row["notify"] = False
    field = "stale_output" if expired else "suppressed"
    info[field] = info.get(field, 0)+1
    return False


def measure(sample, bars):
    """Two independent paths per setup. Mark excursions even after a simulated exit."""
    g = RiskGuide(**sample["settings"])
    opened = bars[0][1]
    if opened <= 0 or bars[0][7] <= 0 or opened != sample.get("opened", opened):
        raise ValueError("Missing or revised reference open")

    def pnl(price):
        return round(g.margin_u*g.leverage*(price/opened-1), 9)

    stop, race, best, worst, last = -g.risk_u, "neither", 0., 0., 0.
    result = dict(opened=opened)
    for i, bar in enumerate(bars):
        if bar[0] != sample["at"]+(i+1)*MINUTE:
            raise ValueError("Non-contiguous reference path")
        if bar[7] <= 0:
            continue
        high, low, last = map(pnl, bar[2:5])
        if i < 15:
            best, worst = max(best, high), min(worst, low)
            up, down = high >= g.breakeven_u, low <= -g.breakeven_u
            if race == "neither" and (up or down):
                race = "both" if up and down else "up" if up else "down"
            result.update(mfe15_u=best, mae15_u=worst, pnl15_u=last, race=race)
        if "manual_u" in result:
            continue
        if low <= stop:
            result.update(manual_u=min(stop, pnl(bar[1])), held=i+1)
        elif last >= g.lock_trigger_u:
            stop = g.lock_u
        elif last >= g.breakeven_u:
            stop = max(stop, 0.)
    if len(bars)*MINUTE == HOLD and "manual_u" not in result:
        result.update(manual_u=last, held=len(bars))
    return result


def settle(info, feed, now):
    """At most one historical request on an already scheduled, quiet tick."""
    for row in info["rows"].values():
        for stage in ("touch", "confirm"):
            sample = row.get(stage)
            if not sample or "manual_u" in sample or sample.get("unresolved"):
                continue
            start = sample["at"]+MINUTE
            count = HOLD//MINUTE if now >= start+HOLD else 15
            if now < start+count*MINUTE or (count == 15 and "race" in sample):
                continue
            try:
                bars = bounded_call(2, feed.bars, row["symbol"], MINUTE, start+count*MINUTE, count)
                if len(bars) != count:
                    raise ValueError("Incomplete reference path")
                sample.update(measure(sample, bars))
                sample.pop("failures", None)
            except DATA_ERRORS as exc:
                sample["failures"] = sample.get("failures", 0)+1
                if sample["failures"] >= 3:
                    sample["unresolved"] = True
                info["last_error"] = dict(at=now, symbol=row["symbol"], message=str(exc))
            return


def tick(state, feed, now, clock, mode, guide, idle):
    if mode == "off" and "extended_retest" not in state:
        return
    info = state.setdefault("extended_retest", {"rows": {}})
    info["mode"] = mode
    rows = info["rows"]
    if mode != "notify":
        for row in rows.values():
            if row["result"] == "waiting":
                row["notify"] = False
                if mode == "off":
                    row.update(result="disabled", end=now)
    if mode == "off":
        return
    if now % FIVE == 0:
        guide = guide or RiskGuide()
        panel = state["panels"].get(str(now//Q*Q), {})
        for source in state["queue"]:
            try:
                observe(state, source, now, panel, mode, guide)
            except DATA_ERRORS as exc:
                info["last_error"] = dict(at=now, symbol=source.get("symbol"), message=str(exc))
    for row in rows.values():
        if row["result"] == "waiting" and now >= row["signal_ts"]+WAIT:
            # We never saw a complete set of candles at the deadline.
            row.update(result="missed", end=row["signal_ts"]+WAIT)
    if idle and not state["outbox"] and not state["pending"] and not feed.retry_after and clock() < now+15000:
        settle(info, feed, now)


def stats(samples):
    paths = [s for s in samples if "race" in s]
    returns = [s["manual_u"] for s in samples if "manual_u" in s]
    return dict(n=len(samples), measured_15m=len(paths),
                race={r: sum(s["race"] == r for s in paths) for r in ("up", "down", "both", "neither")},
                **{"mean_"+k: mean(s[k] for s in paths) if paths else None
                   for k in ("mfe15_u", "mae15_u", "pnl15_u")},
                completed=len(returns), unresolved=sum(bool(s.get("unresolved")) for s in samples),
                mean_manual_u=mean(returns) if returns else None, total_manual_u=sum(returns))


def status(state):
    info = state.get("extended_retest", {})
    rows = list(info.get("rows", {}).values())
    counts = {r: sum(row["result"] == r for row in rows) for r in
              ("waiting", "confirmed", "invalidated", "expired", "ineligible", "missed", "disabled")}
    resolved = len(rows)-counts["waiting"]-counts["disabled"]
    return dict(mode=info.get("mode", "off"), selected=len(rows), **counts,
                confirmation_rate=counts["confirmed"]/resolved if resolved else None,
                stale_output=info.get("stale_output", 0), suppressed=info.get("suppressed", 0),
                outputs=sum(e["kind"] in KINDS for e in state.get("events", [])),
                last_error=info.get("last_error"), touch=stats([r["touch"] for r in rows]),
                confirm=stats([r["confirm"] for r in rows if "confirm" in r]),
                recent=[dict(symbol=r["symbol"], at_bjt=stamp(r["touch"]["at"]), result=r["result"],
                             end_bjt=stamp(r["end"]) if "end" in r else None) for r in rows[-5:]])
