"""Closed-bar inputs, daily alert selection, and coexistence with other paper tasks."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, M, SYM, bar, cli
from tests.test_surge_watch import D, F, Market, candle
import burst_watch as W


def impulse(t, close=104):
    return candle(t, close=close, volume=110_000)


def minutes(at, wick=0, down=False):
    data = [bar(t) for t in range(at-245*M, at, M)]
    if down:
        data[0] = bar(data[0][0], 110, 110, 109, 110)
        data[-6] = bar(at-6*M, 100, 102, 96, 100)
    data[-1] = bar(at-M, 101, 104+wick, 100, 104)
    return data


class BurstFeed(Market):
    def __init__(self):
        super().__init__()
        self.data = {D: impulse(D)}
        self.down = False
        self.wick = 0
        self.oi = 99.9

    def interest(self, symbol, end):
        self.calls.append(("oi", end))
        return {end-W.Q: 100, end: self.oi, end-W.HOUR: 101}

    def bars(self, symbol, step, end, count):
        self.calls.append((symbol, step, end, count))
        if step == F:
            return [candle(t) for t in range(end-count*F, end, F)]
        if count == 245:
            return minutes(end, self.wick, self.down)
        return [bar(t) for t in range(end-count*M, end, M)]


class BurstTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = BurstFeed()

    def step(self, *offsets, mode="notify", **other):
        out = []
        for m in offsets:
            at = D+m*M
            self.assertFalse(B.tick(self.state, self.feed, at, clock=lambda: at+2000, burst=mode, **other))
            out.extend(self.state["outbox"])
            self.state["outbox"] = []
            self.state = json.loads(json.dumps(self.state, allow_nan=False))
        return out

    def test_all_three_boundaries_and_duplicate_tick(self):
        for offset in (5, 10, 15):
            with self.subTest(offset=offset):
                self.setUp()
                at = D+offset*M
                self.feed.data = {at-F: impulse(at-F)}
                event, = self.step(0, offset, offset)
                self.assertEqual(event["observation"]["tier"], "A+")
                self.assertEqual(event["at"], at)
                self.assertIn(("oi", at-F), self.feed.calls)
                for symbol in ("BTCUSDT", "ETHUSDT"):
                    self.assertIn((symbol, F, at-F, 12), self.feed.calls)
                self.assertIn("当日重点 1/4", event["text"])
                self.assertFalse(self.state["positions"] or self.state["pending"])
                self.assertEqual(self.state["burst"]["slots"], [SYM])

    def test_trigger_boundaries_and_filters(self):
        prev = [(102, 20_000)]*12
        b = candle(D, close=103, volume=100_000)
        b[10] = 55_000
        self.assertEqual(W.breakout(SYM, b, prev, 500_000)["ratio"], 5)
        self.assertIsNone(W.breakout(SYM, b, prev, 499_999))
        self.assertIsNone(W.breakout(SYM, b, [(103, 1000)]*12, 500_000))
        self.assertIsNone(W.breakout(SYM, b, [(100, 20_001)]*12, 500_000))
        for key, value in [(4, 102.999), (7, 99_999), (10, 54_999)]:
            changed = b.copy()
            changed[key] = value
            self.assertIsNone(W.breakout(SYM, changed, prev, 500_000))
        self.feed.data[D] = candle(D, close=104, high=120, volume=110_000)
        self.assertFalse(self.step(0, 5, 10, 15))

    def test_rolling_prior_hour_in_partial_quarter(self):
        self.feed.data[D] = candle(D, high=105)
        self.feed.data[D+F] = impulse(D+F)
        self.assertFalse(self.step(0, 10, 15))
        self.assertEqual(self.state["burst"]["seen"], [])

    def test_ranking_before_grading_no_late_chase(self):
        self.feed.symbols = [f"S{i:02}" for i in reversed(range(21))]
        self.assertFalse(self.step(0, 10, 15))
        self.assertEqual(self.state["burst"]["seen"], sorted(self.feed.symbols)[:20])
        self.assertEqual(self.state["burst"]["missed"], 20)
        self.assertFalse(self.state["burst"]["slots"])

    def test_tier_a_and_wick_threshold(self):
        self.feed.down = True
        e, = self.step(0, 5)
        self.assertEqual(e["observation"]["tier"], "A")
        self.assertEqual(e["observation"]["box"], 0)
        t = D+F
        x = minutes(t, down=True)
        x[-1] = bar(t-M, 102, 106, 101, 104)
        oi = {D-W.Q: 100, D: 99.9}
        self.assertEqual(W.context(x, t, oi)["tier"], "A")
        x[-1][2] += .01
        self.assertEqual(W.context(x, t, oi)["tier"], "ordinary")
        x[-1] = bar(t-M, 102, 104, 101, 104)
        x[-6] = bar(t-6*M)
        self.assertEqual(W.context(x, t, oi)["tier"], "A+")
        with self.assertRaises(ValueError):
            W.context(x[1:], t, oi)

    def test_extra_exact_time_and_quota(self):
        for m, expected in ((895, 0), (900, 2), (905, 2)):
            self.setUp()
            self.feed.oi = 101
            self.feed.symbols = ["B", "C", "A"]
            at = D+m*M
            self.feed.data = {at-F: impulse(at-F)}
            out = self.step(885, 900, 905) if m == 905 else self.step(885, m)
            self.assertEqual(len(out), expected)
            self.assertTrue(all(e["observation"]["tier"] == "extra" for e in out))
            self.assertEqual(self.state["burst"]["slots"], ["A", "B"][:expected])

    def test_score_boundaries(self):
        row = dict(box=30, oi=-.0005, change=.05)
        self.assertEqual(W.score(row, -.003), 4)
        row.update(box=29, oi=-.005)
        self.assertEqual(W.score(row, None), 1)

    def test_daily_limit_ledger_and_rollover(self):
        self.feed.symbols = list("EDCBA")
        out = self.step(0, 5, 10, 15)
        self.assertEqual([e["symbol"] for e in out], list("ABCD"))
        report = B.status(self.state)["burst_watch"]
        self.assertEqual(report["original_priority"]["samples"], 5)
        self.assertEqual(report["selected"]["samples"], 4)
        self.feed.data[D+W.DAY] = impulse(D+W.DAY)
        self.assertEqual(len(self.step(1440, 1445)), 4)
        self.assertEqual(self.state["burst"]["day"], D+W.DAY)

    def test_missing_oi_never_becomes_a_supplement(self):
        self.feed.data = {D+895*M: impulse(D+895*M)}
        self.feed.interest = lambda *args: {}
        self.assertFalse(self.step(900))
        self.assertEqual(self.state["burst"]["context_error"], 1)
        self.assertFalse(self.state["burst"]["slots"])

    def test_coexists_with_original_strategy_and_shared_bars(self):
        # Make the Beijing open 100 on the earlier bar.
        self.feed.data = {D+F: candle(D+F, op=102, close=106, volume=120_000)}
        def consistent(symbol, step, end, count):
            if count == 245:
                rows = minutes(end)
                rows[-1] = bar(end-M, 103, 106, 102, 106)
                return rows
            return BurstFeed.bars(self.feed, symbol, step, end, count)
        self.feed.bars = consistent
        out = self.step(0, 10, buy_flow="notify")
        self.assertEqual({e["kind"] for e in out}, {"buy_flow", "burst"})
        self.assertEqual(len(list(cli.observation_lines(out))), 1)
        self.assertEqual(sum(r[0] == "batch" for r in self.feed.calls), 1)
        self.assertEqual(self.state["buy_flow"]["slots"], [SYM])
        self.assertEqual(self.state["burst"]["slots"], [SYM])

    def test_tied_priority_precedes_supplement_then_stops_at_two(self):
        at = D+15*W.HOUR
        def row(symbol, tier):
            return dict(symbol=symbol, tier=tier, at=at, close=104, wick=.2, box=45,
                        change=.02, oi=-.001, volume=110000, buy=.6, rise=.04, ratio=5.5)
        info = dict(samples=[], slots=[], day=D, mode="notify")
        self.state["burst"] = info
        W.observe(self.state, [row("A", "ordinary"), row("Z", "A+"), row("B", "ordinary")],
                  at, None, None)
        self.assertEqual(info["slots"], ["Z", "A"])
        self.assertEqual([p["tier"] for p in info["samples"]], ["A+", "extra", "ordinary"])
        W.observe(self.state, [row("C", "A"), row("D", "A+"), row("E", "A+")], at+F, 0., None)
        self.assertEqual(info["slots"], ["Z", "A", "C", "D"])
        self.assertEqual(W.status(self.state)["selected"]["samples"], 4)
        self.assertEqual(W.status(self.state)["original_priority"]["samples"], 4)

    def test_midnight_uses_old_open_and_new_quota(self):
        self.feed.data = {D-F: impulse(D-F)}
        self.step(-15)
        self.state["burst"]["slots"] = list("ABCD")
        event, = self.step(0)
        self.assertEqual(event["observation"]["slot"], 1)
        self.assertEqual(self.state["burst"]["day"], D)
        self.assertEqual(self.state["burst"]["seen"], [])
        self.assertEqual(self.state["burst"]["slots"], [SYM])

    def test_partial_batch_failure_catches_up_without_resending(self):
        self.step(0)
        with patch.object(self.feed, "lite_bars", return_value={}):
            self.assertFalse(self.step(5))
        self.assertFalse(self.step(10))
        self.assertEqual(self.state["burst"]["missed"], 1)
        self.assertEqual(self.state["burst"]["scan_error"], 1)

    def test_missing_market_never_awards_a_point_or_blocks_priority(self):
        original = self.feed.bars
        def broken(symbol, step, t, n):
            if step == F:
                raise TimeoutError()
            return original(symbol, step, t, n)
        self.feed.bars = broken
        event, = self.step(0, 5)
        obs = event["observation"]
        self.assertIsNone(obs["market"])
        self.assertEqual(obs["score"], 3)
        self.assertEqual(obs["tier"], "A+")
        self.assertEqual(self.state["burst"]["market_missing"], 1)

    def test_late_start_recovers_old_break_and_never_repeats_it(self):
        at = D+14*W.HOUR
        self.feed.data[at-F] = impulse(at-F, 110)
        self.assertFalse(self.step(14*60))
        self.assertEqual(self.state["burst"]["missed"], 1)
        self.assertEqual(self.state["burst"]["seen"], [SYM])
        self.assertTrue(any(call[0] == "batch" for call in self.feed.calls))

    def test_cli_persists_quota_and_skips_second_invocation(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "configure_proxy"), \
                patch.object(cli, "PublicFeed", return_value=self.feed), redirect_stdout(StringIO()) as output:
            args = ["paper", "--isolated", "--state", tmp, "--burst-watch", "notify", "--no-prealerts"]
            for at in (D, D+F, D+F):
                with patch("sys.argv", args), patch.object(cli, "now_ms", return_value=at+2000), \
                        patch.object(cli, "tick", side_effect=lambda *a, **kw: B.tick(*a, clock=cli.now_ms, **kw)):
                    cli.main()
            ledger = json.loads((Path(tmp)/"paper.json").read_text())
            self.assertEqual(ledger["burst"]["slots"], [SYM])
            self.assertEqual(output.getvalue().count("Alpha 突发启动"), 1)
            self.assertEqual(ledger["events"][0]["kind"], "burst")

    def test_log_and_default_off(self):
        self.assertFalse(self.step(0, 5, mode="off"))
        self.assertNotIn("burst", self.state)
        self.setUp()
        self.assertFalse(self.step(0, 5, mode="log"))
        self.assertTrue(self.state["burst"]["samples"])
        self.assertFalse(B.due(self.state, D+6*M, burst="log"))
        self.step(36, mode="log")
        self.assertEqual(W.status(self.state)["selected"]["measured_30m"], 1)

    def test_queue_expiry_disabling_and_fresh_quote(self):
        for delay, mode, ok in [(2000, "notify", True), (M, "notify", False), (2000, "off", False)]:
            self.setUp()
            self.feed.book = lambda _: dict(time=D+F+1500, bid=107., ask=108.)
            self.state["outbox"] = self.step(0, 5)
            out = StringIO()
            with tempfile.TemporaryDirectory() as tmp, redirect_stdout(out), patch.object(cli, "now_ms", return_value=D+F+delay):
                self.assertEqual(cli.emit(Path(tmp)/"paper.json", self.state, burst=mode), ok)
            self.assertFalse(self.state["outbox"])
            if ok:
                self.assertIn("人工观察", out.getvalue())
                self.assertIn("追价", out.getvalue())
            else:
                self.assertFalse(out.getvalue())


if __name__ == "__main__":
    unittest.main()
