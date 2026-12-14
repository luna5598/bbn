"""Next-bar-open execution with causal close-based trailing stops."""
from dataclasses import replace
import math

from execution_path import (CANDLE_MS, ExecutionResult, SIDES, _positive, _timestamp,
                            _risk_exit, candle_index)


def simulate_next_open(signal_ts, candles, side, stop_distance,
                       target_price=None, trail_distance=None, horizon_candles=288,
                       min_reward_fraction=0., as_of_ts=None, *, step_ms=CANDLE_MS):
    """Enter at the first full candle OPEN at/after the decision boundary.

    Trailing stops use completed CLOSES only and activate next candle.
    The target is fixed at decision time. An open beyond/too near the target
    cancels the conditional entry; future high/low/close never decides entry.
    """
    timestamp = _timestamp(signal_ts)
    distance = _positive(stop_distance)
    trail = _positive(trail_distance)
    target = _positive(target_price)
    if (type(step_ms) is not int or step_ms <= 0
            or timestamp is None or timestamp % step_ms or side not in SIDES
            or distance is None or target_price is not None and target is None
            or trail_distance is not None and trail is None
            or isinstance(horizon_candles, bool) or not isinstance(horizon_candles, int)
            or horizon_candles < 1 or not math.isfinite(min_reward_fraction)
            or min_reward_fraction < 0):
        return ExecutionResult(reason="invalid")
    if as_of_ts is not None:
        as_of_ts = _timestamp(as_of_ts)
        if as_of_ts is None:
            return ExecutionResult(reason="invalid")
    end = timestamp + horizon_candles * step_ms
    indexed, invalid = candle_index(candles, timestamp, end, as_of_ts, step_ms=step_ms)
    if invalid:
        return ExecutionResult(reason="invalid_candle")
    result = ExecutionResult()
    best = stop = initial_stop = None
    for offset in range(horizon_candles):
        current_ts = timestamp + offset * step_ms
        if as_of_ts is not None and current_ts + step_ms > as_of_ts:
            return replace(result, reason="incomplete")
        if current_ts not in indexed:
            matured = as_of_ts is not None and current_ts + step_ms <= as_of_ts
            future = any(t > current_ts for t in indexed)
            return replace(result, reason="data_gap" if matured or future else "incomplete")
        bar = indexed[current_ts]
        if bar is None:
            return replace(result, reason="invalid_candle")
        if offset == 0:
            fill = bar[1]
            stop = fill - distance if side == "多" else fill + distance
            initial_stop=stop
            if stop <= 0:
                return replace(result, reason="invalid_levels")
            if target is not None:
                reward = (target-fill) if side == "多" else (fill-target)
                if reward <= 0 or reward/fill < min_reward_fraction:
                    return replace(result, reason="gap_invalid_target")
            result = replace(result, fill_price=fill, fill_ts=timestamp,
                             fill_ts_min=timestamp, fill_ts_max=timestamp)
            best = fill
        risk = _risk_exit(bar, side, stop, target, step_ms=step_ms)
        if risk:
            price, reason, earliest, latest = risk
            if reason=="stop" and stop!=initial_stop:
                reason="trailing_stop"
        elif offset == horizon_candles-1:
            price, reason = bar[4], "hold"
            earliest = latest = current_ts+step_ms
        else:
            if trail is not None:
                best = max(best, bar[4]) if side == "多" else min(best, bar[4])
                stop = max(stop,best-trail) if side == "多" else min(stop,best+trail)
            continue
        gross = (price/result.fill_price-1)*100*(1 if side == "多" else -1)
        return replace(result,gross_return=gross,exit_price=price,reason=reason,
                       exit_ts=latest,exit_ts_min=earliest,exit_ts_max=latest)
    raise AssertionError("unreachable")
