"""4小时妖币生命周期观察与无未来函数回放。"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, Iterable, List, Optional, Tuple


REVISION = "meme_lifecycle_4h_replay_v2"
HOUR = 3_600_000
FOUR_HOURS = 4 * HOUR
FOUR_HOUR_COUNT = 4

PHASE_LABELS = {
    "base": "底部缩量整理",
    "launch": "首次放量启动",
    "washout": "启动后深度洗盘",
    "markup": "主升段缩量",
    "top_risk": "顶部插针风险",
    "crash_rebound": "崩盘后巨量反弹",
    "breakdown": "结构破坏下行",
    "unknown": "阶段不明",
    "insufficient": "数据不足",
}

REPORTABLE_PHASES = frozenset(PHASE_LABELS) - {"unknown", "insufficient"}

DEFAULT_TH: Dict[str, Any] = {
    "lifecycle_base_bars": 18,
    "lifecycle_volume_baseline_bars": 24,
    "lifecycle_base_max_range_pct": 0.35,
    "lifecycle_base_volume_ratio_max": 0.80,
    "lifecycle_launch_volume_ratio": 3.0,
    "lifecycle_launch_breakout_pct": 0.01,
    "lifecycle_launch_recent_bars": 1,
    "lifecycle_launch_cooldown_bars": 12,
    "lifecycle_washout_drawdown_pct": 0.30,
    "lifecycle_crash_drawdown_pct": 0.50,
    "lifecycle_rebound_volume_ratio": 2.0,
    "lifecycle_rebound_return_pct": 0.08,
    "lifecycle_rebound_reclaim_ratio": 0.75,
    "lifecycle_crash_lookback_bars": 36,
    "lifecycle_top_wick_ratio": 0.45,
    "lifecycle_top_near_peak_ratio": 0.80,
    "lifecycle_markup_volume_decay": 0.75,
    "lifecycle_markup_lookback_bars": 6,
    "lifecycle_ma_fast_bars": 25,
    "lifecycle_ma_slow_bars": 99,
    "lifecycle_replay_horizons_hours": (12, 24, 72),
    "lifecycle_replay_min_samples": 20,
    "lifecycle_replay_min_symbols": 5,
    "lifecycle_replay_event_cooldown_hours": 24,
}


def _number(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _value(th: Dict[str, Any], key: str) -> Any:
    return th.get(key, DEFAULT_TH[key])


def _valid_hour(raw: Any, as_of_ts: Optional[int]) -> Optional[Tuple[int, float, float, float, float, Optional[float]]]:
    try:
        timestamp = int(raw[0])
        if timestamp < 0 or timestamp % HOUR:
            return None
        if as_of_ts is not None and timestamp + HOUR > as_of_ts:
            return None
        prices = [_number(value) for value in raw[1:5]]
        if any(value is None or value <= 0 for value in prices):
            return None
        if prices[2] > min(prices[0], prices[3]) or prices[1] < max(prices[0], prices[3]):
            return None
        volume = _number(raw[5]) if len(raw) > 5 and raw[5] is not None else None
        if volume is not None and volume < 0:
            return None
        return timestamp, prices[0], prices[1], prices[2], prices[3], volume
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def aggregate_4h(klines_1h: Iterable[List[Any]],
                 as_of_ts: Optional[int] = None) -> List[List[Optional[float]]]:
    """把连续的已收盘1小时K线聚合成4小时K线，不填补缺口。"""
    hourly: Dict[int, Tuple[int, float, float, float, float, Optional[float]]] = {}
    for raw in klines_1h or []:
        bar = _valid_hour(raw, as_of_ts)
        if bar is not None:
            hourly[bar[0]] = bar

    output: List[List[Optional[float]]] = []
    for start in sorted(hourly):
        if start % FOUR_HOURS:
            continue
        parts = [hourly.get(start + offset * HOUR) for offset in range(4)]
        if any(part is None for part in parts):
            continue
        first, second, third, fourth = parts
        volumes = [part[5] for part in parts]
        volume = sum(volumes) if all(value is not None for value in volumes) else None
        output.append([start, first[1], max(part[2] for part in parts),
                       min(part[3] for part in parts), fourth[4], volume])
    return output


def _continuous(bars: List[List[Any]]) -> bool:
    return all(right[0] - left[0] == FOUR_HOURS for left, right in zip(bars, bars[1:]))


def _median(values: Iterable[Optional[float]]) -> Optional[float]:
    valid = [value for value in values if value is not None]
    return statistics.median(valid) if valid else None


def _moving_average(bars: List[List[Any]], count: int) -> Optional[float]:
    if count < 1 or len(bars) < count or not _continuous(bars[-count:]):
        return None
    closes = [_number(bar[4]) for bar in bars[-count:]]
    return sum(closes) / count if all(value is not None for value in closes) else None


def _volume_ratio(bars: List[List[Any]], index: int, count: int) -> Optional[float]:
    if index < count or count < 1:
        return None
    sample = bars[index - count:index]
    if not _continuous(sample):
        return None
    current = _number(bars[index][5])
    baseline = _median(_number(bar[5]) for bar in sample)
    if current is None or baseline is None or baseline <= 0:
        return None
    return current / baseline


def _upper_wick_ratio(bar: List[Any]) -> Optional[float]:
    high, low = _number(bar[2]), _number(bar[3])
    open_price, close = _number(bar[1]), _number(bar[4])
    if None in (high, low, open_price, close) or high <= low:
        return None
    return (high - max(open_price, close)) / (high - low)


def _base_candidate(bars: List[List[Any]], end_index: int,
                    th: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    base_bars = int(_value(th, "lifecycle_base_bars"))
    baseline_bars = int(_value(th, "lifecycle_volume_baseline_bars"))
    start_index = end_index - base_bars
    baseline_start = start_index - baseline_bars
    if baseline_start < 0:
        return None
    base = bars[start_index:end_index]
    baseline = bars[baseline_start:start_index]
    if len(base) != base_bars or len(baseline) != baseline_bars:
        return None
    if not _continuous(base) or not _continuous(baseline):
        return None
    base_volumes = [_number(bar[5]) for bar in base]
    old_volumes = [_number(bar[5]) for bar in baseline]
    base_volume = _median(base_volumes)
    old_volume = _median(old_volumes)
    if base_volume is None or old_volume is None or old_volume <= 0:
        return None
    low = min(bar[3] for bar in base)
    high = max(bar[2] for bar in base)
    if low <= 0 or (high / low - 1) > float(_value(th, "lifecycle_base_max_range_pct")):
        return None
    volume_ratio = base_volume / old_volume
    if volume_ratio > float(_value(th, "lifecycle_base_volume_ratio_max")):
        return None
    return {
        "start_index": start_index,
        "start_ts": base[0][0],
        "low": low,
        "high": high,
        "base_volume_ratio": volume_ratio,
        "duration_hours": base_bars * 4,
    }


def _launches(bars: List[List[Any]], th: Dict[str, Any]) -> List[Dict[str, Any]]:
    base_bars = int(_value(th, "lifecycle_base_bars"))
    baseline_bars = int(_value(th, "lifecycle_volume_baseline_bars"))
    launches = []
    minimum_index = base_bars + baseline_bars
    cooldown = int(_value(th, "lifecycle_launch_cooldown_bars"))
    for index in range(minimum_index, len(bars)):
        base = _base_candidate(bars, index, th)
        if base is None:
            continue
        volume_ratio = _volume_ratio(bars, index, baseline_bars)
        close = _number(bars[index][4])
        if volume_ratio is None or close is None:
            continue
        if volume_ratio < float(_value(th, "lifecycle_launch_volume_ratio")):
            continue
        if close < base["high"] * (1 + float(_value(th, "lifecycle_launch_breakout_pct"))):
            continue
        if launches and index - launches[-1]["index"] < cooldown:
            continue
        launches.append({**base, "index": index, "ts": bars[index][0],
                         "launch_volume_ratio": volume_ratio, "price": close})
    return launches


def _insufficient(reason: str, bars: Optional[List[List[Any]]] = None) -> Dict[str, Any]:
    return {
        "revision": REVISION,
        "phase_code": "insufficient",
        "phase": PHASE_LABELS["insufficient"],
        "status": "insufficient",
        "reason": reason,
        "history_bars": len(bars or []),
        "replay": None,
    }


def detect_lifecycle_4h(bars: List[List[Any]], th: Dict[str, Any],
                        launch_events: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """只使用传入时点以前的4小时K线判断当前生命周期。"""
    minimum = (int(_value(th, "lifecycle_base_bars"))
               + int(_value(th, "lifecycle_volume_baseline_bars")) + 1)
    if len(bars) < minimum:
        return _insufficient("4h历史不足", bars)
    if not _continuous(bars):
        return _insufficient("4h存在断档", bars)
    if any(len(bar) < 6 or _number(bar[5]) is None for bar in bars):
        return _insufficient("4h成交量历史不足", bars)

    current = bars[-1]
    close = _number(current[4])
    current_volume_ratio = _volume_ratio(
        bars, len(bars) - 1, int(_value(th, "lifecycle_volume_baseline_bars")))
    moving_fast = _moving_average(bars, int(_value(th, "lifecycle_ma_fast_bars")))
    moving_slow = _moving_average(bars, int(_value(th, "lifecycle_ma_slow_bars")))
    launches = _launches(bars, th) if launch_events is None else launch_events
    launch = launches[-1] if launches else None
    if launch is None:
        base = _base_candidate(bars, len(bars), th)
        if base is None:
            return {
                "revision": REVISION, "phase_code": "unknown", "phase": PHASE_LABELS["unknown"],
                "status": "observed", "reason": "尚未发现符合条件的首次放量启动",
                "history_bars": len(bars), "replay": None,
            }
        return {
            "revision": REVISION, "phase_code": "base", "phase": PHASE_LABELS["base"],
            "status": "observed", "reason": "价格收敛且成交量低于前期基线",
            "history_bars": len(bars), "phase_start_ts": base["start_ts"],
            "launch_ts": None, "duration_hours": base["duration_hours"],
            "base_low": base["low"], "base_high": base["high"],
            "base_volume_ratio": base["base_volume_ratio"],
            "current_volume_ratio": current_volume_ratio,
            "ma25": moving_fast, "ma99": moving_slow, "replay": None,
        }

    post_launch = bars[launch["index"]:]
    peak_high = max(bar[2] for bar in post_launch)
    peak_index = max(range(launch["index"], len(bars)), key=lambda index: bars[index][2])
    drawdown = max(0.0, 1 - close / peak_high) if peak_high > 0 else None
    # Close-to-close drawdown preserves chronology and avoids unknown intrabar order.
    running_peak = post_launch[0][4]
    maximum_drawdown = 0.0
    for bar in post_launch:
        running_peak = max(running_peak, bar[4])
        maximum_drawdown = max(maximum_drawdown, 1 - bar[4] / running_peak)
    launch_volume = _number(bars[launch["index"]][5])
    recent_count = int(_value(th, "lifecycle_markup_lookback_bars"))
    recent = bars[max(launch["index"], len(bars) - recent_count):]
    recent_start = _number(recent[0][4]) if recent else None
    recent_return = close / recent_start - 1 if recent_start and recent_start > 0 else None
    current_wick = _upper_wick_ratio(current)
    launch_age_hours = (current[0] - launch["ts"]) // HOUR + 4
    current_vs_launch = (_number(current[5]) / launch_volume
                         if launch_volume and launch_volume > 0 and _number(current[5]) is not None else None)
    local_start = max(launch["index"], len(bars) - int(_value(th, "lifecycle_crash_lookback_bars")))
    local_peak = max(bar[2] for bar in bars[local_start:])
    local_drop = max(0.0, 1 - close / local_peak) if local_peak > 0 else None
    previous_close = _number(bars[-2][4])
    last_return = close / previous_close - 1 if previous_close and previous_close > 0 else None
    phase_code = "markup"
    reason = "价格仍高于启动整理区，成交量低于启动量"
    phase_start_ts = launch["ts"]
    risk = ""

    if len(bars) - 1 - launch["index"] <= int(_value(th, "lifecycle_launch_recent_bars")):
        phase_code = "launch"
        reason = "整理后首次放量并收盘突破整理上沿"
        phase_start_ts = launch["ts"]
    elif (local_drop is not None and local_drop >= float(_value(th, "lifecycle_crash_drawdown_pct"))
          and last_return is not None and last_return >= float(_value(th, "lifecycle_rebound_return_pct"))
          and current_volume_ratio is not None
          and current_volume_ratio >= float(_value(th, "lifecycle_rebound_volume_ratio"))
          and close < local_peak * float(_value(th, "lifecycle_rebound_reclaim_ratio"))):
        phase_code = "crash_rebound"
        reason = "大幅回撤后放量反弹，但尚未收复前高区域"
        phase_start_ts = current[0]
        risk = "反弹不等于二次启动"
    elif (drawdown is not None and drawdown >= float(_value(th, "lifecycle_crash_drawdown_pct"))
          and ((moving_slow is not None and close < moving_slow)
               or (last_return is not None and last_return < 0))):
        phase_code = "breakdown"
        reason = "启动后回撤扩大，价格仍处于高周期弱势"
        phase_start_ts = bars[peak_index][0]
        risk = "不抄底，等待结构重新确认"
    elif (current_wick is not None
          and current_wick >= float(_value(th, "lifecycle_top_wick_ratio"))
          and close >= peak_high * float(_value(th, "lifecycle_top_near_peak_ratio"))):
        phase_code = "top_risk"
        reason = "4h长上影且价格仍接近启动后峰值"
        phase_start_ts = current[0]
        risk = "不因缩量追空，优先收紧跟踪止损"
    elif (drawdown is not None
          and drawdown >= float(_value(th, "lifecycle_washout_drawdown_pct"))):
        phase_code = "washout"
        reason = "启动后出现显著回撤，尚未满足崩盘后反弹条件"
        phase_start_ts = launch["ts"]
        risk = "深洗不等于趋势结束，也不宜直接追空"
    elif (recent_return is not None and recent_return > 0
          and close > launch["high"]
          and current_vs_launch is not None
          and current_vs_launch <= float(_value(th, "lifecycle_markup_volume_decay"))):
        phase_code = "markup"
        reason = "价格延续上行，但当前成交量低于首次启动量"
        phase_start_ts = launch["ts"]
    else:
        phase_code = "markup"
        reason = "启动后趋势延续，尚无顶部或崩盘确认"
        phase_start_ts = launch["ts"]

    return {
        "revision": REVISION, "phase_code": phase_code,
        "phase": PHASE_LABELS[phase_code], "status": "observed",
        "reason": reason, "risk": risk, "history_bars": len(bars),
        "phase_start_ts": phase_start_ts, "launch_ts": launch["ts"],
        "launch_age_hours": launch_age_hours,
        "duration_hours": launch_age_hours,
        "base_low": launch["low"], "base_high": launch["high"],
        "base_volume_ratio": launch["base_volume_ratio"],
        "launch_volume_ratio": launch["launch_volume_ratio"],
        "current_volume_ratio": current_volume_ratio,
        "current_vs_launch_volume": current_vs_launch,
        "peak_high": peak_high, "peak_ts": bars[peak_index][0],
        "drawdown_pct": drawdown * 100 if drawdown is not None else None,
        "maximum_drawdown_pct": maximum_drawdown * 100,
        "maximum_drawdown_basis": "close_to_close",
        "upper_wick_ratio": current_wick,
        "last_return_pct": last_return * 100 if last_return is not None else None,
        "ma25": moving_fast, "ma99": moving_slow,
        "close_vs_ma25_pct": ((close / moving_fast - 1) * 100
                               if close and moving_fast else None),
        "close_vs_ma99_pct": ((close / moving_slow - 1) * 100
                               if close and moving_slow else None),
        "replay": None,
    }


def detect_lifecycle(klines_1h: List[List[Any]], th: Dict[str, Any],
                     as_of_ts: Optional[int] = None) -> Dict[str, Any]:
    bars = aggregate_4h(klines_1h, as_of_ts=as_of_ts)
    if as_of_ts is not None and bars:
        age = as_of_ts - (bars[-1][0] + FOUR_HOURS)
        if age < 0 or age >= FOUR_HOURS:
            return _insufficient("最新4h数据陈旧", bars)
    return detect_lifecycle_4h(bars, th)


def _future_outcome(bars: List[List[Any]], origin: int, horizon_bars: int) -> Optional[Dict[str, float]]:
    future = bars[origin + 1:origin + horizon_bars + 1]
    if len(future) != horizon_bars or not _continuous([bars[origin]] + future):
        return None
    entry = _number(bars[origin][4])
    if entry is None or entry <= 0:
        return None
    final_close = _number(future[-1][4])
    if final_close is None:
        return None
    return {
        "final_return_pct": (final_close / entry - 1) * 100,
        "max_runup_pct": (max(bar[2] for bar in future) / entry - 1) * 100,
        "max_drawdown_pct": (min(bar[3] for bar in future) / entry - 1) * 100,
    }


def _summary(outcomes: List[Dict[str, float]], symbols: set,
             phase: str, horizon: int, th: Dict[str, Any]) -> Dict[str, Any]:
    count = len(outcomes)
    final_returns = [item["final_return_pct"] for item in outcomes]
    positive = sum(value > 0 for value in final_returns)
    return {
        "phase": phase, "horizon_hours": horizon, "sample_count": count,
        "symbol_count": len(symbols),
        "status": ("historical_frequency" if count >= int(_value(th, "lifecycle_replay_min_samples"))
                   and len(symbols) >= int(_value(th, "lifecycle_replay_min_symbols"))
                   else "descriptive" if count >= 10 else "insufficient"),
        "positive_close_pct": positive / count * 100 if count else None,
        "median_final_return_pct": statistics.median(final_returns) if final_returns else None,
        "median_max_runup_pct": statistics.median(item["max_runup_pct"] for item in outcomes)
        if outcomes else None,
        "median_max_drawdown_pct": statistics.median(item["max_drawdown_pct"] for item in outcomes)
        if outcomes else None,
    }


def build_lifecycle_statistics(histories: Dict[str, List[List[Any]]],
                               th: Dict[str, Any], as_of_ts: int) -> Dict[str, Any]:
    """逐时点回放生命周期，未来窗口完整且同一币事件不密集重复计数。"""
    horizons = tuple(int(value) for value in _value(th, "lifecycle_replay_horizons_hours"))
    phases: Dict[str, Dict[int, Dict[str, Any]]] = {}
    cooldown_bars = max(1, int(_value(th, "lifecycle_replay_event_cooldown_hours"))
                        // FOUR_HOUR_COUNT)
    for symbol, history in histories.items():
        bars = aggregate_4h(history, as_of_ts=as_of_ts)
        if not bars:
            continue
        launch_events = _launches(bars, th)
        launch_cursor = 0
        last_event: Dict[str, int] = {}
        minimum = (int(_value(th, "lifecycle_base_bars"))
                   + int(_value(th, "lifecycle_volume_baseline_bars")) + 1)
        for origin in range(minimum, len(bars)):
            while (launch_cursor < len(launch_events)
                   and launch_events[launch_cursor]["index"] <= origin):
                launch_cursor += 1
            observation = detect_lifecycle_4h(
                bars[:origin + 1], th,
                launch_events=launch_events[:launch_cursor])
            phase = observation.get("phase_code")
            if phase not in REPORTABLE_PHASES:
                continue
            if phase in last_event and bars[origin][0] - last_event[phase] < cooldown_bars * FOUR_HOURS:
                continue
            outcomes = {}
            for horizon in horizons:
                if horizon < FOUR_HOUR_COUNT or horizon % FOUR_HOUR_COUNT:
                    continue
                outcome = _future_outcome(bars, origin, horizon // FOUR_HOUR_COUNT)
                if outcome is not None:
                    outcomes[horizon] = outcome
            if not outcomes:
                continue
            last_event[phase] = bars[origin][0]
            for horizon, outcome in outcomes.items():
                bucket = phases.setdefault(phase, {}).setdefault(horizon, {
                    "outcomes": [], "symbols": set(), "first_ts": bars[origin][0],
                    "last_ts": bars[origin][0],
                })
                bucket["outcomes"].append(outcome)
                bucket["symbols"].add(symbol)
                bucket["first_ts"] = min(bucket["first_ts"], bars[origin][0])
                bucket["last_ts"] = max(bucket["last_ts"], bars[origin][0])

    summaries = {}
    for phase, horizon_buckets in phases.items():
        summaries[phase] = {}
        for horizon, bucket in horizon_buckets.items():
            summary = _summary(bucket["outcomes"], bucket["symbols"], phase, horizon, th)
            summary["first_ts"] = bucket["first_ts"]
            summary["last_ts"] = bucket["last_ts"]
            summaries[phase][str(horizon)] = summary
    return {"revision": REVISION, "as_of_ts": as_of_ts,
            "horizons_hours": list(horizons), "phases": summaries}


def attach_replay(observation: Dict[str, Any], statistics: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(observation)
    phase = observation.get("phase_code")
    phase_stats = statistics.get("phases", {}).get(phase, {}) if statistics else {}
    result["replay"] = {
        "revision": REVISION, "phase": phase,
        "configured_horizons_hours": list(statistics.get("horizons_hours", [])),
        "horizons": {key: dict(value) for key, value in phase_stats.items()},
    }
    return result


def build_observations(histories: Dict[str, List[List[Any]]],
                       th: Dict[str, Any], as_of_ts: int) -> Dict[str, Dict[str, Any]]:
    statistics_result = build_lifecycle_statistics(histories, th, as_of_ts)
    observations = {}
    for symbol, history in histories.items():
        observation = detect_lifecycle(history, th, as_of_ts=as_of_ts)
        observations[symbol] = attach_replay(observation, statistics_result)
    return observations
