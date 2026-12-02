"""Cash-reserved long-only portfolio, marked on completed 15m bars.

One unresolved accepted execution or missing valuation invalidates the portfolio
result; unknown paths cannot be silently removed as if no trade had occurred.
"""
from collections import Counter
import math

from trade_costs import price_costs, stress_cost_pct

Q,H=900000,3600000


def evaluate(events,series,start,end,parameters,fee_pct=.05,slippage_pct=.05,funding_stress=.0):
    initial=float(parameters["initial_equity"]);cash=initial
    active={};ledger=[];curve=[];counts=Counter();failures=[]
    scheduled={}
    for event in events:
        if not start<=event["entry_ts"]<end:
            continue
        scheduled.setdefault(event["entry_ts"],[]).append(event)
    def value(now):
        total=cash
        for symbol,pos in active.items():
            bar=series[symbol].get(now-Q)
            if bar is None and now!=pos["entry_ts"]:
                failures.append({"symbol":symbol,"ts":now,"reason":"missing_mark_to_market"})
                return None
            raw_price=(pos["event"]["execution"]["fill_price"] if now==pos["entry_ts"] else bar[4])
            close=raw_price*(1-slippage_pct/100)
            total+=pos["quantity"]*close*(1-fee_pct/100)
            total-=pos["notional"]*stress_cost_pct((now-pos["entry_ts"])/H,funding_stress)/100
        return total
    for ts in range(start,end+Q,Q):
        for symbol,pos in list(active.items()):
            result=pos["event"]["execution"]
            if result.get("gross_return") is None:
                continue
            if result["exit_ts_max"]<=ts:
                costs=price_costs(result["fill_price"],result["exit_price"],"多",fee_pct,slippage_pct)
                hours=(result["exit_ts_max"]-pos["entry_ts"])/H
                stress=pos["notional"]*stress_cost_pct(hours,funding_stress)/100
                proceeds=pos["quantity"]*costs["exit_fill"]*(1-fee_pct/100)-stress
                cash+=proceeds
                net_pct=costs["net_before_funding_pct"]-stress_cost_pct(hours,funding_stress)
                ledger.append({"symbol":symbol,"entry_ts":pos["entry_ts"],"exit_ts":result["exit_ts_max"],
                    "notional":pos["notional"],"net_pct_in_funding_scenario":net_pct,
                    "pnl":proceeds-pos["notional"]*(1+fee_pct/100),"reason":result["reason"]})
                del active[symbol]
        equity=value(ts)
        if equity is None:
            break
        for event in sorted(scheduled.get(ts,[]),key=lambda e:(e.get("order",0),e["symbol"])):
            symbol=event["symbol"];counts["attempts"]+=1
            if event.get("side")!="多":
                raise ValueError("this portfolio supports long positions only")
            if symbol in active:
                counts["same_symbol_busy"]+=1;continue
            if len(active)>=parameters["max_positions"]:
                counts["capacity_rejected"]+=1;continue
            result=event["execution"]
            if result.get("fill_price") is None:
                if result.get("reason")=="invalid_levels":
                    counts["causal_invalid_risk_rejected"]+=1
                    continue
                failures.append({"symbol":symbol,"ts":ts,"reason":"unobservable_entry"})
                break
            if result.get("fill_ts")!=ts or (result.get("exit_ts_max") is not None and result["exit_ts_max"]<ts):
                raise ValueError("execution timestamps disagree with scheduled entry")
            entry=result["fill_price"]*(1+slippage_pct/100)
            stop_exit=(result["fill_price"]-event["stop_distance"])*(1-slippage_pct/100)
            if stop_exit<=0:
                counts["invalid_risk"]+=1;continue
            risk=(entry-stop_exit)/entry+fee_pct/100*(1+stop_exit/entry)
            notional=min(equity*parameters["risk_fraction"]/risk,
                         equity*parameters["notional_cap_fraction"],cash/(1+fee_pct/100))
            if not math.isfinite(notional) or notional<=0:
                counts["cash_rejected"]+=1;continue
            cash-=notional*(1+fee_pct/100)
            active[symbol]={"entry_ts":ts,"notional":notional,"quantity":notional/entry,"event":event}
            counts["accepted"]+=1
            if result.get("gross_return") is None:
                failures.append({"symbol":symbol,"ts":ts,"reason":"unresolved_execution_path",
                                 "execution_reason":result["reason"]})
                break
        if failures:
            # Stop the accounting proof at its first unresolvable accepted
            # position. In particular, never value it with post-delisting rows.
            break
        equity=value(ts)
        if equity is None:
            break
        curve.append({"ts":ts,"equity":equity,"positions":len(active)})
    if active:
        failures.append({"reason":"unclosed_positions_at_window_end","symbols":sorted(active)})
    valid=not failures
    peak=initial;drawdown=0
    for row in curve:
        peak=max(peak,row["equity"])
        drawdown=max(drawdown,(1-row["equity"]/peak)*100)
    pnl=sum(t["pnl"] for t in ledger);positive=sum(max(0,t["pnl"]) for t in ledger)
    negative=sum(-min(0,t["pnl"]) for t in ledger)
    return {"valid":valid,"initial_equity":initial,"final_equity":cash if valid else None,
            "return_pct":(cash/initial-1)*100 if valid else None,
            "max_15m_close_liquidation_equity_drawdown_pct":drawdown if valid else None,
            "trades":len(ledger),"symbols":len({t["symbol"] for t in ledger}),
            "win_rate_pct":100*sum(t["pnl"]>0 for t in ledger)/len(ledger) if valid and ledger else None,
            "profit_factor":positive/negative if valid and negative else None,
            "performance_scope":"complete_window" if valid else "censored_prefix_only",
            "funding_stress_pct_per_8h":funding_stress,"actual_funding_included":False,
            "counts":dict(counts),"failures":failures,"ledger":ledger,"equity_curve":curve}
