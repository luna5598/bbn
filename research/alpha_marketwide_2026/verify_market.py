"""Reconcile roster, market breadth, event counts and accepted trades to raw inputs."""
from argparse import ArgumentParser
from collections import defaultdict
import csv
import json
from pathlib import Path

from fetch_market import Q, H, SCOPES, parse_tokens, resolve, ticker_fresh, unpack
from analyze_market import sign_counts


def verify(folder, output, scopes=None):
    if not __debug__:
        raise RuntimeError("Verification requires assertions; run Python without -O")
    meta = json.loads((folder / "capture.json").read_text())
    exchange = unpack(folder / "official_contracts.json.gz")
    capture_scope = meta.get("capture_scope", "all")
    direct = (output/"summary.json").is_file()
    if scopes is None and direct:
        scopes = (json.loads((output/"summary.json").read_text())["universe_scope"],)
    if scopes is None:
        scopes = ("online", "all") if capture_scope == "all" else (capture_scope,)
    specs = {}
    if any(scope != "crypto" for scope in scopes):
        specs, _ = resolve(parse_tokens(unpack(folder / "alpha.json.gz")), exchange, meta["server_ms"],
                           reviewed_pairs=meta.get("reviewed_alpha_pairs", False))
    tickers = {r["symbol"]:r for r in unpack(folder/"official_tickers.json.gz")}
    for scope in scopes:
        directory = output if direct else output/scope
        with (directory/"market.csv").open(encoding="utf-8-sig") as f:
            rows = {r["symbol"]:r for r in csv.DictReader(f)}
        if scope == "crypto":
            expected = {s["symbol"] for s in exchange["symbols"]
                        if s["status"] == "TRADING" and s["quoteAsset"] == "USDT"
                        and s["contractType"] == "PERPETUAL" and s["underlyingType"] == "COIN"
                        and s["onboardDate"] <= meta["server_ms"]}
        else:
            expected = {s for s, spec in specs.items() if scope=="all" or any(
                t["offline"] is False and t["fullyDelisted"] is False for t in spec["tokens"])}
        assert expected == rows.keys()
        summary = json.loads((directory/"summary.json").read_text())
        assert summary["universe_scope"] == scope
        fresh = {s for s in expected if ticker_fresh(tickers.get(s), meta["server_ms"])}
        assert fresh == {s for s, row in rows.items() if row.get("ticker_change_24h_pct")}
        assert summary["tickers_24h"] == sign_counts([float(tickers[s]["priceChangePercent"]) for s in fresh])
        cutoff = meta["cutoff_ms"]
        assert summary["closed_scan_ms"] == cutoff and summary["server_ms"] == meta["server_ms"]
        detail = unpack(directory/"replay.json.gz")
        paths = defaultdict(list)
        for event in detail["events"]:
            paths[event["symbol"]].append(event)
        for arm in detail["rules"].values():
            for label in arm["mature_alert_labels"]:
                paths[label["symbol"]].append(label)
        assert paths.keys() <= expected
        changes = []
        for symbol, data in rows.items():
            if not data.get("change_4h_pct") and symbol not in paths:
                continue
            candles = {int(r[0]): r for r in unpack(folder/(symbol+"-15m.json.gz"))}
            if data.get("change_4h_pct"):
                changes.append(100*(float(candles[cutoff-Q][4])/float(candles[cutoff-4*H-Q][4])-1))
            for label in paths.get(symbol, []):
                entry = label["reference_ts"]
                opening = float(candles[entry][1])
                assert label["reference_open"] == opening and entry + 6*H <= cutoff
                if "signal_ts" in label:
                    assert label["signal_ts"] + Q == entry
                first = next((t for t in range(entry, entry+6*H, Q)
                              if 100*(float(candles[t][2])/opening-1) >= 10), None)
                target = label["first_ten_bar"] if "signal_ts" in label else label["first_hit_bar"]
                assert first == target, (symbol, entry, first)
        assert sign_counts(changes) == summary["breadth_4h"]
        assert len(detail["events"]) == summary["independent_price_events"]
        if "short_breakdown_alerts" in detail:
            alerts = detail["short_breakdown_alerts"]
            signals = {(r["symbol"], r["signal_ts"]) for r in alerts}
            assert len(signals) == len(alerts) == summary["short_breakdown"]["replay_alerts"]
            assert all(s in expected and summary["start_ms"] <= ts <= cutoff for s, ts in signals)
            current_shorts = {s for s, ts in signals if ts == cutoff}
            assert len(current_shorts) == summary["short_breakdown"]["current_alerts"]
            assert current_shorts == {s for s, row in rows.items() if row["short_breakdown_fresh_alert"] == "True"}
            if "portfolios" in summary["short_breakdown"]:
                portfolios = summary["short_breakdown"]["portfolios"]
                trades = detail["short_breakdown_trades"]
                assert portfolios.keys() == trades.keys()
                for scenario, ledger in trades.items():
                    totals = portfolios[scenario]
                    assert len(ledger) == totals["trades"]
                    assert all(t["side"] == "空" and (t["symbol"], t["signal_ts"]) in signals
                               and t["entry_ts"] == t["signal_ts"] + Q
                               and t["entry_ts"] + 6 * H <= cutoff and t["exit_ts"] <= cutoff
                               for t in ledger)
                    if ledger:
                        assert abs(sum(t["R"] for t in ledger)/len(ledger) - totals["mean_R"]) < 1e-10
        for arm, record in detail["rules"].items():
            results=summary["rules"][arm]
            signals = {(r["symbol"],r["signal_ts"]) for r in record["alerts"]}
            assert len(signals)==len(record["alerts"])
            assert not any(ts>cutoff for _,ts in signals)
            assert sum(ts==cutoff for _,ts in signals)==results["current_alerts"]
            labels=record["mature_alert_labels"]
            assert len(labels)==results["mature_alerts"]
            assert all(r["signal_ts"]+Q+6*H<=cutoff for r in labels)
            assert sum(r["first_ten_bar"] is not None for r in labels)==results["hits"]
            for scenario, ledger in record["trades"].items():
                summary_cost=results["portfolios"][scenario]
                assert len(ledger)==summary_cost["trades"]
                assert all((t["symbol"],t["signal_ts"]) in signals and
                           t["entry_ts"]==t["signal_ts"]+Q and t["exit_ts"]<=cutoff for t in ledger)
                if ledger: assert abs(sum(t["R"] for t in ledger)/len(ledger)-summary_cost["mean_R"])<1e-10
        print(scope,len(rows),"symbols; breadth, maturity and both costed ledgers verified")


if __name__=="__main__":
    p=ArgumentParser(description=__doc__)
    p.add_argument("directory",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--scope", choices=SCOPES, action="append")
    args=p.parse_args()
    verify(args.directory,args.output,args.scope)
