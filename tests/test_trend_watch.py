"""Closed-bar parity, merged quotas and causal, paper-only follow-up."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_burst_watch import BurstFeed, D, F, M, B, W, SYM, bar, candle, cli
import trend_watch as TW


def setup(at, volume=100_000):
    return {at-3*F: candle(at-3*F, 100, 101, volume=50_000),
            at-2*F: candle(at-2*F, 101, 102, volume=50_000),
            at-F: candle(at-F, 102, 104, volume=volume)}


def signal(at, symbol=SYM):
    return dict(at=at, symbol=symbol, volume=100_000, close=104, rank=1, ratio=2,
                rise15=.04, green=3, buying=2, buy15=.55)


def priority(at, symbol):
    return dict(at=at, symbol=symbol, volume=110000, close=104, tier="A+",
                wick=.2, box=45, change=.02, oi=-.001, buy=.6, rise=.04, ratio=5.5)


class TrendTests(unittest.TestCase):
    def setUp(self):
        self.state = B.initial()
        self.feed = BurstFeed()

    def step(self, *times, mode="notify", enabled=True):
        out = []
        for now in times:
            self.assertFalse(B.tick(self.state, self.feed, now, clock=lambda: now+2000,
                                    burst=mode, trend=enabled))
            out.extend(self.state["outbox"])
            self.state["outbox"] = []
            self.state = json.loads(json.dumps(self.state, allow_nan=False))
        return out

    def test_thresholds_and_weighted_flow(self):
        prev = [(102, 50_000, 100, 100, 25_000)]*11+[(102, 50_000, 100, 101, 25_000)]
        b = candle(D, 102, 104, volume=100_000)
        def trigger():
            return TW.breakout(SYM, b, prev, 500_000)
        self.assertEqual(trigger()["ratio"], 2)
        self.assertAlmostEqual(trigger()["buy15"], .55)
        for i, value in [(1, 104), (4, 103.9999), (7, 99999), (10, 59999)]:
            old = b[i]
            b[i] = value
            self.assertIsNone(trigger())
            b[i] = old
        self.assertIsNone(TW.breakout(SYM, b, prev, 499999))
        for field, value in [(0, 104), (1, 50_001), (3, 100), (1, 0)]:
            old = prev[-1]
            prev[-1] = list(old)
            prev[-1][field] = value
            self.assertIsNone(trigger())
            prev[-1] = old
        b[10] = 95_000
        prev[-2:] = [(102, 50_000, 100, 101, 24_000)]*2
        self.assertIsNone(trigger())

    def test_all_closes_share_batches_and_never_open_orders(self):
        for offset in (5, 10, 15):
            self.setUp()
            at = D+offset*M
            self.feed.data = setup(at)
            e, = self.step(D, at, at, D+15*M)
            self.assertEqual((e["kind"], e["at"]), ("trend", at))
            self.assertIn("全天观察", e["text"])
            self.assertEqual(sum(c[0] == "batch" for c in self.feed.calls), int(offset != 15))
            self.assertFalse(self.state["positions"] or self.state["pending"])
            self.assertEqual(B.status(self.state)["trend_watch"]["sustained"]["samples"], 1)
            self.assertFalse(self.state["burst"]["slots"])

    def test_log_off_and_no_chase(self):
        self.feed.data = setup(D+F)
        self.assertFalse(self.step(D, D+F, enabled=False))
        self.assertNotIn("trend", self.state)
        self.assertFalse(self.step(D+3*F))
        self.assertEqual(self.state["trend"]["missed"], 1)
        self.setUp()
        self.feed.data = setup(D+F)
        self.assertFalse(self.step(D, D+F, mode="log"))
        self.assertEqual(self.state["trend"]["seen"], [SYM])

    def test_rank_limit_and_day_high(self):
        self.feed.data = setup(D+3*F)
        self.feed.symbols = [f"Z{i:02}" for i in reversed(range(21))]
        events = self.step(D, D+3*F)
        self.assertEqual([e["symbol"] for e in events], sorted(self.feed.symbols)[:20])
        self.setUp()
        self.feed.data = setup(D+3*F)
        self.feed.data[D+2*F][2] = 120
        self.assertFalse(self.step(D, D+3*F))

    def test_supplement_1500_only_once_survives_restart_and_rollover(self):
        for m, expected in [(895, None), (900, "A"), (905, "A")]:
            self.setUp()
            at = D+m*M
            self.feed.data = setup(at)
            self.feed.symbols = ["C", "A", "B"]
            events = self.step(at-F, at, at)
            self.assertEqual(self.state["trend"]["supplement"], expected)
            self.assertEqual(sum("重点补充" in e["text"] for e in events), int(bool(expected)))
            self.assertFalse(self.state["burst"]["slots"])
            self.step(D+W.DAY)
            self.assertIsNone(self.state["trend"]["supplement"])
            self.assertFalse(self.state["trend"]["slots"])

    def test_same_close_original_first_and_only_one_message_group(self):
        at = D+15*W.HOUR
        self.feed.data = {at-2*F: candle(at-2*F, 100, 101),
                          at-F: candle(at-F, 100, 104, volume=110_000)}
        out = self.step(at)
        self.assertEqual([e["kind"] for e in out], ["burst", "trend"])
        self.assertEqual(len(list(cli.observation_lines(out))), 1)
        self.assertEqual(self.state["trend"]["slots"], [SYM])
        self.assertIsNone(self.state["trend"]["supplement"])

    def test_control_keeps_four_even_if_combined_full(self):
        at = D+15*W.HOUR
        self.state["burst"] = dict(mode="notify", day=D, slots=[], samples=[])
        TW.begin(self.state, at, "notify")
        TW.observe(self.state, [signal(at, "T")], at, None)
        W.observe(self.state, [priority(at+F, s) for s in "ABCD"], at+F, None, None)
        self.assertEqual([e["symbol"] for e in self.state["outbox"]], list("TABC"))
        self.assertEqual(self.state["burst"]["slots"], list("ABCD"))
        self.assertEqual(self.state["trend"]["slots"], list("TABC"))
        self.assertEqual(W.status(self.state)["selected"]["samples"], 4)
        self.assertEqual(TW.status(self.state)["combined"]["samples"], 4)
        TW.begin(self.state, at+2*F, "off")
        self.assertEqual(self.state["trend"]["slots"], list("TABC"))

    def test_midday_upgrade_counts_control(self):
        self.state["burst"] = dict(slots=list("ABCD"), samples=[])
        TW.begin(self.state, D+15*W.HOUR, "notify")
        self.assertFalse(TW.admit(self.state["trend"], signal(D+15*W.HOUR), supplement=True))

    def first(self, at, confirm_at, *, loss=False):
        self.feed.data = setup(at)
        actual = self.feed.bars
        def candles(s, step, end, count):
            if step != M:
                return actual(s, step, end, count)
            def minute(t):
                if t == at+M:
                    return bar(t, 100, 103, 99, 102)
                if t == at+2*M and loss:
                    return bar(t, 99, 100, 98, 99)
                if t == confirm_at-M:
                    return bar(t, 101, 105, 101, 105)
                return bar(t)
            return [minute(t) for t in range(end-count*M, end, M)]
        self.feed.bars = candles
        self.step(at)
        self.assertEqual(self.state["trend"]["supplement"], SYM)

    def test_breakeven_before_30m_early_alert_once(self):
        at = D+15*W.HOUR
        self.first(at, at+F)
        event, = self.step(at+F, at+F, at+2*F, at+3*F, at+31*M)
        self.assertEqual(event["kind"], "trend_reentry")
        self.assertEqual(event["observation"]["breakeven_exit"], at+3*M)
        self.assertEqual(event["observation"]["parent_at"], at)
        self.assertEqual(self.state["trend"]["slots"], [SYM])
        self.assertEqual(TW.status(self.state)["reentries"]["samples"], 1)
        self.assertEqual(TW.status(self.state)["supplements"]["measured_30m"], 1)
        self.assertFalse(self.state["pending"] or self.state["positions"])

    def test_gap_loss_is_not_breakeven(self):
        at = D+15*W.HOUR
        self.first(at, at+F, loss=True)
        self.assertFalse(self.step(at+F))
        self.assertLess(self.state["trend"]["samples"][0]["pnl_u"], 0)

    def test_missed_first_confirmation_never_replayed(self):
        at = D+15*W.HOUR
        self.first(at, at+F)
        self.assertFalse(self.step(at+2*F, at+3*F))
        self.assertEqual(self.state["trend"]["missed_reentry"], 1)

    def test_window_and_midnight(self):
        for delay in (60, 65):
            self.setUp()
            at = D+W.DAY-3*F
            self.first(at, at+delay*M)
            events = self.step(at+F, at+delay*M)
            self.assertEqual(len(events), int(delay == 60))
            self.assertFalse(self.state["trend"]["slots"])

    def test_cli_delivery_expiry_and_mode_changes(self):
        for elapsed, mode, trend, ok in [(2000, "notify", True, True), (M, "notify", True, False),
                                         (2000, "log", True, False), (2000, "notify", False, False)]:
            self.setUp()
            self.feed.data = setup(D+F)
            self.state["outbox"] = self.step(D, D+F)
            with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as text, \
                    patch.object(cli, "now_ms", return_value=D+F+elapsed):
                self.assertEqual(cli.emit(Path(tmp)/"paper.json", self.state, burst=mode, trend=trend), ok)
                self.assertEqual("持续拉升" in text.getvalue(), ok)

    def test_cli_persists_ledger_and_same_minute_dedupe(self):
        at = D+15*W.HOUR
        self.feed.data = setup(at)
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "configure_proxy"), \
                patch.object(cli, "PublicFeed", return_value=self.feed), redirect_stdout(StringIO()) as output:
            args = ["paper", "--isolated", "--state", tmp, "--burst-watch", "notify", "--trend-watch"]
            with patch("sys.argv", args), patch.object(cli, "now_ms", return_value=at+2000), \
                    patch.object(cli, "tick", side_effect=lambda *a, **kw: B.tick(*a, clock=cli.now_ms, **kw)):
                cli.main()
                cli.main()
            self.assertEqual(output.getvalue().count("持续拉升"), 1)
            ledger = json.loads((Path(tmp)/"paper.json").read_text())
            self.assertEqual(ledger["events"][0]["kind"], "trend")
            with patch("sys.argv", args+["--status"]), redirect_stdout(StringIO()) as report:
                cli.main()
            data = json.loads(report.getvalue())
            self.assertEqual(data["trend_watch"]["slots"], [SYM])
            self.assertFalse(data["burst_watch"]["slots"])

    def test_reentry_only_after_first_single_slot_and_no_recursive_signal(self):
        at = D+15*W.HOUR
        self.first(at, at+F)
        W.observe(self.state, [priority(at, "ZZZ")], at, None, None)
        self.state["outbox"] = []
        event, = self.step(at+F)
        self.assertEqual(event["symbol"], SYM)
        self.assertEqual(self.state["burst"]["samples"][0]["follow"], "overlap")
        self.assertNotIn("follow", self.state["trend"]["samples"][-1])
        self.assertEqual(self.state["trend"]["slots"], [SYM, "ZZZ"])

    def test_cost_without_prior_profit_or_without_flow_does_not_qualify(self):
        bars = [bar(D+i*M) for i in range(6)]
        bars[-1] = bar(D+5*M, 100, 104, 100, 104, .35)
        self.assertEqual(TW.confirm(bars, 103), .55)
        self.assertIsNone(TW.confirm(bars, 104))
        bars[-1][10] -= .001
        self.assertIsNone(TW.confirm(bars, 100))
        at = D+15*W.HOUR
        self.feed.data = setup(at)
        self.step(at, at+F)
        self.assertEqual(self.state["trend"]["samples"][0]["follow"], "open")

    def test_original_priority_can_trigger_follow_even_without_trend_breakout(self):
        at = D+15*W.HOUR
        self.first(at, at+F)
        self.state["trend"]["samples"].clear()
        self.state["trend"].update(slots=[], supplement=None)
        W.observe(self.state, [priority(at, SYM)], at, None, None)
        self.state["outbox"] = []
        event, = self.step(at+F)
        self.assertEqual(event["kind"], "trend_reentry")
        self.assertEqual(self.state["burst"]["samples"][0]["follow"], "confirmed")

    def test_recheck_error_retains_window_but_never_backfills(self):
        at = D+15*W.HOUR
        self.first(at, at+F)
        original = self.feed.bars
        def missing(s, step, end, count):
            if count == 6:
                return []
            return original(s, step, end, count)
        with patch.object(self.feed, "bars", side_effect=missing):
            self.assertFalse(self.step(at+F))
        self.assertEqual(self.state["trend"]["recheck_error"], 1)
        self.assertFalse(self.step(at+2*F))
        self.assertEqual(self.state["trend"]["missed_reentry"], 1)

    def test_busy_uses_complete_shared_bars_without_requesting_missing_ones(self):
        for complete in (False, True):
            self.setUp()
            self.feed.data = setup(D+F)
            self.step(D)
            now = D+F
            shared = {SYM: [self.feed.data[D]]} if complete else {}
            with patch.object(self.feed, "lite_bars") as batch, patch.object(self.feed, "bars") as minute:
                W.tick(self.state, self.feed, now, lambda: now+2000, "notify",
                       None, shared, None, False, True)
                batch.assert_not_called()
                minute.assert_not_called()
            self.assertEqual([e["kind"] for e in self.state["outbox"]], ["trend"] if complete else [])
            self.assertEqual(self.state["trend"].get("scan_error", 0), int(not complete))

    def test_failed_sample_only_counts_once_per_tick(self):
        at = D+15*W.HOUR
        self.feed.data = setup(at)
        self.step(at)
        with patch.object(self.feed, "bars", side_effect=TimeoutError()) as request:
            for i, minutes in enumerate((35, 40, 45), start=1):
                now = at+minutes*M
                TW.follow(self.state, self.feed, now, lambda: now+2000, now+12000, False)
                p = TW.focused(self.state)[0]
                self.assertEqual(request.call_count, i)
                self.assertEqual(p["failures"], i)
                self.assertEqual(p.get("result"), "unresolved" if i == 3 else None)

    def test_unresolved_position_cannot_authorize_overlapping_reentry(self):
        at = D+15*W.HOUR
        self.state["burst"] = dict(mode="notify", day=D, slots=[], samples=[])
        TW.begin(self.state, at, "notify")
        def candles(symbol, step, end, count):
            if symbol == "FIRST" and end > at+F:
                raise TimeoutError()
            def minute(t):
                if t == at+F+M:
                    return bar(t, 100, 103, 99, 102)
                if t == at+4*F-M:
                    return bar(t, 101, 105, 101, 105)
                return bar(t)
            return [minute(t) for t in range(end-count*M, end, M)]
        self.feed.bars = candles
        for i in range(5):
            now = at+i*F
            if i < 2:
                W.observe(self.state, [priority(now, ("FIRST", "SECOND")[i])], now, None, None)
            self.state["outbox"] = []
            TW.follow(self.state, self.feed, now, lambda: now+2000, now+12000, False)
            self.assertFalse(self.state["outbox"])
        a, b = TW.focused(self.state)
        self.assertEqual((a["follow"], b["follow"]), ("unresolved", "overlap"))
        self.assertEqual(self.state["trend"]["free"], at+M+W.HOUR*6)
        next_at = at+6*W.HOUR
        W.observe(self.state, [priority(next_at, "THIRD")], next_at, None, None)
        TW.follow(self.state, self.feed, next_at+F, lambda: next_at+F+2000, next_at+F+12000, False)
        self.assertEqual(TW.focused(self.state)[-1]["follow"], "open")


if __name__ == "__main__":
    unittest.main()
