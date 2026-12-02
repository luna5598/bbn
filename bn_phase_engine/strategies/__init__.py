"""可插拔策略包。

每个策略模块实现 base.Strategy 协议:
  * Metrics   —— 输入数据类（共享 base.Metrics，策略按需消费字段）
  * classify(Metrics) -> Verdict
  * is_actionable(Verdict) -> bool
  * TH: dict               —— 阈值表（供 signal_log 记录复现）
  * name: str              —— 策略名（写进日志，回测按此分组）

scan.py 通过 --strategy <name> 动态加载 strategies.<name>。
"""
from . import base  # noqa: F401
from .base import StrategySpec

REGISTRY = ("phase_v1", "momentum", "chanlun", "chanlun_standard",
            "shortline_v1", "chanlun_candidate", "trend_breakout_v1", "range_reversion_v1")


def load(name: str) -> StrategySpec:
    """按名字加载策略，返回归一化的 ``StrategySpec``。

    返回 spec 而不是裸模块：可选成员（needs_klines / kline_limit / render）
    的缺省值在 spec 里定义一次，编排层拿到的永远是填好的字段，
    不必在调用点重复 ``getattr(mod, ..., 默认值)``。
    """
    import importlib
    if name not in REGISTRY:
        raise ValueError("未知策略 %r，可选: %s" % (name, ", ".join(REGISTRY)))
    return StrategySpec.from_module(importlib.import_module("strategies." + name))
