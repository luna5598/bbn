"""Regime observations, separate outcome labels, and counterfactual capacity."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import regime_check as R
from tests.test_first_move import M, T, bar


def sample(side="空", ts=T, **features):
    env = dict(market="broad_up", price_pct=4., oi_pct=1., buy=.3)
    return dict(symbol="XUSDT", signal_ts=ts-10*M, warning_ts=ts-5*M, decision_ts=ts,
                entry_ts=ts+M, grade="A", side=side, route="fade_loss" if side == "空" else "fade_reclaim",
                order=0, context=dict(env, **features), fixed_race=1, held_first=True,
                moves=R.F.first_moves([(0., .7, -.1, .51)]),
                outcomes={R.G.POLICY: dict(R=-1., minute=5, armed=None, reason="initial")})


class RegimeTests(unittest.TestCase):
    def test_published_boundary_is_floored_before_subtraction(self):
        self.assertEqual(R.lagged(T+4*M), T-5*M)
        self.assertEqual(R.lagged(T+5*M), T)
        prior = {T-65*M: 10, T-5*M: 12, T: 1}
        c = R.context("X", T+4*M, {}, prior, prior, .4)
        self.assertEqual(c["lagged_ts"], T-5*M)
        self.assertEqual(c["quarter"], T)
        self.assertAlmostEqual(c["price_pct"], 20.)
        self.assertAlmostEqual(c["oi_pct"], 20.)

    def test_breadth_excludes_self_and_needs_24_others(self):
        peers = {i: i < 15 for i in range(25)}
        peers["X"] = False
        c = R.context("X", T, peers, {}, {}, None)
        self.assertEqual((c["market"], c["up"], c["peers"]), ("broad_up", 15, 25))
        peers["X"] = True
        del peers[0], peers[1]
        self.assertEqual(R.context("X", T, peers, {}, {}, None)["market"], "unknown")

    def test_majority_rule_is_short_only_and_handles_boundaries(self):
        self.assertTrue(R.skip_short(sample()))
        self.assertFalse(R.skip_short(sample("多")))
        self.assertFalse(R.skip_short(sample(price_pct=0)))
        self.assertFalse(R.skip_short(sample(oi_pct=0)))
        self.assertTrue(R.skip_short(sample(buy=.5, price_pct=0)))
        self.assertTrue(R.skip_short(sample(buy=.5, market="mixed")))
        self.assertFalse(R.skip_short(sample(market="broad_down")))
        self.assertTrue(R.skip_short(sample(oi_pct=-3), "breadth"))

    def test_missing_input_does_not_trigger_a_veto(self):
        for change in (dict(market="unknown"), dict(oi_pct=None), dict(price_pct=None), dict(buy=None)):
            row = sample(**dict({"buy": .8}, **change))
            self.assertEqual(R.vote_label(row), "unknown")
            self.assertFalse(R.skip_short(row))
        c = R.context("X", T, {}, {}, {T-5*M: 0, T-65*M: 10}, None)
        self.assertIsNone(c["oi_pct"])
        self.assertIsNone(c["price_pct"])

    def test_taker_volume_weighted_and_post_entry_cannot_change_filter(self):
        grid = {T-i*M: bar(T-i*M, buy=.9, volume=10) for i in range(1, 6)}
        grid[T-M] = bar(T-M, buy=.2, volume=100)
        grid[T] = bar(T, buy=1, volume=5000)
        row = dict(sample(), risk=1, opened=100)
        for close, held in ((99.5, True), (99.51, False)):
            grid[T+M] = bar(T+M, high=100.1, low=99.3, close=close)
            buy, tag = R.minute_inputs(row, grid)
            self.assertAlmostEqual(buy, 56/140)
            self.assertIs(tag, held)
            row["held_first"] = held
            self.assertTrue(R.skip_short(row))
        grid[T+M] = bar(T+M, high=100.1, low=99.9)
        with self.assertRaisesRegex(ValueError, "First touch"):
            R.minute_inputs(row, grid)

    def test_touch_deadline_includes_one_minute_delay(self):
        row = dict(sample("多"), risk=1, opened=100)
        grid = {T-i*M: bar(T-i*M, volume=0) for i in range(1, 6)}
        row["moves"]["race"] = 15
        self.assertEqual(R.minute_inputs(row, grid), (None, None))
        row["moves"]["race"] = 14
        grid[T+14*M] = bar(T+14*M, close=100.5)
        self.assertEqual(R.minute_inputs(row, grid), (None, True))
        row["moves"]["race"] = -1
        self.assertEqual(R.minute_inputs(row, grid), (None, None))

    def test_first_close_separates_automatic_protection_and_exit(self):
        row = sample()
        self.assertEqual(R.first_close_label(row), "held")
        row["outcomes"][R.G.POLICY]["armed"] = 1
        self.assertEqual(R.first_close_label(row), "immediate")
        row["outcomes"][R.G.POLICY]["minute"] = 1
        self.assertEqual(R.first_close_label(row), "exited")

    def test_rerun_can_admit_previously_blocked_trade(self):
        a, b = sample(), sample("多", T+M)
        books = R.ledgers([b, a])
        self.assertEqual(books["baseline"], [a])
        self.assertEqual(books["guard"], [b])
        delta = R.changes(books["baseline"], books["guard"])
        self.assertEqual((delta["removed"]["n"], delta["added"]["n"]), (1, 1))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            R.changes([a, a], [])

    def test_empty_summary_and_unknown_factors_are_explicit(self):
        out = R.evaluate([], T, T+R.H)
        self.assertIsNone(out["books"]["guard"]["all"]["mean_R"])
        self.assertFalse(out["first"])
        self.assertEqual(R.flow_label(sample(buy=None)), "unknown")
        self.assertEqual(R.flow_label(sample(buy=.5)), "price_up_oi_up_buy")
