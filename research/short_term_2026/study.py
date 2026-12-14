"""Fixed exploratory intraday comparisons; never updates production strategies."""
import argparse
import bisect
from collections import Counter, defaultdict
from dataclasses import asdict
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "bn_phase_engine"))
from alpha_execution_replay import source_bars, hourly_history, atr_at
from baseline_execution import simulate_next_open
from experiment import code_revision
from historical_replay import millis
from instrument_identity import historical_identity
from market_activity import closed_activity
from strategies import chanlun_standard as S
from strategies.chanlun_core import classify_chanlun_standard
from trade_costs import price_costs

Q, H = 900000, 3600000
SOURCE = ROOT / "research/alpha_execution_2026"


def average(xs):
    return statistics.mean(xs) if xs else None


def quarter_atr(raw, times, ts):
    right = bisect.bisect_right(times, ts-Q)
    bars = raw[max(0, right-15):right]
    if len(bars) != 15 or bars[-1][0] != ts-Q or bars[-1][0]-bars[0][0] != 14*Q:
        return None
    return sum(max(b[2]-b[3], abs(b[2]-a[4]), abs(b[3]-a[4])) for a,b in zip(bars,bars[1:]))/14


def first_trigger(signal, raw, hourly, times, hour_ends, kind):
    """Causal first trigger only; future data beyond each decision is ignored."""
    ts = signal["signal_ts"]
    right = bisect.bisect_right(times, ts-Q)
    atr = quarter_atr(raw, times, ts)
    if not atr:
        return None, "missing_source_atr"
    period = signal["impulse_period"]
    hr = bisect.bisect_right(hour_ends, ts)
    features = closed_activity(raw[max(0,right-25):right], Q, ts, "15m") if period == "15m" else closed_activity(hourly[max(0,hr-25):hr], H, ts, "1h")
    level = features["prior_high_"+period]
    if level is None:
        return None, "missing_breakout_level"
    start = right
    for now in range(ts+2*Q, ts+2*H+1, 2*Q):
        end = bisect.bisect_right(times, now-Q)
        after = raw[start:end]
        if len(after) != (now-ts)//Q or not after or after[0][0] != ts or after[-1][0] != now-Q:
            return None, "confirmation_data_gap"
        if kind == "pullback":
            if any(b[4] < level-.25*atr for b in after):
                return None, "pullback_invalidated"
            previous = raw[start-1]
            pullback_start = None
            for b in after:
                if b[4] < previous[4]:
                    pullback_start = b[0]
                    break
                previous = b
            if pullback_start is None or len(after) < 3:
                continue
            a,b,c = after[-3:]
            valid = b[0] >= pullback_start and b[3] < a[3] and b[3] <= c[3] and c[4] > b[2] and c[4] > c[1]
        elif kind == "failure":
            b,c = after[-2:]
            valid = b[4] < level and c[4] < level and c[4] < b[3]
        else:
            raise ValueError(kind)
        if valid:
            return {"decision_ts": now, "breakout_level": level}, "trigger"
    return None, "confirmation_timeout"


def evaluate(events, series, start, end, parameters, fee=.05, slip=.05, *, after_exit=None, step_ms=Q):
    """Full-notional reserved collateral; equivalent long cash accounting.

    Short positions return collateral plus signed PnL. No borrowed cash, margin
    leverage, or exchange liquidation mechanics are inferred from candle data.
    An optional callback may schedule one future order after an actual exit.
    """
    if type(step_ms) is not int or step_ms <= 0:
        raise ValueError("Invalid portfolio clock")
    initial = float(parameters["initial_equity"]); cash = initial
    active = {}; ledger = []; curve = []; counts = Counter(); failures = []
    scheduled = defaultdict(list)
    for event in events:
        if start <= event["entry_ts"] < end:
            scheduled[event["entry_ts"]].append(event)

    def value(ts):
        total = cash
        for symbol,p in active.items():
            x = p["event"]["execution"]
            bar = series[symbol].get(ts-step_ms)
            if ts != p["entry_ts"] and bar is None:
                failures.append({"reason":"missing_valuation", "symbol":symbol, "ts":ts}); return None
            raw = x["fill_price"] if ts == p["entry_ts"] else bar[4]
            mark = raw*(1-slip/100 if p["side"] == "多" else 1+slip/100)
            signed = 1 if p["side"] == "多" else -1
            collateral = p["notional"] + signed*p["quantity"]*(mark-p["entry_fill"])-p["quantity"]*mark*fee/100
            if collateral <= 0:
                failures.append({"reason":"reserved_collateral_exhausted", "symbol":symbol,"ts":ts}); return None
            total += collateral
        return total

    for ts in range(start, end+step_ms, step_ms):
        for symbol,p in list(active.items()):
            e = p["event"]; x = e["execution"]
            if x.get("gross_return") is None or x["exit_ts_max"] > ts:
                continue
            costs = price_costs(x["fill_price"], x["exit_price"], e["side"], fee, slip)
            pnl = p["notional"]*costs["net_before_funding_pct"]/100
            returned = p["notional"] + pnl + p["notional"]*fee/100
            if returned <= 0:
                failures.append({"reason":"reserved_collateral_exhausted_at_exit", "symbol":symbol,"ts":ts}); break
            cash += returned
            ledger.append({"symbol":symbol,"signal_ts":e["signal_ts"],"decision_ts":e["decision_ts"],
                "side":e["side"],"entry_ts":e["entry_ts"],"exit_ts":x["exit_ts_max"],
                "exit_ts_min":x["exit_ts_min"],"entry_fill":costs["entry_fill"],
                "notional":p["notional"],"risk_budget":p["notional"]*p["risk_fraction"],
                "pnl":pnl,"net_before_funding_pct":costs["net_before_funding_pct"],
                "R":pnl/(p["notional"]*p["risk_fraction"]),"reason":x["reason"]})
            del active[symbol]
            if after_exit is not None:
                follow_up = after_exit(e, ledger[-1])
                if follow_up is not None:
                    when = follow_up["entry_ts"]
                    if not ts < when < end or (when - start) % step_ms:
                        raise ValueError("Follow-up order must use a future portfolio clock tick")
                    scheduled[when].append(follow_up)
        if failures:
            break
        equity = value(ts)
        if equity is None:
            break
        for e in sorted(scheduled.get(ts,[]), key=lambda e:(e["order"],e["symbol"],e["signal_ts"])):
            counts["attempts"] += 1; symbol = e["symbol"]; x = e["execution"]
            if symbol in active:
                counts["same_symbol_busy"] += 1; continue
            if len(active) >= parameters["max_positions"]:
                counts["capacity_rejected"] += 1; continue
            if x.get("reason") == "invalid_levels":
                counts["invalid_risk_rejected"] += 1; continue
            if x.get("fill_price") is None:
                failures.append({"reason":"unobservable_entry", "symbol":symbol,"ts":ts}); break
            stop_raw = x["fill_price"] + (-e["stop_distance"] if e["side"] == "多" else e["stop_distance"])
            if stop_raw <= 0:
                counts["invalid_risk_rejected"] += 1; continue
            assert x["fill_ts"] == ts
            risk = -price_costs(x["fill_price"], stop_raw, e["side"], fee, slip)["net_before_funding_pct"]/100
            assert math.isfinite(risk) and risk > 0
            n = min(equity*parameters["risk_fraction"]/risk, equity*parameters["notional_cap_fraction"], cash/(1+fee/100))
            if n <= 0:
                counts["cash_rejected"] += 1; continue
            entry = x["fill_price"]*(1+slip/100 if e["side"] == "多" else 1-slip/100)
            cash -= n*(1+fee/100)
            active[symbol] = {"event":e,"side":e["side"],"entry_ts":ts,"notional":n,"quantity":n/entry,
                "entry_fill":entry,"risk_fraction":risk}
            counts["accepted"] += 1
            if x.get("gross_return") is None:
                failures.append({"reason":"unresolved_accepted_path", "symbol":symbol,"execution_reason":x["reason"]}); break
        if failures:
            break
        equity = value(ts)
        if equity is None:
            break
        curve.append({"ts":ts,"equity":equity,"positions":len(active)})
    if active:
        failures.append({"reason":"unclosed_positions", "symbols":sorted(active)})
    valid = not failures
    if valid:
        assert math.isclose(cash-initial, sum(r["pnl"] for r in ledger), abs_tol=1e-6)
    peak = initial; dd = 0
    for row in curve:
        peak = max(peak,row["equity"]); dd = max(dd,100*(1-row["equity"]/peak))
    positive = sum(max(0,r["pnl"]) for r in ledger); negative = sum(-min(0,r["pnl"]) for r in ledger)
    by_symbol = defaultdict(float)
    for row in ledger: by_symbol[row["symbol"]] += row["pnl"]
    return {"valid":valid,"return_pct":100*(cash/initial-1) if valid else None,
        f"max_{step_ms//60000}m_close_liquidation_equity_drawdown_pct":dd,"final_equity":cash if valid else None,
        "trades":len(ledger),"symbols":len(by_symbol),"win_rate_pct":100*sum(r["pnl"]>0 for r in ledger)/len(ledger) if ledger else None,
        "profit_factor":positive/negative if negative else None,"mean_R":average([r["R"] for r in ledger]),
        "median_hold_hours":statistics.median((r["exit_ts"]-r["entry_ts"])/H for r in ledger) if ledger else None,
        "counts":dict(counts),"exit_reasons":dict(Counter(r["reason"] for r in ledger)),
        "symbol_pnl":dict(sorted(by_symbol.items(),key=lambda kv:kv[1])),"failures":failures,
        "actual_funding_included":False,"ledger":ledger,"equity_curve":curve}


def run(cache, output=HERE):
    output.mkdir(parents=True,exist_ok=True)
    plan = json.loads((HERE/"plan.json").read_text())
    old = json.loads((SOURCE/"results.json").read_text())
    assert code_revision() == old["code_revision"]
    plan_hash = hashlib.sha256((HERE/"plan.json").read_bytes()).hexdigest()
    records = defaultdict(list)
    for rec in old["archive_inputs"]: records[rec["symbol"]].append(rec)
    source_files = sorted((SOURCE/"symbols").glob("*.json"))
    all_events = []; series = {}; counts = defaultdict(Counter); parents = 0
    for path in source_files:
        data = json.loads(path.read_text())
        signals = [e for e in data["events"] if e["selection"] == "ranked" and e["model"] == "immediate"]
        if not signals: continue
        symbol = data["symbol"]; raw = source_bars(cache,records[symbol]); times = [b[0] for b in raw]
        hourly = hourly_history(cache,raw,symbol); hour_ends = [b[0]+H for b in hourly]
        index = {b[0]:b for b in raw}; series[symbol] = index; cn_cache = {}
        for signal in signals:
            parents += 1; ts = signal["signal_ts"]
            pullback,p_status = first_trigger(signal,raw,hourly,times,hour_ends,"pullback")
            failure,f_status = first_trigger(signal,raw,hourly,times,hour_ends,"failure")
            for model in plan["models"]:
                count = counts[signal["window"]+"/"+model]; count["source_signals"] += 1
                setup = None
                if model.startswith("pullback"):
                    setup = pullback
                    if setup is None: count[p_status] += 1; continue
                    decision = setup["decision_ts"]
                    if model == "pullback_fractal_cn15_6h":
                        if decision not in cn_cache:
                            right = bisect.bisect_right(times,decision-Q)
                            cn_cache[decision] = classify_chanlun_standard(raw[max(0,right-199):right],S.TH,interval_ms=Q,as_of_ts=decision).direction == "up"
                        if not cn_cache[decision]: count["cn15_direction_rejected"] += 1; continue
                elif model == "failed_break_short_6h":
                    setup = failure
                    if setup is None: count[f_status] += 1; continue
                    decision = setup["decision_ts"]
                else:
                    decision = ts
                side = "空" if model == "failed_break_short_6h" else "多"
                qr = bisect.bisect_right(times,decision-Q); recent = raw[max(0,qr-97):qr]
                if len(recent) != 97 or recent[-1][0]-recent[0][0] != 96*Q:
                    count["missing_liquidity_history"] += 1; continue
                if sum(b[7] for b in recent[-96:]) < 5000000:
                    count["liquidity_rejected"] += 1; continue
                atr = atr_at(hourly,decision) if model == "hour_atr_direct_6h" else quarter_atr(raw,times,decision)
                if atr is None or atr <= 0: count["missing_atr"] += 1; continue
                entry = decision+Q
                identity = historical_identity(symbol,entry)
                if not identity["allowed"]: count["closed_to_new_positions"] += 1; continue
                boundary = identity.get("next_announced_boundary")
                end = millis(old["plan"]["windows"][signal["window"]][1])
                if boundary: end = min(end,boundary["settlement_ts"])
                start = bisect.bisect_left(times,entry); finish = bisect.bisect_left(times,min(entry+6*H,end))
                result = simulate_next_open(entry,raw[start:finish],side,2*atr,trail_distance=3*atr,horizon_candles=24,as_of_ts=end)
                event = {k:signal[k] for k in ("symbol","signal_ts","order","first_seen_ts","impulse_period","window")}
                event.update(model=model,side=side,decision_ts=decision,entry_ts=entry,stop_distance=2*atr,trail_distance=3*atr,execution=asdict(result))
                if setup: event["breakout_level"] = setup["breakout_level"]
                count[result.reason] += 1; all_events.append(event)
        if len(series)%40 == 0: print("symbols",len(series),"parents",parents,flush=True)
    (output/"events.json").write_text(json.dumps(all_events,ensure_ascii=False))
    summaries = {}
    for window,(start,end) in old["plan"]["windows"].items():
        for model in plan["models"]:
            events = [e for e in all_events if e["window"] == window and e["model"] == model]
            for scenario in plan["scenarios"]:
                key = "/".join((window,model,scenario["name"]))
                result = evaluate(events,series,millis(start),millis(end),plan["portfolio"],scenario["fee_pct"],scenario["slippage_pct"])
                (output/("portfolio_"+key.replace("/","_")+".json")).write_text(json.dumps(result,ensure_ascii=False))
                summaries[key] = {k:v for k,v in result.items() if k not in ("ledger","equity_curve")}
    assert hashlib.sha256((HERE/"plan.json").read_bytes()).hexdigest() == plan_hash
    payload = {"plan":plan,"plan_sha256":plan_hash,"engine_code_revision":code_revision(),
        "study_sha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "source_results_sha256":hashlib.sha256((SOURCE/"results.json").read_bytes()).hexdigest(),
        "source_parent_signals":parents,"source_symbols":len(series),"generated_paths":len(all_events),
        "counts":{k:dict(v) for k,v in counts.items()},"summaries":summaries,"selection":None,"deployment":"research only"}
    (output/"results.json").write_text(json.dumps(payload,ensure_ascii=False,indent=2))
    print(json.dumps({k:{f:round(v[f],4) if isinstance(v[f],float) else v[f] for f in ("valid","return_pct","trades","mean_R")} for k,v in summaries.items()},indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache",type=Path,required=True)
    parser.add_argument("--output",type=Path,default=HERE)
    args = parser.parse_args(); run(args.cache,args.output)
