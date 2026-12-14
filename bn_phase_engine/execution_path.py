"""纯 OHLC 撮合：连续已收盘路径、限价成交和保守的同根风控。"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple


CANDLE_MS = 900_000
SIDES = ("多", "空")
ENTRY_MODES = ("market", "limit")
Bar = Tuple[int, float, float, float, float]


@dataclass(frozen=True)
class ExecutionResult:
    gross_return: Optional[float] = None
    reason: str = "incomplete"
    fill_price: Optional[float] = None
    exit_price: Optional[float] = None
    fill_ts: Optional[int] = None
    exit_ts: Optional[int] = None
    fill_ts_min: Optional[int] = None
    fill_ts_max: Optional[int] = None
    exit_ts_min: Optional[int] = None
    exit_ts_max: Optional[int] = None
    marketable_limit: bool = False
    ambiguous_fill_bar: bool = False
    signal_bar_unobserved: bool = False


def _positive(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _timestamp(value) -> Optional[int]:
    try:
        number = int(value)
        valid = not isinstance(value, bool) and number >= 0 and number == float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if valid else None


def candle_index(candles: List[List[float]], start_ts: int, end_ts: int,
                 as_of_ts: Optional[int] = None, *, step_ms: int = CANDLE_MS) -> Tuple[Dict[int, Optional[Bar]], bool]:
    """按时间索引相关已收盘 K 线；冲突与坏 OHLC 保留为显式坏数据。"""
    indexed: Dict[int, Optional[Bar]] = {}
    if not isinstance(candles, (list, tuple)):
        return indexed, True
    for candle in candles:
        try:
            timestamp = _timestamp(candle[0])
        except (TypeError, IndexError, KeyError):
            timestamp = None
        if timestamp is None:
            return indexed, True
        if timestamp < start_ts or timestamp >= end_ts:
            continue
        if as_of_ts is not None and timestamp + step_ms > as_of_ts:
            continue
        if timestamp % step_ms:
            return indexed, True
        try:
            values = tuple(_positive(candle[index]) for index in range(1, 5))
        except (TypeError, IndexError, KeyError):
            values = (None,) * 4
        bar = None
        if all(value is not None for value in values):
            open_price, high, low, close = values
            if low <= min(open_price, close) <= max(open_price, close) <= high:
                bar = (timestamp, open_price, high, low, close)
        if timestamp in indexed and indexed[timestamp] != bar:
            bar = None
        indexed[timestamp] = bar
    return indexed, False


def _risk_exit(bar: Bar, side: str, stop: Optional[float], target: Optional[float],
               passive_intrabar: bool = False, *, step_ms: int = CANDLE_MS):
    timestamp, open_price, high, low, close = bar
    if not passive_intrabar:
        gap_stop = stop is not None and (open_price <= stop if side == "多" else open_price >= stop)
        gap_target = target is not None and (open_price >= target if side == "多" else open_price <= target)
        if gap_stop or gap_target:
            return open_price, "stop" if gap_stop else "tp", timestamp, timestamp
    hit_stop = stop is not None and (low <= stop if side == "多" else high >= stop)
    hit_target = target is not None and (high >= target if side == "多" else low <= target)
    if passive_intrabar:
        hit_target = hit_target and (close >= target if side == "多" else close <= target)
    if hit_stop:
        return stop, "stop", timestamp, timestamp + step_ms
    if hit_target:
        return target, "tp", timestamp, timestamp + step_ms
    return None


def simulate_levels_detailed(entry_price: Optional[float], entry_ts: int,
                             candles: List[List[float]], side: str,
                             stop_price: Optional[float] = None,
                             target_price: Optional[float] = None,
                             entry_mode: str = "market",
                             signal_entry_price: Optional[float] = None,
                             wait_candles: int = 16, horizon_candles: int = 16,
                             as_of_ts: Optional[int] = None) -> ExecutionResult:
    """已可成交限价按信号 last 代理成交，被动单按更优开盘或限价成交。

    从信号后下一根完整 15m 开始观察，无法复原信号当根剩余路径。
    被动单当根触止损必须处理；无法排序的止盈不假定发生在入场后。
    开盘成交当根计入持有窗口；盘中成交从当根收盘后计完整持有窗口。
    盘中成交/退出时间给出区间，供资金费判断，不伪造精确成交时间。
    """
    timestamp = _timestamp(entry_ts)
    if (side not in SIDES or entry_mode not in ENTRY_MODES or timestamp is None
            or isinstance(horizon_candles, bool) or not isinstance(horizon_candles, int)
            or isinstance(wait_candles, bool) or not isinstance(wait_candles, int)
            or min(wait_candles, horizon_candles) <= 0):
        return ExecutionResult(reason="invalid")
    if as_of_ts is not None:
        as_of_ts = _timestamp(as_of_ts)
        if as_of_ts is None:
            return ExecutionResult(reason="invalid")
    last_price = _positive(entry_price)
    limit_price = _positive(signal_entry_price)
    if last_price is None or (entry_mode == "limit" and limit_price is None):
        return ExecutionResult(reason="missing_entry")
    marketable = entry_mode == "limit" and (
        limit_price >= last_price if side == "多" else limit_price <= last_price)
    immediate = entry_mode == "market" or marketable
    planned_price = last_price if immediate else limit_price
    stop = _positive(stop_price)
    target = _positive(target_price)
    if ((stop_price is not None and stop is None)
            or (target_price is not None and target is None)):
        return ExecutionResult(reason="invalid_levels")
    if side == "多":
        invalid_levels = (stop is not None and stop >= planned_price
                          or target is not None and target <= planned_price)
    else:
        invalid_levels = (stop is not None and stop <= planned_price
                          or target is not None and target >= planned_price)
    if invalid_levels:
        return ExecutionResult(reason="invalid_levels")
    first_ts = (timestamp // CANDLE_MS + 1) * CANDLE_MS
    end_ts = first_ts + (wait_candles + horizon_candles) * CANDLE_MS
    indexed, invalid = candle_index(candles, first_ts, end_ts, as_of_ts)
    result = ExecutionResult(marketable_limit=marketable,
                             signal_bar_unobserved=immediate)
    if invalid:
        return replace(result, reason="invalid_candle")

    def get_bar(expected_ts):
        if as_of_ts is not None and expected_ts + CANDLE_MS > as_of_ts:
            return None, "incomplete"
        if expected_ts not in indexed:
            gap = any(available > expected_ts for available in indexed)
            gap = gap or (as_of_ts is not None and expected_ts + CANDLE_MS <= as_of_ts)
            return None, "data_gap" if gap else "incomplete"
        bar = indexed[expected_ts]
        return bar, "invalid_candle" if bar is None else ""

    def exit_result(exit_price, reason, earliest, latest):
        raw = (exit_price / result.fill_price - 1.0) * 100.0
        if not math.isfinite(raw):
            return replace(result, reason="invalid_return")
        return replace(result, gross_return=raw if side == "多" else -raw,
                       reason=reason, exit_price=exit_price, exit_ts=latest,
                       exit_ts_min=earliest, exit_ts_max=latest)

    if immediate:
        result = replace(result, fill_price=last_price, fill_ts=timestamp,
                         fill_ts_min=timestamp, fill_ts_max=timestamp)
        hold_start = first_ts
    else:
        hold_start = None
        for offset in range(wait_candles):
            expected_ts = first_ts + offset * CANDLE_MS
            bar, failure = get_bar(expected_ts)
            if failure:
                return replace(result, reason=failure)
            _, open_price, high, low, close = bar
            at_open = open_price <= limit_price if side == "多" else open_price >= limit_price
            touched = low <= limit_price if side == "多" else high >= limit_price
            if not touched:
                continue
            fill_price = open_price if at_open else limit_price
            fill_end = expected_ts if at_open else expected_ts + CANDLE_MS
            ambiguous = not at_open and target is not None and (
                high >= target if side == "多" else low <= target)
            result = replace(result, fill_price=fill_price, fill_ts=fill_end,
                             fill_ts_min=expected_ts, fill_ts_max=fill_end,
                             ambiguous_fill_bar=ambiguous)
            risk = _risk_exit(bar, side, stop, target, passive_intrabar=not at_open)
            if risk:
                return exit_result(*risk)
            hold_start = expected_ts if at_open else expected_ts + CANDLE_MS
            break
        if hold_start is None:
            return replace(result, reason="unfilled")

    for offset in range(horizon_candles):
        expected_ts = hold_start + offset * CANDLE_MS
        bar, failure = get_bar(expected_ts)
        if failure:
            return replace(result, reason=failure)
        risk = _risk_exit(bar, side, stop, target)
        if risk:
            return exit_result(*risk)
    close_ts = expected_ts + CANDLE_MS
    return exit_result(bar[4], "hold", close_ts, close_ts)


def simulate_levels(*args, **kwargs) -> Tuple[Optional[float], str]:
    """兼容旧调用的二元返回值；详细成交信息由 detailed 接口提供。"""
    result = simulate_levels_detailed(*args, **kwargs)
    return (None if result.gross_return is None else round(result.gross_return, 2),
            result.reason)
