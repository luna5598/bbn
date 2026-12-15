"""Causal Alpha paper trading. A tick takes one closed-minute boundary in UTC ms."""
from datetime import datetime
from zoneinfo import ZoneInfo

import entry_grade as G
import first_move as F
import regime_check as R
from first_move import FIVE, HOLD, MINUTE, Q, WAIT
from paper_feed import now_ms

DATA_ERRORS = (ValueError, OSError, KeyError, TypeError, IndexError, OverflowError)
ROUTE = {"fade_loss": "买盘转弱后跌回", "fade_reclaim": "卖盘转弱后收复", "weak_retest": "弱市缩量回踩"}
EXIT = {"initial": "初始止损", "cost": "保本退出", "lock": "锁利退出", "hold": "持仓到期", "gap_stop": "跳空退出"}


def initial():
    return dict(version=1, panels={}, queue=[], pending=[], positions={}, closed=[], skipped={},
                last=0, retry_after=0, outbox=[])


def price(position, multiple):
    direction = 1 if position["side"] == "多" else -1
    return position["opened"]+direction*multiple*position["risk"]


def stamp(at):
    return datetime.fromtimestamp(at/1000, ZoneInfo("Asia/Tokyo")).strftime("%m-%d %H:%M")


def render(event):
    r, kind = event["row"], event["kind"]
    title = f"模拟{r['side']}｜{r['symbol']}｜"
    if kind == "warning":
        return title+f"提前预警 · {ROUTE[r['route']]}\n观察线 {r['line']:.9g}，等待确认"
    if kind == "entry":
        quote = r.get("book")
        ref = "无新鲜盘口"
        if quote:
            ref = "卖一" if r["side"] == "多" else "买一"
            ref += f" {quote['ask' if r['side']=='多' else 'bid']:.9g}"
        return (title+f"A 级开仓 · {ROUTE[r['route']]}\n确认 {stamp(r['decision_ts'])} JST"
                f" · 模拟价 {r['opened']:.9g} · {ref}\n止损 {price(r, -1):.9g}"
                f" · 1R 保本触发 {price(r, 1):.9g} · 首价采集延迟 {r['lag_ms']/1000:.1f} 秒")
    if kind == "stop":
        stop = r["stop"]
        return title+("移至成本" if not stop else f"跟踪至 +{stop:g}R")+f" · 止损 {price(r, stop):.9g}"
    out = r["outcome"]
    return title+f"{EXIT[out['reason']]} · {price(r, out['R']):.9g} · {out['R']:+.3f}R · {out['minute']} 分钟"


def skip(state, reason):
    counts = state["skipped"]
    counts[reason] = counts.get(reason, 0)+1


def monitor(pos, feed, now):
    """Re-read from entry after an interruption. The original stop wins intrabar ties."""
    start = pos["entry_ts"]
    end = min(now, start+HOLD)
    if end <= start:
        return None
    candles = feed.bars(pos["symbol"], MINUTE, end, (end-start)//MINUTE)
    if candles[0][7] <= 0 or candles[0][1] != pos["opened"]:
        raise ValueError("First trade changed")
    bars = F.normalized(candles, pos["side"], pos["opened"], pos["risk"])
    out = F.exit_path(bars, *F.POLICIES[G.POLICY], final=end == start+HOLD)
    pos["moves"] = F.first_moves(bars[:out["minute"]])
    pos["outcome"] = out
    if out["reason"] != "open":
        pos["stop"] = out["stop"]
        pos["exit_ts"] = start+out["minute"]*MINUTE
        return "exit"
    if out["stop"] > pos["stop"]:
        pos["stop"] = out["stop"]
        return "stop"
    return None


def prepare(row, grid, five, panel, feed, now):
    """Freeze pre-entry observations. Only the short grade depends on the future fill."""
    name = row["symbol"]
    past = [grid[t] for t in range(now-FIVE, now, MINUTE)]
    volume = sum(b[7] for b in past)
    buy = sum(b[10] for b in past)/volume if volume else None
    oi = feed.interest(name, R.lagged(now)) if row["side"] == "空" else {}
    prices = {t+FIVE: b[4] for t, b in five.items() if b[7] > 0}
    c = R.context(name, now, panel["rising"], prices, oi, buy)
    return dict(row, decision_ts=now, entry_ts=now+MINUTE, context=c, past=past)


def open_candidate(order, feed, now, clock):
    if order["entry_ts"] != now or clock() >= now+MINUTE:
        return None, "late"
    symbol = order["symbol"]
    opened = feed.opening(symbol, now)
    seen = clock()
    if opened is None or seen >= now+MINUTE:
        return None, "no_timely_open"
    grid = {b[0]: b for b in order["past"]}
    at = order["decision_ts"]
    risk, status = F.risk_at(order, grid, at, now, opening=opened)
    if risk is None:
        return None, status
    position = dict(order, opened=opened, risk=risk, stop=-1., observed_ts=seen, lag_ms=seen-now)
    del position["past"]
    if G.grade(position, order["states"][str(at//Q*Q)], grid) != "A":
        return None, "grade_b"
    position["grade"] = "A"
    try:
        position["book"] = feed.book(symbol)
    except DATA_ERRORS:
        position["book"] = None
    return position, "opened"


def track_entry(state, order, result, feed, now):
    """Keep a bounded diagnostic log separate from Telegram events and trade counts."""
    symbol, at = order["symbol"], order["entry_ts"]
    trace = {} if result in ("capacity", "late") else getattr(feed, "opening_checks", {}).get((symbol, at), {})
    checks = state.setdefault("entry_checks", [])
    checks.append(dict(symbol=symbol, entry_ts=at, scheduled_jst=stamp(at),
                       tick_delay_ms=now-at, result=result, **trace))
    del checks[:-20]


def check_source(source, panels, feed, now, prealerts):
    """Refresh impulses on 5m closes, then check short triggers and optional early alerts."""
    ts, symbol = source["signal_ts"], source["symbol"]
    closed = now//FIVE*FIVE
    orders, alerts, rejected = [], [], []
    if closed <= ts:
        return orders, alerts, rejected
    if source.get("checked", 0) < closed:
        five = {b[0]: b for b in feed.bars(symbol, FIVE, closed, 16)}
        source["five"] = list(five.values())
        source["watch"] = [(route, at, line, c["decision_ts"] if c else None)
                           for route, at, line, c in F.watches(source, five, asof=closed)]
        source["checked"] = closed
    five = {b[0]: b for b in source["five"]}
    grid = None
    done = source.setdefault("done", [])
    for route, warning, line, confirm in source["watch"]:
        if route in done or warning >= now:
            continue
        short = route == "fade_loss"
        if not short and not confirm and (not prealerts or source.get("alerted")):
            continue
        states = {}
        for k, p in panels.items():
            if symbol not in p["atr"]:
                continue
            if route == "weak_retest":
                others = [up for s, up in p["rising"].items() if s != symbol]
                if R.regime(sum(others), len(others)) != "broad_down":
                    continue
            states[k] = p["atr"][symbol]
        # If eligibility returns next quarter, confirmation() still checks the first
        # breach from the original warning so a missed trigger cannot be recycled.
        if str(now//Q*Q) not in states:
            if not short and confirm:
                done.append(route)
                rejected.append("ineligible")
            continue
        row = dict(route=route, side="空" if short else "多", symbol=symbol, order=source["order"],
                   level=source["level"], line=line, signal_ts=ts, warning_ts=warning, states=states)
        if grid is None:
            grid = {b[0]: b for b in feed.bars(symbol, MINUTE, now, (now-ts)//MINUTE)}
        at = F.confirmation(row, grid, asof=now) if short else confirm
        if at is not None:
            done.append(route)
            if at != now:
                rejected.append("missed_confirmation")
            else:
                order = prepare(row, grid, five, panels[str(now//Q*Q)], feed, now)
                if short and R.vote_label(order) == "unknown":
                    rejected.append("missing_context")
                elif R.skip_short(order):
                    rejected.append("guard")
                else:
                    orders.append(order)
        elif prealerts and not source.get("alerted") and G.advance(row, grid, asof=now) == now:
            source["alerted"] = True
            alerts.append(row)
    return orders, alerts, rejected


def panel_due(state, now):
    quarter = now//Q*Q
    if str(quarter) in state["panels"]:
        return False
    # A partial scan cannot be ranked. Allow just one retry after five minutes.
    failed = state.get("panel_failure")
    return (not failed or failed["quarter"] != quarter or
            (not failed["retried"] and now >= failed["at"]+FIVE and now % FIVE == 0))


def due(state, now, *, prealerts=True):
    """A scheduler tick is not a scan. No API calls on idle minutes."""
    if now <= state["last"] or now < state["retry_after"]:
        return False
    if state["positions"] or state["pending"] or panel_due(state, now):
        return True
    if str(now//Q*Q) not in state["panels"]:
        return False
    for source in state["queue"]:
        if now % FIVE == 0 or now >= source["signal_ts"]+WAIT:
            return True
        for route, *_ in source.get("watch", []):
            if route in source.get("done", []):
                continue
            if route == "fade_loss" or (prealerts and not source.get("alerted")):
                return True
    return False


def record(state, kind, row, at):
    event = dict(kind=kind, row=row)
    event_at = row["exit_ts"] if kind == "exit" else at
    state["outbox"].append(dict(kind=kind, at=event_at, symbol=row["symbol"], text=render(event)))


def tick(state, feed, now, *, clock=now_ms, prealerts=True):
    """Consume a single minute. Catch up exits, but never backfill missed entries."""
    if now % MINUTE:
        raise ValueError("Expected a minute boundary")
    if not due(state, now, prealerts=prealerts):
        return []
    errors = []
    active = state["positions"]
    for symbol, pos in list(active.items()):
        try:
            change = monitor(pos, feed, now)
        except DATA_ERRORS as exc:
            errors.append(f"{symbol} position: {exc}")
            continue
        if change:
            record(state, change, pos, now)
        if change == "exit":
            state["closed"].append(active.pop(symbol))

    ordered = sorted(state["pending"], key=lambda r: (r["order"], r["symbol"], r["signal_ts"], r["route"]))
    state["pending"] = []
    for order in ordered:
        symbol = order["symbol"]
        if symbol in active or len(active) >= 4:
            skip(state, "capacity")
            track_entry(state, order, "capacity", feed, now)
            continue
        try:
            pos, status = open_candidate(order, feed, now, clock)
        except DATA_ERRORS as exc:
            errors.append(f"{symbol} opening: {exc}")
            skip(state, "opening_error")
            track_entry(state, order, "opening_error", feed, now)
            continue
        track_entry(state, order, status, feed, now)
        if pos is None:
            skip(state, status)
        else:
            active[symbol] = pos
            record(state, "entry", pos, now)

    quarter = now//Q*Q
    panels = state["panels"]
    state["queue"] = [s for s in state["queue"] if s["signal_ts"]+WAIT >= now]
    if panel_due(state, now):
        started = clock()
        try:
            latest = feed.market(quarter)
            if latest["at"] != quarter:
                raise ValueError("Market cutoff mismatch")
            state.pop("panel_failure", None)
            panels[str(quarter)] = latest
            state["scan_ms"] = clock()-started
            state["queue"].extend(dict(s) for s in latest["sources"])
            for k in list(panels):
                if int(k) < quarter-WAIT:
                    del panels[k]
        except DATA_ERRORS as exc:
            retried = state.get("panel_failure", {}).get("quarter") == quarter
            state["panel_failure"] = dict(quarter=quarter, at=now, retried=retried)
            errors.append(f"Alpha panel: {exc}")
    if str(quarter) in panels:
        for source in state["queue"]:
            try:
                orders, alerts, reasons = check_source(source, panels, feed, now, prealerts)
                for reason in reasons:
                    skip(state, reason)
                if clock() >= now+MINUTE:
                    if orders or alerts:
                        skip(state, "late_scan")
                    continue
                for row in alerts:
                    record(state, "warning", row, now)
                state["pending"].extend(orders)
            except DATA_ERRORS as exc:
                errors.append(f"{source['symbol']} watch: {exc}")
    state["queue"] = [s for s in state["queue"] if s["signal_ts"]+WAIT > now]
    state["last"] = now
    state["retry_after"] = feed.retry_after
    if errors or str(quarter) in panels:
        state["last_errors"] = errors
    return errors


def status(state):
    trades = state["closed"]
    results = [p["outcome"]["R"] for p in trades]
    panel = state["panels"].get(str(state["last"]//Q*Q), {})
    events = state.get("events", [])
    return dict(last_tick=state["last"], last_panel=panel.get("at"), symbols=panel.get("count"),
                recent_entries=state.get("entry_checks", [])[-6:],
                output_events=len(events), queued_events=len(state["outbox"]),
                last_output=events[-1].get("ready_ts") if events else None,
                scan_ms=state.get("scan_ms") if panel else None, candidates=len(state["queue"]), pending=len(state["pending"]),
                positions=list(state["positions"]), closed=len(trades), wins=sum(v > 0 for v in results),
                flat=results.count(0), losses=sum(v < 0 for v in results), total_R=sum(results),
                mean_R=sum(results)/len(results) if results else None,
                first_15m=sum(F.within(p, "race", 15) for p in trades),
                protected=sum(p["outcome"]["armed"] is not None for p in trades),
                skipped=state["skipped"], retry_after=state["retry_after"], errors=state.get("last_errors", []))
