"""Capture active USDT crypto perpetuals or an Alpha subset at a shared cutoff."""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import gzip
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bn_phase_engine"))
from alpha_universe import ALPHA_URL, eligible_coin_perps, parse_tokens, resolve

API = "https://fapi.binance.com/fapi/v1/"
FIVE, Q, H = 300000, 900000, 3600000
REPLAY_HOURS = 72
HOUR_HISTORY = 199
SCOPES = ("online", "all", "crypto")


class KlineBudget:
    """Share one rolling request-weight budget across workers and both scopes."""

    def __init__(self, limit=1500):
        self.limit = limit
        self.recent = deque()
        self.lock = threading.Lock()
        self.used = 0

    def acquire(self, count, abort):
        # Binance USD-M /fapi/v1/klines weights depend on the requested limit.
        weight = 1 if count < 100 else 2 if count < 500 else 5 if count <= 1000 else 10
        if weight > self.limit:
            raise ValueError("Kline weight exceeds the minute budget")
        while not abort.is_set():
            with self.lock:
                now = time.monotonic()
                while self.recent and self.recent[0][0] <= now - 60:
                    self.used -= self.recent.popleft()[1]
                if self.used + weight <= self.limit:
                    self.recent.append((now, weight))
                    self.used += weight
                    return True
                delay = self.recent[0][0] + 60 - now
            abort.wait(max(0.01, delay))
        return False


def scan_cutoff(timestamp):
    return (timestamp-Q)//(2*Q)*(2*Q)+Q


def alpha_online(instrument):
    return any(t.get("offline") is False and t.get("fullyDelisted") is False
               for t in instrument["tokens"])


def unpack(path):
    return json.loads(gzip.decompress(path.read_bytes()))


def store(path, raw):
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(gzip.compress(raw, mtime=0))
    os.replace(temporary, path)


def request(url):
    with urlopen(Request(url, headers={"User-Agent": "bn-phase-engine/1.0"}), timeout=15) as stream:
        return stream.read()


def ticker_fresh(row, server):
    try:
        volume = float(row["quoteVolume"])
        return (abs(int(row["closeTime"]) - server) <= 120_000 and isfinite(volume)
                and volume >= 0 and isfinite(float(row["priceChangePercent"])))
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def parse_bars(rows, step, end, *, onboard=0, minimum=1):
    if not isinstance(rows, list):
        raise ValueError("Invalid kline response")
    earliest = onboard // step * step
    data = []
    try:
        for r in rows:
            t = int(r[0])
            if t < earliest:
                continue
            closing = int(r[6])
            o, high, low, c, quote, buy = map(float, (r[1], r[2], r[3], r[4], r[7], r[10]))
            if (not all(map(isfinite, (o, high, low, c, quote, buy)))
                    or not 0 < low <= min(o, c) <= max(o, c) <= high or not 0 <= buy <= quote
                    or t % step or closing != t+step-1 or closing >= end):
                raise ValueError("Invalid kline prices, volume or close time")
            if data and t != data[-1][0]+step:
                raise ValueError("Non-contiguous kline history")
            data.append([t, o, high, low, c, 0, closing, quote, 0, 0, buy])
    except (IndexError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("Malformed kline row") from exc
    if not data or data[-1][0]+step != end:
        raise ValueError("Missing last closed bar")
    if len(data) < minimum:
        raise ValueError(f"Short kline history: {len(data)} of {minimum} expected")
    return data


def fetch(folder, *, scope=None, workers=5, entry_timing=False, budget=None, seed_online=None):
    if scope is None:
        scope = "online" if entry_timing else "all"
    if scope not in SCOPES or workers < 1:
        raise ValueError("Invalid capture scope or worker count")
    if seed_online is not None and (scope != "crypto" or not entry_timing):
        raise ValueError("Can only share Alpha inputs with a crypto timing capture")
    folder.mkdir(parents=True, exist_ok=True)
    with (folder/"capture.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if seed_online is not None:
            share_online(seed_online, folder)
        if entry_timing and budget is None:
            budget = KlineBudget()
        return _fetch(folder, scope, workers, entry_timing, budget)


def share_online(source, target):
    """Seed a sibling capture without changing any already frozen files."""
    original = json.loads((source / "capture.json").read_text())
    if original.get("capture_scope") != "online" or "timing_asof_ms" not in original or original["errors"]:
        raise ValueError("Need a complete online timing capture")
    shared = {k: v for k, v in original["sha256"].items() if k != "alpha.json.gz"}
    required = {"official_contracts.json.gz", "server.json.gz", "official_tickers.json.gz"}
    if not required <= shared.keys():
        raise ValueError("Missing shared market inputs")
    frozen = (target / "capture.json").exists()
    for name, digest in shared.items():
        if Path(name).name != name or not name.endswith(".json.gz"):
            raise ValueError("Invalid capture filename")
        src, dst = source / name, target / name
        if hashlib.sha256(src.read_bytes()).hexdigest() != digest:
            raise ValueError("Changed Alpha input: " + name)
        if dst.exists():
            if hashlib.sha256(dst.read_bytes()).hexdigest() != digest:
                raise ValueError("Different shared input: " + name)
        elif frozen:
            raise ValueError("Missing shared input: " + name)
    for name in shared:
        if not (target / name).exists():
            os.link(source / name, target / name)


def _fetch(folder, scope, workers, entry_timing, budget):
    manifest = folder/"capture.json"
    previous = json.loads(manifest.read_text()) if manifest.exists() else None
    if previous and previous.get("capture_scope", scope) != scope:
        raise ValueError("Capture directory belongs to another scope")
    if previous and ("timing_asof_ms" in previous) != entry_timing:
        raise ValueError("Capture timing mode changed; use a new directory")
    # Resume a frozen capture with the identity rules and hourly depth it used.
    reviewed = previous.get("reviewed_alpha_pairs", False) if previous else scope != "crypto"
    hour_limit = previous.get("hour_limit", HOUR_HISTORY) if previous else HOUR_HISTORY + REPLAY_HOURS
    if previous and not previous["errors"]:
        for name, digest in previous["sha256"].items():
            cached = folder/name
            if not cached.is_file() or hashlib.sha256(cached.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Frozen capture file missing or changed: {name}")
        if "capture_scope" in previous:
            return previous
    sources = [("server", API+"time"), ("official_contracts", API+"exchangeInfo"),
               ("official_tickers", API+"ticker/24hr")]
    if scope != "crypto":
        sources.append(("alpha", ALPHA_URL))
    for name, url in sources:
        p = folder/(name+".json.gz")
        if not p.exists():
            store(p, request(url))
    server = int(unpack(folder/"server.json.gz")["serverTime"])
    exchange = unpack(folder/"official_contracts.json.gz")
    if scope == "crypto":
        universe = {s["symbol"]: {"perp_onboard_ts": int(s["onboardDate"])}
                    for s in eligible_coin_perps(exchange, server)}
        canonical = json.dumps(universe, sort_keys=True, separators=(",", ":")).encode()
        meta = {"excluded": [], "membership_sha256": hashlib.sha256(canonical).hexdigest()}
    else:
        universe, meta = resolve(parse_tokens(unpack(folder/"alpha.json.gz")), exchange, server, reviewed_pairs=reviewed)
        if scope == "online":
            universe = {s: v for s, v in universe.items() if alpha_online(v)}
    prices = {r["symbol"]: r for r in unpack(folder/"official_tickers.json.gz")}
    unavailable = sorted(s for s in universe if not ticker_fresh(prices.get(s), server))
    if not universe:
        raise ValueError("Empty market roster")
    if previous and set(previous["matches"]) != set(universe):
        raise ValueError("Capture roster changed; use a new directory")
    if previous and not previous["errors"]:
        return previous
    cutoff = server // Q * Q if entry_timing else scan_cutoff(server)
    intervals = {"15m": (Q, 499, cutoff), "1h": (H, hour_limit, cutoff // H * H)}
    if entry_timing:
        # Include partial quarters only on the 5m clock. A single request
        # covers the 72h replay plus the last two possible confirmation bars.
        intervals["5m"] = (FIVE, REPLAY_HOURS * 12 + 2, server // FIVE * FIVE)
    abort = threading.Event()
    def one(symbol, interval):
        if abort.is_set():
            return symbol, interval, "rate limit"
        step, count, end = intervals[interval]
        onboard = int(universe[symbol]["perp_onboard_ts"])
        if onboard >= end:
            return symbol, interval, None
        minimum = min(count, (end - onboard//step*step)//step)
        file = folder/f"{symbol}-{interval}.json.gz"
        if file.exists():
            try:
                parse_bars(unpack(file), step, end, onboard=onboard, minimum=minimum)
                return symbol, interval, None
            except (OSError, EOFError, ValueError):
                pass  # A retry may replace a damaged file only with validated closed bars.
        query = urlencode(dict(symbol=symbol, interval=interval, endTime=end-1, limit=count))
        for attempt in range(2):
            if budget and not budget.acquire(count, abort):
                return symbol, interval, "rate limit"
            try:
                raw = request(API+"klines?"+query)
                parse_bars(json.loads(raw), step, end, onboard=onboard, minimum=minimum)
                store(file, raw)
                return symbol, interval, None
            except HTTPError as exc:
                if exc.code in (418, 429):
                    abort.set()
                if exc.code < 500 or attempt:
                    return symbol, interval, str(exc)
            except (OSError, EOFError, ValueError) as exc:
                if attempt:
                    return symbol, interval, str(exc)
            if abort.wait(1):
                return symbol, interval, "rate limit"
    errors = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one,s,i) for s in sorted(universe) for i in intervals]
        for n, f in enumerate(as_completed(futures), 1):
            s, i, error = f.result()
            if error: errors.append([s,i,error])
            if n % 100 == 0: print(n, "responses,", len(errors), "unavailable", flush=True)
    info = {"capture_scope": scope, "hour_limit": hour_limit, "reviewed_alpha_pairs": reviewed, "unavailable_tickers": unavailable, "server_ms": server, "cutoff_ms": cutoff, "matches": universe,
            "excluded": meta["excluded"], "membership_sha256": meta["membership_sha256"],
            "errors": sorted(errors), "sha256": {p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                                               for p in sorted(folder.glob("*.json.gz"))
                                               if p.stem.split(".")[0] not in ("contracts","tickers")}}
    if entry_timing:
        info["timing_asof_ms"] = intervals["5m"][2]
    temporary = manifest.with_suffix(".tmp")
    temporary.write_text(json.dumps(info,ensure_ascii=False,allow_nan=False))
    os.replace(temporary, manifest)
    print("roster",len(universe),"errors",len(errors),"cutoff",cutoff, flush=True)
    return info


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path,help="Separate directory per snapshot; rerunning resumes that snapshot.")
    parser.add_argument("--scope", choices=SCOPES, help="Default: online for entry timing, all for legacy scans.")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--entry-timing", action="store_true",
                        help="Capture every closed quarter plus native closed 5m bars for replay_entries.py.")
    args=parser.parse_args()
    result = fetch(args.directory, scope=args.scope, workers=args.workers, entry_timing=args.entry_timing)
    raise SystemExit(1 if result["errors"] else 0)
