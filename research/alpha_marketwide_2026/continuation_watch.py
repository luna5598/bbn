"""Manual long observations after a shallow pause in a strong Alpha market."""
from dataclasses import asdict

from beijing import stamp
from first_move import FIVE, MINUTE, WAIT
from manual_outcomes import stats
from paper_feed import DATA_ERRORS, bounded_call
from replay_entries import regime
from risk_guide import RiskGuide

KINDS = ("continuation_early", "continuation_confirm")
COOL = .8
EXPANSION = 1.5


def seed(source, panel):
    """Freeze the breakout environment. Later panels cannot change this setup."""
    s = source["symbol"]
    if source["kind"] != "radar" or source["side"] != "多" or not panel["atr"].get(s):
        return
    others = [up for name, up in panel["rising"].items() if name != s]
    if regime(sum(others), len(others)) != "broad_up" or source["impulse_quote_per_5m"] <= 0:
        return
    ts = source["signal_ts"]
    return dict(symbol=s, signal_ts=ts, checked=ts, level=source["level"], atr=panel["atr"][s],
                baseline=source["impulse_quote_per_5m"], peak=source["close"], last=source["close"],
                part=[], one_seen=False)


def needs_minutes(watch):
    return "pause" in watch and not watch["one_seen"]


def watch_due(w, now):
    # Retry a skipped five-minute close on the next tick, before the next potential breakout.
    return w["checked"] < now and (needs_minutes(w) or w["checked"]//FIVE < now//FIVE)


def due(state, now):
    active = state.get("continuation", {}).get("active", {})
    return any(watch_due(w, now) for w in active.values())


def advance(w, b):
    """Consume one closed minute. Each clock gets just its first close above the line."""
    end = b[0]+MINUTE
    if b[0] != w["checked"] or b[6]+1 != end or end > w["signal_ts"]+WAIT:
        raise ValueError("Unexpected continuation minute")
    w["checked"] = end
    high, low, close, quote = b[2], b[3], b[4], b[7]
    if quote <= 0 or low <= w["level"] or w["peak"]-low > w["atr"]:
        w["end"] = "invalidated"
        return {}
    hits = {}
    if needs_minutes(w) and close > w["high"]:
        w["one_seen"] = True
        if quote >= EXPANSION*w["pace"]:
            hits["early"] = quote/w["pace"]
    part = w["part"]
    part.append((high, low, quote))
    if end % FIVE:
        return hits
    high = max(x[0] for x in part)
    low = min(x[1] for x in part)
    volume = sum(x[2] for x in part)
    part.clear()
    if "pause" in w:
        if close > w["high"]:
            if volume >= EXPANSION*w["pace"]*5:
                hits["confirm"] = volume/(5*w["pace"])
                w["end"] = "confirmed"
            else:
                w["end"] = "low_volume"
    elif end < w["signal_ts"]+WAIT:
        prev = w.get("previous")
        if close <= w["last"] and volume <= COOL*w["baseline"]:
            w.update(pause=end, high=high, pace=volume/5, setup="dip")
        elif (prev and max(high, prev[0])-min(low, prev[1]) <= w["atr"]
              and volume+prev[2] <= 2*COOL*w["baseline"]):
            w.update(pause=end, high=max(high, prev[0]), pace=(volume+prev[2])/10, setup="flat")
        w["previous"] = (high, low, volume)
    w.update(last=close, peak=max(w["peak"], close))
    if end == w["signal_ts"]+WAIT:
        w.setdefault("end", "expired")
    return hits


def record(state, key, w, hits, close, guide):
    info = state["continuation"]
    at, symbol = w["checked"], w["symbol"]
    row = info["rows"].setdefault(key, {k: w[k] for k in
                                     ("symbol", "signal_ts", "pause", "setup", "level", "high")})
    for stage, ratio in hits.items():
        row[stage] = dict(at=at, close=close, ratio=ratio, settings=asdict(guide))
    if info["mode"] != "notify":
        return
    # Same-minute observations share a single notification, but both paths are retained.
    confirmed = "confirm" in hits
    stage = "confirm" if confirmed else "early"
    title = "5 分钟放量确认" if confirmed else "1 分钟提前观察 · 待 5 分钟确认"
    volume = " · ".join(f"{1 if k == 'early' else 5} 分钟成交额 {v:.2f} 倍" for k, v in hits.items())
    text = (f"强市二次放量｜{symbol} 多 · {title} · 仅人工观察"
            f"\n{stamp(at)} 北京时间 · 收盘 {close:.9g} · 整理高点 {w['high']:.9g}"
            f"\n原突破位 {w['level']:.9g} · 相对整理期均额 · {volume}")
    if confirmed and "early" in row and "early" not in hits:
        text += f"\n距提前观察 {(at-row['early']['at'])//MINUTE} 分钟"
    item = dict(kind="continuation_"+stage, at=at, observation=key, symbol=symbol,
                reference=close, text=text)
    if confirmed and state.get("risk_guide"):
        guide.annotate_break(item, close)
    state["outbox"].append(item)


def count(info, name):
    info[name] = info.get(name, 0)+1


def refresh(info, panel):
    for source in panel["sources"]:
        try:
            w = seed(source, panel)
            if w:
                key = f"{w['symbol']}:{w['signal_ts']}"
                info["active"].setdefault(key, w)
        except DATA_ERRORS as exc:
            count(info, "failures")
            info["last_error"] = dict(at=panel["at"], symbol=source.get("symbol"), message=str(exc))


def tick(state, feed, now, clock, mode, guide, panel, idle):
    if mode == "off" and "continuation" not in state:
        return
    info = state.setdefault("continuation", dict(active={}, rows={}))
    info["mode"] = mode
    active = info["active"]
    if mode == "off":
        for key in active:
            if key in info["rows"]:
                info["rows"][key]["result"] = "disabled"
        active.clear()
        return
    if panel:
        refresh(info, panel)
    if not active:
        return
    # An existing alert or entry takes priority. Review gaps later without sending late signals.
    free = idle and not state["outbox"] and not state["pending"]
    deadline = min(now+MINUTE-2000, clock()+2000) if free else 0
    # Rotate the first request if a slow symbol consumed the entire budget last time.
    for key, w in sorted(active.items(), key=lambda pair: pair[1].get("attempt", 0)):
        end = w["signal_ts"]+WAIT
        if not watch_due(w, now):
            continue
        remaining = deadline-clock()
        if now <= end and not feed.retry_after and remaining > 0:
            try:
                w["attempt"] = now
                n = (now-w["checked"])//MINUTE
                bars = bounded_call(remaining/1000, feed.bars, w["symbol"], MINUTE, now, n)
                if len(bars) != n or any(b[0] != w["checked"]+i*MINUTE or b[6]+1 != b[0]+MINUTE
                                         for i, b in enumerate(bars)):
                    raise ValueError("Incomplete continuation history")
                for b in bars:
                    hits = advance(w, b)
                    if hits:
                        if w["checked"] == now and clock() < now+MINUTE:
                            record(state, key, w, hits, b[4], guide or RiskGuide())
                        else:
                            for stage in hits:
                                count(info, "missed_"+stage)
                    if w.get("end"):
                        break
            except DATA_ERRORS as exc:
                count(info, "failures")
                info["last_error"] = dict(at=now, symbol=w["symbol"], message=str(exc))
        if "end" in w or now >= end:
            result = w.get("end", "missing_data")
            count(info, result)
            if key in info["rows"]:
                info["rows"][key]["result"] = result
            del active[key]


def status(state):
    info = state.get("continuation", {})
    rows = list(info.get("rows", {}).values())
    return dict(mode=info.get("mode", "off"), active=len(info.get("active", {})),
                early=stats([r["early"] for r in rows if "early" in r]),
                confirm=stats([r["confirm"] for r in rows if "confirm" in r]),
                outputs=sum(e["kind"] in KINDS for e in state.get("events", [])),
                last_error=info.get("last_error"),
                **{k: info.get(k, 0) for k in ("missed_early", "missed_confirm", "invalidated",
                   "expired", "low_volume", "missing_data", "failures", "stale_output", "suppressed")},
                recent=[dict(symbol=r["symbol"], early_bjt=stamp(r["early"]["at"]) if "early" in r else None,
                             confirm_bjt=stamp(r["confirm"]["at"]) if "confirm" in r else None,
                             result=r.get("result", "waiting")) for r in rows[-5:]])
