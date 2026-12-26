"""Capture active USDT crypto perpetuals or an Alpha subset at a shared cutoff."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import fcntl
import gzip
import hashlib
from http.client import IncompleteRead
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
Q, H = 900000, 3600000
REPLAY_HOURS = 72
HOUR_HISTORY = 199
SCOPES = ("online", "all", "crypto")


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


FETCH_ERRORS = (OSError, EOFError, ValueError, IncompleteRead)


def transient(exc):
    return not isinstance(exc, HTTPError) or 500 <= exc.code < 600


def reason(exc):
    return str(exc) or type(exc).__name__


def metadata(name, url):
    # Never freeze a truncated response in a resumable snapshot.
    for attempt in range(2):
        try:
            raw = request(url)
            value = json.loads(raw)
            if name == "server":
                if not isinstance(value, dict) or not str(value.get("serverTime")).isdecimal():
                    raise ValueError("Invalid server time")
            elif name == "official_contracts":
                rows = value.get("symbols") if isinstance(value, dict) else None
                if (not isinstance(rows, list) or not rows
                        or not all(isinstance(r, dict) and r.get("symbol") for r in rows)):
                    raise ValueError("Invalid contracts")
            elif name == "official_tickers":
                if not isinstance(value, list) or not all(isinstance(r, dict) and r.get("symbol") for r in value):
                    raise ValueError("Invalid tickers")
            elif name == "alpha":
                parse_tokens(value)
            return raw
        except FETCH_ERRORS as exc:
            if attempt or not transient(exc):
                raise ValueError(f"{name}: {reason(exc)}") from exc
            time.sleep(.5)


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


def fetch(folder, *, scope="all", workers=5):
    if scope not in SCOPES or workers < 1:
        raise ValueError("Invalid capture scope or worker count")
    folder.mkdir(parents=True, exist_ok=True)
    with (folder/"capture.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _fetch(folder, scope, workers)


def _fetch(folder, scope, workers):
    manifest = folder/"capture.json"
    previous = json.loads(manifest.read_text()) if manifest.exists() else None
    if previous and previous.get("capture_scope", scope) != scope:
        raise ValueError("Capture directory belongs to another scope")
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
            store(p, metadata(name, url))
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
    cutoff = scan_cutoff(server)
    abort = threading.Event()

    def one(symbol, interval, attempts):
        if abort.is_set():
            return "rate limit", False
        step, count = (Q, 499) if interval == "15m" else (H, hour_limit)
        end = cutoff//step*step
        onboard = int(universe[symbol]["perp_onboard_ts"])
        if onboard >= end:
            return None, False
        minimum = min(count, (end - onboard//step*step)//step)
        file = folder/f"{symbol}-{interval}.json.gz"
        if file.exists():
            try:
                parse_bars(unpack(file), step, end, onboard=onboard, minimum=minimum)
                return None, False
            except (OSError, EOFError, ValueError):
                pass  # A retry may replace a damaged file only with validated closed bars.
        query = urlencode(dict(symbol=symbol, interval=interval, endTime=end-1, limit=count))
        for attempt in range(attempts):
            if abort.is_set():
                return "rate limit", False
            try:
                raw = request(API+"klines?"+query)
                parse_bars(json.loads(raw), step, end, onboard=onboard, minimum=minimum)
            except FETCH_ERRORS as exc:
                if isinstance(exc, HTTPError) and exc.code in (418, 429):
                    abort.set()
                if not transient(exc) or attempt+1 == attempts:
                    return reason(exc), transient(exc)
                if abort.wait(1):
                    return "rate limit", False
            else:
                store(file, raw)
                return None, False

    # Retry only failed series after the initial sweep. Keep the frozen cutoff,
    # roster and all validated files. A rate limit cancels the entire repair pass.
    failed, repaired = {}, []
    jobs = [(s, i) for s in sorted(universe) for i in ("15m", "1h")]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for attempts in (2, 1):
            if not jobs or abort.is_set():
                break
            futures = {pool.submit(one, s, i, attempts): (s, i) for s, i in jobs}
            jobs = []
            for n, future in enumerate(as_completed(futures), 1):
                key = futures[future]
                error, retry = future.result()
                if error is not None:
                    failed[key] = error
                    if retry:
                        jobs.append(key)
                elif key in failed:
                    repaired.append(list(key))
                    del failed[key]
                if n % 100 == 0:
                    print(n, "responses,", len(failed), "unavailable", flush=True)
    errors = [[s, i, error] for (s, i), error in failed.items()]
    info = {"capture_scope": scope, "hour_limit": hour_limit, "reviewed_alpha_pairs": reviewed, "unavailable_tickers": unavailable, "server_ms": server, "cutoff_ms": cutoff, "matches": universe,
            "excluded": meta["excluded"], "membership_sha256": meta["membership_sha256"],
            "errors": sorted(errors), "repaired": sorted(repaired), "sha256": {p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                                               for p in sorted(folder.glob("*.json.gz"))
                                               if p.stem.split(".")[0] not in ("contracts","tickers")}}
    temporary = manifest.with_suffix(".tmp")
    temporary.write_text(json.dumps(info,ensure_ascii=False,allow_nan=False))
    os.replace(temporary, manifest)
    print("roster",len(universe),"errors",len(errors),"cutoff",cutoff, flush=True)
    return info


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path,help="Separate directory per snapshot; rerunning resumes that snapshot.")
    parser.add_argument("--scope", choices=SCOPES, default="all")
    parser.add_argument("--workers", type=int, default=5)
    args=parser.parse_args()
    result = fetch(args.directory, scope=args.scope, workers=args.workers)
    raise SystemExit(1 if result["errors"] else 0)
