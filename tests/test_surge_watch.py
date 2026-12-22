"""Manual-only surge ranking, causal confirmation, and ledger isolation."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, P, SYM, T, bar, cli
import restart_watch as W
import surge_watch as S

F = S.FIVE
D = S.midnight(T)


def candle(t, op=100, close=100, high=None, low=None, volume=20_000):
    b = bar(t, op, high or max(op, close), low or min(op, close), close, .6, volume)
    b[6] = t+F-1
    return b


class Market(Feed):
    def __init__(self):
        super().__init__()
        self.symbols = [SYM]
        self.data = {D: candle(D, close=108)}
        for i in range(1, 4):
            self.data[D+i*F] = candle(D+i*F, 108, 108, 109, 107)
        self.data[D+4*F] = candle(D+4*F, 108, 110, volume=30_000)
        self.growth = 102

    def window(self, end, n):
        return [self.data.get(t, candle(t)) for t in range(end-n*F, end, F)]

    def market(self, at):
        self.history = {s: (0, self.window(at, P.DEPTH)) for s in self.symbols}
        return dict(at=at, sources=[], count=len(self.symbols), atr={}, rising={})

    def lite_bars(self, symbols, at, count, deadline):
        self.calls.append(("batch", at, tuple(symbols)))
        return {s: self.window(at, count) for s in symbols}

    def interest(self, symbol, end):
        self.calls.append(("oi", end))
        return {end-S.HOUR: 100, end: self.growth}


class SurgeTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = Market()

    def step(self, *offsets, mode="notify"):
        events = []
        for m in offsets:
            at = D+m*M
            self.assertEqual(B.tick(self.state, self.feed, at, clock=lambda: at+2000, surge=mode), [])
            events += self.state["outbox"]
            self.state["outbox"] = []
            self.state = json.loads(json.dumps(self.state, allow_nan=False))
        return events

    def test_notify_and_idempotent(self):
        output = self.step(0, 5, 5, 10, 15, 20, 25, 25)
        self.assertEqual([x["kind"] for x in output], list(S.KINDS))
        self.assertEqual(output[-1]["observation"]["ratio"], 1.5)
        self.assertIn(("oi", D+20*M), self.feed.calls)
        self.assertEqual(B.status(self.state)["surge_watch"]["confirmed"], 1)
        for k in ("pending", "positions", "closed", "queue"):
            self.assertFalse(self.state[k])
        self.assertFalse(B.due(self.state, D+26*M, surge="notify"))
        self.assertTrue(B.due(self.state, D+27*M, surge="notify"))

    def test_early_rank_ties_never_refill(self):
        self.feed.symbols = ["Z", "D", "C", "A"]
        events = self.step(0, 5)
        self.assertEqual([v["symbol"] for v in events], ["A", "C", "D"])
        self.feed.data[D+F] = candle(D+F, 108, 103)
        self.step(10, 15, 20)
        self.assertEqual(self.state["surge"]["slots"], ["A", "C", "D"])
        self.assertEqual(self.state["surge"]["invalidated"], 3)
        self.assertFalse(self.state["surge"]["active"])

    def test_off_log_mode_switch(self):
        self.assertFalse(self.step(0, 5, 10, mode="off"))
        self.assertNotIn("surge", self.state)
        self.assertEqual(self.feed.calls, [])
        self.setUp()
        self.assertFalse(self.step(0, 5, 15, mode="log"))
        self.assertFalse(self.step(20, 25))
        self.assertEqual(self.state["surge"]["confirmed"], 1)

    def test_20_percent_wick_permanently_excludes(self):
        self.feed.data[D] = candle(D, high=120, close=108)
        self.assertFalse(self.step(0, 5, 10, 15, 25))
        self.assertFalse(self.state["surge"]["slots"])

    def test_missed_alert_consumes_slot_without_output(self):
        self.assertFalse(self.step(0, 10, 15, 25))
        self.assertEqual(self.state["surge"]["slots"], [SYM])
        self.assertEqual(self.state["surge"]["missed_early"], 1)

    def test_late_cold_start_does_not_guess(self):
        self.step(600)
        self.assertTrue(self.state["surge"]["uncertain"])
        self.assertFalse(self.state["surge"]["slots"])

    def test_missed_break_not_replayed(self):
        self.step(0, 5)
        self.assertFalse(self.step(30))
        self.assertEqual(self.state["surge"]["missed_break"], 1)
        self.assertFalse(any(x[0] == "oi" for x in self.feed.calls))

    def test_missing_or_low_oi_consumes_first_break(self):
        for growth, why in ((101.99, "oi_low"), (0, "oi_missing"), (float("nan"), "oi_missing")):
            self.setUp()
            self.feed.growth = growth
            self.step(0, 5, 15)
            self.assertFalse(self.step(20, 25, 30))
            self.assertEqual(self.state["surge"][why], 1)
            self.assertFalse(self.state["surge"]["active"])

    def test_shared_data_and_missing_coverage(self):
        self.step(0)
        now = D+F
        S.tick(self.state, self.feed, now, lambda: now, "notify", None,
               {SYM: self.feed.window(now, 1)}, None, True)
        self.assertFalse(self.feed.calls)
        self.assertEqual(self.state["surge"]["slots"], [SYM])
        self.setUp()
        self.step(0)
        self.feed.lite_bars = lambda *args: {}
        self.assertFalse(self.step(5))
        self.assertEqual(self.state["surge"]["scan_error"], 1)

    def test_midnight_resets_slots_keeps_active(self):
        self.feed.data = {D-F: candle(D-F, close=108)}
        events = self.step(-15, 0)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["observation"]["day"], D-S.DAY)
        self.assertEqual(self.state["surge"]["slots"], [])
        self.assertTrue(self.state["surge"]["active"])

    def test_first_reference_and_trailing(self):
        self.step(0, 5, 15, 20, 25)
        p = self.state["surge"]["samples"][0]
        S.track(p, bar(D+26*M, 100, 103, 100, 102))
        self.assertEqual(p["race"], "up")
        self.assertEqual(p["stop"], 0)
        S.track(p, bar(D+27*M, 102, 110, 101, 109))
        self.assertEqual(p["stop"], 75)
        S.track(p, bar(D+28*M, 109, 116, 108, 115))
        self.assertTrue(p["half"])
        self.assertEqual(p["stop"], 120)
        S.track(p, bar(D+29*M, 110, 111, 108, 109))
        self.assertEqual(p["pnl_u"], 160)
        self.assertFalse(self.state["positions"])

    def test_emit_expiry_and_merge_without_changing_ledger(self):
        event = self.step(0, 5)[0]
        item = dict(kind="lite", at=D+F, symbol=SYM, observation=dict(side="多"), text="原雷达")
        self.assertEqual(len(list(cli.observation_lines([item, event]))), 1)
        item["observation"]["side"] = "空"
        self.assertEqual(len(list(cli.observation_lines([item, event]))), 2)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            for offset, mode in [(M, "notify"), (0, "log"), (0, "off")]:
                self.state["outbox"] = [event]
                with patch.object(cli, "now_ms", return_value=D+F+offset):
                    self.assertFalse(cli.emit(Path(tmp)/"ledger", self.state, surge=mode))
            self.assertEqual(self.state["surge"]["stale"], 1)
            self.assertEqual(self.state["surge"]["suppressed"], 2)

    def test_yesterday_grade_boundaries(self):
        self.assertEqual([W.tier(i) for i in (.149, .15, .299, .30)], ["普通", "A", "A", "S"])

    def test_confirmation_fresh_price_and_settings(self):
        self.feed.book = lambda symbol: {"time": D+25*M, "bid": 110, "ask": 111.1}
        self.step(0, 5, 10, 15, 20)
        at = D+25*M
        B.tick(self.state, self.feed, at, clock=lambda: at+2000, surge="notify",
               guide=S.RiskGuide(margin_u=300))
        event, = self.state["outbox"]
        self.assertIn("较突破收盘 +1.00%", event["text"])
        self.assertEqual(self.state["surge"]["samples"][0]["settings"]["margin_u"], 300)
        self.assertNotIn("entry", event)

    def test_no_oi_retry_after_consumed_break(self):
        self.feed.interest = lambda symbol, end: {end: 103, end-S.HOUR+F: 100}
        self.step(0, 5, 15, 20)
        self.assertFalse(self.step(25, 30))
        self.assertEqual(self.state["surge"]["oi_missing"], 1)

    def test_ordinary_minutes_only_fetch_closed_sample(self):
        self.step(0, 5, 10, 15, 20, 25)
        start = D+26*M
        def fetch(s, step, end, count):
            self.assertEqual((s, step, end, count), (SYM, M, start+30*M, 30))
            return [bar(start+i*M, 100, 101, 93 if i == 0 else 99, 100) for i in range(30)]
        self.feed.bars = fetch
        self.step(56)
        summary = S.status(self.state)
        self.assertEqual((summary["closed"], summary["pnl_u"], summary["first_30m"]), (1, -75, 0))
        self.assertEqual(self.state["closed"], [])

    def test_cli_switch_and_preserved_ledger_events(self):
        with patch("sys.argv", ["paper", "--surge-watch", "notify"]), patch.object(cli, "run") as run:
            cli.main()
            self.assertEqual(run.call_args.kwargs["surge"], "notify")
        event = self.step(0, 5)[0]
        item = dict(kind="lite", at=D+F, symbol=SYM, observation=dict(side="多"), text="轻量原文")
        self.state["outbox"] = [item, event]
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
            with patch.object(cli, "now_ms", return_value=D+F+3000):
                self.assertTrue(cli.emit(Path(tmp)/"ledger", self.state))
            self.assertIn("同时触发", out.getvalue())
            self.assertNotIn("轻量原文", out.getvalue())
            self.assertEqual([v["kind"] for v in self.state["events"]], ["lite", "surge_early"])
            self.assertEqual(self.state["events"][0]["text"], "轻量原文")
