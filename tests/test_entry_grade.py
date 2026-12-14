"""Protect causal timestamps, grade comparisons, and the partial-month input adapter."""
from hashlib import sha256
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import entry_grade as G
from pack_days import pack
from tests.test_first_move import M, T, bar, watch


def early_grid():
    data = {t: bar(t, high=100.3, low=100.1, op=100.2, close=100.2, buy=.5)
            for t in range(T-4*M, T+25*M, M)}
    data[T] = bar(T, op=100.2, high=100.3, low=100, close=100, buy=.4)
    return data


class EntryGradeTests(unittest.TestCase):
    def test_alert_uses_no_future_bar_or_confirmation(self):
        grid = {t: b for t, b in early_grid().items() if t <= T}
        for at in [None, T+5*M]:
            self.assertEqual(G.advance(dict(watch(), confirm_ts=at), grid), T+M)
        grid[T][10] = 50
        self.assertIsNone(G.advance(dict(watch(), signal_ts=T-G.WAIT+M), grid))

    def test_first_cross_and_lost_support_cancel_alert(self):
        grid = early_grid()
        grid[T][4] = grid[T][3] = 99.9
        self.assertIsNone(G.advance(watch(), {T: grid[T]}))
        row = dict(watch(), side="多", route="weak_retest", line=100.2)
        self.assertIsNone(G.advance(row, {T: grid[T]}))

    def test_pressure_is_volume_weighted_and_directional(self):
        bars = [bar(T, buy=.9, volume=1000), bar(T+M, buy=.1, volume=1), bar(T+2*M, buy=.7)]
        self.assertFalse(G.pressure("多", bars))
        bars[0][10] = 600
        self.assertTrue(G.pressure("多", bars))
        bars[-1][10] = 40
        self.assertTrue(G.pressure("空", bars))
        bars[-1][7] = 0
        self.assertFalse(G.pressure("空", bars))

    def test_short_grade_boundaries_need_no_future_price(self):
        for risk, result in ((.49, "B"), (.5, "A"), (1., "A"), (1.01, "B")):
            self.assertEqual(G.grade(dict(side="空", risk=risk), 1., {}), result)

    def test_long_grade_requires_a_body_and_two_traded_minutes(self):
        fill = dict(side="多", decision_ts=T)
        grid = {T-2*M: bar(T-2*M), T-M: bar(T-M, high=103, close=102)}
        self.assertEqual(G.grade(fill, 1, grid), "A")
        for close, op, amount in ((101, 100, 100), (102, 102, 100), (102, 100, 0)):
            grid[T-M] = bar(T-M, high=103, op=op, close=close, volume=amount)
            self.assertEqual(G.grade(fill, 1, grid), "B")
        self.assertFalse(G.thrust("多", bar(T), bar(T+2*M, high=103, close=102)))

    def test_fixed_price_clock_includes_entry_delay_and_ignores_stop_width(self):
        grid = {t: bar(t, high=100.1, low=99.8) for t in range(T+M, T+16*M, M)}
        fill = dict(side="多", decision_ts=T, entry_ts=T+M, opened=100)
        grid[T+15*M][2] = 100.6
        self.assertIsNone(G.fixed_race(fill, grid))
        grid[T+14*M][2] = 100.5
        for risk in (.1, 5.):
            self.assertEqual(G.fixed_race(dict(fill, risk=risk), grid), 14)
        grid[T+14*M][3] = 99.5
        self.assertEqual(G.fixed_race(fill, grid), -14)

    def test_grading_precedes_capacity_constraints(self):
        base = dict(watch(), entry_ts=T, grade="B", arm="baseline",
                    outcomes={G.POLICY: dict(minute=5)})
        best = dict(base, grade="A", entry_ts=T+M)
        early = dict(base, arm="early", grade=None)
        self.assertEqual(G.accounts([best, early, base]),
                         dict(baseline=[base], grade_a=[best], early=[early]))

    def test_paired_resampling_preserves_overlapping_trades(self):
        rows = [dict(entry_ts=T+i*G.DAY, decision_ts=T+i*G.DAY-M, warning_ts=T, signal_ts=T,
                     outcomes={G.POLICY: dict(R=i)}, moves=G.F.first_moves([(0, .6, 0, .4)]))
                for i in range(30)]
        self.assertIsNone(G.paired_interval([], [], T, T+12*G.DAY))
        result = G.paired_interval(rows, rows, T, T+30*G.DAY, draws=200)
        self.assertEqual(result["mean_R"], [0., 0.])
        self.assertEqual(result["first_15m_pp"], [0., 0.])
        self.assertIsNone(G.paired_interval(rows, [], T, T+30*G.DAY, draws=50))

    def test_empty_window_is_not_a_zero_return_estimate(self):
        result, events = G.evaluate([], T, T+G.DAY)
        self.assertEqual(events, [])
        self.assertIsNone(result["arms"]["early"]["all"]["mean_R"])
        self.assertIsNone(result["lead_min"])

    def test_pack_days_checks_digest_and_keeps_sparse_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            folder = source/"minutes"
            for day, ts in ((2, T), (4, T+2*G.DAY)):
                path = source/f"TEST-1m-2026-09-{day:02}.zip"
                with ZipFile(path, "w") as archive:
                    archive.writestr(path.stem+".csv", "open_time\n"+",".join(map(str, bar(ts))))
                receipt = Path(str(path)+".CHECKSUM")
                receipt.write_text(sha256(path.read_bytes()).hexdigest())
            pack(source, folder, "1m")
            record, = G.P.read(folder/"manifest-1m.json")
            self.assertEqual(len(record["daily_inputs"]), 2)
            self.assertEqual([r[0] for r in G.F.load_month(folder, record)], [T, T+2*G.DAY])
            with self.assertRaisesRegex(ValueError, "separate cache"):
                pack(source, folder, "1m")
            receipt.write_text("invalid")
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                pack(source, source/"new", "1m")

    def test_failed_second_symbol_does_not_block_a_clean_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            folder = source/"klines"
            for symbol in ("A", "B"):
                path = source/f"{symbol}-5m-2026-09-02.zip"
                with ZipFile(path, "w") as archive:
                    archive.writestr(path.stem+".csv", "open_time")
                receipt = Path(str(path)+".CHECKSUM")
                digest = sha256(path.read_bytes()).hexdigest()
                receipt.write_text(digest if symbol == "A" else "")
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                pack(source, folder, "5m")
            self.assertEqual(list(folder.iterdir()), [])
            receipt.write_text(digest)
            pack(source, folder, "5m")
            self.assertEqual(len(G.P.read(folder/"manifest-5m.json")), 2)
