"""Closed-bar observations, scheduling and crash recovery without real orders."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, T, SYM, bar, cli
import continuation_watch as C
import manual_outcomes as O
from risk_guide import RiskGuide


class StrongFeed(Feed):
    def __init__(self):
        super().__init__()
        self.source.update(close=101., change_24h_pct=0)
        for i in range(10):
            t = T+i*M
            self.minutes[t] = (bar(t, 101, 101.2, 100.6, 100.9, volume=1) if i < 5 else
                               bar(t, 100.9, 101.6, 100.8, 101.4, volume=1.6))

    def market(self, at):
        p = super().market(at)
        p["rising"] = {str(i): i < 15 for i in range(25)}
        return p


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.f = StrongFeed()
        self.st = B.initial()

    def step(self, *minutes, mode="notify"):
        for i in minutes:
            at = T+i*M
            errors = B.tick(self.st, self.f, at, prealerts=False, continuation=mode,
                            clock=lambda: at+2000, guide=RiskGuide())
            self.assertEqual(errors, [])
            self.st = json.loads(json.dumps(self.st))
        out, self.st["outbox"] = self.st["outbox"], []
        return out

    def test_frozen_breadth_excludes_self_and_needs_liquid_long(self):
        p = self.f.market(T)
        seed = lambda: C.seed(self.f.source, p)
        p["rising"][SYM] = False
        self.assertTrue(seed())
        p["rising"][SYM] = True
        p["rising"]["0"] = False
        self.assertIsNone(seed())
        p["rising"] = {i: True for i in range(23)}
        self.assertIsNone(seed())
        p["rising"][23] = True
        self.f.source["side"] = "空"
        self.assertIsNone(seed())
        self.f.source["side"] = "多"
        p["atr"].clear()
        self.assertIsNone(seed())

    def test_restart_and_independent_notifications(self):
        self.assertEqual(self.step(0, 5), [])
        self.assertTrue(B.due(self.st, T+6*M, prealerts=False, continuation="notify"))
        self.st["panels"][str(T)]["rising"] = {}
        early, = self.step(6, 6)
        self.assertEqual(early["kind"], C.KINDS[0])
        self.assertIn("北京时间", early["text"])
        self.assertNotIn("risk_guide", early)
        self.assertFalse(C.due(self.st, T+7*M))
        confirm, = self.step(10, 10)
        self.assertEqual(confirm["kind"], C.KINDS[1])
        self.assertIn("4 分钟", confirm["text"])
        self.assertEqual(confirm["risk_guide"]["reference"], 101.4)
        self.assertFalse(self.st["positions"] or self.st["pending"])
        self.assertEqual(B.status(self.st)["continuation_watch"]["active"], 0)

    def test_same_minute_one_output_two_paths(self):
        for i in range(5, 9):
            self.f.minutes[T+i*M][4] = 101.2
        msg, = self.step(0, 5, 6, 7, 8, 9, 10)
        self.assertEqual(msg["kind"], C.KINDS[1])
        self.assertIn("1 分钟成交额", msg["text"])
        info = C.status(self.st)
        self.assertEqual((info["early"]["n"], info["confirm"]["n"]), (1, 1))

    def test_first_low_volume_cross_consumes_only_its_clock(self):
        self.f.minutes[T+5*M][7] = 1.1
        self.assertEqual(self.step(0, 5, 6, 7), [])
        self.assertEqual([e["kind"] for e in self.step(10)], [C.KINDS[1]])
        self.assertEqual(C.status(self.st)["early"]["n"], 0)

    def test_flat_setup_and_exact_thresholds(self):
        w = C.seed(self.f.source, self.f.market(T))
        for i in range(10):
            self.assertFalse(C.advance(w, bar(T+i*M, 101, 101.4, 100.9, 101.1+i*.01, volume=1.5)))
        self.assertEqual((w["setup"], w["pause"]), ("flat", T+10*M))
        self.assertEqual(C.advance(w, bar(T+10*M, 101.3, 102, 101, 101.6, volume=2.25)), {"early": 1.5})

    def test_touch_excessive_pullback_or_zero_quote_preempts_break(self):
        for low, volume, atr in [(100., 3, 2), (100.3, 3, .6), (100.8, 0, 2)]:
            w = C.seed(self.f.source, self.f.market(T))
            for i in range(5):
                C.advance(w, self.f.minutes[T+i*M])
            w["atr"] = atr
            self.assertFalse(C.advance(w, bar(T+5*M, 101, 102, low, 101.5, volume=volume)))
            self.assertEqual(w["end"], "invalidated")

    def test_last_close_inclusive_and_no_extension(self):
        w = C.seed(self.f.source, self.f.market(T))
        for i in range(29):
            C.advance(w, bar(T+i*M, 101, 101.2, 100.9, 101, volume=1))
        hits = C.advance(w, bar(T+29*M, 101, 102, 101, 101.5, volume=3.5))
        self.assertEqual(hits, {"early": 3.5, "confirm": 1.5})
        with self.assertRaises(ValueError):
            C.advance(w, bar(T+30*M))

    def test_off_has_no_extra_reads_and_log_never_notifies(self):
        self.step(0, 5, 6, mode="off")
        self.assertNotIn("continuation", self.st)
        self.assertFalse(any(t[0] == M for t in self.f.calls))
        self.st = B.initial()
        self.assertEqual(self.step(0, 5, 6, mode="log"), [])
        self.assertEqual(C.status(self.st)["early"]["n"], 1)
        self.assertEqual(self.step(10, mode="off"), [])
        self.assertEqual(C.status(self.st)["recent"][0]["result"], "disabled")
        self.assertFalse(C.due(self.st, T+15*M))

    def test_busy_missed_pause_recovers_but_never_sends_old_hit(self):
        self.step(0)
        self.st["outbox"] = [{"kind": "entry"}]
        self.assertEqual(self.step(5), [{"kind": "entry"}])
        self.assertTrue(C.due(self.st, T+6*M))
        self.assertEqual(self.step(7), [])
        self.assertEqual(C.status(self.st)["missed_early"], 1)
        self.assertEqual(self.step(10)[0]["kind"], C.KINDS[1])

    def test_incomplete_data_retried_without_partial_consumption(self):
        self.step(0)
        with patch.object(self.f, "bars", return_value=[]):
            C.tick(self.st, self.f, T+5*M, lambda: T+5*M, "notify", None, None, True)
        self.assertEqual(C.status(self.st)["failures"], 1)
        self.assertEqual(self.step(6)[0]["kind"], C.KINDS[0])

    def test_reference_read_shared_and_only_on_quiet_ticks(self):
        self.step(0, 5, 6, 10, mode="log")
        at = T+26*M
        self.st["extended_retest"] = dict(mode="log", rows={"r": dict(symbol=SYM, touch=dict(at=T, settings={}))})
        self.f.calls.clear()
        O.settle_one(self.st, self.f, at, lambda: at)
        self.assertEqual(len(self.f.calls), 1)
        self.assertEqual(C.status(self.st)["early"]["measured_15m"], 0)
        O.settle_one(self.st, self.f, at+M, lambda: at+M)
        self.assertEqual(C.status(self.st)["early"]["measured_15m"], 1)
        self.assertEqual(C.status(self.st)["confirm"]["measured_15m"], 0)

    def test_recovered_observation_expiration_and_log_mode(self):
        self.st["outbox"] = self.step(0, 5, 6)
        item, = self.st["outbox"]
        with tempfile.TemporaryDirectory() as d:
            for mode, delay in [("log", 1), ("notify", M)]:
                self.st["outbox"] = [item]
                with patch.object(cli, "now_ms", return_value=item["at"]+delay):
                    self.assertFalse(cli.emit(Path(d)/"state", self.st, continuation=mode))
                self.assertFalse(self.st["outbox"])
        info = C.status(self.st)
        self.assertEqual((info["suppressed"], info["stale_output"]), (1, 1))


class RecoveryTests(unittest.TestCase):
    def test_restart_honors_disabled_flags_without_hiding_paper_trades(self):
        st = B.initial()
        st.update(last=T, watch_b_last={SYM: T}, outbox=[
            dict(kind=k, at=T, symbol=SYM, text=k) for k in ("watch_b", "lite", "warning", "entry", "exit")])
        with tempfile.TemporaryDirectory() as d, patch.object(cli, "now_ms", return_value=T+1000):
            with redirect_stdout(StringIO()):
                cli.process(Path(d)/"state", st, T, False, False, Path(d), "log")
        self.assertEqual([e["kind"] for e in st["events"]], ["entry", "exit"])
        self.assertNotIn(SYM, st["watch_b_last"])
        self.assertEqual(B.status(st)["watch_b_suppressed"], 1)
        self.assertEqual(B.status(st)["lite_radar"]["suppressed"], 1)

    def test_gap_determines_first_touch_only_if_open_outside_thresholds(self):
        for op, race in [(102, "up"), (98, "down"), (100, "both")]:
            result = O.measure(dict(at=T, settings={}), [bar(T+M), bar(T+2*M, op, 104, 97, 99)])
            self.assertEqual(result["race"], race)
