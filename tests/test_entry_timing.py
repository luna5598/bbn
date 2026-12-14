"""Offline regression tests for the timing experiment and legacy short ledger."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import fetch_market as market
import compare_scopes as paired
from analyze_market import analyze
import replay_entries as replay
from entry_timing import FIVE, Q, H, confirmations, execute, structural_side
from verify_market import verify

T = 500_000 * H
SYMBOL = "SAMPLEUSDT"


def candle(ts, step=FIVE, *, o=100, h=101, low=99, c=100, quote=100_000):
    return [ts, o, h, low, c, 0, ts + step - 1, quote, 0, 0, quote / 2]


def source(side="多"):
    return dict(signal_ts=T, side=side, symbol=SYMBOL, level=100, impulse_quote_per_5m=200_000)


def decisions(rows, side="多", asof=None):
    bars = {r[0]: r for r in rows}
    results = confirmations(source(side), bars, T + len(rows)*FIVE if asof is None else asof)
    return {(r["route"], r["wait_min"]): r for r in results}


class EntryTimingTests(unittest.TestCase):
    def test_paired_continuation_matches_the_same_signal_and_reports_concentration(self):
        def trade(symbol, ts, result):
            return dict(symbol=symbol, side="空", signal_ts=ts, R=result)
        direct = [trade("A", T, -1), trade("B", T, 1), trade("C", T, -1)]
        delayed = [trade("A", T, 2), trade("B", T, 1+1e-15), trade("C", T+Q, 5)]
        data = {name+"_空": {"all": {"base": rows}}
                for name, rows in (("direct_0", direct), ("continuation_15", delayed))}
        stats = paired.paired_continuation(data, "空")
        self.assertEqual((stats["pairs"], stats["improved"], stats["tied"]), (2, 1, 1))
        self.assertEqual(stats["top_delta_symbol"], "A")
        self.assertEqual(stats["mean_delta_ex_top_R"], 0)
        delayed.clear()
        self.assertIsNone(paired.paired_continuation(data, "空")["mean_delta_R"])

    def test_kline_weight_is_shared_expires_and_respects_abort(self):
        import threading
        abort = threading.Event()
        budget = market.KlineBudget(limit=9)
        with patch.object(market.time, "monotonic", side_effect=[0, 1, 2, 3, 60]):
            for size in (499, 271, 866):
                self.assertTrue(budget.acquire(size, abort))
            self.assertEqual(budget.used, 9)
            with patch.object(abort, "wait", side_effect=lambda _: abort.set()):
                self.assertFalse(budget.acquire(499, abort))
            abort.clear()
            self.assertTrue(budget.acquire(499, abort))
            self.assertEqual(budget.used, 9)

    def test_retest_requires_contraction_and_separate_confirmation(self):
        touch = candle(T, h=102, c=101)
        advance = candle(T + FIVE, o=101, h=104, low=101, c=103)
        results = decisions([touch, advance])
        self.assertEqual(results["retest", 15]["decision_ts"], T + 2*FIVE)
        self.assertEqual(results["continuation", 15]["decision_ts"], T + 2*FIVE)
        self.assertEqual(decisions([touch, advance], asof=T + 2*FIVE - 1)["retest", 15]["status"], "watch")
        touch[7] = 200_000
        self.assertEqual(decisions([touch, advance])["retest", 15]["status"], "watch")
        short = decisions([candle(T, low=98, c=99),
                           candle(T + FIVE, o=99, h=99, low=96, c=97)], "空")
        self.assertEqual(short["retest", 30]["decision_ts"], T + 2*FIVE)

    def test_invalidated_breakdown_becomes_long_reversal(self):
        r = decisions([candle(T, c=101), candle(T + FIVE, c=99)], "空")
        self.assertEqual(r["direct", 0]["side"], "空")
        self.assertEqual(r["continuation", 30]["status"], "invalidated")
        self.assertEqual(r["retest", 60]["status"], "invalidated")
        flip = r["reversal", 15]
        self.assertEqual((flip["source_side"], flip["side"], flip["decision_ts"]), ("空", "多", T + FIVE))
        self.assertEqual(len(replay.preview([flip], T + FIVE, "reversal", 15)), 1)
        self.assertEqual(replay.preview([flip], T + 2*FIVE, "reversal", 15), [])

    def test_deadlines_are_inclusive_and_causal(self):
        bars = [candle(T + i*FIVE, c=101) for i in range(5)]
        bars[3][4] = 99
        r = decisions(bars)
        self.assertEqual(r["reversal", 15]["status"], "expired")
        self.assertEqual(r["reversal", 30]["decision_ts"], T + 4*FIVE)
        self.assertEqual(r["continuation", 60]["decision_ts"], T + 2*FIVE)
        self.assertEqual(decisions(bars, asof=T + Q)["reversal", 30]["status"], "watch")
        bars[2][4] = 99
        self.assertEqual(decisions(bars)["reversal", 15]["decision_ts"], T + Q)
        with self.assertRaisesRegex(ValueError, "Missing closed"):
            confirmations(source(), {}, T + FIVE)

    def test_chanlun_both_sides_and_consumed_endpoint(self):
        seen = {}
        for side, label, direction, stop in [("多", "二买", "up", 99), ("空", "三卖", "down", 101)]:
            point = SimpleNamespace(signal=label, side=side, structure_ts=T-Q, stop=stop)
            self.assertEqual(structural_side(point, direction, T, 100, seen), side)
            self.assertIsNone(structural_side(point, direction, T+Q, 100, seen))
            point.structure_ts = T
            self.assertIsNone(structural_side(point, "none", T+Q, 100, seen))
            self.assertIsNone(structural_side(point, direction, T+2*Q, 100, seen))

    def test_both_sides_use_5m_fills_and_only_mature_paths(self):
        end = T + FIVE + 6*H
        for side in ("多", "空"):
            grid = {t: candle(t) for t in range(T + FIVE, end, FIVE)}
            grid[T + FIVE][3 if side == "多" else 2] = 97 if side == "多" else 103
            row = dict(source(side), decision_ts=T, order=0)
            self.assertEqual(execute(row, grid, 1, end-1), (None, "immature"))
            event, _ = execute(row, grid, 1, end)
            self.assertEqual(event["entry_ts"], T + FIVE)
            self.assertEqual(event["execution"]["exit_ts_max"], T + 2*FIVE)
            self.assertEqual(event["execution"]["reason"], "stop")
            self.assertLess(event["execution"]["gross_return"], 0)
            event, _ = execute(row, grid, 2, end)
            self.assertEqual(event["execution"]["exit_ts_max"], end)

    def test_empty_entry_bar_does_not_fill_at_a_carried_forward_price(self):
        end = T + FIVE + 6*H
        row = dict(source(), decision_ts=T, order=0)
        grid = {t: candle(t, quote=0 if t == T+FIVE else 50_000) for t in range(T+FIVE, end, FIVE)}
        self.assertEqual(execute(row, grid, 1, end), (None, "no_entry_volume"))

    def test_context_visibility_and_missing_values(self):
        records = [dict(observed_ms=T-Q, available_ms=T), dict(observed_ms=T, available_ms=T+1)]
        self.assertEqual(replay.context_at(records, T), records[0])
        self.assertEqual(replay.context_at(records, T+H+1), {})
        self.assertIsNone(replay.passes({"side": "空"}, "funding"))
        self.assertTrue(replay.passes({"side": "空", "taker_buy_ratio": .4}, "taker"))


class CaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "input"
        self.output = Path(tmp.name) / "output"
        self.calls = []
        self.server = T + 2*FIVE + 1000
        self.shock = T - 12*H
        self.scope = "crypto"
        self.patcher = patch.object(market, "request", side_effect=self.respond)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def respond(self, url):
        self.calls.append(url)
        if url.endswith("/time"):
            result = {"serverTime": self.server}
        elif url.endswith("/exchangeInfo"):
            result = {"symbols": [dict(symbol=SYMBOL, status="TRADING", quoteAsset="USDT",
                                        underlyingType="COIN", contractType="PERPETUAL",
                                        baseAsset="SAMPLE", onboardDate=T - 360*24*H)]}
        elif url.endswith("/ticker/24hr"):
            result = []
        elif url.endswith("/token/list"):
            result = [dict(alphaId="ALPHA_TEST", symbol="SAMPLE", chainId="56", contractAddress="sample",
                           offline=False, fullyDelisted=False, listingTime=T - 300*24*H)]
        else:
            q = parse_qs(urlparse(url).query)
            step = {"5m": FIVE, "15m": Q, "1h": H}[q["interval"][0]]
            end = int(q["endTime"][0])+1
            self.assertEqual(end, self.server // step * step)
            result = []
            for t in range(end-int(q["limit"][0])*step, end, step):
                if t + step == self.shock and step != H:
                    result.append(candle(t, step, low=96, c=97, quote=500_000))
                elif t >= self.shock:
                    result.append(candle(t, step, o=97, h=98, low=96, c=97))
                else:
                    result.append(candle(t, step))
        return json.dumps(result).encode()

    def fetch(self, timing=True):
        with redirect_stdout(StringIO()):
            return market.fetch(self.folder, scope=self.scope, workers=1, entry_timing=timing)

    def test_frozen_mode_and_hashes(self):
        first = self.fetch()
        self.assertEqual((first["cutoff_ms"], first["timing_asof_ms"]), (T, T + 2*FIVE))
        self.calls.clear()
        self.assertEqual(first, self.fetch())
        self.assertFalse(self.calls)
        with self.assertRaisesRegex(ValueError, "mode changed"):
            self.fetch(False)
        with self.assertRaisesRegex(ValueError, "replay_entries"):
            analyze(self.folder, self.output, "crypto")
        (self.folder / f"{SYMBOL}-5m.json.gz").write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "Snapshot file changed"):
            replay.replay(self.folder, self.output)

    def test_online_quarter_signal_and_independent_accounts(self):
        self.scope = "online"
        self.fetch()
        summary, rows = replay.replay(self.folder, self.output, factor="oi",
                                      context_path=self.write_context(), split_ms=T - 24*H)
        self.assertEqual(summary["scope"], "online")
        arms = summary["windows"]["holdout"]["arms"]
        self.assertEqual(arms["direct_0_空"]["all"]["base"]["trades"], 1)
        self.assertEqual(arms["direct_0_多"]["all"]["base"]["trades"], 0)
        self.assertEqual(arms["continuation_15_空"]["oi"]["double_cost"]["trades"], 1)
        self.assertEqual(arms["direct_0_空"]["observed"]["eligible"], 0)
        detail = market.unpack(self.output / "entries.json.gz")
        trade = detail["ledgers"]["holdout"]["direct_0_空"]["all"]["base"][0]
        self.assertEqual(trade["entry_ts"], self.shock + FIVE)
        self.assertLess(trade["R"], 0)
        self.assertEqual(detail["observations"], rows)

    def write_context(self):
        path = self.folder.parent / "context.json"
        path.write_text(json.dumps([dict(symbol=SYMBOL, observed_ms=self.shock,
                                         available_ms=self.shock+FIVE, oi_change_1h_pct=1)]))
        return path

    def test_legacy_short_has_real_costed_trades_without_upside_labels(self):
        self.shock += Q
        self.server = T + Q + 1000
        self.fetch(False)
        with redirect_stdout(StringIO()):
            analyze(self.folder, self.output, "crypto")
            verify(self.folder, self.output)
        detail = market.unpack(self.output / "replay.json.gz")
        self.assertFalse(detail["rules"]["baseline"]["alerts"])
        short = detail["short_breakdown_trades"]
        self.assertEqual(short["base"][0]["side"], "空")
        self.assertEqual(short["base"][0]["entry_ts"], self.shock + Q)
        self.assertLess(short["double_cost"][0]["pnl"], short["base"][0]["pnl"])

    def test_half_hour_short_is_visible_before_followup_matures(self):
        self.shock = T + 2 * Q
        self.server = self.shock + 1000
        self.fetch()
        summary, rows = replay.replay(self.folder, self.output)
        self.assertEqual(rows[0]["signal_ts"], self.shock)
        self.assertEqual(rows[0]["evaluation"], "immature")
        self.assertEqual(summary["windows"]["full"]["arms"]["direct_0_空"]["all"]["eligible"], 0)
        self.assertIn("模拟预警", replay.preview(rows, self.shock, "retest", 30)[0])

    def test_hourly_source_only_fires_at_the_hour(self):
        self.fetch()
        cap, data = replay.read_capture(self.folder)
        listed, quarters, hours, five = data[SYMBOL]
        hour = next(r for r in hours if r[0]+H == self.shock)
        hour[3], hour[4], hour[7] = 94, 95, 400_000
        rows = list(replay.candidates(data, self.shock, cap["cutoff_ms"], "1h"))
        self.assertEqual([(r["signal_ts"], r["impulse_period"]) for r in rows], [(self.shock, "1h")])
        self.assertEqual(rows[0]["level"], 99)
        self.assertEqual(rows[0]["side"], "空")

    def test_split_purges_outcomes_crossing_the_boundary(self):
        self.fetch()
        summary, _ = replay.replay(self.folder, self.output, split_ms=self.shock + Q)
        for window in summary["windows"].values():
            self.assertEqual(window["arms"]["direct_0_空"]["all"]["eligible"], 0)

    def test_monthly_panel_checks_hashes_and_contiguity(self):
        import hashlib
        import zipfile
        from datetime import datetime, timezone

        left = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()*1000)
        start = left + 200*H
        self.folder.mkdir()
        path = self.folder / "sample.zip"
        manifest = self.folder / "manifest-5m.json"

        def write_archive(skip=None):
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("sample.csv", "\n".join(
                    ",".join(map(str, candle(t))) for t in range(left, start+10*H, FIVE) if t != skip))
            record = dict(status="ok", interval="5m", symbol=SYMBOL, file=path.name, month="2026-01",
                          sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            manifest.write_text(json.dumps([record]))

        write_archive()
        cap, data = replay.read_history(self.folder, start)
        self.assertEqual(cap["timing_asof_ms"], start+10*H)
        _, q, hours, five = data[SYMBOL]
        self.assertEqual((len(q), len(hours), len(five)), (840, 210, 2520))
        self.assertEqual((q[0][7], hours[0][7]), (300_000, 1_200_000))
        write_archive(start+FIVE)
        with self.assertRaisesRegex(ValueError, "gap or overlap"):
            replay.read_history(self.folder, start)
        path.write_bytes(b"bad archive")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            replay.read_history(self.folder, start)

    def test_timing_defaults_to_online_alpha_and_filters_before_fetch(self):
        original = self.respond

        def mixed(url):
            data = json.loads(original(url))
            if url.endswith("/exchangeInfo"):
                for name in ("OFF", "DELISTED", "BTC", "NOTTRADING", "FUTURE"):
                    spec = dict(data["symbols"][0], symbol=name+"USDT", baseAsset=name)
                    if name == "NOTTRADING":
                        spec["status"] = "PENDING_TRADING"
                    data["symbols"].append(spec)
            if url.endswith("/token/list"):
                for name in ("OFF", "DELISTED", "NOTTRADING", "FUTURE"):
                    data.append(dict(data[0], alphaId="ALPHA_"+name, symbol=name,
                                     offline=name=="OFF", fullyDelisted=name=="DELISTED",
                                     listingTime=self.server+1 if name=="FUTURE" else T-H))
            return json.dumps(data).encode()

        with patch.object(market, "request", side_effect=mixed), redirect_stdout(StringIO()):
            cap = market.fetch(self.folder, workers=1, entry_timing=True)
        self.assertEqual(cap["capture_scope"], "online")
        self.assertEqual(list(cap["matches"]), [SYMBOL])
        bars = [url for url in self.calls if "klines?" in url]
        self.assertEqual(len(bars), 3)
        self.assertTrue(all(parse_qs(urlparse(url).query)["symbol"] == [SYMBOL] for url in bars))

    def test_empty_alpha_never_falls_back_to_crypto(self):
        with patch.object(market, "request", side_effect=lambda url:
                          b"[]" if url.endswith("/token/list") else self.respond(url)):
            with self.assertRaisesRegex(ValueError, "token-list"):
                market.fetch(self.folder, entry_timing=True)
        self.assertFalse(any("klines?" in url for url in self.calls))

    def test_shared_snapshot_independent_ranks_and_coverage(self):
        def mixed(url):
            data = json.loads(self.respond(url))
            if url.endswith("/exchangeInfo"):
                for name in ("Z1", "Z2", "Z3", "Z4", "LOW"):
                    data["symbols"].append(dict(data["symbols"][0], symbol=name+"USDT", baseAsset=name))
            elif "symbol=LOWUSDT" in url:
                for row in data:
                    row[7], row[10] = 10, 5
            return json.dumps(data).encode()

        with patch.object(market, "request", side_effect=mixed), redirect_stdout(StringIO()):
            paired.capture_pair(self.folder, workers=2)
        self.assertEqual(sum("klines?" in url for url in self.calls), 6*3)
        self.assertEqual(sum(url.endswith("/time") for url in self.calls), 1)
        self.assertEqual(sum(url.endswith("/token/list") for url in self.calls), 1)
        self.calls.clear()
        paired.capture_pair(self.folder, workers=1)
        report = paired.compare_scopes(self.folder, self.output)
        self.assertFalse(self.calls)
        self.assertEqual((report["online"], report["crypto"]), (1, 6))
        self.assertEqual(report["alpha_only_breakouts"], [(SYMBOL, self.shock, "空")])
        self.assertEqual(report["shared_breakouts"], 0)
        self.assertEqual(report["scopes"]["crypto"]["latest"], {"eligible": 5, "low_volume": 1})
        self.assertEqual(report["scopes"]["online"]["ever_eligible"], 1)
        summary = json.loads((self.output / "online/entry_summary.json").read_text())
        self.assertEqual(summary["coverage"]["symbols"][SYMBOL]["eligible_quarters"], 289)

    def test_pair_rejects_mixed_times_missing_members_and_changed_bars(self):
        with redirect_stdout(StringIO()):
            paired.capture_pair(self.folder, workers=1)
        path = self.folder / "crypto/capture.json"
        original = json.loads(path.read_text())
        for field, value, message in [("server_ms", self.server+1, "clocks"),
                                      ("matches", {}, "Roster"),
                                      ("sha256", {}, "shared input")]:
            path.write_text(json.dumps({**original, field: value}))
            with self.assertRaisesRegex(ValueError, message):
                paired.validate_pair(self.folder)
        path.write_text(json.dumps(original))
        changed = path.parent / f"{SYMBOL}-5m.json.gz"
        changed.unlink()
        changed.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "Different shared input"):
            paired.capture_pair(self.folder, workers=1)
        self.assertEqual(changed.read_bytes(), b"changed")

    def test_point_in_time_roster_excludes_future_stale_and_reused_names(self):
        import alpha_roster

        folder = self.folder.parent / "snapshots"
        with patch.object(alpha_roster, "request", side_effect=self.respond):
            first = alpha_roster.record(folder)
        snapshot = market.unpack(first)
        at = snapshot["available_ms"]
        snapshot["matches"][SYMBOL]["tokens"][0]["alphaId"] = "ALPHA_CHANGED"
        snapshot["available_ms"] = at + FIVE
        market.store(folder / f"alpha-{at+FIVE}.json.gz", json.dumps(snapshot).encode())
        alpha = alpha_roster.AlphaHistory(folder)
        self.assertFalse(alpha.at(at - 1))
        self.assertEqual(alpha.at(at)[SYMBOL][0], "ALPHA_TEST")
        self.assertFalse(alpha.unchanged(SYMBOL, at, at + FIVE))
        self.assertFalse(alpha.at(at + FIVE + H + 1))
        self.assertNotIn("BTCUSDT", alpha.at(at))

    def test_exit_from_alpha_cancels_pending_and_blocks_fill(self):
        import alpha_roster

        self.fetch()
        cap, data = replay.read_capture(self.folder)
        folder = self.folder.parent / "snapshots"
        folder.mkdir()
        token = dict(offline=False, fullyDelisted=False, listingTime=T-300*H, alphaId="ALPHA_TEST")
        member = {SYMBOL: dict(tokens=[token], perp_onboard_ts=T-300*H)}
        for at, roster in [(self.shock, member), (self.shock+FIVE, {})]:
            market.store(folder / f"alpha-{at}.json.gz",
                         json.dumps(dict(scope="online", available_ms=at, matches=roster)).encode())
        alpha = alpha_roster.AlphaHistory(folder)
        # The same candles under another symbol must not participate in Alpha rankings.
        data["BTCUSDT"] = data[SYMBOL]
        grids = {s: {b[0]: b for b in v[3]} for s, v in data.items()}
        rows = list(replay.observations(data, grids, T-72*H, T, cap["timing_asof_ms"], {}, alpha=alpha))
        self.assertTrue(rows)
        self.assertEqual({r["symbol"] for r, _ in rows}, {SYMBOL})
        self.assertTrue(all(e is None for _, e in rows))
        self.assertEqual(rows[0][0]["evaluation"], "alpha_unavailable_at_entry")
        self.assertTrue(any(r["status"] == "invalidated" and r["route"] == "continuation"
                            for r, _ in rows))
