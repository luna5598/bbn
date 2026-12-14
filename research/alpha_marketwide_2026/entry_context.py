"""Point-in-time inputs for the Alpha entry validation. No private endpoints."""
from bisect import bisect_right
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
from math import isfinite
import time
from urllib.error import HTTPError
from urllib.parse import quote
import zipfile

from fetch_market import H, FIVE, Q, request, store, unpack
from archive_cache import load_month
from funding_sensitivity import download, funding_index

METRICS = "https://data.binance.vision/data/futures/um/daily/metrics"


def oi_days(events):
    """Request only the UTC dates needed by the two lagged OI observations."""
    return {(e["symbol"], datetime.fromtimestamp(ts/1000, timezone.utc).date().isoformat())
            for e in events for ts in (e["decision_ts"]-FIVE, e["decision_ts"]-FIVE-H)}


def validate_day(raw, symbol, day):
    index = {}
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        if len(archive.namelist()) != 1:
            raise ValueError("Expected a single metrics CSV")
        rows = csv.DictReader(io.StringIO(archive.read(archive.namelist()[0]).decode("utf-8-sig")))
        for row in rows:
            stamp = row["create_time"]
            dt = datetime.fromisoformat(stamp)
            if len(stamp) != 19 or dt.isoformat(sep=" ") != stamp:
                raise ValueError(f"Unexpected metrics timestamp for {symbol} {day}")
            dt = dt.replace(tzinfo=timezone.utc)
            t = int(dt.timestamp() * 1000)
            if row["symbol"] != symbol or dt.date().isoformat() != day or t % FIVE:
                raise ValueError(f"Unexpected metrics identity or time for {symbol} {day}")
            amount = row["sum_open_interest"]
            if not amount:
                continue
            value = float(amount)
            if not isfinite(value) or value < 0 or (t in index and value != index[t]):
                raise ValueError(f"Invalid or conflicting open interest for {symbol} {day}")
            index[t] = value
    return index


def metrics_day(folder, symbol, day, fetch):
    name = f"{symbol}-metrics-{day}.zip"
    path = folder / name
    checksum = folder / (name+".CHECKSUM")
    if not path.exists() and fetch:
        url = METRICS + "/" + quote(symbol, safe="") + "/" + quote(name, safe="")
        for attempt in range(3):
            try:
                digest = request(url+".CHECKSUM").decode().split()[0].lower()
                raw = request(url)
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("Open interest checksum mismatch: " + name)
                checksum.write_text(digest)
                tmp = path.with_suffix(".part")
                tmp.write_bytes(raw)
                tmp.replace(path)
                break
            except HTTPError as exc:
                if exc.code == 404:
                    return symbol, name, None, {}
                if exc.code < 500 or attempt == 2:
                    raise
            except OSError:
                if attempt == 2:
                    raise
            time.sleep(2)
    if not path.exists():
        return symbol, name, None, {}
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != checksum.read_text().strip().split()[0].lower():
        raise ValueError("Open interest checksum mismatch: " + name)
    return symbol, name, digest, validate_day(raw, symbol, day)


def load_oi(folder, events, fetch, workers):
    if fetch:
        folder.mkdir(exist_ok=True, parents=True)
    data, hashes = {}, {}
    # Keep at most one batch in flight. On a rate-limit response, leave all
    # unscheduled dates untouched so the caller can resume with the same cache.
    remaining = iter(sorted(oi_days(events)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        while True:
            while len(pending) < workers:
                pair = next(remaining, None)
                if pair is None:
                    break
                pending.add(pool.submit(metrics_day, folder, *pair, fetch))
            if not pending:
                break
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for job in done:
                symbol, name, digest, series = job.result()
                data.setdefault(symbol, {}).update(series)
                hashes[name] = digest
    if events and not any(hashes.values()):
        raise ValueError("No open interest files. Download the metrics cache first.")
    return data, dict(sorted(hashes.items()))


def change_oi(series, decision):
    now = series.get(decision-FIVE)
    previous = series.get(decision-FIVE-H)
    if not now or not previous:
        return None
    return 100 * (now / previous - 1)


def settled_rate(records, decision):
    i = bisect_right(records, decision-FIVE, key=lambda r: r["fundingTime"])
    if i and decision-FIVE-records[i-1]["fundingTime"] <= 8*H:
        return float(records[i-1]["fundingRate"])
    return None


def load_btc(folder):
    manifest = folder/"manifest-15m.json"
    closes = {}
    for rec in json.loads(manifest.read_text()):
        if rec["symbol"] != "BTCUSDT" or rec["interval"] != "15m" or rec["status"] != "ok":
            raise ValueError("Use a complete BTC-only 15m cache")
        for bar in load_month(folder, rec):
            if bar[0]+Q in closes:
                raise ValueError("Duplicate BTC candle")
            closes[bar[0]+Q] = bar[4]
    if not closes:
        raise ValueError("No BTC history")
    return closes, hashlib.sha256(manifest.read_bytes()).hexdigest()


def btc_change(closes, signal):
    if signal in closes and signal-4*H in closes:
        return 100 * (closes[signal]/closes[signal-4*H] - 1)
    return None


def load_rates(folder, events, start, end, fetch):
    symbols = {e["symbol"] for e in events}
    indexed, raw, hashes = {}, {}, {}
    if fetch:
        folder.mkdir(parents=True, exist_ok=True)
    for s in sorted(symbols):
        path = folder / (s+".json.gz")
        if not path.exists() and fetch:
            rows = download(s, start-12*H, end)
            if not rows:
                raise ValueError("No funding history for " + s)
            store(path, json.dumps(rows, allow_nan=False).encode())
        rows = raw[s] = unpack(path)
        trades = [e for e in events if e["symbol"] == s]
        indexed[s] = funding_index(s, rows, min(e["entry_ts"] for e in trades),
                                   max(e["execution"]["exit_ts_max"] for e in trades))
        hashes[s] = hashlib.sha256(path.read_bytes()).hexdigest()
    return raw, indexed, hashes
