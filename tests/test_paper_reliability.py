"""Regressions for partial market failures, duplicate schedulers and paper state upgrades."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from tests.test_paper_runner import B, P, Feed, SYM, T, M, bar, cli


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.feed, self.state = Feed(), B.initial()
        self.step(0, 5)

    def step(self, *minutes):
        errors = []
        for minute in minutes:
            at = T+minute*M
            errors.extend(B.tick(self.state, self.feed, at, clock=lambda: at+2000, prealerts=False))
            self.state = json.loads(json.dumps(self.state))
        return errors

    def test_interest_timeout_recovers_before_consuming_route(self):
        calls = []

        def interest(symbol, end):
            self.assertNotIn("fade_loss", self.state["queue"][0]["done"])
            calls.append((symbol, end))
            if len(calls) == 1:
                raise TimeoutError()
            if len(calls) == 2:
                return {end: 1}
            return {end: 1, end-P.H: 1}

        with patch.object(self.feed, "interest", side_effect=interest), patch.object(B.time, "sleep"):
            self.assertEqual(self.step(6, 6, 7), [])
        self.assertEqual(calls, [(SYM, T)]*3)
        self.assertEqual([r["kind"] for r in self.state["outbox"]], ["entry"])
        self.assertEqual(self.state["positions"][SYM]["decision_ts"], T+6*M)
        self.assertEqual(self.state["skipped"], {})

    def test_permanent_timeout_is_audited_once_across_ticks(self):
        with patch.object(self.feed, "interest", side_effect=TimeoutError()) as fetch, patch.object(B.time, "sleep"):
            self.assertTrue(self.step(6))
            self.assertNotIn("fade_loss", self.state["queue"][0]["done"])
            self.assertFalse(self.step(6, 7, 10, 30))
            self.assertEqual(fetch.call_count, 3)
        self.assertFalse(self.state["pending"] or self.state["positions"])
        self.assertEqual(self.state["skipped"], {"oi_error": 1})
        item, = B.status(self.state)["recent_skips"]
        self.assertEqual((item["symbol"], item["at"], item["reason"], item["detail"]),
                         (SYM, T+6*M, "oi_error", "TimeoutError"))

    def test_interest_429_and_too_late_responses_are_never_used(self):
        limited = HTTPError(P.OI_URL, 429, "limited", {}, None)
        with patch.object(self.feed, "interest", side_effect=limited) as fetch:
            self.assertTrue(self.step(6))
            fetch.assert_called_once()
        at = T+6*M
        now = [at+M-200]

        def slow(symbol, end):
            now[0] += 250
            return {end: 1, end-P.H: 1}

        with patch.object(self.feed, "interest", side_effect=slow):
            with self.assertRaises(TimeoutError):
                B.interest_at(self.feed, SYM, at, lambda: now[0])

    def test_revised_open_keeps_fill_and_stop_releases_slot(self):
        self.step(6, 7)
        pos = self.state["positions"][SYM]
        original = pos["opened"], pos["risk"]
        revised = bar(T+7*M, 99.91, 100.3, 98.3, 98.5)
        self.feed.minutes[T+7*M] = revised
        self.feed.minutes[T+8*M] = bar(T+8*M, 98.5, 100, 98.3, 99.95)
        self.assertFalse(self.step(8))
        self.assertEqual(B.status(self.state)["revised_opens"], [SYM])
        self.assertEqual(self.state["positions"][SYM]["stop"], 0)
        self.assertFalse(self.step(9, 9))
        self.assertFalse(self.state["positions"])
        closed, = self.state["closed"]
        self.assertEqual((closed["opened"], closed["risk"]), original)
        self.assertEqual(closed["opening_revision"]["reported"], 99.91)
        self.assertEqual(revised[1], 99.91)
        self.assertEqual(closed["outcome"]["reason"], "cost")

    def test_revised_open_can_expire_normally_after_six_hours(self):
        self.step(6, 7)
        self.feed.minutes[T+7*M] = bar(T+7*M, 99.91, 100.2, 99.7, 100)
        self.assertFalse(self.step(367))
        self.assertFalse(self.state["positions"])
        self.assertEqual(self.state["closed"][0]["outcome"]["reason"], "hold")

    def test_expired_missing_data_frees_slot_without_fabricating_pnl(self):
        self.step(6, 7)
        with patch.object(self.feed, "bars", side_effect=OSError("unavailable")):
            self.assertTrue(self.step(366))
            self.assertIn(SYM, self.state["positions"])
            self.assertTrue(self.step(367))
            self.assertFalse(self.step(368))
        self.assertFalse(self.state["positions"] or self.state["closed"])
        self.assertEqual(B.status(self.state)["unresolved"], [SYM])
        self.assertIsNone(B.status(self.state)["mean_R"])
        self.assertEqual([r["kind"] for r in self.state["outbox"]], ["entry", "unresolved"])

    def test_rejections_have_symbol_time_and_reason_before_entry(self):
        with patch.object(B.R, "skip_short", return_value=True):
            self.step(6)
        item, = self.state["skip_log"]
        self.assertEqual((item["symbol"], item["reason"], item["at"], item["route"]),
                         (SYM, "guard", T+6*M, "fade_loss"))
        self.assertEqual(item["time_jst"], B.stamp(T+6*M))
        self.assertFalse(self.state["pending"])

    def test_expiration_and_missed_confirmation_are_distinct(self):
        self.step(7, 30)
        self.assertEqual([e["reason"] for e in self.state["skip_log"]], ["missed_confirmation"])
        self.state = B.initial()
        self.step(0, 31)
        self.assertEqual(self.state["skip_log"][-1]["reason"], "expired")
        self.assertEqual(B.status(self.state)["expired_candidates"], 1)

    def test_late_scan_and_entry_stage_skips_are_logged(self):
        at = T+6*M
        B.tick(self.state, self.feed, at, clock=lambda: at+M, prealerts=False)
        self.assertEqual(self.state["skip_log"][0]["reason"], "late_scan")
        self.state = B.initial()
        self.feed.opened = None
        self.step(0, 5, 6, 7)
        item, = self.state["skip_log"]
        self.assertEqual((item["at"], item["symbol"], item["reason"]), (T+7*M, SYM, "no_timely_open"))

    def test_ten_second_limit_includes_http_and_backoff(self):
        self.assertEqual(P.OPEN_WINDOW_MS, 10_000)
        feed = P.PublicFeed()
        clock = [T+2000]

        def get(*args, **kw):
            if kw["limit"] == 1:
                clock[0] += 6000
                return []
            self.assertEqual(kw["timeout"], 3)
            clock[0] += 3000
            return [bar(T)]

        with patch.object(P, "now_ms", side_effect=lambda: clock[0]), \
                patch.object(P.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0]+s*1000)), \
                patch.object(feed, "get", side_effect=get):
            self.assertIsNone(feed.opening(SYM, T))
        self.assertEqual(feed.opening_checks[SYM, T]["attempts"][-1]["result"], "deadline")

    def test_socket_stall_cannot_hold_caller_past_timeout(self):
        release = threading.Event()
        try:
            with self.assertRaises(TimeoutError):
                P.bounded_call(.025, release.wait, 2)
        finally:
            release.set()


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.one, self.two = self.root/"a", self.root/"b"
        self.at = T+2000
        self.feed = Feed()
        for mock in (patch.object(cli, "now_ms", side_effect=lambda: self.at),
                     patch.object(cli, "scheduler_root", return_value=self.root),
                     patch.object(cli, "PublicFeed", return_value=self.feed),
                     patch.object(cli, "configure_proxy"),
                     patch.object(cli, "tick", side_effect=lambda s, f, t, **kw:
                                  B.tick(s, f, t, clock=lambda: self.at, **kw))):
            mock.start()
            self.addCleanup(mock.stop)

    def call(self, folder, **kwargs):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.run(folder, prealerts=False, **kwargs)
        return code or 0, out.getvalue(), err.getvalue()

    def test_overlap_different_directories_and_timer_order_reversal(self):
        with cli.try_lock(self.root/"alpha-paper-scheduler.lock") as locked:
            self.assertTrue(locked)
            self.call(self.two)
            self.assertFalse(self.feed.calls)
        self.call(self.one)
        self.call(self.one)
        self.call(self.two)
        self.assertEqual(self.feed.calls, [("panel", T)])
        for offset in range(1, 8):
            self.at = T+offset*M+2000
            self.assertEqual(self.call(self.two), (0, "", ""))
            result = self.call(self.one)
        self.assertIn("A 级开仓", result[1])
        self.assertFalse((self.two/"paper.json").exists())
        self.assertEqual(self.call(self.one), (0, "", ""))
        status = json.loads(self.call(self.two, report=True)[1])
        self.assertEqual(status["scheduler"]["directory"], str(self.one))
        self.assertEqual(status["scheduler"]["suppressed_directory"], str(self.two))
        self.at += 3*M
        self.call(self.two)
        self.assertTrue((self.two/"paper.json").exists())

    def test_isolated_smoke_check_has_no_production_side_effect(self):
        self.call(self.one, isolated=True)
        self.assertFalse((self.root/"alpha-paper-scheduler.json").exists())
        self.call(self.two)
        self.assertEqual(len(self.feed.calls), 2)

    def test_partial_failure_retains_successful_delivery_and_reports_error(self):
        for minute in (0, 5, 6):
            self.at = T+minute*M+2000
            self.call(self.one)
        path = self.one/"paper.json"
        state = json.loads(path.read_text())
        state["positions"]["OTHERUSDT"] = dict(symbol="OTHERUSDT", entry_ts=T+M, opened=1)
        cli.save(path, state)
        self.at += M
        with patch.object(self.feed, "bars", side_effect=TimeoutError("OHLC timeout")):
            code, text, stderr = self.call(self.one)
            self.assertEqual(code, 0)
            self.assertEqual(text.count("A 级开仓"), 1)
            self.assertIn("OTHERUSDT", stderr)
            self.assertEqual(self.call(self.one), (0, "", ""))
        report = json.loads(self.call(self.one, report=True)[1])
        self.assertEqual(report["output_events"], 1)
        self.assertTrue(report["errors"])
        self.assertEqual(report["queued_events"], 0)

    def test_error_only_run_still_fails_but_recovered_output_succeeds(self):
        with patch.object(self.feed, "market", side_effect=OSError("offline")):
            self.assertEqual(self.call(self.one)[0], 1)
            self.at += 5*M
            path = self.one/"paper.json"
            state = json.loads(path.read_text())
            state["outbox"] = [dict(at=T, symbol=SYM, text="recovered", kind="entry")]
            cli.save(path, state)
            code, text, err = self.call(self.one)
            self.assertEqual(code, 0)
            self.assertIn("recovered", text)
            self.assertIn("offline", err)

    def test_skip_log_upgrade_read_only_and_retention(self):
        self.one.mkdir()
        state = B.initial()
        state["skipped"] = {"guard": 4}
        cli.save(self.one/"paper.json", state)
        self.assertEqual(self.call(self.one, skips=True), (0, "", ""))
        for n in range(B.SKIP_HISTORY+1):
            B.skip(state, "guard", self.feed.source, T+n*M)
        cli.save(self.one/"paper.json", state)
        rows = list(map(json.loads, self.call(self.one, skips=True)[1].splitlines()))
        self.assertEqual(len(rows), B.SKIP_HISTORY)
        self.assertEqual(rows[0]["at"], T+M)
        self.assertEqual(rows[-1]["symbol"], SYM)
        report = json.loads(self.call(self.one, report=True)[1])
        self.assertEqual(report["skipped"]["guard"], B.SKIP_HISTORY+5)
        self.assertEqual(report["recent_skips"], rows[-10:])
        self.assertFalse(self.feed.calls)
        self.assertFalse((self.root/"alpha-paper-scheduler.json").exists())
