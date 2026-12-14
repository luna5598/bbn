"""Public USD-M observations for the Alpha paper runner. No signed API client."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from math import isfinite
import ssl
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    import aiohttp
except ImportError:
    aiohttp = None

from fetch_market import (API, ALPHA_URL, FIVE, H, Q, KlineBudget, alpha_online,
                          parse_bars, parse_tokens, resolve)
from first_move import MINUTE, LIQUID, P, historical_identity
from replay_entries import candidate_frames, rank_frames
from snapshot_study import aggregate, listing

OI_URL = "https://fapi.binance.com/futures/data/openInterestHist"
DEPTH = 384  # 32 hours, including radar episode warm-up


def now_ms():
    return time.time_ns()//1_000_000


def panel(history, at):
    """Rank the same closed 15m and 1h frames as the offline replay."""
    if at % Q:
        raise ValueError("Panel must end on a quarter hour")
    market, atr, rising = {}, {}, {}
    for symbol, (listed, bars) in history.items():
        if bars[-1][0]+FIVE != at:
            raise ValueError("Stale market panel")
        q = aggregate(bars, Q)
        if len(q) < 17 or listed > at or not historical_identity(symbol, at)["allowed"]:
            continue
        market[symbol] = listed, q, aggregate(bars, H), bars
        if q[-1][7] and q[-17][7]:
            rising[symbol] = q[-1][4] > q[-17][4]
        if len(q) >= 96 and sum(b[7] for b in q[-96:]) >= LIQUID:
            value = P.quarter_atr(q, [b[0] for b in q], at)
            if value and value > 0:
                atr[symbol] = value
    if not market:
        raise ValueError("No usable Alpha history")
    frames = candidate_frames(market, at, at, include_structure=False)
    sources = []
    for src in rank_frames(*frames, at):
        if src["side"] == "空" and src["change_24h_pct"] > -10:
            continue
        sources.append(dict(src, kind="radar" if src["side"] == "多" else "downside"))
    return dict(at=at, count=len(history), rising=rising, atr=atr, sources=sources)


class PublicFeed:
    def __init__(self, workers=20):
        self.tls = ssl.create_default_context()
        self.workers = workers
        self.budget = KlineBudget()
        self.abort = threading.Event()
        self.retry_after = 0
        self.cache = {}

    def limited(self, status, headers):
        if status in (418, 429):
            self.abort.set()
            wait = headers.get("Retry-After", "")
            delay = int(wait) if wait.isdigit() else (900 if status == 418 else 60)
            self.retry_after = max(self.retry_after, now_ms()+max(60, delay)*1000)

    def get(self, url, **params):
        if self.abort.is_set():
            raise OSError("Market data requests paused")
        try:
            target = url+("?"+urlencode(params) if params else "")
            req = Request(target, headers={"User-Agent": "bbn-paper/1.0"})
            with urlopen(req, timeout=12, context=self.tls) as response:
                return json.load(response)
        except HTTPError as exc:
            self.limited(exc.code, exc.headers)
            raise

    def bars(self, symbol, step, end, count, onboard=0):
        key = symbol, step, end, count, onboard
        if key not in self.cache:
            if not 0 < count <= 499 or not self.budget.acquire(count, self.abort):
                raise ValueError("Invalid or paused kline request")
            raw = self.get(API+"klines", symbol=symbol, interval={MINUTE: "1m", FIVE: "5m"}[step],
                           endTime=end-1, limit=count)
            self.cache[key] = parse_bars(raw, step, end, minimum=count, onboard=onboard)
        return self.cache[key]

    @staticmethod
    def tasks(exchange, alpha, at):
        matches, _ = resolve(parse_tokens(alpha), exchange, at, reviewed_pairs=True)
        tasks = []
        for sym, inst in sorted(matches.items()):
            if alpha_online(inst):
                onboard, listed = listing(inst, at)
                count = min(DEPTH, (at-onboard//FIVE*FIVE)//FIVE)
                if count >= 17*3:
                    tasks.append((sym, onboard, listed, count))

        return tasks

    def market(self, at):
        if aiohttp is not None:
            try:
                return asyncio.run(self.fast_market(at))
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise OSError(str(exc)) from exc
        tasks = self.tasks(self.get(API+"exchangeInfo"), self.get(ALPHA_URL), at)

        def load(task):
            sym, onboard, listed, count = task
            return sym, (listed, self.bars(sym, FIVE, at, count, onboard))

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            history = dict(pool.map(load, tasks))
        return panel(history, at)

    async def fast_market(self, at):
        # A shared connection pool only for the 15-minute public scan.
        gate = asyncio.Semaphore(self.workers)
        timeout = aiohttp.ClientTimeout(total=30, sock_read=12)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
            async def get(url):
                async with gate:
                    if self.abort.is_set():
                        raise OSError("Market data requests paused")
                    async with session.get(url) as response:
                        self.limited(response.status, response.headers)
                        response.raise_for_status()
                        return json.loads(await response.read())

            exchange, alpha = await asyncio.gather(get(API+"exchangeInfo"), get(ALPHA_URL))
            tasks = self.tasks(exchange, alpha, at)
            if len(tasks)*2 > self.budget.limit-self.budget.used:
                raise ValueError("Alpha scan exceeds weight budget")

            async def load(task):
                sym, onboard, listed, count = task
                if not self.budget.acquire(count, self.abort):
                    raise OSError("Paused")
                query = urlencode(dict(symbol=sym, interval="5m", endTime=at-1, limit=count))
                raw = await get(API+"klines?"+query)
                return sym, (listed, parse_bars(raw, FIVE, at, onboard=onboard, minimum=count))

            data = await asyncio.gather(*(load(t) for t in tasks))
            return panel(dict(data), at)

    def interest(self, symbol, end):
        data = self.get(OI_URL, symbol=symbol, period="5m", endTime=end, limit=14)
        values = {}
        for row in data:
            t = int(row["timestamp"])
            if row["symbol"] != symbol or t % FIVE or t in values:
                raise ValueError("Invalid OI sample")
            amount = float(row["sumOpenInterest"])
            if t <= end and isfinite(amount) and amount > 0:
                values[t] = amount
        return values

    def opening(self, symbol, at):
        # Only the first traded price is consumed. High, low and close are not final.
        if not self.budget.acquire(1, self.abort):
            raise OSError("Paused")
        data = self.get(API+"klines", symbol=symbol, interval="1m", startTime=at, limit=1)
        if not data:
            return None
        row = data[0]
        price, volume = float(row[1]), float(row[7])
        if int(row[0]) != at or int(row[6])+1 != at+MINUTE or not isfinite(price) or price <= 0:
            raise ValueError("Mismatched entry minute")
        if not isfinite(volume) or volume <= 0:
            return None
        return price

    def book(self, symbol):
        row = self.get(API+"ticker/bookTicker", symbol=symbol)
        bid, ask = float(row["bidPrice"]), float(row["askPrice"])
        stamp, seen = int(row["time"]), now_ms()
        if (row["symbol"] != symbol or not 0 < bid <= ask or not isfinite(ask)
                or not -2000 <= seen-stamp <= 30_000):
            raise ValueError("Invalid or stale quote")
        return dict(bid=bid, ask=ask, time=stamp, seen=seen)
