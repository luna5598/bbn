"""Closed-bar entry experiments. Decisions are independent of simulated fills."""
from dataclasses import asdict

from baseline_execution import simulate_next_open
from instrument_identity import historical_identity
from market_activity import HOUR as H, QUARTER as Q

FIVE = Q // 3
MINUTE = 60_000
WINDOWS = (15, 30, 60)
ROUTES = ("retest", "continuation", "reversal")
POINTS = {"多": ("二买", "三买"), "空": ("二卖", "三卖")}
OPPOSITE = {"多": "空", "空": "多"}
HOLD = 6 * H


def structural_side(point, direction, ts, close, seen):
    """Consume a structural endpoint once, even if hourly agreement fails."""
    side, endpoint = point.side, point.structure_ts
    if point.signal not in POINTS.get(side, ()) or endpoint is None:
        return None
    if endpoint >= ts:
        raise ValueError("Structural point is not closed")
    if endpoint <= seen.get(side, -1):
        return None
    seen[side] = endpoint
    if ts - endpoint > 3 * H or point.stop is None or point.stop <= 0:
        return None
    if side == "多" and direction == "up" and point.stop < close:
        return side
    if side == "空" and direction == "down" and point.stop > close:
        return side
    return None


def confirmations(source, five, asof):
    """Compare fixed waits on one frozen breakout. five is keyed by open time."""
    ts, side, level = source["signal_ts"], source["side"], source["level"]
    if ts > asof or ts % Q or side not in OPPOSITE:
        raise ValueError("Invalid source clock or side")
    long = side == "多"
    sign = 1 if long else -1
    paths = {"direct": ("confirmed", ts)}
    touch = None
    outside = 0
    for opened in range(ts, min(ts + H, asof - FIVE + 1), FIVE):
        bar = five.get(opened)
        now = opened + FIVE
        if not bar or bar[0] != opened or bar[6] != now - 1:
            raise ValueError(f"Missing closed 5m bar at {opened}")
        distance = sign * (bar[4] - level)
        if distance <= 0:
            paths.setdefault("retest", ("invalidated", now))
            paths.setdefault("continuation", ("invalidated", now))
            if distance < 0:
                paths["reversal"] = ("confirmed", now)
                break
            continue
        outside += 1
        if outside >= 2:
            paths.setdefault("continuation", ("confirmed", now))
        if touch is None:
            tested = bar[3] <= level if long else bar[2] >= level
            if tested and bar[7] < source["impulse_quote_per_5m"]:
                touch = bar[2] if long else bar[3]
        elif sign * (bar[4] - touch) > 0:
            paths.setdefault("retest", ("confirmed", now))

    result = []
    for route, wait in [("direct", 0)] + [(r, w) for r in ROUTES for w in WINDOWS]:
        deadline = ts + wait * MINUTE
        state, at = paths.get(route, (None, None))
        if at is None or at > deadline:
            state, at = ("expired", deadline) if asof >= deadline else ("watch", ts)
        result.append({**source, "route": route, "wait_min": wait, "status": state,
                       "source_side": side, "side": OPPOSITE[side] if route == "reversal" else side,
                       "status_ts": at, "decision_ts": at if state == "confirmed" else None})
    return result


def execute(row, five, atr, asof):
    """Delay one full 5m bar. No early wins/losses from a right-censored path."""
    decision = row["decision_ts"]
    entry = decision + FIVE
    end = entry + HOLD
    if end > asof:
        return None, "immature"
    if not atr or atr <= 0:
        return None, "missing_atr"
    identity = historical_identity(row["symbol"], entry)
    boundary = identity.get("next_announced_boundary")
    if not identity["allowed"] or (boundary and boundary["settlement_ts"] < end):
        return None, "identity_blocked"
    # A zero-turnover candle can carry a stale close as its open. Check this
    # only when scoring the fill, never when selecting or confirming signals.
    if five[entry][7] == 0:
        return None, "no_entry_volume"
    path = [five[t] for t in range(entry, end, FIVE)]
    result = simulate_next_open(entry, path, row["side"], 2 * atr, trail_distance=3 * atr,
                                horizon_candles=len(path), as_of_ts=asof, step_ms=FIVE)
    if result.reason == "invalid_levels":
        return None, "invalid_levels"
    if result.gross_return is None:
        raise ValueError(f"Unresolved 5m path for {row['symbol']}: {result.reason}")
    return {**row, "entry_ts": entry, "stop_distance": 2 * atr, "trail_distance": 3 * atr,
            "execution": asdict(result)}, "evaluated"
