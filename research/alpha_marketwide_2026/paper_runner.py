"""Causal Alpha paper trading. A tick takes one closed-minute boundary in UTC ms."""
from dataclasses import asdict
from math import isfinite
import time

from beijing import ZONE, day_number, midnight, stamp
import burst_watch as BW
import buy_flow_watch as BF
import continuation_watch as C
import entry_grade as G
import extended_retest as X
import first_move as F
import lite_radar as L
import paper_timing as timing
import radar_link
import regime_check as R
import restart_watch as W
import surge_watch as S
import trend_watch as TW
from first_move import FIVE, HOLD, MINUTE, Q, WAIT
from manual_outcomes import settle_one
from paper_feed import DATA_ERRORS, bounded_call, now_ms, retryable

OI_BACKOFF = (0, 1, 2)
SKIP_HISTORY = 1000
WATCH_SHARE = .60
WATCH_COOLDOWN = 30*MINUTE
ROUTE = {"fade_loss": "买盘转弱后跌回", "fade_reclaim": "卖盘转弱后收复", "weak_retest": "弱市缩量回踩"}
EXIT = {"initial": "初始止损", "cost": "保本退出", "lock": "锁利退出", "hold": "持仓到期", "gap_stop": "跳空退出"}


def initial():
    return dict(version=1, timezone=ZONE.key, panels={}, queue=[], pending=[], positions={}, closed=[], skipped={},
                last=0, retry_after=0, outbox=[])


def migrate_calendar(state):
    """Upgrade the old v1 calendar in memory. Never reprice trades or edit sent text."""
    if state.get("timezone") == ZONE.key:
        return
    for records, field, timestamp in (("skip_log", "time", "at"), ("entry_checks", "scheduled", "entry_ts")):
        for row in state.get(records, []):
            row.pop(field+"_jst", None)
            row[field+"_bjt"] = stamp(row[timestamp])
    last = state["last"]
    if "lite" in state:
        info = state["lite"]
        # The last 30 picks cover both old quota days intersecting one new day.
        info.update(day=day_number(last), count=sum(day_number(r["at"]) == day_number(last)
                                                   for r in info["recent"]))
    if "restart" in state:
        info = state["restart"]
        day = midnight(last)
        seen = sorted({r["symbol"] for r in info["recent"] if day <= r["at"] <= last})
        # A different prior-day high invalidates cached setups. Rebuild on the next panel.
        info.update(day=day, seen=seen, pool={}, checked=[], context={}, confirmed={}, watch=[],
                    pending_break={}, pending_recheck={}, deferred_rechecks={}, todo=[], retries={}, quarter=None)
    state["timezone"] = ZONE.key


def price(position, multiple):
    direction = 1 if position["side"] == "多" else -1
    return position["opened"]+direction*multiple*position["risk"]


def invalidation(row):
    return row["risk_cap"]["structure_stop"] if "risk_cap" in row else price(row, -1)


def read_book(feed, symbol, now, clock, deadline):
    """Best effort only. A pre-signal quote cannot describe drift from the opening trade."""
    if feed.retry_after or clock() >= deadline:
        return None
    try:
        book = bounded_call(min(1.5, (deadline-clock())/1000), feed.book, symbol)
        seen = clock()
        if (book and seen < deadline and timing.fresh_quote(now, seen, book["time"])
                and 0 < book["bid"] <= book["ask"] and isfinite(book["ask"])):
            return book
    except DATA_ERRORS:
        pass
    return None


def drift(row):
    quote = row.get("book")
    if not quote:
        return None
    is_long = row["side"] == "多"
    key = "ask" if is_long else "bid"
    change = quote[key]/row["opened"]-1
    return dict(time=quote["time"], side=key, price=quote[key], reference=row["opened"],
                change_pct=100*change, directional_pct=100*change if is_long else -100*change)


def quote_note(row):
    return timing.quote_text(drift(row))


def flow_share(row):
    """Directional taker quote fraction over five closed minutes at confirmation."""
    buy = row["context"]["buy"]
    if buy is None or not 0 <= buy <= 1:
        return None
    return buy if row["side"] == "多" else 1-buy


def context_note(row):
    share = flow_share(row)
    flow = "主动买入" if row["side"] == "多" else "主动卖出"
    line = row["line"]
    note = f"确认线 {line:.9g}"
    radar = row.get("radar")
    if share is not None and (not radar or radar["buy_at_signal"] is None or radar["side"] != row["side"]):
        note += f" · 确认前5分钟{flow} {share:.1%}"
    if row["side"] == "多" and row["opened"] <= line:
        note += " · 首价已回落至确认线或下方"
    if row["side"] == "空" and row["opened"] >= line:
        note += " · 首价已反弹至确认线或上方"
    if radar:
        note += "\n"+radar_link.describe(radar, row["opened"], stamp)
    c = row["context"]
    if c["price_pct"] is not None and c["oi_pct"] is not None:
        note += (f"\n截至北京时间 {stamp(c['lagged_ts'])} 的1小时变化"
                 f" · 价格 {c['price_pct']:+.2f}% · 持仓量 {c['oi_pct']:+.2f}%")
    return note


def render(event):
    r, kind = event["row"], event["kind"]
    title = f"模拟{r['side']}｜{r['symbol']}｜"
    if kind == "unresolved":
        return title+"持仓到期，行情缺失，已释放模拟仓位，盈亏待核对"
    if kind == "warning":
        return title+f"提前预警 · {ROUTE[r['route']]}\n观察线 {r['line']:.9g}，等待确认"
    if kind == "watch_b":
        reason = "止损距离超过 1 ATR" if r["side"] == "空" else "末分钟未同时收阳并突破前一分钟高点"
        return (f"B 级观察｜偏{r['side']}｜{r['symbol']}｜{ROUTE[r['route']]}\n"
                f"确认 {stamp(r['decision_ts'])} 北京时间 · 参考首价 {r['opened']:.9g}"
                f" · 结构失效参考 {invalidation(r):.9g}\n{context_note(r)}\n"
                f"{reason} · 仅供人工判断，不计入模拟仓位")
    if kind == "entry":
        return (title+f"A 级开仓 · {ROUTE[r['route']]}\n确认 {stamp(r['decision_ts'])} 北京时间"
                f" · 模拟首价 {r['opened']:.9g}\n止损 {price(r, -1):.9g}"
                f" · 1分钟收盘达 +1R 保本 {price(r, 1):.9g}")
    if kind == "stop":
        stop = r["stop"]
        return title+("移至成本" if not stop else f"跟踪至 +{stop:g}R")+f" · 止损 {price(r, stop):.9g}"
    out = r["outcome"]
    return title+f"{EXIT[out['reason']]} · {price(r, out['R']):.9g} · {out['R']:+.3f}R · {out['minute']} 分钟"


def skip(state, reason, row, now, detail=None):
    """Audit terminal decisions, including those made before a pending order exists."""
    if reason == "expired":
        # Keep unconfirmed radar candidates separate from rejected entries.
        state["expired_candidates"] = state.get("expired_candidates", 0)+1
    else:
        counts = state["skipped"]
        counts[reason] = counts.get(reason, 0)+1
    item = dict(at=now, time_bjt=stamp(now), symbol=row["symbol"], reason=reason)
    for field in ("side", "route", "signal_ts", "decision_ts", "entry_ts"):
        if field in row:
            item[field] = row[field]
    if detail:
        item["detail"] = detail
    log = state.setdefault("skip_log", [])
    log.append(item)
    del log[:-SKIP_HISTORY]


def expire(state, now, *, inclusive):
    keep = []
    for source in state["queue"]:
        end = source["signal_ts"]+WAIT
        if end > now or (end == now and not inclusive):
            keep.append(source)
        elif not source.get("done") and not source.get("failed"):
            skip(state, "expired", source, now)
    state["queue"] = keep


def monitor(pos, feed, now):
    """Re-read from entry after an interruption. The original stop wins intrabar ties."""
    start = pos["entry_ts"]
    end = min(now, start+HOLD)
    if end <= start:
        return None
    candles = feed.bars(pos["symbol"], MINUTE, end, (end-start)//MINUTE)
    if candles[0][7] <= 0:
        raise ValueError("Missing entry candle volume")
    if candles[0][1] != pos["opened"]:
        # A revised open must never reprice the simulated fill or change the
        # initial risk. Preserve the traded range and the closed candle close.
        first = list(candles[0])
        pos.setdefault("opening_revision", dict(at=now, reported=first[1], fill=pos["opened"]))
        first[1] = pos["opened"]
        first[2] = max(first[2], first[1])
        first[3] = min(first[3], first[1])
        candles = [first, *candles[1:]]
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


def interest_at(feed, symbol, now, clock):
    """Retry the same lagged OI endpoints without advancing the confirmation clock."""
    end = R.lagged(now)
    deadline = min(now+MINUTE, clock()+10_000)
    for attempt, delay in enumerate(OI_BACKOFF):
        if feed.retry_after or clock()+delay*1000 >= deadline:
            raise TimeoutError("OI unavailable before deadline")
        if delay:
            time.sleep(delay)
        try:
            data = bounded_call((deadline-clock())/1000, feed.interest, symbol, end)
        except DATA_ERRORS as exc:
            if feed.retry_after or not retryable(exc) or attempt+1 == len(OI_BACKOFF):
                raise
            continue
        if clock() >= deadline:
            raise TimeoutError("OI response arrived too late")
        if data.get(end) and data.get(end-R.H):
            return data
    return {}


def prepare(row, grid, five, panel, oi, now):
    """Freeze pre-entry observations. Only the short grade depends on the future fill."""
    name = row["symbol"]
    past = [grid[t] for t in range(now-FIVE, now, MINUTE)]
    volume = sum(b[7] for b in past)
    buy = sum(b[10] for b in past)/volume if volume else None
    prices = {t+FIVE: b[4] for t, b in five.items() if b[7] > 0}
    c = R.context(name, now, panel["rising"], prices, oi, buy)
    return dict(row, decision_ts=now, entry_ts=now+MINUTE, context=c, past=past)


def assess_candidate(order, feed, now, clock):
    """Return an assessed signal. Only the explicit 'opened' result may enter the ledger."""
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
    position["grade"] = G.grade(position, order["states"][str(at//Q*Q)], grid)
    if position["grade"] != "A":
        return position, "grade_b"
    position["book"] = read_book(feed, symbol, now, clock, now+MINUTE)
    return position, "opened"


def track_entry(state, order, result, feed, now):
    """Keep a bounded diagnostic log separate from Telegram events and trade counts."""
    symbol, at = order["symbol"], order["entry_ts"]
    trace = {} if result in ("capacity", "late") else getattr(feed, "opening_checks", {}).get((symbol, at), {})
    checks = state.setdefault("entry_checks", [])
    checks.append(dict(symbol=symbol, entry_ts=at, scheduled_bjt=stamp(at),
                       tick_delay_ms=now-at, result=result, **trace))
    del checks[:-20]


def check_source(source, panels, feed, now, prealerts, clock):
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
        if route in done or route in source.get("failed", []) or warning >= now:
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
                rejected.append((dict(source, route=route, side="多"), "ineligible", None))
            continue
        row = dict(route=route, side="空" if short else "多", symbol=symbol, order=source["order"],
                   level=source["level"], line=line, signal_ts=ts, warning_ts=warning, states=states)
        if grid is None:
            grid = {b[0]: b for b in feed.bars(symbol, MINUTE, now, (now-ts)//MINUTE)}
        at = F.confirmation(row, grid, asof=now) if short else confirm
        if at is not None:
            row["decision_ts"] = at
            if at != now:
                rejected.append((row, "missed_confirmation", None))
            elif clock() >= now+MINUTE:
                rejected.append((row, "late_scan", None))
            else:
                try:
                    oi = interest_at(feed, symbol, now, clock) if short else {}
                except DATA_ERRORS as exc:
                    # Do not mark a failed observation as a completed signal.
                    # Retries are confined to this minute; never backfill later.
                    source.setdefault("failed", []).append(route)
                    rejected.append((row, "oi_error", type(exc).__name__))
                    continue
                order = prepare(row, grid, five, panels[str(now//Q*Q)], oi, now)
                if short and R.vote_label(order) == "unknown":
                    rejected.append((row, "missing_context", None))
                elif R.skip_short(order):
                    rejected.append((row, "guard", None))
                else:
                    radar = radar_link.snapshot(source, grid, five, order)
                    if radar:
                        order["radar"] = radar
                    orders.append(order)
            done.append(route)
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


def due(state, now, *, prealerts=True, lite="off", restart="off", continuation="off",
        surge="off", buy_flow="off", burst="off", trend=False):
    """A scheduler tick is not a scan. No API calls on idle minutes."""
    if now <= state["last"] or now < state["retry_after"]:
        return False
    if state["positions"] or state["pending"] or panel_due(state, now):
        return True
    if burst != "off" and BW.due(state, now, trend):
        return True
    if buy_flow != "off" and BF.due(state, now):
        return True
    if surge != "off" and S.due(state, now):
        return True
    if continuation != "off" and C.due(state, now):
        return True
    if str(now//Q*Q) not in state["panels"]:
        return False
    if lite != "off" and L.due(state, now):
        return True
    if restart != "off" and W.due(state, now):
        return True
    for source in state["queue"]:
        if now % FIVE == 0 or now >= source["signal_ts"]+WAIT:
            return True
        for route, *_ in source.get("watch", []):
            if route in source.get("done", []) or route in source.get("failed", []):
                continue
            if route == "fade_loss" or (prealerts and not source.get("alerted")):
                return True
    return False


def record(state, kind, row, at, guide=None):
    event = dict(kind=kind, row=row)
    event_at = row["exit_ts"] if kind == "exit" else at
    item = dict(kind=kind, at=event_at, symbol=row["symbol"], text=render(event))
    if kind in ("entry", "watch_b") and row.get("radar"):
        item["radar"] = dict(row["radar"], observed_ts=row["observed_ts"], reference=row["opened"])
    if kind == "entry" and (state.get("watch_b_enabled") or "radar" in item):
        item["text"] += "\n"+context_note(row)
    if kind == "watch_b":
        item.update(line=row["line"], flow_share=flow_share(row))
    if kind in ("entry", "watch_b") and state.get("lite_mode", "off") != "off":
        L.annotate(item, row, state, stamp)
    if kind in ("entry", "watch_b"):
        item.update(side=row["side"], route=row["route"], decision_ts=row["decision_ts"],
                    reference=row["opened"], invalidation=invalidation(row),
                    timing=dict(observed_ts=row["observed_ts"]))
        if "book" in row:
            item["drift"] = drift(row)
        if state.get("restart_mode", "off") != "off":
            W.annotate(item, row, state)
        if "risk_cap" in row:
            cap = item["risk_cap"] = row["risk_cap"].copy()
            label = "模拟止损" if kind == "entry" else f"止损参考 {cap['stop']:.9g}"
            note = f"由结构位 {cap['structure_stop']:.9g} 收紧" if cap["clipped"] else "沿用结构位"
            item["text"] += (f"\n{label} · {note} · 1R ≈ {cap['initial_loss_u']:.2f}U"
                             f"（{cap['margin_u']:g}U × {cap['leverage']:g}X，上限 {cap['risk_u']:g}U）")
        if guide:
            guide.annotate(item, row)
    state["outbox"].append(item)


def watch_candidates(rows, active, last, now):
    """Run after every A decision. Cooldown applies only to B observations."""
    for row in rows:
        symbol = row["symbol"]
        if symbol in active or (symbol in last and now-last[symbol] < WATCH_COOLDOWN):
            continue
        share = flow_share(row)
        if row["grade"] == "B" and share is not None and share >= WATCH_SHARE:
            last[symbol] = now
            yield row


def lite_tick(state, feed, now, mode, clock):
    info = state.setdefault("lite", dict(recent=[], last={}, count=0))
    for row in info["recent"]:
        if not row["at"] < now < row["quarter"]+Q or "fade_at" in row:
            continue
        remaining = min(3, (now+12_000-clock())/1000)
        if remaining <= 0 or feed.retry_after:
            break
        try:
            bars = bounded_call(remaining, feed.bars, row["symbol"], MINUTE, now, 1)
            L.track(row, bars[-1], now)
        except DATA_ERRORS as exc:
            info["track_failures"] = info.get("track_failures", 0)+1
            info["track_error"] = dict(at=now, symbol=row["symbol"], kind=type(exc).__name__)
    if not feed.retry_after:
        try:
            return L.scan(state, feed, now, mode, clock, stamp)
        except DATA_ERRORS as exc:
            info["failures"] = info.get("failures", 0)+1
            info["error"] = dict(at=now, message=str(exc), kind=type(exc).__name__)


def restart_tick(state, feed, now, clock, history, shared, idle):
    try:
        if history:
            W.refresh(state, history, now//Q*Q, now)
        W.freeze(state, now)
        if now % Q and W.due(state, now) and not feed.retry_after:
            shared = W.scan(state, feed, now, clock, shared, idle and not state["pending"])
        if state.get("restart_recheck"):
            W.recheck(state, feed, now, clock, history, shared, idle)
        return shared
    except DATA_ERRORS as exc:
        info = state.setdefault("restart", {"recent": []})
        info["failures"] = info.get("failures", 0)+1
        info["error"] = dict(at=now, message=str(exc), kind=type(exc).__name__)


def tick(state, feed, now, *, clock=now_ms, prealerts=True, watch_b=False, lite="off",
         restart="off", guide=None, cap=None, recheck=False, extended="off", continuation="off",
         surge="off", buy_flow="off", burst="off", trend=False):
    """Consume a single minute. Catch up exits, but never backfill missed entries."""
    if now % MINUTE:
        raise ValueError("Expected a minute boundary")
    if not due(state, now, prealerts=prealerts, lite=lite, restart=restart, continuation=continuation,
               surge=surge, buy_flow=buy_flow, burst=burst, trend=trend):
        return []
    state["watch_b_enabled"] = watch_b
    state["lite_mode"] = lite
    if lite != "off" and "lite" in state:
        L.rollover(state["lite"], now)
    state["restart_mode"] = restart
    state["restart_recheck"] = recheck and restart != "off"
    W.prune_rechecks(state, now)
    state["risk_guide"] = asdict(guide) if guide else None
    state["risk_cap"] = asdict(cap) if cap else None
    errors = []
    active = state["positions"]
    for symbol, pos in list(active.items()):
        try:
            change = monitor(pos, feed, now)
        except DATA_ERRORS as exc:
            errors.append(f"{symbol} position: {exc}")
            if now >= pos["entry_ts"]+HOLD:
                # Never invent a P&L or let a missing archive block future signals.
                pos["unresolved_ts"] = now
                pos["unresolved_error"] = type(exc).__name__
                state.setdefault("unresolved", []).append(active.pop(symbol))
                record(state, "unresolved", pos, now)
            continue
        if change:
            record(state, change, pos, now)
        if change == "exit":
            state["closed"].append(active.pop(symbol))

    ordered = sorted(state["pending"], key=lambda r: (r["order"], r["symbol"], r["signal_ts"], r["route"]))
    state["pending"] = []
    observations = []
    for order in ordered:
        symbol = order["symbol"]
        if symbol in active or len(active) >= 4:
            skip(state, "capacity", order, now)
            track_entry(state, order, "capacity", feed, now)
            continue
        try:
            pos, status = assess_candidate(order, feed, now, clock)
        except DATA_ERRORS as exc:
            errors.append(f"{symbol} opening: {exc}")
            skip(state, "opening_error", order, now, type(exc).__name__)
            track_entry(state, order, "opening_error", feed, now)
            continue
        track_entry(state, order, status, feed, now)
        if status == "opened":
            if cap:
                cap.apply(pos)
            active[symbol] = pos
            record(state, "entry", pos, now, guide)
        else:
            skip(state, status, order, now)
            if watch_b and status == "grade_b":
                observations.append(pos)

    quarter = now//Q*Q
    panels = state["panels"]
    history = None
    new_panel = None
    expire(state, now, inclusive=False)
    if panel_due(state, now):
        started = clock()
        try:
            latest = feed.market(quarter)
            if latest["at"] != quarter:
                raise ValueError("Market cutoff mismatch")
            state.pop("panel_failure", None)
            panels[str(quarter)] = latest
            new_panel = latest
            if restart != "off" or surge != "off" or buy_flow != "off" or burst != "off":
                history = getattr(feed, "history", None)
            state["scan_ms"] = clock()-started
            state["queue"].extend(dict(s) for s in latest["sources"])
            if lite != "off" and "lite" in state:
                L.resolve(state["lite"], latest)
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
                orders, alerts, reasons = check_source(source, panels, feed, now, prealerts, clock)
                for row, reason, detail in reasons:
                    skip(state, reason, row, now, detail)
                    if reason == "oi_error":
                        errors.append(f"{row['symbol']} OI: {detail}")
                if clock() >= now+MINUTE:
                    for row in orders+alerts:
                        skip(state, "late_scan", row, now)
                    continue
                for row in alerts:
                    record(state, "warning", row, now)
                state["pending"].extend(orders)
            except DATA_ERRORS as exc:
                errors.append(f"{source['symbol']} watch: {exc}")
                skip(state, "watch_error", source, now, type(exc).__name__)
    if observations:
        last = state.setdefault("watch_b_last", {})
        # Optional B quotes share one time budget. Never hold up an A notification.
        busy = errors or state["outbox"] or state["pending"]
        deadline = 0 if busy else min(now+MINUTE-2000, clock()+1500)
        for row in watch_candidates(observations, active, last, now):
            if cap:
                cap.apply(row)
            if guide or cap:
                row["book"] = read_book(feed, row["symbol"], now, clock, deadline)
            record(state, "watch_b", row, now, guide)

    shared = None
    if (lite != "off" and not errors and not state["outbox"] and not feed.retry_after
            and L.due(state, now)):
        shared = lite_tick(state, feed, now, lite, clock)
    if restart != "off" and str(quarter) in panels:
        shared = restart_tick(state, feed, now, clock, history, shared, not errors and not state["outbox"])
    X.tick(state, now, extended, guide)
    C.tick(state, feed, now, clock, continuation, guide, new_panel, not errors)
    if not errors and (extended != "off" or continuation != "off"):
        settle_one(state, feed, now, clock)
    if shared is None:
        shared = {}
    S.tick(state, feed, now, clock, surge, history, shared, guide, not errors)
    BF.tick(state, feed, now, clock, buy_flow, history, shared, guide, not errors)
    BW.tick(state, feed, now, clock, burst, history, shared, guide, not errors, trend)
    if burst == "notify" and state["outbox"]:
        deadline = min(now+50_000, clock()+800)
        for event in state["outbox"]:
            if event["kind"] in (BW.KIND, *TW.KINDS) and event["at"] == now:
                BW.annotate_book(event, read_book(feed, event["symbol"], now, clock, deadline))
    expire(state, now, inclusive=True)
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
    linked = [e for e in events if "radar" in e]
    matches = [e for e in linked if "matched" in e["radar"].get("scans", {}).values()]
    return dict(timezone=ZONE.key, last_tick=state["last"], last_panel=panel.get("at"), symbols=panel.get("count"),
                last_tick_bjt=stamp(state["last"]) if state["last"] else None,
                last_panel_bjt=stamp(panel["at"]) if panel.get("at") else None,
                lite_radar=L.status(state, stamp), extended_retest=X.status(state),
                continuation_watch=C.status(state), surge_watch=S.status(state),
                buy_flow_watch=BF.status(state), burst_watch=BW.status(state),
                trend_watch=TW.status(state),
                restart_watch=W.status(state, stamp), risk_guide=state.get("risk_guide"),
                risk_cap=state.get("risk_cap"),
                radar_contexts=len(linked), radar_matches=len(matches),
                recent_radar=[dict(symbol=e["symbol"], kind=e["kind"], source_bjt=stamp(e["radar"]["signal_ts"]),
                                   relation=e["radar"]["relation"], scans=e["radar"].get("scans", {}))
                              for e in linked[-5:]],
                watch_b_enabled=state.get("watch_b_enabled", False),
                watch_b_output=sum(e["kind"] == "watch_b" for e in events),
                watch_b_suppressed=state.get("watch_b_suppressed", 0),
                watch_b_expired=state.get("watch_b_expired", 0),
                entry_timing=timing.timing_status(events),
                recent_entries=state.get("entry_checks", [])[-6:],
                recent_skips=state.get("skip_log", [])[-10:],
                expired_candidates=state.get("expired_candidates", 0),
                unresolved=[r["symbol"] for r in state.get("unresolved", [])],
                revised_opens=[r["symbol"] for r in state["positions"].values() if "opening_revision" in r],
                output_events=len(events), queued_events=len(state["outbox"]),
                last_output=events[-1].get("ready_ts") if events else None,
                scan_ms=state.get("scan_ms") if panel else None, candidates=len(state["queue"]), pending=len(state["pending"]),
                positions=list(state["positions"]), closed=len(trades), wins=sum(v > 0 for v in results),
                flat=results.count(0), losses=sum(v < 0 for v in results), total_R=sum(results),
                mean_R=sum(results)/len(results) if results else None,
                first_15m=sum(F.within(p, "race", 15) for p in trades),
                protected=sum(p["outcome"]["armed"] is not None for p in trades),
                skipped=state["skipped"], retry_after=state["retry_after"], errors=state.get("last_errors", []))
