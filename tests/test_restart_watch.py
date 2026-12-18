"""Closed-bar parity, Beijing rollover, shared work and manual-only risk examples."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, P, SYM, T, bar, cli
import restart_watch as W
from risk_guide import RiskGuide

D = W.midnight(T)
F = B.FIVE


def candle(t, op=94, high=95, low=93, close=94, buy=.5, volume=20_000):
    b = bar(t, op, high, low, close, buy, volume)
    b[6] = t+F-1
    return b


def setup(t, **kwargs):
    return candle(t, **dict(dict(high=100, close=98, buy=.55, volume=30_000), **kwargs))


class RestartFeed(Feed):
    def __init__(self):
        super().__init__()
        self.data = {D-W.DAY+F: candle(D-W.DAY+F, high=100)}
        self.regular = False

    def window(self, end, count):
        return [self.data.get(t, candle(t)) for t in range(end-count*F, end, F)]

    def market(self, at):
        result = super().market(at)
        self.history = {SYM: (0, self.window(at, P.DEPTH))}
        if not self.regular:
            result["sources"] = []
        result["lite_base"] = {SYM: dict(at=at, previous=94, high=100, low=90, day=[94, 94], volume=60_000)}
        return result

    def lite_bars(self, symbols, at, count, deadline):
        self.calls.append(("batch", at, count))
        return {s: self.window(at, count) for s in symbols}


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.feed = RestartFeed()
        self.state = B.initial()

    def step(self, *minutes, mode="notify", lite="off", guide=None, recheck=False):
        events = []
        for m in minutes:
            at = D+m*M
            self.assertEqual(B.tick(self.state, self.feed, at, restart=mode, guide=guide,
                                    lite=lite, watch_b=True, prealerts=False, recheck=recheck,
                                    clock=lambda: at+2000), [])
            events.extend(self.state["outbox"])
            self.state["outbox"] = []
            self.state = json.loads(json.dumps(self.state, allow_nan=False))
        return events

    def prime_break(self, minute=15, **options):
        start = D+minute*M-F
        self.feed.data.update({D: setup(D), start: candle(start, high=102, close=101)})
        return self.step(*range(0, minute+1, 5), recheck=True, **options)

    def test_context_uses_closed_hour_only_and_break_guide_has_no_structure_stop(self):
        self.feed.data[D-10*F] = candle(D-10*F, low=84)
        self.feed.data[D+3*F] = candle(D+3*F, high=300)
        early, event = self.prime_break(guide=RiskGuide(margin_u=200, risk_u=60, breakeven_u=20))
        self.assertAlmostEqual(early["observation"]["hour_range_pct"], 100*(100-84)/94)
        obs = event["observation"]
        self.assertAlmostEqual(obs["hour_range_pct"], 100*(102-93)/94)
        self.assertAlmostEqual(obs["excess_pct"], 1)
        self.assertEqual(obs["elapsed_min"], 10)
        self.assertIn("观察至突破 10 分钟", event["text"])
        guide = event["risk_guide"]
        self.assertEqual((guide["reference"], guide["reference_source"]), (101, "break_close"))
        self.assertNotIn("initial_loss_u", guide)
        self.assertAlmostEqual(guide["breakeven_trigger"], 101*1.02)
        self.assertAlmostEqual(guide["lock_stop"], 101*1.05)
        self.assertNotIn("risk_guide", early)
        self.assertFalse(self.state["positions"] or self.state["pending"])

    def test_missing_hour_does_not_block_or_invent_range_on_upgrade(self):
        self.feed.data[D-F] = candle(D-F, volume=0)
        self.feed.data[D] = setup(D)
        self.feed.data[D+F] = candle(D+F, high=102, close=101)
        early, = self.step(0, 5)
        self.assertIsNone(early["observation"]["hour_range_pct"])
        del self.state["restart"]["context"][SYM]["hour"]
        event, = self.step(10, 15)
        self.assertIn("振幅未知", event["text"])
        self.assertNotIn("risk_guide", event)

    def test_recheck_once_at_all_offsets_uses_only_next_close(self):
        for minute, close in ((10, 100), (15, 99), (20, 102)):
            with self.subTest(minute=minute):
                self.setUp()
                self.prime_break(minute)
                at = D+minute*M
                self.feed.data[at] = candle(at, high=110, close=close)
                self.feed.data[at+F] = candle(at+F, high=110, close=105)
                event, = self.step(minute+5, minute+5, minute+10, recheck=True)
                self.assertEqual((event["kind"], event["at"]), ("restart_recheck", at+F))
                self.assertEqual(event["observation"]["above"], close > 100)
                self.assertEqual(event["observation"]["price"], close)
                self.assertEqual("未站稳" in event["text"], close <= 100)
                status = B.status(self.state)["restart_watch"]
                self.assertEqual((status["rechecks"], status["pending_recheck"]), (1, []))
                self.assertFalse(self.state["positions"] or self.state["pending"])

    def test_recheck_keeps_original_level_across_midnight(self):
        end = D+W.DAY
        for t in (end-F, end):
            self.setUp()
            self.feed.data.update({D: setup(D), t-F: candle(t-F, high=105, close=103),
                                   t: candle(t, high=102, close=101)})
            events = self.step(0, 5, 1425, 1435, 1440, 1445, recheck=True)
            self.assertEqual([e["kind"] for e in events], ["restart", "restart_break", "restart_recheck"])
            self.assertEqual(events[-1]["at"], t+F)
            self.assertEqual(events[-1]["observation"]["high"], 100)
            self.assertTrue(events[-1]["observation"]["above"])

    def test_log_and_disabled_rechecks_are_never_promoted(self):
        self.assertFalse(self.prime_break(mode="log"))
        self.assertFalse(self.step(20, recheck=True))
        self.assertEqual(self.state["restart"]["rechecks"], 1)
        for mode in ("notify", "off"):
            self.setUp()
            self.prime_break()
            self.assertFalse(self.step(20, 30, mode=mode, recheck=False))
            self.assertFalse(self.step(35, 45, recheck=True))
            self.assertFalse(self.state["restart"]["pending_recheck"])
            self.assertEqual(B.status(self.state)["restart_watch"]["rechecks"], 0)

    def test_busy_recheck_recovered_from_panel_for_log_only(self):
        self.prime_break()
        self.feed.data[D+3*F] = candle(D+3*F, high=103, close=102)
        self.state["outbox"] = [dict(kind="stop", at=D+4*F)]
        with patch.object(self.feed, "lite_bars", side_effect=AssertionError("delayed a stop")):
            self.assertEqual([e["kind"] for e in self.step(20, recheck=True)], ["stop"])
        self.assertFalse(self.step(30, 45, recheck=True))
        info = B.status(self.state)["restart_watch"]
        self.assertEqual(info["last_recheck_miss"]["reason"], "busy")
        self.assertEqual((info["rechecks"], info["recheck_missed"], info["recheck_recovered"]), (1, 1, 1))
        check, = info["recent_rechecks"]
        self.assertEqual((check["price"], check["at"], check["recovered_at"]), (102, D+4*F, D+6*F))
        self.assertEqual(check["mode"], "log")

    def test_recheck_uses_shared_data_and_handles_timeouts_without_blocking_other_events(self):
        self.prime_break()
        self.feed.data[D+3*F] = candle(D+3*F, high=103, close=102)
        calls = len(self.feed.calls)
        check, = self.step(20, lite="notify", recheck=True)
        self.assertEqual(check["kind"], "restart_recheck")
        self.assertEqual(self.feed.calls[calls:], [("batch", D+4*F, 1)])
        self.setUp()
        self.prime_break()
        with patch.object(self.feed, "lite_bars", side_effect=TimeoutError("late")):
            self.assertFalse(self.step(20, recheck=True))
        info = B.status(self.state)["restart_watch"]
        self.assertEqual(info["last_recheck_miss"]["reason"], "TimeoutError")
        self.assertEqual(info["last_recheck_miss"]["time_bjt"], "09-02 00:20")
        self.assertFalse(self.state["last_errors"])
        self.assertFalse(self.step(30, recheck=True))
        self.assertEqual(self.state["restart"]["recheck_recovered"], 1)

    def test_recheck_never_substitutes_a_later_or_untraded_bar(self):
        self.prime_break()
        self.feed.data[D+3*F] = candle(D+3*F, high=103, close=101, volume=0)
        self.assertFalse(self.step(20, 30, 45, recheck=True))
        info = B.status(self.state)["restart_watch"]
        self.assertEqual(info["last_recheck_miss"]["reason"], "invalid_bar")
        self.assertFalse(info["recent_rechecks"] or info["deferred_rechecks"])
        self.setUp()
        self.prime_break()
        self.assertFalse(self.step(25, 30, recheck=True))
        info = B.status(self.state)["restart_watch"]
        self.assertEqual(info["last_recheck_miss"]["reason"], "missed_minute")
        self.assertEqual(info["recent_rechecks"][0]["at"], D+4*F)

    def test_expired_confirmation_cancels_check_and_recheck_expires_or_is_suppressed(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as output:
            path = Path(tmp)/"paper.json"
            _, event = self.prime_break()
            self.state["outbox"] = [event]
            with patch.object(cli, "now_ms", return_value=event["at"]+M):
                self.assertFalse(cli.emit(path, self.state))
            self.assertFalse(self.state["restart"]["pending_recheck"])
            self.assertFalse(self.step(20, 30, recheck=True))
            self.setUp()
            self.prime_break()
            event, = self.step(20, recheck=True)
            for enabled, delay, result in ((False, 0, False), (True, M, False), (True, 2000, True)):
                self.state["outbox"] = [event.copy()]
                with patch.object(cli, "now_ms", return_value=event["at"]+delay):
                    self.assertEqual(cli.emit(path, self.state, recheck=enabled), result)
            self.assertIn("人工观察", output.getvalue())
            info = B.status(self.state)["restart_watch"]
            self.assertEqual((info["recheck_expired"], info["recheck_suppressed"], info["recheck_output"]),
                             (1, 1, 1))

    def test_requires_later_traded_low_and_first_traded_open(self):
        y = self.feed.window(D, W.BARS)
        self.assertAlmostEqual(W.profile(y, D)["draw"], .07)
        y[0] = candle(y[0][0], high=200, volume=0)
        y[1] = candle(y[1][0], op=95, high=100, low=85)
        for b in y[2:]:
            b[7] = b[10] = 0
        self.assertIsNone(W.profile(y, D))
        y[-1] = candle(D-F, op=96, high=99, low=95, close=96)
        self.assertAlmostEqual(W.profile(y, D)["draw"], .05)
        with self.assertRaises(ValueError):
            W.profile(y[1:], D)

    def test_first_match_across_all_quarter_offsets_and_json_restart(self):
        for minute in (5, 10, 15):
            with self.subTest(minute=minute):
                self.setUp()
                t = D+minute*M-F
                self.feed.data.update({t: setup(t), t+2*F: setup(t+2*F)})
                event, = self.step(0, 5, 5, 10, 15, 20, 25, 30)
                self.assertEqual((event["kind"], event["at"]), ("restart", t+F))
                self.assertEqual(event["observation"]["buy"], .55)
                self.assertIn("仅供人工观察", event["text"])
                self.assertEqual(B.status(self.state)["restart_watch"]["today"], 1)
                self.assertFalse(self.state["pending"] or self.state["positions"] or self.state["closed"])

    def test_flow_price_and_volume_filters_wick_precedes_same_bar_or_later_match(self):
        for changes in (dict(high=100.01), dict(close=100), dict(close=97.99),
                        dict(buy=.549), dict(volume=29999), dict(op=99)):
            with self.subTest(changes=changes):
                self.setUp()
                self.feed.data[D] = setup(D, **changes)
                self.assertFalse(self.step(0, 5))
        self.setUp()
        self.feed.data.update({D: candle(D, high=101), D+2*F: setup(D+2*F)})
        self.assertFalse(self.step(0, 15))
        self.setUp()
        self.feed.data.update({D: candle(D, high=99), D+F: setup(D+F)})
        self.assertFalse(self.step(0, 10))

    def test_break_once_at_each_offset_after_wick_and_equal_close(self):
        for minute in (20, 25, 30):
            with self.subTest(minute=minute):
                self.setUp()
                t = D+minute*M-F
                self.feed.data.update({D: setup(D), D+F: candle(D+F, high=102, close=100),
                                       D+2*F: candle(D+2*F, high=105, close=103, volume=0),
                                       t: candle(t, high=103, close=101),
                                       t+F: candle(t+F, high=104, close=102)})
                first, = self.step(0, 5, 10, 15, lite="notify")
                self.assertEqual(first["kind"], "restart")
                self.assertEqual(B.status(self.state)["restart_watch"]["tracking"], [SYM])
                event, = self.step(20, 20, 25, 30, 35, 45)
                self.assertEqual((event["kind"], event["at"]), ("restart_break", t+F))
                self.assertEqual(event["observation"]["early_at"], D+F)
                self.assertEqual(event["observation"]["price"], 101)
                self.assertIn("突破确认", event["text"])
                info = B.status(self.state)["restart_watch"]
                self.assertEqual((info["breaks"], info["tracking"]), (1, []))
                self.assertFalse(self.state["pending"] or self.state["positions"] or self.state["closed"])

    def test_no_replay_or_promotion_of_missing_and_log_only_observations(self):
        self.feed.data.update({D: setup(D), D+F: candle(D+F, high=102, close=101),
                               D+2*F: candle(D+2*F, high=103, close=102)})
        self.assertFalse(self.step(0, 10, 15))
        self.state = B.initial()
        self.assertFalse(self.step(0, 5, mode="log"))
        self.assertFalse(self.step(10, 15))
        self.assertEqual(self.state["restart"]["breaks"], 1)
        self.state = B.initial()
        self.step(0, 5)
        self.assertFalse(self.step(15, 20))
        self.assertEqual(self.state["restart"]["break_missed"], 1)
        self.assertFalse(self.state["restart"]["pending_break"])
        self.state = B.initial()
        self.step(0, 5)
        self.assertFalse(self.step(10, mode="log"))
        self.assertFalse(self.step(15))

    def test_break_at_midnight_uses_old_high_but_never_crosses_into_new_day(self):
        for offset in (-F, 0):
            self.setUp()
            end = D+W.DAY
            self.feed.data[D] = setup(D)
            self.feed.data[end+offset] = candle(end+offset, high=102, close=101)
            self.step(0, 5, 1425)
            events = self.step(1440, 1445, 1455)
            self.assertEqual([r["kind"] for r in events], ["restart_break"] if offset == -F else [])
            self.assertFalse(self.state["restart"]["pending_break"])

    def test_expired_early_cancels_follow_up_and_expired_break_is_not_sent(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
            path = Path(tmp)/"paper.json"
            for expire_first in (True, False):
                self.setUp()
                self.feed.data.update({D: setup(D), D+F: candle(D+F, high=102, close=101)})
                self.state["outbox"] = self.step(0, 5)
                with patch.object(cli, "now_ms", return_value=D+F+(M if expire_first else 2000)):
                    self.assertEqual(cli.emit(path, self.state), not expire_first)
                events = self.step(10, 15)
                if expire_first:
                    self.assertEqual(events, [])
                    continue
                self.state["outbox"] = events
                with patch.object(cli, "now_ms", return_value=D+2*F+M):
                    self.assertFalse(cli.emit(path, self.state))
                self.assertEqual(self.state["restart"]["break_expired"], 1)
            self.assertIn("北京时间", out.getvalue())
            self.assertNotIn("突破确认", out.getvalue())

    def test_off_log_and_skipped_first_are_never_replayed(self):
        self.feed.data.update({D: setup(D), D+2*F: setup(D+2*F)})
        self.assertFalse(self.step(0, 5, mode="off"))
        self.assertNotIn("restart", self.state)
        self.assertEqual(self.feed.calls, [("panel", D)])
        self.assertFalse(self.step(15))
        self.state = B.initial()
        self.assertFalse(self.step(0, 5, mode="log"))
        self.assertFalse(self.step(5, 10, 15))
        self.assertEqual(B.status(self.state)["restart_watch"]["selected"], 1)
        self.state = B.initial()
        self.assertFalse(self.step(0, 10, 15))

    def test_liquidity_both_yesterday_and_latest_quarter(self):
        self.feed.data[D] = setup(D)
        for t in range(D-100*F, D, F):
            self.feed.data[t] = candle(t, volume=5000)
        self.assertFalse(self.step(0, 5))
        self.assertFalse(self.state["restart"]["watch"])
        self.setUp()
        for t in range(D, D+60*F, F):
            self.feed.data[t] = candle(t, volume=5000)
        self.feed.data[D+60*F] = setup(D+60*F)
        self.assertFalse(self.step(300, 305))
        self.assertGreater(self.state["restart"]["pool"][SYM]["volume"], W.LIQUID)
        self.assertFalse(self.state["restart"]["watch"])

    def test_shared_lite_fetch_even_without_a_lite_pick(self):
        self.feed.data[D] = setup(D)
        event, = self.step(0, 5, lite="notify")
        self.assertEqual(event["kind"], "restart")
        self.assertEqual(self.feed.calls, [("panel", D), ("batch", D+F, 1)])

    def test_regular_watch_bars_are_reused_without_waiting_for_network(self):
        self.step(0)
        self.state["queue"] = [dict(symbol=SYM, checked=D+F, five=[setup(D)])]
        self.state["outbox"] = [dict(kind="entry")]
        W.scan(self.state, self.feed, D+F, lambda: D+F+2000, None, False)
        self.assertEqual([r["kind"] for r in self.state["outbox"]], ["entry", "restart"])
        self.assertEqual(self.feed.calls, [("panel", D)])

    def test_failed_cold_history_has_a_bounded_retry_and_resumes_next_quarter(self):
        self.step(540)
        with patch.object(self.feed, "lite_bars", side_effect=OSError("unavailable")) as fetch:
            self.assertFalse(self.step(541, 542, 543, 544, 545, 546))
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual(B.status(self.state)["restart_watch"]["deferred_history"], [SYM])
        self.step(555, 556, 570)
        self.assertEqual(self.state["restart"]["watch"], [SYM])
        self.assertFalse(B.status(self.state)["restart_watch"]["deferred_history"])

    def test_deadline_and_missing_chart_leave_regular_outbox_intact(self):
        self.step(0)
        event = dict(kind="entry", symbol="ALT")
        self.state["outbox"] = [event]
        B.restart_tick(self.state, self.feed, D+F, lambda: D+F+2000, None, {}, False)
        self.assertEqual(self.state["restart"]["incomplete"], 1)
        B.restart_tick(self.state, self.feed, D+F, lambda: D+F+15_000, None, {SYM: [setup(D)]}, False)
        self.assertEqual(self.state["restart"]["failures"], 1)
        self.assertEqual(self.state["outbox"], [event])
        self.assertEqual(self.feed.calls, [("panel", D)])

    def test_cold_start_bootstrap_waits_for_idle_and_does_not_replay(self):
        start = D+540*M
        self.feed.data[start] = setup(start)
        self.assertFalse(self.step(540))
        self.assertEqual(self.state["restart"]["todo"], [SYM])
        self.assertFalse(self.step(541, 542, 545, 555))
        self.assertEqual(self.feed.calls, [("panel", start), ("batch", D, W.BARS), ("panel", start+B.Q)])
        self.assertEqual(self.state["restart"]["checked"], [SYM])
        self.assertFalse(self.state["restart"]["watch"])

    def test_last_bar_of_old_day_uses_old_peak_before_bjt_rotation(self):
        self.feed.data[D+W.DAY-F] = setup(D+W.DAY-F)
        event, = self.step(0, 1425, 1440, 1440)
        self.assertEqual(event["observation"]["day"], D)
        info = self.state["restart"]
        self.assertEqual((info["day"], info["seen"], info["selected"]), (D+W.DAY, [], 1))

    def test_missing_data_and_rate_limits_do_not_create_a_paper_failure(self):
        self.step(0)
        with patch.object(self.feed, "lite_bars", side_effect=TimeoutError("deadline")):
            self.assertFalse(self.step(5))
        self.assertEqual(self.state["restart"]["failures"], 1)
        self.assertFalse(self.state["last_errors"])
        self.feed.retry_after = D+B.Q
        self.assertFalse(self.step(10))
        self.assertEqual(self.feed.calls, [("panel", D)])

    def test_recovery_suppresses_expired_or_disabled_only(self):
        self.feed.data[D] = setup(D)
        event, = self.step(0, 5)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(StringIO()) as out:
            path = Path(tmp)/"paper.json"
            for mode, delay, result in (("notify", M, False), ("off", 0, False),
                                        ("log", 0, False), ("notify", 2000, True)):
                self.state["outbox"] = [event.copy()]
                with patch.object(cli, "now_ms", return_value=D+F+delay):
                    self.assertEqual(cli.emit(path, self.state, restart=mode), result)
            self.assertIn("人工观察", out.getvalue())
            report = B.status(self.state)["restart_watch"]
            self.assertEqual((report["expired"], report["suppressed"], report["output"]), (1, 2, 1))

    def test_a_b_trend_at_confirmation_and_guide_leave_ledger_unchanged(self):
        def replay(opened, mode, guide):
            self.setUp()
            self.feed.regular = True
            self.feed.opened = opened
            for n in range(1, 6):
                self.feed.minutes[T+n*M] = bar(T+n*M, 100.2, 100.7, 99.8,
                                               99.9 if n == 5 else 100.2, buy=.4)
            self.feed.data[T-2*F] = candle(T-2*F, high=102, close=101)
            self.feed.data[T-F] = candle(T-F, high=101, close=99)
            # The first five-minute candle at T closes back above the level.
            event, = self.step(0, 480, 485, 486, 487, mode=mode, guide=guide)
            ledger = [self.state[k] for k in ("positions", "pending", "closed", "skipped", "entry_checks")]
            return event, ledger

        for opened, kind in ((99.9, "entry"), (98.8, "watch_b")):
            baseline, ledger = replay(opened, "off", None)
            logged, logged_ledger = replay(opened, "log", None)
            self.assertEqual(baseline["text"], logged["text"])
            self.assertEqual(ledger, logged_ledger)
            event, new = replay(opened, "notify", RiskGuide())
            self.assertEqual(new, ledger)
            self.assertEqual(event["kind"], kind)
            self.assertIn("收上后回落又收复", event["text"])
            self.assertIn("主动买入 40.0%", event["text"])
            self.assertEqual(event["restart_context"]["at"], T+F)
            self.assertEqual(event["risk_guide"]["reference"], opened)
            self.assertEqual(B.status(self.state)["risk_guide"]["margin_u"], 250)


class GuideTests(unittest.TestCase):
    def test_recheck_explicit_cli_opt_in(self):
        with patch("sys.argv", ["paper", "--restart-watch", "notify", "--restart-recheck"]), \
                patch.object(cli, "run") as run:
            cli.main()
        self.assertTrue(run.call_args.kwargs["recheck"])
        with patch("sys.argv", ["paper", "--restart-recheck"]), redirect_stderr(StringIO()), \
                self.assertRaises(SystemExit):
            cli.main()

    def test_power_short_and_mirrored_long(self):
        for side, sign in (("空", -1), ("多", 1)):
            item = dict(text="")
            RiskGuide().annotate(item, dict(side=side, opened=.13195, risk=.00367))
            r = item["risk_guide"]
            self.assertAlmostEqual(r["initial_loss_u"], 34.77, places=2)
            for key, u in (("breakeven_trigger", 25), ("lock_trigger", 100),
                           ("lock_stop", 50), ("reduce_threshold", 200)):
                self.assertAlmostEqual((r[key]/.13195-1)*1250*sign, u)
            self.assertNotIn("超预算", item["text"])

    def test_loss_budget_is_not_an_instruction_to_widen_stops(self):
        row = dict(side="多", opened=100, risk=7)
        item = dict(text="")
        RiskGuide(margin_u=200, risk_u=60, breakeven_u=20).annotate(item, row)
        self.assertEqual(row["risk"], 7)
        self.assertIn("超预算", item["text"])
        self.assertEqual(item["risk_guide"]["breakeven_trigger"], 102)
        self.assertEqual(item["risk_guide"]["initial_loss_u"], 70)

    def test_cli_defaults_override_and_invalid_settings(self):
        args = ["paper", "--risk-guide", "--restart-watch", "notify", "--margin-u", "300",
                "--risk-u", "90", "--breakeven-u", "30"]
        with patch("sys.argv", args), patch.object(cli, "run") as run:
            cli.main()
        self.assertEqual(run.call_args.kwargs["restart"], "notify")
        self.assertEqual(run.call_args.kwargs["guide"], RiskGuide(margin_u=300, risk_u=90, breakeven_u=30))
        for invalid in (["--margin-u", "300"], ["--risk-guide", "--margin-u", "nan"],
                        ["--risk-guide", "--leverage", "0"], ["--risk-guide", "--lock-u", "100"],
                        ["--risk-guide", "--breakeven-u", "120"], ["--risk-guide", "--reduce-u", "1300"]):
            with patch("sys.argv", ["paper"]+invalid), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                cli.main()
