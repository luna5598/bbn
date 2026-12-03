"""Capture active USDT crypto perpetuals or an Alpha subset at a shared cutoff."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import hashlib
import json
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


def ticker_fresh(row, server):
    return row is not None and abs(int(row["closeTime"]) - server) <= 120_000


def fetch(folder, *, scope="all", workers=5):
    if scope not in SCOPES:
        raise ValueError(f"Unknown scope: {scope}")
    folder.mkdir(parents=True, exist_ok=True)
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
        universe, meta = resolve(parse_tokens(unpack(folder/"alpha.json.gz")), exchange, server)
        if scope == "online":
            universe = {s: v for s, v in universe.items() if alpha_online(v)}
    prices = {r["symbol"]: r for r in unpack(folder/"official_tickers.json.gz")}
    unavailable = sorted(s for s in universe if not ticker_fresh(prices.get(s), server))
    if not universe or (scope != "crypto" and unavailable):
        raise ValueError("Market tickers missing or out of sync with capture clock")
    cutoff = scan_cutoff(server)
    abort = threading.Event()
    def one(symbol, interval):
        if abort.is_set():
            return symbol, interval, "rate limit"
        step, count = (Q, 499) if interval == "15m" else (H, 199)
        end = cutoff//step*step
        if scope == "crypto" and universe[symbol]["perp_onboard_ts"] >= end:
            return symbol, interval, None  # No closed bar yet for this new listing.
        file = folder/f"{symbol}-{interval}.json.gz"
        try:
            if not file.exists():
                query = urlencode(dict(symbol=symbol, interval=interval, endTime=end-1, limit=count))
                url = API+"klines?"+query
                for attempt in range(2):
                    try:
                        raw = request(url)
                        break
                    except HTTPError as e:
                        if e.code in (418,429):
                            abort.set()
                            raise
                        if e.code < 500 or attempt: raise
                        time.sleep(1)
                    except OSError:
                        if attempt: raise
                        time.sleep(1)
                if not isinstance(json.loads(raw), list): raise ValueError("Invalid kline response")
                store(file,raw)
            rows = unpack(file)
            if not rows or int(rows[-1][0])+step != end: raise ValueError("Missing last closed bar")
            return symbol, interval, None
        except (OSError, ValueError) as e:
            return symbol, interval, str(e)
    errors = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one,s,i) for s in sorted(universe) for i in ("15m","1h")]
        for n, f in enumerate(as_completed(futures), 1):
            s, i, error = f.result()
            if error: errors.append([s,i,error])
            if n % 100 == 0: print(n, "responses,", len(errors), "unavailable", flush=True)
    info = {"capture_scope": scope, "unavailable_tickers": unavailable, "server_ms": server, "cutoff_ms": cutoff, "matches": universe,
            "excluded": meta["excluded"], "membership_sha256": meta["membership_sha256"],
            "errors": sorted(errors), "sha256": {p.name:hashlib.sha256(p.read_bytes()).hexdigest()
                                               for p in sorted(folder.glob("*.json.gz"))
                                               if p.stem.split(".")[0] not in ("contracts","tickers")}}
    (folder/"capture.json").write_text(json.dumps(info,ensure_ascii=False,allow_nan=False))
    print("roster",len(universe),"errors",len(errors),"cutoff",cutoff, flush=True)
    return info


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path,help="Separate directory per snapshot; rerunning resumes that snapshot.")
    parser.add_argument("--scope", choices=SCOPES, default="all")
    parser.add_argument("--workers", type=int, default=5)
    args=parser.parse_args()
    fetch(args.directory, scope=args.scope, workers=args.workers)
