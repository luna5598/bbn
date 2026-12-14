"""Offline tests for point-of-listing coverage, independent windows and funding bounds."""
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import snapshot_study as S
import funding_sensitivity as F
from fetch_market import FIVE, H, Q, store, unpack

T = S.utc_day("2026-11-10")
END = T + 2*S.DAY
SYM = "SAMPLEUSDT"


def candle(t, price=100, volume=50_000):
    return [t, price, price+1, price-1, price, 0, t+FIVE-1, volume, 0, 0, volume/2]


def member(onboard, listed):
    return dict(perp_onboard_ts=onboard, tokens=[dict(alphaId="ALPHA_1", listingTime=listed,
                                                    offline=False, fullyDelisted=False)])


class SnapshotStudyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.roster = dict(available_ms=END+H, scope="online",
                           matches={SYM: member(T-500*H, T-500*H)})
        self.snap = self.root/"snapshot.json.gz"
        store(self.snap, json.dumps(self.roster).encode())

    def candles(self):
        price = 100
        for t in range(T-S.WARMUP, END, FIVE):
            shock = t+FIVE in (T+12*H, T+22*H, T+36*H)
            if shock:
                price -= 5
            yield candle(t, price, 500_000 if shock else 50_000)

    def archive(self, rows):
        path = self.root/f"{SYM}-5m-2026-11.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("bars.csv", "\n".join(",".join(map(str, b)) for b in rows))
        record = dict(file=path.name, interval="5m", month="2026-11", symbol=SYM, status="ok",
                      sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        (self.root/"manifest-5m.json").write_text(json.dumps([record]))
        return S.jobs_for(self.roster, self.root, [record], T, END)[SYM]

    def test_calendar_edges_and_listing_time(self):
        self.assertEqual(list(S.month_keys(S.utc_day("2025-12-28"), S.utc_day("2026-02-01"))),
                         ["2025-12", "2026-01"])
        self.roster["matches"][SYM] = member(T-500*H, T+20*H)
        self.roster["matches"]["LATEUSDT"] = member(END, END)
        jobs = S.jobs_for(self.roster, self.root, [], T, END)
        self.assertEqual(list(jobs), [SYM])
        self.assertEqual(jobs[SYM][3], T+20*H)
        with self.assertRaisesRegex(ValueError, "online Alpha snapshot"):
            S.jobs_for(dict(self.roster, available_ms=END-1), self.root, [], T, END)
        with self.assertRaisesRegex(ValueError, "Missing"):
            S.read_symbol(jobs[SYM])

    def test_real_open_and_no_incomplete_aggregate(self):
        rows = [candle(T, 90, 0), candle(T+FIVE, 100), candle(T+2*FIVE, 110)]
        q = S.aggregate(rows, Q)
        self.assertEqual(q[0][1:5], [100, 111, 99, 110])
        self.assertEqual(q[0][7], 100_000)
        self.assertEqual(S.aggregate(rows[1:], Q), [])

    def test_only_first_listing_bucket_can_be_absent(self):
        self.roster["matches"][SYM] = member(T, T)
        bars = [r for r in self.candles() if r[0] > T]
        job = self.archive(bars)
        self.assertEqual(S.read_symbol(job)[1][0][0], T+Q)
        self.assertEqual(S.scan_symbol(job)[1]["first_bar_ms"], T+FIVE)
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            S.read_symbol(self.archive(bars[1:]))
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            S.read_symbol(self.archive(bars[:3]+bars[4:]))
        self.roster["matches"][SYM] = member(T-500*H, T-500*H)
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            S.read_symbol(self.archive(list(self.candles())[1:]))

    def test_end_to_end_purged_windows_and_funding(self):
        self.archive(self.candles())
        out = self.root/"results"
        result = S.study(self.snap, self.root, out, T, END, block_days=1, workers=1)
        self.assertEqual(result["membership_basis"], "retrospective_online_snapshot")
        self.assertEqual(result["coverage"][SYM]["eligible_quarters"], 192)
        details = unpack(out/"entries.json.gz")
        self.assertEqual([len(window["direct_0_空"]["all"]["base"])
                          for window in details["ledgers"].values()], [3, 1, 1])
        self.assertEqual(result["windows"]["full"]["paired_continuation"]["空"]["pairs"], 3)
        rates = [dict(symbol=SYM, fundingTime=t, fundingRate=".001", markPrice="100")
                 for t in range(T, END, 4*H)]
        store(self.root/(SYM+".json.gz"), json.dumps(rates).encode())
        report = F.sensitivity(out, self.root)
        self.assertEqual(report["windows"]["full"]["direct_0_空"]["base"]["trades"], 3)
        self.assertIsNone(report["windows"]["full"]["direct_0_多"]["base"]["mean_R_low"])

    def test_funding_direction_and_uncertain_edges(self):
        trade = dict(side="多", entry_ts=T, exit_ts_min=T+4*H, exit_ts=T+4*H+FIVE,
                     risk_budget=10, entry_fill=50, notional=100)
        index = ([T, T+2*H, T+4*H+1000], [.5, 1, -.5])
        low, high = F.funding_bounds(trade, index)
        self.assertAlmostEqual(low, -.3)
        self.assertAlmostEqual(high, -.1)
        self.assertEqual(F.funding_bounds(dict(trade, side="空"), index), (-high, -low))

    def test_funding_pagination_and_gaps(self):
        records = [dict(symbol=SYM, fundingTime=T+i*H, fundingRate="0", markPrice="2") for i in range(201)]
        with patch.object(F, "request", side_effect=[json.dumps(records[:200]), json.dumps(records[200:])]) as api:
            with patch.object(F.time, "sleep"):
                self.assertEqual(F.download(SYM, T, T+201*H), records)
            self.assertIn(f"startTime={T+199*H+1}", api.call_args.args[0])
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            F.funding_index(SYM, [records[0], records[10]], T, T+10*H)
        with self.assertRaisesRegex(ValueError, "Invalid"):
            F.funding_index(SYM, [records[0], records[0]], T, T+H)

    def test_fixed_ledger_removes_top_trades_or_whole_symbol(self):
        rows = [dict(symbol=s, signal_ts=T+i*H, R=r)
                for i, (s, r) in enumerate([("A", 4), ("B", 5), ("A", 3), ("C", -1)])]
        metrics = F.concentration(rows)
        self.assertEqual(metrics["top_symbol"], "A")
        self.assertEqual(metrics["mean_R_ex_top_symbol"], 2)
        self.assertEqual(metrics["mean_R_ex_top3"], -1)
        self.assertEqual(metrics["top3"][0]["symbol"], "B")
        self.assertIsNone(F.concentration(rows[:3])["mean_R_ex_top3"])
