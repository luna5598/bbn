"""Public USD-M observations for the Alpha paper runner. No signed API client."""
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from http.client import IncompleteRead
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
from lite_radar import baseline
from replay_entries import candidate_frames, rank_frames
from snapshot_study import aggregate, listing

DATA_ERRORS = (ValueError, OSError, KeyError, TypeError, IndexError, OverflowError, IncompleteRead)
OI_URL = "https://fapi.binance.com/futures/data/openInterestHist"
OPEN_BACKOFF = (0, 1, 2, 4)  # seconds before each attempt, including the first
OPEN_WINDOW_MS = 10_000
DEPTH = 384  # 32 hours, including radar episode warm-up


def now_ms():
    return time.time_ns()//1_000_000


def bounded_call(seconds, fn, *args):
    """Bound caller wait even when DNS or a slow response exceeds a socket timeout."""
    if seconds <= 0:
        raise TimeoutError("Observation deadline")
    result = Future()

    def run():
        try:
            result.set_result(fn(*args))
        except Exception as exc:
            result.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    try:
        return result.result(timeout=seconds)
    except FutureTimeout as exc:
        raise TimeoutError("Observation deadline") from exc


def retryable(exc):
    if isinstance(exc, HTTPError):
        return 500 <= exc.code < 600
    return isinstance(exc, (OSError, IncompleteRead, json.JSONDecodeError))


def panel(history, at, *, lite=False):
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
    result = dict(at=at, count=len(history), rising=rising, atr=atr, sources=sources)
    if lite:
        result["lite_base"] = {s: baseline(market[s][1], market[s][3]) for s in atr}
    return result


class PublicFeed:
    def __init__(self, workers=20, *, lite=False):
        self.lite = lite
        self.tls = ssl.create_default_context()
        self.workers = workers
        self.budget = KlineBudget()
        self.abort = threading.Event()
        self.retry_after = 0
        self.cache = {}
        self.opening_checks = {}
        self.history = {}

    def limited(self, status, headers):
        if status in (418, 429):
            self.abort.set()
            wait = headers.get("Retry-After", "")
            delay = int(wait) if wait.isdigit() else (900 if status == 418 else 60)
            self.retry_after = max(self.retry_after, now_ms()+max(60, delay)*1000)

    def get(self, url, *, timeout=12, **params):
        if self.abort.is_set():
            raise OSError("Market data requests paused")
        try:
            target = url+("?"+urlencode(params) if params else "")
            req = Request(target, headers={"User-Agent": "bbn-paper/1.0"})
            with urlopen(req, timeout=timeout, context=self.tls) as response:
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
        return self.complete_panel(history, at)

    def complete_panel(self, history, at):
        result = panel(history, at, lite=self.lite)
        self.history = history  # Reuse validated candles within this tick, never in the ledger.
        return result

    def lite_bars(self, symbols, at, count, deadline):
        """Bound a batch of closed five-minute bars, including optional prior-day history."""
        left = (deadline-now_ms())/1000
        weight = len(symbols)*(1 if count < 100 else 2)
        if not 1 <= count <= 499 or left <= 0 or self.abort.is_set() or self.budget.used+weight > self.budget.limit:
            raise TimeoutError("No lite scan budget")
        if aiohttp is not None:
            async def batch():
                tasks = [(s, 0, 0, count) for s in symbols]
                return await asyncio.wait_for(self.fast_market(at, partial=tasks), left)
            try:
                data = asyncio.run(batch())
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise OSError(str(exc)) from exc
            return {symbol: bars for symbol, (_, bars) in data.items()}

        def load(symbol):
            remaining = (deadline-now_ms())/1000
            if remaining <= 0 or self.abort.is_set():
                raise TimeoutError("Late lite request")
            return symbol, bounded_call(remaining, self.bars, symbol, FIVE, at, count)

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            return dict(pool.map(load, symbols))

    async def fast_market(self, at, *, partial=None):
        # Both scans share connections within each batch.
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

            tasks = partial
            if tasks is None:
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
            return dict(data) if partial is not None else self.complete_panel(dict(data), at)

    def interest(self, symbol, end):
        data = self.get(OI_URL, timeout=4, symbol=symbol, period="5m", endTime=end, limit=14)
        values = {}
        for row in data:
            t = int(row["timestamp"])
            if row["symbol"] != symbol or t % FIVE or t in values:
                raise ValueError("Invalid OI sample")
            amount = float(row["sumOpenInterest"])
            if t <= end and isfinite(amount) and amount > 0:
                values[t] = amount
        return values

    def _sample_open(self, symbol, at, deadline, retry):
        # Ask for the latest pair on retry, with a fresh end time. Never accept
        # the previous candle, an aggregated trade, a quote or a later minute.
        count = 2 if retry else 1
        if not self.budget.acquire(count, self.abort):
            raise OSError("Paused")
        sent = now_ms()
        if not at <= sent < deadline:
            return None, "deadline"
        bounds = dict(endTime=sent) if retry else dict(startTime=at)
        data = self.get(API+"klines", timeout=min(12, (deadline-sent)/1000),
                        symbol=symbol, interval="1m", limit=count, **bounds)
        if not isinstance(data, list) or len(data) > count:
            raise ValueError("Invalid opening response")
        if not data:
            return None, "empty"
        row = data[-1]
        if not isinstance(row, list) or len(row) < 8:
            raise ValueError("Malformed opening candle")
        start = int(row[0])
        if start == at-MINUTE and int(row[6])+1 == at:
            return None, "previous_minute"
        if start != at or int(row[6])+1 != at+MINUTE:
            raise ValueError("Mismatched entry minute")
        volume = float(row[7])
        if not isfinite(volume) or volume < 0:
            raise ValueError("Invalid opening volume")
        if volume == 0:
            return None, "zero_volume"
        price = float(row[1])
        if not isfinite(price) or price <= 0:
            raise ValueError("Invalid opening price")
        return price, "ok"

    def opening(self, symbol, at):
        """Poll only the scheduled minute. Share its observation across same-symbol orders."""
        start = now_ms()
        if not at <= start < at+MINUTE:
            return None
        key = symbol, at
        if key in self.opening_checks:
            return self.opening_checks[key].get("price")
        deadline = min(at+MINUTE, start+OPEN_WINDOW_MS)
        expires = time.monotonic()+(deadline-start)/1000
        trace = self.opening_checks[key] = dict(start_ms=start-at, attempts=[])
        for index, delay in enumerate(OPEN_BACKOFF):
            if self.abort.is_set() or self.retry_after:
                raise OSError("Market data requests paused")
            if now_ms()+delay*1000 >= deadline or time.monotonic()+delay >= expires:
                break
            if delay:
                time.sleep(delay)
            if not at <= now_ms() < deadline:
                break
            try:
                remaining = min((deadline-now_ms())/1000, expires-time.monotonic())
                price, reason = bounded_call(remaining, self._sample_open, symbol, at, deadline, bool(delay))
            except (OSError, IncompleteRead, json.JSONDecodeError) as exc:
                reason = f"http_{exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                trace["attempts"].append(dict(ms=now_ms()-at, result=reason))
                if self.abort.is_set() or self.retry_after or not retryable(exc):
                    raise
                if index+1 == len(OPEN_BACKOFF) or now_ms()+OPEN_BACKOFF[index+1]*1000 >= deadline:
                    raise OSError("Entry market data unavailable: "+reason) from exc
                continue
            except (ValueError, TypeError, IndexError, KeyError, OverflowError):
                trace["attempts"].append(dict(ms=now_ms()-at, result="invalid"))
                raise
            received = now_ms()
            if received >= deadline or time.monotonic() >= expires:
                price, reason = None, "deadline"
            trace["attempts"].append(dict(ms=received-at, result=reason))
            if price is not None:
                trace["price"] = price
                return price
        return None

    def book(self, symbol):
        row = self.get(API+"ticker/bookTicker", symbol=symbol)
        bid, ask = float(row["bidPrice"]), float(row["askPrice"])
        stamp, seen = int(row["time"]), now_ms()
        if (row["symbol"] != symbol or not 0 < bid <= ask or not isfinite(ask)
                or not -2000 <= seen-stamp <= 30_000):
            raise ValueError("Invalid or stale quote")
        return dict(bid=bid, ask=ask, time=stamp, seen=seen)
