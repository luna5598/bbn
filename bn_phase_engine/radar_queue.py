"""Pure episode/FIFO selection for research and generated observation reports.

Selection means inclusion in a generated report, not successful remote delivery.
All candidates must reach this function before any top-N truncation.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

REVISION = "episode_fifo_v1"
POLICY = {"capacity":4,"max_age_minutes":60,"episode_quiet_minutes":60}


def select(candidates, now, state=None, eligible_symbols=None):
    if not isinstance(now,int) or isinstance(now,bool) or now<0:
        raise ValueError("invalid queue timestamp")
    previous=copy.deepcopy(state) if state else {"revision":REVISION,"episodes":{},"pending":{},"last_ts":-1}
    if previous.get("revision")!=REVISION:
        raise ValueError("incompatible radar queue revision")
    if now<previous["last_ts"]:
        raise ValueError("radar queue clock moved backwards")
    if now==previous["last_ts"]:
        return previous["last_selection"],previous,previous["last_stats"]
    episodes,pending=previous["episodes"],previous["pending"]
    ttl=POLICY["max_age_minutes"]*60000;quiet=POLICY["episode_quiet_minutes"]*60000
    stats={"revision":REVISION,"expired":0,"cancelled_not_eligible":0,"new_episodes":0}
    allowed=set(eligible_symbols) if eligible_symbols is not None else None
    for key,value in list(pending.items()):
        reason=("cancelled_not_eligible" if allowed is not None and value["item"]["symbol"] not in allowed
                else "expired" if now-value["first_seen_ts"]>=ttl else None)
        if reason:
            del pending[key];episodes[key]["closed"]=True;stats[reason]+=1
    for item in candidates:
        if item.get("stage")!="impulse" or item.get("side") not in ("多","空"):
            continue
        if allowed is not None and item["symbol"] not in allowed:
            continue
        key=item["symbol"]+"/"+item["side"]
        episode=episodes.get(key)
        if episode is None or now-episode["last_seen_ts"]>=quiet:
            episode={"first_seen_ts":now,"last_seen_ts":now,"closed":False}
            episodes[key]=episode
            pending[key]={"first_seen_ts":now,"last_seen_ts":now,"item":copy.deepcopy(item)}
            stats["new_episodes"]+=1
        episode["last_seen_ts"]=now
        if key in pending:
            pending[key]["last_seen_ts"]=now
            pending[key]["item"]=copy.deepcopy(item)
    ranked=sorted(pending.items(),key=lambda pair:(pair[1]["first_seen_ts"],
                  -float(pair[1]["item"].get("score") or 0),pair[0]))
    selected=[]
    for key,value in ranked[:POLICY["capacity"]]:
        selected.append({**value["item"],"first_seen_ts":value["first_seen_ts"],
                         "last_seen_ts":value["last_seen_ts"],"selected_at_ts":now,
                         "age_minutes":(now-value["last_seen_ts"])/60000,
                         "selection_revision":REVISION})
        episodes[key]["closed"]=True
        del pending[key]
    # Low-intensity activity can fill unused slots, but never displace a launch.
    remaining=POLICY["capacity"]-len(selected)
    shown_symbols={c["symbol"] for c in selected}
    selected.extend(copy.deepcopy([c for c in candidates if c.get("stage")!="impulse"
        and c["symbol"] not in shown_symbols and (allowed is None or c["symbol"] in allowed)][:remaining]))
    episodes={k:v for k,v in episodes.items() if now-v["last_seen_ts"]<7*86400000}
    stats.update(pending=len(pending),selected_launches=sum(c.get("stage")=="impulse" for c in selected),
                 total_candidates=len(candidates),policy=dict(POLICY))
    next_state={"revision":REVISION,"last_ts":now,"episodes":episodes,"pending":pending,
                "last_selection":selected,"last_stats":stats}
    return selected,next_state,stats


def load(path):
    path=Path(path)
    return json.loads(path.read_text()) if path.exists() else None


def save(path, state):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_name(path.name+".tmp")
    temporary.write_text(json.dumps(state,ensure_ascii=False,allow_nan=False))
    os.replace(temporary,path)
