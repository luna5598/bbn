"""Pre-entry clocks, label separation, missing data and exit behavior."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import flow_study as F
from fetch_market import FIVE, Q, H, unpack
from snapshot_study import aggregate

T = F.utc_day("2026-08-10")


def bar(t, opened=100, close=100, high=101, low=99, share=.5, volume=100_000):
    return [t, opened, high, low, close, 0, t+FIVE-1, volume, 0, 0, volume*share]


def info(side="多"):
    return dict(symbol="XUSDT", decision_ts=T, signal_ts=T, side=side, close=100, level=100,
                price_1h_pct=3, oi_1h_pct=1, taker_shares=[.45, .5, .61], phase="first",
                high_24h=101, atr14=1, atr96=4)


class FlowTests(unittest.TestCase):
    def test_lagged_prices_match_oi_clock_but_flow_includes_alert_close(self):
        candles = [bar(T-H-2*FIVE, close=100), bar(T-3*FIVE, share=.4),
                   bar(T-2*FIVE, close=101, share=.5), bar(T-FIVE, close=99, share=.65),
                   bar(T, close=90, low=90, share=.1)]
        grid = {b[0]: b for b in candles}
        ratios, change = F.price_inputs(grid, T)
        self.assertEqual(ratios, [.4, .5, .65])
        self.assertAlmostEqual(change, 1)
        grid[T-FIVE][7] = 0
        self.assertIsNone(F.price_inputs(grid, T)[0][-1])
        grid[T-H-2*FIVE][7] = 0
        self.assertIsNone(F.price_inputs(grid, T)[1])

    def test_joint_and_individual_flags_preserve_actual_side(self):
        f = info()
        self.assertEqual(F.entry_flags(f), ["all", "observed", "first", "price", "taker", "oi", "joint"])
        weak = dict(info("空"), oi_1h_pct=-1, taker_shares=[.6, .5, .4], phase="repeat")
        for name in ("taker", "oi", "joint", "at_high"):
            self.assertIn(name, F.entry_flags(weak))
        self.assertNotIn("at_high", F.entry_flags(dict(weak, high_24h=101.01)))
        self.assertNotIn("taker", F.entry_flags(dict(weak, taker_shares=[.5, .5, .4])))
        self.assertNotIn("joint", F.entry_flags(dict(weak, oi_1h_pct=0)))
        self.assertNotIn("price", F.entry_flags(dict(f, price_1h_pct=0)))
        self.assertEqual(F.entry_flags(dict(f, oi_1h_pct=None)), ["all"])
        self.assertEqual(F.entry_flags(dict(f, taker_shares=[None, .5, .61])), ["all"])

    def test_phase_omits_left_censored_day_and_current_breakout(self):
        self.assertIsNone(F.phase([], T, T))
        self.assertEqual(F.phase([T-F.DAY-1, T, T+H], T, T-F.DAY), "first")
        self.assertEqual(F.phase([T-F.DAY, T, T+H], T, T-F.DAY), "second")
        self.assertEqual(F.phase([T-F.DAY, T-H, T], T, T-F.DAY), "repeat")

    def test_label_tests_deadline_close_without_changing_admission(self):
        end = T+F.WAIT-FIVE
        f = info()
        self.assertEqual(F.label(f, None, {}), "unconfirmed")
        self.assertEqual(F.label(f, T+FIVE, {end: bar(end, close=100)}), "failed")
        self.assertEqual(F.label(f, T+F.WAIT, {end: bar(end, close=101)}), "held")
        short = dict(f, side="空", decision_ts=T+FIVE)
        self.assertEqual(F.label(short, T+2*FIVE, {end: bar(end, close=99)}), "held")
        self.assertEqual(F.label(short, T+2*FIVE, {end: bar(end, volume=0)}), "unknown_end")
        with self.assertRaises(ValueError):
            F.label(short, T+FIVE, {})
        rows = [dict(outcome=s, inputs=f, flags=F.entry_flags(f))
                for s in ("unconfirmed", "held", "failed", "unknown_end")]
        subset = next(rs for k, rs, _ in F.cohorts(rows, "多") if k == "joint")
        self.assertEqual(len(subset), 4)
        self.assertEqual(F.outcomes(subset)["confirm_pct"], 75)
        self.assertEqual(F.outcomes(subset)["failure_pct"], 50)
        self.assertIsNone(F.outcomes([])["failure_pct"])

    def test_atr96_stops_at_last_closed_quarter(self):
        quarters = [bar(T-i*Q) for i in reversed(range(1, 98))] + [bar(T, high=900)]
        ends = [b[0]+Q for b in quarters]
        self.assertEqual(F.slow_atr(quarters, ends, T+2*FIVE), 2)
        with self.assertRaisesRegex(ValueError, "97"):
            F.slow_atr(quarters[1:], ends[1:], T+FIVE)

    def test_blend_target_gap_and_ambiguous_candle(self):
        f = info()
        event = dict(side="多", entry_ts=T+FIVE)
        end = T+FIVE+F.HOLD
        bars = [bar(t) for t in range(T+FIVE, end, FIVE)]
        result, _ = F.alternative(event, f, bars, end, "blend")
        self.assertEqual((result["stop_distance"], result["trail_distance"]), (4, 6))
        self.assertEqual(result["execution"]["reason"], "hold")
        bars[0] = bar(T+FIVE, opened=109, high=110)
        self.assertEqual(F.alternative(event, f, bars, end, "target"), (None, "gap_invalid_target"))
        bars[0] = bar(T+FIVE, high=110, low=95)
        result, _ = F.alternative(event, f, bars, end, "target")
        self.assertEqual((result["target_price"], result["execution"]["reason"]), (108, "stop"))
        bars[0] = bar(T+FIVE, low=91)
        result, _ = F.alternative(dict(event, side="空"), info("空"), bars, end, "target")
        self.assertEqual((result["target_price"], result["execution"]["reason"]), (92, "tp"))
        self.assertNotIn("execution", event)

    def test_fixed_ledger_differences_share_calendar_draws(self):
        books = {name: {"base": [dict(signal_ts=T+i*3*F.DAY, R=i+offset) for i in range(30)]}
                 for name, offset in [("observed", 0), ("taker", -1), ("oi", 1), ("joint", 1)]}
        diff = F.block_deltas(books, T, 100)
        self.assertEqual(diff["observed"]["delta_R"], 1)
        self.assertEqual(diff["oi"]["high_R"], 0)
        self.assertAlmostEqual(diff["taker"]["low_R"], 2)
        books["joint"]["base"] = []
        self.assertIsNone(F.block_deltas(books, T, 10)["observed"]["delta_R"])

    def test_end_to_end_keeps_unconfirmed_and_joins_oi_by_decision(self):
        bars = [bar(T+i*FIVE) for i in range(-330, 100)]
        bars[329] = bar(T-FIVE, 100, 100.5, volume=200_000, share=.61)
        bars[328] = bar(T-2*FIVE, 100, 100.1, share=.52)
        bars[327] = bar(T-3*FIVE, 100, 100, share=.45)
        data = (T-30*H, aggregate(bars, Q), aggregate(bars, H), bars)
        source = dict(symbol="XUSDT", signal_ts=T, level=101, side="多", kind="long", close=100.5, order=0)
        start, end = T-2*F.DAY, T+88*F.DAY
        job = (None, "XUSDT", 0, 0, start, end, {})
        with patch.object(F, "read_symbol", return_value=data):
            s, records, closes = F.score((job, [source], []))
        self.assertEqual(records[0]["outcome"], "unconfirmed")
        panel = dict(records=records, closes={s: closes}, start=start, end=end, snapshot_sha256="a",
                     manifest_sha256="b", coverage={}, membership_basis="test")
        oi = {s: {T-FIVE-H: 100, T-FIVE: 110, T: 50}}
        with (TemporaryDirectory() as tmp, patch.object(F, "load_oi", return_value=(oi, {})),
              patch.object(F, "load_rates", return_value=({}, {s: ([], [])}, {}))):
            summary = F.evaluate(panel, None, None, Path(tmp), 1)
            ledger = unpack(Path(tmp)/"flow_trades.json.gz")
        observed = summary["windows"]["full"]["tables"]["多"]["joint"]
        self.assertEqual((observed["alerts"], observed["unconfirmed"], observed["base"]["trades"]), (1, 1, 1))
        self.assertEqual(ledger["ledgers"]["多"]["joint"]["base"][0]["entry_ts"], T+FIVE)
        self.assertEqual(summary["windows"]["block_2"]["tables"]["多"]["all"]["alerts"], 0)
        self.assertIsNone(summary["joint_minus"]["空"]["oi"]["low_R"])

    def test_oi_rate_limit_stops_queuing_and_keeps_cache_reusable(self):
        import entry_context as C
        from urllib.error import HTTPError
        alerts = [dict(symbol="XUSDT", decision_ts=T+i*F.DAY+2*H) for i in range(20)]
        failure = HTTPError("metrics", 429, "rate limited", {}, None)
        with TemporaryDirectory() as tmp, patch.object(C, "metrics_day", side_effect=failure) as daily:
            with self.assertRaises(HTTPError):
                C.load_oi(Path(tmp), alerts, True, 1)
            self.assertEqual(daily.call_count, 1)
