#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""严格结构版缠论策略。

结构链路为：K线包含合并 -> 分型 -> 笔 -> 可延伸中枢 -> 买卖点；
线段用于动能背驰的比较对象，15m 次级别用于方向联立。与旧 ``chanlun``
相比，本版本不再把三笔硬切当中枢，并区分二买/二卖与三买/三卖。旧策略保留为 A/B 基线。
"""
from __future__ import annotations

from typing import Any, Dict

from market_activity import FIELDS, build_context, number

from strategies import chanlun as chanlun_v1
from strategies.base import Metrics, Verdict, SIDE_LONG, SIDE_SHORT, SIDE_WATCH
from strategies.range_stats import build_breakout_statistics, estimate_breakout
from strategies.lifecycle import REVISION as LIFECYCLE_REVISION
from strategies.lifecycle import build_observations
from strategies.chanlun_core import (
    atr_pct,
    classify_chanlun_standard,
    confirm_bullish_macd,
    detect_range_observation,
    entry_distance_pct,
    entry_drift_limit,
    sanitize_klines,
    _trade_valid,
)


name = "chanlun_standard"
revision = "segment_pivot_ltf_v7"
lifecycle_revision = LIFECYCLE_REVISION
radar_revision = "all_pool_impulse_v2"
needs_klines = True
needs_market_activity = True
kline_limit = 200

TH: Dict[str, Any] = {
    **chanlun_v1.TH,
    "segment_min_bi": 3,
    "include_unfinished_segment": True,
    "div_min_moves": 3,
    "min_segments_medium": 2,
    "min_segments_high": 3,
    "require_ltf_alignment": True,
    "ltf_confirmation": "point",
    "entry_style": "limit",
    # 严格版只接受仍靠近结构价的机会；高波动放宽也不能超过 6%。
    "max_entry_drift_cap": 0.06,
    "stop_buffer_atr_mult": 0.25,
    "min_stop_buffer_pct": 0.001,
    "range_windows": (48, 24),
    "range_recent_bars": 6,
    "range_min_width_pct": 0.01,
    "range_max_width_pct": 0.20,
    "range_wick_buffer_frac": 0.05,
    "range_max_efficiency": 0.30,
    "range_max_drift_frac": 0.35,
    "range_min_atr_multiple": 3.0,
    "range_edge_frac": 0.20,
    "range_min_tests": 2,
    "range_core_cluster_atr": 0.5,
    "range_core_retest_bars": 3,
    "range_core_retest_withdrawal_frac": 0.30,
    "range_core_max_width_pct": 0.50,
    "range_core_min_atr_multiple": 2.0,
    "range_core_min_close_coverage": 0.80,
    "range_core_max_outside_run": 2,
    "range_core_reentry_bars": 3,
    "range_history_hours": 1440,
    "range_probability_horizon_hours": 12,
    "range_probability_min_samples": 30,
    "range_probability_min_symbols": 5,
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

_SIGNAL_MAP = chanlun_v1._SIGNAL_MAP
_LONG_SIGNALS = {"一买", "二买", "三买"}
_SHORT_SIGNALS = {"一卖", "二卖", "三卖"}


def _ltf_result(klines_15m, as_of_ts=None, parameters=None):
    interval_ms = 900_000 if as_of_ts is not None else None
    cleaned, quality = sanitize_klines(klines_15m, interval_ms=interval_ms,
                                     as_of_ts=as_of_ts)
    if not cleaned or len(cleaned) < 60:
        return None, "15m K线不足（需 >=60 根已收盘K线）", cleaned, quality
    # 6% 是严格版 1h 交易执行关；15m 在这里仅负责买卖点联立确认，
    # 沿用旧执行上限，避免上层收紧偏离规则意外改变低周期确认样本。
    ltf_thresholds = dict(TH if parameters is None else parameters)
    ltf_thresholds["max_entry_drift_cap"] = chanlun_v1.TH.get(
        "max_entry_drift_cap", 0.12)
    if ltf_thresholds.get("ltf_confirmation") == "macd":
        return None, None, cleaned, quality
    result = classify_chanlun_standard(
        cleaned, ltf_thresholds, interval_ms=interval_ms, as_of_ts=as_of_ts)
    return result, None, cleaned, quality


def _aligned(result, side: str) -> bool:
    if result is None:
        return False
    if side == SIDE_LONG:
        return result.signal in _LONG_SIGNALS
    if side == SIDE_SHORT:
        return result.signal in _SHORT_SIGNALS
    return False


def _ltf_alignment(result, side: str) -> str:
    """区分低周期已确认、同向待成点和方向相反。"""
    if side not in (SIDE_LONG, SIDE_SHORT):
        return "not_applicable"
    if result is None:
        return "missing"
    if _aligned(result, side):
        return "confirmed"
    expected = "up" if side == SIDE_LONG else "down"
    if result.direction == expected:
        return "same_direction"
    if result.direction in ("up", "down"):
        return "opposite_direction"
    return "unknown"


def _ltf_warning(result, side: str) -> str:
    alignment = _ltf_alignment(result, side)
    if alignment == "same_direction":
        return "15m方向同向但尚未形成买卖点"
    if alignment == "opposite_direction":
        return "15m方向相反"
    return "15m次级别未同向确认"


def confirm_lower_timeframe(result, side, bars, th):
    """Researchable confirmation contract; direction alone is never sufficient."""
    mode = th.get("ltf_confirmation", "point")
    if mode == "point":
        return _aligned(result, side), _ltf_warning(result, side)
    if mode != "macd":
        raise ValueError("unknown lower-timeframe confirmation: %s" % mode)
    if side not in (SIDE_LONG, SIDE_SHORT) or not bars:
        return False, "缺15m动能确认"
    if side == SIDE_SHORT:
        ceiling = 2 * max(bar[2] for bar in bars)
        bars = [[bar[0], ceiling-bar[1], ceiling-bar[3], ceiling-bar[2], ceiling-bar[4]]
                for bar in bars]
    confirmed, detail = confirm_bullish_macd(bars, th)
    if side == SIDE_LONG:
        return confirmed, detail
    return confirmed, ("15m MACD死叉且负柱连续增强" if confirmed
                        else "15m未出现近期MACD死叉与连续增强负柱")


def _execution_diagnostics(result, last, thresholds: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "entry_distance_pct": (entry_distance_pct(last, result.entry)
                                if result is not None else None),
        "entry_drift_limit_pct": entry_drift_limit(thresholds) * 100.0,
        "signal_stage": result.signal if result is not None else "data_insufficient",
        "structure_ts": getattr(result, "structure_ts", None),
        "ltf_alignment": None,
    }


def _divergence_diagnostics(result) -> Dict[str, Any]:
    diagnostic = result.divergence_diagnostic
    return {
        "structure_direction": result.direction,
        "n_segments": result.n_segments,
        "n_bi": result.n_bi,
        "n_pivots": result.n_pivots,
        "divergence_stage": diagnostic.stage if diagnostic else None,
        "divergence_move_count": diagnostic.move_count if diagnostic else None,
        "divergence_latest_direction": (
            diagnostic.latest_direction if diagnostic else None),
        "divergence_previous_found": (
            diagnostic.previous_found if diagnostic else None),
        "divergence_kind": diagnostic.kind if diagnostic else None,
        "divergence_area_ratio": diagnostic.area_ratio if diagnostic else None,
        "divergence_peak_ratio": diagnostic.peak_ratio if diagnostic else None,
    }


def _diagnostics(values: Dict[str, Any], lifecycle: Any) -> Dict[str, Any]:
    if lifecycle is not None:
        values["lifecycle"] = lifecycle
    return values


def classify(m: Metrics, parameters=None, observe=True) -> Verdict:
    th = {**TH, **(parameters or {})}
    raw_klines = m.extras.get("klines_1h") if m.extras else None
    as_of_ts = m.extras.get("klines_1h_asof_ts") if m.extras else None
    interval_ms = 3_600_000 if as_of_ts is not None else None
    klines, quality = sanitize_klines(raw_klines, interval_ms=interval_ms,
                                    as_of_ts=as_of_ts)
    quality_warnings = chanlun_v1._kline_warnings(quality, "1h")
    last = chanlun_v1._live_price(m.extras)
    market_context = (m.extras or {}).get("market_activity") or build_context({}, {})
    lifecycle = (m.extras or {}).get("lifecycle")
    range_observation = detect_range_observation(
        (m.extras.get("range_klines_1h") if m.extras else None) or raw_klines or [],
        th, last_price=last,
        as_of_ts=(m.extras.get("range_asof_ts") or m.extras.get("klines_1h_asof_ts"))
        if m.extras else None) if observe else None
    if range_observation:
        range_observation["breakout_probability"] = estimate_breakout(
            range_observation, m.extras.get("range_breakout_statistics"), th)
    diagnostics = {"range": range_observation, "market_activity": market_context,
                   "klines_quality": quality}
    if not klines or len(klines) < 60:
        return Verdict(
            m.symbol, 0, "数据不足", SIDE_WATCH, "-", "-", "low",
            reasons=["K 线不足（需 >=60 根 1h），无法构建线段级结构"],
            warnings=quality_warnings, missing=["klines_1h"],
            diagnostics=_diagnostics({
                **_execution_diagnostics(None, last, th), **diagnostics,
            }, lifecycle))
    if last is None and as_of_ts is not None:
        return Verdict(
            m.symbol, 0, "数据不足", SIDE_WATCH, "-", "-", "low",
            reasons=["缺有效实时报价，不能核对入场与失效"],
            warnings=quality_warnings, missing=["last"],
            diagnostics=_diagnostics({
                **_execution_diagnostics(None, last, th), **diagnostics,
            }, lifecycle))

    thresholds = dict(th)
    thresholds.setdefault("atr_pct", atr_pct(klines, int(th.get("atr_window", 14))))
    result = classify_chanlun_standard(
        klines, thresholds, last_price=last, interval_ms=interval_ms,
        as_of_ts=as_of_ts)
    if (th.get("entry_style") == "market" and result.signal in ("二买", "二卖", "三买", "三卖")
            and last is not None):
        valid, detail = _trade_valid(result.side, last, last, result.stop, result.target,
            float(th["min_rr"]), entry_drift_limit(th), float(th["min_reward_pct"]),
            thresholds.get("atr_pct"), float(th["min_reward_atr_mult"]))
        if valid:
            result.entry = last
        else:
            result.signal, result.side = "过期结构", SIDE_WATCH
            result.reasons.append("现价执行空间不足：" + detail)
    execution_diagnostics = _execution_diagnostics(result, last, thresholds)
    mapped = _SIGNAL_MAP.get(result.signal)
    if not mapped:
        return Verdict(
            m.symbol, 0, "无买卖点", SIDE_WATCH, "-", "-", "low",
            reasons=result.reasons,
            warnings=quality_warnings + ["方向=%s 线段=%d 笔=%d 中枢=%d" % (
                result.direction, result.n_segments, result.n_bi,
                result.n_pivots)],
            diagnostics=_diagnostics(
                {**_divergence_diagnostics(result), **execution_diagnostics,
                 **diagnostics}, lifecycle))

    phase_id, phase, side = mapped
    confidence = "low"
    warnings = list(quality_warnings)
    confirmations = []
    missing = []
    raw_klines_15m = m.extras.get("klines_15m") if m.extras else None
    ltf_as_of_ts = m.extras.get("klines_15m_asof_ts") if m.extras else None
    if ltf_as_of_ts is None:
        ltf_as_of_ts = as_of_ts
    ltf, ltf_error, klines_15m, ltf_quality = _ltf_result(
        raw_klines_15m, ltf_as_of_ts, th)

    if not klines_15m:
        missing.append("klines_15m")
    if ltf_error:
        warnings.append(ltf_error)
    warnings.extend(chanlun_v1._kline_warnings(ltf_quality, "15m"))
    anchor = getattr(result, "structure_ts", None)
    if (anchor is not None and result.stop is not None
            and result.signal in ("一买", "二买", "三买", "二卖", "三卖")
            and any(int(k[0]) >= anchor and (k[3] <= result.stop if side == SIDE_LONG
                                           else k[2] >= result.stop) for k in klines_15m)):
        result.signal, result.side = "过期结构", SIDE_WATCH
        result.reasons.insert(0, "结构形成后已收盘15m路径曾触及止损，旧买卖点失效")
        phase_id, phase, side = _SIGNAL_MAP["过期结构"]
        execution_diagnostics["signal_stage"] = "过期结构"
    ltf_alignment = _ltf_alignment(ltf, side)
    ltf_confirmed, ltf_detail = confirm_lower_timeframe(ltf, side, klines_15m, th)
    if th.get("ltf_confirmation") == "macd":
        ltf_alignment = "confirmed_macd" if ltf_confirmed else "macd_unconfirmed"

    if result.signal == "一买":
        if result.n_segments >= th["min_segments_high"]:
            confidence = "high"
        elif result.n_segments >= th["min_segments_medium"]:
            confidence = "medium"
            warnings.append("线段 %d 够 medium 但 < %d" % (
                result.n_segments, th["min_segments_high"]))
        else:
            warnings.append("线段 %d < %d，结构不充分" % (
                result.n_segments, th["min_segments_medium"]))

        if klines_15m:
            evidence = result.divergence_evidence
            confirmed, detail = confirm_bullish_macd(
                klines_15m, th,
                not_before_ts=(evidence.end_ts + (interval_ms or 0)) if evidence else None)
            if confirmed:
                confirmations.append(detail)
            else:
                confidence = "low"
                warnings.append("1h面积背驰成立，但%s" % detail)
        else:
            confidence = "low"
            warnings.append("1h面积背驰成立，但缺有效15m动能确认，只观察")

        if th["require_ltf_alignment"] and not ltf_confirmed:
            confidence = "low"
            warnings.append(ltf_detail)
    elif result.signal in ("二买", "二卖"):
        enough = (result.n_pivots >= th["min_pivots"]
                  and result.n_bi >= th.get("min_bi_second", 6)
                  and result.n_segments >= th["min_segments_medium"])
        if not enough:
            warnings.append("二级买卖点结构未达标：%d线段/%d笔/%d中枢" % (
                result.n_segments, result.n_bi, result.n_pivots))
        elif th["require_ltf_alignment"] and not ltf_confirmed:
            warnings.append(ltf_detail)
        else:
            confidence = "medium"
    elif result.signal == "一卖":
        warnings.append("一卖历史负 edge 未消除，仅观察")
    elif result.signal == "三卖":
        warnings.append("三卖仅观察，保留结构价作独立回测对照")
    elif result.signal == "三买":
        enough = (result.n_pivots >= th["min_pivots"]
                  and result.n_bi >= th["min_bi_breakout"])
        if not enough:
            warnings.append("笔 %d/线段 %d/中枢 %d 未达标" % (
                result.n_bi, result.n_segments, result.n_pivots))
        elif th["require_ltf_alignment"] and not ltf_confirmed:
            warnings.append(ltf_detail)
        else:
            confidence = "medium"
            if result.signal == "三买":
                warnings.append("三买仍需新版本独立积累回测样本")
    elif result.signal == "强突破":
        side = result.side
        confidence = "low"
        warnings.append("强突破仅观察，结构价格不构成可执行信号")

    reason = "%s（%s，%d线段/%d笔/%d中枢）" % (
        result.signal, result.reasons[0], result.n_segments, result.n_bi,
        result.n_pivots)
    entry_mode = None
    if result.entry is not None:
        entry_mode = ("limit" if th.get("entry_style", "limit") == "limit" and result.signal in ("二买", "三买", "二卖", "三卖")
                      else "market")

    def price(value):
        if value is None:
            return "—"
        if value < 1:
            return "%.6g" % value
        if value < 100:
            return "%.4f" % value
        return format(value, ",.2f")

    parts = []
    if result.entry is not None:
        parts.append("入场 %s" % price(result.entry))
    if result.stop is not None:
        parts.append("止损 %s" % price(result.stop))
    if result.target is not None:
        parts.append("止盈 %s" % price(result.target))
    trigger = "；".join(parts) if parts else "线段确认后入场"
    invalidation = ("止损 %s" % price(result.stop)
                    if result.stop is not None else "反向线段破坏")
    evidence = result.divergence_evidence

    return Verdict(
        m.symbol, phase_id, phase, side,
        trigger=trigger if side != SIDE_WATCH else "-",
        invalidation=invalidation if side != SIDE_WATCH else "-",
        confidence=confidence,
        reasons=[reason],
        confirmations=confirmations,
        warnings=warnings,
        missing=missing,
        entry_price=result.entry,
        stop_price=result.stop,
        target_price=result.target,
        entry_mode=entry_mode,
        track_for_backtest=result.signal in (
            "一买", "二买", "三买", "一卖", "二卖", "三卖", "强突破"),
        diagnostics=_diagnostics({
            **execution_diagnostics,
            **diagnostics,
            "ltf_klines_quality": ltf_quality,
            "n_segments": result.n_segments,
            "n_bi": result.n_bi,
            "divergence_stage": (
                result.divergence_diagnostic.stage
                if result.divergence_diagnostic else None),
            "divergence_area_ratio": (
                result.divergence_diagnostic.area_ratio
                if result.divergence_diagnostic else None),
            "divergence_peak_ratio": (
                result.divergence_diagnostic.peak_ratio
                if result.divergence_diagnostic else None),
            "macd_area_ratio": evidence.area_ratio if evidence else None,
            "macd_peak_ratio": evidence.peak_ratio if evidence else None,
            "ltf_signal": ltf.signal if ltf else None,
            "ltf_direction": ltf.direction if ltf else None,
            "ltf_alignment": ltf_alignment,
        }, lifecycle))


def is_actionable(v: Verdict) -> bool:
    return v.phase_id in (1, 2, 7, 8) and v.confidence in ("high", "medium")


def build_metrics(symbol: str, row: Dict[str, Any], feat: Dict[str, Any]) -> Metrics:
    metrics = chanlun_v1.build_metrics(symbol, row, feat)
    metrics.extras["range_klines_1h"] = feat.get("range_klines_1h")
    metrics.extras["range_asof_ts"] = feat.get("range_asof_ts")
    metrics.extras["range_breakout_statistics"] = feat.get("range_breakout_statistics")
    metrics.extras["market_activity"] = build_context(row, feat)
    metrics.extras["lifecycle"] = feat.get("lifecycle")
    return metrics


def build_range_statistics(histories, as_of_ts):
    return build_breakout_statistics(histories, TH, as_of_ts)


def build_lifecycle_observations(histories, as_of_ts):
    return build_observations(histories, TH, as_of_ts)


def radar_rank_key(item):
    return (item["stage"] == "impulse", item["score"],
            max(item.get("volume_ratio_15m") or 0.0,item.get("volume_ratio_1h") or 0.0),
            item.get("oi_base_change_1h") or 0.0,item["symbol"])


def build_radar(rows: Dict[str, Dict[str, Any]],
                features: Dict[str, Dict[str, Any]],
                deep_min_volume: float, top: int = 8):
    """全关注池量价/OI异动；放量突破独立于缠论确认，只作观察。

    deep_min_volume 仅标注所在池，不是雷达上限。缩仓也可能伴随强行情，
    因此原始OI只作补充，不作为突破报警的必要条件。
    """
    if top <= 0:
        return []
    candidates = []
    for symbol, row in rows.items():
        quote_volume = number(row.get("quote_vol_24h"))
        if quote_volume is None or quote_volume <= 0:
            continue
        feature = features.get(symbol) or {}
        volume_ratio_15m = number(feature.get("volume_ratio_15m"))
        volume_ratio_1h = number(feature.get("volume_ratio_1h"))
        oi_change_1h = number(feature.get("oi_base_change_1h"))
        oi_change_4h = number(feature.get("oi_base_change_4h"))
        score = 0.0
        reasons = []

        known_ratios = [ratio for ratio in (volume_ratio_15m, volume_ratio_1h) if ratio is not None]
        expanding = bool(known_ratios and max(known_ratios) >= 1.5)
        if expanding:
            score += min(5.0, (max(known_ratios) - 1.0) * 3.0)
            for period, ratio in (("15m", volume_ratio_15m), ("1h", volume_ratio_1h)):
                if ratio is not None:
                    reasons.append("已收盘成交额%s %.2f倍" % (period, ratio))
        if oi_change_1h is not None and oi_change_1h >= 2.0:
            score += min(2.5, oi_change_1h / 2.0)
            reasons.append("原始OI 1h %+0.1f%%" % oi_change_1h)
        if oi_change_4h is not None and oi_change_4h >= 5.0:
            score += min(2.0, oi_change_4h / 5.0)
            reasons.append("原始OI 4h %+0.1f%%" % oi_change_4h)
        if not reasons or score < 1.5:
            continue

        impulse_period, side = None, None
        for period, ratio, min_ratio, min_move in (("15m", volume_ratio_15m, 3, 2),
                                                   ("1h", volume_ratio_1h, 2, 3)):
            move = number(feature.get("price_change_" + period))
            breakout = feature.get("range_breakout_" + period)
            if (ratio is not None and ratio >= min_ratio and move is not None
                    and ((move >= min_move and breakout == "up")
                         or (move <= -min_move and breakout == "down"))):
                impulse_period, side = period, "多" if move > 0 else "空"
                reasons.append("%s已收盘%+.2f%%并突破此前24根区间" % (period, move))
                score += 4
                break
        change_24h = number(row.get("change_24h"))
        oi_accumulating = ((oi_change_1h is not None and oi_change_1h >= 0.5)
                           or (oi_change_4h is not None and oi_change_4h >= 2.0))
        if impulse_period:
            label = "向上放量突破观察" if side == "多" else "向下放量破位观察"
            if oi_change_1h is None and oi_change_4h is None:
                reasons.append("原始OI缺失，突破方向仅来自已收盘价格")
        elif (change_24h is not None and -8.0 <= change_24h <= 8.0
                and oi_accumulating):
            label = "潜伏观察"
        elif expanding and change_24h is not None and change_24h > 8.0 and oi_accumulating:
            label = "放量启动观察"
        elif expanding:
            label = "放量换手观察"
            reasons.append("原始OI缺失，不能判断增仓" if oi_change_1h is None and oi_change_4h is None
                           else "原始OI未明显增加，先观察")
        else:
            label = "增仓异动观察"
        market_context = build_context(row, feature)
        reasons.extend(label for label in market_context["labels"] if "主动" in label)
        candidates.append({
            "symbol": symbol,
            "revision": radar_revision,
            "stage": "impulse" if impulse_period else "activity",
            "side": side,
            "impulse_period": impulse_period,
            "pool": "deep" if quote_volume >= deep_min_volume else "light",
            "label": label,
            "score": round(score, 2),
            "change_24h": change_24h,
            "quote_volume_24h": quote_volume,
            **{key: feature.get(key) for key in FIELDS},
            "market_activity": market_context,
            "reasons": reasons,
        })

    candidates.sort(key=radar_rank_key, reverse=True)
    return candidates[:top]


render = chanlun_v1.render
