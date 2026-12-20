"""Local signal timing. No extra market requests, no delivery acknowledgements."""
from math import ceil

from beijing import stamp
from first_move import MINUTE

MAX_QUOTE_AGE = 10_000
CLOCK_SKEW = 2_000


def fresh_quote(at, seen, quote_ts):
    return quote_ts >= at and -CLOCK_SKEW <= seen-quote_ts <= MAX_QUOTE_AGE


def quote_text(ref, structure=None):
    if not ref:
        return "无新鲜盘口，偏离未知"
    is_long = ref["side"] == "ask"
    side = "卖一" if is_long else "买一"
    move = ref["directional_pct"]
    caution = ""
    if structure is not None and (ref["price"] <= structure if is_long else ref["price"] >= structure):
        caution = " · 报价已到或越过结构失效位"
    elif round(move, 10) >= 1:
        caution = " · ≥1%，留意追价"
    elif round(move, 2) > 0:
        caution = " · 顺向，留意追价"
    return (f"{stamp(ref['time'], seconds=True)} {side} {ref['price']:.9g}"
            f" · 顺向偏离 {move:+.2f}%{caution}")


def annotate_output(item, ready):
    """Render after queueing and expiry checks, immediately before local stdout."""
    if item["kind"] not in ("entry", "watch_b"):
        return
    at = item["at"]
    info = item.get("timing")
    late = ready >= at+MINUTE
    title, _, body = item["text"].partition("\n")
    lines = [title]
    if late:
        lines.append("⚠ 已跨首价分钟，仅补记模拟事件，请重新核对行情")
    if not info:
        # Pre-upgrade outbox entries may include an old, pre-rendered quote.
        lines.append("旧版队列记录 · 原行情仅作历史参考")
        body = "\n".join(line for line in body.splitlines() if " · 较首价 " not in line)
    else:
        decision, observed = item["decision_ts"], info["observed_ts"]
        info.update(open_delay_ms=observed-at, queue_ms=ready-observed,
                    since_confirmation_ms=ready-decision, late=late)
        ordered = decision <= at <= observed <= ready
        if ordered:
            lines.append(f"首价分钟 {stamp(at, seconds=True)} · 采集 +{(observed-at)/1000:.1f}秒"
                         f" · 输出 +{(ready-at)/1000:.1f}秒 · 距确认 {(ready-decision)/1000:.1f}秒")
        else:
            lines.append("本机时钟异常，延迟未知")
        ref = item.get("drift")
        if ref and ordered and not late and fresh_quote(at, ready, ref["time"]):
            info["quote_status"] = "fresh"
            lines.append(quote_text(ref, item["invalidation"]))
        elif ref:
            info["quote_status"] = "stale"
            lines.append("盘口已过期或时间异常，偏离未知")
        elif "drift" in item:
            info["quote_status"] = "unavailable"
            lines.append(quote_text(None))
        else:
            info["quote_status"] = "disabled"
            lines.append("未启用盘口，偏离未知")
    item["text"] = "\n".join(lines + [body]).rstrip()


def timing_status(events):
    """Nearest-rank delays of the most recent 100 timed A/B outputs."""
    sample = []
    for event in reversed(events):
        if event["kind"] in ("entry", "watch_b") and "queue_ms" in event.get("timing", {}):
            sample.append(event)
            if len(sample) == 100:
                break
    recent = []
    delays = []
    for e in sample:
        t = e["timing"]
        if e["decision_ts"] <= e["at"] <= t["observed_ts"] <= e["ready_ts"]:
            delays.append(e["ready_delay_ms"])
        if len(recent) < 6:
            recent.append(dict(symbol=e["symbol"], kind=e["kind"],
                               decision_bjt=stamp(e["decision_ts"], seconds=True),
                               opening_bjt=stamp(e["at"], seconds=True),
                               output_bjt=stamp(e["ready_ts"], seconds=True),
                               output_delay_ms=e["ready_delay_ms"],
                               directional_pct=e["drift"]["directional_pct"] if t["quote_status"] == "fresh" else None,
                               **t))
    delays.sort()
    return dict(timed=len(sample), valid_delays=len(delays),
                p50_ms=delays[ceil(.50*len(delays))-1] if delays else None,
                p95_ms=delays[ceil(.95*len(delays))-1] if delays else None,
                late=sum(e["timing"]["late"] for e in sample), recent=recent)
