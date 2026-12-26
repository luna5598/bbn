"""Live 6% alerts must match the rank-first replay and coexist with the 8% watch."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, M, SYM, cli, bar
from tests.test_surge_watch import D, F, Market, candle
import buy_flow_watch as BF


def move(t, close=106, share=.6, volume=20_000):
    b = candle(t, close=close, volume=volume)
    b[10] = volume*share
    return b


class BuyFlowTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = Market()
        self.feed.data = {D: move(D)}

    def step(self, *minutes, mode="notify", surge="off"):
        events = []
        for minute in minutes:
            at = D+minute*M
            self.assertEqual(B.tick(self.state, self.feed, at, clock=lambda: at+2000,
                                    buy_flow=mode, surge=surge), [])
            events.extend(self.state["outbox"])
            self.state["outbox"] = []
            self.state = json.loads(json.dumps(self.state, allow_nan=False))
        return events

    def test_exact_threshold_weighted_and_consecutive(self):
        def tier(a, b, c):
            return BF.grade(BF.flow([move(D+i*F, share=x, volume=v)
                                     for i, (x, v) in enumerate((a, b, c))]), D+3*F)["tier"]
        self.assertEqual(tier((.5, 100), (.5, 100), (.65, 100)), "priority")
        self.assertEqual(tier((.5, 500), (.5, 100), (.70, 100)), "focus")
        self.assertEqual(tier((.499, 100), (.8, 100), (.8, 100)), "ordinary")
        self.assertEqual(tier((.8, 0), (.8, 100), (.8, 100)), "ordinary")
        with self.assertRaises(ValueError):
            BF.grade([(D, 10, 6)]*3, D+3*F)

    def test_quarter_and_partial_windows_no_extra_wait(self):
        for offset in (5, 10, 15):
            with self.subTest(offset=offset):
                self.setUp()
                t = D+offset*M
                self.feed.data = {t-3*F: move(t-3*F, 100, .5),
                                  t-2*F: move(t-2*F, 100, .51), t-F: move(t-F, 106, .52)}
                e, = self.step(0, offset, offset)
                self.assertEqual(e["at"], t)
                self.assertEqual(e["observation"]["tier"], "focus")
                self.assertEqual(e["observation"]["shares"], [.5, .51, .52])
                self.assertIn(("oi", t-F), self.feed.calls)

    def test_ordinary_consumes_slot_even_when_silent(self):
        self.feed.data = {D: move(D, share=.4), D+F: move(D+F, 110)}
        self.assertFalse(self.step(0, 5, 10, 15))
        self.assertEqual(self.state["buy_flow"]["slots"], [SYM])
        self.assertEqual(BF.status(self.state)["by_tier"]["ordinary"]["samples"], 1)
        self.assertFalse(self.step(20, mode="all"))

    def test_rank_ties_and_no_refills_even_if_all_ordinary(self):
        self.feed.symbols = [f"S{i:02}" for i in reversed(range(22))]
        self.feed.data[D] = move(D, share=.4)
        self.assertFalse(self.step(0, 5))
        self.assertEqual(self.state["buy_flow"]["slots"], sorted(self.feed.symbols)[:20])
        self.assertFalse(B.due(self.state, D+2*F, buy_flow="notify"))
        self.assertFalse(self.step(10, 15, mode="all"))
        self.assertEqual(BF.status(self.state)["total"]["samples"], 20)

    def test_midnight_last_bar_goes_to_previous_day(self):
        self.feed.data[D-F] = move(D-F)
        events = self.step(-15, 0, 5)
        self.assertEqual([e["observation"]["day"] for e in events], [D-BF.DAY, D])
        self.assertEqual([e["observation"]["slot"] for e in events], [1, 1])

    def test_wick_and_liquidity_exclusions(self):
        self.feed.data[D] = candle(D, close=106, high=120)
        self.feed.data[D+F] = move(D+F)
        self.assertFalse(self.step(0, 5, 10, 15))
        self.assertEqual(self.state["buy_flow"]["slots"], [])
        self.setUp()
        self.feed.data.update({D-i*F: candle(D-i*F, volume=1000) for i in range(1, 289)})
        self.assertFalse(self.step(0, 5, 15))
        self.assertEqual(self.state["buy_flow"]["slots"], [])

    def test_late_start_and_incomplete_warmup(self):
        self.assertFalse(self.step(600))
        self.assertEqual(self.state["buy_flow"]["slots"], [SYM])
        self.assertEqual(self.state["buy_flow"]["missed"], 1)
        self.assertFalse(self.state["buy_flow"]["uncertain"])
        self.setUp()
        with patch.object(self.feed, "lite_bars", return_value={}):
            self.assertFalse(self.step(600))
        self.assertTrue(self.state["buy_flow"]["uncertain"])
        self.assertFalse(self.step(615))
        self.assertFalse(self.state["buy_flow"]["uncertain"])
        self.assertEqual(self.state["buy_flow"]["missed"], 1)

    def test_gap_never_backfills_or_reorders(self):
        self.step(0)
        with patch.object(self.feed, "lite_bars", return_value={}):
            self.assertFalse(self.step(5))
        self.assertFalse(self.step(10))
        self.assertEqual(self.state["buy_flow"]["missed"], 1)
        self.assertEqual(self.state["buy_flow"]["scan_error"], 1)

    def test_no_oi_is_not_a_veto(self):
        self.feed.interest = lambda *_: {}
        e, = self.step(0, 5)
        self.assertEqual(e["observation"]["tier"], "priority")
        self.assertNotIn("oi", e["observation"])
        self.assertEqual(self.state["buy_flow"]["oi_missing"], 1)

    def test_shared_batch_independent_caps_and_merged_output(self):
        self.feed.symbols = ["B", "A", "C", "D"]
        self.feed.data[D] = move(D, 108)
        events = self.step(0, 5, surge="notify")
        self.assertEqual(sum(c[0] == "batch" for c in self.feed.calls), 1)
        self.assertEqual(self.state["surge"]["slots"], ["A", "B", "C"])
        self.assertEqual(self.state["buy_flow"]["slots"], ["A", "B", "C", "D"])
        self.assertEqual(len(events), 7)
        lines = list(cli.observation_lines(events))
        self.assertEqual(len(lines), 4)
        self.assertIn("日涨 6%", lines[0])
        self.assertIn("日内大涨观察", lines[0])
        self.assertEqual(len(self.state["surge"]["active"]), 3)
        for k in ("positions", "pending", "closed", "queue"):
            self.assertFalse(self.state[k])

    def test_reference_path_only_on_idle_checkpoint(self):
        self.assertFalse(self.step(0, 5, mode="log"))
        self.assertFalse(self.state.get("events"))
        self.assertFalse(B.due(self.state, D+7*M, buy_flow="log"))
        def bars(s, step, end, n):
            self.assertEqual((s, step, end, n), (SYM, M, D+36*M, 30))
            return [bar(D+(6+i)*M, 100, 101, 93 if not i else 99, 100) for i in range(n)]
        self.feed.bars = bars
        self.step(15, 30, 36, mode="log")
        stats = B.status(self.state)["buy_flow_watch"]
        self.assertEqual(stats["total"]["adverse_30m"], 1)
        self.assertEqual(stats["by_tier"]["priority"]["pnl_u"], -75)
        self.assertEqual(stats["first_ten"]["closed"], 1)
        self.assertFalse(self.state["closed"])

    def test_off_and_expired_or_disabled_outbox(self):
        self.assertFalse(self.step(0, 5, mode="off"))
        self.assertNotIn("buy_flow", self.state)
        self.setUp()
        self.feed.data[D] = move(D, share=.4)
        e, = self.step(0, 5, mode="all")
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
            for mode, lag in (("off", 0), ("log", 0), ("notify", 0), ("all", M)):
                self.state["outbox"] = [e]
                with patch.object(cli, "now_ms", return_value=D+F+lag):
                    self.assertFalse(cli.emit(Path(tmp)/"paper.json", self.state, buy_flow=mode))
            self.assertFalse(out.getvalue())
            self.assertEqual(self.state["buy_flow"]["suppressed"], 3)
            self.assertEqual(self.state["buy_flow"]["stale"], 1)

    def test_cli_separate_flags(self):
        with patch("sys.argv", ["paper", "--surge-watch", "log", "--buy-flow-watch", "notify"]), \
                patch.object(cli, "run") as run:
            cli.main()
            self.assertEqual(run.call_args.kwargs["surge"], "log")
            self.assertEqual(run.call_args.kwargs["buy_flow"], "notify")

    def test_explicit_all_cli_path_prints_once_and_saves_separate_events(self):
        self.feed.data[D] = move(D, 108, share=.4)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out, \
                patch.object(cli, "PublicFeed", return_value=self.feed), \
                patch.object(cli, "configure_proxy"), patch.object(cli, "now_ms") as clock:
            path = Path(tmp)
            # Use a fake public feed and clock. Exercise the real ledger, lock, and stdout.
            for t in (D, D+F, D+F):
                clock.return_value = t+2000
                with patch.object(cli, "tick", side_effect=lambda *a, **kw: B.tick(*a, clock=clock, **kw)):
                    cli.run(path, isolated=True, buy_flow="all", surge="notify")
            saved = json.loads((path/"paper.json").read_text())
            self.assertEqual(out.getvalue().count("日涨 6%"), 1)
            self.assertIn("普通观察", out.getvalue())
            self.assertIn("人工观察", out.getvalue())
            self.assertEqual([e["kind"] for e in saved["events"]], ["surge_early", "buy_flow"])
            self.assertFalse(saved["outbox"])
            self.assertEqual(saved["buy_flow"]["samples"][0]["tier"], "ordinary")

    def test_two_checkpoints_do_not_overlap(self):
        self.step(0, 5, mode="log")
        requests = []

        def bars(symbol, step, end, n):
            requests.append((end-n*step, end, n))
            return [bar(t, 100, 101, 99, 101) for t in range(end-n*step, end, step)]

        self.feed.bars = bars
        self.step(36, 37, 365, 366, mode="log")
        self.assertEqual(requests, [(D+6*M, D+36*M, 30), (D+36*M, D+366*M, 330)])
        summary = BF.status(self.state)
        self.assertEqual(summary["total"]["closed"], 1)
        self.assertEqual(summary["first_ten_priority"]["pnl_u"], 12.5)
        self.assertEqual(summary["sustained"]["samples"], 1)


class DailyMoveRegressionTests(unittest.TestCase):
    def test_busy_complete_batch_grades_both_watches_without_io(self):
        for offset in (1, 2):
            with self.subTest(offset=offset):
                state, feed = B.initial(), Market()
                now = D+offset*F
                feed.data = {now-F: move(now-F, 108)}
                B.tick(state, feed, D, clock=lambda: D+2000, surge="notify", buy_flow="notify")
                state["pending"] = [{"symbol": "OTHER"}]
                shared = {SYM: feed.window(now, offset)}
                for mod in (B.S, BF):
                    mod.tick(state, feed, now, lambda: now+2000, "notify", None, shared, None, True)
                self.assertEqual([e["kind"] for e in state["outbox"]], ["surge_early", "buy_flow"])
                self.assertEqual(state["outbox"][-1]["observation"]["tier"], "priority")
                self.assertEqual(feed.calls, [])
                for key in ("surge", "buy_flow"):
                    self.assertEqual(state[key]["slots"], [SYM])
                    self.assertNotIn("scan_error", state[key])

    def test_busy_does_not_accept_missing_stale_or_late_data(self):
        from daily_moves import partial_bars
        now, feed = D+F, Market()
        for shared, delay, deadline in (({}, 2000, 0), ({SYM: [move(D-F)]}, 2000, 0),
                                        ({SYM: [move(D)]}, 50000, 0),
                                        ({SYM: [move(D)]}, 6000, now+6000)):
            with self.assertRaises(ValueError):
                partial_bars({SYM}, feed, now, lambda: now+delay, shared, deadline)
        self.assertEqual(feed.calls, [])

    def test_decimal_boundaries_in_full_and_partial_ranking(self):
        from daily_moves import panel_hits, partial_hits
        for factor, op, close, high, expected in (
                (1.06, .22, .2332, .2332, True),  # EDGEUSDT
                (1.06, .22, .2331999999999999, .2332, False),
                (1.08, .003, .00324, .00324, True),
                (1.08, .003, .00323999, .00324, False),
                (1.06, .083, .09, .0996, False),
                (1.08, .083, .09, .09959999, True)):
            with self.subTest(factor=factor, close=close, high=high):
                b = candle(D, op, close, high)
                pool = {SYM: None}
                partial = partial_hits(pool, {SYM: [b]}, factor)
                feed = Market()
                feed.data = {D: b, D+F: candle(D+F, op, op), D+2*F: candle(D+2*F, op, op)}
                history = {SYM: (0, feed.window(D+3*F, 384))}
                _, full = panel_hits(history, [], D, D, D+3*F, factor)
                want = [(D+F, SYM, op, close)] if expected else []
                self.assertEqual((partial, full), (want, want))
