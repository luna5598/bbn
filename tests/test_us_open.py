"""US opening strategy, public feed boundaries and Hermes one-shot delivery."""
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date
from io import StringIO
import json
from pathlib import Path
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

import hermes_bn_us_open as cli
from bn_phase_engine.us_open import (BENCH, CHIPS, MINUTE, STOCKS, UNIVERSE, Bar,
                                     evaluate, history_days, opening, session)

DAY = date(2026, 12, 21)
START = opening(DAY)
BASE = [[5_000*(i+1) for i in range(15)] for _ in range(10)]
FLAT = Bar(100, 101, 99, 100, 10_000, 10, 6_000)


def sample(s="NVDAUSDT", side=1, move=2, peers=.5, wait=False, t=6):
    panel = {k: [FLAT]*t for k in UNIVERSE}
    for k in CHIPS-{s}:
        panel[k][-1] = replace(FLAT, close=100+peers*side)
    panel[s] = [replace(FLAT, buy=5000+side*(-1000 if wait else 1000))]*t
    close = 100+move*side
    buy = 5_000+side*(-1_000 if wait else 1_000)
    panel[s][-1] = replace(FLAT, close=close, high=max(close, 101), low=min(close, 99), buy=buy)
    return panel


class Strategy(unittest.TestCase):
    def test_calendar(self):
        self.assertEqual(cli.stamp(START), "12-21 22:30")
        self.assertEqual(cli.stamp(opening(date(2026, 7, 6))), "07-06 21:30")
        self.assertFalse(session(date(2026, 12, 25)))
        self.assertFalse(session(date(2026, 12, 26)))
        self.assertTrue(session(date(2026, 12, 24)))
        self.assertEqual(history_days(date(2027, 1, 4))[0], date(2026, 12, 31))
        self.assertEqual(history_days(date(2026, 7, 6))[0], date(2026, 7, 2))
        with self.assertRaises(ValueError):
            session(date(2029, 2, 1))

    def test_s_and_a_both_sides(self):
        for side in (1, -1):
            for s, peer, market, grade in [
                    ("NVDAUSDT", .5, 0, "S"), ("NVDAUSDT", -.5, 0, "A"),
                    ("NVDAUSDT", .5, 1, "A"), ("TSLAUSDT", .5, 0, "A")]:
                p = sample(s, side, move=1.5, peers=peer)
                p[BENCH][-1] = replace(FLAT, close=100+market*side)
                a, _ = evaluate(s, p, BASE, 6)
                self.assertEqual((a["grade"], a["side"], a["rvol"]), (grade, side, 2))
                self.assertFalse(a["wait"])
                self.assertEqual(a["since"], 2000)  # last tied high/low

    def test_peer_median_excludes_self_and_missing_data_fails_closed(self):
        s = "AMDUSDT"
        p = sample(s)
        others = sorted(CHIPS-{s})
        for k in others[:3]:
            p[k][-1] = replace(FLAT, close=99)
        self.assertEqual(evaluate(s, p, BASE, 6)[0]["grade"], "A")
        p[BENCH][-1] = replace(FLAT, close=101.5, high=102)
        self.assertIsNone(evaluate(s, p, BASE, 6)[0])
        p[BENCH][-1] = FLAT
        del p[others[0]]
        self.assertIsNone(evaluate(s, p, BASE, 6)[0])
        p = sample(s)
        del p[BENCH]
        self.assertIsNone(evaluate(s, p, BASE, 6)[0])

    def test_wait_once_and_freeze_grade_at_break(self):
        s = "MUUSDT"
        for side in (-1, 1):
            p = sample(s, side, wait=True, t=15)
            self.assertEqual(evaluate(s, p, BASE, 15)[1], "等待下一分钟")
            for k in p:
                p[k].append(FLAT)
            p[s][-1] = replace(p[s][-2], buy=5000+side*1000)
            p[BENCH][-1] = p[s][-1]
            a, _ = evaluate(s, p, BASE, 16)
            self.assertEqual((a["grade"], a["minute"], a["wait"]), ("S", 15, True))
            for bad in (FLAT, p[s][-2], replace(p[s][-1], low=98, high=103)):
                p[s][-1] = bad
                self.assertIsNone(evaluate(s, p, BASE, 16)[0])

    def test_first_break_only_no_stale_or_rearm(self):
        s = "TSLAUSDT"
        p = sample(s)
        self.assertIsNone(evaluate(s, p, BASE[:-1], 6)[0])
        self.assertIsNone(evaluate(s, p, [[5001*6]*6]*10, 6)[0])
        p[s][1] = replace(FLAT, quote=9999)
        self.assertIsNone(evaluate(s, p, BASE, 6)[0])
        p[s].append(replace(p[s][-1], quote=50000, buy=40000))
        self.assertIsNone(evaluate(s, p, BASE, 7)[0])
        p = sample(s)
        p[s].append(p[s][-1])
        self.assertIsNone(evaluate(s, p, BASE, 7)[0])
        p = sample(s, t=16)
        self.assertIsNone(evaluate(s, p, BASE, 16)[0])


class Feed:
    retry_after = 0

    def __init__(self):
        self.abort = Event()
        self.at = START+6*MINUTE+2000
        self.calls = []
        self.data = sample()
        self.data["TSLAUSDT"] = sample("TSLAUSDT", -1)["TSLAUSDT"]

    def get(self, url, **params):
        self.calls.append(url)
        if url == cli.API+"exchangeInfo":
            return dict(symbols=[dict(symbol=s, status="TRADING", quoteAsset="USDT",
                                      contractType="TRADIFI_PERPETUAL", underlyingType="EQUITY")
                                 for s in UNIVERSE])
        if url == cli.API+"time":
            return dict(serverTime=self.at)
        assert url == cli.API+"klines"
        start, count = params["startTime"], params["limit"]
        assert params["endTime"] == start+count*MINUTE-1 and params["interval"] == "1m"
        rows = self.data[params["symbol"]] if start == START else [replace(FLAT, quote=5000, buy=0)]*15
        return [[start+i*MINUTE, b.op, b.high, b.low, b.close, 1, start+(i+1)*MINUTE-1,
                 b.quote, b.trades, 0, b.buy, 0] for i, b in enumerate(rows[:count])]


class Scheduler(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.feed = Feed()

    def tick(self, at, finished=None, **kwargs):
        output = StringIO()
        with patch.object(cli, "PublicFeed", return_value=self.feed), \
                patch.object(cli, "now_ms", side_effect=[at, finished or at]), \
                patch.object(cli, "configure_proxy"), redirect_stdout(output):
            cli.run(self.path, **kwargs)
        return output.getvalue()

    def test_warm_cache_dedup_restart_and_status(self):
        self.assertFalse(self.tick(START-5*MINUTE))
        self.assertEqual(len(self.feed.calls), 201)
        self.assertFalse(self.tick(START))
        text = self.tick(self.feed.at)
        self.assertIn("22:36", text)
        self.assertLess(text.index("S级 NVDAUSDT 多"), text.index("A级 TSLAUSDT 空"))
        self.assertNotIn(BENCH, text)
        self.assertFalse(self.tick(self.feed.at))
        status = json.loads(self.tick(self.feed.at, status=True))
        self.assertEqual(len(self.feed.calls), 224)
        self.assertEqual(set(status["alerts"]), {"NVDAUSDT", "TSLAUSDT"})
        self.assertNotIn("history", status)
        for rows in self.feed.data.values():
            rows.extend([FLAT]*9)
        self.assertFalse(self.tick(opening(date(2026, 12, 22))-5*MINUTE))
        self.assertTrue((self.path/"2026-12-21.json").exists())
        self.assertEqual(len(self.feed.calls), 245)  # only one new session

    def test_off_hours_lock_and_closed_candle_guard(self):
        self.assertFalse(self.tick(START-6*MINUTE))
        self.assertFalse(self.tick(opening(date(2026, 12, 25))+6*MINUTE))
        with cli.try_lock(self.path/"us-open.lock"):
            self.assertFalse(self.tick(self.feed.at))
        self.assertFalse(self.feed.calls)
        self.assertFalse(self.tick(self.feed.at+MINUTE))
        self.assertEqual(self.feed.calls, [cli.API+"time"])

    def test_late_response_suppressed(self):
        self.assertFalse(self.tick(self.feed.at, self.feed.at+MINUTE))
        state = json.loads(self.tick(self.feed.at, status=True))
        self.assertFalse(state["alerts"])
        self.assertIn("跨分钟", state["ticks"]["6"]["error"])

    def test_warmup_is_silent_about_signals_and_never_consumes_live_tick(self):
        summary = json.loads(self.tick(self.feed.at, warmup=True))
        self.assertEqual(summary["ready"], 20)
        self.assertEqual(summary["results"], {})
        self.assertIn("S级 NVDAUSDT", self.tick(self.feed.at))

    def test_failed_benchmark_and_cooldown(self):
        self.feed.data[BENCH] = []
        self.feed.retry_after = self.feed.at+2*MINUTE
        with patch.object(cli.time, "sleep"):
            self.assertFalse(self.tick(self.feed.at))
        n = len(self.feed.calls)
        self.assertFalse(self.tick(self.feed.at+MINUTE))
        self.assertEqual(len(self.feed.calls), n)
        status = json.loads(self.tick(self.feed.at, status=True))
        self.assertEqual(status["ticks"]["6"]["error"], "缺 QQQ 行情")
        self.assertEqual(status["ticks"]["7"]["error"], "限流冷却")

    def test_roster_and_incomplete_response(self):
        info = self.feed.get(cli.API+"exchangeInfo")
        self.assertEqual(len(cli.roster(info)), len(STOCKS)+1)
        info["symbols"][0]["status"] = "SETTLING"
        info["symbols"][1]["underlyingType"] = "COIN"
        info["symbols"][2]["contractType"] = "PERPETUAL"
        self.assertEqual(cli.roster(info), list(UNIVERSE[3:]))
        with self.assertRaises(ValueError):
            cli.minutes(self.feed, "NVDAUSDT", DAY, 7)
