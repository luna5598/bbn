"""Validated USD-M public stream state and causal, conflict-aware candle storage.

Standard library only. No credentials, account state, orders or invented OI.
Native closed candles are the indicator source; aggregate trades aren't assumed
to be a complete trade tape across reconnects.
"""
from __future__ import annotations

from collections import Counter
import json
import math
from pathlib import Path
import re
import sqlite3

REVISION = "public_stream_observation_v3_input_windows"
INTERVALS = {"1m": 60_000, "15m": 900_000, "1h": 3_600_000}
GROUPS = ("public", "market")
HOURLY_INPUT_BARS = 200
QUARTER_INPUT_BARS = 96
OBSERVATION_TAILS = {"1h": HOURLY_INPUT_BARS, "15m": QUARTER_INPUT_BARS + 1}


def symbols_from_text(value):
    symbols = tuple(dict.fromkeys(s.strip().upper() for s in value.split(",")))
    if not symbols or len(symbols) > 50 or any(
            not re.fullmatch(r"[A-Z0-9\u4e00-\u9fff]{1,30}USDT", s) for s in symbols):
        raise ValueError("provide 1-50 explicit comma-separated USDT symbols")
    return symbols


def numeric(value, positive=False):
    if isinstance(value, bool):
        raise ValueError("boolean number")
    result = float(value)
    if not math.isfinite(result) or (positive and result <= 0):
        raise ValueError("nonfinite/nonpositive number")
    return result


def integer(value):
    n = numeric(value)
    if n < 0 or n != int(n):
        raise ValueError("invalid integer")
    return int(n)


class CandleStore:
    """First-known closed candles; later conflicts remain causally visible.

Existing rows retain their original first observation and prices. A conflict
invalidates the row from conflict_at onwards, without rewriting its past
availability. Conflicting payloads and connection transitions are audited.
"""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS candles (
              symbol TEXT, interval TEXT, open_ts INTEGER, payload TEXT NOT NULL,
              first_received INTEGER NOT NULL, last_received INTEGER NOT NULL,
              conflict_at INTEGER, PRIMARY KEY(symbol,interval,open_ts));
            CREATE TABLE IF NOT EXISTS audit (
              id INTEGER PRIMARY KEY, received INTEGER, kind TEXT, payload TEXT);
            CREATE TABLE IF NOT EXISTS samples (
              symbol TEXT, kind TEXT, received INTEGER, payload TEXT,
              PRIMARY KEY(symbol,kind));
            CREATE TABLE IF NOT EXISTS history_sources (
              source_id TEXT PRIMARY KEY, received INTEGER, payload TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS candle_origins (
              symbol TEXT, interval TEXT, open_ts INTEGER, source_id TEXT,
              received INTEGER, first_outcome TEXT,
              PRIMARY KEY(symbol,interval,open_ts,source_id));
        """)
        self.db.commit()

    def audit(self, received, kind, payload):
        self.db.execute("INSERT INTO audit(received,kind,payload) VALUES(?,?,?)",
                        (received, kind, json.dumps(payload, ensure_ascii=False, allow_nan=False)))

    def put(self, symbol, interval, row, received, source_id="websocket"):
        text = json.dumps(row, separators=(",", ":"), allow_nan=False)
        old = self.db.execute("SELECT payload,conflict_at FROM candles WHERE symbol=? AND interval=? AND open_ts=?",
                              (symbol, interval, row[0])).fetchone()
        if old is None:
            self.db.execute("INSERT INTO candles VALUES(?,?,?,?,?,?,NULL)",
                            (symbol, interval, row[0], text, received, received))
            status = "inserted"
        elif json.loads(old[0]) != row:
            conflict = received if old[1] is None else min(received, old[1])
            self.db.execute("UPDATE candles SET conflict_at=?,last_received=? WHERE symbol=? AND interval=? AND open_ts=?",
                            (conflict, received, symbol, interval, row[0]))
            if old[1] is None:
                self.audit(received, "candle_conflict", {"symbol": symbol, "interval": interval,
                           "original": json.loads(old[0]), "conflicting": row})
            status = "conflict"
        else:
            self.db.execute("UPDATE candles SET last_received=? WHERE symbol=? AND interval=? AND open_ts=?",
                            (received, symbol, interval, row[0]))
            status = "conflict" if old[1] is not None else "duplicate"
        self.db.execute("INSERT OR IGNORE INTO candle_origins VALUES(?,?,?,?,?,?)",
                        (symbol, interval, row[0], source_id, received, status))
        return status

    def sample(self, symbol, kind, received, packet):
        # At most one persisted sample per stream/second, not an archival tape.
        old = self.db.execute("SELECT received FROM samples WHERE symbol=? AND kind=?", (symbol, kind)).fetchone()
        if old is None or received - old[0] >= 1000:
            self.db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?)",
                            (symbol, kind, received, json.dumps(packet, ensure_ascii=False, allow_nan=False)))

    def closed(self, symbol, interval, asof, limit=201):
        rows = self.db.execute("""SELECT payload FROM candles WHERE symbol=? AND interval=?
            AND open_ts+?<=? AND first_received<=? AND (conflict_at IS NULL OR conflict_at>?)
            ORDER BY open_ts DESC LIMIT ?""",
            (symbol, interval, INTERVALS[interval], asof, asof, asof, limit)).fetchall()
        return [json.loads(r[0]) for r in reversed(rows)]

    def closed_range(self, symbol, interval, start, end, asof):
        rows = self.db.execute("""SELECT payload FROM candles WHERE symbol=? AND interval=?
            AND open_ts>=? AND open_ts<? AND open_ts+?<=? AND first_received<=?
            AND (conflict_at IS NULL OR conflict_at>?) ORDER BY open_ts""",
            (symbol, interval, start, end, INTERVALS[interval], asof, asof, asof))
        return [json.loads(r[0]) for r in rows]

    def quality(self, symbol, interval, asof, limit=201):
        rows = self.closed(symbol, interval, asof, limit)
        step = INTERVALS[interval]
        expected = (asof // step - 1) * step
        indexed = {b[0] for b in rows}
        length = 0
        while expected-length*step in indexed:
            length += 1
        conflicts = self.db.execute("SELECT count(*) FROM candles WHERE symbol=? AND interval=? AND conflict_at<=?",
                                    (symbol, interval, asof)).fetchone()[0]
        known_origins = (self.known_origins(symbol, interval, rows[0][0], rows[-1][0]+step, asof)
                         if rows else set())
        return {"usable_bars_in_tail": len(rows), "consecutive_latest_bars": length,
                "expected_latest_open_ts": expected,
                "latest_usable_open_ts": rows[-1][0] if rows else None,
                "missing_latest": not rows or rows[-1][0] != expected,
                "gaps_inside_tail": sum(b[0]-a[0] != step for a, b in zip(rows, rows[1:])),
                "known_conflicts": conflicts,
                "origin_unknown_bars_in_tail": sum(b[0] not in known_origins for b in rows)}

    def known_origins(self, symbol, interval, start, end, asof):
        return {r[0] for r in self.db.execute(
            """SELECT DISTINCT o.open_ts FROM candle_origins o
               WHERE o.symbol=? AND o.interval=? AND o.received<=? AND o.open_ts>=? AND o.open_ts<?
               AND (o.source_id='websocket' OR EXISTS
                   (SELECT 1 FROM history_sources h WHERE h.source_id=o.source_id AND h.received<=?))""",
            (symbol, interval, asof, start, end, asof))}

    def commit(self):
        self.db.commit()

    def prune(self, now, days=14):
        cutoff = now - days*86_400_000
        self.db.execute("DELETE FROM candles WHERE open_ts<?", (cutoff,))
        self.db.execute("DELETE FROM audit WHERE received<?", (cutoff,))
        self.db.execute("DELETE FROM candle_origins WHERE open_ts<?", (cutoff,))
        self.db.execute("""DELETE FROM history_sources WHERE received<? AND source_id NOT IN
                           (SELECT DISTINCT source_id FROM candle_origins)""", (cutoff,))
        self.db.commit()

    def close(self):
        self.db.commit()
        self.db.close()


class StreamState:
    def __init__(self, symbols, store, max_lag_ms=5000, future_tolerance_ms=2000):
        self.symbols = tuple(symbols)
        self.store = store
        self.max_lag_ms, self.future_tolerance_ms = max_lag_ms, future_tolerance_ms
        self.connected = {g: False for g in GROUPS}
        self.latest, self.watermarks = {}, {}
        self.counts = Counter()

    def connection(self, group, connected, received, reason=""):
        self.connected[group] = connected
        kinds = ("bookTicker",) if group == "public" else ("aggTrade", "markPriceUpdate")
        for key in list(self.latest):
            if key[1] in kinds:
                del self.latest[key]
        self.counts[group + ("_connected" if connected else "_disconnected")] += 1
        self.store.audit(received, "connection", {"group": group, "connected": connected, "reason": reason})

    def ingest(self, packet, group, received, monotonic_ms):
        """Reject bad frames without changing valid tick state; storage errors propagate."""
        self.counts["received_frames"] += 1
        try:
            if group not in GROUPS or not self.connected[group] or not isinstance(packet, dict):
                raise ValueError("unexpected connection/envelope")
            data = packet.get("data", packet)
            if not isinstance(data, dict) or "code" in data:
                raise ValueError("error payload")
            symbol, event = data["s"], data["e"]
            if symbol not in self.symbols:
                raise ValueError("unsubscribed symbol")
            # Current book/mark/trade payloads carry st after UM/CM migration.
            # Kline payloads may omit st; those are bound to explicit UM streams.
            if event != "kline" and (type(data.get("st")) is not int or data["st"] != 1):
                raise ValueError("missing/non-UM symbol type")
            if event == "kline" and "st" in data and (type(data["st"]) is not int or data["st"] != 1):
                raise ValueError("non-UM kline")
            event_ms = integer(data["E"])
            if event_ms > received+self.future_tolerance_ms or received-event_ms > self.max_lag_ms:
                self.counts["rejected_event_time"] += 1
                return "rejected"
            if event == "bookTicker" and group == "public":
                bid, ask = numeric(data["b"], True), numeric(data["a"], True)
                bid_qty, ask_qty = numeric(data["B"]), numeric(data["A"])
                if bid > ask or min(bid_qty, ask_qty) < 0:
                    raise ValueError("crossed/negative book")
                values = {"bid": bid, "ask": ask, "bid_quantity": bid_qty, "ask_quantity": ask_qty}
                sequence, suffix = integer(data["u"]), "bookTicker"
            elif event == "aggTrade" and group == "market":
                if not isinstance(data["m"], bool):
                    raise ValueError("invalid taker side")
                price, quantity = numeric(data["p"], True), numeric(data["q"], True)
                trade_ms = integer(data["T"])
                if trade_ms > event_ms or received-trade_ms > self.max_lag_ms:
                    raise ValueError("invalid/stale trade time")
                values = {"price": price, "quantity": quantity, "buyer_is_maker": data["m"], "trade_ts": trade_ms}
                sequence, suffix = integer(data["a"]), "aggTrade"
            elif event == "markPriceUpdate" and group == "market":
                values = {"mark": numeric(data["p"], True), "index": numeric(data["i"], True),
                          "funding_raw_rate": numeric(data["r"]), "next_funding_ts": integer(data["T"])}
                sequence, suffix = event_ms, "markPrice@1s"
            elif event == "kline" and group == "market":
                k = data["k"]
                interval = k["i"]
                if interval not in INTERVALS or k["s"] != symbol or not isinstance(k["x"], bool):
                    raise ValueError("invalid kline interval/symbol/closed flag")
                start, end = integer(k["t"]), integer(k["T"])
                if start % INTERVALS[interval] or end != start+INTERVALS[interval]-1 or event_ms < start:
                    raise ValueError("invalid kline grid")
                o, h, low, close = [numeric(k[name], True) for name in ("o", "h", "l", "c")]
                volume, quote, taker = [numeric(k[name]) for name in ("v", "q", "Q")]
                taker_base = numeric(k["V"])
                if (not low <= min(o, close) <= max(o, close) <= h or min(volume, quote, taker, taker_base) < 0
                        or taker > quote or taker_base > volume):
                    raise ValueError("invalid OHLC/flow")
                suffix = "kline_"+interval
                if k["x"] and event_ms < end:
                    raise ValueError("closed candle before its close")
                row = [start, o, h, low, close, volume, end, quote, integer(k["n"]), taker_base, taker]
            else:
                raise ValueError("unexpected event/group")
            if "stream" in packet and packet["stream"] != symbol.lower()+"@"+suffix:
                raise ValueError("stream/payload mismatch")
        except (KeyError, ValueError, TypeError, OverflowError, IndexError):
            self.counts["rejected_schema"] += 1
            return "rejected"
        if event == "kline":
            self.store.sample(symbol, suffix, received, packet)
            if not k["x"]:
                self.counts["open_kline_updates"] += 1
                return "open"
            status = self.store.put(symbol, interval, row, received)
            self.counts["closed_"+status] += 1
            return status
        key = (symbol, event)
        prior = self.watermarks.get(key)
        if prior is not None and (event_ms < prior[0] or sequence <= prior[1]):
            self.counts["duplicate_or_out_of_order_ticks"] += 1
            return "duplicate"
        self.watermarks[key] = (event_ms, sequence)
        self.latest[key] = {**values, "event_ts": event_ms, "received_ts": received, "received_monotonic_ms": monotonic_ms}
        self.store.sample(symbol, event, received, packet)
        self.counts["accepted_"+event] += 1
        return "accepted"

    def tick(self, symbol, kind, now, monotonic_ms):
        value = self.latest.get((symbol, kind))
        limit = 30000 if kind == "aggTrade" else 5000
        if value is None:
            return {"fresh": False, "reason": "missing"}
        event_age, receipt_age = now-value["event_ts"], now-value["received_ts"]
        elapsed = monotonic_ms-value["received_monotonic_ms"]
        fresh = 0 <= event_age <= limit and 0 <= receipt_age <= limit and 0 <= elapsed <= limit
        return {**{k: v for k, v in value.items() if k != "received_monotonic_ms"},
                "event_age_ms": event_age, "receipt_age_ms": receipt_age,
                "fresh": fresh, "reason": "fresh" if fresh else "stale_or_clock_shift"}

    def report(self, now, monotonic_ms):
        from market_activity import closed_activity
        from strategies import chanlun_standard as strategy
        observations = []
        for symbol in self.symbols:
            ticks = {name: self.tick(symbol, name, now, monotonic_ms) for name in ("bookTicker", "aggTrade", "markPriceUpdate")}
            feed_ready = all(self.connected.values()) and all(t["fresh"] for t in ticks.values())
            quarters = self.store.closed(symbol, "15m", now, OBSERVATION_TAILS["15m"])
            hours = self.store.closed(symbol, "1h", now, OBSERVATION_TAILS["1h"])
            # Check provenance over the data actually used by this report.
            quality = {period: self.store.quality(symbol, period, now, OBSERVATION_TAILS.get(period, 201))
                       for period in INTERVALS}
            features = {**closed_activity(quarters, INTERVALS["15m"], now, "15m"),
                        **closed_activity(hours, INTERVALS["1h"], now, "1h")}
            features.update(klines_1h=hours, klines_15m=quarters[-QUARTER_INPUT_BARS:],
                            klines_1h_asof_ts=now, klines_15m_asof_ts=now)
            enough_day = quality["15m"]["consecutive_latest_bars"] >= OBSERVATION_TAILS["15m"]
            last = ticks["aggTrade"].get("price") if ticks["aggTrade"]["fresh"] else None
            row = {"last": last,
                   "quote_vol_24h": sum(b[7] for b in quarters[1:]) if enough_day else None,
                   "change_24h": (quarters[-1][4]/quarters[0][4]-1)*100 if enough_day else None,
                   "oi_base": None, "oi_usd": None, "funding_8h_pct": None}
            source_ready = not quality["1h"]["origin_unknown_bars_in_tail"] and not quality["15m"]["origin_unknown_bars_in_tail"]
            readiness = feed_ready and source_ready and quality["1h"]["consecutive_latest_bars"] >= 60 and quality["15m"]["consecutive_latest_bars"] >= 60
            verdict = strategy.classify(strategy.build_metrics(symbol, row, features), observe=False) if readiness else None
            preview = ({"phase": verdict.phase, "side": verdict.side, "confidence": verdict.confidence,
                        "reasons": verdict.reasons, "warnings": verdict.warnings,
                        "strategy_would_flag": strategy.is_actionable(verdict)} if verdict else None)
            radar = strategy.build_radar({symbol: row}, {symbol: features}, 20_000_000, 1) if feed_ready and source_ready else []
            observations.append({"symbol": symbol, "feed_ready": feed_ready, "strategy_input_ready": readiness,
                "ticks": ticks, "candles": quality,
                "activity": {k: v for k, v in features.items() if not k.startswith("klines_")},
                "radar": radar, "strategy_preview": preview, "actionable": False,
                "oi": None, "alpha_membership_verified": False, "contract_metadata_verified": False})
        return {"revision": REVISION, "mode": "observation_only", "asof_ts": now,
                "connections": dict(self.connected), "counters": dict(self.counts), "observations": observations,
                "limitations": ["explicit_watchlist_not_full_alpha_universe", "live_oi_unavailable",
                    "funding_interval_unverified_no_8h_normalization", "no_trade_tape_completeness_claim",
                    "unrepaired_closed_candles_remain_gaps", "no_orders"]}
