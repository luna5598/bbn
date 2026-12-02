"""Closed native USD-M history bootstrap and gap repair, with source provenance.

Only official public futures REST/archives are used. Archive rows become
available when imported, never retroactively at the candle close. A blocked
current-day REST gap remains a gap. No credentials or order methods are used.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from stream_state import CandleStore, INTERVALS, integer, numeric, symbols_from_text

REVISION = "native_history_visible_on_import_v1"
TARGETS = {"1h": 200, "15m": 100}
SHADOW_TARGETS = {"1h": 25, "15m": 97}
DAY = 86_400_000
ARCHIVE_BASE = "https://data.binance.vision/data/futures/um/daily/klines"
REST_HOST = "fapi.binance.com"
REST_URLS = {
    "fapi.binance.com": "https://fapi.binance.com/fapi/v1/klines",
    "www.binance.com": "https://www.binance.com/fapi/v1/klines",
}
REST_URL = REST_URLS[REST_HOST]


def now_ms(): return time.time_ns()//1_000_000


def normalize_bar(raw, interval):
    if not isinstance(raw, (list, tuple)) or len(raw) < 11:
        raise ValueError("invalid kline row")
    start, end = integer(raw[0]), integer(raw[6])
    if start > 10**14 or end > 10**14:
        if not (start > 10**14 and end > 10**14 and start % 1000 == 0 and end % 1000 == 999):
            raise ValueError("inconsistent microsecond timestamps")
        start, end = start//1000, end//1000
    if start % INTERVALS[interval] or end != start+INTERVALS[interval]-1:
        raise ValueError("invalid candle grid")
    o, h, low, close = [numeric(raw[i], True) for i in range(1, 5)]
    volume, quote, taker_base, taker_quote = [numeric(raw[i]) for i in (5, 7, 9, 10)]
    count = integer(raw[8])
    if (not low <= min(o, close) <= max(o, close) <= h
            or min(volume, quote, taker_base, taker_quote) < 0
            or taker_base > volume or taker_quote > quote):
        raise ValueError("invalid OHLC/volume/flow")
    return [start, o, h, low, close, volume, end, quote, count, taker_base, taker_quote]


def validate_rows(raw, interval, bounds):
    rows = {}
    for source in raw:
        row = normalize_bar(source, interval)
        if not bounds[0] <= row[0] < bounds[1]:
            raise ValueError("candle outside source bounds")
        if row[0] in rows and rows[row[0]] != row:
            raise ValueError("conflicting source duplicate")
        rows[row[0]] = row
    return [rows[t] for t in sorted(rows)]


def parse_archive(content, interval, start, end):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = [p for p in archive.namelist() if not p.endswith("/")]
        if len(members) != 1 or archive.getinfo(members[0]).file_size > 64_000_000:
            raise ValueError("unexpected archive members/size")
        reader = list(csv.reader(io.StringIO(archive.read(members[0]).decode("utf-8-sig"))))
    if reader and reader[0] and reader[0][0].strip() in ("open_time", "openTime"):
        reader = reader[1:]
    if not reader:
        raise ValueError("empty archive")
    return validate_rows(reader, interval, (start, end))


def gap_plan(store, symbols, asof, targets=None):
    targets = TARGETS if targets is None else targets
    jobs = []
    for symbol in symbols:
        for interval, count in targets.items():
            if interval not in INTERVALS or not isinstance(count, int) or not 1 <= count <= 1000:
                raise ValueError("invalid history target")
            step = INTERVALS[interval]
            end = asof//step*step
            start = max(0, end-count*step)
            known = {b[0] for b in store.closed(symbol, interval, asof, count+1)}
            proven = store.known_origins(symbol, interval, start, end, asof)
            unverified = {t for t in known if start <= t < end and t not in proven}
            known &= proven
            missing = [t for t in range(start, end, step) if t not in known]
            jobs.append({"symbol": symbol, "interval": interval, "target_start": start,
                         "target_end": end, "expected_bars": (end-start)//step,
                         "missing_count": len(missing), "missing_open_ts": missing,
                         "unverified_origin_count": len(unverified),
                         "query_start": min(missing) if missing else end,
                         "query_end": max(missing)+step if missing else end})
    return jobs


class HistoryLoader:
    """Network/cache only; never uses a SQLite connection in a worker thread."""
    def __init__(self, cache, rest_enabled=True, timeout=8, get=None, *, rest_host=REST_HOST):
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.rest_enabled, self.timeout = rest_enabled, timeout
        self.rest_url = REST_URLS[rest_host]
        self.rest_blocked_until = 0
        self.rest_unavailable = {}
        self.unavailable = {}
        self.cancel = threading.Event()
        self._getter = get

    @staticmethod
    def retry_delay_ms(headers, minimum):
        try:
            value = float((headers or {}).get("Retry-After", "0"))
            return max(minimum, int(value*1000)) if math.isfinite(value) and value > 0 else minimum
        except (TypeError, ValueError, OverflowError):
            return minimum

    def get(self, url):
        if self.cancel.is_set():
            raise InterruptedError("history fetch stopped")
        if self._getter is not None:
            return self._getter(url)
        proxy = os.environ.get("BN_PROXY")
        opener = (urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
                  if proxy else urllib.request.build_opener())
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "bn-phase-history/1"}), timeout=self.timeout) as r:
            raw = r.read(64_000_001)
        if len(raw) > 64_000_000:
            raise ValueError("oversized history response")
        return raw

    def archive(self, job):
        symbol, interval, day = job
        start = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp()*1000)
        name = "%s-%s-%s.zip" % (symbol, interval, day)
        url = urllib.parse.quote("%s/%s/%s/%s" % (ARCHIVE_BASE, symbol, interval, name), safe="/:")
        result = {"kind": "official_um_daily_archive", "symbol": symbol, "interval": interval, "day": day, "url": url}
        if self.unavailable.get(url, 0) > now_ms():
            return {**result, "status": "cooldown"}
        path, checksum = self.cache/name, self.cache/(name+".CHECKSUM")
        receipt = self.cache/(name+".receipt.json")
        cache_hit = path.exists()
        try:
            check = checksum.read_bytes() if checksum.exists() else self.get(url+".CHECKSUM")
            words = check.decode().split()
            if (not words or not re.fullmatch(r"[0-9a-fA-F]{64}", words[0])
                    or len(words) > 1 and words[1].lstrip("*") != name):
                raise ValueError("invalid publisher checksum")
            expected = words[0].lower()
            content = path.read_bytes() if path.exists() else self.get(url)
            if hashlib.sha256(content).hexdigest() != expected:
                raise ValueError("pinned archive checksum mismatch")
            rows = parse_archive(content, interval, start, start+DAY)
            if self.cancel.is_set():
                return {**result, "status": "cancelled"}
            # Validate everything before publishing cached bytes or source rows.
            if not path.exists():
                tmp = path.with_name(path.name+".part")
                tmp.write_bytes(content); os.replace(tmp, path)
                receipt.write_text(json.dumps({"url": url, "sha256": expected, "downloaded_at_ms": now_ms()}))
            if not checksum.exists():
                checksum.write_bytes(check)
            original = json.loads(receipt.read_text()) if receipt.exists() else {}
            if original and (original.get("url") != url or original.get("sha256") != expected):
                raise ValueError("cache receipt disagrees with pinned archive")
            return {**result, "status": "ok", "sha256": expected, "cache_hit": cache_hit,
                    "publisher_downloaded_at_ms": original.get("downloaded_at_ms"),
                    "rows": rows, "fetched_at_ms": now_ms(), "file": name}
        except urllib.error.HTTPError as exc:
            self.unavailable[url] = now_ms()+self.retry_delay_ms(exc.headers, 1_800_000 if exc.code == 404 else 300_000)
            return {**result, "status": "archive_404" if exc.code == 404 else "http_error", "http_status": exc.code}
        except (OSError, ValueError, IndexError, TypeError, zipfile.BadZipFile, UnicodeError, InterruptedError) as exc:
            self.unavailable[url] = now_ms()+300_000
            return {**result, "status": "error", "error_type": type(exc).__name__}

    def fetch(self, plan):
        sources, archive_jobs = [], set()
        asof = now_ms()
        for job in plan:
            if not job["missing_count"] or self.cancel.is_set():
                continue
            symbol, interval = job["symbol"], job["interval"]
            remaining = set(job["missing_open_ts"])
            params = {"symbol": symbol, "interval": interval, "startTime": job["query_start"],
                      "endTime": job["query_end"]-1, "limit": min(1000, (job["query_end"]-job["query_start"])//INTERVALS[interval])}
            url = self.rest_url+"?"+urllib.parse.urlencode(params)
            source = {"kind": "official_um_rest", "symbol": symbol, "interval": interval, "url": url}
            if self.rest_enabled and asof >= max(self.rest_blocked_until, self.rest_unavailable.get((symbol, interval), 0)):
                try:
                    raw = self.get(url)
                    body = json.loads(raw)
                    if not isinstance(body, list):
                        raise ValueError("not a public kline list")
                    rows = validate_rows(body, interval, (job["query_start"], job["query_end"]))
                    digest = hashlib.sha256(raw).hexdigest()
                    snapshot = self.cache/("rest-"+digest+".json")
                    if snapshot.exists() and hashlib.sha256(snapshot.read_bytes()).hexdigest() != digest:
                        raise ValueError("pinned REST snapshot corrupt")
                    if not snapshot.exists():
                        snapshot.write_bytes(raw)
                    sources.append({**source, "status": "ok", "sha256": digest, "file": snapshot.name,
                                    "fetched_at_ms": now_ms(), "rows": rows})
                    remaining -= {b[0] for b in rows}
                except urllib.error.HTTPError as exc:
                    retry = now_ms()+self.retry_delay_ms(exc.headers, 300_000)
                    if exc.code in (403, 418, 429, 451) or exc.code >= 500:
                        self.rest_blocked_until = retry
                    else:
                        self.rest_unavailable[(symbol, interval)] = retry
                    sources.append({**source, "status": "http_error", "http_status": exc.code})
                except (OSError, ValueError, TypeError, IndexError, InterruptedError) as exc:
                    self.rest_blocked_until = now_ms()+300_000
                    sources.append({**source, "status": "error", "error_type": type(exc).__name__})
            else:
                sources.append({**source, "status": "disabled" if not self.rest_enabled else "cooldown"})
            for t in remaining:
                day = dt.datetime.fromtimestamp(t/1000, dt.timezone.utc).date().isoformat()
                archive_jobs.add((symbol, interval, day))
        if not self.cancel.is_set():
            with ThreadPoolExecutor(max_workers=4) as pool:
                sources.extend(pool.map(self.archive, sorted(archive_jobs)))
        # Restrict imports to the requested closed window, even though a daily
        # file contains an entire day. Unclosed/current bars cannot slip in.
        windows = {(j["symbol"], j["interval"]): (j["query_start"], j["query_end"]) for j in plan}
        for source in sources:
            if source["status"] == "ok":
                a, b = windows[(source["symbol"], source["interval"])]
                source["rows"] = [row for row in source["rows"] if a <= row[0] < b]
        return {"revision": REVISION, "requested_at_ms": asof,
                "sources": sources, "rest_cooldown_until_ms": self.rest_blocked_until}


def apply_history(store, result, received=None):
    received = now_ms() if received is None else received
    # Preflight the entire import before any DB mutation, including clock
    # rollback after a network request. Never commit a partial bad source.
    for source in result["sources"]:
        if source["status"] == "ok":
            interval = source["interval"]
            if interval not in INTERVALS:
                raise ValueError("unknown history interval")
            if integer(source["fetched_at_ms"]) > received:
                raise ValueError("import clock precedes source reception")
            source["rows"] = validate_rows(source["rows"], interval,
                (0, received//INTERVALS[interval]*INTERVALS[interval]))
    store.db.execute("SAVEPOINT history_batch")
    try:
        summary = _apply_history(store, result, received)
        store.db.execute("RELEASE history_batch")
        store.commit()
        return summary
    except BaseException:
        try:
            store.db.execute("ROLLBACK TO history_batch")
            store.db.execute("RELEASE history_batch")
        except sqlite3.Error:
            pass
        raise


def _apply_history(store, result, received):
    counts, statuses, receipts = Counter(), Counter(), []
    for source in result["sources"]:
        statuses[source["status"]] += 1
        if source["status"] != "ok":
            receipts.append({k: v for k, v in source.items() if k != "rows"})
            continue
        metadata = {k: v for k, v in source.items() if k != "rows"}
        metadata.update(imported_at_ms=received, history_revision=REVISION)
        canonical = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        source_id = hashlib.sha256(canonical.encode()).hexdigest()
        store.db.execute("INSERT OR IGNORE INTO history_sources VALUES(?,?,?)", (source_id, received, canonical))
        for row in source["rows"]:
            if row[0]+INTERVALS[source["interval"]] > received:
                raise ValueError("import contains not-yet-closed candle")
            status = store.put(source["symbol"], source["interval"], row, received, source_id=source_id)
            counts[status] += 1
        receipts.append({**metadata, "source_id": source_id, "import_rows": len(source["rows"])})
    summary = {"revision": REVISION, "imported_at_ms": received, "outcomes": dict(counts),
               "source_status_counts": dict(statuses), "sources": receipts,
               "rest_cooldown_until_ms": result["rest_cooldown_until_ms"]}
    store.audit(received, "history_import", {k: v for k, v in summary.items() if k != "sources"})
    return summary


def coverage(store, symbols, asof, targets=None):
    jobs = gap_plan(store, symbols, asof, targets)
    return [{k: v for k, v in job.items() if k not in ("missing_open_ts", "query_start", "query_end")}
            | {"missing_ranges": missing_ranges(job["missing_open_ts"], INTERVALS[job["interval"]]),
               "quality": store.quality(job["symbol"], job["interval"], asof)} for job in jobs]


def missing_ranges(times, step):
    result = []
    for t in times:
        if result and result[-1][1] == t:
            result[-1][1] = t+step
        else:
            result.append([t, t+step])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", type=symbols_from_text, required=True)
    parser.add_argument("--state-dir", required=True)
    rest = parser.add_mutually_exclusive_group()
    rest.add_argument("--archive-only", action="store_true")
    rest.add_argument("--rest-host", choices=REST_URLS, default=REST_HOST)
    args = parser.parse_args()
    from scan import acquire_run_lock
    from stream_collect import atomic_json
    from experiment import code_revision
    path = Path(args.state_dir); path.mkdir(parents=True, exist_ok=True)
    lock = acquire_run_lock(str(path)); store = CandleStore(path/"stream_candles.sqlite3")
    identity = code_revision()
    try:
        plan = gap_plan(store, args.symbols, now_ms())
        result = HistoryLoader(path/"history-cache", not args.archive_only, rest_host=args.rest_host).fetch(plan)
        summary = apply_history(store, result)
        summary.update(engine_fingerprint=identity, coverage=coverage(store, args.symbols, now_ms()))
        atomic_json(path/"latest_history.json", summary)
        print(json.dumps({k: v for k, v in summary.items() if k != "sources"}, ensure_ascii=False, indent=2))
        return 0 if all(x["missing_count"] == 0 for x in summary["coverage"]) else 2
    finally:
        store.close(); lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
