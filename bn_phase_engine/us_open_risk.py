"""Closed-minute US signal references. No account state or order execution."""
from .us_open import ADDED, CHIPS

HORIZON = 60
LAST_MINUTE = 16 + HORIZON
SECTORS = {s: "半导体" for s in CHIPS}
SECTORS.update(ADDED)
SECTORS.update({s + "USDT": "大型科技与AI平台" for s in "AAPL AMZN GOOGL META MSFT".split()})
SECTORS.update({s + "USDT": "数字资产相关" for s in "COIN CRCL MSTR".split()})


def distance(bars, reference):
    """Four times the mean of five true ranges, divided by the reference price."""
    if len(bars) < 6 or any(not b.trades for b in bars[-5:]):
        return None
    ranges = [max(b.high, prev.close) - min(b.low, prev.close)
              for prev, b in zip(bars[-6:-1], bars[-5:])]
    return min(.06, max(.02, 4 * sum(ranges) / 5 / reference))


def price(watch, level):
    return watch["reference"] * (1 + watch["side"] * level / watch["notional"])


def start(alert, bars, minute, margin, step):
    reference = alert["close"]
    width = distance(bars, reference)
    if width is None:
        return None
    notional = margin * 5
    initial = round(-notional * width, 8)
    return dict(reference=reference, side=alert["side"], start=minute, through=minute,
                notional=notional, step=step, initial=initial,
                atr=dict(stop=initial, events=[]),
                lock20=dict(stop=initial, events=[]),
                ladder=dict(stop=-notional * .06, events=[]))


def active(watch):
    return any("end" not in watch[k] for k in ("atr", "ladder"))


def adjacent(symbol, watch, watches):
    """Other recent signals, including simultaneous confirmations, never real positions."""
    sector = SECTORS.get(symbol)
    if not sector:
        return []
    return sorted(s for s, w in watches.items()
                  if s != symbol and SECTORS.get(s) == sector and w["side"] == watch["side"]
                  and 0 <= watch["start"] - w["start"] <= 10 and "end" not in w["atr"])


def _update(watch, key, minute, bar, width):
    track = watch[key]
    age = minute - watch["start"]
    old = track["stop"]
    new = old
    reason = None
    if bar.trades:
        def cash(p):
            return round((p / watch["reference"] - 1) * watch["side"] * watch["notional"], 8)

        high, low = sorted((cash(bar.high), cash(bar.low)), reverse=True)
        close = cash(bar.close)
        # We cannot order intrabar highs and lows. Check only the previously
        # active stop against this bar's extremes, never a newly inferred stop.
        if low <= old:
            reason = "触及原线"
        elif close >= 100:
            new = max(old, 50)
        elif key == "lock20" and close >= 50:
            new = max(old, 20)
        elif close >= 25:
            new = max(old, 10)
        elif high >= 25:
            new = max(old, 5)
        elif key in ("atr", "lock20") and width is not None:
            candidate = round(-watch["notional"] * width, 8)
            if candidate - old >= watch["step"]:
                new = max(old, candidate)
        elif key == "ladder" and age >= 5:
            new = max(old, -watch["notional"] * (.02 if age >= 15 else .03))
        if new > old and close <= new:
            reason = "收盘已越过新线"
    if age >= HORIZON and reason is None:
        reason = "跟踪到期"
        new = old
    if new == old and reason is None:
        return
    if reason:
        track["end"] = minute
        # Compare exits on the same confirmation reference. Gaps fill at the
        # worse open, a line crossed when raised exits at that close.
        track["result_u"] = (min(old, cash(bar.op)) if reason == "触及原线"
                             else close if bar.trades else None)
    track["stop"] = new
    track["events"].append(dict(minute=minute, stop=new, price=price(watch, new),
                                close=bar.close if bar.trades else None,
                                reason=reason or ("盈利保护" if new >= 0 else "收紧")))


def advance(watch, bars):
    """Catch up missed minutes once, recording historical changes without replaying messages."""
    before = watch["through"]
    atr = watch["atr"]
    count = len(atr["events"])
    end = min(len(bars), watch["start"] + HORIZON)
    for minute in range(before + 1, end + 1):
        width = distance(bars[minute-6:minute], watch["reference"])
        # The shadow can only be tighter than ATR. Old ledgers have no shadow.
        for key in ("atr", "ladder", "lock20"):
            if key in watch and "end" not in watch[key]:
                _update(watch, key, minute, bars[minute-1], width)
        watch["through"] = minute
        if not active(watch):
            break
    if len(atr["events"]) == count:
        return None
    # Never send an old action after a gap. If the ATR reference is still
    # active, show its current level once, even if the last change was earlier.
    last = atr["events"][-1]
    if last["minute"] == len(bars):
        return last
    if "end" in atr:
        return dict(last, reason=f"补记开盘第{last['minute']}分钟{last['reason']}")
    current = bars[-1]
    return dict(last, minute=len(bars), reason="恢复跟踪",
                close=current.close if current.trades else None)
