"""Causal incremental scan, opt-in delivery and separation from simulated trades."""
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, P, SYM, T, bar, cli, five
import lite_radar as L
import lite_replay as replay


def base(t=T):
    return dict(at=t, previous=100., high=101., low=99., volume=100., day=[90., 92.])


def impulse(t=T, *, close=103., volume=350., buy=.55):
    row = five(t, 100, close, buy)
    row[7], row[10] = volume, volume*buy
    return row


class RadarFeed(Feed):
    def market(self, at):
        result = super().market(at)
        result.update(sources=[], lite_base={SYM: base(at), "ALT": base(at)})
        return result

    def lite_bars(self, symbols, at, count, deadline):
        self.calls.append(("lite", at, count))
        return {s: [impulse(t, volume=350 if s == SYM else 300)
                    for t in range(at-count*B.FIVE, at, B.FIVE)] for s in symbols}


class LiteTests(unittest.TestCase):
    def setUp(self):
        self.state, self.feed = B.initial(), RadarFeed()

    def step(self, *minutes, mode="notify"):
        items = []
        for n in minutes:
            now = T+n*M
            errors = B.tick(self.state, self.feed, now, lite=mode, prealerts=False, clock=lambda: now+2000)
            self.assertFalse(errors)
            items.extend(self.state["outbox"])
            self.state["outbox"] = []
            self.state = json.loads(json.dumps(self.state))
        return items

    def test_panel_freezes_the_exact_two_daily_comparisons(self):
        bars = [impulse(t, volume=100_000) for t in range(T-384*B.FIVE, T, B.FIVE)]
        bars[-288][4], bars[-287][4] = 91., 92.
        history = {SYM: (0, bars)}
        self.assertNotIn("lite_base", P.panel(history, T))
        fixed = P.panel(history, T, lite=True)["lite_base"][SYM]
        self.assertEqual(fixed["day"], [91., 92.])
        self.assertEqual((fixed["volume"], fixed["at"]), (300_000, T))

    def test_only_actual_closed_volume_counts_and_later_bar_cannot_backfill(self):
        first = impulse(volume=200, buy=.7)
        second = impulse(T+B.FIVE, volume=100, buy=.4)
        self.assertIsNone(L.measure(SYM, base(), [first], T+B.FIVE))
        with self.assertRaises(ValueError):
            L.measure(SYM, base(), [first, second], T+B.FIVE)
        row = L.measure(SYM, base(), [first, second], T+2*B.FIVE)
        self.assertEqual(row["ratio"], 3)
        self.assertAlmostEqual(row["share"], .6)
        self.assertAlmostEqual(row["daily"], (103/92-1)*100)
        self.assertIsNone(L.measure(SYM, dict(base(), high=103), [first, second], T+2*B.FIVE))

    def test_downside_requires_downward_daily_change_but_flow_is_context(self):
        row = L.measure(SYM, dict(base(), day=[110, 110]), [impulse(close=97, buy=.55)], T+B.FIVE)
        self.assertEqual(row["side"], "空")
        self.assertAlmostEqual(row["share"], .45)
        self.assertEqual(L.select([row], {}), row)
        self.assertIsNone(L.select([row], {}, flow=True))
        self.assertIsNone(L.select([dict(row, daily=12)], {}))
        self.assertIn("放量下破", L.render(row, B.stamp))

    def test_disabled_and_log_only_do_not_deliver(self):
        self.assertFalse(self.step(*range(11), mode="off"))
        self.assertEqual(self.feed.calls, [("panel", T)])
        self.assertFalse(self.step(15, 20, 20, mode="log"))
        self.assertEqual(self.state["lite"]["count"], 1)
        self.assertEqual(B.status(self.state)["lite_radar"]["output"], 0)
        self.assertFalse(self.state["pending"] or self.state["positions"] or self.state["closed"])

    def test_one_per_round_cooldown_then_reset_at_bjt_midnight(self):
        first, second = self.step(0, 5, 5, 10)
        self.assertEqual([first["symbol"], second["symbol"]], [SYM, "ALT"])
        self.assertEqual(first["kind"], "lite")
        self.assertNotIn("开仓", first["text"])
        self.assertFalse(self.step(15, 20, 25))
        self.assertEqual(self.step(30, 35)[0]["symbol"], SYM)
        self.state["lite"]["count"] = L.DAILY_LIMIT
        self.assertFalse(self.step(45, 50))
        self.assertFalse(self.step(15*60, 15*60+5))
        self.assertEqual(self.step(16*60, 16*60+5)[0]["symbol"], SYM)
        self.assertEqual(self.state["lite"]["count"], 1)

    def test_existing_ten_selections_can_continue_until_twenty(self):
        self.step(0)
        self.state["lite"] = dict(day=L.day_number(T), count=10, last={}, recent=[])
        self.assertTrue(L.due(self.state, T+5*M))
        self.assertEqual(len(self.step(5)), 1)
        self.assertEqual(self.state["lite"]["count"], 11)
        self.state["lite"]["count"] = 19
        self.assertEqual(len(self.step(10)), 1)
        self.step(15)
        self.assertFalse(L.due(self.state, T+20*M))
        self.assertFalse(self.step(20, 30, 35))
        summary = B.status(self.state)["lite_radar"]
        self.assertEqual((summary["daily_limit"], summary["last_day_count"]), (20, 20))
        self.assertEqual(replay.DAILY_LIMIT, 20)

    def test_tracking_is_silent_and_links_only_to_the_correct_impulse(self):
        self.step(0, 5)
        self.assertFalse(self.step(6))
        info = self.state["lite"]["recent"][0]
        self.assertEqual(info["fade_at"], T+6*M)
        row = dict(symbol=SYM, route="fade_loss", signal_ts=T+B.Q)
        item = dict(text="", kind="entry")
        L.annotate(item, dict(row, route="fade_reclaim"), self.state, B.stamp)
        self.assertEqual(item["text"], "")
        L.annotate(item, row, self.state, B.stamp)
        self.assertIn("提前 10 分钟", item["text"])
        self.assertIn("主动买入", item["text"])

    def test_log_mode_compares_causal_sources_without_altering_the_a_b_messages(self):
        self.step(0, 5, mode="log")
        panel = dict(at=T+B.Q, sources=[dict(symbol=SYM, side="多")])
        for _ in range(2):
            L.resolve(self.state["lite"], panel)
        for kind in ("entry", "watch_b"):
            item = dict(text="original", kind=kind)
            L.annotate(item, dict(symbol=SYM, route="fade_loss", signal_ts=T+B.Q), self.state, B.stamp)
            self.assertEqual(item["text"], "original")
        report = B.status(self.state)["lite_radar"]
        self.assertEqual([report[k] for k in ("selected", "checked", "matched", "to_ab", "output")],
                         [1, 1, 1, 1, 0])

    def test_missing_tracker_data_keeps_batch_but_partial_batch_is_rejected(self):
        self.step(0, 5)
        with patch.object(self.feed, "bars", side_effect=TimeoutError()):
            self.assertEqual(self.step(10)[0]["symbol"], "ALT")
        self.assertEqual(self.state["lite"]["track_failures"], 1)
        with patch.object(self.feed, "lite_bars", return_value={SYM: [impulse()]}):
            self.assertFalse(self.step(45, 50))
        self.assertEqual(self.state["lite"]["failures"], 1)
        self.assertFalse(self.state["last_errors"])

    def test_regular_sources_and_outbox_have_priority(self):
        self.step(0)
        self.state["panels"][str(T)]["sources"] = [dict(symbol=SYM)]
        self.assertEqual(self.step(5)[0]["symbol"], "ALT")
        with patch.object(self.feed, "lite_bars") as fetch:
            self.state["outbox"] = [dict(kind="entry", at=T+10*M)]
            self.step(10)
            fetch.assert_not_called()

    def test_recovered_alert_is_not_emitted_after_the_minute(self):
        self.state["outbox"] = self.step(0, 5)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as stream, \
                patch.object(cli, "now_ms", return_value=T+6*M):
            path = Path(tmp)/"paper.json"
            self.assertFalse(cli.emit(path, self.state))
            self.assertEqual(stream.getvalue(), "")
            self.assertEqual(json.loads(path.read_text())["lite"]["expired"], 1)

    def test_cli_and_incremental_request_boundaries(self):
        with patch("sys.argv", ["paper", "--no-prealerts", "--watch-b", "--lite-radar", "log"]), \
                patch.object(cli, "run") as run:
            cli.main()
        self.assertEqual(run.call_args.kwargs["lite"], "log")
        feed = P.PublicFeed(lite=True)
        with patch.object(P, "aiohttp", None), patch.object(P, "now_ms", return_value=T+B.FIVE), \
                patch.object(feed, "get", return_value=[impulse()]) as get:
            self.assertIn(SYM, feed.lite_bars([SYM], T+B.FIVE, 1, T+B.FIVE+2000))
            self.assertEqual(get.call_args.kwargs["endTime"], T+B.FIVE-1)
            self.assertEqual(get.call_args.kwargs["limit"], 1)
            with self.assertRaises(TimeoutError):
                feed.lite_bars([SYM], T+B.FIVE, 1, T+B.FIVE)
            get.assert_called_once()

    def test_replay_never_ranks_by_future_confirmation(self):
        first = L.measure(SYM, base(), [impulse()], T+B.FIVE)
        data = dict(start=T, end=T+replay.DAY, rows=[first, dict(first, symbol="ALT", ratio=4)],
                    sources=[(T+B.Q, SYM, "多")])
        item, = replay.evaluate(data, [], "daily")
        self.assertFalse(item["source"])
        quota = Counter({L.day_number(T): L.DAILY_LIMIT})
        self.assertFalse(replay.evaluate(data, [], "daily", quota=quota))
