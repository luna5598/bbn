"""Local marketwide files enrich paper alerts without creating a second signal."""
from contextlib import redirect_stdout
import gzip
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.test_paper_runner import B, Feed, M, SYM, T, bar, cli, five
import radar_link as link


class RadarLinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.start = s = T+B.Q
        self.feed = Feed()
        self.source = dict(self.feed.source, signal_ts=s, impulse_period="15m",
                           close=101., volume_ratio_15m=4.8)
        self.feed.fives = {s-B.FIVE: five(s-B.FIVE, 100, 101, .68), s: five(s, 101.2, 100.2, .4)}
        self.feed.minutes = {s+i*M: bar(s+i*M, 100.2, 100.7, 99.8,
                                        99.9 if i == 5 else 100.2, buy=.39) for i in range(6)}
        self.feed.minutes[s][2] = 103.
        self.feed.minutes[s+6*M] = bar(s+6*M, high=888, buy=1)
        self.state = B.initial()
        self.state["queue"] = [self.source]

    def advance(self, *offsets, watch_b=False):
        for offset in offsets:
            now = self.start+offset*M
            errors = B.tick(self.state, self.feed, now, clock=lambda: now+2000,
                            prealerts=False, watch_b=watch_b)
            self.assertEqual(errors, [])
            self.state = json.loads(json.dumps(self.state))

    def write_scan(self, scope="online", *, up=None, down=None, **changes):
        folder = self.root/link.SCOPES[scope][0]/str(self.start)
        folder.mkdir(parents=True, exist_ok=True)
        summary = dict(universe_scope=scope, excluded_series={}, closed_scan_ms=self.start,
                       server_ms=self.start+M)
        summary.update(changes)
        (folder/"summary.json").write_text(json.dumps(summary))
        if up is None:
            up = [dict(symbol=SYM, signal_ts=self.start, impulse_period="15m")]
        data = dict(rules=dict(baseline=dict(alerts=up)), short_breakdown_alerts=down or [])
        archive = folder/"replay.json.gz"
        archive.write_bytes(gzip.compress(json.dumps(data).encode()))
        return archive

    def test_freeze_at_confirmation_and_deduplicate_two_scopes(self):
        self.advance(0, 5, 6)
        self.feed.minutes[self.start][2] = 999.
        self.advance(7, 7)
        event, = self.state["outbox"]
        radar = event["radar"]
        self.assertEqual(radar["extreme"], 103.)
        self.assertEqual(radar["elapsed_min"], 7)
        self.assertEqual(radar["relation"], "opposite")
        self.assertIn("68.0% → 39.0%", event["text"])
        self.assertIn("跌回前高下方", event["text"])
        self.write_scan()
        self.write_scan("crypto")
        with patch.object(link, "read_scan", wraps=link.read_scan) as read:
            for _ in range(2):
                link.link_alerts(self.state["outbox"], self.root)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(event["text"].count("Alpha、全市场"), 1)
        self.assertIn("反向", event["text"])
        self.assertEqual(self.state["positions"][SYM]["grade"], "A")
        self.assertNotIn("scans", self.state["positions"][SYM]["radar"])
        self.state["events"], self.state["outbox"] = self.state["outbox"], []
        self.assertEqual(B.status(self.state)["radar_matches"], 1)

    def test_old_rows_wrong_period_other_symbols_and_opposite_impulses_do_not_match(self):
        self.advance(0, 5, 6, 7)
        row = dict(symbol=SYM, signal_ts=self.start, impulse_period="15m")
        self.write_scan(up=[dict(row, signal_ts=self.start-2*B.Q), dict(row, symbol="OTHER"),
                            dict(row, impulse_period="1h")], down=[row])
        self.write_scan("crypto", server_ms=self.start+8*M)
        link.link_alerts(self.state["outbox"], self.root)
        event, = self.state["outbox"]
        self.assertEqual(event["radar"]["scans"], {"online": "no_match", "crypto": "later"})
        self.assertNotIn("主扫描", event["text"])

    def test_bad_files_do_not_suppress_a_b_observation(self):
        self.feed.opened = 98.8
        self.advance(0, 5, 6, 7, watch_b=True)
        self.write_scan().write_bytes(b"corrupt")
        self.write_scan("crypto", closed_scan_ms=self.start-M)
        link.link_alerts(self.state["outbox"], self.root)
        event, = self.state["outbox"]
        self.assertEqual(event["kind"], "watch_b")
        self.assertEqual(event["radar"]["scans"], {"online": "invalid", "crypto": "invalid"})
        self.assertIn("4.80 倍", event["text"])
        self.assertFalse(self.state["positions"])

    def test_downside_preceding_same_symbol_uses_the_low_and_sell_share(self):
        s = self.start
        source = dict(self.source, side="空", close=99, volume_ratio_1h=2.8, impulse_period="1h")
        past = {s+i*M: bar(s+i*M) for i in range(6)}
        past.update({s: bar(s, low=96), s+M: bar(s+M, low=1, volume=0), s+5*M: bar(s+5*M, low=1)})
        order = dict(signal_ts=s, decision_ts=s+5*M, entry_ts=s+6*M, side="多", context={"buy": .74})
        radar = link.snapshot(source, past, self.feed.fives, order)
        self.assertEqual((radar["extreme"], radar["volume_ratio"]), (96, 2.8))
        self.assertIn("32.0% → 26.0%", link.describe(radar, 101, B.stamp))
        item = dict(symbol=SYM, text="", radar=dict(radar, observed_ts=order["entry_ts"]))
        self.write_scan("crypto", up=[], down=[dict(symbol=SYM, signal_ts=s, impulse_period="1h")])
        link.link_alerts([item], self.root)
        self.assertEqual(item["radar"]["scans"], {"online": "missing", "crypto": "matched"})

    def test_off_cycle_never_claims_marketwide_alert(self):
        self.advance(0, 5, 6, 7)
        event, = self.state["outbox"]
        event["radar"]["signal_ts"] = T
        with patch.object(link, "read_scan") as read:
            link.link_alerts([event, dict(kind="exit")], self.root)
            read.assert_not_called()
        self.assertEqual(event["radar"]["scans"]["online"], "off_cycle")
        self.assertNotIn("主扫描", event["text"])

    def test_upgrading_with_a_legacy_pending_entry_preserves_it(self):
        self.advance(0, 5, 6)
        self.state["pending"][0].pop("radar")
        self.advance(7)
        link.link_alerts(self.state["outbox"], self.root)
        entry, = self.state["outbox"]
        self.assertNotIn("radar", entry)
        self.assertIn("A 级开仓", entry["text"])

    def test_partial_scan_and_missing_minutes_do_not_produce_false_context(self):
        self.write_scan(excluded_series={"OTHER": "gap"})
        self.write_scan("crypto", universe_scope="online")
        self.advance(0, 5, 6)
        order, = self.state["pending"]
        self.assertIsNone(link.snapshot(self.source, {}, self.feed.fives, order))
        self.advance(7)
        link.link_alerts(self.state["outbox"], self.root)
        entry, = self.state["outbox"]
        self.assertEqual(entry["radar"]["scans"], {"online": "invalid", "crypto": "invalid"})

    def test_cli_reads_the_existing_market_root_and_never_touches_it_in_isolation(self):
        self.advance(0, 5, 6)
        archive = self.write_scan()
        before = archive.read_bytes()
        now = self.start+7*M+2000
        with patch.dict(cli.os.environ, BN_STATE_DIR=str(self.root)), \
                patch.object(cli, "scheduler_root", return_value=self.root/"scheduler"), \
                patch.object(cli, "PublicFeed", return_value=self.feed), \
                patch.object(cli, "configure_proxy"), patch.object(cli, "now_ms", return_value=now), \
                patch.object(cli, "tick", side_effect=lambda *a, **kw: B.tick(*a, **kw, clock=lambda: now)):
            for isolated in (False, True):
                directory = self.root/str(isolated)
                directory.mkdir()
                cli.save(directory/"paper.json", self.state)
                with redirect_stdout(StringIO()) as out:
                    cli.run(directory, isolated=isolated)
                    cli.run(directory, isolated=isolated)
                self.assertEqual(out.getvalue().count("主扫描"), int(not isolated))
                self.assertEqual(out.getvalue().count("A 级开仓"), 1)
        self.assertEqual(archive.read_bytes(), before)
