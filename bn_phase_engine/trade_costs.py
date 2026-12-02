"""Executed-price fees and slippage for research; actual funding stays unknown."""
import math


def price_costs(entry, exit_price, side="多", fee_pct=.05, slippage_pct=.05):
    if (side not in ("多","空") or not all(math.isfinite(x) for x in
            (entry,exit_price,fee_pct,slippage_pct)) or min(entry,exit_price)<=0
            or fee_pct<0 or not 0<=slippage_pct<100):
        raise ValueError("invalid execution costs")
    slip=slippage_pct/100
    entry_fill=entry*(1+slip if side=="多" else 1-slip)
    exit_fill=exit_price*(1-slip if side=="多" else 1+slip)
    gross=(exit_fill/entry_fill-1)*100*(1 if side=="多" else -1)
    fees=fee_pct*(1+exit_fill/entry_fill)
    return {"entry_fill":entry_fill,"exit_fill":exit_fill,
            "fees_pct_of_entry_notional":fees,"net_before_funding_pct":gross-fees,
            "actual_funding_cost_pct":None}


def stress_cost_pct(hours, adverse_pct_per_8h):
    """Time-proportional adverse scenario, not historical settlement accounting."""
    if hours<0 or adverse_pct_per_8h<0 or not all(math.isfinite(x) for x in (hours,adverse_pct_per_8h)):
        raise ValueError("invalid funding sensitivity")
    return hours/8*adverse_pct_per_8h
