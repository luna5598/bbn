"""Offline fixtures for the opt-in US observation tick."""
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import hermes_bn_us_observe as cli
from bn_phase_engine import us_observe as obs, us_open_risk as risk
from bn_phase_engine.us_open import BENCH, MINUTE, STOCKS, evaluate, history_days, opening
from tests.test_us_open import DAY, FLAT, START, Feed

IREN = "IRENUSDT"
HISTORY = [[20000*i for i in range(1, 16)] for _ in range(10)]


def market(side=1, rv=.55, m=.6):
    def row(volume, move=0):
        close = 100+move*side
        return replace(FLAT, high=max(101, close), low=min(99, close), close=close,
                       quote=volume, buy=volume*(.5+.1*side))

    panel = {s: [row(m*20000)]*6 for s in (*obs.MARKET, BENCH)}
    for s in ("CRWVUSDT", "NBISUSDT", "APLDUSDT"):
        panel[s][-1] = row(m*20000, .8)
    panel[IREN] = [row(rv*20000)]*5+[row(rv*20000, 2)]
    return panel


def classify(panel, symbol=IREN):
    history = {s: HISTORY for s in obs.MARKET}
    signal, _ = evaluate(symbol, panel, HISTORY, len(panel[symbol]), min_rvol=.5)
    if not signal:
        return None
    ratios = obs.activity(panel, history, signal["minute"])
    return obs.classify(signal, panel, ratios, panel)


class Strategy(unittest.TestCase):
    def test_universe_and_filter(self):
        self.assertEqual(len(obs.MARKET), 164)
        self.assertTrue(set(STOCKS) <= set(obs.MARKET))
        self.assertNotIn(BENCH, obs.MARKET)
        info = ObservationFeed().get(cli.live.API+"exchangeInfo")
        first = history_days(DAY)[-1]
        info["symbols"][0]["onboardDate"] = opening(first)+1
        info["symbols"][1]["status"] = "PENDING_TRADING"
        rows, eligible, benchmark = cli.universe(info, history_days(DAY))
        self.assertEqual((len(rows), len(eligible), benchmark), (163, 162, True))

    def test_quiet_long_and_short_leave_formal_unchanged(self):
        for side in (1, -1):
            p = market(side)
            self.assertEqual(evaluate(IREN, p, HISTORY, 6)[1], "量比不足")
            a = classify(p)
            self.assertEqual((a["score"], a["market"], a["sample"]), (4, .6, 163))
            self.assertTrue(a["low"])
            self.assertFalse(a["formal"] or a["shadow"])
            self.assertEqual(a["breadth"], 1)

    def test_thresholds_and_silent_shadow(self):
        self.assertIsNone(classify(market(rv=.499)))
        self.assertTrue(classify(market(rv=.5))["low"])
        self.assertFalse(classify(market(rv=.7, m=.8))["low"])
        a = classify(market(rv=1.5, m=1))
        self.assertTrue(a["shadow"])
        self.assertFalse(a["low"])
        a = classify(market(rv=2))
        self.assertTrue(a["formal"])
        self.assertFalse(a["low"] or a["shadow"])
        self.assertIsNone(classify(market(m=0)))

    def test_missing_peers_and_flow_do_not_create_watch(self):
        p = market()
        for s in ("CRWVUSDT", "NBISUSDT"):
            p[s] = []
        self.assertFalse(classify(p)["low"])
        p = market()
        p[IREN][-3:-1] = [replace(p[IREN][0], buy=5300)]*2
        self.assertFalse(classify(p)["low"])

    def test_delayed_confirmation_freezes_market_but_updates_flow(self):
        p = market()
        p[IREN][0] = replace(p[IREN][0], buy=0)
        p[IREN][1] = replace(p[IREN][1], buy=0)
        for s in p:
            p[s].append(replace(p[s][-1], quote=500000, buy=300000))
        a = classify(p)
        self.assertTrue(a["wait"] and a["low"])
        self.assertEqual((a["minute"], a["market"]), (6, .6))

    def test_new_stop_never_changes_formal_exit(self):
        for side in (1, -1):
            bars = [FLAT]*6
            w = risk.start(dict(close=100, side=side), bars, 6, 250, 0)
            end = 100+side*4
            bars.append(replace(FLAT, close=end, high=max(100, end), low=min(100, end)))
            self.assertEqual(risk.advance(w, bars)["stop"], 10)
            self.assertEqual(w["lock20"]["stop"], 20)
            self.assertNotIn("end", w["lock20"])
            bars.append(replace(FLAT, op=end, close=100+side, high=max(end, 100+side),
                                low=min(end, 100+side)))
            self.assertIsNone(risk.advance(w, bars))
            self.assertEqual(w["lock20"]["result_u"], 20)
            self.assertNotIn("end", w["atr"])
            bars.append(FLAT)
            self.assertEqual(risk.advance(w, bars)["reason"], "触及原线")
            self.assertEqual(w["atr"]["result_u"], 0)

    def test_legacy_watch_and_ambiguous_minute(self):
        p = market()
        w = risk.start(classify(p), p[IREN], 6, 250, 0)
        del w["lock20"]
        rows = p[IREN]+[replace(FLAT, high=105, low=95)]*15
        risk.advance(w, rows)
        self.assertIsNone(obs.first_move(classify(p), rows[:-1], 250))
        self.assertEqual(obs.first_move(classify(p), rows, 250)["result"], "同分钟不明")


class ObservationFeed(Feed):
    def __init__(self):
        super().__init__()
        self.at = START+6*MINUTE+11000
        self.data = market()

    def get(self, url, **kwargs):
        if url == cli.live.API+"exchangeInfo":
            return dict(symbols=[dict(symbol=s, status="TRADING", quoteAsset="USDT",
                                      contractType="TRADIFI_PERPETUAL", underlyingType="EQUITY")
                                 for s in (*obs.MARKET, BENCH)])
        return super().get(url, **kwargs)


class Scheduler(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)/"us-observe"
        self.path.mkdir()
        self.main = Path(root.name)/"us-open"
        self.main.mkdir()
        self.primary = self.main/"us-open.json"
        cli.live.save(self.primary, dict(day=str(DAY), ticks={"6": {"status": "ok"}}))
        self.file = self.path/"observe.json"
        self.feed = ObservationFeed()
        self.cache = {str(d): dict.fromkeys(obs.MARKET, row)
                      for d, row in zip(history_days(DAY), HISTORY)}
        self.seed()

    def seed(self):
        cli.live.save(self.file, dict(history=self.cache))

    def tick(self, finish=None, **kwargs):
        output = StringIO()
        with patch.object(cli.live, "PublicFeed", return_value=self.feed), \
                patch.object(cli.live, "configure_proxy"), redirect_stdout(output), \
                patch.object(cli.live, "now_ms", side_effect=[self.feed.at, self.feed.at,
                                                             finish or self.feed.at]):
            cli.run(self.path, **kwargs)
        return output.getvalue()

    def test_wait_for_busy_primary_without_taking_its_lock(self):
        import os
        self.primary.unlink()
        marker = self.main/"us-open.lock"
        with cli.live.try_lock(marker) as locked:
            self.assertTrue(locked)
            os.utime(marker, times=(self.feed.at/1000, self.feed.at/1000))

            def finish_primary(_):
                self.assertFalse(self.feed.calls)
                cli.live.save(self.primary, dict(day=str(DAY), ticks={"6": {"status": "committed"}}))

            with patch.object(cli, "START_GRACE", 0), patch.object(cli.time, "sleep", finish_primary):
                self.assertIn(IREN, self.tick(mode="notify"))
        tick = json.loads(self.file.read_text())["ticks"]["6"]
        self.assertEqual(tick["primary_status"], "committed")

    def test_primary_missing_stale_failed_or_cooling_suppresses_requests(self):
        cases = [
            ({}, "未等到"),
            (dict(day="2026-12-18", ticks={"6": {"status": "ok"}}), "未等到"),
            (dict(day=str(DAY), ticks={"5": {"status": "ok"}}), "未等到"),
            (dict(day=str(DAY), ticks={"6": {"status": "retryable"}}), "待重试"),
            (dict(day=str(DAY), ticks={"6": {"status": "failed"}}), "失败"),
            (dict(day=str(DAY), retry_after=self.feed.at+1000), "限流"),
        ]
        for state, message in cases:
            with self.subTest(state=state), patch.object(cli, "START_GRACE", 0):
                self.seed()
                cli.live.save(self.primary, state)
                self.assertFalse(self.tick(mode="notify"))
                self.assertIn(message, json.loads(self.file.read_text())["ticks"]["6"]["error"])
                self.assertFalse(self.feed.calls)

    def test_protect_next_tick_and_forbid_manual_warmup_at_open(self):
        self.assertIn("暂停手动预热", self.tick(warmup=True))
        self.feed.at = START+6*MINUTE+cli.STOP_MS
        self.assertFalse(self.tick(mode="notify"))
        self.assertFalse(self.feed.calls)
        self.assertIn("过晚", json.loads(self.file.read_text())["ticks"]["6"]["error"])

    def test_ready_primary_need_not_emit_premarket_tick(self):
        self.feed.at = START-2*MINUTE+11000
        cli.live.save(self.primary, dict(day=str(DAY), warm=True, warm_count=36, ticks={}))
        self.assertFalse(self.tick())
        self.assertTrue(json.loads(self.file.read_text())["warm"])

    def test_independent_notice_deduplicated_and_catch_up(self):
        self.assertIn("IRENUSDT 多", self.tick(mode="notify"))
        self.assertFalse(self.tick(mode="notify"))
        self.assertFalse((self.path/"us-open.json").exists())
        self.feed.at += MINUTE*15
        self.feed.data[IREN] += [replace(FLAT, op=102, close=105, high=105, low=102)]
        self.feed.data[IREN] += [replace(FLAT, op=105, close=105, high=106, low=104)]*14
        self.assertFalse(self.tick(mode="notify"))
        status = json.loads(self.tick(status=True))
        self.assertNotIn("history", status)
        self.assertEqual(status["records"][IREN]["first15"]["result"], "先盈")
        self.assertEqual(status["records"][IREN]["risk"]["through"], 21)

    def test_no_extra_notice_for_formal_or_score_only(self):
        for rv, flag in [(2, "formal"), (1.6, "shadow")]:
            self.seed()
            self.feed.data = market(rv=rv, m=1)
            self.assertFalse(self.tick(mode="notify"))
            self.assertTrue(json.loads(self.file.read_text())["records"][IREN]["signal"][flag])

    def test_log_mode_and_expired_tick(self):
        self.assertFalse(self.tick())
        self.assertIn(IREN, json.loads(self.file.read_text())["records"])
        self.seed()
        self.assertFalse(self.tick(mode="notify", finish=self.feed.at+MINUTE))
        self.assertFalse(json.loads(self.file.read_text())["records"])

    def test_no_candidate_skips_wide_fetch(self):
        self.feed.data[IREN] = [FLAT]*6
        self.assertFalse(self.tick(mode="notify"))
        self.assertEqual(self.feed.calls.count(cli.live.API+"klines"), 37)

    def test_batched_warmup_and_offset(self):
        self.file.unlink()
        self.feed.at = START-25*MINUTE
        with patch.object(cli.time, "sleep") as sleep:
            self.assertFalse(self.tick())
            sleep.assert_called_once()
            self.assertAlmostEqual(sleep.call_args.args[0], 10., delta=.25)
        self.assertEqual(self.feed.calls.count(cli.live.API+"klines"), cli.WARM_BATCH)
        status = json.loads(self.file.read_text())
        self.assertEqual(status["ticks"]["-25"]["ready"], cli.WARM_BATCH//10)
        self.assertFalse(self.tick())
        self.assertEqual(self.feed.calls.count(cli.live.API+"klines"), cli.WARM_BATCH)

    def test_rate_limit_stops_output_and_next_minute_fetch(self):
        self.feed.retry_after = self.feed.at+2*MINUTE
        original = self.feed.get

        def limited(url, **kwargs):
            result = original(url, **kwargs)
            if kwargs.get("symbol") == obs.MARKET[-1]:
                self.feed.abort.set()
            return result

        with patch.object(self.feed, "get", side_effect=limited):
            self.assertFalse(self.tick(mode="notify"))
        self.assertTrue(self.feed.abort.is_set())
        self.assertFalse(json.loads(self.file.read_text())["records"])
        calls = len(self.feed.calls)
        self.feed.at += MINUTE
        self.assertFalse(self.tick(mode="notify"))
        self.assertEqual(len(self.feed.calls), calls)
        self.assertEqual(json.loads(self.file.read_text())["ticks"]["7"]["error"], "限流冷却")

    def test_manual_warmup_incremental(self):
        self.file.unlink()
        self.feed.at = START-60*MINUTE
        with patch.object(cli, "MANUAL_BATCH", 20):
            for n in (2, 4):
                tick = json.loads(self.tick(warmup=True))
                self.assertEqual((tick["requested"], tick["ready"]), (20, n))

    def test_warmup_weekend_rollover_preserves_archive(self):
        self.assertTrue(self.tick(mode="notify"))
        self.feed.at = START+5*24*60*MINUTE
        with patch.object(cli, "warm"):
            self.tick(warmup=True)
        self.assertEqual(json.loads(self.file.read_text())["day"], "2026-12-28")
        archive = json.loads((self.path/f"{DAY}.json").read_text())
        self.assertIn(IREN, archive["records"])
        self.assertNotIn("history", archive)

    def test_missing_coverage(self):
        for s in obs.MARKET[-30:]:
            del self.cache[str(history_days(DAY)[0])][s]
        self.seed()
        self.assertFalse(self.tick(mode="notify"))
        self.assertIn("error", json.loads(self.file.read_text())["ticks"]["6"])
        self.assertNotIn(cli.live.API+"klines", self.feed.calls)
        self.file.unlink()
        self.assertFalse(self.tick(mode="notify"))
        self.assertNotIn(cli.live.API+"klines", self.feed.calls)
