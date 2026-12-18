"""Optional paper risk limit and separate manual USDT linear contract examples."""
from dataclasses import asdict, dataclass
from math import isfinite


@dataclass(frozen=True)
class RiskCap:
    margin_u: float = 250
    leverage: float = 5
    risk_u: float = 75

    def __post_init__(self):
        if not all(isfinite(v) and v > 0 for v in asdict(self).values()):
            raise ValueError("Risk settings must be positive and finite")
        nominal = self.margin_u*self.leverage
        if (not isfinite(nominal) or self.leverage < 1 or self.risk_u >= self.margin_u
                or not 0 < self.risk_u/nominal < 1):
            raise ValueError("Check margin, leverage and loss budget")

    def apply(self, row):
        """Call once after grading. Freeze both distances so restarts never move a stop."""
        nominal = self.margin_u*self.leverage
        opened, structure = row["opened"], row["risk"]
        risk = min(structure, opened*(self.risk_u/nominal))
        direction = 1 if row["side"] == "多" else -1
        row["risk_cap"] = dict(margin_u=self.margin_u, leverage=self.leverage, risk_u=self.risk_u,
                               structure_risk=structure, structure_stop=opened-direction*structure,
                               structure_loss_u=structure/opened*nominal, clipped=risk < structure,
                               stop=opened-direction*risk, initial_loss_u=risk/opened*nominal)
        row["risk"] = risk


@dataclass(frozen=True)
class RiskGuide(RiskCap):
    breakeven_u: float = 25
    lock_trigger_u: float = 100
    lock_u: float = 50
    reduce_u: float = 200

    def __post_init__(self):
        super().__post_init__()
        nominal = self.margin_u*self.leverage
        if (not self.breakeven_u < self.lock_trigger_u < self.reduce_u < nominal
                or self.lock_u >= self.lock_trigger_u):
            raise ValueError("Check ordered profit thresholds against the nominal amount")

    def annotate(self, item, row):
        self._append(item, row["opened"], row["side"],
                     row.get("risk_cap", {}).get("structure_risk", row["risk"]))

    def annotate_break(self, item, close):
        """A confirmed breakout is a price reference only, without a structure stop."""
        self._append(item, close, "多", None)

    def _append(self, item, opened, side, structure):
        nominal = self.margin_u*self.leverage
        direction = 1 if side == "多" else -1

        def target(profit):
            return opened*(1+direction*profit/nominal)

        prices = dict(breakeven_trigger=target(self.breakeven_u), lock_trigger=target(self.lock_trigger_u),
                      lock_stop=target(self.lock_u), reduce_threshold=target(self.reduce_u))
        if not all(map(isfinite, prices.values())):
            return
        guide = dict(**asdict(self), **prices, reference=opened)
        if structure is None:
            guide.update(reference_source="break_close", side=side)
            note = "假设按突破收盘价做多，非成交价"
        else:
            loss = structure/opened*nominal
            if not isfinite(loss):
                return
            guide["initial_loss_u"] = loss
            limit = "，超预算" if loss > self.risk_u else ""
            note = f"到原结构失效位约亏 {loss:.2f}U（预算 {self.risk_u:g}U{limit}）"
        item["risk_guide"] = guide
        item["text"] += (
            f"\n手动参考｜{self.margin_u:g}U × {self.leverage:g}X · {note}"
            f"\n+{self.breakeven_u:g}U @ {prices['breakeven_trigger']:.9g} → 保本 {opened:.9g}"
            f"\n+{self.lock_trigger_u:g}U @ {prices['lock_trigger']:.9g} → 锁 +{self.lock_u:g}U @ {prices['lock_stop']:.9g}"
            f"\n超过 +{self.reduce_u:g}U（参考价 {prices['reduce_threshold']:.9g}）考虑减仓 · 未计费用和滑点")
