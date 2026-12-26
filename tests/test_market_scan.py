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

    def test_beijing_time_and_staggered_same_cutoff(self):
        # 1970-01-01 00:15 UTC = 08:15 Beijing.
        for minute in (16, 46):
            self.assertEqual(market.scan_cutoff(minute*60000), market.scan_cutoff((minute+2)*60000))
        replay = {"rules": {"baseline": {"alerts": []}, "hour_up": {"alerts": [
            dict(signal_ts=market.Q, symbol="XUSDT", point="一买", signal_close=1)]}}}
        for scope in ("online", "crypto"):
            summary = dict(closed_scan_ms=market.Q, universe_scope=scope, roster=1)
            self.assertIn("01-01 08:15 北京时间", hermes.render_alerts(summary, replay, self.folder))

    def test_final_pass_retries_only_transient_failures(self):
        calls = []

        def flaky(url):
            calls.append(parse_qs(urlparse(url).query)["interval"][0])
            if calls[-1] == "15m" and calls.count("15m") <= 2:
                raise TimeoutError()
            return self.response(url)

        with patch.object(market, "request", side_effect=flaky):
            result = market.fetch(self.folder, scope="crypto", workers=1)
        self.assertEqual(calls, ["15m", "15m", "1h", "15m"])
        self.assertFalse(result["errors"])
        self.assertEqual(result["repaired"], [["SAMPLEUSDT", "15m"]])
        self.assertEqual(self.fetch(), result)

    def test_empty_timeout_message_still_fails_and_leaves_detail(self):
        with patch.object(market, "request", side_effect=TimeoutError()):
            result = market.fetch(self.folder, scope="crypto", workers=2)
        self.assertEqual(len(result["errors"]), 2)
        self.assertEqual(result["errors"][0], ["SAMPLEUSDT", "15m", "TimeoutError"])
        with patch.object(hermes.time, "time_ns", return_value=SERVER*1_000_000), \
                patch.object(hermes, "configure_proxy"), patch.object(hermes, "fetch", return_value=result), \
                patch.object(hermes, "analyze") as analyze_mock, \
                self.assertRaisesRegex(ValueError, "北京时间.*SAMPLEUSDT.*15m.*TimeoutError"):
            hermes.run(self.root, "crypto")
        analyze_mock.assert_not_called()
        self.assertFalse((self.root/str(CUTOFF)).exists())

    def test_rate_limit_aborts_queue_without_repair(self):
        for code in (418, 429):
            with self.subTest(code=code), patch.object(market, "request",
                    side_effect=market.HTTPError("url", code, "limited", {}, None)) as request:
                result = market.fetch(self.folder, scope="crypto", workers=1)
                self.assertEqual(request.call_count, 1)
                self.assertEqual(len(result["errors"]), 2)
                self.assertIn(str(code), result["errors"][0][2])

    def test_permanent_http_error_not_retried(self):
        with patch.object(market, "request", side_effect=market.HTTPError(
                "url", 400, "invalid", {}, None)) as request:
            result = market.fetch(self.folder, scope="crypto", workers=1)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(len(result["errors"]), 2)

    def test_metadata_retry_validates_before_storage(self):
        (self.folder/"server.json.gz").unlink()
        answers = iter([b"bad json", json.dumps({"serverTime": SERVER}).encode()])

        def request(url):
            return next(answers) if url == market.API+"time" else self.response(url)

        with patch.object(market, "request", side_effect=request):
            result = market.fetch(self.folder, scope="crypto", workers=1)
        self.assertEqual(result["server_ms"], SERVER)

    def test_metadata_limit_does_not_retry_or_cache_error(self):
        server = self.folder/"server.json.gz"
        server.unlink()
        with patch.object(market, "request", side_effect=market.HTTPError(
                "url", 429, "limited", {}, None)) as request:
            with self.assertRaisesRegex(ValueError, "server.*429"):
                market.fetch(self.folder, scope="crypto", workers=1)
        self.assertEqual(request.call_count, 1)
        self.assertFalse(server.exists())

    def test_alpha_and_crypto_share_helpers_but_keep_independent_scopes(self):
        token = dict(alphaId="ALPHA_99999", symbol="SAMPLE", chainId="56", contractAddress="0xabc",
                     listingTime=1, offline=False, fullyDelisted=False)
        self.save("alpha", [token])
        with patch.object(market, "request", side_effect=self.response):
            capture = market.fetch(self.folder, scope="online", workers=1)
        self.assertEqual(list(capture["matches"]), ["SAMPLEUSDT"])
        self.assertEqual(capture["cutoff_ms"], CUTOFF)
        with self.assertRaisesRegex(ValueError, "another scope"):
            self.fetch()
