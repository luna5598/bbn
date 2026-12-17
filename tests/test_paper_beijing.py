"""Calendar migration, directional quote snapshots and opt-in paper risk limits."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, SYM, T, bar, cli
from beijing import day_number, midnight
from risk_guide import RiskCap, RiskGuide


class CalendarTests(unittest.TestCase):
    def test_midnight_and_migration_keep_trades_and_recount_quota(self):
        day = midnight(T)
        self.assertEqual(day, T-480*M)
        self.assertEqual(B.stamp(day-1, seconds=True), "09-01 23:59:59")
        self.assertEqual(B.stamp(day), "09-02 00:00")
        state = B.initial()
        del state["timezone"]
        last = day+23*60*M+5*M
        state.update(last=last, positions={SYM: dict(risk=1.23)}, events=[dict(kind="lite", text="old")],
                     skip_log=[dict(at=day, time_jst="old")],
                     entry_checks=[dict(entry_ts=day, scheduled_jst="old")],
                     restart=dict(day=last-5*M, quarter=last-5*M, pool={SYM: {}},
                                  recent=[dict(symbol=SYM, at=last)], selected=2),
                     lite=dict(day=day_number(last)+1, count=1, last={SYM: last},
                               recent=[dict(at=t) for t in (day-M, day+M, last)]))
        B.migrate_calendar(state)
        self.assertEqual(state["positions"][SYM]["risk"], 1.23)
        self.assertEqual(state["events"][0]["text"], "old")
        self.assertEqual(state["skip_log"], [dict(at=day, time_bjt="09-02 00:00")])
        self.assertEqual(state["entry_checks"], [dict(entry_ts=day, scheduled_bjt="09-02 00:00")])
        self.assertEqual(state["lite"]["count"], 2)
        self.assertEqual(state["lite"]["last"], {SYM: last})
        self.assertEqual(state["restart"]["seen"], [SYM])
        self.assertFalse(state["restart"]["pool"])
        self.assertFalse(B.W.due(state, last+5*M))
        before = json.dumps(state)
        B.migrate_calendar(state)
        self.assertEqual(json.dumps(state), before)

    def test_old_reports_convert_from_epoch_without_writing(self):
        state = B.initial()
        del state["timezone"]
        state.update(last=T, skip_log=[dict(at=T, time_jst="09-02 09:00")])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"paper.json"
            cli.save(path, state)
            for report in (True, False):
                with redirect_stdout(StringIO()) as output:
                    cli.run(path.parent, report=report, skips=not report, isolated=True)
                info = json.loads(output.getvalue())
                if report:
                    self.assertEqual(info["timezone"], "Asia/Shanghai")
                    self.assertEqual(info["last_tick_bjt"], "09-02 08:00")
                    info = info["recent_skips"][0]
                self.assertEqual(info, dict(at=T, time_bjt="09-02 08:00"))
                self.assertEqual(json.loads(path.read_text()), state)


class RiskTests(unittest.TestCase):
    def test_limit_clips_only_wide_stops_in_both_directions(self):
        for side, sign in (("多", 1), ("空", -1)):
            for distance in (3, 6, 7):
                row = dict(side=side, risk=distance, opened=100)
                RiskCap().apply(row)
                cap = row["risk_cap"]
                self.assertEqual(row["risk"], min(6, distance))
                self.assertEqual(cap["clipped"], distance > 6)
                self.assertEqual(cap["structure_stop"], 100-sign*distance)
                self.assertEqual(cap["stop"], 100-sign*row["risk"])
                self.assertAlmostEqual(cap["initial_loss_u"], row["risk"]*12.5)
                item = dict(text="")
                RiskGuide().annotate(item, row)
                self.assertAlmostEqual(item["risk_guide"]["initial_loss_u"], distance*12.5)

    def test_quote_uses_executable_side_and_signed_move(self):
        for side, bid, ask, move in (("多", 100, 101, 1), ("空", 99, 100, -1), ("空", 101, 102, 1)):
            row = dict(side=side, opened=100, book=dict(time=T, bid=bid, ask=ask))
            self.assertAlmostEqual(B.drift(row)["change_pct"], move)
            self.assertEqual("留意追价" in B.quote_note(row), side == "多" or move < 0)

    def test_stale_malformed_limited_or_late_quote_is_optional(self):
        feed = Feed()
        def fetch(seen):
            return B.read_book(feed, SYM, T, lambda: T+seen, T+20_000)
        with patch.object(feed, "book", return_value=dict(time=T, bid=1, ask=2)) as book:
            self.assertEqual(fetch(1000)["time"], T)
            self.assertIsNone(fetch(10_001))
            book.return_value = dict(time=T-1, bid=1, ask=2)
            self.assertIsNone(fetch(1000))
            book.return_value = dict(time=T+5000, bid=1, ask=2)
            self.assertIsNone(fetch(1000))
            book.return_value = {}
            self.assertIsNone(fetch(1000))
            book.reset_mock()
            self.assertIsNone(fetch(20_000))
            feed.retry_after = T+M
            self.assertIsNone(fetch(1000))
            book.assert_not_called()

    def replay(self, opened, cap):
        state, feed = B.initial(), Feed()
        feed.opened = opened
        for n in range(1, 6):
            feed.minutes[T+n*M] = bar(T+n*M, 100.2, 100.7, 99.8, 99.9 if n == 5 else 100.2, buy=.4)
        with patch.object(feed, "book", return_value=dict(time=T+7*M+1000, bid=98, ask=98.1)) as book:
            for n in (0, 5, 6, 7):
                at = T+n*M
                self.assertEqual(B.tick(state, feed, at, clock=lambda: at+2000, watch_b=True,
                                        prealerts=False, guide=RiskGuide(risk_u=10), cap=cap), [])
            book.assert_called_once_with(SYM)
        event, = state["outbox"]
        self.assertEqual(event["drift"]["price"], 98)
        return state, feed, event

    def test_grade_precedes_cap_and_b_is_never_promoted(self):
        state, _, event = self.replay(98.8, RiskCap(risk_u=10))
        self.assertEqual(event["kind"], "watch_b")
        self.assertTrue(event["risk_cap"]["clipped"])
        self.assertEqual(event["invalidation"], event["risk_cap"]["structure_stop"])
        self.assertGreater(event["invalidation"], event["risk_cap"]["stop"])
        self.assertEqual(state["skipped"], {"grade_b": 1})
        self.assertFalse(state["positions"])

    def test_only_new_positions_use_the_limit_and_ratcheting_uses_frozen_risk(self):
        for limit in (None, RiskCap(risk_u=10)):
            state, feed, event = self.replay(99.9, limit)
            self.assertEqual(event["kind"], "entry")
            self.assertEqual(B.status(state)["risk_cap"] is None, limit is None)
            state = json.loads(json.dumps(state))
            pos = state["positions"][SYM]
            risk = 99.9*10/1250 if limit else 1.3
            self.assertAlmostEqual(pos["risk"], risk)
            for n, level in enumerate((1, 1.5, 2)):
                start = T+(7+n)*M
                op = 99.9 if not n else close
                close = 99.9-level*risk
                feed.minutes[start] = bar(start, op, op, close, close)
                self.assertEqual(B.tick(state, feed, start+M, clock=lambda: start+M+2000,
                                        cap=None if limit else RiskCap(risk_u=10)), [])
                self.assertAlmostEqual(pos["risk"], risk)
                self.assertEqual(pos["stop"], level-1)

    def test_cap_cli_and_parameter_checks(self):
        with patch("sys.argv", ["paper", "--risk-cap", "--margin-u", "300", "--risk-u", "90"]), \
                patch.object(cli, "run") as run:
            cli.main()
        self.assertEqual(run.call_args.kwargs["cap"], RiskCap(margin_u=300, risk_u=90))
        self.assertIsNone(run.call_args.kwargs["guide"])
        for args in (["--lock-u", "40"], ["--risk-u", "0"], ["--risk-u", "250"], ["--leverage", "inf"]):
            with patch("sys.argv", ["paper", "--risk-cap", *args]), redirect_stderr(StringIO()), \
                    self.assertRaises(SystemExit):
                cli.main()
