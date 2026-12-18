"""Regression and scheduling tests for the opt-in manual retest experiment."""
from contextlib import redirect_stdout
from dataclasses import asdict
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, SYM, T, bar, cli
import extended_retest as X
from risk_guide import RiskGuide


def candle(t, high=102, low=100, close=101, volume=11):
    b = bar(t, 101, high, low, close, volume=volume)
    b[6] = t+B.FIVE-1
    return b


class RetestTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = Feed()
        self.feed.source["change_24h_pct"] = 0
        self.feed.fives = {T: candle(T), T+B.FIVE: candle(T+B.FIVE, 104, 101, 103)}

    def step(self, *offsets, mode="notify"):
        for offset in offsets:
            now = T+offset*M
            errors = B.tick(self.state, self.feed, now, prealerts=False, extended=mode,
                            guide=RiskGuide(), clock=lambda: now+2000)
            self.assertEqual(errors, [])
            self.state = json.loads(json.dumps(self.state, allow_nan=False))
        return B.status(self.state)["extended_retest"]

    def test_bless_and_same_minute_restart(self):
        self.feed.source.update(level=.010367, impulse_quote_per_5m=1311236.3155896666)
        self.feed.fives = {T-B.FIVE: candle(T-B.FIVE, volume=1909394.043565),
                           T: candle(T, .010798, .010313, .010736, 1508167.218889),
                           T+B.FIVE: candle(T+B.FIVE, .0114, .01069, .011321)}
        self.step(0, 5, 5)
        touch, = self.state["outbox"]
        self.assertIn("1.150", touch["text"])
        self.assertIn("-21.01%", touch["text"])
        self.assertIn("0.010798", touch["text"])
        self.assertNotIn("risk_guide", touch)
        report = self.step(10, 10, 15)
        self.assertEqual([r["kind"] for r in self.state["outbox"]], list(X.KINDS))
        self.assertEqual(self.state["outbox"][1]["risk_guide"]["reference"], .011321)
        self.assertEqual((report["selected"], report["confirmed"], report["confirmation_rate"]), (1, 1, 1))
        self.assertFalse(self.state["pending"] or self.state["positions"] or self.state["closed"])
        self.assertEqual(B.status(self.state)["total_R"], 0)

    def test_off_is_inert_and_log_never_sends_or_replays(self):
        self.step(0, 5, 10, mode="off")
        self.assertNotIn("extended_retest", self.state)
        calls = self.feed.calls.copy()
        self.setUp()
        self.step(0, 5, mode="log")
        report = self.step(10)
        self.assertEqual(self.feed.calls, calls)
        self.assertFalse(self.state["outbox"])
        self.assertEqual(report["confirmed"], 1)

    def test_first_touch_band_and_deadline(self):
        source = self.feed.source
        grid = {T-B.FIVE: candle(T-B.FIVE), T+B.FIVE: candle(T+B.FIVE)}
        for volume, expected in [(9.99, False), (10, True), (11.99, True), (12, False)]:
            grid[T] = candle(T, volume=volume)
            self.assertEqual(bool(X.first_touch(source, grid, T+B.FIVE)), expected)
        grid[T] = candle(T, volume=9)
        self.assertIsNone(X.first_touch(source, grid, T+2*B.FIVE))
        grid[T] = candle(T, close=100)
        self.assertIsNone(X.first_touch(source, grid, T+2*B.FIVE))
        self.assertIsNone(X.first_touch(source, {}, T+B.WAIT))

    def test_panel_eligibility_at_both_stages(self):
        self.assertFalse(X.eligible({"atr": {}, "rising": {}}, SYM))
        rising = {str(i): i < 10 for i in range(25)}
        rising[SYM] = True
        panel = dict(atr={SYM: 1}, rising=rising)
        self.assertTrue(X.eligible(panel, SYM))
        rising["10"] = True
        self.assertFalse(X.eligible(panel, SYM))
        self.step(0, 5)
        self.state["panels"][str(T)] = panel
        self.assertEqual(self.step(10)["ineligible"], 1)
        self.assertEqual(len(self.state["outbox"]), 1)

    def test_close_equal_to_level_invalidates_even_after_outage(self):
        self.feed.fives[T+B.FIVE] = candle(T+B.FIVE, 105, 99, 100)
        self.feed.fives[T+2*B.FIVE] = candle(T+2*B.FIVE, 105, 101, 104)
        self.assertEqual(self.step(0, 5, 15)["invalidated"], 1)
        self.assertEqual(len(self.state["outbox"]), 1)

    def test_stale_confirm_not_replaced(self):
        self.assertEqual(self.step(0, 5, 15)["missed"], 1)
        self.assertEqual(len(self.state["outbox"]), 1)

    def test_high_equality_waits_and_last_close_can_confirm(self):
        self.feed.fives[T+B.FIVE] = candle(T+B.FIVE, 104, 101, 102)
        self.assertEqual(self.step(0, 5, 10, 15, 20, 25)["waiting"], 1)
        self.feed.fives[T+25*M] = candle(T+25*M, 105, 101, 104)
        self.assertEqual(self.step(30)["confirmed"], 1)
        self.assertFalse(self.state["queue"])

    def test_missing_final_scan_is_not_a_measured_expiry(self):
        self.assertEqual(self.step(0, 5, 45)["missed"], 1)

    def test_expiry_and_disable(self):
        self.feed.fives.pop(T+B.FIVE)
        self.assertEqual(self.step(0, 5, 15, 30)["expired"], 1)
        self.setUp()
        self.step(0, 5)
        self.assertEqual(self.step(10, mode="off")["disabled"], 1)
        self.assertEqual(self.step(15)["confirmed"], 0)

    def test_output_expiry_and_mode_change_cancel_followup(self):
        for delay, mode, field in [(M, "notify", "stale_output"), (1, "log", "suppressed")]:
            self.setUp()
            self.step(0, 5)
            with tempfile.TemporaryDirectory() as d, patch.object(cli, "now_ms", return_value=T+5*M+delay):
                self.assertFalse(cli.emit(Path(d)/"state", self.state, extended=mode))
            self.assertEqual(self.step(10)[field], 1)
            self.assertFalse(self.state["outbox"])

    def test_cli_option_and_manual_output(self):
        with patch("sys.argv", ["paper", "--extended-retest", "notify"]), patch.object(cli, "run") as run:
            cli.main()
            self.assertEqual(run.call_args.kwargs["extended"], "notify")
        self.step(0, 5)
        with tempfile.TemporaryDirectory() as d, patch.object(cli, "now_ms", return_value=T+5*M+1):
            with redirect_stdout(StringIO()) as buf:
                self.assertTrue(cli.emit(Path(d)/"state", self.state))
            self.assertIn("人工观察", buf.getvalue())
            self.assertEqual(len(self.state["events"]), 1)

    def test_measurements_run_only_after_close_on_quiet_ticks(self):
        self.step(0, 5, 10, 15, 20)
        self.assertEqual(self.step(25)["touch"]["measured_15m"], 0)  # outbox takes priority
        self.state["outbox"].clear()
        report = self.step(30)
        self.assertEqual((report["touch"]["measured_15m"], report["confirm"]["measured_15m"]), (1, 0))
        self.assertEqual(self.step(45)["confirm"]["measured_15m"], 1)
        report = self.step(375, 390)
        self.assertEqual(report["touch"]["completed"], 1)
        self.assertEqual(report["confirm"]["completed"], 1)
        self.assertFalse(self.state["closed"])

    def test_missing_data_is_never_a_zero_profit_sample(self):
        self.step(0, 5, 10, mode="log")
        with patch.object(self.feed, "bars", return_value=[]):
            report = self.step(45, 60, 75, mode="log")
        self.assertEqual(report["touch"]["unresolved"], 1)
        self.assertIsNone(report["touch"]["mean_manual_u"])
        self.assertIn("Incomplete", report["last_error"]["message"])


class MeasurementTests(unittest.TestCase):
    def measure(self, *bars):
        return X.measure(dict(at=T, settings=asdict(RiskGuide())), list(bars))

    def test_close_arms_next_minute_and_gap_uses_open(self):
        first = bar(T+M, 100, 109, 97, 108)
        out = self.measure(first, bar(T+2*M, 105, 105, 103, 104))
        self.assertEqual((out["race"], out["manual_u"], out["held"]), ("both", 50, 2))
        self.assertEqual(self.measure(first, bar(T+2*M, 103, 103, 99, 100))["manual_u"], 37.5)
        self.assertEqual(self.measure(bar(T+M, 100, 109, 94, 108))["manual_u"], -75)

    def test_cost_trigger_and_empty_open(self):
        first = bar(T+M, 100, 103, 99, 102)
        out = self.measure(first, bar(T+2*M))
        self.assertEqual((out["race"], out["manual_u"]), ("up", 0))
        with self.assertRaises(ValueError):
            self.measure(bar(T+M, volume=0))
