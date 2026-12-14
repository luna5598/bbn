"""Checksummed, version-pinned public kline archive inputs for research."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
import datetime as dt
import hashlib
import io
import json
import math
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile

BASE = "https://data.binance.vision/data/futures/um/monthly/klines"
INTERVALS = {"1m": 60000, "5m": 300000, "15m": 900000, "1h": 3600000}


def fetch_monthly(cache, symbols, months, interval="15m", workers=12):
    cache = Path(cache); cache.mkdir(parents=True, exist_ok=True)
    if interval not in INTERVALS:
        raise ValueError("unsupported interval")
    def one(symbol, month):
        name = "%s-%s-%s.zip" % (symbol, interval, month)
        url = urllib.parse.quote("%s/%s/%s/%s" % (BASE, symbol, interval, name), safe="/:")
        path, checksum_path = cache/name, cache/(name+".CHECKSUM")
        receipt = cache/(name+".receipt.json")
        for attempt in range(2):
            try:
                if not checksum_path.exists():
                    with urllib.request.urlopen(url+".CHECKSUM", timeout=25) as response:
                        content = response.read()
                    expected = content.decode().split()[0]
                    if not re.fullmatch("[a-fA-F0-9]{64}", expected):
                        raise ValueError("invalid checksum response")
                    checksum_path.write_bytes(content)
                expected = checksum_path.read_text().split()[0].lower()
                if not path.exists():
                    with urllib.request.urlopen(url, timeout=25) as response:
                        content = response.read()
                        headers = {key: response.headers.get(key) for key in ("ETag", "Last-Modified")}
                    if hashlib.sha256(content).hexdigest() != expected:
                        raise ValueError("download checksum mismatch")
                    path.write_bytes(content)
                    receipt.write_text(json.dumps({"url":url,"sha256":expected,
                        "fetched_at":dt.datetime.now(dt.timezone.utc).isoformat(),"headers":headers}))
                if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                    raise ValueError("cached version corrupt; refusing silent replacement")
                return {"symbol":symbol,"month":month,"interval":interval,"file":name,
                        "url":url,"sha256":expected,"status":"ok",
                        "receipt":json.loads(receipt.read_text()) if receipt.exists() else None}
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    return {"symbol":symbol,"month":month,"interval":interval,"url":url,"status":"archive_404"}
                if attempt:
                    return {"symbol":symbol,"month":month,"status":"error","error":str(exc)}
            except Exception as exc:
                if attempt:
                    return {"symbol":symbol,"month":month,"status":"error","error":str(exc)}
    records=[]
    jobs=[(s,m) for s in sorted(set(symbols)) for m in months]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(one,*job) for job in jobs]
        for future in as_completed(futures):
            records.append(future.result())
            if len(records)%50==0:
                print("archive inputs %d/%d"%(len(records),len(jobs)),flush=True)
    records.sort(key=lambda r:(r["symbol"],r["month"]))
    (cache/("manifest-"+interval+".json")).write_text(json.dumps(records,ensure_ascii=False,indent=2))
    return records


def load_month(cache, record, *, needed=None):
    """Validate archive hash and requested bars. Optional needed contains millisecond open times."""
    if record["status"]!="ok":
        return []
    path=Path(cache)/record["file"];raw=path.read_bytes()
    if hashlib.sha256(raw).hexdigest()!=record["sha256"]:
        raise ValueError("checksum mismatch: "+path.name)
    interval=INTERVALS[record["interval"]]
    month_start=dt.datetime.strptime(record["month"],"%Y-%m").replace(tzinfo=dt.timezone.utc)
    next_month=month_start.replace(year=month_start.year+1,month=1) if month_start.month==12 else month_start.replace(month=month_start.month+1)
    start,end=int(month_start.timestamp()*1000),int(next_month.timestamp()*1000)
    rows={}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for source in csv.reader(io.StringIO(archive.read(archive.namelist()[0]).decode())):
            if not source or not source[0].isdigit():
                continue
            ts=int(source[0]);ts=ts//1000 if ts>10**14 else ts
            if needed is not None and ts not in needed:
                continue
            close_ts=int(source[6]);close_ts=close_ts//1000 if close_ts>10**14 else close_ts
            prices=list(map(float,source[1:5]));quote=float(source[7]);taker=float(source[10])
            if (not start<=ts<end or ts%interval or close_ts!=ts+interval-1
                    or not all(math.isfinite(v) and v>0 for v in prices)
                    or prices[2]>min(prices[0],prices[3]) or prices[1]<max(prices[0],prices[3])
                    or not math.isfinite(quote) or quote<0
                    or not math.isfinite(taker) or not 0<=taker<=quote):
                raise ValueError("invalid candle: %s @ %s"%(path.name,ts))
            row=[ts,*prices,0,close_ts,quote,0,0,taker]
            if ts in rows and rows[ts]!=row:
                raise ValueError("conflicting candle: "+path.name)
            rows[ts]=row
    return [rows[t] for t in sorted(rows)]


def hourly_from_quarters(quarters):
    index={b[0]:b for b in quarters};hour=3600000;quarter=900000;result=[]
    for start in sorted({t//hour*hour for t in index}):
        block=[index.get(start+k*quarter) for k in range(4)]
        if any(b is None for b in block):
            continue
        result.append([start,block[0][1],max(b[2] for b in block),min(b[3] for b in block),
                       block[-1][4],0,start+hour-1,sum(b[7] for b in block),0,0,sum(b[10] for b in block)])
    return result
