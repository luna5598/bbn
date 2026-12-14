"""Timing, alert denominators, breadth and portfolio tests on synthetic candles."""
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research/alpha_marketwide_2026"))
import early_signals as E
from fetch_market import FIVE, Q, H, unpack
from snapshot_study import aggregate

T = E.utc_day("2026-06-04")


def bar(i, opened=99, close=99, volume=100_000, buy=.50):
    t = T+i*FIVE
    return [t, opened, max(100, opened, close), min(98, opened, close), close, 0,
            t+FIVE-1, volume, 0, 0, volume*buy]


def source(kind):
    return dict(symbol="XUSDT", signal_ts=T, kind=kind, level=100, order=0,
                side="多", close=99.5 if kind == "long" else 103)


def decide(kind, candles, end):
    return {r["route"]: r["decision_ts"] for r in
            E.decisions(source(kind), {b[0]: b for b in candles}, end)}


class EarlyTests(unittest.TestCase):
    def test_near_high_uses_prior_data_and_closed_atr(self):
        bars = [bar(i) for i in range(-73, -1)]
        now = bar(-1, 99, 99.5, 200_000, .6)
        self.assertIsNone(E.near_high(bars, 71, 1))
        accepted = E.near_high(bars+[now], 72, 1)
        self.assertEqual(accepted["volume_ratio"], 2)
        self.assertEqual(E.near_high(bars+[now, bar(0, 110, 130)], 72, 1), accepted)
        self.assertIsNone(E.near_high(bars+[now], 72, .99))
        for bad in (bar(-1, 99, 99.5, 199_999, .6), bar(-1, 99, 99.5, 200_000, .599),
                    bar(-1, 99, 100.1, 200_000, .7), bar(-1, 99.5, 99.5, 200_000, .7)):
            self.assertIsNone(E.near_high(bars+[bad], 72, 1))

    def test_long_can_warn_even_if_there_is_no_future_breakout(self):
        bars = [bar(i) for i in range(7)]
        bars[6] = bar(6, 99, 102)
        self.assertEqual(decide("long", [], T), {E.LONG: T})
        self.assertEqual(decide("long", bars, T+7*FIVE), {E.LONG: T})
        bars[5] = bar(5, 99, 102)
        self.assertEqual(decide("long", bars, T+6*FIVE-1), {E.LONG: T})
        self.assertEqual(decide("long", bars, T+6*FIVE), {E.LONG: T, E.BREAK: T+6*FIVE})

    def test_fade_before_loss_only_once_and_not_on_the_same_bar(self):
        bars = [bar(-1, 101, 103, buy=.7), bar(0, 103, 102, buy=.45),
                bar(1, 102, 101, buy=.4), bar(2, 101, 99, buy=.2)]
        self.assertEqual(decide("short", bars, T+FIVE-1), {})
        self.assertEqual(decide("short", bars, T+3*FIVE), {E.SHORT: T+FIVE, E.LOSS: T+3*FIVE})
        bars[1] = bar(0, 103, 99, buy=.45)
        self.assertEqual(decide("short", bars, T+3*FIVE), {E.LOSS: T+FIVE})

    def test_fade_requires_actual_decline_in_buy_share_and_trades(self):
        for prior, current in ((.4, .42), (.7, .50), (.4, .40)):
            bars = [bar(-1, 101, 103, buy=prior), bar(0, 103, 102, buy=current)]
            self.assertEqual(decide("short", bars, T+FIVE), {})
        bars = [bar(i, 103, 103, buy=.6) for i in range(-1, 5)] + [bar(5, 103, 102, buy=.3)]
        self.assertEqual(decide("short", bars, T+6*FIVE), {})
        bars[1] = bar(0, 103, 102, volume=0, buy=.2)
        self.assertEqual(decide("short", bars, T+FIVE), {})

    def test_selection_ranks_before_dedup_and_respects_warmup(self):
        def candidate(s, ratio):
            return dict(symbol=s, side="多", stage="impulse", volume_ratio=ratio, taker_buy_ratio=.6)
        items = [candidate(str(i), i) for i in range(5)]
        frames = {T-FIVE: items[-1:], T: items, T+H: items}
        ranked = list(E.rank_warnings(frames, T))
        self.assertEqual([r["symbol"] for r in ranked], list("3214321"))
        self.assertEqual([r["order"] for r in ranked[:3]], [0, 1, 2])

    def test_breadth_excludes_self_does_not_leak_next_quarter(self):
        peers = {str(i): (1 if i < 15 else -1) for i in range(25)}
        changes = {T: dict(peers, X=-1), T+Q: {str(i): -1 for i in range(25)}}
        self.assertEqual(E.market_at(changes, "X", T+2*FIVE), "broad_up")
        self.assertEqual(E.market_at(changes, "X", T+Q), "broad_down")
        self.assertEqual(E.market_at(changes, "X", T-FIVE), "unknown")
        orders = [dict(route=route, side=side, market=mood, symbol="X", signal_ts=T)
                  for route, side in [(E.LONG, "多"), (E.SHORT, "空"), (E.LOSS, "空")]
                  for mood in ["broad_up", "broad_down", "mixed", "unknown"]]
        sets = dict(E.groups(orders, []))
        self.assertEqual(len(sets["combined"]), 8)
        self.assertEqual(sets["switch"], [orders[0], orders[5]])

    def test_denominator_includes_unfilled_alerts_and_radar_is_strictly_later(self):
        x = source("long")
        y = dict(x, symbol="Y")
        rows = [E.decision(x, E.LONG, T), E.decision(y, E.LONG, T), E.decision(y, E.BREAK, T+FIVE)]
        result = E.diagnostics(rows, E.LONG, E.BREAK, [], {"XUSDT": [T, T+7*FIVE], "Y": [T+Q]})
        self.assertEqual((result["alerts"], result["matched"], result["unconfirmed"]), (2, 1, 1))
        self.assertEqual((result["radar_matches"], result["radar_lead_min"]), (1, 15))
        self.assertIsNone(result["unconfirmed_mean_R"])

    def test_real_execution_clocks_and_censored_decisions(self):
        bars = [bar(i) for i in range(-320, 120)]
        bars[319] = bar(-1, 99, 99.5, 200_000, .6)
        bars[320] = bar(0, 99.5, 101)
        bars[343] = bar(23, 100, 103, buy=.7)
        bars[344] = bar(24, 103, 102, buy=.4)
        bars[345] = bar(25, 102, 99, buy=.3)
        data = (T-H, aggregate(bars, Q), aggregate(bars, H), bars)
        symbol = "XUSDT"
        long = list(E.warnings(symbol, data, T, T+FIVE))
        self.assertEqual([r["signal_ts"] for r in long], [T])
        alerts = list(E.rank_warnings({T: long}, T))
        alerts.append(dict(source("short"), signal_ts=T+2*H))
        end = T+90*E.DAY
        with patch.object(E, "read_symbol", return_value=data):
            _, rows, events, closes = E.score(((None, symbol, 0, 0, T, end, {}), alerts))
        self.assertEqual({r["route"]: r["entry_ts"]-r["signal_ts"] for r in events},
                         {E.LONG: FIVE, E.BREAK: 2*FIVE, E.SHORT: 2*FIVE, E.LOSS: 3*FIVE})
        for e in events:
            e["market"] = "broad_up"
        # Exclude a right-censored decision from both accounts and the alert denominator.
        rows.append(dict(rows[0], signal_ts=end-Q, decision_ts=end-Q))
        panel = dict(events=events, outcomes=rows, start=T, end=end, radar={}, closes={symbol: closes},
                     coverage={}, snapshot_sha256="a", manifest_sha256="b", membership_basis="test")
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(E, "load_rates", return_value=({}, {symbol: ([], [])}, {})):
                report = E.evaluate(panel, root, root)
            full = report["windows"]["full"]
            self.assertEqual(full["signals"]["long"]["alerts"], 1)
            self.assertEqual(full["pairs"]["short"]["median_extra_min"], -5)
            self.assertEqual(full["accounts"]["switch"]["base"]["trades"], 1)
            self.assertEqual(report["windows"]["block_2"]["signals"]["short"]["alerts"], 0)
            self.assertEqual(len(unpack(root/"early_trades.json.gz")["ledgers"][E.BREAK]["base"]), 1)

    def test_rank_before_rally_cutoff_without_structure_candidates(self):
        def impulse(s, score, gain):
            return dict(source("short"), symbol=s, stage="impulse", score=score, side="多",
                        volume_ratio_15m=3, volume_ratio_1h=2, change_4h_pct=1, change_24h_pct=gain)
        group = [impulse(str(i), i, 10 if i != 3 else 9.99) for i in range(5)]
        _, selected, _, radar = E.select([("X", {}, {T: group}, {T: {i["symbol"]: 1 for i in group}}, [])], T)
        self.assertEqual(set(selected), {"4", "3", "2", "1"})
        bars = {T: bar(0, 103, 99)}
        self.assertEqual(list(E.decisions(selected["3"][0], bars, T+FIVE)), [])
        self.assertEqual([r["route"] for r in E.decisions(selected["2"][0], bars, T+FIVE)], [E.LOSS])
        self.assertEqual(set(radar), {"4", "3", "2", "1"})

    def test_waiting_after_warning_is_independent_of_early_account_fills(self):
        x = source("short")
        alert = E.decision(x, E.SHORT, T+FIVE)
        loss = E.decision(x, E.LOSS, T+2*FIVE)
        self.assertEqual(dict(E.groups([loss], [alert]))[E.AFTER_FADE], [loss])
        self.assertEqual(dict(E.groups([loss], [dict(alert, decision_ts=T+2*FIVE)]))[E.AFTER_FADE], [])
        self.assertEqual(dict(E.groups([loss], [dict(alert, symbol="Y")]))[E.AFTER_FADE], [])
