"""Fixed-rule Alpha long-entry comparison with 15m paths and cash portfolios.

Historical membership is incomplete. October was already viewed; this is a
research comparison, with no automatic strategy promotion or parameter search.
"""
from __future__ import annotations

import argparse
import bisect
from collections import Counter,defaultdict
from concurrent.futures import ProcessPoolExecutor,as_completed
from dataclasses import asdict,replace
import json
import math
from pathlib import Path

from alpha_universe import membership
from alpha_radar_replay import load_bars as load_hour_archive
from archive_cache import load_month,hourly_from_quarters
from baseline_execution import simulate_next_open
from experiment import code_revision
from historical_replay import millis
from instrument_identity import historical_identity,COLLISIONS
from market_activity import closed_activity,HOUR as H,QUARTER as Q
from radar_queue import select as fifo_select
from research_portfolio import evaluate as portfolio
from strategies import chanlun_standard as S
from strategies.base import Metrics
from trade_costs import price_costs

MODELS=("immediate","wait_cn_direction","wait_cn_point")


def same_field(index,expected,actual):
    return math.isclose(expected,actual,rel_tol=1e-10,abs_tol=1e-6 if index==7 else 1e-12)


def tail(bars,interval,asof,count):
    right=bisect.bisect_right([b[0] for b in bars],asof-interval)
    selected=bars[max(0,right-count):right]
    expected=(asof//interval-1)*interval
    result=[]
    for bar in reversed(selected):
        if bar[0]!=expected:
            break
        result.append(bar);expected-=interval
    return list(reversed(result))


def atr_at(hourly,asof):
    bars=tail(hourly,H,asof,15)
    if len(bars)!=15:
        return None
    return sum(max(b[2]-b[3],abs(b[2]-a[4]),abs(b[3]-a[4])) for a,b in zip(bars,bars[1:]))/14


def ranked_episode_selection(candidates,now,episodes):
    """Same quiet-period dedup as FIFO, while retaining original top4 order."""
    for candidate in candidates:
        if candidate.get("stage")!="impulse":
            continue
        key=candidate["symbol"]+"/"+candidate["side"]
        old=episodes.get(key)
        if old is None or now-old["last_seen_ts"]>=H:
            episodes[key]={"first_seen_ts":now,"last_seen_ts":now,"reported":False}
        episodes[key]["last_seen_ts"]=now
    selected=[]
    for candidate in candidates[:4]:
        if candidate.get("stage")!="impulse":
            continue
        key=candidate["symbol"]+"/"+candidate["side"]
        if not episodes[key]["reported"]:
            selected.append({**candidate,**episodes[key],"selected_at_ts":now})
            episodes[key]["reported"]=True
    return selected


def source_bars(cache,records):
    merged={}
    for record in records:
        for bar in load_month(cache,record):
            if bar[0] in merged and merged[bar[0]]!=bar:
                raise ValueError("cross-file candle conflict")
            merged[bar[0]]=bar
    return [merged[t] for t in sorted(merged)]


def hourly_history(cache,raw,symbol):
    manifest=Path(cache)/"manifest-1h.json"
    if not manifest.exists():
        raise ValueError("missing declared hourly warmup manifest")
    warmup_records=[r for r in json.loads(manifest.read_text()) if r["symbol"]==symbol]
    bars=source_bars(cache,warmup_records)
    merged={b[0]:b for b in bars}
    for bar in hourly_from_quarters(raw):
        if bar[0] in merged and merged[bar[0]]!=bar:
            raise ValueError("warmup/derived hour conflict")
        merged[bar[0]]=bar
    return [merged[t] for t in sorted(merged)]


def audit_hourly(hourly,symbol,hour_cache,hour_records,raw_quarters=None):
    record=hour_records.get(symbol)
    if not record or record["status"]!="ok":
        return {"status":"no_independent_hour_archive","compared":0,"mismatches":[]}
    source=load_hour_archive(hour_cache,record);derived={b[0]:b for b in hourly};mismatches=[];compared=0;missing=0;partial=[]
    raw_index={b[0]:b for b in raw_quarters or []}
    first=min(raw_index) if raw_index else None
    for expected in source:
        actual=derived.get(expected[0])
        if actual is None:
            if first is not None and expected[0]<first<expected[0]+H:
                pieces=[raw_index.get(t) for t in range(first,expected[0]+H,Q)]
                if pieces and all(p is not None for p in pieces):
                    values=[pieces[0][1],max(p[2] for p in pieces),min(p[3] for p in pieces),pieces[-1][4],sum(p[7] for p in pieces)]
                    if all(same_field(i,expected[i],v) for i,v in zip((1,2,3,4,7),values)):
                        partial.append(expected[0]);continue
            missing+=1;continue
        compared+=1
        errors=[i for i in (1,2,3,4,7) if not same_field(i,expected[i],actual[i])]
        if errors:
            mismatches.append({"ts":expected[0],"fields":errors,"hourly":expected[1:8],"quarters":actual[1:8]})
    return {"status":"matched" if not mismatches and not missing else "source_disagreement",
            "compared":compared,"expected_partial_first_hours":partial,
            "missing_complete_derived_hours":missing,"mismatches":mismatches}


def discover(cache,records,tokens,plan,hour_cache):
    groups,excluded=membership(tokens)
    by_symbol=defaultdict(list)
    for record in records:
        by_symbol[record["symbol"]].append(record)
    hour_manifest=json.loads((Path(hour_cache)/"manifest.json").read_text())
    hour_records={r["symbol"]:r for r in hour_manifest["records"]}
    candidates=defaultdict(list);eligible=defaultdict(set);coverage=[];audits={}
    windows={name:(millis(a),millis(b)) for name,(a,b) in plan["windows"].items()}
    for symbol,sources in sorted(by_symbol.items()):
        raw=source_bars(cache,sources);hourly=hourly_history(cache,raw,symbol)
        if symbol[:-4] not in groups:
            continue
        listed=min(int(t["listingTime"]) for t in groups[symbol[:-4]])
        htimes=[b[0]+H for b in hourly];counts=Counter()
        for j,bar in enumerate(raw):
            ts=bar[0]+Q
            if ((ts//60000)%60 not in plan["scan_minutes"] or ts<listed
                    or not historical_identity(symbol,ts)["allowed"]):
                continue
            window=next((name for name,(start,end) in windows.items() if start<=ts<end),None)
            if window is None:
                continue
            recent=raw[max(0,j-96):j+1]
            if len(recent)<97 or recent[-1][0]-recent[0][0]!=96*Q:
                counts["missing_24h_history"]+=1;continue
            qv=sum(b[7] for b in recent[-96:])
            if qv<plan["liquidity_min_quote_24h"]:
                continue
            eligible[ts].add(symbol);counts["eligible_scans"]+=1
            hp=bisect.bisect_right(htimes,ts)
            features=closed_activity(hourly[max(0,hp-25):hp],H,ts,"1h")
            features.update(closed_activity(raw[max(0,j-24):j+1],Q,ts,"15m"))
            row={"quote_vol_24h":qv,"change_24h":(bar[4]/recent[0][4]-1)*100}
            found=S.build_radar({symbol:row},{symbol:features},20000000,1)
            if found:
                candidates[ts].append(found[0])
        coverage.append({"symbol":symbol,"quarter_bars":len(raw),"complete_hour_bars":len(hourly),
            "historical_identity":historical_identity(symbol,min(a for a,b in windows.values())),
            "internal_missing_quarters":sum(max(0,(b[0]-a[0])//Q-1) for a,b in zip(raw,raw[1:])),
            "counts":dict(counts)})
        audits[symbol]=audit_hourly(hourly,symbol,Path(hour_cache),hour_records,raw)
        if len(coverage)%25==0:
            print("discovery inputs",len(coverage),flush=True)
    selected={};queue_counts=Counter();rank_episodes={};fifo_state=None
    for name,(start,end) in windows.items():
        # Each time window starts from a clean reporting state.
        rank_episodes={};fifo_state=None
        selected[name]={"ranked":[],"episode_fifo":[]}
        for ts in range(start,end,Q):
            if (ts//60000)%60 not in plan["scan_minutes"]:
                continue
            ranked=sorted(candidates.get(ts,[]),key=S.radar_rank_key,reverse=True)
            first=ranked_episode_selection(ranked,ts,rank_episodes)
            second,fifo_state,stats=fifo_select(ranked,ts,fifo_state,eligible.get(ts,set()))
            queue_counts.update({k:stats[k] for k in ("expired","cancelled_not_eligible","new_episodes")})
            if ts+int(plan["purge_hours"]*H)>end:
                continue
            for mode,items in (("ranked",first),("episode_fifo",second)):
                for order,item in enumerate(items):
                    if item.get("stage")!="impulse" or item.get("side")!="多":
                        continue
                    if item.get("age_minutes",0)>0:
                        queue_counts["stale_observation_not_traded"]+=1;continue
                    selected[name][mode].append({"symbol":item["symbol"],"signal_ts":ts,
                        "side":"多","order":order,"first_seen_ts":item.get("first_seen_ts",ts),
                        "impulse_period":item.get("impulse_period")})
    return selected,{"coverage":coverage,"source_hour_audit":audits,"queue_counts":dict(queue_counts),
                     "membership_exclusions":excluded,"known_archive_identity_quarantines":COLLISIONS}


def execution_worker(symbol,cache,records,signals,plan,output):
    raw=source_bars(cache,records);hourly=hourly_history(cache,raw,symbol)
    times=[b[0] for b in raw];htimes=[b[0]+H for b in hourly]
    confirmation_cache={};events=[];counts=Counter()
    def confirmation(ts):
        if ts not in confirmation_cache:
            if not historical_identity(symbol,ts)["allowed"]:
                confirmation_cache[ts]=(False,False)
                return confirmation_cache[ts]
            qright=bisect.bisect_right(times,ts-Q);hright=bisect.bisect_right(htimes,ts)
            qtail=tail(raw[max(0,qright-96):qright],Q,ts,95)
            htail=tail(hourly[max(0,hright-200):hright],H,ts,199)
            if not qtail or not htail:
                value=(False,False)
            else:
                verdict=S.classify(Metrics(symbol,extras={"last":qtail[-1][4],"klines_1h":htail,
                    "klines_15m":qtail,"klines_1h_asof_ts":ts,"klines_15m_asof_ts":ts}),observe=False)
                value=(verdict.diagnostics.get("structure_direction")=="up",
                       S.is_actionable(verdict) and verdict.side=="多")
            confirmation_cache[ts]=value
        return confirmation_cache[ts]
    for signal in sorted(signals,key=lambda s:s["signal_ts"]):
        for model in MODELS:
            decision=signal["signal_ts"]
            if model!="immediate":
                which=0 if model=="wait_cn_direction" else 1
                decision=next((ts for ts in range(decision,decision+int(plan["cn_wait_hours"]*H)+1,2*Q)
                               if confirmation(ts)[which]),None)
                if decision is None:
                    counts[model+"/confirmation_timeout"]+=1;continue
            atr=atr_at(hourly,decision)
            if atr is None or atr<=0:
                counts[model+"/missing_atr"]+=1;continue
            entry=decision+int(plan["execution_delay_minutes"]*60000)
            entry_identity=historical_identity(symbol,entry)
            if not entry_identity["allowed"]:
                counts[model+"/closed_to_new_positions"]+=1;continue
            end=millis(plan["windows"][signal["window"]][1])
            boundary=entry_identity.get("next_announced_boundary")
            data_end=min(end,boundary["settlement_ts"]) if boundary else end
            start=bisect.bisect_left(times,entry);stop=entry+plan["max_hold_hours"]*H
            result=simulate_next_open(entry,raw[start:bisect.bisect_left(times,min(stop,data_end))],"多",
                plan["stop_multiple"]*atr,trail_distance=plan["trail_multiple"]*atr,
                horizon_candles=plan["max_hold_hours"]*4,as_of_ts=data_end)
            if result.gross_return is None and result.reason=="incomplete" and boundary and data_end<min(end,stop):
                result=replace(result,reason="announced_instrument_boundary_unresolved")
            costs=(price_costs(result.fill_price,result.exit_price,"多",plan["entry_fee_pct"],
                   plan["slippage_per_side_pct"]) if result.gross_return is not None else None)
            events.append({**signal,"model":model,"decision_ts":decision,"entry_ts":entry,
                "stop_distance":plan["stop_multiple"]*atr,"trail_distance":plan["trail_multiple"]*atr,
                "execution":asdict(result),"costs":costs})
            counts[model+"/"+result.reason]+=1
    result={"symbol":symbol,"events":events,"counts":dict(counts),"confirmation_evaluations":len(confirmation_cache)}
    path=Path(output)/(symbol+".json");path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(result,ensure_ascii=False))
    return symbol


def run(cache,hour_cache,output,workers):
    output=Path(output);plan=json.loads((output/"plan.json").read_text())
    if plan["entry_fee_pct"]!=plan["exit_fee_pct"]:
        raise ValueError("research cost model requires equal side fee rates")
    tokens=json.loads((Path(__file__).resolve().parent.parent/"research/alpha_radar_2026/alpha_membership_snapshot.json").read_text())
    records=json.loads((Path(cache)/"manifest-15m.json").read_text())
    if any(r["status"]=="error" for r in records):
        raise ValueError("download errors must be resolved before replay")
    selected,audit=discover(cache,records,tokens,plan,hour_cache)
    (output/"discovery.json").write_text(json.dumps({"selected":selected,"audit":audit},ensure_ascii=False))
    jobs=defaultdict(list)
    for window,modes in selected.items():
        for mode,signals in modes.items():
            for signal in signals:
                jobs[signal["symbol"]].append({**signal,"window":window,"selection":mode})
    records_by_symbol=defaultdict(list)
    for record in records:
        records_by_symbol[record["symbol"]].append(record)
    per_symbol=output/"symbols";per_symbol.mkdir(exist_ok=True)
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(execution_worker,s,str(cache),records_by_symbol[s],signals,plan,str(per_symbol))
                 for s,signals in jobs.items()]
        for n,future in enumerate(as_completed(futures),1):
            future.result()
            if n%20==0:
                print("execution symbols %d/%d"%(n,len(jobs)),flush=True)
    events=[];counts=Counter();series={}
    for symbol in jobs:
        value=json.loads((per_symbol/(symbol+".json")).read_text());events.extend(value["events"])
        counts.update(value["counts"])
        series[symbol]={b[0]:b[:5] for b in source_bars(cache,records_by_symbol[symbol])}
    summaries={}
    for window,(a,b) in plan["windows"].items():
        summaries[window]={}
        for selection in plan["selection"]:
            for model in MODELS:
                group=[e for e in events if e["window"]==window and e["selection"]==selection and e["model"]==model]
                for scenario in plan["cost_scenarios"]:
                    stress=scenario["funding_stress_pct_per_8h"]
                    label="%s/%s/%s"%(selection,model,scenario["name"])
                    result=portfolio(group,series,millis(a),millis(b),plan["portfolio"],
                        fee_pct=scenario["fee_pct"],slippage_pct=scenario["slippage_pct"],funding_stress=stress)
                    (output/("portfolio_%s_%s_%s_%s.json"%(window,selection,model,scenario["name"]))).write_text(json.dumps(result,ensure_ascii=False))
                    summaries[window][label]={k:v for k,v in result.items() if k not in ("ledger","equity_curve")}
    payload={"plan":plan,"code_revision":code_revision(),"archive_inputs":records,
             "warmup_archive_inputs":json.loads((Path(cache)/"manifest-1h.json").read_text()),
             "execution_counts":dict(counts),"discovery_audit":audit,"summaries":summaries,
             "selection":None,"deployment":"research only; actual funding unavailable"}
    (output/"results.json").write_text(json.dumps(payload,ensure_ascii=False))
    (output/"summary.json").write_text(json.dumps(summaries,ensure_ascii=False,indent=2))
    print(json.dumps({w:{k:{a:b for a,b in v.items() if a in ("valid","return_pct","trades","max_15m_close_liquidation_equity_drawdown_pct")}
        for k,v in groups.items()} for w,groups in summaries.items()},indent=2))


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache",type=Path,required=True)
    parser.add_argument("--hour-cache",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--workers",type=int,default=4)
    args=parser.parse_args();run(args.cache,args.hour_cache,args.output,args.workers)
