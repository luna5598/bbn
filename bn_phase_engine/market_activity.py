"""已收盘量能、原始持仓和主动成交的观察指标，不参与交易判决。"""
from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List


REVISION = "closed_volume_price_raw_oi_taker_v3_conflicts"
QUARTER = 900_000
HOUR = 3_600_000
BASELINE_BARS = 24
PERIOD_FIELDS = (
    "quote_volume", "volume_ratio", "volume_baseline", "volume_baseline_n",
    "activity_end_ts", "activity_status", "taker_buy_ratio", "taker_delta",
    "taker_delta_pct",
    "price_change", "price_close", "prior_high", "prior_low", "range_breakout",
)
FIELDS = tuple("%s_%s" % (field, period) for period in ("15m", "1h")
               for field in PERIOD_FIELDS) + tuple(
    "oi_base_change_%s%s" % (period, detail)
    for period in ("1h", "4h", "24h")
    for detail in ("", "_source", "_start_ts", "_end_ts")
) + ("oi_usd_change_1h", "oi_usd_change_4h", "oi_usd_change_24h")


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _closed_bars(raw_bars, interval, as_of_ts):
    bars = {}
    conflicts = set()
    for raw in raw_bars:
        try:
            stamp = number(raw[0])
            if isinstance(raw[0], bool) or stamp is None or stamp != int(stamp):
                continue
            timestamp = int(stamp)
            if timestamp < 0 or timestamp % interval or timestamp + interval > as_of_ts:
                continue
            prices = [number(value) for value in raw[1:5]]
            quote = number(raw[7])
            if (len(prices) != 4 or any(value is None or value <= 0 for value in prices)
                    or prices[2] > min(prices[0], prices[3])
                    or prices[1] < max(prices[0], prices[3])
                    or quote is None or quote < 0):
                candidate = None
            else:
                taker = number(raw[10]) if len(raw) > 10 else None
                if taker is not None and not 0 <= taker <= quote:
                    taker = None
                candidate = (prices, quote, taker)
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
        if timestamp in conflicts:
            continue
        if timestamp in bars and bars[timestamp] != candidate:
            conflicts.add(timestamp)
            bars[timestamp] = None
        else:
            bars[timestamp] = candidate
    return bars


def closed_activity(raw_bars: List[List[Any]], interval: int,
                    as_of_ts: int, period: str) -> Dict[str, Any]:
    """当前已收盘成交额对比此前24根同周期中位数，目标不进入基线。"""
    result = {"%s_%s" % (field, period): None for field in PERIOD_FIELDS}
    result["volume_baseline_n_" + period] = 0
    result["activity_status_" + period] = "missing_latest"
    bars = _closed_bars(raw_bars, interval, as_of_ts)
    latest_ts = (as_of_ts // interval - 1) * interval
    latest = bars.get(latest_ts)
    if latest is None:
        return result
    prices, quote, taker = latest
    result["price_close_" + period] = prices[3]
    previous = bars.get(latest_ts - interval)
    if previous is not None:
        result["price_change_" + period] = round((prices[3] / previous[0][3] - 1) * 100, 6)
    result["quote_volume_" + period] = quote
    result["activity_end_ts_" + period] = latest_ts + interval
    if taker is not None:
        result["taker_delta_" + period] = round(2 * taker - quote, 8)
        if quote > 0:
            result["taker_buy_ratio_" + period] = round(taker / quote, 4)
            result["taker_delta_pct_" + period] = round((2 * taker / quote - 1) * 100, 2)
    baseline = []
    for offset in range(1, BASELINE_BARS + 1):
        previous = bars.get(latest_ts - offset * interval)
        if previous is None:
            break
        baseline.append(previous[1])
    result["volume_baseline_n_" + period] = len(baseline)
    result["activity_status_" + period] = "insufficient_baseline"
    if len(baseline) == BASELINE_BARS:
        prior = [bars[latest_ts - offset * interval][0] for offset in range(1, BASELINE_BARS + 1)]
        high, low = max(p[1] for p in prior), min(p[2] for p in prior)
        result["prior_high_" + period], result["prior_low_" + period] = high, low
        result["range_breakout_" + period] = ("up" if prices[3] > high else
                                              "down" if prices[3] < low else "inside")
        median = statistics.median(baseline)
        result["volume_baseline_" + period] = median
        result["activity_status_" + period] = "ok" if median > 0 else "zero_baseline"
        if median > 0:
            result["volume_ratio_" + period] = round(quote / median, 3)
    return result


def activity_from_quarters(raw_bars: List[List[Any]], as_of_ts: int) -> Dict[str, Any]:
    """轻量池复用一次15m请求，完整的整点四根才聚合为1h，不补缺口。"""
    result = closed_activity(raw_bars, QUARTER, as_of_ts, "15m")
    quarters = _closed_bars(raw_bars, QUARTER, as_of_ts)
    hourly = []
    starts = sorted({timestamp // HOUR * HOUR for timestamp in quarters})
    for start in starts:
        parts = [quarters.get(start + offset * QUARTER) for offset in range(4)]
        if start + HOUR > as_of_ts or any(part is None for part in parts):
            continue
        quote = sum(part[1] for part in parts)
        taker = sum(part[2] for part in parts) if all(part[2] is not None for part in parts) else None
        hourly.append([start, parts[0][0][0], max(part[0][1] for part in parts),
                       min(part[0][2] for part in parts), parts[-1][0][3], 0, 0,
                       quote, 0, 0, taker])
    result.update(closed_activity(hourly, HOUR, as_of_ts, "1h"))
    return result


def build_context(row: Dict[str, Any], features: Dict[str, Any]) -> Dict[str, Any]:
    """生成辅助标签与缺失清单，不给方向、概率、交易置信度或执行价格。"""
    context = {key: features.get(key) for key in FIELDS}
    context.update(revision=REVISION, oi_base=row.get("oi_base"),
                   oi_usd=row.get("oi_usd"), oi_observed_ts=row.get("oi_observed_ts"),
                   baseline_bars=BASELINE_BARS)
    labels, missing = [], []
    ratios = [number(context.get("volume_ratio_" + period)) for period in ("15m", "1h")]
    known_ratios = [value for value in ratios if value is not None]
    if known_ratios:
        if max(known_ratios) >= 1.5:
            labels.append("短周期放量")
        elif max(known_ratios) <= 0.7:
            labels.append("量能收缩")
        else:
            labels.append("量能常态")
    for period, ratio in zip(("15m", "1h"), ratios):
        if ratio is None:
            missing.append("volume_ratio_" + period)
    raw_oi = number(context.get("oi_base_change_1h"))
    if raw_oi is None:
        missing.append("oi_base_change_1h")
    else:
        labels.append("原始OI增加" if raw_oi >= 0.5 else "原始OI减少" if raw_oi <= -0.5 else "原始OI平稳")
    delta = number(context.get("taker_delta_pct_1h"))
    if delta is None:
        missing.append("taker_delta_pct_1h")
    else:
        labels.append("主动买入偏多" if delta >= 10 else "主动卖出偏多" if delta <= -10 else "主动成交均衡")
    context.update(labels=labels, missing=missing)
    return context
