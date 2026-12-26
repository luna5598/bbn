"""Shared, closed-bar ranking for independent Beijing-day observation pools."""
from decimal import Decimal
from math import isclose

from beijing import DAY, stamp
from first_move import FIVE, LIQUID, Q, historical_identity


def count(info, key):
    info[key] = info.get(key, 0)+1


def log(info, at, symbol, reason):
    count(info, reason)
    info.setdefault("recent", []).append(dict(at=at, time_bjt=stamp(at), symbol=symbol, reason=reason))
    del info["recent"][:-20]


def reached(price, opening, factor):
    """Compare decimal exchange prices exactly near a binary rounding boundary."""
    threshold = opening*factor
    if not isclose(price, threshold, rel_tol=1e-14):
        return price >= threshold
    return Decimal(str(price)) >= Decimal(str(opening))*Decimal(str(factor))


def panel_hits(history, slots, through, day, quarter, factor):
    """Find first qualifying closes since the watermark. None means unprovable rank."""
    pool, hits = {}, []
    for symbol, (listed, bars) in history.items():
        if (listed > day or symbol in slots or not historical_identity(symbol, day)["allowed"]
                or len(bars) < 288 or bars[0][0] > day):
            continue
        opening = None
        for i in range(len(bars)-(quarter-day)//FIVE, len(bars)):
            b = bars[i]
            if b[7] <= 0:
                continue
            opening = opening or b[1]
            if reached(b[2], opening, 1.2):
                break
            at = int(b[0])+FIVE
            if at <= through or not reached(b[4], opening, factor):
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
    return pool, hits


def partial_hits(pool, bars, factor):
    """Replay the entire partial quarter to account for a missed +5 minute tick."""
    hits = []
    for symbol, opening in list(pool.items()):
        for b in bars[symbol]:
            if b[7] <= 0:
                continue
            opening = opening or b[1]
            if reached(b[2], opening, 1.2):
                del pool[symbol]
                break
            if reached(b[4], opening, factor):
                hits.append((int(b[0])+FIVE, symbol, opening, b[4]))
                del pool[symbol]
                break
    return hits


def partial_bars(symbols, feed, now, clock, shared, deadline):
    quarter = now//Q*Q
    n = (now-quarter)//FIVE
    data = dict(shared or {})
    missing = sorted(symbols-data.keys())
    if missing and not feed.retry_after and clock() < deadline:
        data.update(feed.lite_bars(missing, now, n, deadline))

    def valid(bars):
        return len(bars) == n and all(b[0] == quarter+i*FIVE and b[6]+1 == b[0]+FIVE
                                      for i, b in enumerate(bars))

    # Zero disables optional I/O while the primary strategy is busy. Complete
    # shared bars may still be ranked within the original freshness window.
    valid_until = now+50_000 if deadline == 0 else deadline
    if not all(valid(data.get(s, ())) for s in symbols) or clock() >= valid_until:
        raise ValueError("Incomplete or late daily move batch")
    return data
