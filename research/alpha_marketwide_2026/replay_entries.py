"""Offline, two-sided entry comparison on a frozen --entry-timing capture."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import hashlib
import json
from math import isfinite
from pathlib import Path

from fetch_market import FIVE, Q, H, REPLAY_HOURS, parse_bars, store, unpack
from analyze_market import LIQUID, P, closed_activity, ranked_episode_selection, regime, strategy
from archive_cache import hourly_from_quarters, load_month
from alpha_roster import AlphaHistory
from entry_timing import (HOLD, MINUTE, POINTS, ROUTES, WINDOWS, confirmations,
                          execute, structural_side)

FILTERS = ("taker", "market", "btc", "oi", "funding", "atr")
# Keep the same source cohort even if a delayed arm happens to finish early.
FOLLOWUP = H + FIVE + HOLD


def read_capture(folder):
    capture = P.read(folder / "capture.json")
    if "timing_asof_ms" not in capture or capture["errors"]:
        raise ValueError("A complete --entry-timing capture is required")
    cutoff, asof = capture["cutoff_ms"], capture["timing_asof_ms"]
    if asof != capture["server_ms"] // FIVE * FIVE or cutoff != asof // Q * Q:
        raise ValueError("Inconsistent capture clocks")
    for name, digest in capture["sha256"].items():
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != digest:
            raise ValueError("Snapshot file changed: " + name)
    market = {}
    for symbol, spec in sorted(capture["matches"].items()):
        onboard = spec["perp_onboard_ts"]
        listed = onboard
        if capture["capture_scope"] != "crypto":
            tokens = spec["tokens"]
            if capture["capture_scope"] == "online":
                tokens = [t for t in tokens if t["offline"] is False and t["fullyDelisted"] is False]
                if not tokens:
                    raise ValueError(f"Not an online Alpha contract: {symbol}")
            listed = max(listed, min(int(t["listingTime"]) for t in tokens))
        if onboard >= cutoff // H * H:
            continue
        series = {}
        for period, step, count in (("15m", Q, 499), ("1h", H, capture["hour_limit"]),
                                    ("5m", FIVE, REPLAY_HOURS * 12 + 2)):
            name = f"{symbol}-{period}.json.gz"
            if name not in capture["sha256"]:
                raise ValueError("Unpinned input: " + name)
            end = asof // step * step
            minimum = min(count, (end - onboard // step * step) // step)
            series[period] = parse_bars(unpack(folder / name), step, end,
                                        onboard=onboard, minimum=minimum)
        market[symbol] = (listed, series["15m"], series["1h"], series["5m"])
    return capture, market


def read_history(folder, start):
    """Replay a fixed panel of complete, same-range 5m archives."""
    groups = defaultdict(list)
    for record in P.read(folder / "manifest-5m.json"):
        if record["status"] != "ok" or record["interval"] != "5m":
            raise ValueError("Incomplete 5m archive")
        groups[record["symbol"]].append(record)
    if not groups or start % Q:
        raise ValueError("Require a non-empty panel and a quarter-aligned start")
    span = None
    market = {}
    for symbol, records in sorted(groups.items()):
        rows = []
        for record in sorted(records, key=lambda r: r["month"]):
            part = load_month(folder, record)
            if not part:
                raise ValueError(f"Empty archive for {symbol}")
            rows.extend(part)
        left, end = rows[0][0], rows[-1][0] + FIVE
        if left % H or end % H or not left + 199 * H <= start < end - FOLLOWUP:
            raise ValueError("Expected whole hours, 199h warmup and a complete follow-up")
        if span is not None and span != (left, end):
            raise ValueError("All symbols must share an archive range")
        span = left, end
        if any(b[0] != left + i * FIVE for i, b in enumerate(rows)):
            raise ValueError(f"Archive gap or overlap for {symbol}")
        quarters = []
        for i in range(0, len(rows), 3):
            block = rows[i:i + 3]
            quarters.append([block[0][0], block[0][1], max(b[2] for b in block), min(b[3] for b in block),
                             block[-1][4], 0, block[-1][6], sum(b[7] for b in block), 0, 0,
                             sum(b[10] for b in block)])
        market[symbol] = (left, quarters, hourly_from_quarters(quarters), rows)
    return dict(capture_scope="fixed_panel", matches=list(market), cutoff_ms=end, timing_asof_ms=end), market


def candidates(market, start, cutoff, period_filter="both", alpha=None, coverage=None):
    """Rank the full roster before any route, outcome or diagnostic filter."""
    frames = candidate_frames(market, start, cutoff, period_filter, alpha, coverage)
    yield from rank_frames(*frames, start)


def candidate_frames(market, start, cutoff, period_filter="both", alpha=None, coverage=None,
                     *, include_structure=True):
    """Collect per-symbol inputs without making any cross-sectional selections."""
    impulses, structures, returns = defaultdict(list), defaultdict(list), defaultdict(dict)
    for symbol, (listed, quarters, hours, _) in market.items():
        stats = coverage[symbol] if coverage is not None else None
        hour_starts = [b[0] for b in hours]
        strokes, seen = {}, {}
        for i, bar in enumerate(quarters):
            ts = bar[0] + Q
            if ts > cutoff:
                break
            if ts < listed or i < 16:
                continue
            if not P.historical_identity(symbol, ts)["allowed"]:
                if stats is not None and ts == cutoff:
                    stats["latest"] = "identity_guard"
                continue
            identity = alpha.at(ts).get(symbol) if alpha else None
            if alpha and (not identity or ts - identity[1] < 25 * H):
                continue
            change = 100 * (bar[4] / quarters[i - 16][4] - 1)
            returns[ts][symbol] = change
            right = bisect_right(hour_starts, ts // H * H - H)
            if i < 99 or right < 25:
                continue
            quote = sum(b[7] for b in quarters[i - 95:i + 1])
            if stats is not None and ts == cutoff:
                stats.update(latest="eligible" if quote >= LIQUID else "low_volume", quote_24h=quote)
            if quote < LIQUID:
                continue
            if stats is not None and ts >= start:
                stats["eligible_quarters"] += 1
            quarter = closed_activity(quarters[i - 24:i + 1], Q, ts, "15m")
            # A closed hour gets exactly one opportunity, at the top of the hour.
            feat = {} if period_filter == "1h" else quarter.copy()
            if ts % H == 0 and period_filter != "15m":
                feat.update(closed_activity(hours[right - 25:right], H, ts, "1h"))
            daily = 100 * (bar[4] / quarters[i - 96][4] - 1)
            radar = strategy.build_radar({symbol: {"quote_vol_24h": quote, "change_24h": daily}},
                                         {symbol: feat}, 20_000_000, 1)
            common = dict(signal_ts=ts, symbol=symbol, close=bar[4], quote_24h=quote,
                          change_4h_pct=change, taker_buy_ratio=quarter["taker_buy_ratio_15m"])
            if identity:
                common["alpha_id"], common["perp_onboard_ts"] = identity
            if not include_structure:
                common["change_24h_pct"] = daily
            if radar and radar[0]["stage"] == "impulse":
                r = radar[0]
                period = r["impulse_period"]
                boundary = "prior_high_" if r["side"] == "多" else "prior_low_"
                impulses[ts].append({
                    **common, **{k: r[k] for k in ("stage", "side", "score", "volume_ratio_15m",
                                                   "volume_ratio_1h", "impulse_period")},
                    "level": feat[boundary + period],
                    "impulse_quote_per_5m": feat["quote_volume_" + period] / (3 if period == "15m" else 12),
                })
            if not include_structure:
                continue
            point = P.classify_chanlun_standard(quarters[max(0, i - 198):i + 1], P.TH,
                                                interval_ms=Q, as_of_ts=ts)
            if point.signal not in POINTS.get(point.side, ()):
                continue
            boundary = ts // H * H
            if boundary not in strokes:
                strokes[boundary] = P.classify_chanlun_standard(
                    hours[max(0, right - 199):right], P.TH, interval_ms=H, as_of_ts=boundary).direction
            side = structural_side(point, strokes[boundary], ts, bar[4], seen)
            if side and ts >= start:
                structures[ts].append({**common, "side": side, "point": point.signal,
                                       "structure_ts": point.structure_ts, "level": point.stop})

    return impulses, structures, returns


def rank_frames(impulses, structures, returns, start):
    episodes = {}
    for ts in sorted(set(impulses) | set(structures)):
        ranked = sorted(impulses[ts], key=strategy.radar_rank_key, reverse=True)
        fresh = ranked_episode_selection(ranked, ts, episodes)
        if ts < start:
            continue
        structural = sorted(structures[ts], key=lambda r: (-r["quote_24h"], r["symbol"]))[:4]
        peers = returns[ts]
        rising = sum(v > 0 for v in peers.values())
        for group in (fresh, structural):
            for order, row in enumerate(group):
                mood = regime(rising - int(row["change_4h_pct"] > 0), len(peers) - 1)
                yield {**row, "order": order, "market": mood, "btc_4h_pct": peers.get("BTCUSDT")}


def read_context(path):
    """Optional, point-in-time external observations. Never use a later snapshot."""
    observations = defaultdict(list)
    if path:
        for row in P.read(path):
            if not 0 <= row["observed_ms"] <= row["available_ms"]:
                raise ValueError("Invalid context timestamps")
            records = observations[row["symbol"]]
            if records and records[-1]["available_ms"] >= row["available_ms"]:
                raise ValueError("Context must increase strictly per symbol")
            for key in ("oi_change_1h_pct", "funding_rate"):
                if row.get(key) is not None and not isfinite(row[key]):
                    raise ValueError("Invalid context value")
            records.append(row)
    return observations


def context_at(records, ts):
    i = bisect_right(records, ts, key=lambda row: row["available_ms"])
    if i and ts - records[i - 1]["observed_ms"] <= H:
        return records[i - 1]
    return {}


def passes(row, factor):
    sign = 1 if row["side"] == "多" else -1
    if factor == "market":
        if row["market"] == "unknown":
            return None
        return row["market"] == ("broad_up" if sign == 1 else "broad_down")
    key, predicate = {
        "taker": ("taker_buy_ratio", lambda v: sign * (v - .5) > 0),
        "btc": ("btc_4h_pct", lambda v: sign * v > 0),
        "oi": ("oi_change_1h_pct", lambda v: v > 0),
        "funding": ("funding_rate", lambda v: sign * v <= 0),
        "atr": ("distance_atr", lambda v: v <= 1),
    }[factor]
    value = row.get(key)
    return None if value is None else predicate(value)


def observations(market, grids, start, cutoff, asof, context, period_filter="both", alpha=None, coverage=None):
    sources = candidates(market, start, cutoff, period_filter, alpha, coverage)
    yield from evaluate_sources(sources, market, grids, asof, context, alpha)


def evaluate_sources(sources, market, grids, asof, context, alpha=None, *, decide=confirmations):
    for row, ready in prepare_sources(sources, market, grids, asof, context, alpha, decide=decide):
        if not ready:
            yield row, None
            continue
        event, row["evaluation"] = execute(row, grids[row["symbol"]], row["atr"], asof)
        yield row, event


def prepare_sources(sources, market, grids, asof, context, alpha=None, *, decide=confirmations):
    """Yield decisions and pre-execution eligibility, without inspecting a future fill."""
    for source in sources:
        s, ts = source["symbol"], source["signal_ts"]
        if "point" in source:
            decisions = [{**source, "route": "chanlun", "wait_min": 0, "status": "confirmed",
                          "source_side": source["side"], "decision_ts": ts, "status_ts": ts}]
        else:
            decisions = decide(source, grids[s], asof)
        quarters = market[s][1]
        for row in decisions:
            decision = row["decision_ts"]
            observed_until = asof if row["status"] == "watch" else row["status_ts"]
            if alpha and not alpha.unchanged(s, ts, observed_until):
                row.update(status="invalidated", decision_ts=None, evaluation="alpha_unavailable")
                yield row, False
                continue
            if decision is None:
                yield row, False
                continue
            quarter_end = decision // Q * Q
            right = bisect_right(quarters, quarter_end - Q, key=lambda b: b[0])
            closed = quarters[right - 96:right]
            atr = P.quarter_atr(closed, [b[0] for b in closed], quarter_end)
            latest = grids[s][decision - FIVE][4] if decision > ts else source["close"]
            external = context_at(context.get(s, []), decision)
            row.update(atr=atr, decision_close=latest, delay_min=(decision - ts) // MINUTE,
                       distance_atr=abs(latest - row["level"]) / atr if atr else None,
                       oi_change_1h_pct=external.get("oi_change_1h_pct"),
                       funding_rate=external.get("funding_rate"),
                       available_ms=external.get("available_ms"))
            if ts + FOLLOWUP > asof:
                row["evaluation"] = "immature"
                yield row, False
                continue
            if alpha and not alpha.unchanged(s, ts, decision + FIVE):
                row["evaluation"] = "alpha_unavailable_at_entry"
                yield row, False
                continue
            if sum(b[7] for b in closed) < LIQUID:
                row["evaluation"] = "low_liquidity"
                yield row, False
                continue
            yield row, True


def compare(events, grids, start, end, config, factor):
    """Separate accounts by method, window and actual direction, including empty arms."""
    summary, ledgers = {}, {}
    methods = [("direct", 0), ("chanlun", 0)] + [(r, w) for r in ROUTES for w in WINDOWS]
    for route, wait in methods:
        for side in POINTS:
            name = f"{route}_{wait}_{side}"
            arm = [e for e in events if (e["route"], e["wait_min"], e["side"]) == (route, wait, side)]
            summary[name] = {}
            ledgers[name] = {}
            groups = {"all": arm}
            if factor:
                groups["observed"] = [e for e in arm if passes(e, factor) is not None]
                groups[factor] = [e for e in arm if passes(e, factor)]
            for key, group in groups.items():
                totals = summary[name][key] = {"eligible": len(group)}
                ledgers[name][key] = {}
                for cost in config["scenarios"]:
                    result = P.evaluate(group, grids, start, end, config["portfolio"],
                                        cost["fee_pct"], cost["slippage_pct"], step_ms=FIVE)
                    if not result["valid"]:
                        raise ValueError(f"Invalid portfolio {name}: {result['failures']}")
                    scenario = cost["name"]
                    totals[scenario] = {k: result[k] for k in (
                        "trades", "symbols", "mean_R", "win_rate_pct", "profit_factor", "return_pct",
                        "max_5m_close_liquidation_equity_drawdown_pct", "counts")}
                    ledgers[name][key][scenario] = result["ledger"]
    return summary, ledgers


def preview(rows, asof, route, wait):
    labels = {"watch": "预警", "confirmed": "确认", "invalidated": "失效", "expired": "超时"}
    messages = []
    for r in rows:
        if r["route"] != route or r["status_ts"] != asof:
            continue
        if r["wait_min"] and r["wait_min"] != wait:
            continue
        messages.append(f"模拟{labels[r['status']]}｜{r['symbol']}｜{r['side']}｜{route}"
                        f"｜参考位 {r['level']:.10g}｜等待 {(asof-r['signal_ts'])//MINUTE} 分钟")
    return messages


def replay(folder, output, *, factor=None, context_path=None, split_ms=None, period_filter="both",
           history_start_ms=None, alpha_rosters=None, fixed_panel=False):
    alpha = AlphaHistory(alpha_rosters) if alpha_rosters else None
    if history_start_ms is not None and bool(alpha) == bool(fixed_panel):
        raise ValueError("Choose --alpha-rosters for Alpha history or explicitly opt into --fixed-panel")
    if history_start_ms is None and (alpha or fixed_panel):
        raise ValueError("Historical membership options require --history-start-ms")
    if history_start_ms is None:
        manifest = folder / "capture.json"
        capture, market = read_capture(folder)
        start = capture["cutoff_ms"] - REPLAY_HOURS * H
    else:
        manifest = folder / "manifest-5m.json"
        capture, market = read_history(folder, history_start_ms)
        start = history_start_ms
    cutoff, asof = capture["cutoff_ms"], capture["timing_asof_ms"]
    if alpha:
        capture["capture_scope"] = "online_history"
        coverage = [len(alpha.at(ts).keys() & market.keys()) for ts in range(start, cutoff + 1, Q)]
        if not any(coverage):
            raise ValueError("No contemporaneous Alpha coverage for the supplied contracts")
    if factor in ("funding", "oi") and not context_path:
        raise ValueError("OI and funding comparisons require --context")
    context = read_context(context_path)
    grids = {s: {bar[0]: bar for bar in data[3]} for s, data in market.items()}
    windows = {"full": (start, asof)}
    if split_ms is not None:
        if split_ms % Q or not start + FOLLOWUP < split_ms < asof - FOLLOWUP:
            raise ValueError("Split must be a quarter boundary with two complete evaluation windows")
        windows = {"before": (start, split_ms), "holdout": (split_ms, asof)}
    rows, events = [], []
    eligibility = None
    if history_start_ms is None:
        eligibility = {s: dict(latest="short_history", eligible_quarters=0) for s in capture["matches"]}
    for row, event in observations(market, grids, start, cutoff, asof, context, period_filter, alpha, eligibility):
        rows.append(row)
        if event is not None:
            events.append(event)
    config = P.read(P.EXECUTION_PLAN)
    summary = dict(scope=capture["capture_scope"], asof_ms=asof, start_ms=start,
                   roster=len(capture["matches"]), with_history=len(market),
                   source_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
                   context_sha256=hashlib.sha256(context_path.read_bytes()).hexdigest() if context_path else None,
                   filter=factor, period_filter=period_filter, costs=config["scenarios"], portfolio=config["portfolio"],
                   funding_in_pnl=False, followup_ms=FOLLOWUP, windows={})
    summary["membership_basis"] = ("asof_snapshots" if alpha else
                                   "fixed_panel" if fixed_panel else "current_snapshot")
    if eligibility is not None:
        summary["coverage"] = dict(cutoff_ms=cutoff, min_quote_24h=LIQUID,
                                   latest=dict(Counter(r["latest"] for r in eligibility.values())),
                                   ever_eligible=sum(r["eligible_quarters"] > 0 for r in eligibility.values()),
                                   symbols=eligibility)
    if alpha:
        summary["alpha_history"] = dict(sha256=alpha.sha256, snapshots=len(alpha.times),
                                        quarters=len(coverage), covered_quarters=sum(bool(n) for n in coverage),
                                        max_matched_symbols=max(coverage))
    ledgers = {}
    for name, (left, right) in windows.items():
        cohort = [e for e in events if left <= e["signal_ts"] <= right - FOLLOWUP]
        results, ledgers[name] = compare(cohort, grids, left, right, config, factor)
        states = Counter(r["status"] for r in rows if left <= r["signal_ts"] <= right - FOLLOWUP)
        summary["windows"][name] = dict(start_ms=left, end_ms=right, decisions=dict(states), arms=results)
    output.mkdir(parents=True, exist_ok=True)
    detail = {"observations": rows, "ledgers": ledgers}
    store(output / "entries.json.gz", json.dumps(detail, ensure_ascii=False, allow_nan=False).encode())
    P.dump(output / "entry_summary.json", summary)
    return summary, rows


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directory", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--period", choices=("both", "15m", "1h"), default="both",
                   help="Impulse source period. Both gives 15m precedence at simultaneous breaks.")
    p.add_argument("--filter", choices=FILTERS, help="Compare one filter against the same observed cohort.")
    p.add_argument("--context", type=Path, help="Point-in-time JSON observations for OI/funding.")
    p.add_argument("--history-start-ms", type=int, help="Use manifest-5m.json instead of a live snapshot.")
    universe = p.add_mutually_exclusive_group()
    universe.add_argument("--alpha-rosters", type=Path, help="Point-in-time directory from alpha_roster.py.")
    universe.add_argument("--fixed-panel", action="store_true", help="Unfiltered archive control only.")
    p.add_argument("--split-ms", type=int, help="Freeze a UTC quarter boundary for a purged holdout.")
    p.add_argument("--preview", choices=("direct", "chanlun", *ROUTES),
                   help="Print this 5m slot's simulated transitions only.")
    p.add_argument("--wait", type=int, choices=WINDOWS, default=30)
    args = p.parse_args()
    summary, rows = replay(args.directory, args.output, factor=args.filter,
                           context_path=args.context, split_ms=args.split_ms, period_filter=args.period,
                           history_start_ms=args.history_start_ms, alpha_rosters=args.alpha_rosters,
                           fixed_panel=args.fixed_panel)
    if args.preview:
        for message in preview(rows, summary["asof_ms"], args.preview, args.wait):
            print(message)
    else:
        print(args.output / "entry_summary.json")


if __name__ == "__main__":
    main()
