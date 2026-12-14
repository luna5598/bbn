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
