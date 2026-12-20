"""Offline checks for the final A/B stdout boundary and replayed outboxes."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, SYM, T, cli
import paper_timing as timing

AT = T+7*M


def short_entry():
    state, feed = B.initial(), Feed()
    quote = dict(time=AT+1000, bid=98.8, ask=98.9)
    with patch.object(feed, "book", return_value=quote) as book:
        for now in (T, T+5*M, T+6*M, AT):
            assert not B.tick(state, feed, now, prealerts=False, clock=lambda: now+2000)
        book.assert_called_once_with(SYM)
    return json.loads(json.dumps(state))


class TimingTests(unittest.TestCase):
    def emit(self, state, delay):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as buf:
            path = Path(tmp)/"paper.json"
            with patch.object(cli, "now_ms", side_effect=[AT+delay, AT+delay+20]):
                self.assertTrue(cli.emit(path, state))
            saved = json.loads(path.read_text())
            self.assertEqual(saved["outbox"], [])
            self.assertEqual(saved["events"][-1]["text"], buf.getvalue().split("\n\n", 1)[1].rstrip())
            return buf.getvalue(), B.status(saved)["entry_timing"]

    def test_short_quote_and_local_intervals(self):
        state = short_entry()
        text, stats = self.emit(state, 3500)
        self.assertIn("买一 98.8", text)
        self.assertIn("顺向偏离 +1.10%", text)
        self.assertIn("≥1%", text)
        self.assertIn("距确认 63.5秒", text)
        self.assertIn("采集 +2.0秒", text)
        self.assertIn("输出 +3.5秒", text)
        self.assertEqual((stats["timed"], stats["p95_ms"]), (1, 3500))
        recent, = stats["recent"]
        self.assertEqual(recent["queue_ms"], 1500)
        self.assertEqual(recent["flushed_ts"], AT+3520)
        self.assertAlmostEqual(recent["directional_pct"], (1-98.8/99.9)*100)

    def test_queue_can_age_a_quote_but_keeps_ledger(self):
        for delay, fresh in [(11000, True), (11001, False), (M, False)]:
            state = short_entry()
            text, stats = self.emit(state, delay)
            self.assertEqual("买一" in text, fresh)
            self.assertEqual("偏离未知" in text, not fresh)
            self.assertEqual(stats["recent"][0]["directional_pct"] is None, not fresh)
            self.assertEqual("已跨首价分钟" in text, delay >= M)
            self.assertEqual(stats["late"], int(delay >= M))
            self.assertIn(SYM, state["positions"])

    def test_missing_disabled_and_clock_rollback(self):
        for ref, delay, expected in [(None, 3000, "unavailable"), (False, 3000, "disabled"),
                                     (True, 1500, "stale")]:
            state = short_entry()
            event = state["outbox"][0]
            if ref is None:
                event["drift"] = None
            elif ref is False:
                event["kind"] = "watch_b"
                del event["drift"]
            text, stats = self.emit(state, delay)
            self.assertIn("偏离未知", text)
            self.assertEqual(stats["recent"][0]["quote_status"], expected)
            self.assertEqual(stats["valid_delays"], int(delay >= 2000))

    def test_side_and_structure_thresholds(self):
        for side, px, stop in [("多", 101, 95), ("空", 99, 105)]:
            row = dict(side=side, opened=100, book=dict(time=AT, ask=px, bid=px))
            self.assertIn("≥1%", timing.quote_text(B.drift(row), stop))
            row["book"].update(ask=stop, bid=stop)
            self.assertIn("结构失效位", timing.quote_text(B.drift(row), stop))

    def test_recovered_legacy_event_cannot_suggest_a_fresh_quote(self):
        state = B.initial()
        state["outbox"] = [dict(symbol=SYM, at=AT, kind="entry",
                                text="A 级开仓\n买一 100 · 较首价 +1.00%\n止损 90")]
        text, stats = self.emit(state, M)
        self.assertIn("旧版队列", text)
        self.assertIn("止损 90", text)
        self.assertNotIn("买一", text)
        self.assertIsNone(stats["p50_ms"])

    def test_print_failure_does_not_duplicate_timing_on_retry(self):
        state = short_entry()
        prior = json.dumps(state)
        with patch.object(cli, "now_ms", return_value=AT+2000), patch("builtins.print", side_effect=OSError):
            with self.assertRaises(OSError):
                cli.emit(None, state)
        self.assertEqual(json.dumps(state), prior)
        self.assertEqual(self.emit(state, 4000)[0].count("距确认"), 1)

    def test_nearest_ranks_exclude_old_history(self):
        state = short_entry()
        self.emit(state, 4000)
        event, = state["events"]
        sample = [dict(event, ready_delay_ms=i, ready_ts=AT+i) for i in range(3000, 3101)]
        stats = timing.timing_status(sample+[dict(kind="exit")])
        self.assertEqual((stats["timed"], stats["p50_ms"], stats["p95_ms"]), (100, 3050, 3095))
        self.assertEqual(len(stats["recent"]), 6)
