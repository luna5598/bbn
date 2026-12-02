#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""缠论策略：基于 K 线分段结构（笔/中枢/背驰）给方向。

与 phase_v1（多维标量阈值）不同，本策略消费**原始 1h K 线序列**，
通过 chanlun_core 做几何分段后判定买卖点。需要 K 线，故声明 needs_klines=True，
scan.py 会据此让 collect.enrich 回传 klines_1h。

合并/分型/笔严格，中枢用 3 笔重叠；一买使用 1h MACD 面积/峰值背驰，
并要求 15m 已收盘 K 线给出动能反转确认。
置信度默认 low：必须笔数/中枢达标才升 medium/high，
否则 is_actionable 不会放行——避免绝大多数信号都"可操作"。
"""
from __future__ import annotations

import math
from typing import Any, Dict

from strategies.base import Metrics, Verdict, SIDE_LONG, SIDE_SHORT, SIDE_WATCH
from strategies.chanlun_core import (classify_chanlun, confirm_bullish_macd,
                                     sanitize_klines)

name = "chanlun"
revision = "macd_area_15m_v4_structure"
needs_klines = True
kline_limit = 200    # 1h×200 ≈ 8 天，凑够笔/中枢/背驰所需结构

TH: Dict[str, Any] = {
    "bi_min_klines": 5,      # 一笔至少 5 根独立 K 线（含端点，老笔规则）
    "min_bi_medium": 6,      # 背驰类至少这么多笔才升 medium（否则只 low，不可操作）
    "min_bi_high": 10,       # 背驰类笔数更充足才给 high
    "min_pivots": 1,         # 至少 1 个中枢才认三买三卖
    "min_bi_second": 6,      # 二买/二卖至少保留中枢后的回抽结构
    "min_bi_breakout": 8,    # 中枢突破类至少这么多笔才升 medium（结构要够）
    "min_rr": 1.5,           # 盈亏比下限：止盈空间 < 止损距离的单子不发
    "min_reward_pct": 0.03,  # 结构目标至少给入场价 3% 的毛空间
    "min_reward_atr_mult": 0.75,  # 高波动标的至少留出 0.75 个 ATR
    # 一买背驰：最新下跌笔既要创新低，MACD 负柱面积与单柱峰值还必须同时衰减。
    # 同标的同周期相邻笔直接比较，不做跨币归一化；前 40 根只用于 EMA 预热。
    "macd_fast": 12,
    "macd_slow": 26,
    "macd_signal": 9,
    "macd_warmup_bars": 40,
    "div_min_bars": 3,
    "div_area_ratio_max": 0.75,
    "div_peak_ratio_max": 0.85,
    # 一买的 15m 硬确认：低点后近期金叉，且最后 3 根柱连续增强并已翻正。
    "confirm_15m_warmup_bars": 40,
    "confirm_15m_cross_lookback": 6,
    "confirm_15m_rising_bars": 3,
    # 量度目标 = max(中枢高度, 突破幅度×此比例)。固定用中枢高度会让窄中枢+
    # 强突破的目标近到荒谬（TAKE 实测目标在突破第一笔里就被吃掉）。
    "target_breakout_frac": 0.5,
    # 入场偏离容差：**按标的自身 ATR 缩放**，不是固定百分比。
    # 固定 3% 会让 BTC（小时 ATR ~0.3%）过松、meme 币（~8%）几乎全被误杀——
    # 与 taker 绝对阈值 0.45 在高位样本永不触发是同一类截面错误。
    # 实际容差 = clamp(min_entry_drift, atr_pct × mult, max_entry_drift_cap)
    "atr_window": 14,
    "min_entry_drift": 0.015,      # 下限：极低波动标的也要留出成交空间
    "entry_drift_atr_mult": 2.0,   # 允许偏离约 2 个 ATR
    "max_entry_drift_cap": 0.12,   # 上限：再高就不是"同一笔交易"了
    # 突破幅度达中枢高度的此倍数且无回踩 -> 标为"强突破"进观察表（不可操作）
    "strong_breakout_mult": 1.5,
    # 回踩后最多允许多少笔续行情仍视为可追（30 分钟扫描 + 1h K 线下
    # stale_bis=1 只给约 1 小时窗口，快速拉升标的两次扫描间就过期）。
    "stale_bi_max": 3,
}

# 买卖点 -> (phase_id, phase 名, side)
_SIGNAL_MAP = {
    "一买": (1, "一买底背驰", SIDE_LONG),
    "三买": (2, "三买中枢突破", SIDE_LONG),
    "一卖": (3, "一卖顶背驰", SIDE_SHORT),
    "三卖": (4, "三卖中枢跌破", SIDE_SHORT),
    "二买": (7, "二买中枢回抽", SIDE_LONG),
    "二卖": (8, "二卖中枢回抽", SIDE_SHORT),
    # 强突破保留结构价作观察和回测对照，不纳入可操作表。
    "强突破": (5, "强突破追涨", SIDE_LONG),
    # 6 同样不可操作：结构判定成立但入场位已过/空间已尽。显式记下来而不是
    # 退回"无买卖点"——沉默地丢掉热门标的正是 TAKE 那次的教训。
    "过期结构": (6, "结构成立·入场已过", SIDE_WATCH),
}


def _kline_warnings(quality, period):
    warnings = []
    if quality["has_gap"]:
        warnings.append("%s K线存在断档，仅使用断档后的连续区间" % period)
    if quality["invalid_count"] or quality["conflict_count"]:
        warnings.append("%s已排除非法K线%d根、冲突时间点%d个" % (
            period, quality["invalid_count"], quality["conflict_count"]))
    if quality["stale"]:
        warnings.append("最新已收盘%s K线缺失或陈旧，不用于交易" % period)
    return warnings


def _live_price(extras):
    value = (extras or {}).get("last")
    try:
        price = float(value)
        return price if not isinstance(value, bool) and math.isfinite(price) and price > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def classify(m: Metrics) -> Verdict:
    raw_klines = m.extras.get("klines_1h") if m.extras else None
    as_of_ts = m.extras.get("klines_1h_asof_ts") if m.extras else None
    interval_ms = 3_600_000 if as_of_ts is not None else None
    klines, quality = sanitize_klines(raw_klines, interval_ms=interval_ms,
                                    as_of_ts=as_of_ts)
    quality_warnings = _kline_warnings(quality, "1h")
    if not klines or len(klines) < 10:
        return Verdict(m.symbol, 0, "数据不足", SIDE_WATCH, "-", "-", "low",
                       reasons=["K 线不足（需 >=10 根 1h），无法分段"],
                       warnings=quality_warnings, missing=["klines_1h"],
                       diagnostics={"klines_quality": quality})
    # 实时 ticker 价：失效/空间/盈亏比三关以它为准，用 1h 收盘价会滞后一小时
    last = _live_price(m.extras)
    if last is None and as_of_ts is not None:
        return Verdict(m.symbol, 0, "数据不足", SIDE_WATCH, "-", "-", "low",
                       reasons=["缺有效实时报价，不能核对入场与失效"],
                       warnings=quality_warnings, missing=["last"],
                       diagnostics={"klines_quality": quality})
    res = classify_chanlun(klines, TH, last_price=last,
                           interval_ms=interval_ms, as_of_ts=as_of_ts)
    mapped = _SIGNAL_MAP.get(res.signal)
    if not mapped:
        return Verdict(m.symbol, 0, "无买卖点", SIDE_WATCH, "-", "-", "low",
                       reasons=res.reasons,
                       warnings=quality_warnings + ["方向=%s 中枢=%d 笔=%d" % (
                           res.direction, res.n_pivots, res.n_bi)],
                       diagnostics={"klines_quality": quality})
    phase_id, phase, side = mapped

    # 置信度默认 low。1h 一买除了笔数门槛，还必须有 15m 动能确认；缺数据或
    # 未确认都只观察，不能把所谓"确认"做成可有可无的装饰。
    confidence = "low"
    warnings = list(quality_warnings)
    confirmations = []
    missing = []
    confirmation_15m = None
    if res.signal == "一买":
        if res.n_bi >= TH["min_bi_high"]:
            confidence = "high"
        elif res.n_bi >= TH["min_bi_medium"]:
            confidence = "medium"
            warnings.append("笔数 %d 够 medium 但 < %d，背驰结构未达 high" % (res.n_bi, TH["min_bi_high"]))
        else:
            warnings.append("笔数 %d < %d，背驰结构不充分，只观察" % (res.n_bi, TH["min_bi_medium"]))
        ltf_as_of_ts = m.extras.get("klines_15m_asof_ts", as_of_ts)
        klines_15m, ltf_quality = sanitize_klines(
            m.extras.get("klines_15m"),
            interval_ms=900_000 if ltf_as_of_ts is not None else None,
            as_of_ts=ltf_as_of_ts)
        warnings.extend(_kline_warnings(ltf_quality, "15m"))
        if not klines_15m:
            confidence = "low"
            missing.append("klines_15m")
            warnings.append("1h MACD面积背驰成立，但缺15m确认数据，只观察")
        else:
            evidence = res.divergence_evidence
            confirmed, detail = confirm_bullish_macd(
                klines_15m, TH,
                not_before_ts=(evidence.end_ts + (interval_ms or 0)) if evidence else None)
            confirmation_15m = confirmed
            if confirmed:
                confirmations.append(detail)
            else:
                confidence = "low"
                warnings.append("1h MACD面积背驰成立，但%s，只观察" % detail)
    elif res.signal == "一卖":
        # 顶端背驰已被历史回测证实存在左尾风险，暂不作为可操作信号。
        # 置信度封顶 low，仅作观察。这一段在原代码里和"一买"共用一个 if 分支，
        # 结果被笔数门槛升到 high，撤出失效——已拆出独立分支。
        confidence = "low"
        warnings.append("一卖顶背驰存在历史负 edge 与挤空左尾，已撤出可操作表（仅作观察）")
    elif res.signal in ("二买", "二卖"):
        if res.n_pivots < TH["min_pivots"]:
            warnings.append("无中枢，%s不成立" % res.signal)
        elif res.n_bi >= TH.get("min_bi_second", 6):
            confidence = "medium"
        else:
            warnings.append("笔数 %d < %d，%s结构不充分，只观察" % (
                res.n_bi, TH.get("min_bi_second", 6), res.signal))
    elif res.signal == "三卖":
        if res.n_pivots < TH["min_pivots"]:
            confidence = "low"
            warnings.append("无中枢，三卖不成立")
        elif res.n_bi >= TH["min_bi_breakout"]:
            confidence = "medium"
        else:
            warnings.append("笔数 %d < %d，突破结构不充分，只观察" % (res.n_bi, TH["min_bi_breakout"]))
    elif res.signal == "三买":
        if res.n_pivots < TH["min_pivots"]:
            confidence = "low"
            warnings.append("无中枢，三买不成立")
        elif res.n_bi >= TH["min_bi_breakout"]:
            confidence = "medium"
            warnings.append("三买：单笔衰减曲线（T+12h -2.26% → T+120h -7.16%），持有期 ≤12h")
        else:
            warnings.append("笔数 %d < %d，突破结构不充分，只观察" % (res.n_bi, TH["min_bi_breakout"]))
    elif res.signal == "强突破":
        side = res.side
        confidence = "low"
        warnings.append("强突破仅观察，结构价格不构成可执行信号")

    elif res.signal == "过期结构":
        confidence = "low"
        warnings.append("结构有效但入场位已过——如要参与需自行重定入场与止损")

    reason = "%s（%s，%d笔/%d中枢）" % (res.signal, res.reasons[0], res.n_bi, res.n_pivots)

    entry_mode = None
    if res.entry is not None:
        entry_mode = "limit" if res.signal in ("二买", "三买", "二卖", "三卖") else "market"

    def _px(v):
        if v is None:
            return "—"
        if v < 1:
            return "%.6g" % v
        if v < 100:
            return "%.4f" % v
        return format(v, ",.2f")

    parts = []
    if res.entry is not None:
        parts.append("入场 %s" % _px(res.entry))
    if res.stop is not None:
        parts.append("止损 %s" % _px(res.stop))
    if res.target is not None:
        parts.append("止盈 %s" % _px(res.target))
    trigger = "；".join(parts) if parts else "分型确认后入场"
    invalidation = ("止损 %s" % _px(res.stop) if res.stop is not None
                    else "反向分型出现 / 跌破中枢对侧")
    evidence = res.divergence_evidence
    diagnostics = {
        "klines_quality": quality,
        "macd_area_ratio": evidence.area_ratio if evidence else None,
        "macd_peak_ratio": evidence.peak_ratio if evidence else None,
        "confirmation_15m": confirmation_15m,
    }
    return Verdict(
        m.symbol, phase_id, phase, side,
        trigger=trigger if side != SIDE_WATCH else "-",
        invalidation=invalidation if side != SIDE_WATCH else "-",
        confidence=confidence,
        reasons=[reason],
        confirmations=confirmations,
        warnings=warnings,
        missing=missing,
        entry_price=res.entry,
        stop_price=res.stop,
        target_price=res.target,
        entry_mode=entry_mode,
        # 未通过15m门槛的一买不能交易，但必须作为对照留在回测里，否则以后
        # 只能看见通过过滤的样本，无法判断过滤是否真的提升了收益。
        track_for_backtest=res.signal in ("一买", "二买", "三买", "一卖", "二卖", "三卖", "强突破"),
        diagnostics=diagnostics,
    )


def is_actionable(v: Verdict) -> bool:
    return v.phase_id in (1, 2, 3, 4, 7, 8) and v.confidence in ("high", "medium")


def build_metrics(symbol: str, row: Dict[str, Any], feat: Dict[str, Any]) -> Metrics:
    return Metrics(
        symbol=symbol,
        change_24h=row.get("change_24h"),
        oi_change_24h=feat.get("oi_change_24h"),
        funding_8h_pct=row.get("funding_8h_pct"),
        basis_pct=row.get("basis_pct"),
        vol_z=feat.get("vol_z"),
        extras={"klines_1h": feat.get("klines_1h"),
                "klines_1h_asof_ts": feat.get("klines_1h_asof_ts"),
                "last": row.get("last"), "klines_15m": feat.get("klines_15m"),
                "klines_15m_asof_ts": feat.get("klines_15m_asof_ts")},
    )

# --------------------------------------------------------------------------
# 自定义报告：用缠论术语，不套 phase_v1 的幕/OI/费率列
# --------------------------------------------------------------------------
_EMPTY_ROW = ("—",) * 9 + ("当前无缠论买卖点信号",)

_LIFECYCLE_RISK_ORDER = {
    "crash_rebound": 0,
    "breakdown": 1,
    "top_risk": 2,
    "washout": 3,
    "launch": 4,
    "markup": 5,
    "base": 6,
    "unknown": 7,
}
_LIFECYCLE_DEFAULT_HORIZONS = (12, 24, 72)


def _lifecycle_selection(results, top):
    checked = False
    observed = []
    for result in results:
        diagnostics = result["verdict"].get("diagnostics") or {}
        if "lifecycle" not in diagnostics:
            continue
        checked = True
        lifecycle = diagnostics.get("lifecycle")
        if not isinstance(lifecycle, dict) or lifecycle.get("status") != "observed":
            continue
        observed.append((result["symbol"], lifecycle, result))
    observed.sort(key=lambda item: (
        _LIFECYCLE_RISK_ORDER.get(item[1].get("phase_code"), 99),
        -(float(item[2].get("anomaly") or 0.0))))
    return checked, observed, observed[:max(0, top)]


def _lifecycle_replay_text(lifecycle, horizon, fmt):
    replay = lifecycle.get("replay") or {}
    horizons = replay.get("horizons") or {}
    summary = horizons.get(str(horizon)) or horizons.get(horizon)
    if not isinstance(summary, dict):
        return "insufficient·0样本/0币"
    status = summary.get("status") or "insufficient"
    sample_count = summary.get("sample_count") or 0
    symbol_count = summary.get("symbol_count") or 0
    details = []
    median_return = summary.get("median_final_return_pct")
    positive_close = summary.get("positive_close_pct")
    if median_return is not None:
        details.append("中位终值%s" % fmt.pct(median_return, 1, none="—"))
    if positive_close is not None:
        details.append("正收盘%s" % fmt.pct(positive_close, 1, none="—"))
    suffix = "·" + "·".join(details) if details else ""
    return "%s·%d样本/%d币%s" % (status, sample_count, symbol_count, suffix)


def _lifecycle_age_text(lifecycle):
    hours = lifecycle.get("launch_age_hours")
    if hours is None:
        return "未启动"
    if hours >= 48:
        return "%.1fd" % (hours / 24)
    return "%dh" % hours


def _lifecycle_drawdown_text(lifecycle):
    drawdown = lifecycle.get("drawdown_pct")
    if drawdown is None:
        return "—"
    return "-%.1f%%" % max(0.0, drawdown)


def _lifecycle_volume_text(lifecycle):
    ratio = lifecycle.get("current_vs_launch_volume")
    return "—" if ratio is None else "%.2fx" % ratio


def _lifecycle_horizons(selected):
    horizons = set()
    for _, lifecycle, _ in selected:
        replay = lifecycle.get("replay") or {}
        for horizon in replay.get("configured_horizons_hours") or ():
            try:
                horizons.add(int(horizon))
            except (TypeError, ValueError):
                continue
    return tuple(sorted(horizons)) or _LIFECYCLE_DEFAULT_HORIZONS


def render(results, meta, top, fmt):
    """缠论专属 Markdown 报告。

    用买卖点（一买/二买/三买/一卖/二卖/三卖）+ 笔/中枢/背驰的结构状态替代 phase_v1 的
    幕/OI/费率列——那些标量阈值对结构化策略语义错位，塞进同一张表只会全 N/A。
    scan.py 在策略提供 render 时委托到此。

    骨架（抬头/表格/覆盖率段）由 report 提供，本函数只决定**说什么**：
    列名、每格取哪个字段、以及缠论特有的措辞。
    """
    import report as R

    actionable, _ = R.split_top(results, top)
    watch_all = [r for r in results if not r["actionable"]]
    watch = []
    selected = set()
    for phase_id in (1, 7, 2, 3, 8, 4, 5, 6):
        for row in watch_all:
            if row["verdict"].get("phase_id") == phase_id:
                watch.append(row)
                selected.add(id(row))
                break
    watch.extend(row for row in watch_all if id(row) not in selected)
    watch = watch[:top]
    lines = R.scan_header(
        "BN 永续 缠论扫描", meta,
        "信号=缠论买卖点（一买 / 二买 / 三买 / 一卖 / 二卖 / 三卖）；"
        "分数=异常度（自比 z-score，与方向无关）。仅供研究，非投资建议。")

    act_rows = [(
        "**%s**" % r["symbol"], r["verdict"]["phase"], r["verdict"]["side"],
        r["verdict"]["confidence"],
        R.joined(r["verdict"]["reasons"] + r["verdict"].get("confirmations", []),
                 r["verdict"]["warnings"]),
        "%.2f" % r["anomaly"], fmt.price(r["row"].get("last")),
        fmt.pct(r["row"].get("change_24h")),
        r["verdict"]["trigger"], r["verdict"]["invalidation"],
    ) for r in actionable]
    lines += R.section("可操作（一买 / 二买 / 三买 / 一卖 / 二卖 / 三卖 / 强突破追涨，置信 ≥ medium）")
    lines += R.table(
        ("标的", "买卖点", "方向", "置信", "结构", "异常度", "价格", "24h",
         "入场/止损/止盈", "失效"),
        "llcclrrrll", act_rows or [_EMPTY_ROW])

    # 结构状态列优先展示 reasons：被可执行性四关拦下的标的，拒绝原因
    # （"三买结构成立但现价已到量度目标…"）在 reasons 里——这是观察表最有
    # 信息量的内容，不能被 warnings 的"方向=.. 笔=.."盖住；后者挪进备注列。
    def _status(v):
        # 分类名前置：观察表里最该一眼看到的是"这是哪一类"——强突破待确认 /
        # 结构成立·入场已过 / 无买卖点，三者的处置完全不同。
        body = "；".join(v["reasons"]) or "；".join(v["warnings"])
        return ("**【%s】** %s" % (v["phase"], body)) if v["phase_id"] else body

    watch_rows = [(
        r["symbol"], _status(r["verdict"]),
        "%.2f" % r["anomaly"], fmt.pct(r["row"].get("change_24h")),
        fmt.pct(r["row"].get("funding_8h_pct"), 3),
        "；".join(r["verdict"]["warnings"]) or r["verdict"]["phase"],
    ) for r in watch]
    lines += R.section("观察（含未达门槛的买卖点与其他结构状态）")
    lines += R.table(("标的", "结构状态", "异常度", "24h", "费率(8h)", "备注"),
                     "llrrrl", watch_rows)

    selected_ranges = []
    range_items = []
    range_checked = False
    for row in results:
        diagnostics = row["verdict"].get("diagnostics") or {}
        range_checked = range_checked or "range" in diagnostics
        observation = diagnostics.get("range")
        if observation:
            range_items.append((row["symbol"], observation))
    if range_checked:
        range_items.sort(key=lambda item: (
            abs(item[1]["position_pct"] - 50.0),
            min(item[1]["upper_tests"], item[1]["lower_tests"]),
            item[1]["window_hours"]), reverse=True)
        strict_items = [item for item in range_items if item[1].get("range_mode") != "core"]
        core_items = [item for item in range_items if item[1].get("range_mode") == "core"]
        selected_ranges = strict_items[:max(0, min(top, 5))]
        selected_ranges += core_items[:max(0, min(5, top - len(selected_ranges)))]
        lines += R.section("震荡区间观察（1h 箱体，非买卖点）")
        if range_items:
            lines += ["深度池命中 %d 个，展示 %d 个；稳定箱体 %d / 核心整理 %d，分类内上下沿附近优先。" % (
                len(range_items), len(selected_ranges), len(strict_items), len(core_items)), ""]
            range_rows = []
            for symbol, observation in selected_ranges:
                duration = observation.get("duration_hours", observation["window_hours"])
                duration_text = "%s%dh" % ("≥" if observation.get("duration_capped") else "", duration)
                if observation.get("range_mode") == "core":
                    duration_text += "/守界%dh" % observation["recent_containment_hours"]
                range_rows.append((
                    symbol, observation.get("state", "稳定箱体"), duration_text,
                    fmt.price(observation["low"]), fmt.price(observation["high"]),
                    fmt.price(observation["last"]),
                    "%s %.0f%%" % (observation["location"], observation["position_pct"]),
                    "%.2f%%" % observation["width_pct"],
                    "%.2f%%" % observation["upside_pct"],
                    "%.2f%%" % observation["downside_pct"],
                    "上%d/下%d次" % (observation["upper_tests"], observation["lower_tests"]),
                ))
            lines += R.table(
                ("标的", "类型/状态", "覆盖/末段守界", "下沿/支撑", "上沿/压力", "现价", "位置", "箱体宽",
                 "距上沿", "距下沿", "触顶/底"), "lllrrrlrrrl", range_rows)
            periods = ["%s %s–%s" % (
                symbol, R.ts_cst(observation["start_ts"], "%m-%d %H:%M"),
                R.ts_cst(observation["end_ts"], "%m-%d %H:%M"))
                for symbol, observation in selected_ranges
                if observation.get("start_ts") is not None and observation.get("end_ts") is not None]
            if periods:
                lines += ["", "观察覆盖（CST）：" + "；".join(periods) + "。"]
            for symbol, observation in selected_ranges:
                if observation.get("range_mode") == "core":
                    support = observation["support_zone"]
                    resistance = observation["resistance_zone"]
                    lines += ["", "> %s：重复支撑带 %s～%s，重复压力带 %s～%s；"
                              "扩展极值 %s～%s；确认窗口收盘覆盖 %.1f%%；上/下越界收盘 %d/%d 根、"
                              "影线越界 %d/%d 根。核心整理不等于稳定箱体。" % (
                                  symbol, fmt.price(support[0]), fmt.price(support[1]),
                                  fmt.price(resistance[0]), fmt.price(resistance[1]),
                                  fmt.price(observation["extreme_low"]), fmt.price(observation["extreme_high"]),
                                  observation["close_coverage_pct"],
                                  observation["up_close_breaks"], observation["down_close_breaks"],
                                  observation["up_wick_breaks"], observation["down_wick_breaks"])]
            probability_rows = []
            horizon = None
            for symbol, observation in selected_ranges:
                probability = observation.get("breakout_probability") or {}
                horizon = probability.get("horizon_hours", 12)
                estimates = []
                for outcome in ("up", "down", "inside"):
                    value = probability.get(outcome + "_pct")
                    interval = probability.get("ci95", {}).get(outcome)
                    estimates.append("不可估" if value is None else
                                     ("%.1f%% [%.0f–%.0f]" % (value, interval[0], interval[1])
                                      if interval else "%.1f%%" % value))
                probability_rows.append((
                    symbol, *estimates, "%d 个 / %d 币" % (
                        probability.get("sample_count", 0), probability.get("symbol_count", 0))))
            lines += R.section("未来 %dh 首次收盘突破（历史频率估计）" % (horizon or 12), 3)
            lines += R.table(("标的", "先上破", "先下破", "未突破", "同类历史样本"),
                             "lrrrl", probability_rows)
            lines += ["", "> 同类按稳定/核心类型、确认窗口、现价位置、箱体宽度和回箱状态分组；至少30个有效样本、"
                      "覆盖5个品种才显示估计。方括号为近似95%统计区间；同币结果窗口不重叠。"
                      "影线越界不算突破，先上破/先下破/未破互斥。频率来自当前深度池历史，"
                      "尚非经实盘校准的预测，也不代表突破后能持续或交易获利。核心整理与稳定箱体不混用样本，"
                      "统计v2隔离旧版重算；显示值有四舍五入误差。"]
        else:
            lines += ["本轮深度池暂无满足连续 K 线、反复触边和非趋势条件的震荡品种。"]
        lines += ["", "> 位置 0%=下沿、100%=上沿；边界由末6小时之前的K线确定。"
                  "稳定箱体现价越界或近期收盘突破即退出；核心整理要求现价和最近3根收盘回箱，"
                  "有界刺破只作风险标记，持续越界不能恢复观察。距边界只是毛空间，不是止盈承诺；"
                  "触边不等于可入场，窄区间还需考虑手续费和滑点。"
                  "覆盖不等于真实震荡起点；核心覆盖可能含刺破，末段守界另计；≥表示触及历史上限。"
                  "触顶/底指进入边沿20%区域，连续停留只算一次，离开该侧后重返才再计数。"]

    lifecycle_checked, lifecycle_observed, selected_lifecycle = _lifecycle_selection(results, top)
    if lifecycle_checked:
        lines += R.section("4h妖币生命周期观察（非买卖点）")
        if selected_lifecycle:
            horizons = _lifecycle_horizons(selected_lifecycle)
            horizon_title = "/".join("%dh" % horizon for horizon in horizons)
            lines += [
                "深度池已收盘4h观察 %d 个，展示 %d 个；崩盘反弹、结构破坏、顶部风险优先，再按异常度排序。" % (
                    len(lifecycle_observed), len(selected_lifecycle)), ""]
            lifecycle_rows = []
            for symbol, lifecycle, _ in selected_lifecycle:
                replay_text = "；".join(
                    "%dh %s" % (horizon, _lifecycle_replay_text(lifecycle, horizon, fmt))
                    for horizon in horizons)
                lifecycle_rows.append((
                    symbol, lifecycle.get("phase", "阶段不明"),
                    _lifecycle_age_text(lifecycle),
                    _lifecycle_drawdown_text(lifecycle),
                    _lifecycle_volume_text(lifecycle),
                    "%s/%s" % (fmt.price(lifecycle.get("ma25")),
                                fmt.price(lifecycle.get("ma99"))),
                    replay_text,
                ))
            lines += R.table(
                ("标的", "4h阶段", "启动距今", "当前回撤", "当前量/启动量",
                 "MA25/MA99", "历史回放（%s）" % horizon_title),
                "lllrrll", lifecycle_rows)
        else:
            lines += ["本轮深度池暂无可识别的4h生命周期阶段；成交量缺失、历史不足或结构未确认时不强行分类。"]
        lines += ["", "> 仅使用已收盘且连续的4h K线；生命周期是对帖子假设的观察/回放，不是缠论买卖点，"
                  "不改变方向、置信度、入场、止损、止盈或推送链路。"
                  "insufficient=样本不足，descriptive=描述性统计，historical_frequency=历史频率；"
                  "这些结果不是预测或胜率，不能用少量案例硬套。"]

    def volume_multiple(value):
        return "—" if value is None else "%.2fx" % value

    def raw_oi_change(context, period):
        key = "oi_base_change_" + period
        value = context.get(key)
        suffix = "H" if value is not None and context.get(key + "_source") == "exchange_hourly" else ""
        return fmt.pct(value, 1, none="—") + suffix

    def active_delta(context):
        amount = context.get("taker_delta_1h")
        percentage = context.get("taker_delta_pct_1h")
        if amount is None:
            return "—"
        return "%s (%s)" % (fmt.usd(amount), fmt.pct(percentage, 1, none="—"))

    contexts = {row["symbol"]: row for row in results
                if "market_activity" in row["verdict"].get("diagnostics", {})}
    context_rows = []
    context_symbols = []
    for symbol in ([row["symbol"] for row in actionable]
                   + [symbol for symbol, observation in selected_ranges]
                   + [row["symbol"] for row in watch]):
        if symbol in contexts and symbol not in context_symbols:
            context_symbols.append(symbol)
    for symbol in context_symbols[:top]:
        context = contexts[symbol]["verdict"]["diagnostics"]["market_activity"]
        labels = "；".join(context.get("labels") or []) or "数据不足"
        if context.get("missing") and context.get("labels"):
            labels += "；部分数据不足"
        context_rows.append((
            symbol, fmt.usd(context.get("quote_volume_1h")),
            "%s/%s" % (volume_multiple(context.get("volume_ratio_15m")),
                         volume_multiple(context.get("volume_ratio_1h"))),
            "%s/%s" % (raw_oi_change(context, "1h"), raw_oi_change(context, "4h")),
            fmt.pct(context.get("oi_usd_change_1h"), 1, none="—"), active_delta(context), labels,
        ))
    if contexts:
        lines += R.section("量能 / 持仓 / 主动成交辅助（不改变买卖点）")
        lines += R.table(("标的", "成交额1h", "放量15m/1h", "原始OI 1h/4h",
                          "名义OI 1h", "主动差1h", "辅助状态"), "lrrlrrl", context_rows)

    radar = meta.get("radar") or []
    if radar:
        radar_rows = [(
            item["symbol"], item["label"], "%.2f" % item["score"],
            fmt.pct(item.get("change_24h")),
            "%s/%s" % (volume_multiple(item.get("volume_ratio_15m")),
                         volume_multiple(item.get("volume_ratio_1h"))),
            "%s/%s" % (raw_oi_change(item, "1h"), raw_oi_change(item, "4h")),
            active_delta(item),
            "；".join(item.get("reasons") or []),
        ) for item in radar]
        lines += R.section("早期放量雷达 / 潜伏观察（非买卖点，不可直接下单）")
        lines += R.table(
            ("标的", "状态", "雷达分", "24h", "放量15m/1h", "原始OI 1h/4h", "主动差1h", "依据"),
            "llrrllrl", radar_rows)

    if contexts or radar:
        lines += ["", "> 放量倍数=已收盘成交额/此前24根同周期成交额中位数（15m基线6h、1h基线24h），"
                  "目标K线不进入基线，不足24根或断档则不报倍数；不是滚动24h成交额的变化。"
                  "原始OI为交易所持仓数量变化，名义OI为美元估值变化，会受价格影响；"
                  "H标记来自官方整点小时历史，结束时间早于扫描时刻，未标H的来自本地快照。"
                  "主动差=主动买入成交额−主动卖出成交额，括号为差额/总成交额；"
                  "不是资金净流入，OI增加也不能单独判定多空。标签为待回测观察，不调整买卖点、置信度或执行价。"]
        observed_ts = meta.get("ts")
        if observed_ts is not None:
            lines += ["> 量能/主动成交已收盘截至（CST）：15m %s；1h %s。OI按上述来源的实际观测时刻记录，"
                      "不同窗口不视作完全同步。" % (
                          fmt.ts_cst(observed_ts // 900_000 * 900_000, "%m-%d %H:%M"),
                          fmt.ts_cst(observed_ts // 3_600_000 * 3_600_000, "%m-%d %H:%M"))]

    cov, n = meta.get("coverage", {}), meta["universe"]
    deep_n = meta.get("deep_universe", n)
    activity_coverage = []
    if contexts or radar or meta.get("auxiliary_revision"):
        activity_coverage = [("真实成交额15m: %d/%d ｜ 1h: %d/%d ｜ 1h放量基线: %d/%d ｜ "
                              "原始OI Δ1h: %d/%d ｜ 主动成交1h: %d/%d") % (
            cov.get("activity_15m", 0), n, cov.get("activity_1h", 0), n,
            cov.get("activity_ratio_1h", 0), n, cov.get("oi_base_delta_1h", 0), n,
            cov.get("taker_1h", 0), n)]
    lifecycle_coverage = []
    if meta.get("lifecycle_revision"):
        lifecycle_coverage = ["4h生命周期: %d/%d（深度池、仅已收盘）" % (
            cov.get("lifecycle_4h", cov.get("lifecycle", 0)), deep_n)]
    lines += R.coverage_section(
        "数据覆盖",
        [("深度池 K线结构: %d/%d ｜ 30d位置: %d/%d ｜ 雷达池 OI: %d/%d"
          % (cov.get("klines", 0), deep_n, cov.get("position", 0), deep_n,
             cov.get("oi", 0), n)) if deep_n < n else
         ("K线结构: %d/%d ｜ 30d位置: %d/%d ｜ OI: %d/%d"
          % (cov.get("klines", 0), n, cov.get("position", 0), n,
             cov.get("oi", 0), n))] + activity_coverage + lifecycle_coverage,
        meta,
        "缠论分段是纯函数（合并/分型/笔/中枢/背驰），可用历史 K 线直接回测。")
    return "\n".join(lines) + "\n"
