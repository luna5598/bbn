"""震荡箱体的历史结果统计。纯函数，不联网、不改交易判决。"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

from strategies.chanlun_core import detect_range_observation


REVISION = "range_core_first_close_12h_v2"
HOUR = 3_600_000


def range_cohort(observation: Dict[str, Any]) -> str:
    position = observation["position_pct"]
    location = "lower" if position <= 25 else "upper" if position >= 75 else "middle"
    width = observation["width_pct"]
    width_band = "narrow" if width < 3 else "medium" if width < 8 else "wide" if width <= 20 else "extra_wide"
    mode = observation.get("range_mode", "strict")
    state = "reentry" if observation.get("up_close_breaks") or observation.get("down_close_breaks") else "contained"
    return "%s:%d:%s:%s:%s" % (mode, observation["window_hours"], location, width_band, state)


def first_breakout_outcome(origin_ts: int, future: List[List[float]],
                           low: float, high: float,
                           horizon_hours: int = 12) -> Optional[str]:
    """完整且连续的未来窗口中首次收盘越界；影线越界不算突破。"""
    if horizon_hours < 1 or len(future) != horizon_hours:
        return None
    closes = []
    try:
        for offset, bar in enumerate(future, 1):
            if len(bar) < 5 or int(bar[0]) != origin_ts + offset * HOUR:
                return None
            values = [float(value) for value in bar[1:5]]
            if (any(not math.isfinite(value) or value <= 0 for value in values)
                    or values[2] > min(values[0], values[3])
                    or values[1] < max(values[0], values[3])):
                return None
            closes.append(values[3])
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    for close in closes:
        if close > high:
            return "up"
        if close < low:
            return "down"
    return "inside"


def build_breakout_statistics(histories: Dict[str, List[List[float]]],
                             th: Dict[str, Any], as_of_ts: int) -> Dict[str, Any]:
    """逐时回放当时可见的箱体，同币已标注的未来窗口不重叠。"""
    horizon = int(th.get("range_probability_horizon_hours", 12))
    windows = tuple(int(window) for window in th.get("range_windows", (48, 24)))
    cohorts: Dict[str, Any] = {}
    for symbol, history in histories.items():
        try:
            bars = [bar for bar in history if int(bar[0]) + HOUR <= as_of_ts]
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        origin = min(windows) - 1
        while origin + horizon < len(bars):
            try:
                observation = detect_range_observation(
                    bars[max(0, origin - max(windows) + 1):origin + 1], th,
                    last_price=bars[origin][4], as_of_ts=int(bars[origin][0]) + HOUR)
            except (TypeError, ValueError, IndexError, OverflowError):
                observation = None
            if observation is None:
                origin += 1
                continue
            outcome = first_breakout_outcome(
                int(bars[origin][0]), bars[origin + 1:origin + horizon + 1],
                observation["low"], observation["high"], horizon)
            if outcome is None:
                origin += 1
                continue
            cohort = cohorts.setdefault(range_cohort(observation), {
                "up": 0, "down": 0, "inside": 0, "symbols": set(),
                "first_ts": int(bars[origin][0]) + HOUR,
                "last_ts": int(bars[origin][0]) + HOUR,
            })
            cohort[outcome] += 1
            cohort["symbols"].add(symbol)
            cohort["first_ts"] = min(cohort["first_ts"], int(bars[origin][0]) + HOUR)
            cohort["last_ts"] = max(cohort["last_ts"], int(bars[origin][0]) + HOUR)
            origin += horizon
    for cohort in cohorts.values():
        cohort["symbol_count"] = len(cohort.pop("symbols"))
        cohort["sample_count"] = sum(cohort[outcome] for outcome in ("up", "down", "inside"))
    return {"revision": REVISION, "horizon_hours": horizon,
            "as_of_ts": as_of_ts, "cohorts": cohorts}


def wilson_interval(count: int, total: int) -> List[float]:
    """二项频率的近似 95% Wilson 区间，返回百分数。"""
    fraction = count / total
    critical = 1.96
    denominator = 1 + critical ** 2 / total
    center = (fraction + critical ** 2 / (2 * total)) / denominator
    radius = critical * math.sqrt(
        fraction * (1 - fraction) / total + critical ** 2 / (4 * total ** 2)) / denominator
    return [max(0.0, center - radius) * 100, min(1.0, center + radius) * 100]


def estimate_breakout(observation: Dict[str, Any], statistics: Optional[Dict[str, Any]],
                      th: Dict[str, Any]) -> Dict[str, Any]:
    horizon = int(th.get("range_probability_horizon_hours", 12))
    minimum = int(th.get("range_probability_min_samples", 30))
    minimum_symbols = int(th.get("range_probability_min_symbols", 5))
    compatible = (statistics and statistics.get("revision") == REVISION
                  and statistics.get("horizon_hours") == horizon)
    cohort_key = range_cohort(observation)
    cohort = statistics.get("cohorts", {}).get(cohort_key, {}) if compatible else {}
    count = cohort.get("sample_count", 0)
    symbols = cohort.get("symbol_count", 0)
    result = {
        "revision": REVISION, "horizon_hours": horizon, "cohort": cohort_key,
        "status": "insufficient", "sample_count": count, "symbol_count": symbols,
        "min_samples": minimum, "min_symbols": minimum_symbols,
        "up_pct": None, "down_pct": None, "inside_pct": None, "ci95": {},
        "as_of_ts": statistics.get("as_of_ts") if compatible else None,
        "first_sample_ts": cohort.get("first_ts"), "last_sample_ts": cohort.get("last_ts"),
    }
    if count < minimum or symbols < minimum_symbols:
        return result
    result["status"] = "historical_frequency"
    for outcome in ("up", "down", "inside"):
        result[outcome + "_pct"] = cohort[outcome] / count * 100
        result["ci95"][outcome] = wilson_interval(cohort[outcome], count)
    return result
