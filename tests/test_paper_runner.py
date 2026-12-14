"""Deterministic minute scheduling, paper positions and public-data boundaries."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import hermes_bn_paper as cli
import paper_feed as P
import paper_runner as B
from tests.test_first_move import M, T, bar

SYM = "BTCUSDT"


def five(t, op=101., close=101.2, buy=.6):
    b = bar(t, op=op, close=close, high=max(op, close)+.1, low=min(op, close)-.1, buy=buy)
    b[6] = t+B.FIVE-1
    return b


class Feed:
    retry_after = 0

    def __init__(self):
        self.source = dict(symbol=SYM, side="多", kind="radar", level=100., order=0, signal_ts=T,
                           change_24h_pct=15, impulse_quote_per_5m=10)
        self.fives = {T: five(T, 101.2, 100.2, .4)}
        self.minutes = {T+5*M: bar(T+5*M, 100.2, 100.3, 99.8, 99.9, buy=.35)}
        self.calls = []
        self.opened = 99.9

    def market(self, at):
        self.calls.append(("panel", at))
        return dict(at=at, count=30, sources=[self.source] if at == T else [],
                    atr={SYM: 2.}, rising={str(i): False for i in range(30)})

    def bars(self, symbol, step, end, count):
        self.calls.append((step, end))
        times = range(end-count*step, end, step)
        if step == B.FIVE:
            return [self.fives.get(t, five(t)) for t in times]
        return [self.minutes.get(t, bar(t, 100.2, 100.7, 100.1, 100.2)) for t in times]

    def interest(self, symbol, at):
        self.calls.append(("oi", at))
        return {at: 1., at-P.H: 1.}

    def opening(self, symbol, at):
        self.calls.append(("opening", at))
        return self.opened

    def book(self, symbol):
        raise ValueError("Stale quote")


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = Feed()

    def step(self, *minutes, early=False):
        for offset in minutes:
            now = T+offset*M
            errors = B.tick(self.state, self.feed, now, prealerts=early, clock=lambda: now+2000)
            self.assertEqual(errors, [])
            self.state = json.loads(json.dumps(self.state))
        return [e["kind"] for e in self.state["outbox"]]

    def test_short_confirms_on_first_closed_minute_and_enters_next(self):
        self.step(0, 0, 1, 2, 3, 4, 5, 5)
        self.assertEqual(self.feed.calls, [("panel", T), (B.FIVE, T+5*M)])
        self.assertEqual(self.step(6), [])
        self.assertEqual(self.feed.calls[-1], ("oi", T))
        self.assertEqual(self.state["pending"][0]["entry_ts"], T+7*M)
        self.assertEqual(self.step(7, 7), ["entry"])
        pos = self.state["positions"][SYM]
        self.assertEqual((pos["grade"], pos["side"], pos["lag_ms"]), ("A", "空", 2000))
        self.assertIsNone(pos["book"])
        self.assertAlmostEqual(pos["risk"], 1.3)

    def test_long_waits_for_five_minute_confirmation_in_quiet_mode(self):
        self.feed.source.update(side="空", kind="downside", change_24h_pct=-15)
        self.feed.fives.update({T-B.FIVE: five(T-B.FIVE, 99, 98.9, .4), T: five(T, 99, 99.8),
                                T+B.FIVE: five(T+B.FIVE, 99.8, 100.9)})
        self.feed.minutes[T+9*M] = bar(T+9*M, 100.2, 101, 100, 100.9)
        self.feed.opened = 100.9
        self.step(*range(10))
        self.assertEqual(self.feed.calls, [("panel", T), (B.FIVE, T+5*M)])
        self.assertEqual(self.step(10, 11), ["entry"])
        self.assertEqual(self.state["positions"][SYM]["side"], "多")

    def test_warning_is_optional_and_never_opens_a_position(self):
        self.feed.minutes[T+5*M] = bar(T+5*M, 100.2, 100.3, 100, 100, buy=.35)
        self.assertEqual(self.step(0, 5, 6, 7, early=True), ["warning"])
        self.assertFalse(self.state["pending"])
        self.assertFalse(self.state["positions"])

    def test_skips_missed_and_empty_opens_without_backfilling(self):
        self.assertEqual(self.step(0, 5, 6, 8), [])
        self.assertEqual(self.state["skipped"], {"late": 1})
        self.assertFalse(any(k == "opening" for k, _ in self.feed.calls))
        self.state = B.initial()
        self.feed.opened = None
        self.assertEqual(self.step(0, 5, 6, 7, 8), [])
        self.assertEqual(self.state["skipped"], {"no_timely_open": 1})

    def test_missed_confirm_and_context_or_grade_rejections(self):
        self.step(0, 5, 7, 8)
        self.assertEqual(self.state["skipped"], {"missed_confirmation": 1})
        self.state = B.initial()
        with patch.object(self.feed, "interest", return_value={}):
            self.assertEqual(self.step(0, 5, 6, 7), [])
        self.assertEqual(self.state["skipped"], {"missing_context": 1})
        self.state = B.initial()
        self.feed.opened = 98.8
        self.assertEqual(self.step(0, 5, 6, 7), [])
        self.assertEqual(self.state["skipped"], {"grade_b": 1})

    def test_trail_and_recovery_after_interruption(self):
        self.step(0, 5, 6, 7)
        self.feed.minutes.update({
            T+7*M: bar(T+7*M, 99.9, 100.2, 98.3, 98.5),
            T+8*M: bar(T+8*M, 98.5, 98.6, 97.6, 97.8),
            T+9*M: bar(T+9*M, 97.8, 98.1, 97.6, 98),
            T+10*M: bar(T+10*M, 98, 99.4, 97.8, 99.3),
        })
        self.assertEqual(self.step(8), ["entry", "stop"])
        self.assertEqual(self.state["positions"][SYM]["stop"], 0)
        self.assertEqual(self.step(9, 10), ["entry", "stop", "stop"])
        self.assertEqual(self.state["positions"][SYM]["stop"], .5)
        self.assertEqual(self.step(13, 13), ["entry", "stop", "stop", "exit"])
        self.assertEqual(self.state["outbox"][-1]["at"], T+11*M)
        self.assertEqual(B.status(self.state)["total_R"], .5)
        self.assertFalse(self.state["positions"])

    def test_failed_panel_is_not_repeated_each_minute(self):
        with patch.object(self.feed, "market", side_effect=OSError("offline")) as scan:
            for minute in range(15):
                errors = B.tick(self.state, self.feed, T+minute*M)
                self.assertEqual(bool(errors), minute in (0, 5))
            self.assertEqual(scan.call_count, 2)
        self.step(15, 16)
        self.assertEqual(self.feed.calls, [("panel", T+15*M)])
        self.assertFalse(B.status(self.state)["errors"])

    def test_lockout_and_expiry(self):
        self.step(0)
        self.state["retry_after"] = T+31*M
        self.step(15, 30, 31)
        self.assertFalse(self.state["queue"])
        self.assertEqual(self.feed.calls, [("panel", T), ("panel", T+30*M)])


class DataTests(unittest.TestCase):
    def test_opening_reads_only_the_scheduled_first_trade(self):
        feed = P.PublicFeed()
        row = [T, "100.1", None, None, None, None, T+M-1, "5"]
        with patch.object(feed, "get", return_value=[row]):
            self.assertEqual(feed.opening(SYM, T), 100.1)
            row[7] = "0"
            self.assertIsNone(feed.opening(SYM, T))
            with self.assertRaises(ValueError):
                feed.opening(SYM, T+M)

    def test_rate_limit_stops_new_requests(self):
        feed = P.PublicFeed()
        with patch.object(P, "now_ms", return_value=T):
            feed.limited(429, {"Retry-After": "180"})
        self.assertEqual(feed.retry_after, T+3*M)
        with self.assertRaises(OSError):
            feed.get(P.API)

    def test_saved_outbox_survives_interruption_and_status_is_local(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "PublicFeed") as connect:
            folder = Path(tmp)
            path = folder/"paper.json"
            state = dict(B.initial(), last=T, outbox=[dict(at=T, kind="warning", symbol=SYM, text="观察")])
            cli.save(path, state)
            stream = StringIO()
            with redirect_stdout(stream):
                cli.run(folder, report=True)
            self.assertEqual(json.loads(stream.getvalue())["closed"], 0)
            stream = StringIO()
            with redirect_stdout(stream), patch.object(cli, "now_ms", return_value=T+2000):
                cli.run(folder)
                cli.run(folder)
            self.assertEqual(stream.getvalue().count("观察"), 1)
            self.assertEqual(json.loads(path.read_text())["events"][0]["ready_delay_ms"], 2000)
            connect.assert_not_called()
