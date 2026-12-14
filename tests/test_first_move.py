"""Causal confirmations, timing measurements, gap fills and dynamic stop rules."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import first_move as F
from first_move import MINUTE as M

T = F.utc_day("2026-09-02")


def bar(t, op=100, high=101, low=99, close=100, buy=.6, volume=100):
    return [t, op, high, low, close, 0, t+M-1, volume, 0, 0, buy*volume]


def watch():
    return dict(symbol="BTCUSDT", side="空", route="fade_loss", signal_ts=T-5*M, order=0,
                warning_ts=T, level=100, line=100, states={str(T): 1.}, confirm_ts=None)


class FirstMoveTests(unittest.TestCase):
    def test_warning_independent_of_later_confirmation(self):
        grid = {t: bar(t) for t in range(T-5*M, T+F.HOLD+2*M, M)}
        row = watch()
        self.assertIsNone(F.confirmation(row, grid))
        fill, status = F.simulate(row, grid, "warning", T)
        self.assertEqual((status, fill["entry_ts"]), ("eligible", T+M))
        row["confirm_ts"] = T+5*M
        self.assertEqual(fill, F.simulate(row, grid, "warning", T)[0])
        grid[T] = bar(T, close=99)
        self.assertEqual(F.confirmation(row, grid), T+M)

    def test_first_reclaim_cannot_be_replaced_by_later_success(self):
        row = dict(watch(), side="多", route="fade_reclaim")
        grid = {T: bar(T, close=101, buy=.5), T+M: bar(T+M, close=101)}
        self.assertIsNone(F.confirmation(row, grid))
        row.update(route="weak_retest", line=101)
        self.assertIsNone(F.confirmation(row, {T: bar(T, close=100)}))

    def test_decision_uses_five_completed_minutes(self):
        row = watch()
        grid = {t: bar(t) for t in range(T-5*M, T+2*M, M)}
        grid[T] = bar(T, high=999)
        self.assertEqual(F.risk_at(row, grid, T, T+M), (1.25, "eligible"))
        self.assertEqual(F.risk_at(row, grid, T+M, T+M)[1], "risk_band")
        row["states"] = {}
        self.assertEqual(F.risk_at(row, grid, T, T+M)[1], "ineligible")

    def test_deadline_includes_latency_and_same_minute_is_adverse(self):
        moves = F.first_moves([(0, .7, -.6, .6)])
        self.assertEqual(moves["race"], -1)
        self.assertTrue(moves["ambiguous"])
        row = dict(moves=moves, decision_ts=T, warning_ts=T, signal_ts=T, entry_ts=T+5*M)
        stats = F.timing_stats([row])
        self.assertEqual(stats["half_close_5m"], 0)
        self.assertEqual(stats["half_close_15m"], 1)
        self.assertEqual(stats["race_15m"], 0)
        self.assertEqual(F.first_moves([(.6, .7, -.6, .55)])["race"], 1)

    def test_wick_and_stop_are_not_a_confirmed_profit(self):
        moves = F.first_moves([(0, .8, -.1, .2), (.2, 1.2, -1.2, .9)])
        self.assertEqual(moves["half_touch"], 1)
        self.assertIsNone(moves["half_close"])
        self.assertEqual(F.exit_path([(0, 2.1, -1, .9)], 2, .5, False)["R"], -1)

    def test_trailing_activates_next_bar_and_never_reverses(self):
        stop = -1
        for price, expected in [(.95, -1), (1, 0), (1.5, .5), (1.3, .5), (2, 1), (3.4, 2)]:
            stop = F.next_stop_R(stop, price, 1, True)
            self.assertEqual(stop, expected)
        path = [(0, 1.2, -.3, 1.1), (1.1, 2.1, .1, 2), (2, 2.6, .9, 2.1)]
        result = F.exit_path(path, None, 1, True)
        self.assertEqual((result["minute"], result["reason"], result["R"]), (3, "lock", 1))
        self.assertEqual(F.exit_path(path, None, 1, False)["reason"], "hold")

    def test_gap_and_short_mirror(self):
        for side, bars in [("多", [bar(T, close=101), bar(T+M, 99.8, 101, 98)]),
                           ("空", [bar(T, close=99), bar(T+M, 100.2, 102, 99)])]:
            # The first candle must not touch the initial stop.
            bars[0][3 if side == "多" else 2] = 100
            result = F.exit_path(F.normalized(bars, side, 100, 1), None, 1, True)
            self.assertEqual((result["armed"], result["reason"], result["R"]), (1, "gap_stop", -.2))

    def test_missed_target_and_avoided_loss_are_disjoint(self):
        rows = [dict(outcomes={"be_one": dict(R=0, reason="cost", armed=1),
                               "fixed_2": dict(reason=result)}) for result in ("initial", "target", "hold")]
        stats = F.exit_stats(rows, "be_one")
        self.assertEqual((stats["avoided_initial"], stats["missed_targets"], stats["would_expire"]), (1, 1, 1))

    def test_same_symbol_cannot_reenter_until_exit(self):
        row = dict(watch(), entry_ts=T, outcomes={"trail_one": dict(minute=3)})
        rows = [dict(row, entry_ts=T+i*M) for i in range(4)]
        self.assertEqual(F.constrained(rows, "trail_one"), [rows[0], rows[3]])
