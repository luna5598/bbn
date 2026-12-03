"""Cross-sectional same-cutoff market breadth and retrospective three-day signal replay."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import csv
import gzip
import hashlib
import json
from math import isfinite
from pathlib import Path
from statistics import median
import sys

from fetch_market import ROOT, Q, H, SCOPES, alpha_online, ticker_fresh, unpack
sys.path.insert(0, str(ROOT / "research/alpha_chanlun_prebreak_2026"))
import study_prebreak as P
from audit_alerts import assess, first_ten
from market_activity import closed_activity
from strategies import chanlun_standard as strategy
from alpha_execution_replay import ranked_episode_selection

LIQUID = 5_000_000


def bars(path, step, end):
    data = []
    for r in unpack(path):
        t, closing = int(r[0]), int(r[6])
        o, high, low, c, quote, buy = map(float, (r[1], r[2], r[3], r[4], r[7], r[10]))
        if (not all(map(isfinite,(o,high,low,c,quote,buy))) or not 0 < low <= min(o,c) <= max(o,c) <= high
                or not 0 <= buy <= quote or t % step or closing != t+step-1 or closing >= end):
            raise ValueError("invalid OHLC, volume or close time")
        data.append([t,o,high,low,c,0,closing,quote,0,0,buy])
    if not data or data[-1][0]+step != end:
        raise ValueError("missing final bar")
    if any(b[0] != a[0]+step for a,b in zip(data,data[1:])):
        raise ValueError("non-contiguous time grid")
    return data


def sign_counts(values):
    return dict(up=sum(v>0 for v in values), flat=sum(v==0 for v in values), down=sum(v<0 for v in values),
                median_pct=median(values) if values else None, n=len(values))


def regime(up, total):
    if total < 24: return "unknown"
    if 5*up >= 3*total: return "broad_up"
    if 5*up <= 2*total: return "broad_down"
    return "mixed"


def analyze(folder, output, scope):
    capture = json.loads((folder/"capture.json").read_text())
    for name, digest in capture["sha256"].items():
        if hashlib.sha256((folder/name).read_bytes()).hexdigest() != digest:
            raise ValueError("Snapshot file changed: "+name)
    failed = {(r[0],r[1]):r[2] for r in capture["errors"]}
    cutoff = capture["cutoff_ms"]
    start = cutoff-72*H
    mature = cutoff - (6*H+Q)
    captured = capture.get("capture_scope", "all")
    supported = ("all", "online") if captured == "all" else (captured,)
    if scope not in SCOPES or scope not in supported:
        raise ValueError(f"Scope {scope} is unavailable in a {captured} capture")
    roster = {s: v for s, v in capture["matches"].items() if scope != "online" or alpha_online(v)}
    quotes, excluded = {}, {}
    frames, candidate_rows, state, eligible = defaultdict(list), [], defaultdict(dict), set()
    outcomes, events = {}, []
    current, all_tickers = {}, {r["symbol"]:r for r in unpack(folder/"official_tickers.json.gz")}
    plan = P.read(P.PLAN)
    for symbol, inst in sorted(roster.items()):
        ticker = all_tickers.get(symbol)
        row = current[symbol] = {"symbol": symbol, "alpha_both_offline_flags_false":
                                 alpha_online(inst) if scope != "crypto" else None}
        if ticker_fresh(ticker, capture["server_ms"]):
            row.update(ticker_change_24h_pct=float(ticker["priceChangePercent"]),
                       ticker_quote_usdt=float(ticker["quoteVolume"]), ticker_close_ms=int(ticker["closeTime"]))
        if scope == "crypto" and inst["perp_onboard_ts"] >= cutoff // H * H:
            row.update(coverage="awaiting_closed_history", eligible=False)
            continue
        try:
            for interval in ("15m","1h"):
                if (symbol,interval) in failed: raise ValueError(failed[symbol,interval])
            stream = bars(folder/(symbol+"-15m.json.gz"),Q,cutoff)
            hours = bars(folder/(symbol+"-1h.json.gz"),H,cutoff//H*H)
        except (OSError,ValueError) as e:
            row["coverage"] = str(e)
            excluded[symbol]=str(e)
            continue
        if scope == "crypto":
            # A reused contract symbol can have bars from a previous listing.
            onboard = inst["perp_onboard_ts"]
            stream = [bar for bar in stream if bar[0] >= onboard // Q * Q]
            hours = [bar for bar in hours if bar[0] >= onboard // H * H]
        row["bars_15m"], row["bars_1h"] = len(stream), len(hours)
        times = [b[0] for b in stream]
        hour_starts = [b[0] for b in hours]
        quotes[symbol] = grid = dict(zip(times,stream))
        listed = inst["perp_onboard_ts"]
        if scope != "crypto":
            listed = max(listed, min(int(t["listingTime"]) for t in inst["tokens"]))
        after_hit = start
        watermark, hour_cache = None, {}
        for i, bar in enumerate(stream):
            ts=bar[0]+Q
            if ts < listed or ts//60000%60 not in (15,45) or i < 16: continue
            past = stream[i-16][4]
            ret4 = 100*(bar[4]/past-1)
            if ts >= start: state[ts][symbol] = ret4
            if ts == cutoff:
                row["change_4h_pct"] = ret4
                row["hour_stroke"] = P.hourly_direction(hours,hour_starts,ts,hour_cache,plan)
                point=P.classify_chanlun_standard(stream[max(0,i-198):i+1],P.TH,interval_ms=Q,as_of_ts=ts)
                row["chanlun_15m"] = point.signal
            if i < 99: continue
            volume = sum(b[7] for b in stream[i-95:i+1])
            allowed = P.historical_identity(symbol,ts)["allowed"]
            if ts == cutoff:
                row.update(eligible=bool(volume>=LIQUID and allowed), closed_quote_24h=volume,
                           coverage="ok" if allowed else "historical_identity_guard")
            if volume<LIQUID or not allowed: continue
            point=P.classify_chanlun_standard(stream[max(0,i-198):i+1],P.TH,interval_ms=Q,as_of_ts=ts)
            high=max(b[2] for b in stream[i-99:i-3])
            atr=P.quarter_atr(stream,times,ts)
            watermark, candidate, _=P.observe_point(point,ts,bar[4],high,atr,watermark,plan)
            hright=bisect_right(hour_starts,ts//H*H-H)
            if hright<25: continue
            feat=closed_activity(hours[hright-25:hright],H,ts,"1h")
            feat.update(closed_activity(stream[i-24:i+1],Q,ts,"15m"))
            change=100*(bar[4]/stream[i-96][4]-1)
            radar=strategy.build_radar({symbol:{"quote_vol_24h":volume,"change_24h":change}},{symbol:feat},20_000_000,1)
            if radar:
                frames[ts].append({k:radar[0].get(k) for k in ("symbol","stage","side","score","volume_ratio_15m",
                                                              "volume_ratio_1h","impulse_period")})
            if ts == cutoff:
                row.update(radar=radar[0]["stage"] if radar else "",radar_side=(radar[0]["side"] or "") if radar else "",
                           vol_ratio_15m=feat["volume_ratio_15m"])
            if ts < start: continue
            eligible.add((symbol,ts))
            if candidate:
                candidate_rows.append({**candidate,"symbol":symbol,"quote_24h":volume,
                                       "hour_direction":P.hourly_direction(hours,hour_starts,ts,hour_cache,plan)})
            if ts > mature: continue
            entry = ts+Q
            identity=P.historical_identity(symbol,entry)
            boundary=identity.get("next_announced_boundary")
            if not identity["allowed"] or (boundary and boundary["settlement_ts"]<entry+6*H): continue
            opening=grid[entry][1]
            first=first_ten(grid,entry,opening)
            outcomes[symbol,ts]={"reference_open":opening,"first_ten_bar":first}
            if entry>=after_hit and first is not None:
                events.append({"symbol":symbol,"reference_ts":entry,"reference_open":opening,
                               "threshold":opening*1.10,"first_hit_bar":first})
                after_hit=first+Q
        row.setdefault("coverage","short_history")
        row.setdefault("eligible", False)
    episodes, baseline, short_breakdowns = {}, [], []
    for ts, radar in sorted(frames.items()):
        ranked=sorted(radar,key=strategy.radar_rank_key,reverse=True)
        fresh=ranked_episode_selection(ranked,ts,episodes)
        if ts>=start:
            baseline.extend({"symbol":r["symbol"],"signal_ts":ts,"order":n,"impulse_period":r["impulse_period"]}
                            for n,r in enumerate(fresh) if r["side"]=="多" and r["stage"]=="impulse")
            short_breakdowns.extend(
                {"symbol": r["symbol"], "signal_ts": ts, "order": n, "impulse_period": r["impulse_period"]}
                for n, r in enumerate(fresh) if r["side"] == "空" and r["stage"] == "impulse"
            )
    current_shorts = {r["symbol"] for r in short_breakdowns if r["signal_ts"] == cutoff}
    structural,_=P.select(candidate_rows,"hour_up")
    config=P.read(P.EXECUTION_PLAN)
    results={}
    audit_rows={}
    for arm, alerts in (("baseline",baseline),("hour_up",structural)):
        known=[r for r in alerts if (r["symbol"],r["signal_ts"]) in outcomes]
        last=[r["symbol"] for r in alerts if r["signal_ts"]==cutoff]
        for s in last: current[s][arm+"_fresh_alert"]=True
        detail=assess(known,events,outcomes,start,cutoff)
        paths=[]
        for r in known:
            ts,s=r["signal_ts"],r["symbol"]
            g=quotes[s]
            history=[g[t] for t in range(ts-15*Q,ts,Q)]
            atr=P.quarter_atr(history,[b[0] for b in history],ts)
            path,_=P.execution(r,{"decision_ts":ts},g,atr,cutoff,plan["signal"])
            if path is not None: paths.append(path)
        portfolios={}
        trades={}
        for cost in config["scenarios"]:
            x=P.evaluate(paths,quotes,start,cutoff,config["portfolio"],cost["fee_pct"],cost["slippage_pct"])
            if not x["valid"]:raise ValueError(x["failures"])
            portfolios[cost["name"]]={k:x[k] for k in ("trades","mean_R","return_pct")}
            trades[cost["name"]]=x["ledger"]
        audit_rows[arm]={"alerts":alerts, "mature_alert_labels":detail["alerts"], "trades":trades}
        results[arm]=dict(current_alerts=len(last), mature_alerts=len(known),
            excluded_mature_alerts=sum(r["signal_ts"]<=mature for r in alerts)-len(known),
            not_mature=sum(r["signal_ts"]>mature for r in alerts),
            hits=sum(r["first_ten_bar"] is not None for r in detail["alerts"]),
            captured=sum(r["first_alert"] is not None for r in detail["events"]),
            early=sum(r["early_alert"] is not None for r in detail["events"]), portfolios=portfolios)
    regimes=defaultdict(Counter)
    for ts, peers in state.items():
        rising=sum(v>0 for v in peers.values())
        for symbol,value in peers.items():
            if (symbol,ts) not in outcomes:continue
            bucket=regime(rising-int(value>0),len(peers)-1)
            regimes[bucket]["scans"]+=1
            regimes[bucket]["hits"]+=outcomes[symbol,ts]["first_ten_bar"] is not None
    for s,row in current.items():
        row.setdefault("baseline_fresh_alert",False if row.get("coverage")=="ok" else None)
        row.setdefault("hour_up_fresh_alert",False if row.get("coverage")=="ok" else None)
        row["short_breakdown_fresh_alert"] = s in current_shorts if row["coverage"] == "ok" else None
    now_peers=state[cutoff]
    valid_tickers = [r for r in current.values() if "ticker_quote_usdt" in r]
    moves = [r["ticker_change_24h_pct"] for r in valid_tickers]
    sorted_vol = sorted((r["ticker_quote_usdt"] for r in valid_tickers), reverse=True)
    volume = sum(r["ticker_quote_usdt"] for r in valid_tickers)
    summary={"universe_scope":scope,"server_ms":capture["server_ms"],"closed_scan_ms":cutoff,"start_ms":start,
        "roster":len(current),"tickers_24h":sign_counts(moves),"breadth_4h":sign_counts(list(now_peers.values())),
        "latest_coverage":dict(Counter(r.get("coverage") for r in current.values())),
        "latest_eligible":sum(r.get("eligible",False) for r in current.values()),
        "ticker_quote_usdt":volume,"top10_volume_share":sum(sorted_vol[:10])/volume if volume else None,
        "ticker_up_at_least_10pct":sum(v>=10 for v in moves),"ticker_down_at_least_10pct":sum(v<=-10 for v in moves),
        "regimes":regimes,"independent_price_events":len(events),"historical_symbols_with_mature_paths":len({s for s,t in outcomes}),
        "mature_symbol_scans":len(outcomes),"current_hour_strokes":dict(Counter(r["hour_stroke"] for r in current.values() if "hour_stroke" in r)),
        "current_15m_points":dict(Counter(r["chanlun_15m"] for r in current.values() if "chanlun_15m" in r)),
        "rules":results,"excluded_series":excluded,
        "short_breakdown":{"current_alerts":len(current_shorts),"replay_alerts":len(short_breakdowns)}}
    assert sum(g["scans"] for g in regimes.values())==len(outcomes)
    assert summary["tickers_24h"]["n"] + len(set(capture.get("unavailable_tickers", ())) & roster.keys()) == len(roster)
    output.mkdir(parents=True,exist_ok=True)
    P.dump(output/"summary.json",summary)
    (output/"replay.json.gz").write_bytes(gzip.compress(json.dumps(
        {"events":events,"rules":audit_rows,"short_breakdown_alerts":short_breakdowns},
        ensure_ascii=False,allow_nan=False,
        separators=(",",":")).encode(),mtime=0))
    with (output/"market.csv").open("w",encoding="utf-8-sig",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=sorted(set().union(*(r.keys() for r in current.values()))))
        writer.writeheader();writer.writerows(current.values())
    print(json.dumps(summary,ensure_ascii=False,indent=2))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--scope", choices=SCOPES, default="online")
    a=p.parse_args()
    analyze(a.directory,a.output,a.scope)
