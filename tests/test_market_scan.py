"""Run with python3 -m unittest discover -s tests."""
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import hermes_bn_marketwide as hermes
import fetch_market as market
from alpha_universe import membership
from analyze_market import analyze
from verify_market import verify

SERVER = 1_796_266_950_000
CUTOFF = market.scan_cutoff(SERVER)


def candles(step, end, count):
    return [[t, 1, 1.01, .99, 1, 1, t+step-1, 30, 1, 1, 15]
            for t in range(end-count*step, end, step)]


class MarketScanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root/"input"
        self.folder.mkdir()
        self.output = self.root/"report"
        self.spec = {"symbol": "SAMPLEUSDT", "baseAsset": "SAMPLE", "status": "TRADING",
                     "contractType": "PERPETUAL", "underlyingType": "COIN", "quoteAsset": "USDT",
                     "onboardDate": CUTOFF - 365*24*market.H}
        self.save("server", {"serverTime": SERVER})
        self.save("official_contracts", {"symbols": [self.spec]})
        self.save("official_tickers", [])
        self.requests = []
        quiet = redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def save(self, name, data):
        market.store(self.folder/(name+".json.gz"), json.dumps(data).encode())

    def response(self, url):
        params = parse_qs(urlparse(url).query)
        period = params["interval"][0]
        count = int(params["limit"][0])
        self.requests.append((period, count))
        step = market.Q if period == "15m" else market.H
        return json.dumps(candles(step, int(params["endTime"][0])+1, count)).encode()

    def fetch(self):
        with patch.object(market, "request", side_effect=self.response):
            return market.fetch(self.folder, scope="crypto", workers=1)

    def test_hourly_warmup_and_missing_display_ticker(self):
        capture = self.fetch()
        self.assertEqual(set(self.requests), {("15m", 499), ("1h", 271)})
        history = market.unpack(self.folder/"SAMPLEUSDT-1h.json.gz")
        self.assertEqual(sum(row[6] < CUTOFF-72*market.H for row in history), 199)
        self.assertEqual(capture["unavailable_tickers"], ["SAMPLEUSDT"])
        analyze(self.folder, self.output, "crypto")
        verify(self.folder, self.output)
        summary = json.loads((self.output/"summary.json").read_text())
        self.assertEqual(summary["latest_coverage"], {"ok": 1})
        self.assertEqual(summary["tickers_24h"]["n"], 0)
        self.assertEqual(summary["breadth_4h"]["n"], 1)
        with self.assertRaises(ValueError):
            analyze(self.folder, self.output, "online")

    def test_invalid_partial_cache_is_refetched(self):
        self.save("SAMPLEUSDT-15m", candles(market.Q, CUTOFF, 1))
        (self.folder/"SAMPLEUSDT-1h.json.gz").write_bytes(b'bad gzip')
        self.assertFalse(self.fetch()["errors"])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(len(market.unpack(self.folder/"SAMPLEUSDT-15m.json.gz")), 499)

    def test_invalid_exchange_response_can_be_retried(self):
        def broken(url):
            if "interval=1h" in url:
                return b"[[1]]"
            return self.response(url)
        with patch.object(market, "request", side_effect=broken):
            first = market.fetch(self.folder, scope="crypto", workers=1)
        self.assertEqual([r[:2] for r in first["errors"]], [["SAMPLEUSDT", "1h"]])
        self.assertFalse((self.folder/"SAMPLEUSDT-1h.json.gz").exists())
        self.requests.clear()
        self.assertFalse(self.fetch()["errors"])
        self.assertEqual(self.requests, [("1h", 271)])

    def test_finished_capture_detects_changed_file(self):
        self.fetch()
        manifest = (self.folder/"capture.json").read_bytes()
        self.save("SAMPLEUSDT-1h", [])
        with self.assertRaisesRegex(ValueError, "Frozen capture"):
            self.fetch()
        self.assertEqual((self.folder/"capture.json").read_bytes(), manifest)

    def test_new_listing_waits_for_hour_to_close(self):
        self.spec["onboardDate"] = CUTOFF - 1
        self.save("official_contracts", {"symbols": [self.spec]})
        self.fetch()
        self.assertEqual(self.requests, [("15m", 499)])
        analyze(self.folder, self.output, "crypto")
        summary = json.loads((self.output/"summary.json").read_text())
        self.assertEqual(summary["latest_coverage"], {"awaiting_closed_history": 1})

    def test_reviewed_collision_and_unknown_address(self):
        old = dict(alphaId="ALPHA_417", symbol="SLX", chainId="56", contractAddress="other", listingTime=1)
        current = dict(old, alphaId="ALPHA_978", contractAddress="0x02bcc4c181b83a8c0a342bc003389cbecb4bc54d", listingTime=2)
        self.assertNotIn("SLX", membership([old, current], 2)[0])
        chosen, _ = membership([old, current], 2, reviewed_pairs=True)
        self.assertEqual([t["alphaId"] for t in chosen["SLX"]], ["ALPHA_978"])
        for records in ([old, dict(current, contractAddress="different")],
                        [old, current, dict(old, alphaId="ALPHA_NEW")]):
            self.assertNotIn("SLX", membership(records, 2, reviewed_pairs=True)[0])

    def test_stdout_failure_retries_same_slot_and_then_deduplicates(self):
        slot = self.root/str(CUTOFF)
        slot.mkdir()
        pending = slot/"pending.txt"
        pending.write_text("alert", encoding="utf-8")
        with patch.object(hermes.time, "time_ns", return_value=SERVER*1_000_000):
            with patch("builtins.print", side_effect=BrokenPipeError), self.assertRaises(BrokenPipeError):
                hermes.run(self.root, "crypto")
            self.assertTrue(pending.exists())
            with redirect_stdout(io.StringIO()) as delivered:
                hermes.run(self.root, "crypto")
                hermes.run(self.root, "crypto")
            self.assertEqual(delivered.getvalue(), "alert\n")
