"""策略层共享接口：Metrics / Verdict / Strategy 协议。

策略写成纯函数：同输入同输出，不联网不随机，可单测可回测。
所有策略共用同一份 Metrics（字段全集），各策略按需消费；缺数据 -> 跳过用到的规则，
绝不当 0 处理（沿用现有约定）。
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, Callable, Dict, List, Optional


@dataclass
class Metrics:
    """策略输入。所有字段都可 None —— 缺了就跳过用到它的规则。

    单位约定：
      * 涨跌/变化：百分数（12.5 表示 +12.5%）
      * funding_8h_pct：已按结算间隔折算到 8h 口径的百分数
      * basis_pct：(markPrice / indexPrice - 1) * 100
      * taker_buy_ratio / range_position / upper_wick_ratio：0~1 的比例
    """

    symbol: str
    # 价格
    change_24h: Optional[float] = None
    change_4h: Optional[float] = None
    change_1h: Optional[float] = None
    range_24h: Optional[float] = None
    # 原始持仓数量变化（百分数），不可用美元估值变化替代
    oi_change_1h: Optional[float] = None
    oi_change_4h: Optional[float] = None
    oi_change_24h: Optional[float] = None
    oi_usd: Optional[float] = None
    # 资金费率（8h 口径）
    funding_8h_pct: Optional[float] = None
    funding_cap_8h_pct: Optional[float] = None
    funding_floor_8h_pct: Optional[float] = None
    funding_flip: Optional[str] = None          # "neg_to_pos" / "pos_to_neg" / None
    # 基差
    basis_pct: Optional[float] = None
    # 量能与主动买盘
    vol_z: Optional[float] = None
    taker_buy_ratio: Optional[float] = None
    # 位置
    range_position_30d: Optional[float] = None  # 0=30d最低, 1=30d最高
    run_multiple_30d: Optional[float] = None    # 现价 / 30d最低
    upper_wick_ratio: Optional[float] = None
    # 元信息
    age_days: Optional[float] = None
    extras: Dict[str, Any] = field(default_factory=dict)

    def get(self, name: str) -> Optional[float]:
        return getattr(self, name, None)


@dataclass
class Verdict:
    symbol: str
    phase_id: int
    phase: str
    side: str
    trigger: str
    invalidation: str
    confidence: str                     # high / medium / low
    reasons: List[str] = field(default_factory=list)
    confirmations: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    entry_price: Optional[float] = None
    stop_price: Optional[float] = None
    target_price: Optional[float] = None
    entry_mode: Optional[str] = None       # market / limit / next_open（后者使用baseline_execution）
    track_for_backtest: bool = False       # 不可操作，但保留作规则对照样本
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


SIDE_LONG = "多"
SIDE_SHORT = "空"
SIDE_WATCH = "观望"

# 策略模块必须导出的成员；缺任何一个都在 load() 当场失败，不拖到扫描跑一半
REQUIRED_MEMBERS = ("name", "TH", "classify", "is_actionable", "build_metrics")

DEFAULT_KLINE_LIMIT = 50


@dataclass(frozen=True)
class StrategySpec:
    """策略协议的**唯一**定义处：既是文档，也是运行时归一化的结果。

    策略模块本身仍是普通模块（duck-typing，不强制继承），但 ``load()`` 会把它
    折成这个 spec 再交给 scan.py。好处是可选成员的缺省值只写一次：
    以前 scan.py 得写 ``getattr(P, "needs_klines", False)``、
    ``int(getattr(P, "kline_limit", 50))``，缺省值散落在调用点，
    加一个可选钩子就要在编排代码里再补一处 getattr。

    必需成员：
      name           策略标识，写进 signal_log，回测按此分组
      TH             阈值表，随判决一起落盘，保证结论可复现
      classify       Metrics -> Verdict（纯函数）
      is_actionable  Verdict -> bool，能不能进可操作表
      build_metrics  (symbol, row, feat) -> Metrics

    可选成员：
      revision        策略规则版本；同名策略改规则后用于隔离新旧回测样本
      needs_klines   True 时 collect 回传 klines_1h（结构化策略要原始序列）
      kline_limit    1h K 线根数
      render         自定义 Markdown 报告 (results, meta, top, fmt) -> str；
                     缺省用 scan.py 的内置渲染。fmt 提供 usd/pct/price/ts_cst，
                     策略不必各自重写单位换算，也不必 import 渲染层。
    """

    name: str
    TH: Dict[str, Any]
    classify: Callable[[Metrics], Verdict]
    is_actionable: Callable[[Verdict], bool]
    build_metrics: Callable[[str, Dict[str, Any], Dict[str, Any]], Metrics]
    revision: str = "legacy"
    needs_klines: bool = False
    kline_limit: int = DEFAULT_KLINE_LIMIT
    render: Optional[Callable[..., str]] = None
    module: Any = None

    @classmethod
    def from_module(cls, mod: Any) -> "StrategySpec":
        """把策略模块折成 spec，顺便校验协议。

        校验放在加载时而不是调用时：cron 跑的扫描要么一开始就报错退出，
        要么完整跑完，不该在联网采集 90 秒之后才 AttributeError。
        """
        missing = [a for a in REQUIRED_MEMBERS if not hasattr(mod, a)]
        if missing:
            raise AttributeError(
                "策略 %r 缺少协议成员: %s（需提供 %s）"
                % (getattr(mod, "__name__", mod), ", ".join(missing),
                   ", ".join(REQUIRED_MEMBERS)))
        for attr in ("classify", "is_actionable", "build_metrics"):
            if not callable(getattr(mod, attr)):
                raise TypeError("策略 %r 的 %s 不可调用" % (mod.__name__, attr))
        if not isinstance(mod.TH, dict):
            raise TypeError("策略 %r 的 TH 必须是 dict（要随判决落盘）" % mod.__name__)

        render = getattr(mod, "render", None)
        return cls(
            name=str(mod.name),
            TH=mod.TH,
            classify=mod.classify,
            is_actionable=mod.is_actionable,
            build_metrics=mod.build_metrics,
            revision=str(getattr(mod, "revision", "legacy")),
            needs_klines=bool(getattr(mod, "needs_klines", False)),
            kline_limit=int(getattr(mod, "kline_limit", DEFAULT_KLINE_LIMIT)),
            render=render if callable(render) else None,
            module=mod,
        )
