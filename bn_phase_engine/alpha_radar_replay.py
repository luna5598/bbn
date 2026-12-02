"""Diagnostic Alpha-perp discovery replay, not a trading PnL backtest.

Current Alpha snapshot + historical listingTime gates still has membership
survivorship bias. Hourly archives project only the 1h branch of the live radar.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

from alpha_universe import ALPHA_URL, REVISION as UNIVERSE_REVISION, membership, parse_tokens
from experiment import code_revision
from historical_replay import millis
from instrument_identity import historical_identity
from market_activity import HOUR, closed_activity
from strategies.chanlun_standard import build_radar

BASE = "https://data.binance.vision/data/futures/um/monthly/klines"
LIST_BASE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
NS = {"s": "http://s3.amazonaws.com/doc/2006-03-01/"}
PLAN = {
    "revision": "alpha_radar_diagnostic_v2_identity", "month": "2026-10",
    "start": "2026-10-02", "end_exclusive": "2026-10-27", "forward_hours": 24,
    "event_monitor_end_exclusive": "2026-10-28",
    "move_pct": 20, "event_cooldown_hours": 24, "alert_cooldown_hours": 6,
    "radar_min_quote_volume_24h": 5_000_000, "deep_min_quote_volume_24h": 20_000_000,
    "ranks": [4, 8], "warmup_bars": 25,
    "impulse_1h": {"min_volume_ratio": 2, "min_abs_return_pct": 3, "prior_range_bars": 24},
    "early_capture_min_remaining_pct": 10,
    "membership": "current Alpha snapshot gated by listingTime; historical removals unknown",
    "projection": "1h only; no 15m or historical raw OI; hourly zero-latency idealization",
    "purpose": "discovery recall and false alerts; no fees, fills, funding or profit claims",
}


def archive_symbols(cache):
    path = cache / "archive_symbols.json"
    if path.exists():
        return json.loads(path.read_text())
    prefix, marker, found = "data/futures/um/monthly/klines/", "", []
    while True:
        query = {"prefix": prefix, "delimiter": "/"}
        if marker:
            query["marker"] = marker
        data = urllib.request.urlopen(LIST_BASE + "?" + urllib.parse.urlencode(query), timeout=30).read()
        root = ET.fromstring(data)
        values = [e.text for e in root.findall("s:CommonPrefixes/s:Prefix", NS)]
        found.extend(v[len(prefix):].strip("/") for v in values)
        if root.findtext("s:IsTruncated", namespaces=NS) != "true":
            break
        marker = root.findtext("s:NextMarker", namespaces=NS) or values[-1]
    found = sorted(set(found))
    path.write_text(json.dumps(found, ensure_ascii=False))
    return found


def download(cache, tokens, month):
    cache.mkdir(parents=True, exist_ok=True)
    available = set(archive_symbols(cache))
    groups, excluded = membership(tokens)
    candidates = sorted(base + "USDT" for base in groups if base + "USDT" in available)
    def one(symbol):
        name = "%s-1h-%s.zip" % (symbol, month)
        url = urllib.parse.quote("%s/%s/1h/%s" % (BASE, symbol, name), safe="/:")
        path = cache / name
        checksum_path = cache / (name + ".CHECKSUM")
        for attempt in range(2):
            try:
                if not checksum_path.exists():
                    checksum_path.write_bytes(urllib.request.urlopen(url + ".CHECKSUM", timeout=25).read())
                sha = checksum_path.read_text().split()[0]
                if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                    raw = urllib.request.urlopen(url, timeout=25).read()
                    if hashlib.sha256(raw).hexdigest() != sha:
                        raise ValueError("checksum mismatch: " + name)
                    path.write_bytes(raw)
                return {"symbol": symbol, "file": name, "sha256": sha, "url": url, "status": "ok"}
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return {"symbol": symbol, "url": url, "status": "archive_404"}
                if attempt:
                    return {"symbol": symbol, "status": "error", "error": str(exc)}
            except Exception as exc:
                if attempt:
                    return {"symbol": symbol, "status": "error", "error": str(exc)}
    records = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = [pool.submit(one, s) for s in candidates]
        for future in as_completed(jobs):
            records.append(future.result())
            if len(records) % 25 == 0:
                print("archives %d/%d" % (len(records), len(candidates)), flush=True)
    result = {"alpha_source": ALPHA_URL,"universe_revision":UNIVERSE_REVISION,"alpha_sha256": hashlib.sha256(
        json.dumps(tokens, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        "archive_directory_count": len(available), "candidate_count": len(candidates),
        "excluded_identities": excluded, "records": sorted(records, key=lambda x:x["symbol"])}
    (cache / "manifest.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def load_bars(cache, record):
    raw = (cache / record["file"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError("checksum mismatch: " + record["file"])
    rows = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for source in csv.reader(io.StringIO(archive.read(archive.namelist()[0]).decode())):
            if not source or not source[0].isdigit():
                continue
            ts = int(source[0]); ts = ts // 1000 if ts > 10**14 else ts
            bar = [ts, *map(float, source[1:5]), 0, ts + HOUR - 1, float(source[7]), 0, 0,
                   float(source[10])]
            if (ts % HOUR or not all(math.isfinite(v) for v in bar[1:5])
                    or min(bar[1:5]) <= 0 or bar[2] < max(bar[1], bar[4])
                    or bar[3] > min(bar[1], bar[4]) or not math.isfinite(bar[7]) or bar[7] < 0):
                raise ValueError("invalid archive candle: %s @ %s" % (record["file"], ts))
            if ts in rows and rows[ts] != bar:
                raise ValueError("conflicting candles")
            rows[ts] = bar
    return [rows[t] for t in sorted(rows)]


def legacy_candidates(rows, features, deep_only=True):
    # Original no-OI 1h projection: no 15m or raw OI fabricated from OHLCV.
    out = []
    for symbol, row in rows.items():
        if deep_only and row["quote_vol_24h"] >= PLAN["deep_min_quote_volume_24h"]:
            continue
        ratio = features[symbol].get("volume_ratio_1h")
        if ratio is None or ratio < 1.5:
            continue
        out.append({"symbol": symbol, "score": min(5, (ratio - 1)*3), "ratio": ratio,
                    "side": features[symbol].get("radar_side_1h")})
    return sorted(out, key=lambda x:(-x["score"], -x["ratio"], x["symbol"]))


def excursion(bars, start, side, horizon=24, symbol=None):
    """Future label only; entry uses next available hour OPEN at exact start."""
    if symbol:
        identity=historical_identity(symbol,start)
        boundary=identity.get("next_announced_boundary")
        if not identity["allowed"] or boundary and start+horizon*HOUR>boundary["settlement_ts"]:
            return None
    block = [bars.get(start + k*HOUR) for k in range(horizon)]
    if any(b is None for b in block):
        return None
    entry = block[0][1]
    values = [(b[2]/entry-1)*100 if side == "多" else (1-b[3]/entry)*100 for b in block]
    return {"mfe_pct": max(values), "first_hit_ts": next(
        (b[0] for b, v in zip(block, values) if v >= PLAN["move_pct"]), None), "entry": entry}


def build_events(series, eligible):
    events = []
    for symbol, bars in series.items():
        next_allowed = {"多": 0, "空": 0}
        for ts in sorted(eligible[symbol]):
            for side in ("多", "空"):
                if ts < next_allowed[side]:
                    continue
                label = excursion(bars, ts, side, symbol=symbol)
                if label and label["first_hit_ts"] is not None:
                    events.append({"symbol": symbol, "ts": ts, "side": side, **label})
                    next_allowed[side] = ts + PLAN["event_cooldown_hours"]*HOUR
    return sorted(events, key=lambda x:(x["ts"], x["symbol"], x["side"]))


def assess(events, alerts, series, alert_end_ts=None):
    by_symbol = defaultdict(list)
    for alert in alerts:
        by_symbol[(alert["symbol"], alert["side"])].append(alert)
    details = []
    for event in events:
        early, first = None, None
        threshold = event["entry"]*(1.2 if event["side"] == "多" else .8)
        for alert in by_symbol[(event["symbol"], event["side"])]:
            # At the beginning of the threshold-hit bar its high/low is unknown.
            if not event["ts"] <= alert["ts"] <= event["first_hit_ts"]:
                continue
            entry_bar = series[event["symbol"]].get(alert["ts"])
            if entry_bar is None:
                continue
            price = entry_bar[1]
            remaining = ((threshold/price-1) if event["side"] == "多" else (1-threshold/price))*100
            detail = {"alert_ts": alert["ts"], "remaining_to_threshold_pct": remaining,
                      "lead_hours": (event["first_hit_ts"] - alert["ts"])/HOUR}
            if first is None:
                first = detail
            if remaining >= PLAN["early_capture_min_remaining_pct"]:
                early = detail
                break
        details.append({**event, "first_alert": first, "early_alert": early})
    cohort_alerts = [a for a in alerts if alert_end_ts is None or a["ts"] < alert_end_ts]
    known, useful, unknown = [], [], 0
    for alert in cohort_alerts:
        label = excursion(series[alert["symbol"]], alert["ts"], alert["side"],symbol=alert["symbol"])
        if label is None:
            unknown += 1
        else:
            known.append(label["mfe_pct"])
            useful.append(label["mfe_pct"] >= PLAN["move_pct"])
    n = len(events)
    return {"events": n, "captured_before_hit": sum(d["first_alert"] is not None for d in details),
            "captured_with_10pct_remaining": sum(d["early_alert"] is not None for d in details),
            "early_recall_pct": 100*sum(d["early_alert"] is not None for d in details)/n if n else None,
            "alerts_6h_deduped": len(cohort_alerts),
            "followup_alerts_for_event_capture": len(alerts)-len(cohort_alerts),
            "known_alert_outcomes": len(known),
            "unknown_alert_outcomes": unknown, "alerts_followed_by_20pct_move": sum(useful),
            "no_20pct_move_pct": 100*(1-sum(useful)/len(known)) if known else None,
            "event_details": details}


def replay(cache, tokens, output):
    output.mkdir(parents=True, exist_ok=True)
    (output / "plan.json").write_text(json.dumps(PLAN, indent=2))
    manifest = json.loads((cache / "manifest.json").read_text())
    alpha_sha = hashlib.sha256(json.dumps(tokens, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if alpha_sha != manifest["alpha_sha256"]:
        raise ValueError("Alpha snapshot differs from download manifest")
    if manifest.get("universe_revision")!=UNIVERSE_REVISION:
        raise ValueError("archive universe identity revision changed; refresh download manifest")
    start, end = millis(PLAN["start"]), millis(PLAN["end_exclusive"])
    monitor_end = millis(PLAN["event_monitor_end_exclusive"])
    groups, excluded = membership(tokens)
    series, eligible, hourly_rows, hourly_features, coverage = {}, defaultdict(set), defaultdict(dict), defaultdict(dict), []
    for record in manifest["records"]:
        if record["status"] != "ok":
            continue
        symbol = record["symbol"]
        if symbol[:-4] not in groups:
            raise ValueError("archive manifest has a symbol outside the resolved Alpha identity set")
        bars = load_bars(cache, record)
        series[symbol] = {b[0]: b for b in bars}
        tokens_for_symbol = groups[symbol[:-4]]
        listed = min(int(t["listingTime"]) for t in tokens_for_symbol)
        eligible_count = 0
        for index, bar in enumerate(bars):
            ts = bar[0] + HOUR
            if (not max(start, listed) <= ts < monitor_end
                    or not historical_identity(symbol,ts)["allowed"]):
                continue
            window = bars[max(0, index-24):index+1]
            if len(window) != 25 or any(b[0] != window[0][0]+k*HOUR for k,b in enumerate(window)):
                continue
            qv = sum(b[7] for b in window[-24:])
            if qv < PLAN["radar_min_quote_volume_24h"]:
                continue
            if ts < end:
                eligible[symbol].add(ts); eligible_count += 1
            feat = closed_activity(window, HOUR, ts, "1h")
            move = feat.get("price_change_1h")
            feat["radar_side_1h"] = "多" if move is not None and move > 0 else "空" if move is not None and move < 0 else None
            hourly_rows[ts][symbol] = {"quote_vol_24h": qv,
                                      "change_24h": (bar[4]/window[0][4]-1)*100}
            hourly_features[ts][symbol] = feat
        gaps = sum(max(0, (b[0]-a[0])//HOUR-1) for a,b in zip(bars,bars[1:]))
        coverage.append({"symbol": symbol, "bars": len(bars), "missing_internal_hours": gaps,
                         "historical_identity": historical_identity(symbol,start),
                         "alpha_listed_ts_from_current_snapshot": listed,
                         "eligible_hours": eligible_count, "file": record["file"], "sha256": record["sha256"]})
        if len(coverage) % 25 == 0:
            print("replay inputs", len(coverage), flush=True)
    events = build_events(series, eligible)
    variants = {"legacy_subdeep": legacy_candidates, "all_pool_volume": lambda r,f: legacy_candidates(r,f,False),
                "impulse_priority": lambda r,f: build_radar(r,f,20_000_000,len(r))}
    summaries, all_alerts, followup_alerts, miss_diagnostics = {}, {}, {}, {}
    for name, detector in variants.items():
        ranked = {ts: detector(hourly_rows[ts], hourly_features[ts]) for ts in sorted(hourly_rows)}
        for top in PLAN["ranks"]:
            alerts, last = [], {}
            for ts, candidates in ranked.items():
                for candidate in candidates[:top]:
                    symbol = candidate["symbol"]
                    side = candidate.get("side") or hourly_features[ts][symbol].get("radar_side_1h")
                    key = (symbol, side)
                    if side is None or ts < last.get(key, 0) + PLAN["alert_cooldown_hours"]*HOUR:
                        continue
                    alerts.append({"symbol": symbol, "ts": ts, "side": side})
                    last[key] = ts
            label = "%s_top%d" % (name, top)
            summaries[label] = assess(events, alerts, series, alert_end_ts=end)
            all_alerts[label] = [a for a in alerts if a["ts"] < end]
            followup_alerts[label] = [a for a in alerts if a["ts"] >= end]
        if name == "impulse_priority":
            # Discovery misses are diagnosed without changing thresholds: raw
            # triggers -> top4 display -> research-only six-hour deduplication.
            diagnostic_details = {}
            for limit in (None, 4):
                raw_alerts = []
                for ts, candidates in ranked.items():
                    for candidate in candidates if limit is None else candidates[:limit]:
                        symbol = candidate["symbol"]
                        side = candidate.get("side") or hourly_features[ts][symbol].get("radar_side_1h")
                        if side is not None:
                            raw_alerts.append({"symbol": symbol, "ts": ts, "side": side})
                diagnostic_details[limit] = assess(events, raw_alerts, series, end)["event_details"]
            counts, details = {}, []
            for shown, raw, shown_without_dedupe in zip(summaries["impulse_priority_top4"]["event_details"],
                    diagnostic_details[None], diagnostic_details[4]):
                if shown["early_alert"]:
                    reason = "captured_early"
                elif shown_without_dedupe["early_alert"]:
                    reason = "research_6h_deduplication"
                elif raw["early_alert"]:
                    reason = "top4_rank_cutoff"
                elif raw["first_alert"]:
                    reason = "trigger_too_late_for_10pct_room"
                else:
                    reason = "no_same_side_volume_trigger_before_first_20pct_hit"
                counts[reason] = counts.get(reason, 0) + 1
                details.append({"symbol": shown["symbol"], "ts": shown["ts"], "side": shown["side"],
                                "reason": reason, "raw_first_alert": raw["first_alert"],
                                "raw_early_alert": raw["early_alert"]})
            miss_diagnostics = {"scope": "1h projection; top4; research deduplication distinct from live display",
                                "counts": counts, "details": details}
    result = {"plan": PLAN, "code_revision": code_revision(),
              "membership_exclusions": excluded, "input_manifest": manifest,
              "coverage": coverage, "summaries": summaries}
    (output / "results.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    (output / "alerts.json").write_text(json.dumps(all_alerts, ensure_ascii=False, indent=2))
    (output / "followup_alerts.json").write_text(json.dumps(followup_alerts, ensure_ascii=False, indent=2))
    (output / "miss_diagnostics.json").write_text(json.dumps(miss_diagnostics, ensure_ascii=False, indent=2))
    compact = {k:{a:b for a,b in v.items() if a != "event_details"} for k,v in summaries.items()}
    (output / "summary.json").write_text(json.dumps(compact, indent=2))
    print(json.dumps({"symbols": len(coverage), "eligible_symbols": sum(c["eligible_hours"] > 0 for c in coverage),
                      "events": len(events), "summaries": compact}, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--alpha-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--download-only", action="store_true")
    args = parser.parse_args()
    tokens = parse_tokens(json.loads(args.alpha_file.read_text()))
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "plan.json").write_text(json.dumps(PLAN, indent=2))
    (args.output / "alpha_membership_snapshot.json").write_text(json.dumps(tokens, ensure_ascii=False, indent=2))
    if args.download_only:
        result = download(args.cache, tokens, PLAN["month"])
        print({"candidates": result["candidate_count"], "available": sum(r["status"] == "ok" for r in result["records"])})
    else:
        replay(args.cache, tokens, args.output)


if __name__ == "__main__":
    main()
