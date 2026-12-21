"""Closed-bar reference stops and shadow comparison for US open alerts."""
from dataclasses import replace
import unittest

from bn_phase_engine import us_open_risk as risk
from bn_phase_engine.us_open import Bar

WIDE = Bar(100, 101, 99, 100, 10000, 10, 6000)
QUIET = replace(WIDE, high=100.1, low=99.9)


def watch(side=1, bars=None, step=0):
    rows = bars or [WIDE]*6
    return risk.start(dict(close=100, side=side), rows, len(rows), 250, step)


class References(unittest.TestCase):
    def test_gap_true_range_clamps_and_missing_trade(self):
        bars = [replace(WIDE, close=101)] + [QUIET]*5
        self.assertAlmostEqual(risk.distance(bars, 100), .02)
        bars[0] = replace(WIDE, high=104, close=104)
        self.assertAlmostEqual(risk.distance(bars, 100), .0392)
        self.assertEqual(watch()["initial"], -75)
        self.assertIsNone(watch(bars=[QUIET]*5))
        self.assertIsNone(watch(bars=[WIDE]*5 + [replace(WIDE, trades=0)]))

    def test_protection_both_sides_only_applies_after_close(self):
        for side in (1, -1):
            w, bars = watch(side), [WIDE]*6
            for close, extreme, expected in [(1, 2, 5), (2, 2, 10), (8, 9, 50)]:
                op, end = bars[-1].close, 100+side*extreme
                bars.append(replace(WIDE, op=op, high=max(op, end), low=min(op, end),
                                    close=100+side*close))
                update = risk.advance(w, bars)
                self.assertEqual(update["stop"], expected)
                self.assertAlmostEqual(update["price"], 100+side*expected/12.5)
            bars.append(WIDE)
            self.assertEqual(risk.advance(w, bars)["reason"], "触及原线")
            self.assertFalse(risk.active(w))

    def test_old_stop_precedes_profit_and_no_retroactive_fill(self):
        w = watch()
        self.assertEqual(risk.advance(w, [WIDE]*6+[replace(WIDE, low=94, high=112)])["stop"], -75)
        w = watch()
        event = risk.advance(w, [WIDE]*6+[replace(WIDE, high=103)])
        self.assertEqual(event["reason"], "收盘已越过新线")
        self.assertFalse(risk.active(w))

    def test_rolling_only_tightens_ladder_independent_and_silent(self):
        w = watch()
        rows = [WIDE]*6+[QUIET]*5
        self.assertEqual(risk.advance(w, rows)["stop"], -25)
        self.assertEqual(w["ladder"]["stop"], -37.5)
        rows.extend([WIDE]*10)
        self.assertIsNone(risk.advance(w, rows))
        self.assertEqual(w["ladder"]["stop"], -25)
        self.assertEqual(w["atr"]["stop"], -25)
        rows.extend([QUIET]*45)
        self.assertEqual(risk.advance(w, rows)["reason"], "跟踪到期")
        self.assertEqual(w["through"], 66)
        self.assertFalse(risk.active(w))
        self.assertIsNone(risk.advance(w, rows))

    def test_small_changes_accumulate_before_moving_line(self):
        rows = [replace(WIDE, high=100.5, low=99.5)]*6
        w = watch(bars=rows, step=10)
        rows.append(replace(WIDE, high=100.25, low=99.75))
        self.assertIsNone(risk.advance(w, rows))
        self.assertEqual(w["atr"]["stop"], -50)
        rows.append(rows[-1])
        self.assertEqual(risk.advance(w, rows)["stop"], -40)

    def test_gap_reports_end_once_and_preserves_shadow(self):
        w = watch(bars=[QUIET]*6)
        rows = [QUIET]*6+[replace(WIDE, low=97), QUIET]
        self.assertIn("补记开盘第7分钟", risk.advance(w, rows)["reason"])
        self.assertIsNone(risk.advance(w, rows))
        self.assertEqual(w["atr"]["end"], 7)
        self.assertTrue(risk.active(w))
        self.assertIsNone(risk.advance(w, rows+[replace(WIDE, low=90)]))
        self.assertFalse(risk.active(w))

    def test_sector_same_batch_active_direction_and_window(self):
        w = watch()
        group = {"NVDAUSDT": w, "AMDUSDT": watch(), "MUUSDT": watch(-1),
                 "TSMUSDT": watch(), "METAUSDT": watch()}
        group["TSMUSDT"]["atr"]["end"] = 7
        self.assertEqual(risk.adjacent("NVDAUSDT", w, group), ["AMDUSDT"])
        w["start"] += 10
        self.assertEqual(risk.adjacent("NVDAUSDT", w, group), ["AMDUSDT"])
        w["start"] += 1
        self.assertFalse(risk.adjacent("NVDAUSDT", w, group))
