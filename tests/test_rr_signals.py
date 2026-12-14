"""Check causal confirmation, modeled payoff, gap risk and denominator handling."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import rr_signals as R
from fetch_market import FIVE

T = R.utc_day("2026-03-06")
BASE = dict(fee_pct=.05, slippage_pct=.05)


def bar(t, opened=100, high=101, low=99, close=100, buy=.4):
    return [t, opened, high, low, close, 0, t+FIVE-1, 100, 0, 0, 100*buy]


def rejection(bars, now):
    source = dict(symbol="XUSDT", signal_ts=T, kind="short", level=100)
    return [r["decision_ts"] for r in R.candidates(source, {b[0]: b for b in bars}, now)
            if r["route"] == R.REJECT]


class FixedRatioTests(unittest.TestCase):
    def test_net_target_both_sides(self):
        for side, sign in (("多", 1), ("空", -1)):
            stop, take = R.levels(100, side, 2, BASE)
            self.assertEqual(stop, 100-sign*2)
            self.assertGreater(sign*(take-100), 5)
            loss = -R.price_costs(100, stop, side, **BASE)["net_before_funding_pct"]
            profit = R.price_costs(100, take, side, **BASE)["net_before_funding_pct"]
            self.assertAlmostEqual(profit/loss, 2.5)
            self.assertAlmostEqual(R.levels(100, side, 2, dict(fee_pct=0, slippage_pct=0))[1],
                                   100+5*sign)

    def test_nonpositive_stop_or_target_never_scheduled(self):
        self.assertIsNone(R.levels(100, "多", 100, BASE))
        self.assertIsNone(R.levels(100, "空", 40, BASE))

    def test_confirmed_rejection_needs_a_later_closed_bar(self):
        loss = bar(T, close=99)
        test = bar(T+FIVE, high=100, close=99)
        self.assertEqual(rejection([loss, test], T+2*FIVE-1), [])
        self.assertEqual(rejection([loss, test], T+2*FIVE), [T+2*FIVE])
        for skip in (bar(T+FIVE, close=99, buy=.5), bar(T+FIVE, 99, 99, 98, 98)):
            self.assertEqual(rejection([loss, skip], T+2*FIVE), [])

    def test_reclaim_and_deadline_cancel(self):
        bars = [bar(T, close=99), bar(T+FIVE), bar(T+2*FIVE, close=99)]
        self.assertEqual(rejection(bars, T+3*FIVE), [])
        bars = [bar(T+i*FIVE, 99, 99, 98, 98) for i in range(6)]+[bar(T+6*FIVE, close=99)]
        self.assertEqual(rejection(bars, T+7*FIVE), [])
        bars[5] = bar(T+5*FIVE, close=99)
        self.assertEqual(rejection(bars, T+7*FIVE), [T+6*FIVE])

    def test_confirmation_stop_uses_closed_bar_and_rejects_gaps(self):
        for side, gap in (("多", 98), ("空", 102)):
            event = dict(side=side, decision_ts=T, atr=1)
            self.assertEqual(R.candle_distance(event, bar(T-FIVE), 100), 1.25)
            self.assertIsNone(R.candle_distance(event, bar(T-FIVE), gap))
            self.assertIsNone(R.candle_distance(event, bar(T-FIVE), 200-gap))
            with self.assertRaises(ValueError):
                R.candle_distance(event, bar(T), 100)

    def test_collision_gap_timeout_and_no_trailing(self):
        def simulate(side, first, second):
            event = dict(entry_ts=T, side=side, stop_distance=2, trail_distance=3)
            path = [first, second]+[bar(T+i*FIVE) for i in range(2, R.HOLD//FIVE)]
            order = R.fixed_exit(event, path, T+R.HOLD, BASE)
            self.assertIsNone(order["trail_distance"])
            x = order["execution"]
            return x["reason"], x["exit_price"]
        for side, stop in (("多", 98), ("空", 102)):
            self.assertEqual(simulate(side, bar(T, high=110, low=90), bar(T+FIVE)), ("stop", stop))
        self.assertEqual(simulate("多", bar(T), bar(T+FIVE, 95, 97, 94, 96)), ("stop", 95))
        self.assertEqual(simulate("空", bar(T), bar(T+FIVE, 90, 92, 89, 90)), ("tp", 90))
        self.assertEqual(simulate("多", bar(T, high=105, close=104), bar(T+FIVE)), ("hold", 100))

    def test_timeout_is_not_a_target(self):
        rows = [dict(reason=r, R=x) for r, x in (("tp", 2.5), ("stop", -1),
                                                ("hold", .5), ("hold", -.25))]
        status = R.outcomes(rows)
        self.assertEqual(status["tp_pct"], 25)
        self.assertEqual(status["resolved_tp_pct"], 50)
        self.assertEqual(status["hold_wins"], 1)
        self.assertIsNone(R.outcomes(rows[2:])["resolved_tp_pct"])
        self.assertIsNone(R.outcomes([])["tp_pct"])
        with self.assertRaises(ValueError):
            R.outcomes([dict(reason="trailing_stop", R=1)])


class HistoricalScreenTests(unittest.TestCase):
    def setUp(self):
        import rr_probability as model
        self.ml = model
        self.event = dict(atr=1, route="retest", side="多", entry_ts=T-2*FIVE, signal_ts=T-3*FIVE,
                          level=99, stop_price=98, target_price=106, taker_buy_ratio=.61, quote_24h=1e7,
                          execution=dict(fill_price=100, reason="tp", exit_price=106, exit_ts_max=T))
        self.loss = dict(self.event, execution=dict(self.event["execution"], reason="stop", exit_price=98))
        self.query = dict(self.event, entry_ts=T+FIVE, signal_ts=T, execution=dict(fill_price=100))

    def test_no_exit_needed_to_predict_and_no_mixed_routes(self):
        model = self.ml.fit([self.event]*30+[self.loss]*70, BASE, T)
        pred = self.ml.estimate(model, self.query)
        self.assertTrue(pred["accepted"])
        self.assertEqual(pred["hits"], 30)
        self.assertEqual(pred, self.ml.estimate(model, dict(self.query, execution=self.loss["execution"])))
        self.assertIsNone(self.ml.estimate(model, dict(self.query, route="near_high")))

    def test_neighbors_use_only_prior_data_and_need_both_checks(self):
        self.assertIsNone(self.ml.estimate(self.ml.fit([self.event]*99, BASE, T), self.query))
        for bad_end in (T-FIVE, T+90*self.ml.DAY):
            with self.assertRaises(ValueError):
                self.ml.fit([self.loss], BASE, bad_end)
        distant = dict(self.event, quote_24h=1e10)
        model = self.ml.fit([distant]*50+[self.event]*29+[self.loss]*71, BASE, T)
        prediction = self.ml.estimate(model, self.query)
        self.assertEqual(prediction["hits"], 29)
        self.assertFalse(prediction["accepted"])
        cost = dict(fee_pct=.5, slippage_pct=.5)
        model = self.ml.fit([self.event]*31+[self.loss]*69, cost, T)
        self.assertFalse(self.ml.estimate(model, self.query)["accepted"])

    def test_prior_file_must_match_and_precede_the_current_period(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        with TemporaryDirectory() as tmp:
            prior = Path(tmp)
            (prior/"rr_trades.json.gz").write_bytes(b"wrong file")
            data = dict(start=T, stop_mode="candle", snapshot_sha256="one",
                        config={"scenarios": [dict(name="double_cost", **BASE)]})
            meta = dict(data, start=T-90*self.ml.DAY, end=T, target_R=2.5, trades_sha256="different")
            with patch.object(R.P, "read", return_value=meta):
                with self.assertRaisesRegex(ValueError, "does not match"):
                    self.ml.screen(data, prior)
                for change in (dict(end=T+FIVE), dict(snapshot_sha256="two"), dict(screen={}),
                               dict(target_R=2), dict(stop_mode="atr")):
                    with patch.object(R.P, "read", return_value={**meta, **change}):
                        with self.assertRaisesRegex(ValueError, "preceding"):
                            self.ml.screen(data, prior)


class ZeroCostTests(unittest.TestCase):
    def test_distances_and_run_folders_are_independent(self):
        zero = R.execution_plan(True)["scenarios"]
        self.assertEqual(zero, [dict(name="base", fee_pct=0, slippage_pct=0)])
        self.assertEqual(len(R.execution_plan(False)["scenarios"]), 2)
        self.assertEqual(R.levels(100, "空", 2, zero[0]), (102, 95))
        self.assertEqual(R.levels(100, "多", 2, zero[0]), (98, 105))
        self.assertIsNone(R.levels(100, "空", 40, zero[0]))
        folders = {R.result_dir(Path("run"), "candle", free, down)
                   for free in (True, False) for down in (True, False)}
        self.assertEqual(len(folders), 4)
        self.assertIn(Path("run/candle"), folders)

    def test_earlier_target_can_change_exit_reason(self):
        event = dict(entry_ts=T, side="多", stop_distance=2)
        path = [bar(T, high=105), bar(T+FIVE, low=98)]
        path.extend(bar(T+i*FIVE) for i in range(2, R.HOLD//FIVE))
        self.assertEqual(R.fixed_exit(event, path, T+R.HOLD, BASE)["execution"]["reason"], "stop")
        zero = R.execution_plan(True)["scenarios"][0]
        self.assertEqual(R.fixed_exit(event, path, T+R.HOLD, zero)["execution"]["reason"], "tp")

    def test_screen_uses_no_stress_cost_on_zero_run(self):
        import rr_probability as model
        from unittest.mock import patch
        meta = dict(start=T-90*R.DAY, end=T, stop_mode="candle", target_R=2.5,
                    zero_cost=True, config=R.execution_plan(True), trades_sha256="abc", snapshot_sha256="x")
        e = dict(atr=1, route="retest", side="多", entry_ts=T-2*FIVE, signal_ts=T-3*FIVE,
                 level=99, stop_price=98, target_price=105, taker_buy_ratio=.6, quote_24h=1e7,
                 execution=dict(fill_price=100, reason="tp", exit_price=105, exit_ts_max=T))
        loss = dict(e, execution=dict(e["execution"], reason="stop", exit_price=98))
        current = dict(e, entry_ts=T+FIVE, signal_ts=T, execution=dict(fill_price=100))
        data = dict(meta, start=T, counts={"retest": {}}, events=[current])
        with patch.object(R.P, "read", return_value=meta), patch.object(
                model, "checked_orders", return_value=[e]*30+[loss]*70):
            result = model.screen(data, Path("prior"))
            estimate = result["events"][0]["prior_estimate"]
            self.assertAlmostEqual(estimate["mean_R"], .05)
            self.assertNotIn("stress_mean_R", estimate)
            for change in (dict(zero_cost=False), dict(downside_longs=True)):
                with self.assertRaises(ValueError):
                    model.screen(dict(data, **change), Path("prior"))

    def test_frozen_matching_uses_plan_not_outcome(self):
        import rr_probability as model
        from unittest.mock import patch
        event = dict(symbol="ABCUSDT", route="near_high", side="多", signal_ts=T, decision_ts=T,
                     entry_ts=T+FIVE, stop_price=98, execution=dict(fill_price=100, reason="tp"))
        old = dict(event, execution=dict(fill_price=100, reason="stop"))
        meta = dict(start=T, end=T+R.DAY*90, snapshot_sha256="x", stop_mode="candle", target_R=2.5,
                    screen={}, config=R.execution_plan(False), trades_sha256="abc")
        data = dict(meta, zero_cost=True, config=R.execution_plan(True), events=[event])
        with patch.object(R.P, "read", return_value=meta), patch.object(
                model, "checked_orders", return_value=[old]):
            self.assertEqual(model.frozen_selection(data, Path("old"))["events"], [event])
            for events in ([], [dict(event, stop_price=99)], [dict(event, entry_ts=T)]):
                with self.assertRaises(ValueError):
                    model.frozen_selection(dict(data, events=events), Path("old"))


class DownsideLongTests(unittest.TestCase):
    def signals(self, bars, now, change=-10):
        source = dict(side="空", signal_ts=T, level=100, change_24h_pct=change, kind="downside")
        grid = {b[0]: b for b in bars}
        grid[T-FIVE] = bar(T-FIVE, 99, 99, 96, 97)
        return [(r["route"], r["decision_ts"], r["side"]) for r in R.candidates(source, grid, now)]

    def test_warning_precedes_reclaim_on_closed_bars(self):
        bars = [bar(T, 97, 99, 97, 98, .55), bar(T+FIVE, 98, 102, 98, 101, .55)]
        self.assertEqual(self.signals(bars, T+FIVE-1), [])
        self.assertEqual(self.signals(bars, T+FIVE), [("seller_fade", T+FIVE, "多")])
        self.assertEqual(self.signals(bars, T+2*FIVE),
                         [("seller_fade", T+FIVE, "多"), ("low_reclaim", T+2*FIVE, "多")])
        self.assertEqual(self.signals(bars, T+2*FIVE, -9), [("low_reclaim", T+2*FIVE, "多")])

    def test_failed_first_reclaim_and_deadline(self):
        bars = [bar(T, close=101, buy=.5), bar(T+FIVE, close=101, buy=.7)]
        self.assertEqual(self.signals(bars, T+2*FIVE), [])
        bars = [bar(T+i*FIVE, 99, 99, 97, 97) for i in range(5)]
        bars += [bar(T+5*FIVE, 97, 99, 97, 98, .7), bar(T+6*FIVE, close=101, buy=.7)]
        self.assertEqual(self.signals(bars, T+7*FIVE), [])
        bars[5] = bar(T+5*FIVE, close=101, buy=.7)
        self.assertEqual(self.signals(bars, T+6*FIVE), [("low_reclaim", T+6*FIVE, "多")])


class FollowupTests(unittest.TestCase):
    def test_same_stop_and_target_after_timeout(self):
        from rr_followup import extend
        event = dict(symbol="BTCUSDT", side="多", entry_ts=T, stop_distance=2, target_price=105,
                     execution=dict(reason="hold", fill_price=100, exit_price=100))
        trade = dict(entry_fill=100, R=0, reason="hold")
        grid = {t: bar(t) for t in range(T, T+R.DAY, FIVE)}
        for high, low, expected in [(101, 99, "hold"), (105, 99, "tp"), (105, 98, "stop")]:
            grid[T+R.HOLD] = bar(T+R.HOLD, high=high, low=low)
            row, status = extend(event, trade, grid, T+R.DAY)
            self.assertEqual((status, row["reason_24h"]), ("matched", expected))
        self.assertEqual(extend(event, trade, grid, T+R.DAY-1), (None, "incomplete"))
        grid[T] = bar(T, high=105)
        with self.assertRaises(ValueError):
            extend(event, trade, grid, T+R.DAY)

    def test_early_winners_must_also_have_full_window(self):
        from rr_followup import extend
        e = dict(symbol="BTCUSDT", side="空", entry_ts=T, stop_distance=2, target_price=95,
                 execution=dict(reason="tp", fill_price=100, exit_price=95))
        t = dict(entry_fill=100, R=2.5, reason="tp")
        self.assertIsNone(extend(e, t, {}, T+R.HOLD)[0])
        self.assertEqual(extend(e, t, {}, T+R.DAY)[0]["R_24h"], 2.5)
