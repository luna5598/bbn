"""Manual observations share public inputs but do not participate in the A ledger."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, SYM, T, bar, cli, five
import watch_replay


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = Feed()
        self.feed.opened = 98.8
        for n in range(1, 6):
            self.feed.minutes[T+n*M] = bar(T+n*M, 100.2, 100.7, 99.8,
                                           99.9 if n == 5 else 100.2, buy=.4)

    def step(self, *minutes, enabled=True):
        for minute in minutes:
            at = T+minute*M
            self.assertEqual(B.tick(self.state, self.feed, at, clock=lambda: at+2000,
                                    prealerts=False, watch_b=enabled), [])
            self.state = json.loads(json.dumps(self.state))
        return [e["kind"] for e in self.state["outbox"]]

    def test_short_is_an_observation_only_and_default_is_unchanged(self):
        self.assertEqual(self.step(0, 5, 6, 7, enabled=False), [])
        original, calls = self.state, self.feed.calls[:]
        self.state = B.initial()
        self.feed.calls.clear()
        with patch.object(self.feed, "book") as book:
            self.assertEqual(self.step(0, 5, 6, 7, 7, 8), ["watch_b"])
            book.assert_not_called()
        self.assertEqual(calls, self.feed.calls)
        for k in ("positions", "pending", "closed", "skipped", "skip_log", "entry_checks"):
            self.assertEqual(self.state[k], original[k])
        self.assertEqual(self.state["skipped"], {"grade_b": 1})
        event, = self.state["outbox"]
        self.assertEqual((event["at"], event["side"], event["decision_ts"]), (T+7*M, "空", T+6*M))
        self.assertEqual(event["flow_share"], .60)
        self.assertGreater(event["invalidation"], event["reference"])
        self.assertIn("主动卖出 60.0%", event["text"])
        self.assertIn("持仓量", event["text"])
        self.assertNotIn("开仓", event["text"])
        self.assertEqual(B.status(self.state)["total_R"], 0)

    def test_long_waits_for_confirmation_and_reports_reversal(self):
        self.feed.source.update(side="空", kind="downside", change_24h_pct=-15)
        self.feed.fives.update({T-B.FIVE: five(T-B.FIVE, 99, 98.9, .4), T: five(T, 99, 99.8),
                                T+B.FIVE: five(T+B.FIVE, 99.8, 100.9)})
        for n in range(5, 10):
            self.feed.minutes[T+n*M] = bar(T+n*M, 100.2, 101, 99.4, 100.9, buy=.6)
        self.feed.opened = 99.95
        self.assertEqual(self.step(*range(11)), [])
        self.assertEqual(self.step(11), ["watch_b"])
        event, = self.state["outbox"]
        self.assertLess(event["invalidation"], event["reference"])
        self.assertIn("偏多", event["text"])
        self.assertIn("主动买入 60.0%", event["text"])
        self.assertIn("回落", event["text"])
        self.assertFalse(self.state["positions"])

    def test_weak_flow_missing_price_guard_or_excess_risk_stay_silent(self):
        self.step(0, 5, 6)
        pending = json.dumps(self.state)
        for share, opening, reason in ((.401, 98.8, "grade_b"), (None, 98.8, "grade_b"),
                                       (.1, None, "no_timely_open"), (.1, 90, "risk_band")):
            self.state = json.loads(pending)
            self.state["pending"][0]["context"]["buy"] = share
            self.feed.opened = opening
            self.assertEqual(self.step(7), [])
            self.assertEqual(self.state["skipped"], {reason: 1})
        self.state = B.initial()
        with patch.object(B.R, "skip_short", return_value=True):
            self.assertEqual(self.step(0, 5, 6, 7), [])
        self.assertEqual(self.state["skipped"], {"guard": 1})

    def test_cooldown_survives_restart_and_does_not_block_a(self):
        self.step(0, 5, 6)
        order, = self.state["pending"]
        self.assertEqual(self.step(7), ["watch_b"])
        last = self.state["watch_b_last"].copy()
        row = dict(order, grade="B")
        self.assertFalse(list(B.watch_candidates([row], {}, last, T+36*M)))
        self.assertEqual(list(B.watch_candidates([row, row], {}, last, T+37*M)), [row])
        past = self.feed.bars(SYM, M, T+7*M, 5)
        self.state["pending"] = [dict(order, entry_ts=T+8*M, decision_ts=T+7*M, past=past)]
        self.feed.opened = 99.9
        self.assertEqual(self.step(8), ["watch_b", "entry"])
        self.assertIn(SYM, self.state["positions"])

    def test_same_minute_a_takes_priority_over_earlier_b(self):
        self.step(0, 5, 6)
        order, = self.state["pending"]
        self.state["pending"].append(dict(order, order=1, states={str(T): 3.}))
        self.assertEqual(self.step(7), ["entry"])
        self.assertIn("确认线", self.state["outbox"][0]["text"])
        self.assertEqual(self.state["positions"][SYM]["grade"], "A")

    def test_output_counts_and_expiration_preserve_other_events(self):
        self.step(0, 5, 6, 7)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
            path = Path(tmp)/"paper.json"
            event = self.state["outbox"][0].copy()
            with patch.object(cli, "now_ms", return_value=T+7*M+3000):
                self.assertTrue(cli.emit(path, self.state))
            self.assertEqual(B.status(self.state)["watch_b_output"], 1)
            with patch.object(cli, "now_ms", return_value=T+8*M):
                self.state["outbox"] = [event]
                self.assertFalse(cli.emit(path, self.state))
                self.assertEqual(json.loads(path.read_text())["outbox"], [])
                self.assertNotIn(SYM, self.state["watch_b_last"])
                self.state["outbox"] = [event, dict(kind="exit", at=T, text="exit")]
                self.assertTrue(cli.emit(path, self.state))
            self.assertEqual(out.getvalue().count("B 级观察"), 1)
            self.assertIn("exit", out.getvalue())
            self.assertEqual(B.status(self.state)["watch_b_expired"], 2)

    def test_replay_b_has_no_capacity_cost_or_future_outcome_dependency(self):
        def signal(name, offset, grade="B", order=0):
            return dict(symbol=name, entry_ts=T+offset*M, signal_ts=T, grade=grade,
                        route="fade_reclaim", side="多", context={"buy": .65}, order=order)

        b = signal(SYM, 1)
        a = dict(signal(SYM, 2, "A", 1), outcomes={"trail_one": {"minute": 1}})
        other = signal("OTHERUSDT", 2)
        rows = [a, b, signal(SYM, 2), signal(SYM, 3), signal("OTHERUSDT", 2), other]
        self.assertEqual(watch_replay.replay(rows), ([a], [b, other]))
        # Even a B earlier in rank is suppressed by a simultaneous A in the same symbol.
        self.assertEqual(watch_replay.replay([signal(SYM, 2), a]), ([a], []))

    def test_cli_flags_are_independent(self):
        with patch("sys.argv", ["paper", "--no-prealerts", "--watch-b"]), patch.object(cli, "run") as run:
            cli.main()
        self.assertFalse(run.call_args.kwargs["prealerts"])
        self.assertTrue(run.call_args.kwargs["watch_b"])
