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
from bn_phase_engine.us_open import (ADDED, BENCH, CHIPS, FOCUS, MINUTE, ORIGINAL,
                                     STOCKS, UNIVERSE, Bar, evaluate, history_days,
                                     opening, session)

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

    def test_focus_roster_and_relative_strength_required_on_both_sides(self):
        self.assertEqual((len(ORIGINAL), len(ADDED), len(set(UNIVERSE))), (20, 16, 37))
        self.assertEqual(set(ADDED), {s+"USDT" for s in (
            "CRWV NBIS IREN APLD LITE COHR AAOI CIEN MRVL ARM CBRS ALAB CRDO TXN STM SKHY"
        ).split()})
        for s, sector in ADDED.items():
            for side in (-1, 1):
                panel = sample(s, side)
                for peer in FOCUS[sector]:
                    if peer != s:
                        panel[peer][-1] = replace(FLAT, close=100+side*.5)
                alert, _ = evaluate(s, panel, BASE, 6)
                self.assertEqual((alert["grade"], alert["side"]), ("S", side))
                panel[BENCH][-1] = replace(FLAT, close=100+side*1.5, high=102, low=98)
                self.assertIsNone(evaluate(s, panel, BASE, 6)[0])

    def test_expansion_does_not_regrade_original_chips(self):
        panel = sample()
        for s in FOCUS["半导体"]:
            panel[s][-1] = replace(FLAT, close=99)
        self.assertEqual(evaluate("NVDAUSDT", panel, BASE, 6)[0]["grade"], "S")
        panel = sample("ARMUSDT")
        for s in FOCUS["半导体"]:
            if s != "ARMUSDT":
                panel[s][-1] = replace(FLAT, close=99)
        self.assertEqual(evaluate("ARMUSDT", panel, BASE, 6)[0]["grade"], "A")

    def test_focus_coverage_counts_failed_requests_and_excludes_self(self):
        s = "ARMUSDT"
        panel = sample(s)
        for k in FOCUS["半导体"]:
            if k != s:
                del panel[k]
        self.assertEqual(evaluate(s, panel, BASE, 6)[0]["grade"], "S")  # 7/14
        del panel["AMDUSDT"]
        alert, _ = evaluate(s, panel, BASE, 6)
        self.assertEqual((alert["grade"], alert["peer"]), ("A", None))
        self.assertEqual(evaluate(s, panel, BASE, 6, listed=panel)[0]["grade"], "S")
        panel = sample("LITEUSDT")
        panel["COHRUSDT"][-1] = replace(FLAT, close=101)
        del panel["AAOIUSDT"], panel["CIENUSDT"]
        alert, _ = evaluate("LITEUSDT", panel, BASE, 6, listed=panel)
        self.assertEqual((alert["grade"], alert["peer"]), ("A", None))

    def test_focus_delayed_confirmation_preserves_original_grade(self):
        s = "CRWVUSDT"
        panel = sample(s, wait=True)
        for k in ("NBISUSDT", "IRENUSDT"):
            panel[k][-1] = replace(FLAT, close=101)
        self.assertEqual(evaluate(s, panel, BASE, 6)[1], "等待下一分钟")
        for rows in panel.values():
            rows.append(replace(FLAT, close=99))
        panel[s][-1] = replace(panel[s][-2], buy=6000)
        alert, _ = evaluate(s, panel, BASE, 7)
        self.assertEqual((alert["grade"], alert["minute"], alert["wait"]), ("S", 6, True))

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
        self.assertEqual(len(self.feed.calls), 361)
        self.assertFalse(self.tick(START))
        text = self.tick(self.feed.at)
        self.assertIn("22:36", text)
        self.assertLess(text.index("S级 NVDAUSDT 多"), text.index("A级 TSLAUSDT 空"))
        self.assertNotIn(BENCH, text)
        self.assertFalse(self.tick(self.feed.at))
        status = json.loads(self.tick(self.feed.at, status=True))
        self.assertEqual(len(self.feed.calls), 400)
        self.assertEqual(set(status["alerts"]), {"NVDAUSDT", "TSLAUSDT"})
        self.assertNotIn("history", status)
        for rows in self.feed.data.values():
            rows.extend([FLAT]*9)
        self.assertFalse(self.tick(opening(date(2026, 12, 22))-5*MINUTE))
        self.assertTrue((self.path/"2026-12-21.json").exists())
        self.assertEqual(len(self.feed.calls), 437)  # only one new session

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
        self.assertEqual(summary["ready"], 36)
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

    def test_log_keeps_entries_unchanged_and_freezes_margin(self):
        at = self.feed.at
        self.tick(START-5*MINUTE, risk="log")
        text = self.tick(at, risk="log", margin=200)
        self.assertIn("S级 NVDAUSDT", text)
        self.assertNotIn("ATR", text)
        self.assertEqual(len(self.feed.calls), 400)
        for s, rows in self.feed.data.items():
            rows.append(replace(FLAT, op=102, high=106, low=102, close=105)
                        if s == "NVDAUSDT" else FLAT)
        self.feed.at += MINUTE
        self.assertFalse(self.tick(self.feed.at, risk="log", margin=300))
        status = json.loads(self.tick(self.feed.at, status=True))
        w = status["risk"]["NVDAUSDT"]
        self.assertEqual((w["notional"], w["atr"]["stop"]), (1000, 10))
        self.assertEqual(len(self.feed.calls), 439)

    def test_notify_once_and_only_fetch_pending_after_entry_window(self):
        text = self.tick(self.feed.at, risk="notify")
        self.assertIn("4倍ATR初始线", text)
        self.assertIn("未下单", text)
        self.assertFalse(self.tick(self.feed.at, risk="notify"))
        self.feed.at = START+17*MINUTE+2000
        for s, level in [("NVDAUSDT", 102), ("TSLAUSDT", 98)]:
            self.feed.data[s].extend([replace(FLAT, op=level, close=level,
                                              high=level+.1, low=level-.1)]*11)
        self.feed.data["NVDAUSDT"][-1] = replace(FLAT, op=102, high=106, low=102, close=105)
        self.feed.calls.clear()
        text = self.tick(self.feed.at, risk="notify")
        self.assertIn("风险跟踪 NVDAUSDT 多｜盈利保护", text)
        self.assertIn("+10.00U", text)
        self.assertNotIn("S级", text)
        self.assertFalse(self.tick(self.feed.at, risk="notify"))
        self.assertEqual(self.feed.calls, [cli.API+"time"] + [cli.API+"klines"]*2)
        self.feed.at += MINUTE
        self.feed.data["NVDAUSDT"].append(FLAT)
        self.feed.data["TSLAUSDT"].append(replace(FLAT, high=110))
        text = self.tick(self.feed.at, risk="notify")
        self.assertEqual(text.count("跟踪结束"), 2)
        self.feed.calls.clear()
        self.assertFalse(self.tick(self.feed.at+MINUTE, risk="notify"))
        self.assertFalse(self.feed.calls)

    def test_warmup_preserves_active_references_and_rolls_after_window(self):
        self.tick(self.feed.at, risk="log")
        at = START+17*MINUTE
        self.tick(at, warmup=True)
        self.assertIn("NVDAUSDT", json.loads(self.tick(at, status=True))["risk"])
        self.tick(START+77*MINUTE, warmup=True)
        self.assertEqual(json.loads(self.tick(at, status=True))["day"], "2026-12-22")

    def test_disabled_default_and_no_tracking_without_entries(self):
        self.tick(self.feed.at)
        self.assertNotIn("risk", json.loads(self.tick(self.feed.at, status=True)))
        self.feed.calls.clear()
        self.assertFalse(self.tick(START+17*MINUTE, risk="notify"))
        self.assertFalse(self.feed.calls)

    def test_late_response_does_not_advance_risk(self):
        self.tick(self.feed.at, risk="notify")
        for rows in self.feed.data.values():
            rows.append(FLAT)
        self.feed.at += MINUTE
        self.assertFalse(self.tick(self.feed.at, self.feed.at+MINUTE, risk="notify"))
        status = json.loads(self.tick(self.feed.at, status=True))
        self.assertEqual(status["risk"]["NVDAUSDT"]["through"], 6)

    def test_upgrade_reuses_old_warm_cache_and_loads_only_new_symbols(self):
        self.tick(START-5*MINUTE)
        path = self.path/"us-open.json"
        state = json.loads(path.read_text())
        self.assertTrue(state["warm"])
        del state["warm_count"]
        for day in state["history"].values():
            for s in ADDED:
                del day[s]
        path.write_text(json.dumps(state))
        self.feed.calls.clear()
        self.tick(START-4*MINUTE)
        self.assertEqual(len(self.feed.calls), 161)
        status = json.loads(self.tick(START-4*MINUTE, status=True))
        self.assertEqual(status["ticks"]["-4"]["ready"], 36)
        self.assertEqual(status["ticks"]["-4"]["missing"], [])

    def test_new_sector_alerts_and_tracking_share_the_same_tick(self):
        for s in ("LITEUSDT", "AAOIUSDT"):
            self.feed.data[s] = sample(s)[s]
        self.feed.data["CIENUSDT"][-1] = replace(FLAT, close=100.5)
        text = self.tick(self.feed.at, risk="notify")
        self.assertIn("S级 LITEUSDT 多", text)
        self.assertIn("光通信", text)
        self.assertIn("同板块同向信号（近10分钟）｜AAOIUSDT", text)
        self.assertIn("S级 NVDAUSDT 多", text)
        state = json.loads(self.tick(self.feed.at, status=True))
        self.assertEqual(set(state["risk"]), {"LITEUSDT", "AAOIUSDT", "NVDAUSDT", "TSLAUSDT"})
        self.assertFalse(self.tick(self.feed.at, risk="notify"))

    def test_cold_tick_backfills_only_live_candidates_and_reports_delay(self):
        at = self.feed.at
        text = self.tick(at, finished=at+1234)
        self.assertIn("S级 NVDAUSDT", text)
        self.assertIn("A级 TSLAUSDT", text)
        tick = json.loads(self.tick(at, status=True))["ticks"]["6"]
        self.assertEqual((tick["live_requested"], tick["live_ok"]), (37, 37))
        self.assertEqual((tick["history_requested"], tick["ready"]), (20, 2))
        self.assertEqual((tick["start_delay_ms"], tick["delay_ms"]), (2000, 3234))
        self.assertGreaterEqual(tick["scan_ms"], 0)

    def test_missing_history_does_not_weaken_grade_or_delay_unrelated_entries(self):
        self.tick(START-5*MINUTE)
        path = self.path/"us-open.json"
        state = json.loads(path.read_text())
        for rows in state["history"].values():
            for s in ADDED:
                del rows[s]
        path.write_text(json.dumps(state))
        self.feed.data["LITEUSDT"] = sample("LITEUSDT")["LITEUSDT"]
        with patch.object(cli, "BACKFILL_BUDGET", 0):
            text = self.tick(self.feed.at)
        self.assertIn("S级 NVDAUSDT", text)
        self.assertNotIn("LITEUSDT", text)
        tick = json.loads(self.tick(self.feed.at, status=True))["ticks"]["6"]
        self.assertEqual(tick["history_requested"], 10)
        self.assertEqual(tick["results"]["LITEUSDT"], "缺十日基线")
        self.assertEqual(len(tick["errors"]), 10)

    def test_hung_symbol_cannot_block_other_alerts_or_advance_stale_data(self):
        self.tick(START-5*MINUTE)
        original = self.feed.get
        release = Event()

        def slow(url, **params):
            if params.get("symbol") == "SKHYUSDT":
                if not release.wait(3):
                    raise AssertionError("blocked on a stalled request")
            return original(url, **params)

        try:
            with patch.object(self.feed, "get", side_effect=slow), \
                    patch.object(cli, "LIVE_TIMEOUT", .15), patch.object(cli, "LIVE_BUDGET", .45):
                text = self.tick(self.feed.at)
            self.assertIn("S级 NVDAUSDT", text)
            tick = json.loads(self.tick(self.feed.at, status=True))["ticks"]["6"]
            self.assertEqual(tick["live_ok"], 36)
            self.assertEqual(tick["errors"]["SKHYUSDT 2026-12-21"], "TimeoutError")
        finally:
            release.set()

    def test_roster_outage_keeps_risk_monitoring_but_blocks_entries(self):
        self.tick(self.feed.at, risk="notify")
        self.feed.at += MINUTE
        for rows in self.feed.data.values():
            rows.append(FLAT)
        self.feed.data["NVDAUSDT"][-1] = replace(FLAT, op=102, high=106, low=102, close=105)
        original = self.feed.get

        def outage(url, **params):
            if url == cli.API+"exchangeInfo":
                raise KeyError("unavailable")
            return original(url, **params)

        with patch.object(self.feed, "get", side_effect=outage):
            text = self.tick(self.feed.at, risk="notify")
        self.assertIn("风险跟踪 NVDAUSDT 多", text)
        self.assertNotIn("S级", text)
        tick = json.loads(self.tick(self.feed.at, status=True))["ticks"]["7"]
        self.assertIn("合约列表异常", tick["error"])
        self.assertEqual(tick["live_ok"], 2)

    def test_no_requests_after_live_deadline(self):
        at = START+7*MINUTE-100
        self.assertFalse(self.tick(at))
        self.assertFalse(self.feed.calls)
        tick = json.loads(self.tick(at, status=True))["ticks"]["6"]
        self.assertEqual(tick["error"], "TimeoutError")

    def test_late_prewarm_yields_to_first_confirmation(self):
        self.assertFalse(self.tick(START+6*MINUTE-500))
        self.assertFalse(self.feed.calls)
        self.assertIn("S级 NVDAUSDT", self.tick(self.feed.at))

    def test_transient_scan_failure_recovers_once_without_duplicate_alerts(self):
        original = cli.scan
        attempts = []

        def fail_once(*args):
            attempts.append(args[5])
            if len(attempts) == 1:
                raise TimeoutError()
            return original(*args)

        with patch.object(cli, "scan", side_effect=fail_once), patch.object(cli.time, "sleep"):
            text = self.tick(self.feed.at, risk="notify")
            self.assertIn("S级 NVDAUSDT", text)
            self.assertFalse(self.tick(self.feed.at, risk="notify"))
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        state = json.loads(self.tick(self.feed.at, status=True))
        tick = state["ticks"]["6"]
        self.assertEqual((tick["status"], tick["attempts"]), ("committed", 2))
        self.assertEqual(tick["previous_error"], "TimeoutError")
        self.assertNotIn("error", tick)
        self.assertEqual(len(state["risk"]), 2)

    def test_retry_exhaustion_and_rate_limit_are_terminal(self):
        with patch.object(cli, "scan", side_effect=TimeoutError()) as scan, patch.object(cli.time, "sleep"):
            for _ in range(3):
                self.assertFalse(self.tick(self.feed.at))
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(json.loads(self.tick(self.feed.at, status=True))["ticks"]["6"]["status"], "failed")
            self.feed.retry_after = self.feed.at+3*MINUTE
            self.assertFalse(self.tick(self.feed.at+MINUTE))
            self.assertEqual(scan.call_count, 3)
            self.assertFalse(self.tick(self.feed.at+2*MINUTE))
            self.assertEqual(scan.call_count, 3)

    def test_budget_exhaustion_allows_one_same_minute_reentry(self):
        with patch.object(cli, "LIVE_BUDGET", 0):
            self.assertFalse(self.tick(self.feed.at))
        tick = json.loads(self.tick(self.feed.at, status=True))["ticks"]["6"]
        self.assertEqual(tick["status"], "retryable")
        self.assertIn("S级 NVDAUSDT", self.tick(self.feed.at+9000))
        self.assertFalse(self.tick(self.feed.at+10000))
        tick = json.loads(self.tick(self.feed.at, status=True))["ticks"]["6"]
        self.assertEqual(tick["attempts"], 2)

    def test_retry_reuses_live_bars_after_benchmark_timeout(self):
        original = self.feed.get
        seen = []

        def read(url, **params):
            if params.get("startTime") == START:
                symbol = params["symbol"]
                seen.append(symbol)
                if symbol == BENCH and seen.count(BENCH) <= 2:
                    raise TimeoutError()
            return original(url, **params)

        with patch.object(self.feed, "get", side_effect=read), patch.object(cli.time, "sleep"):
            self.assertIn("S级 NVDAUSDT", self.tick(self.feed.at))
        self.assertEqual(seen.count(BENCH), 3)
        self.assertEqual(seen.count("NVDAUSDT"), 1)
        tick = json.loads(self.tick(self.feed.at, status=True))["ticks"]["6"]
        self.assertFalse(tick["errors"])
        self.assertEqual(tick["live_ok"], len(UNIVERSE))
        self.assertEqual(tick["live_reused"], len(UNIVERSE)-1)

    def test_late_or_legacy_tick_cannot_be_replayed(self):
        with patch.object(cli, "scan", side_effect=TimeoutError()) as scan:
            self.assertFalse(self.tick(START+7*MINUTE-100))
            self.assertEqual(scan.call_count, 1)
        path = self.path/"us-open.json"
        state = json.loads(path.read_text())
        state["ticks"]["6"] = {"results": {}}
        path.write_text(json.dumps(state))
        self.assertFalse(self.tick(self.feed.at))
        self.assertFalse(self.feed.calls)
