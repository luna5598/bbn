#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""缠论分段核心：纯函数，零依赖，Python 3.8+。

递进流程（每一步只依赖上一步，可单独单测）::

    K 线序列 -> merge_klines -> 独立 Kbar
            -> find_fractals -> 顶/底分型
            -> find_bi -> 笔
            -> find_pivots -> 中枢
            -> analyze -> 背驰 + 买卖点 + 方向

这是工程化实现：分型/笔按下述跨度规则，首段方向有初始化约定；中枢用3笔重叠近似；
背驰使用同向笔对应的 MACD 柱面积与峰值衰减判定。
"""
from __future__ import annotations

import bisect
import math
import statistics
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class Kbar:
    """合并后的独立 K 线（只需高低，但留 ts 便于定位）。"""
    ts: int
    high: float
    low: float
    high_ts: Optional[int] = None
    low_ts: Optional[int] = None

    def __post_init__(self) -> None:
        # 包含合并后高低点可能来自不同原始 K 线。分别记时间，MACD 面积区间
        # 才不会因为沿用合并组第一根的 ts 而截短，也不会放行低点前的15m确认。
        if self.high_ts is None:
            self.high_ts = self.ts
        if self.low_ts is None:
            self.low_ts = self.ts


@dataclass
class Fractal:
    index: int          # 在 merged 序列中的下标
    kind: str           # "top" / "bottom"
    value: float        # 顶的高 / 底的低
    ts: int


@dataclass
class Bi:
    """笔：相邻异类分型之间的连线。direction: 'up'(底→顶) / 'down'(顶→底)。"""
    start_idx: int
    end_idx: int
    start_ts: int
    end_ts: int
    start_value: float
    end_value: float
    direction: str

    @property
    def high(self) -> float:
        return max(self.start_value, self.end_value)

    @property
    def low(self) -> float:
        return min(self.start_value, self.end_value)

    @property
    def amplitude(self) -> float:
        return abs(self.end_value - self.start_value)


@dataclass
class Pivot:
    """中枢：3 笔重叠区。zone = [low, high]（重叠区间）。"""
    start_idx: int
    end_idx: int
    low: float          # 三笔低点的最大值
    high: float         # 三笔高点的最小值


@dataclass
class Segment:
    """线段：由至少 3 笔构成，端点为线段起点和破坏前的极值点。"""
    start_idx: int
    end_idx: int
    start_ts: int
    end_ts: int
    start_value: float
    end_value: float
    direction: str
    start_bi: int
    end_bi: int
    confirmed: bool = True

    @property
    def high(self) -> float:
        return max(self.start_value, self.end_value)

    @property
    def low(self) -> float:
        return min(self.start_value, self.end_value)


@dataclass(frozen=True)
class DivergenceEvidence:
    """相邻同向笔的 MACD 动能对比。面积/峰值均为同方向柱的绝对值。"""
    kind: str
    previous_area: float
    latest_area: float
    area_ratio: float
    previous_peak: float
    latest_peak: float
    peak_ratio: float
    end_value: float
    end_ts: int


@dataclass
class DivergenceDiagnostic:
    """背驰判定失败/通过的具体阶段，用于一买零样本归因。"""
    stage: str
    move_count: int
    latest_direction: Optional[str]
    previous_found: bool
    kind: Optional[str] = None
    area_ratio: Optional[float] = None
    peak_ratio: Optional[float] = None


@dataclass
class ChanResult:
    """缠论分析结果。"""
    n_merged: int
    n_fractals: int
    n_bi: int
    n_segments: int
    n_pivots: int
    last_price: Optional[float]
    last_pivot: Optional[Pivot]
    direction: str          # "up" / "down" / "none"（最近笔方向）
    divergence: str         # "顶背驰" / "底背驰" / "none"
    signal: str             # "一买" / "二买" / "三买" / "一卖" / "二卖" / "三卖" / "none"
    side: str               # "多" / "空" / "观望"
    reasons: List[str] = field(default_factory=list)
    entry: Optional[float] = None    # 建议入场价
    stop: Optional[float] = None     # 结构止损价
    target: Optional[float] = None   # 止盈目标价
    divergence_evidence: Optional[DivergenceEvidence] = None
    divergence_diagnostic: Optional[DivergenceDiagnostic] = None
    structure_ts: Optional[int] = None


# --------------------------------------------------------------------------
# 1. K 线合并（处理包含关系）
# --------------------------------------------------------------------------
def sanitize_klines(klines: List[List[float]], interval_ms: Optional[int] = None,
                    as_of_ts: Optional[int] = None
                    ) -> Tuple[List[List[float]], Dict[str, Any]]:
    """校验并整理 K 线，避免坏数据跨越成一段结构。

    同一开盘时间的冲突数据直接剔除；指定周期时只保留最新的连续区间，
    不把断档前后的 K 线拼成连续笔。未指定周期时仍会排序和去重，兼容
    纯结构单测及非时间序列调用。
    """
    quality: Dict[str, Any] = {
        "input_count": 0, "valid_count": 0, "invalid_count": 0,
        "duplicate_count": 0, "conflict_count": 0, "has_gap": False,
        "gap_count": 0, "truncated": False, "stale": False, "used_count": 0,
    }
    try:
        source = list(klines or [])
    except (TypeError, ValueError):
        source = []
    quality["input_count"] = len(source)
    by_time: Dict[int, List[float]] = {}
    conflicts = set()
    for raw in source:
        try:
            if not isinstance(raw, (list, tuple)) or len(raw) < 5:
                raise ValueError
            raw_ts = raw[0]
            if isinstance(raw_ts, bool):
                raise ValueError
            timestamp_float = float(raw_ts)
            timestamp = int(timestamp_float)
            if (not math.isfinite(timestamp_float)
                    or timestamp_float != timestamp or timestamp < 0):
                raise ValueError
            if interval_ms is not None and (interval_ms <= 0
                                             or timestamp % interval_ms):
                raise ValueError
            if as_of_ts is not None and timestamp + int(interval_ms or 0) > as_of_ts:
                continue
            if any(isinstance(value, bool) for value in raw[1:5]):
                raise ValueError
            prices = [float(raw[index]) for index in range(1, 5)]
            if (any(not math.isfinite(value) for value in prices)
                    or (interval_ms is not None and (
                        any(value <= 0 for value in prices)
                        or prices[2] > min(prices[0], prices[3])
                        or prices[1] < max(prices[0], prices[3])))):
                raise ValueError
            bar = [timestamp, *prices]
        except (TypeError, ValueError, IndexError, OverflowError):
            quality["invalid_count"] += 1
            continue
        if timestamp in conflicts:
            continue
        previous = by_time.get(timestamp)
        if previous is None:
            by_time[timestamp] = bar
        elif previous == bar:
            quality["duplicate_count"] += 1
        else:
            quality["conflict_count"] += 1
            conflicts.add(timestamp)
            by_time.pop(timestamp, None)

    bars = [by_time[timestamp] for timestamp in sorted(by_time)]
    quality["valid_count"] = len(bars)
    if interval_ms:
        latest_start = 0
        for index in range(1, len(bars)):
            if bars[index][0] - bars[index - 1][0] != interval_ms:
                quality["gap_count"] += 1
                latest_start = index
        quality["has_gap"] = quality["gap_count"] > 0
        quality["truncated"] = latest_start > 0
        bars = bars[latest_start:]
        if as_of_ts is not None:
            expected = (as_of_ts // interval_ms - 1) * interval_ms
            if not bars or bars[-1][0] != expected:
                quality["stale"] = True
                bars = []
    quality["used_count"] = len(bars)
    return bars, quality


def merge_klines(klines: List[List[float]]) -> List[Kbar]:
    """K 线包含关系合并，返回独立 Kbar 序列。

    规则：相邻两根若互相包含（一根高低完全覆盖另一根），按**前一段方向**
    合并——上涨取高高，下跌取低低；方向未定时默认取高高。
    """
    klines, _ = sanitize_klines(klines)
    if not klines:
        return []
    merged: List[Kbar] = [Kbar(int(klines[0][0]), float(klines[0][2]), float(klines[0][3]))]
    direction = 0                                   # 1=上涨, -1=下跌, 0=未定
    for k in klines[1:]:
        bar = Kbar(int(k[0]), float(k[2]), float(k[3]))
        last = merged[-1]
        included = ((last.high >= bar.high and last.low <= bar.low)
                    or (bar.high >= last.high and bar.low <= last.low))
        if included:
            if direction == 0:
                direction = 1                      # 未定时按上涨处理
            if direction >= 0:
                if bar.high > last.high:
                    last.high, last.high_ts = bar.high, bar.high_ts
                if bar.low > last.low:
                    last.low, last.low_ts = bar.low, bar.low_ts
            else:
                if bar.high < last.high:
                    last.high, last.high_ts = bar.high, bar.high_ts
                if bar.low < last.low:
                    last.low, last.low_ts = bar.low, bar.low_ts
        else:
            direction = 1 if bar.high > last.high else -1
            merged.append(bar)
    return merged


# --------------------------------------------------------------------------
# 2. 分型
# --------------------------------------------------------------------------
def find_fractals(merged: List[Kbar]) -> List[Fractal]:
    """顶分型/底分型：中间 Kbar 的高低同时严格高于/低于两侧。"""
    out: List[Fractal] = []
    for i in range(1, len(merged) - 1):
        a, b, c = merged[i - 1], merged[i], merged[i + 1]
        if b.high > a.high and b.high > c.high and b.low > a.low and b.low > c.low:
            out.append(Fractal(i, "top", b.high, int(b.high_ts)))
        elif b.low < a.low and b.low < c.low and b.high < a.high and b.high < c.high:
            out.append(Fractal(i, "bottom", b.low, int(b.low_ts)))
    return out


# --------------------------------------------------------------------------
# 3. 笔
# --------------------------------------------------------------------------
def find_bi(fractals: List[Fractal], min_klines: int = 5) -> List[Bi]:
    """笔：相邻异类分型连线，两端在 merged 序列上跨度 >= min_klines（含端点）。

    同类分型相邻时保留更极端的那个（顶取更高、底取更低）。
    """
    if len(fractals) < 2:
        return []
    bi_list: List[Bi] = []
    start = fractals[0]
    for f in fractals[1:]:
        if f.kind == start.kind:
            if (start.kind == "top" and f.value > start.value) or \
               (start.kind == "bottom" and f.value < start.value):
                # 更极端的同类分型不只是挪 start——若上一笔的终点就是旧 start，
                # 必须同步延伸那根笔的终点，否则产生"断笔"：前笔 end=120、
                # 后笔 start=140，120→140 这段不属于任何笔，中枢上下沿随之
                # 失真（实测可偏 8%），三买的止损/量度目标全错。
                if bi_list and bi_list[-1].end_idx == start.index:
                    last = bi_list[-1]
                    last.end_idx, last.end_ts, last.end_value = f.index, f.ts, f.value
                start = f
            continue
        span = abs(f.index - start.index) + 1
        if span >= min_klines:
            direction = "up" if start.kind == "bottom" else "down"
            bi_list.append(Bi(start.index, f.index, start.ts, f.ts,
                              start.value, f.value, direction))
            start = f
    return bi_list


# --------------------------------------------------------------------------
# 4. 中枢（3 笔重叠）
# --------------------------------------------------------------------------
def find_pivots(bi_list: List[Bi]) -> List[Pivot]:
    """中枢：连续 3 笔的价格区间重叠。zone = [max(三笔低), min(三笔高)]。

    满足 max(低) < min(高) 才算有效中枢。向后滑动，不重叠则不构成。
    """
    out: List[Pivot] = []
    i = 0
    while i + 2 < len(bi_list):
        b1, b2, b3 = bi_list[i], bi_list[i + 1], bi_list[i + 2]
        lo = max(b1.low, b2.low, b3.low)
        hi = min(b1.high, b2.high, b3.high)
        if lo < hi:
            out.append(Pivot(b1.start_idx, b3.end_idx, lo, hi))
            i += 3                       # 中枢成立后从其后继续
        else:
            i += 1
    return out


# --------------------------------------------------------------------------
# 5. MACD 动能/面积背驰
# --------------------------------------------------------------------------


def find_segments(bi_list: List[Bi], min_bi: int = 3,
                  include_tail: bool = False) -> List[Segment]:
    """把笔归并为线段。

    采用可回测的工程化线段定义：同向线段至少 3 笔；当反向笔回到该线段
    起点时，线段被破坏，端点取破坏前的极值笔。默认只输出已破坏线段；
    ``include_tail=True`` 时，满足最少笔数的当前段可参与结构判定。
    """
    out: List[Segment] = []
    i = 0
    while i < len(bi_list):
        direction = bi_list[i].direction
        start = bi_list[i]
        extreme = start
        extreme_idx = i
        for j in range(i + 1, len(bi_list)):
            bi = bi_list[j]
            if bi.direction == direction:
                is_higher = (direction == "up"
                             and bi.end_value > extreme.end_value)
                is_lower = (direction == "down"
                            and bi.end_value < extreme.end_value)
                if is_higher or is_lower:
                    extreme, extreme_idx = bi, j
                continue

            confirmed = extreme_idx - i + 1 >= min_bi
            breaks_up = direction == "up" and bi.end_value <= start.start_value
            breaks_down = (direction == "down"
                           and bi.end_value >= start.start_value)
            if confirmed and (breaks_up or breaks_down):
                out.append(Segment(
                    start.start_idx, extreme.end_idx, start.start_ts,
                    extreme.end_ts, start.start_value, extreme.end_value,
                    direction, i, extreme_idx))
                i = extreme_idx + 1
                break
        else:
            if include_tail and extreme_idx - i + 1 >= min_bi:
                out.append(Segment(
                    start.start_idx, extreme.end_idx, start.start_ts,
                    extreme.end_ts, start.start_value, extreme.end_value,
                    direction, i, extreme_idx, confirmed=False))
                # The current segment has not been broken: its remainder cannot
                # simultaneously become another completed/tail segment.
                break
            i += 1
            continue
    return out


def find_pivots_extended(moves: List[Any]) -> List[Pivot]:
    """可延伸笔级中枢：3笔重叠后延伸，遇到离开笔即结束。

    与旧版 ``find_pivots`` 的差别在于不再每 3 笔硬切。中枢区间由最初 3 段
    决定；后续段两端都留在区间内则延伸中枢，任一端离开则视为离开段，中枢
    在其前一段结束。中枢扩展需要形成新区间，当前版本会另起新中枢，不会把
    旧区间悄悄放大。
    """
    out: List[Pivot] = []
    i = 0
    while i + 2 < len(moves):
        first, second, third = moves[i], moves[i + 1], moves[i + 2]
        low = max(first.low, second.low, third.low)
        high = min(first.high, second.high, third.high)
        if low >= high:
            i += 1
            continue

        end = i + 2
        for j in range(i + 3, len(moves)):
            move = moves[j]
            inside = (low <= move.start_value <= high
                      and low <= move.end_value <= high)
            if not inside:
                break
            end = j
        out.append(Pivot(first.start_idx, moves[end].end_idx, low, high))
        i = end + 2
    return out
def _ema(values: List[float], period: int) -> List[float]:
    """标准递推 EMA。预热是否充足由消费端单独检查。"""
    if not values or period <= 0:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [float(values[0])]
    for value in values[1:]:
        out.append(alpha * float(value) + (1.0 - alpha) * out[-1])
    return out


def macd(klines: List[List[float]], fast: int = 12, slow: int = 26,
         signal: int = 9) -> Tuple[List[float], List[float], List[float]]:
    """返回 (DIF, DEA, HIST)，HIST 使用常见的 ``2*(DIF-DEA)`` 口径。"""
    if not klines or fast <= 0 or slow <= fast or signal <= 0:
        return [], [], []
    closes = [float(k[4]) for k in klines]
    ema_fast, ema_slow = _ema(closes, fast), _ema(closes, slow)
    dif = [a - b for a, b in zip(ema_fast, ema_slow)]
    dea = _ema(dif, signal)
    hist = [2.0 * (a - b) for a, b in zip(dif, dea)]
    return dif, dea, hist


def _momentum_for_bi(bi: Bi, klines: List[List[float]], hist: List[float],
                     warmup: int, min_bars: int) -> Optional[Tuple[float, float]]:
    """返回一笔内同方向 MACD 柱的 (面积, 峰值)，数据不充分则返回 None。"""
    timestamps = [int(k[0]) for k in klines]
    start_ts, end_ts = sorted((bi.start_ts, bi.end_ts))
    start = bisect.bisect_left(timestamps, start_ts)
    end = bisect.bisect_right(timestamps, end_ts)
    if start < warmup or end - start < min_bars or end > len(hist):
        return None
    if bi.direction == "down":
        bars = [-value for value in hist[start:end] if value < 0]
    else:
        bars = [value for value in hist[start:end] if value > 0]
    if not bars:
        return None
    return sum(bars), max(bars)


def macd_divergence_diagnostic(
        klines: List[List[float]], moves: List[Any],
        th: Dict[str, Any]) -> Tuple[Optional[DivergenceEvidence],
                                     DivergenceDiagnostic]:
    """判定最新走势段相对前一根同向段是否形成 MACD 面积与峰值背驰。

    价格必须先创新极值；面积和峰值再同时按比例衰减。只比较同标的同周期的
    相邻同向笔，因此无需跨标的归一化。前一笔若落在 EMA 预热区则拒绝判定，
    避免序列开头的初始化误差被当成动能。
    """
    diagnostic = DivergenceDiagnostic(
        stage="insufficient_moves", move_count=len(moves),
        latest_direction=moves[-1].direction if moves else None,
        previous_found=False)
    min_moves = int(th.get("div_min_moves", 4))
    if len(moves) < min_moves:
        return None, diagnostic
    latest = moves[-1]
    previous = next((move for move in reversed(moves[:-1])
                     if move.direction == latest.direction), None)
    if previous is None:
        return None, diagnostic
    diagnostic.previous_found = True
    if latest.direction == "down":
        if latest.end_value >= previous.end_value:
            diagnostic.stage = "no_new_low"
            return None, diagnostic
        kind = "底背驰"
    else:
        if latest.end_value <= previous.end_value:
            diagnostic.stage = "no_new_high"
            return None, diagnostic
        kind = "顶背驰"
    diagnostic.kind = kind

    fast = int(th.get("macd_fast", 12))
    slow = int(th.get("macd_slow", 26))
    signal = int(th.get("macd_signal", 9))
    _, _, hist = macd(klines, fast, slow, signal)
    warmup = int(th.get("macd_warmup_bars", slow + signal + 5))
    min_bars = int(th.get("div_min_bars", 3))
    prev_momentum = _momentum_for_bi(previous, klines, hist, warmup, min_bars)
    latest_momentum = _momentum_for_bi(latest, klines, hist, warmup, min_bars)
    if prev_momentum is None or latest_momentum is None:
        diagnostic.stage = "insufficient_momentum"
        return None, diagnostic
    prev_area, prev_peak = prev_momentum
    latest_area, latest_peak = latest_momentum
    if prev_area <= 0 or prev_peak <= 0:
        diagnostic.stage = "invalid_momentum"
        return None, diagnostic
    area_ratio = latest_area / prev_area
    peak_ratio = latest_peak / prev_peak
    diagnostic.area_ratio = area_ratio
    diagnostic.peak_ratio = peak_ratio
    if (area_ratio > float(th.get("div_area_ratio_max", 0.75))
            or peak_ratio > float(th.get("div_peak_ratio_max", 0.85))):
        diagnostic.stage = ("area_not_decayed" if area_ratio > float(
            th.get("div_area_ratio_max", 0.75)) else "peak_not_decayed")
        return None, diagnostic
    diagnostic.stage = "confirmed"
    return DivergenceEvidence(
        kind=kind,
        previous_area=prev_area,
        latest_area=latest_area,
        area_ratio=area_ratio,
        previous_peak=prev_peak,
        latest_peak=latest_peak,
        peak_ratio=peak_ratio,
        end_value=latest.end_value,
        end_ts=latest.end_ts,
    ), diagnostic


def macd_divergence(klines: List[List[float]], moves: List[Any],
                    th: Dict[str, Any]) -> Optional[DivergenceEvidence]:
    return macd_divergence_diagnostic(klines, moves, th)[0]


def confirm_bullish_macd(klines: List[List[float]], th: Dict[str, Any],
                         not_before_ts: Optional[int] = None) -> Tuple[bool, str]:
    """15m 一买确认：低点之后近期金叉，且最近 MACD 柱连续增强。

    输入必须是已收盘 K 线。用专门的动能确认代替在 15m 上再跑一套完整缠论，
    后者既稀疏又会把一买确认推迟到下一套笔结构完成之后。
    """
    fast = int(th.get("macd_fast", 12))
    slow = int(th.get("macd_slow", 26))
    signal = int(th.get("macd_signal", 9))
    warmup = int(th.get("confirm_15m_warmup_bars", slow + signal + 5))
    lookback = int(th.get("confirm_15m_cross_lookback", 6))
    rising_bars = int(th.get("confirm_15m_rising_bars", 3))
    if len(klines) < max(warmup + 1, rising_bars):
        return False, "15m K线不足（需至少 %d 根已收盘K线）" % (warmup + 1)
    dif, dea, hist = macd(klines, fast, slow, signal)
    if len(hist) != len(klines):
        return False, "15m MACD参数无效，无法确认"
    first = max(warmup, len(klines) - lookback)
    crosses = [i for i in range(max(1, first), len(klines))
               if dif[i - 1] <= dea[i - 1] and dif[i] > dea[i]
               and (not_before_ts is None or int(klines[i][0]) >= not_before_ts)]
    if not crosses:
        return False, "低点后最近 %d 根15m K线无MACD金叉" % lookback
    tail = hist[-rising_bars:]
    if len(tail) < rising_bars or any(tail[i] <= tail[i - 1]
                                      for i in range(1, len(tail))):
        return False, "15m MACD柱未连续增强 %d 根" % rising_bars
    if hist[-1] <= 0:
        return False, "15m MACD柱仍在零轴下方"
    return True, "15m MACD低点后金叉，柱体连续增强%d根" % rising_bars


def _reference_pivot(bi_list: List[Bi], pivots: List[Pivot]) -> Optional[Pivot]:
    """选"被突破的那个中枢"作参照，而不是无脑取 pivots[-1]。

    find_pivots 每 3 笔成枢后 ``i += 3`` 继续扫，于是"突破笔 + 回踩笔 + 续涨笔"
    这三笔本身又会被判成一个新中枢（它们的区间当然重叠——回踩是嵌在突破里的）。
    取 pivots[-1] 就会拿这个**伪中枢**当参照，它后面一根笔都没有，
    ``after`` 恒为空，三买三卖永远不可能成立（实测：教科书结构也报 none）。

    真正的参照中枢必须留得下"突破 + 回踩"两笔的判定空间，所以从最新往回找
    第一个后面还有 >=2 笔的中枢。只跳过"新到还没长出突破结构"的中枢，
    不会退回到"拿远古中枢硬套"的老 bug（突破+回踩仍必须紧接在其后）。
    """
    if not pivots:
        return None
    for pivot in reversed(pivots):
        after = [b for b in bi_list if b.start_idx >= pivot.end_idx]
        if len(after) >= 2:
            return pivot
    return pivots[-1]


def atr_pct(klines: List[List[float]], n: int = 14) -> Optional[float]:
    """近 n 根 K 线的平均真实波幅，占现价的比例。

    存在的理由：**绝对百分比阈值在截面上没有意义**。BTC 小时 ATR 约 0.3%，
    meme 币能到 8%——同一个"偏离 3%"对前者是暴动、对后者是正常呼吸。
    本引擎的发现层早就用自比 z-score 了，决策层的阈值也该跟着标的自身的
    波动走。（同类教训：taker 的绝对阈值 0.45 在 30d 高位样本里永不触发。）
    """
    if not klines or len(klines) < 2:
        return None
    trs: List[float] = []
    for i in range(max(1, len(klines) - n), len(klines)):
        h, l = float(klines[i][2]), float(klines[i][3])
        prev_c = float(klines[i - 1][4])
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    last = float(klines[-1][4])
    if not trs or last <= 0:
        return None
    return (sum(trs) / len(trs)) / last


def entry_distance_pct(last: Optional[float], entry: Optional[float]
                       ) -> Optional[float]:
    """返回现价相对结构入场价的绝对偏离，单位为百分数。"""
    try:
        current = float(last)
        reference = float(entry)
    except (TypeError, ValueError, OverflowError):
        return None
    if (not math.isfinite(current) or not math.isfinite(reference)
            or reference <= 0):
        return None
    return abs(current - reference) / reference * 100.0


def entry_drift_limit(th: Dict[str, Any]) -> float:
    """返回允许的结构入场偏离比例，统一执行层与诊断层口径。

    下限保证低波动标的仍有成交余量，ATR 项按标的波动放宽，最终由上限
    截断，避免高波动标的把已经走远的结构重新解释成同一笔交易。
    """
    try:
        minimum = max(0.0, float(th.get("min_entry_drift", 0.015)))
    except (AttributeError, TypeError, ValueError, OverflowError):
        minimum = 0.015
    try:
        atr = float(th.get("atr_pct"))
        atr_mult = max(0.0, float(th.get("entry_drift_atr_mult", 2.0)))
    except (AttributeError, TypeError, ValueError, OverflowError):
        atr, atr_mult = 0.0, 0.0
    if math.isfinite(atr) and atr > 0:
        minimum = max(minimum, atr * atr_mult)
    try:
        cap = max(0.0, float(th.get("max_entry_drift_cap", 0.12)))
    except (AttributeError, TypeError, ValueError, OverflowError):
        cap = 0.12
    return min(minimum, cap)


def detect_range(klines: List[List[float]], th: Dict[str, Any],
                 last_price: Optional[float] = None,
                 as_of_ts: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """识别当前 1h 震荡箱体，仅供观察，不等同于缠论中枢或买卖点。

    用最近 48h/24h 的前段建立边界，末 6 根作样本外守界检查。
    上下沿各须至少两次交替到访；限制净位移/路径长度与均价漂移，
    防止把单边趋势的高低点包成箱体。只接受连续、有效的已收盘 K 线。
    """
    interval_ms = 3_600_000
    windows = th.get("range_windows", (48, 24))
    recent_bars = int(th.get("range_recent_bars", 6))
    try:
        current = float(last_price)
        if not math.isfinite(current) or current <= 0:
            return None
        source = [bar for bar in klines
                  if as_of_ts is None or int(bar[0]) + interval_ms <= as_of_ts]
        if not source:
            return None
        if as_of_ts is not None:
            age = as_of_ts - (int(source[-1][0]) + interval_ms)
            if age < 0 or age >= interval_ms:
                return None
        for window in windows:
            window = int(window)
            if window <= recent_bars or len(source) < window:
                continue
            bars = [[int(bar[0])] + [float(value) for value in bar[1:5]]
                    for bar in source[-window:]]
            if any(len(bar) != 5 or any(not math.isfinite(value) or value <= 0
                                       for value in bar[1:]) for bar in bars):
                return None
            if any(bar[3] > min(bar[1], bar[4])
                   or bar[2] < max(bar[1], bar[4]) for bar in bars):
                return None
            if any(right[0] - left[0] != interval_ms
                   for left, right in zip(bars, bars[1:])):
                continue

            anchor = bars[:-recent_bars]
            low = min(bar[3] for bar in anchor)
            high = max(bar[2] for bar in anchor)
            width = high - low
            width_ratio = width / low
            if not (float(th.get("range_min_width_pct", 0.01)) <= width_ratio
                    <= float(th.get("range_max_width_pct", 0.20))):
                continue
            if not low <= current <= high:
                continue
            wick_buffer = width * float(th.get("range_wick_buffer_frac", 0.05))
            if any(not low <= bar[4] <= high
                   or bar[2] > high + wick_buffer
                   or bar[3] < low - wick_buffer for bar in bars[-recent_bars:]):
                continue

            closes = [bar[4] for bar in bars]
            path = sum(abs(right - left) for left, right in zip(closes, closes[1:]))
            if path <= 0:
                continue
            efficiency = abs(closes[-1] - closes[0]) / path
            third = window // 3
            mean_drift = abs(sum(closes[-third:]) - sum(closes[:third])) / third
            if (efficiency > float(th.get("range_max_efficiency", 0.30))
                    or mean_drift / width > float(th.get("range_max_drift_frac", 0.35))):
                continue
            volatility = atr_pct(bars, int(th.get("atr_window", 14)))
            if volatility is None or volatility <= 0:
                continue
            atr_multiple = width / (volatility * closes[-1])
            if atr_multiple < float(th.get("range_min_atr_multiple", 3.0)):
                continue

            edge_band = width * float(th.get("range_edge_frac", 0.20))
            visits = []
            for bar in anchor:
                upper = bar[2] >= high - edge_band
                lower = bar[3] <= low + edge_band
                if upper == lower:
                    continue
                edge = "upper" if upper else "lower"
                if not visits or visits[-1] != edge:
                    visits.append(edge)
            upper_tests = visits.count("upper")
            lower_tests = visits.count("lower")
            min_tests = int(th.get("range_min_tests", 2))
            if min(upper_tests, lower_tests) < min_tests:
                continue

            covered = list(bars)
            for previous in reversed(source[:-window]):
                previous_bar = [int(previous[0])] + [float(value) for value in previous[1:5]]
                if (len(previous_bar) != 5
                        or any(not math.isfinite(value) or value <= 0
                               for value in previous_bar[1:])
                        or covered[0][0] - previous_bar[0] != interval_ms
                        or previous_bar[3] > min(previous_bar[1], previous_bar[4])
                        or previous_bar[2] < max(previous_bar[1], previous_bar[4])
                        or not low <= previous_bar[4] <= high
                        or previous_bar[2] > high + wick_buffer
                        or previous_bar[3] < low - wick_buffer):
                    break
                covered.insert(0, previous_bar)
            touch_counts = {"upper": 0, "lower": 0}
            previous_edge = None
            for bar in covered:
                upper = bar[2] >= high - edge_band
                lower = bar[3] <= low + edge_band
                if upper and lower:
                    continue
                edge = ("upper" if upper else "lower") if upper != lower else None
                if edge is not None and edge != previous_edge:
                    touch_counts[edge] += 1
                previous_edge = edge

            position = (current - low) / width
            location = ("靠近下沿" if position <= 0.25 else
                        "靠近上沿" if position >= 0.75 else "区间中部")
            return {
                "low": low, "high": high, "last": current,
                "width_pct": width_ratio * 100.0,
                "position_pct": position * 100.0, "location": location,
                "upside_pct": (high / current - 1.0) * 100.0,
                "downside_pct": (1.0 - low / current) * 100.0,
                "window_hours": window,
                "upper_tests": touch_counts["upper"], "lower_tests": touch_counts["lower"],
                "upper_alternations": upper_tests, "lower_alternations": lower_tests,
                "efficiency": efficiency, "drift_ratio": mean_drift / width,
                "atr_multiple": atr_multiple,
                "duration_hours": len(covered), "duration_capped": len(covered) == len(source),
                "window_start_ts": bars[0][0],
                "start_ts": covered[0][0], "end_ts": bars[-1][0] + interval_ms,
            }
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return None


def _range_level_clusters(levels: List[List[float]], tolerance: float) -> List[List[List[float]]]:
    clusters: List[List[List[float]]] = []
    ordered = sorted(levels, key=lambda point: point[1])
    for index, level in enumerate(ordered):
        cluster = [point for point in ordered[index:] if point[1] - level[1] <= tolerance]
        if len(cluster) >= 2:
            clusters.append(cluster)
    return clusters


def _independent_range_levels(points, anchor, boundary, withdrawal, upper, minimum_bars):
    ordered = sorted(points, key=lambda point: point[0])
    accepted = [ordered[0]]
    for point in ordered[1:]:
        if point[0] - accepted[-1][0] < minimum_bars:
            continue
        intervening = anchor[int(accepted[-1][0]) + 1:int(point[0])]
        withdrew = any(bar[4] <= boundary - withdrawal if upper else
                       bar[4] >= boundary + withdrawal for bar in intervening)
        if withdrew:
            accepted.append(point)
    return accepted


def detect_core_range(klines: List[List[float]], th: Dict[str, Any],
                      last_price: Optional[float] = None,
                      as_of_ts: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """以重复价格拐点识别核心整理区，允许有界刺破，不升级为稳定箱体。"""
    interval = 3_600_000
    try:
        current = float(last_price)
        if not math.isfinite(current) or current <= 0:
            return None
        source = [bar for bar in klines
                  if as_of_ts is None or int(bar[0]) + interval <= as_of_ts]
        if not source or (as_of_ts is not None
                          and not 0 <= as_of_ts - int(source[-1][0]) - interval < interval):
            return None
        recent_count = int(th.get("range_recent_bars", 6))
        for raw_window in th.get("range_windows", (48, 24)):
            window = int(raw_window)
            if window <= recent_count + 2 or len(source) < window:
                continue
            bars = [[int(bar[0])] + [float(value) for value in bar[1:5]]
                    for bar in source[-window:]]
            if any(len(bar) != 5 or any(not math.isfinite(value) or value <= 0
                                       for value in bar[1:]) for bar in bars):
                return None
            if any(bar[3] > min(bar[1], bar[4]) or bar[2] < max(bar[1], bar[4]) for bar in bars):
                return None
            if any(right[0] - left[0] != interval for left, right in zip(bars, bars[1:])):
                continue
            closes = [bar[4] for bar in bars]
            path = sum(abs(right - left) for left, right in zip(closes, closes[1:]))
            if path <= 0:
                continue
            efficiency = abs(closes[-1] - closes[0]) / path
            if efficiency > float(th.get("range_max_efficiency", 0.30)):
                continue
            anchor = bars[:-recent_count]
            anchor_volatility = atr_pct(anchor, int(th.get("atr_window", 14)))
            if anchor_volatility is None or anchor_volatility <= 0:
                continue
            anchor_atr = anchor_volatility * anchor[-1][4]
            tolerance = anchor_atr * float(th.get("range_core_cluster_atr", 0.5))
            peaks = [[0, anchor[0][2]]] if anchor[0][2] > max(bar[2] for bar in anchor[1:3]) else []
            troughs = [[0, anchor[0][3]]] if anchor[0][3] < min(bar[3] for bar in anchor[1:3]) else []
            for index in range(1, len(anchor) - 1):
                left, center, right = anchor[index - 1:index + 2]
                if center[2] >= max(left[2], right[2]) and center[2] > min(left[2], right[2]):
                    peaks.append([index, center[2]])
                if center[3] <= min(left[3], right[3]) and center[3] < max(left[3], right[3]):
                    troughs.append([index, center[3]])
            resistance_clusters = _range_level_clusters(peaks, tolerance)
            support_clusters = _range_level_clusters(troughs, tolerance)
            if not resistance_clusters or not support_clusters:
                continue
            volatility = atr_pct(bars, int(th.get("atr_window", 14)))
            if volatility is None or volatility <= 0:
                continue
            third = window // 3
            drift = abs(sum(closes[-third:]) - sum(closes[:third])) / third
            for support_cluster in support_clusters:
                for resistance_cluster in reversed(resistance_clusters):
                    outer_low = min(point[1] for point in support_cluster)
                    outer_high = max(point[1] for point in resistance_cluster)
                    if not outer_low <= current <= outer_high:
                        continue
                    if any(not outer_low <= close <= outer_high for close in
                           closes[-int(th.get("range_core_reentry_bars", 3)):]):
                        continue
                    low = statistics.median(point[1] for point in support_cluster)
                    high = statistics.median(point[1] for point in resistance_cluster)
                    if high <= low:
                        continue
                    withdrawal = (high - low) * float(th.get("range_core_retest_withdrawal_frac", 0.30))
                    minimum_bars = int(th.get("range_core_retest_bars", 3))
                    support = _independent_range_levels(
                        support_cluster, anchor, low, withdrawal, False, minimum_bars)
                    resistance = _independent_range_levels(
                        resistance_cluster, anchor, high, withdrawal, True, minimum_bars)
                    if min(len(support), len(resistance)) < 2:
                        continue
                    support_prices = [point[1] for point in support]
                    resistance_prices = [point[1] for point in resistance]
                    low = statistics.median(support_prices)
                    high = statistics.median(resistance_prices)
                    width = high - low
                    width_ratio = width / low
                    if not (float(th.get("range_min_width_pct", 0.01)) <= width_ratio
                            <= float(th.get("range_core_max_width_pct", 0.50))):
                        continue
                    if not low <= current <= high:
                        continue
                    if (efficiency > float(th.get("range_max_efficiency", 0.30))
                            or drift / width > float(th.get("range_max_drift_frac", 0.35))):
                        continue
                    atr_multiple = width / (volatility * closes[-1])
                    if atr_multiple < float(th.get("range_core_min_atr_multiple", 2.0)):
                        continue
                    coverage = sum(low <= close <= high for close in closes) / window
                    anchor_coverage = sum(low <= bar[4] <= high for bar in anchor) / len(anchor)
                    minimum_coverage = float(th.get("range_core_min_close_coverage", 0.80))
                    if min(coverage, anchor_coverage) < minimum_coverage:
                        continue
                    reentry_bars = int(th.get("range_core_reentry_bars", 3))
                    if any(not low <= close <= high for close in closes[-reentry_bars:]):
                        continue
                    outside_run = 0
                    longest_run = 0
                    for close in closes:
                        outside_run = outside_run + 1 if not low <= close <= high else 0
                        longest_run = max(longest_run, outside_run)
                    if longest_run > int(th.get("range_core_max_outside_run", 2)):
                        continue
                    close_buffer = min(width * 0.20, anchor_atr * 0.5)
                    wick_buffer = min(width * 0.35, anchor_atr)
                    if any(bar[4] > high + close_buffer or bar[4] < low - close_buffer
                           or bar[2] > high + wick_buffer or bar[3] < low - wick_buffer for bar in bars):
                        continue
                    edge_band = width * float(th.get("range_edge_frac", 0.20))
                    alternating = []
                    for bar in anchor:
                        upper = bar[2] >= high - edge_band
                        lower = bar[3] <= low + edge_band
                        if upper == lower:
                            continue
                        edge = "upper" if upper else "lower"
                        if not alternating or alternating[-1] != edge:
                            alternating.append(edge)
                    upper_alternations = alternating.count("upper")
                    lower_alternations = alternating.count("lower")
                    if min(upper_alternations, lower_alternations) < int(th.get("range_min_tests", 2)):
                        continue
                    covered = list(bars)
                    for previous in reversed(source[:-window]):
                        previous_bar = [int(previous[0])] + [float(value) for value in previous[1:5]]
                        if (len(previous_bar) != 5
                                or any(not math.isfinite(value) or value <= 0 for value in previous_bar[1:])
                                or covered[0][0] - previous_bar[0] != interval
                                or previous_bar[3] > min(previous_bar[1], previous_bar[4])
                                or previous_bar[2] < max(previous_bar[1], previous_bar[4])
                                or not low <= previous_bar[4] <= high
                                or previous_bar[2] > high + wick_buffer
                                or previous_bar[3] < low - wick_buffer):
                            break
                        covered.insert(0, previous_bar)
                    touches = {"upper": 0, "lower": 0}
                    previous_edge = None
                    for bar in covered:
                        upper = bar[2] >= high - edge_band
                        lower = bar[3] <= low + edge_band
                        if upper and lower:
                            continue
                        edge = ("upper" if upper else "lower") if upper != lower else None
                        if edge is not None and edge != previous_edge:
                            touches[edge] += 1
                        previous_edge = edge
                    up_closes = sum(bar[4] > high for bar in covered)
                    down_closes = sum(bar[4] < low for bar in covered)
                    up_wicks = sum(bar[2] > high for bar in covered)
                    down_wicks = sum(bar[3] < low for bar in covered)
                    reentry_state = ("双向越界回箱" if up_closes and down_closes else
                                     "上破回箱" if up_closes else "下破回箱" if down_closes else
                                     "影线刺破" if up_wicks or down_wicks else "守在核心区")
                    wide = width_ratio > float(th.get("range_max_width_pct", 0.20))
                    state = ("宽幅核心整理" if wide else "核心整理") + "·" + reentry_state
                    containment = 0
                    for bar in reversed(covered):
                        if not low <= bar[4] <= high:
                            break
                        containment += 1
                    position = (current - low) / width
                    return {
                        "range_mode": "core", "state": state,
                        "low": low, "high": high, "last": current,
                        "support_zone": [min(support_prices), max(support_prices)],
                        "resistance_zone": [min(resistance_prices), max(resistance_prices)],
                        "support_pivots": len(support), "resistance_pivots": len(resistance),
                        "extreme_low": min(bar[3] for bar in covered),
                        "extreme_high": max(bar[2] for bar in covered),
                        "width_pct": width_ratio * 100, "position_pct": position * 100,
                        "location": "靠近下沿" if position <= 0.25 else
                                    "靠近上沿" if position >= 0.75 else "区间中部",
                        "upside_pct": (high / current - 1) * 100,
                        "downside_pct": (1 - low / current) * 100,
                        "window_hours": window, "duration_hours": len(covered),
                        "duration_capped": len(covered) == len(source),
                        "recent_containment_hours": containment, "close_coverage_pct": coverage * 100,
                        "up_close_breaks": up_closes, "down_close_breaks": down_closes,
                        "up_wick_breaks": up_wicks, "down_wick_breaks": down_wicks,
                        "upper_tests": touches["upper"], "lower_tests": touches["lower"],
                        "upper_alternations": upper_alternations, "lower_alternations": lower_alternations,
                        "efficiency": efficiency, "drift_ratio": drift / width,
                        "atr_multiple": atr_multiple, "window_start_ts": bars[0][0],
                        "start_ts": covered[0][0], "end_ts": bars[-1][0] + interval,
                    }
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    return None


def detect_range_observation(klines: List[List[float]], th: Dict[str, Any],
                             last_price: Optional[float] = None,
                             as_of_ts: Optional[int] = None) -> Optional[Dict[str, Any]]:
    observation = detect_range(klines, th, last_price=last_price, as_of_ts=as_of_ts)
    if observation:
        return {**observation, "range_mode": "strict", "state": "稳定箱体"}
    return detect_core_range(klines, th, last_price=last_price, as_of_ts=as_of_ts)


def _measure_target(side: str, entry: float, zs_high: float, zs_low: float,
                    breakout_end: float, th: Dict[str, Any]) -> float:
    """量度目标 = **入场位** ± max(中枢高度, 突破幅度×比例)。

    两处偏离教科书，都是被实盘打出来的：

    1. 幅度不再固定用中枢高度。TAKEUSDT（2026-08-03）中枢 [0.02319, 0.02472]
       宽仅 6%，价格一口气冲到 0.03579。固定目标 0.02625 在突破的第一根笔里
       就被吃掉，"空间关"于是判"行情走完"、"盈亏比关"算出 -0.65——妖币启动的
       标准形态（窄整理 + 暴力突破）被系统性拒绝。突破越猛动能越强，
       目标该越远而不是越近。
    2. 锚点从中枢上沿改到入场位。BLESSUSDT（同日）回踩低点 0.017666 远在
       中枢上沿 0.00905 之上，锚在上沿算出的目标 0.015668 **低于入场**，
       盈亏比直接为负。量度的是"从你实际进场的地方还能走多远"，
       锚必须是入场位——这样目标永远在入场的正确一侧。
    """
    zh = zs_high - zs_low
    frac = float(th.get("target_breakout_frac", 0.5))
    if side == "多":
        drive = max(0.0, breakout_end - zs_high)
        return entry + max(zh, drive * frac)
    drive = max(0.0, zs_low - breakout_end)
    return entry - max(zh, drive * frac)


def _buffered_stop(side: str, entry: Optional[float], stop: Optional[float],
                   th: Dict[str, Any]) -> Optional[float]:
    """把结构止损向外推一个按 ATR 缩放的缓冲。"""
    if stop is None or entry is None or entry <= 0:
        return stop
    atr = th.get("atr_pct")
    buffer_pct = max(float(th.get("min_stop_buffer_pct", 0.0)),
                     float(atr or 0.0) * float(
                         th.get("stop_buffer_atr_mult", 0.0)))
    if buffer_pct <= 0:
        return stop
    amount = entry * buffer_pct
    return stop - amount if side == "多" else stop + amount


def _trade_valid(side: str, last: Optional[float], entry: Optional[float],
                 stop: Optional[float], target: Optional[float],
                 min_rr: float, max_entry_drift: float = 0.03,
                 min_reward_pct: float = 0.0,
                 atr_pct_value: Optional[float] = None,
                 min_reward_atr_mult: float = 0.0
                 ) -> "Tuple[bool, str]":
    """结构成立 ≠ 可下单。执行层同时检查失效、时效、空间、赔率和成本噪声：

    1. 失效关：现价已越过止损（ZAMAUSDT 现价跌破一买背驰低点还报 high）；
    2. 入场关：现价已远离结构入场位，限价单无法成交；
    3. 空间关：现价已到/越过量度目标——结构是 8 天窗口里的旧突破，行情早走完
       （KOMAUSDT 暴涨 3.2 倍后仍报入场 0.00787）；
    4. 最低空间和盈亏比关：目标太近或量度目标被突破消耗后止盈可能低于入场（MMTUSDT 止盈 < 入场，
       RLCUSDT 止盈 == 入场，盈亏比 0）。

    任何一关不过就退回观望——宁可漏，不发已死的单子。
    """
    if last is None or entry is None or stop is None:
        return False, "缺现价/入场/止损，无法评估可执行性"
    # 1) 失效关：结构已被击穿
    if side == "多" and last <= stop:
        return False, "现价 %.6g 已破止损 %.6g，结构已失效" % (last, stop)
    if side == "空" and last >= stop:
        return False, "现价 %.6g 已破止损 %.6g，结构已失效" % (last, stop)
    # 2) 入场偏离关：结构给的是"在回踩位入场"，现价离它太远就根本成交不到。
    #    这比旧的"现价已到量度目标"更贴近拒绝的真实理由——目标算错时，
    #    用目标做判据等于错上加错（TAKE 就是被算错的目标判成"行情走完"）。
    #    容差按标的自身 ATR 缩放，不是固定百分比（见 atr_pct 的说明）。
    distance_pct = entry_distance_pct(last, entry)
    if distance_pct is not None and distance_pct > max_entry_drift * 100.0:
        return False, ("现价 %.6g 已偏离结构入场位 %.6g 达 %.1f%%"
                       "（该标的容差 %.1f%%，按自身波动缩放），追进去就是另一笔交易"
                       % (last, entry, distance_pct, max_entry_drift * 100.0))
    # 3) 空间关：现价越过目标才算行情走完（目标现在是动态的，见 _measure_target）
    if target is not None:
        if side == "多" and last >= target:
            return False, "现价 %.6g 已到量度目标 %.6g，行情走完，无追入空间" % (last, target)
        if side == "空" and last <= target:
            return False, "现价 %.6g 已到量度目标 %.6g，行情走完，无追入空间" % (last, target)
    # 4) 最低空间关：目标虽在正确方向，但扣除成本和噪声后不值得占用仓位。
    #    绝对百分比只是下限，较高波动标的还要按自身 ATR 留出空间。
    if target is not None:
        risk = abs(entry - stop)
        reward = (target - entry) if side == "多" else (entry - target)
        if reward <= 0:
            return False, ("量度目标 %.6g 落在入场 %.6g 的反向一侧——中枢过窄、"
                           "目标已被突破吃掉，此结构无可用空间" % (target, entry))
        required_pct = max(
            float(min_reward_pct),
            float(atr_pct_value or 0.0) * float(min_reward_atr_mult))
        reward_pct = reward / entry if entry > 0 else 0.0
        if reward_pct < required_pct:
            return False, ("目标空间 %.2f%% < 最低 %.2f%%，扣除噪声与成本后利润过薄"
                           % (reward_pct * 100.0, required_pct * 100.0))
    # 5) 盈亏比关：只在目标方向合理时才判。目标若落在入场的错误一侧，
    #    说明的是"目标算错了"而不是"盈亏比差"，得单独说清楚。
    if target is not None:
        risk = abs(entry - stop)
        reward = (target - entry) if side == "多" else (entry - target)
        if reward <= 0:
            return False, ("量度目标 %.6g 落在入场 %.6g 的反向一侧——中枢过窄、"
                           "目标已被突破吃掉，此结构无可用空间" % (target, entry))
        if risk <= 0 or reward / risk < min_rr:
            return False, ("盈亏比 %.2f < %.1f（入场 %.6g / 止损 %.6g / 止盈 %.6g），不值得下单"
                           % (reward / risk if risk > 0 else 0.0, min_rr, entry, stop, target))
    return True, ""


def analyze(merged: List[Kbar], bi_list: List[Bi], pivots: List[Pivot],
            last_price: Optional[float], th: Dict[str, Any],
            divergence_evidence: Optional[DivergenceEvidence] = None,
            path_klines=None) -> ChanResult:
    """综合结构给出方向。买卖点映射（简化）:
      底背驰（下跌末端力度衰竭）-> 一买 -> 多
      顶背驰（上涨末端力度衰竭）-> 一卖 -> 空
      突破后回抽进入中枢但不破另一侧 -> 二买/二卖
      价格在中枢上方回踩不破中枢上沿 -> 三买 -> 多
      价格在中枢下方反弹不破中枢下沿 -> 三卖 -> 空
    """
    direction = bi_list[-1].direction if bi_list else "none"
    div = divergence_evidence.kind if divergence_evidence else "none"
    last_pivot = _reference_pivot(bi_list, pivots)
    signal, side, reasons = "none", "观望", []
    entry = stop = target = None
    structure_ts = None

    if div == "底背驰":
        signal, side = "一买", "多"
        low = divergence_evidence.end_value
        structure_ts = divergence_evidence.end_ts
        entry = last_price
        stop = low
        stop = _buffered_stop(side, entry, stop, th)
        target = (bi_list[-2].end_value if len(bi_list) >= 2
                  else (last_pivot.high if last_pivot else None))
        reasons.append(
            "底背驰：价格创新低 %.6g；MACD负柱面积 %.6g→%.6g（比值 %.2f），"
            "峰值比 %.2f，动能衰竭"
            % (low, divergence_evidence.previous_area,
               divergence_evidence.latest_area, divergence_evidence.area_ratio,
               divergence_evidence.peak_ratio))
    elif div == "顶背驰":
        signal, side = "一卖", "空"
        high = divergence_evidence.end_value
        structure_ts = divergence_evidence.end_ts
        entry = last_price
        stop = high
        stop = _buffered_stop(side, entry, stop, th)
        target = (bi_list[-2].end_value if len(bi_list) >= 2
                  else (last_pivot.low if last_pivot else None))
        reasons.append(
            "顶背驰：价格创新高 %.6g；MACD正柱面积 %.6g→%.6g（比值 %.2f），"
            "峰值比 %.2f，动能衰竭"
            % (high, divergence_evidence.previous_area,
               divergence_evidence.latest_area, divergence_evidence.area_ratio,
               divergence_evidence.peak_ratio))

    # 二买/二卖与三买/三卖都要求中枢后的离开笔和回抽笔。
    # 回抽进入中枢但没有穿过另一侧，是二买/二卖；完全不进入中枢，才是
    # 三买/三卖。这样不会把两类不同风险位置混成同一个信号。
    # 旧版只看"价格在中枢外侧"就报三买三卖——last_pivot 可能是很多根 K 线
    # 之前形成的中枢，于是任何上涨/下跌标的都命中（"全是三买"）。真正的三买
    # 需要"突破上沿 + 回踩不破上沿 + 再次向上"的笔结构；三卖为其镜像。
    if last_pivot and last_price is not None and signal == "none":
        zs_high, zs_low = last_pivot.high, last_pivot.low
        zh = zs_high - zs_low
        # >= 不是 >：笔首尾相接，中枢后第一根笔的 start_idx 恰好 == 中枢 end_idx。
        # 用 > 会把它排除掉，而它正是最常见的那根突破笔。
        after = [b for b in bi_list if b.start_idx >= last_pivot.end_idx]

        # 两侧都扫，不看"当前笔方向"。旧版用 direction 门（最新一笔向上才查
        # 三买），但回踩笔本身就是向下的——"回踩为最新一笔"时 direction=down，
        # 三买分支永远进不去：信号被系统性推迟到续涨笔也走完（≥5 根 K 线），
        # 发出来时行情往往已被空间关拦掉。时效完全交给下面的 stale_bis 判断。
        breakout = pullback = None
        for b in after:
            if breakout is None:
                if b.direction == "up" and b.end_value > zs_high:
                    breakout = b
            elif b.direction == "down":
                pullback = b
                break
        breakdown = rebound = None
        for b in after:
            if breakdown is None:
                if b.direction == "down" and b.end_value < zs_low:
                    breakdown = b
            elif b.direction == "up":
                rebound = b
                break

        long_ok = bool(breakout and pullback and pullback.low > zs_high)
        short_ok = bool(breakdown and rebound and rebound.high < zs_low)
        long_two_ok = bool(breakout and pullback and
                           zs_low < pullback.low <= zs_high)
        short_two_ok = bool(breakdown and rebound and
                            zs_low <= rebound.high < zs_high)
        long_candidate = pullback if (long_ok or long_two_ok) else None
        short_candidate = rebound if (short_ok or short_two_ok) else None
        if long_candidate and short_candidate:
            # 两侧同时成立（先跌破又拉回突破之类的剧烈行情）：取确认笔更新的
            # 那侧——旧结构已被后来的走势否定
            if bi_list.index(long_candidate) >= bi_list.index(short_candidate):
                short_ok = short_two_ok = False
            else:
                long_ok = long_two_ok = False

        invalidated = False
        if long_candidate and (long_ok or long_two_ok):
            structural_stop = zs_high if long_ok else zs_low
            buffered_stop = _buffered_stop("多", pullback.low, structural_stop, th)
            raw_breach = any(int(k[0]) >= pullback.end_ts and float(k[3]) <= buffered_stop
                             for k in (path_klines or []))
            if raw_breach or any(b.low <= buffered_stop for b in bi_list[bi_list.index(pullback) + 1:]):
                invalidated = True
                entry, stop = pullback.low, buffered_stop
                target = _measure_target("多", entry, zs_high, zs_low, breakout.end_value, th)
                reasons.append("回踩确认后曾击穿结构止损，旧买点已失效，反弹不能恢复该买点")
                long_ok = long_two_ok = False
        if short_candidate and (short_ok or short_two_ok):
            structural_stop = zs_low if short_ok else zs_high
            buffered_stop = _buffered_stop("空", rebound.high, structural_stop, th)
            raw_breach = any(int(k[0]) >= rebound.end_ts and float(k[2]) >= buffered_stop
                             for k in (path_klines or []))
            if raw_breach or any(b.high >= buffered_stop for b in bi_list[bi_list.index(rebound) + 1:]):
                invalidated = True
                entry, stop = rebound.high, buffered_stop
                target = _measure_target("空", entry, zs_high, zs_low, breakdown.end_value, th)
                reasons.append("反抽确认后曾击穿结构止损，旧卖点已失效，回落不能恢复该卖点")
                short_ok = short_two_ok = False
        if invalidated and not (long_ok or long_two_ok or short_ok or short_two_ok):
            signal, side = "过期结构", "观望"

        if long_ok:
            # 时效：回踩必须是最新一笔或倒数第二笔（其后至多一笔续涨）。
            # 突破+回踩在 8 天窗口里任何位置都"成立"，但回踩完又走了 N 笔
            # 的结构早已是历史——KOMAUSDT 暴涨前的三买在 +90% 后仍被推送。
            stale_bis = len(bi_list) - 1 - bi_list.index(pullback)
            stale_max = int(th.get("stale_bi_max", 3))
            if stale_bis > stale_max:
                reasons.append("三买结构存在但回踩已过时（其后又走了 %d 笔），不追"
                               % stale_bis)
            else:
                signal, side = "三买", "多"
                structure_ts = pullback.end_ts
                entry = pullback.low           # 回踩企稳位入场
                stop = zs_high                 # 跌破中枢上沿 = 三买失效
                stop = _buffered_stop(side, entry, stop, th)
                target = _measure_target("多", entry, zs_high, zs_low,
                                         breakout.end_value, th)
                reasons.append(
                    "突破中枢 [%.6g, %.6g] 至 %.6g，回踩低点 %.6g 未破上沿（三买确认）；"
                    "中枢高度 %.6g，入场 %.6g / 止损 %.6g / 止盈 %.6g"
                    % (zs_low, zs_high, breakout.end_value, pullback.low, zh,
                       entry, stop, target))
        elif short_ok:
            stale_bis = len(bi_list) - 1 - bi_list.index(rebound)
            stale_max = int(th.get("stale_bi_max", 3))
            if stale_bis > stale_max:
                reasons.append("三卖结构存在但反弹已过时（其后又走了 %d 笔），不追"
                               % stale_bis)
            else:
                signal, side = "三卖", "空"
                structure_ts = rebound.end_ts
                entry = rebound.high           # 反弹高点入场
                stop = zs_low                  # 突破中枢下沿 = 三卖失效
                stop = _buffered_stop(side, entry, stop, th)
                target = _measure_target("空", entry, zs_high, zs_low,
                                         breakdown.end_value, th)
                reasons.append(
                    "跌破中枢 [%.6g, %.6g] 至 %.6g，反弹高点 %.6g 未破下沿（三卖确认）；"
                    "中枢高度 %.6g，入场 %.6g / 止损 %.6g / 止盈 %.6g"
                    % (zs_low, zs_high, breakdown.end_value, rebound.high, zh,
                       entry, stop, target))
        elif long_two_ok:
            stale_bis = len(bi_list) - 1 - bi_list.index(pullback)
            stale_max = int(th.get("stale_bi_max", 3))
            if stale_bis > stale_max:
                reasons.append("二买结构存在但中枢回抽已过时（其后又走了 %d 笔），不追"
                               % stale_bis)
            else:
                signal, side = "二买", "多"
                structure_ts = pullback.end_ts
                entry = pullback.low
                stop = zs_low
                stop = _buffered_stop(side, entry, stop, th)
                target = _measure_target("多", entry, zs_high, zs_low,
                                         breakout.end_value, th)
                reasons.append(
                    "突破中枢 [%.6g, %.6g] 至 %.6g，回抽进入中枢至 %.6g 但未破下沿（二买确认）；"
                    "中枢高度 %.6g，入场 %.6g / 止损 %.6g / 止盈 %.6g"
                    % (zs_low, zs_high, breakout.end_value, pullback.low, zh,
                       entry, stop, target))
        elif short_two_ok:
            stale_bis = len(bi_list) - 1 - bi_list.index(rebound)
            stale_max = int(th.get("stale_bi_max", 3))
            if stale_bis > stale_max:
                reasons.append("二卖结构存在但中枢回抽已过时（其后又走了 %d 笔），不追"
                               % stale_bis)
            else:
                signal, side = "二卖", "空"
                structure_ts = rebound.end_ts
                entry = rebound.high
                stop = zs_high
                stop = _buffered_stop(side, entry, stop, th)
                target = _measure_target("空", entry, zs_high, zs_low,
                                         breakdown.end_value, th)
                reasons.append(
                    "跌破中枢 [%.6g, %.6g] 至 %.6g，回抽进入中枢至 %.6g 但未破上沿（二卖确认）；"
                    "中枢高度 %.6g，入场 %.6g / 止损 %.6g / 止盈 %.6g"
                    % (zs_low, zs_high, breakdown.end_value, rebound.high, zh,
                       entry, stop, target))
        elif breakout or breakdown:
            # 单边行情压根不给回踩：BLESSUSDT 从 0.0079 直拉 0.0223（2.8 倍）
            # 全程无像样回撤，三买永不成立，于是最猛的行情反而彻底沉默。
            # 突破幅度够大时升级成"强突破"——仍不可操作（没有回踩就没有
            # 结构性入场位和止损），但要在观察表里显眼，由人决定追不追。
            b = breakout or breakdown
            drive = (abs(b.end_value - (zs_high if breakout else zs_low))
                     / max(zh, 1e-12))
            # 只有**压根没出现回踩笔**才叫单边强突破。回踩出现了但破了边缘，
            # 那是"突破失败"，两码事，不能混为一谈。
            no_retrace = (pullback is None) if breakout else (rebound is None)
            strong = (no_retrace
                      and drive >= float(th.get("strong_breakout_mult", 1.5)))
            word = "突破" if breakout else "跌破"
            edge = zs_high if breakout else zs_low
            if strong:
                breakout_side = "多" if breakout else "空"
                signal, side = "强突破", breakout_side
                entry = last_price
                stop = zs_high if breakout else zs_low
                stop = _buffered_stop(side, entry, stop, th)
                target = _measure_target(side, entry, zs_high, zs_low,
                                         b.end_value, th)
                reasons.append(
                    "**强%s**中枢 [%.6g, %.6g] 至 %.6g（达中枢高度 %.1f 倍），"
                    "单边行情未给回踩——追涨入场 %.6g / 止损 %.6g / 止盈 %.6g"
                    % (word, zs_low, zs_high, b.end_value, drive,
                       entry, stop, target))
            else:
                reasons.append("%s中枢 [%.6g, %.6g] 至 %.6g 但未见%s确认（非三%s）"
                               % (word, zs_low, zs_high, b.end_value,
                                  "回踩" if breakout else "反弹",
                                  "买" if breakout else "卖"))

    # 结构关过了还要过执行关：失效 / 空间 / 盈亏比。任何一关不过退回观望，
    # 拒绝原因写进 reasons（进观察表），可观测但不可操作。
    if signal not in ("none", "过期结构"):
        # 偏离容差 = max(下限, ATR倍数)。下限防止极低波动标的把容差压到 0，
        # ATR 项让高波动标的不被"正常呼吸"误杀。缺 ATR 时退回下限。
        av = th.get("atr_pct")
        drift = entry_drift_limit(th)
        ok, why = _trade_valid(side, last_price, entry, stop, target,
                               float(th.get("min_rr", 1.0)), drift,
                               float(th.get("min_reward_pct", 0.0)),
                               av, float(th.get("min_reward_atr_mult", 0.0)))
        if not ok:
            # 不再退回"无买卖点"——那等于对着热门标的沉默。结构是真的，
            # 只是这个入场位没法用了（TAKE 就是这样被静默丢掉的）。
            # 降级成显式的"过期结构"，带着原始价位进观察表，由人判断。
            reasons.append("%s结构成立但%s——降级为观察" % (signal, why))
            signal, side = "过期结构", "观望"

    if entry is not None and target is not None and entry > 0:
        reward = ((target - entry) if side == "多" else (entry - target))
        risk = abs(entry - stop) if stop is not None else 0.0
        if reward > 0:
            rr = reward / risk if risk > 0 else 0.0
            reasons.append("目标空间 %.2f%% / RR %.2f" % (
                reward / entry * 100.0, rr))

    if not reasons:
        reasons.append("未触发买卖点（%s，无背驰/中枢突破）" % direction)

    return ChanResult(
        n_merged=len(merged), n_fractals=0, n_bi=len(bi_list),
        n_segments=0, n_pivots=len(pivots), last_price=last_price,
        last_pivot=last_pivot,
        direction=direction, divergence=div, signal=signal, side=side,
        reasons=reasons, entry=entry, stop=stop, target=target,
        divergence_evidence=divergence_evidence, structure_ts=structure_ts)


def classify_chanlun(klines: List[List[float]], th: Dict[str, Any],
                     last_price: Optional[float] = None,
                     interval_ms: Optional[int] = None,
                     as_of_ts: Optional[int] = None) -> ChanResult:
    """端到端：K 线序列 -> 结构 -> 方向。供 chanlun.py 策略调用。

    ``last_price`` 传实时 ticker 价。不传则退回最后一根**已收盘** 1h K 线的
    收盘价——最多滞后 1 小时，对一天走 90% 的妖币就是天壤之别（首次实盘推送里
    LAUSDT 的入场价和价格列对不上、KOMAUSDT 入场价只有现价 1/3，都是这个滞后）。
    失效/空间/盈亏比三关都以这个价为准，所以它必须尽可能新。
    """
    klines, _ = sanitize_klines(klines, interval_ms=interval_ms,
                              as_of_ts=as_of_ts)
    merged = merge_klines(klines)
    fractals = find_fractals(merged)
    bi_list = find_bi(fractals, min_klines=int(th.get("bi_min_klines", 5)))
    pivots = find_pivots(bi_list)
    if last_price is None and klines:
        last_price = float(klines[-1][4])
    # 把该标的自身的波动率注入阈值：偏离容差等按它缩放，避免绝对百分比
    # 在跨币截面上失效（BTC 的 3% 与 meme 币的 3% 不是一回事）
    th = dict(th)
    th.setdefault("atr_pct", atr_pct(klines, int(th.get("atr_window", 14))))
    divergence_evidence = macd_divergence(klines, bi_list, th)
    res = analyze(merged, bi_list, pivots, last_price, th, divergence_evidence, path_klines=klines)
    res.n_fractals = len(fractals)
    return res


def classify_chanlun_standard(klines: List[List[float]],
                              th: Dict[str, Any],
                              last_price: Optional[float] = None,
                              interval_ms: Optional[int] = None,
                              as_of_ts: Optional[int] = None) -> ChanResult:
    """严格结构版：笔级可延伸中枢 + 线段级动能背驰。"""
    klines, _ = sanitize_klines(klines, interval_ms=interval_ms,
                              as_of_ts=as_of_ts)
    merged = merge_klines(klines)
    fractals = find_fractals(merged)
    bi_list = find_bi(fractals, min_klines=int(th.get("bi_min_klines", 5)))
    segments = find_segments(
        bi_list, min_bi=int(th.get("segment_min_bi", 3)),
        include_tail=bool(th.get("include_unfinished_segment", True)))
    pivots = find_pivots_extended(bi_list)
    if last_price is None and klines:
        last_price = float(klines[-1][4])

    thresholds = dict(th)
    thresholds.setdefault(
        "atr_pct", atr_pct(klines, int(th.get("atr_window", 14))))
    divergence_evidence, divergence_diagnostic = macd_divergence_diagnostic(
        klines, segments, thresholds)
    res = analyze(merged, bi_list, pivots, last_price, thresholds,
                  divergence_evidence, path_klines=klines)
    res.n_fractals = len(fractals)
    res.n_segments = len(segments)
    res.divergence_diagnostic = divergence_diagnostic
    return res
