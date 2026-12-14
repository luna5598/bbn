"""Causality, data integrity and independent decision tests for entry_validation."""
import hashlib
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import entry_validation as V
import entry_context as C
from fetch_market import FIVE, H

T = V.utc_day("2026-08-12")


def candle(i, close, low, high, quote=50):
    t = T+i*FIVE
    return [t, close, high, low, close, 0, t+FIVE-1, quote, 0, 0, quote/2]


def paths(bars, gain=10, end=None):
    s = dict(symbol="XUSDT", signal_ts=T, side="多", level=100, impulse_quote_per_5m=100,
             change_24h_pct=gain)
    return {r["route"]: r for r in V.decide(s, {b[0]: b for b in bars},
                                             T+len(bars)*FIVE if end is None else end)}


class ValidationTests(unittest.TestCase):
    def test_first_touch_not_first_acceptable_touch(self):
        first = candle(0, 101, 99, 102, 100)
        second = candle(1, 101, 100, 103, 80)
        move = candle(2, 104, 101, 105)
        r = paths([first, second, move])
        self.assertEqual(r[V.LONG]["status"], "not_contracted")
        self.assertEqual(r["retest"]["decision_ts"], T+3*FIVE)
        first[7] = 99
        self.assertEqual(paths([first])[V.LONG]["status"], "watch")
        self.assertEqual(paths([first, second, move])[V.LONG]["decision_ts"], T+3*FIVE)
        second[4] = 100
        self.assertEqual(paths([first, second, move])[V.LONG]["status"], "invalidated")

    def test_short_needs_a_rally_and_another_close_below_low(self):
        bars = [candle(0, 99, 97, 102), candle(1, 97, 96, 99), candle(2, 96, 95, 98)]
        r = paths(bars)
        self.assertEqual(r["rally_loss"]["decision_ts"], T+FIVE)
        self.assertEqual(r[V.SHORT]["decision_ts"], T+3*FIVE)
        self.assertEqual(r[V.SHORT]["side"], "空")
        self.assertEqual(paths(bars, end=T+3*FIVE-1)[V.SHORT]["status"], "watch")
        below = paths(bars, gain=9.99)
        self.assertEqual(below[V.SHORT]["status"], "below_threshold")
        self.assertEqual(below["reversal"]["decision_ts"], T+FIVE)

    def test_reclaim_invalidates_and_deadline_is_inclusive(self):
        bars = [candle(0, 99, 97, 102)] + [candle(i, 98, 96, 99) for i in range(1, 6)]
        self.assertEqual(paths(bars)[V.SHORT]["status"], "expired")
        bars[-1] = candle(5, 96, 95, 98)
        self.assertEqual(paths(bars)[V.SHORT]["decision_ts"], T+6*FIVE)
        bars[3] = candle(3, 100, 97, 101)
        self.assertEqual(paths(bars)[V.SHORT]["status"], "invalidated")
        bars[3][7] = 0
        self.assertEqual(paths(bars)[V.SHORT]["status"], "confirmed")

    def test_signal_clock_and_factor_availability(self):
        records = [dict(fundingTime=T-4*H, fundingRate=".01"), dict(fundingTime=T, fundingRate="-.01")]
        self.assertEqual(C.settled_rate(records, T+FIVE-1), .01)
        self.assertEqual(C.settled_rate(records, T+FIVE), -.01)
        self.assertIsNone(C.settled_rate(records, T+9*H))
        index = {T-H: 100, T: 80, T+FIVE: 5000}
        self.assertAlmostEqual(C.change_oi(index, T+FIVE), -20)
        self.assertIsNone(C.change_oi(index, T))
        self.assertIsNone(C.change_oi({T-H: 0, T: 2}, T+FIVE))
        self.assertEqual(C.oi_days([dict(symbol="X", decision_ts=T+FIVE)]),
                         {("X", "2026-08-11"), ("X", "2026-08-12")})
        self.assertAlmostEqual(C.btc_change({T-4*H: 100, T: 101, T+H: 400}, T), 1)

    def test_filters_use_actual_side_and_missing_observations_stay_missing(self):
        e = dict(side="空", market="broad_down", confirm_taker=.49, btc_4h_pct=-1,
                 oi_change_1h_pct=-1, funding_rate=.001)
        self.assertTrue(all(V.filter_value(e, k) for k in V.FACTORS))
        self.assertFalse(any(V.filter_value(dict(e, side="多"), k) for k in V.FACTORS))
        no_data = dict(e, market="unknown", oi_change_1h_pct=None)
        groups = dict(V.groups([e, no_data]))
        self.assertEqual(groups["oi_observed"], [e])
        self.assertEqual(groups["market"], [e])
        self.assertEqual(groups["btc"], [e, no_data])
        self.assertFalse(V.filter_value(dict(e, confirm_taker=.5), "taker"))

    def test_unordered_metrics_checksum_and_wrong_asset(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("data.csv", "create_time,symbol,sum_open_interest\n"
                       "2026-08-12 01:00:00,XUSDT,125\n2026-08-12 00:00:00,XUSDT,100\n")
        raw = buf.getvalue()
        with TemporaryDirectory() as folder:
            p = Path(folder)
            path = p/"XUSDT-metrics-2026-08-12.zip"
            path.write_bytes(raw)
            (p/(path.name+".CHECKSUM")).write_text(hashlib.sha256(raw).hexdigest())
            idx = C.metrics_day(p, "XUSDT", "2026-08-12", False)[3]
            self.assertEqual(C.change_oi(idx, T+H+FIVE), 25)
            path.write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "checksum"):
                C.metrics_day(p, "XUSDT", "2026-08-12", False)
        with self.assertRaisesRegex(ValueError, "identity"):
            C.validate_day(raw, "YUSDT", "2026-08-12")

    def test_pairing_excludes_different_signals_and_compares_r(self):
        def trade(ts, result, delay=FIVE, price=100):
            return dict(symbol="XUSDT", signal_ts=ts, entry_ts=ts+delay, entry_fill=price, R=result)
        first = [trade(T, -1), trade(T+H, 9)]
        second = [trade(T, .5, 2*FIVE, 99), trade(T+2*H, 2)]
        d = {k: {"all": {"base": values}} for k, values in (("rally_loss", first), (V.SHORT, second))}
        pairs = V.paired_entries(d, "rally_loss", V.SHORT)
        self.assertEqual((pairs["pairs"], pairs["mean_delta_R"]), (1, 1.5))
        self.assertEqual((pairs["median_extra_min"], pairs["lower_fill"]), (5, 1))
        self.assertAlmostEqual(pairs["median_fill_change_pct"], -1)
        self.assertEqual((pairs["baseline_only"], pairs["alternative_only"]), (1, 1))
        self.assertEqual(pairs["baseline_only_mean_R"], 9)
        second.pop(0)
        self.assertIsNone(V.paired_entries(d, "rally_loss", V.SHORT)["mean_delta_R"])

    def test_cli_uses_separate_warmup_ranges_and_scans_closed_quarters(self):
        from contextlib import redirect_stdout
        argv = ["entry_validation.py", "roster", "output", "--start", "2026-08-03", "--download"]
        with (patch.object(sys, "argv", argv), patch.object(V, "unpack", return_value={}),
              patch.object(V, "jobs_for", return_value={"XUSDT": ()}),
              patch("archive_cache.fetch_monthly") as fetch, patch.object(V, "prepare"),
              patch.object(V, "evaluate", return_value={"windows": {"full": {}}}),
              redirect_stdout(io.StringIO())):
            V.main()
        self.assertEqual([c.args[2:] for c in fetch.call_args_list], [
            (["2026-07", "2026-08", "2026-09", "2026-10"], "5m", 4),
            (["2026-08", "2026-09", "2026-10"], "15m", 4)])
        with (patch.object(V, "read_symbol", return_value=(T, [], [], [])),
              patch.object(V, "candidate_frames") as frames):
            V.scan((None, "XUSDT", 0, 0, T, T+H, {}))
        self.assertEqual(frames.call_args.args[2], T+H-V.Q)
