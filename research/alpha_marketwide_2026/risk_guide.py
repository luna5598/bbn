"""Display-only USDT linear contract examples, independent of paper exits."""
from dataclasses import asdict, dataclass
from math import isfinite


@dataclass(frozen=True)
class RiskGuide:
    margin_u: float = 250
    leverage: float = 5
    risk_u: float = 75
    breakeven_u: float = 25
    lock_trigger_u: float = 100
    lock_u: float = 50
    reduce_u: float = 200

    def __post_init__(self):
        if not all(isfinite(v) and v > 0 for v in asdict(self).values()):
            raise ValueError("Risk guide settings must be positive and finite")
        nominal = self.margin_u*self.leverage
        if (not isfinite(nominal) or self.leverage < 1 or self.risk_u >= self.margin_u
                or not self.breakeven_u < self.lock_trigger_u < self.reduce_u < nominal
                or self.lock_u >= self.lock_trigger_u):
            raise ValueError("Check margin, leverage, loss budget and ordered profit thresholds")

    def annotate(self, item, row):
        opened = row["opened"]
        nominal = self.margin_u*self.leverage
        direction = 1 if row["side"] == "多" else -1

        def target(profit):
            return opened*(1+direction*profit/nominal)

        loss = row["risk"]/opened*nominal
        prices = dict(breakeven_trigger=target(self.breakeven_u), lock_trigger=target(self.lock_trigger_u),
                      lock_stop=target(self.lock_u), reduce_threshold=target(self.reduce_u))
        if not all(map(isfinite, (loss, *prices.values()))):
            return
        item["risk_guide"] = dict(**asdict(self), **prices, reference=opened, initial_loss_u=loss)
        limit = "，超预算" if loss > self.risk_u else ""
        item["text"] += (
            f"\n手动参考｜{self.margin_u:g}U × {self.leverage:g}X · 到失效位约亏 {loss:.2f}U"
            f"（预算 {self.risk_u:g}U{limit}）"
            f"\n+{self.breakeven_u:g}U @ {prices['breakeven_trigger']:.9g} → 保本 {opened:.9g}"
            f"\n+{self.lock_trigger_u:g}U @ {prices['lock_trigger']:.9g} → 锁 +{self.lock_u:g}U @ {prices['lock_stop']:.9g}"
            f"\n超过 +{self.reduce_u:g}U（参考价 {prices['reduce_threshold']:.9g}）考虑减仓 · 未计费用和滑点")
