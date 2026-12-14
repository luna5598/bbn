"""Regression tests for independent entry clocks, stop eligibility and matched fills."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import rr_timing as R
from fetch_market import FIVE, Q

T = R.utc_day("2026-03-06")


def bar(t, op=100, high=101, low=99, close=100, share=.5, volume=100):
    return [t, op, high, low, close, 0, t+FIVE-1, volume, 0, 0, volume*share]


def source(down=False):
    return dict(symbol="BTCUSDT", level=100, signal_ts=T, side="空" if down else "多",
                kind="downside" if down else "radar", change_24h_pct=-10 if down else 10,
                impulse_quote_per_5m=200)


def signals(bars, end, down=False):
    return {r["route"]: r for r in R.signals(source(down), {b[0]: b for b in bars}, end)}


class ConfirmationTests(unittest.TestCase):
    def test_downside_warning_precedes_reclaim(self):
        bars = [bar(T-FIVE, close=99, share=.3), bar(T, 99, 100, 98, 99.5, .6),
                bar(T+FIVE, 99.5, 102, 99, 101, .6)]
        self.assertNotIn(R.RECLAIM, signals(bars, T+2*FIVE-1, True))
        result = signals(bars, T+2*FIVE, True)
        self.assertFalse(result[R.FADE]["confirmed_filter"])
        self.assertEqual(result[R.RECLAIM]["warning_ts"], T+FIVE)
        self.assertTrue(result[R.RECLAIM]["confirmed_filter"])
        bars[1][10] = 50
        self.assertFalse(signals(bars, T+2*FIVE, True)[R.RECLAIM]["confirmed_filter"])

    def test_upside_warning_before_first_loss_only(self):
        bars = [bar(T-FIVE, high=103, close=102, share=.7),
                bar(T, 102, 103, 100.5, 101, .4), bar(T+FIVE, 101, 102, 98, 99)]
        self.assertTrue(signals(bars, T+2*FIVE)[R.LOSS]["confirmed_filter"])
        self.assertNotIn(R.LOSS, signals(bars, T+FIVE))
        self.assertFalse(signals([bar(T, close=99)], T+FIVE)[R.LOSS]["confirmed_filter"])

    def test_retest_buy_strength_is_observable_at_confirmation(self):
        for share, passed in ((.5, False), (.55, False), (.6, True)):
            bars = [bar(T-FIVE), bar(T, 101, 102, 99, 101, .55), bar(T+FIVE, 101, 104, 101, 103, share)]
            self.assertEqual(signals(bars, T+2*FIVE)[R.RETEST]["confirmed_filter"], passed)

    def test_market_direction_and_clock(self):
        peers = {str(i): 1 for i in range(24)}
        moves = {T: peers, T+Q: {k: -1 for k in peers}}
        self.assertEqual(R.market_at(moves, "X", T+Q-1), "broad_up")
        self.assertEqual(R.market_at(moves, "1", T+Q-1), "unknown")
        self.assertEqual(R.market_group("多", "broad_down"), "opposed")
        self.assertEqual(R.market_group("空", "broad_down"), "aligned")
        self.assertEqual(R.market_group("空", "mixed"), "mixed")


class ClockTests(unittest.TestCase):
    def setUp(self):
        self.grid = {t: bar(t) for t in range(T-FIVE, T+R.HOLD+FIVE, FIVE)}
        self.row = dict(symbol="BTCUSDT", side="多", signal_ts=T, decision_ts=T, atr=1)

    def test_late_volume_never_controls_the_immediate_fill(self):
        self.grid[T+FIVE][7] = 0
        first, _ = R.fills(self.row, self.grid, T+R.DAY, 0)
        self.assertEqual(first["candle"]["entry_ts"], T)
        self.assertEqual(first["atr1"]["target_price"], 102.5)
        self.assertEqual(first["atr2"]["target_price"], 105)
        late, status = R.fills(self.row, self.grid, T+R.DAY, 5)
        self.assertEqual((late, status), ({}, "no_entry_volume"))

    def test_candle_stop_independent_of_invalid_two_atr_stop(self):
        # A large historical ATR may make a 2 ATR long stop non-positive.
        self.grid[T-FIVE] = bar(T-FIVE, low=75)
        orders, _ = R.fills(dict(self.row, atr=60), self.grid, T+R.DAY, 5)
        self.assertEqual(set(orders), {"atr1", "candle"})
        self.assertEqual(orders["candle"]["stop_price"], 60)
        self.assertEqual(orders["candle"]["target_price"], 200)

    def test_wait_changes_risk_distance_and_can_cancel_candle_only(self):
        self.grid[T+FIVE] = bar(T+FIVE, 103, 104, 99, 100)
        now, _ = R.fills(self.row, self.grid, T+R.DAY, 0)
        later, _ = R.fills(self.row, self.grid, T+R.DAY, 5)
        self.assertIn("candle", now)
        self.assertNotIn("candle", later)
        self.assertEqual(later["atr1"]["entry_ts"], T+FIVE)
        self.assertEqual(later["atr1"]["target_price"], 105.5)

    def test_pairs_reject_wrong_clock_or_duplicates(self):
        first = dict(self.row, entry_ts=T, R=-1, reason="stop")
        late = dict(first, entry_ts=T+FIVE, R=2.5, reason="tp")
        stats = R.pairs([first, dict(first, symbol="ETHUSDT")], [late])
        self.assertEqual(stats["matched"], 1)
        self.assertEqual(stats["immediate_only"], 1)
        self.assertEqual(stats["mean_delta_R"], -3.5)
        with self.assertRaises(ValueError):
            R.pairs([first], [first])
        with self.assertRaises(ValueError):
            R.pairs([first, first], [])
        self.assertIsNone(R.pairs([], [])["mean_delta_R"])

    def test_subsets_do_not_share_unconfirmed_orders(self):
        rows = [dict(route=R.LOSS, confirmed_filter=flag, market_group="opposed") for flag in (True, False)]
        groups = dict(R.arms(rows, True))
        self.assertEqual(groups[R.LOSS], rows)
        self.assertEqual(groups["fade_loss"], rows[:1])
        self.assertEqual(groups["combined"], rows[:1])
        self.assertEqual(groups["rally_loss_opposed"], rows)
