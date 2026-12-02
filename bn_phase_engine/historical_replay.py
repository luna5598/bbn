"""Fixed-parameter, closed-bar replay of strict Chanlun on official UM archives.

python historical_replay.py --cache /path/to/archive-cache --download-only
python historical_replay.py --cache /path/to/archive-cache --output replay.json
All reported returns exclude funding (the kline archive has no settlement mark).
"""
from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import csv
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import sys
import urllib.request
import zipfile

QUARTER, HOUR = 900_000, 3_600_000
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT", "LINKUSDT")
MONTHS = ("2025-01", "2025-02", "2025-03")
BASE = "https://data.binance.vision/data/futures/um/monthly/klines"


def millis(date):
    return int(dt.datetime.fromisoformat(date).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)


def download(cache, months=MONTHS):
    cache.mkdir(parents=True, exist_ok=True)
    def one(job):
        symbol, month = job
        name = "%s-15m-%s.zip" % (symbol, month)
        path = cache / name
        url = "%s/%s/15m/%s" % (BASE, symbol, name)
        checksum_path = cache / (name + ".CHECKSUM")
        if not checksum_path.exists():
            checksum_path.write_bytes(urllib.request.urlopen(url + ".CHECKSUM", timeout=30).read())
        checksum = checksum_path.read_text().split()[0]
        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
            data = urllib.request.urlopen(url, timeout=30).read()
            if hashlib.sha256(data).hexdigest() != checksum:
                raise ValueError("checksum mismatch: " + name)
            path.write_bytes(data)
        return {"file": name, "sha256": checksum, "url": url}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        records = list(pool.map(one, [(s,m) for s in SYMBOLS for m in months]))
    (cache / "manifest.json").write_text(json.dumps(records, indent=2))
    return records


def load_symbol(cache, symbol, months=MONTHS):
    rows = {}
    for month in months:
        path = cache / ("%s-15m-%s.zip" % (symbol, month))
        expected = (cache / (path.name + ".CHECKSUM")).read_text().split()[0]
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("checksum mismatch: " + path.name)
        with zipfile.ZipFile(path) as archive:
            content = archive.read(archive.namelist()[0]).decode()
        for raw in csv.reader(io.StringIO(content)):
            if not raw or not raw[0].isdigit():
                continue
            timestamp = int(raw[0])
            if timestamp > 10**14:
                timestamp //= 1000
            row = [timestamp, *[float(v) for v in raw[1:5]], float(raw[7])]
            if timestamp in rows and rows[timestamp] != row:
                raise ValueError("conflicting archive candle")
            rows[timestamp] = row
    bars = [rows[t] for t in sorted(rows)]
    # Preserve source gaps. No interpolation: strategy sanitization and execution
    # will reject incomplete windows, and metadata reports every missing interval.
    hourly = []
    for start in sorted({bar[0] // HOUR * HOUR for bar in bars}):
        block = [rows.get(start + i*QUARTER) for i in range(4)]
        if any(bar is None for bar in block):
            continue
        hourly.append([block[0][0], block[0][1], max(b[2] for b in block),
                       min(b[3] for b in block), block[-1][4], sum(b[5] for b in block)])
    return bars, hourly


def replay(cache, engine, output, months=MONTHS, start_date="2025-02-01",
           end_date="2025-03-26", cutoff_date="2025-04-01"):
    sys.path.insert(0, str(engine.resolve()))
    import backtest as B
    from strategies import load
    from strategies.base import Metrics
    from execution_path import simulate_levels_detailed
    from dataclasses import asdict
    spec = load("chanlun_standard")
    start, end = millis(start_date), millis(end_date)
    cutoff = millis(cutoff_date)
    raw_events, series, counts, data_rows, gaps = [], {}, {}, {}, {}
    for symbol in SYMBOLS:
        bars, hourly = load_symbol(cache, symbol, months)
        series[symbol] = bars
        data_rows[symbol] = len(bars)
        gaps[symbol] = [{"after_open_ts":a[0],"before_open_ts":b[0],
                         "missing_quarters":(b[0]-a[0])//QUARTER-1}
                        for a,b in zip(bars,bars[1:]) if b[0]-a[0] != QUARTER]
        hourly_closes = [b[0]+HOUR for b in hourly]
        for index, bar in enumerate(bars):
            timestamp = bar[0] + QUARTER  # decision uses only already-closed candles
            if not start <= timestamp < end or (timestamp // 60_000) % 60 not in (15,45):
                continue
            right = bisect.bisect_right(hourly_closes, timestamp)
            features = {"klines_1h": hourly[max(0,right-199):right],
                        "klines_15m": bars[max(0,index-94):index+1],
                        "klines_1h_asof_ts": timestamp, "klines_15m_asof_ts": timestamp,
                        "last": bar[4]}
            verdict = spec.classify(Metrics(symbol, extras=features))
            key = "%s/%s/%s" % (verdict.phase, verdict.confidence, spec.is_actionable(verdict))
            counts[key] = counts.get(key,0)+1
            if (verdict.side not in ("多","空") or not
                    (verdict.confidence in ("medium","high") or verdict.track_for_backtest)):
                continue
            raw_events.append(dict(ts=timestamp,symbol=symbol,strategy=spec.name,
                strategy_revision=spec.revision,phase_id=verdict.phase_id,phase=verdict.phase,
                side=verdict.side,confidence=verdict.confidence,actionable=spec.is_actionable(verdict),
                entry_price=bar[4],signal_entry_price=verdict.entry_price,
                stop_price=verdict.stop_price,target_price=verdict.target_price,
                entry_mode=verdict.entry_mode))
        print("replayed",symbol,flush=True)
    events = B.dedupe(raw_events,3.)
    results = {}
    for horizon in (4,24,72):
        trades, reasons, summary_groups = [], {}, {}
        for event in events:
            if event["entry_mode"] not in ("market","limit"):
                continue
            result = simulate_levels_detailed(event["entry_price"],event["ts"],series[event["symbol"]],
                event["side"],event["stop_price"],event["target_price"],event["entry_mode"],
                event["signal_entry_price"],wait_candles=16,horizon_candles=horizon*4,as_of_ts=cutoff)
            net = None if result.gross_return is None else B.apply_costs(result.gross_return,.05,.05)
            cohort = "actionable" if event["actionable"] else "control"
            for label in (cohort,cohort+"/"+event["phase"]):
                group = summary_groups.setdefault(label,{"returns":[],"events":0,"reasons":{},"symbols":set()})
                group["events"] += 1
                group["symbols"].add(event["symbol"])
                group["reasons"][result.reason] = group["reasons"].get(result.reason,0)+1
                if net is not None: group["returns"].append(net)
            trades.append({**event,"execution":asdict(result),"net_before_funding":net})
        summaries = {}
        for label,group in summary_groups.items():
            summaries[label] = {**B.stats(group["returns"]),"events":group["events"],
                                "symbols":len(group["symbols"]),"reasons":group["reasons"]}
        results[str(horizon)] = dict(summary=summaries,trades=trades)
    source_hash = hashlib.sha256()
    for source in sorted(engine.rglob("*.py")):
        if not source.name.startswith("test_"):
            source_hash.update(str(source.relative_to(engine)).encode())
            source_hash.update(source.read_bytes())
    metadata = dict(strategy=spec.name,revision=spec.revision,thresholds=spec.TH,
        engine_source_sha256=source_hash.hexdigest(),
        archive_manifest=json.loads((cache / "manifest.json").read_text()),
        symbols=SYMBOLS,data_rows=data_rows,source_gaps=gaps,decision_start=start_date+"T00:00:00Z",
        decision_end_exclusive=end_date+"T00:00:00Z",as_of=cutoff_date+"T00:00:00Z",
        warmup=months[0],scan_minutes=[15,45],fee_pct=.05,slippage_pct=.05,
        funding="excluded: archive does not provide exact settlement markPrice",
        wait_hours=4,dedupe_gap_hours=3,raw_events=len(raw_events),events=len(events),
        notes=["retrospective fixed-universe event study; no portfolio equity or position sizing",
               "no tuning or horizon selection; correlated/overlapping signals remain possible",
               "not out-of-sample validation: strategy was developed after these historical dates",
               "next full 15m path; signal-bar remainder and order book execution unobserved"])
    payload = dict(meta=metadata,scan_counts=counts,results=results)
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(payload,ensure_ascii=False,indent=2))
    print(json.dumps({k:v["summary"].get("actionable") for k,v in results.items()},ensure_ascii=False))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--cache",type=Path,required=True)
    p.add_argument("--engine",type=Path,default=Path(__file__).resolve().parent)
    p.add_argument("--output",type=Path,default=Path("replay.json"))
    p.add_argument("--download-only",action="store_true")
    p.add_argument("--offline",action="store_true")
    p.add_argument("--months",nargs="+",default=list(MONTHS))
    p.add_argument("--start",default="2025-02-01")
    p.add_argument("--end",default="2025-03-26",help="exclusive decision cutoff")
    p.add_argument("--as-of",default="2025-04-01")
    a=p.parse_args()
    if not a.offline: download(a.cache,a.months)
    if not a.download_only: replay(a.cache,a.engine,a.output,a.months,a.start,a.end,a.as_of)


if __name__ == "__main__":
    main()
