#!/usr/bin/env python3
"""One idempotent Alpha paper tick. Only new notifications go to Hermes stdout."""
import argparse
from contextlib import contextmanager
from dataclasses import fields
import fcntl
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent/"research/alpha_marketwide_2026"))
from beijing import stamp
import burst_watch as BW
import buy_flow_watch as BF
import continuation_watch as C
import extended_retest as X
import surge_watch as S
import trend_watch as TW
from hermes_bn_marketwide import configure_proxy
from paper_feed import PublicFeed, now_ms
from paper_runner import MINUTE, due, initial, migrate_calendar, status, tick
from paper_timing import annotate_output
from radar_link import link_alerts
from risk_guide import RiskCap, RiskGuide


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def observation_lines(output):
    """Fold only simultaneous bullish observations. Preserve each event in the ledger."""
    moves = S.KINDS+(BF.KIND, BW.KIND)+TW.KINDS
    keys = {(e["at"], e["symbol"]) for e in output if e["kind"] in moves}
    groups = {}
    for i, e in enumerate(output):
        key = e["at"], e.get("symbol")
        kind = e["kind"]
        compatible = (kind in moves+X.KINDS+C.KINDS+("restart", "restart_break")
                      or (kind == "lite" and e.get("observation", {}).get("side") == "多"))
        groups.setdefault(key if compatible and key in keys else i, []).append(e)
    for parts in groups.values():
        if len(parts) == 1:
            yield parts[0]["text"]
            continue
        labels = {"lite": "轻量异动", "surge_early": "日内大涨观察",
                  "restart": "接近昨高", "continuation_early": "强市整理", "extended_touch": "扩展回踩"}
        primary = next(e for e in parts if e["kind"] in moves)
        lines = [primary["text"]]
        for e in parts:
            if e is primary:
                continue
            # Condense duplicate heads-ups, retain independent confirmation details.
            if e["kind"] in labels and e["kind"] != "restart":
                lines.append("同时触发 · "+labels[e["kind"]])
            else:
                lines.append(e["text"])
        yield "\n".join(lines)


def emit(path, state, *, restart=None, recheck=None, extended=None, continuation=None,
         lite=None, watch_b=None, prealerts=None, surge=None, buy_flow=None, burst=None, trend=None):
    if not state["outbox"]:
        return False
    ready = now_ms()
    # Manual observations expire at the end of their reference minute.
    fresh = []
    for item in state["outbox"]:
        if item["kind"] in X.KINDS and not X.allow_output(state, item, ready, extended):
            continue
        if item["kind"] in ("restart", "restart_break", "restart_recheck"):
            mode = state.get("restart_mode") if restart is None else restart
            enabled = state.get("restart_recheck") if recheck is None else recheck
            disabled = item["kind"] == "restart_recheck" and not enabled
            if ready >= item["at"]+MINUTE or mode != "notify" or disabled:
                info = state.setdefault("restart", {"recent": []})
                key = "expired" if ready >= item["at"]+MINUTE else "suppressed"
                if item["kind"] == "restart_recheck":
                    key = "recheck_"+key
                else:
                    is_break = item["kind"] == "restart_break"
                    if is_break:
                        key = "break_"+key
                    waiting = info.get("pending_recheck" if is_break else "pending_break", {})
                    if waiting.get(item["symbol"], {}).get("at") == item["at"]:
                        del waiting[item["symbol"]]
                info[key] = info.get(key, 0)+1
                continue
        expired = ready >= item["at"]+MINUTE
        if item["kind"] in TW.KINDS:
            info = state["trend"]
            mode = info["mode"] if burst is None else burst
            if expired or mode != "notify" or trend is False:
                S.count(info, "stale" if expired else "suppressed")
                continue
        if item["kind"] == BW.KIND:
            info = state[BW.KIND]
            mode = info["mode"] if burst is None else burst
            if expired or mode != "notify":
                S.count(info, "stale" if expired else "suppressed")
                continue
        if item["kind"] == BF.KIND:
            info = state["buy_flow"]
            mode = info["mode"] if buy_flow is None else buy_flow
            if expired or not BF.notify(mode, item["observation"]["tier"]):
                S.count(info, "stale" if expired else "suppressed")
                continue
        if item["kind"] in S.KINDS:
            info = state["surge"]
            mode = info["mode"] if surge is None else surge
            if expired or mode != "notify":
                S.count(info, "stale" if expired else "suppressed")
                continue
        if item["kind"] in C.KINDS:
            info = state["continuation"]
            mode = info["mode"] if continuation is None else continuation
            if expired or mode != "notify":
                C.count(info, "stale_output" if expired else "suppressed")
                continue
        if item["kind"] == "warning" and prealerts is False:
            continue
        if item["kind"] == "lite" and (expired or lite in ("off", "log")):
            info = state.setdefault("lite", {})
            key = "expired" if expired else "suppressed"
            info[key] = info.get(key, 0)+1
            continue
        if item["kind"] == "watch_b" and (expired or watch_b is False):
            key = "watch_b_expired" if expired else "watch_b_suppressed"
            state[key] = state.get(key, 0)+1
            last = state.get("watch_b_last", {})
            if last.get(item["symbol"]) == item["at"]:
                del last[item["symbol"]]
            continue
        fresh.append(item)
    state["outbox"] = fresh
    if not fresh:
        save(path, state)
        return False
    label = stamp(ready, seconds=True)
    manual = (("watch_b", "lite", "restart", "restart_break", "restart_recheck", BF.KIND, BW.KIND)
              + TW.KINDS + X.KINDS + C.KINDS + S.KINDS)
    channel = "人工观察" if all(e["kind"] in manual for e in fresh) else "模拟盘"
    lines = [f"BBN Alpha {channel} · {label} 北京时间"]
    # Keep the saved queue untouched if stdout fails before the ledger is committed.
    output = []
    for queued in fresh:
        item = queued.copy()
        if "timing" in queued:
            item["timing"] = queued["timing"].copy()
        item["ready_ts"] = ready
        item["ready_delay_ms"] = ready-item["at"]
        annotate_output(item, ready)
        output.append(item)
    lines.extend(observation_lines(output))
    print("\n\n".join(lines), flush=True)
    flushed = now_ms()
    for item in output:
        if "timing" in item:
            item["timing"]["flushed_ts"] = flushed
    state.setdefault("events", []).extend(output)
    state["outbox"] = []
    save(path, state)
    return True


@contextmanager
def try_lock(path):
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def scheduler_root():
    # Stable across checkouts, timer types, working directories and BN_PAPER_DIR.
    return Path.home()/".hermes/state/bbn"


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def claim(path, directory, at):
    """Pin one active ledger across adjacent minutes, even if timer order flips."""
    lease = read_json(path, {})
    last = lease.get("last", 0)
    if lease.get("directory") not in (None, str(directory)) and at <= last+2*MINUTE:
        lease.update(suppressed_directory=str(directory), suppressed_at=at)
        save(path, lease)
        return False
    if lease.get("directory") != str(directory) or at > last:
        lease.update(directory=str(directory), last=at)
        save(path, lease)
    return True


def process(path, state, at, prealerts, watch_b, market_root, lite, restart="off", guide=None, cap=None,
            recheck=False, extended="off", continuation="off", surge="off", buy_flow="off", burst="off", trend=False):
    emitted = emit(path, state, restart=restart, recheck=recheck, extended=extended,
                   continuation=continuation, lite=lite, watch_b=watch_b, prealerts=prealerts,
                   surge=surge, buy_flow=buy_flow, burst=burst, trend=trend)
    if not due(state, at, prealerts=prealerts, lite=lite, restart=restart, continuation=continuation,
               surge=surge, buy_flow=buy_flow, burst=burst, trend=trend):
        return
    # Allow a just-closed candle to become available. Never shift the signal clock.
    time.sleep(max(0, (at+2000-now_ms())/1000))
    configure_proxy()
    errors = tick(state, PublicFeed(lite=lite != "off"), at, prealerts=prealerts,
                  watch_b=watch_b, lite=lite, restart=restart, guide=guide, cap=cap, recheck=recheck,
                  extended=extended, continuation=continuation, surge=surge, buy_flow=buy_flow, burst=burst, trend=trend)
    link_alerts(state["outbox"], market_root)
    save(path, state)
    emitted = emit(path, state) or emitted
    if errors:
        print("模拟盘数据异常 | "+" | ".join(errors), file=sys.stderr)
        # Hermes treats a nonzero script exit as a failed run. Preserve valid
        # stdout even if another instrument failed in the same minute.
        if not emitted:
            return 1


def run(directory, *, prealerts=True, watch_b=False, report=False, skips=False, isolated=False, lite="off",
        restart="off", guide=None, cap=None, recheck=False, extended="off", continuation="off",
        surge="off", buy_flow="off", burst="off", trend=False):
    directory = directory.expanduser().resolve()
    directory.mkdir(exist_ok=True, parents=True)
    path = directory/"paper.json"
    root = directory if isolated else scheduler_root()
    lease = root/"alpha-paper-scheduler.json"
    # Keep the original per-ledger lock for compatibility with an older worker.
    with try_lock(directory/"paper.lock") as locked:
        if not locked:
            if report or skips:
                print("模拟盘正在更新", file=sys.stderr)
            return
        state = read_json(path, initial())
        if state.get("version") != 1:
            raise ValueError("Unsupported paper state")
        migrate_calendar(state)
        if report:
            summary = status(state)
            summary["scheduler"] = read_json(lease, {})
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return
        if skips:
            for item in state.get("skip_log", []):
                print(json.dumps(item, ensure_ascii=False))
            return
        root.mkdir(exist_ok=True, parents=True)
        with try_lock(root/"alpha-paper-scheduler.lock") as leader:
            if not leader:
                return
            at = now_ms()//MINUTE*MINUTE
            if claim(lease, directory, at):
                market_root = directory if isolated else Path(os.environ.get("BN_STATE_DIR", root))
                return process(path, state, at, prealerts, watch_b, market_root, lite, restart, guide, cap,
                               recheck=recheck, extended=extended, continuation=continuation, surge=surge,
                               buy_flow=buy_flow, burst=burst, trend=trend)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, help="Ledger directory (default BN_PAPER_DIR or Hermes state)")
    reports = parser.add_mutually_exclusive_group()
    reports.add_argument("--status", action="store_true", help="Show local stats without fetching or sending")
    reports.add_argument("--skips", action="store_true", help="Print retained skip records as JSON Lines")
    parser.add_argument("--isolated", action="store_true", help="Run a separate test ledger with explicit --state")
    parser.add_argument("--no-prealerts", action="store_true", help="Disable unconfirmed early alerts")
    parser.add_argument("--watch-b", action="store_true",
                        help="Show confirmed B signals with >=60%% directional taker flow for manual review only")
    parser.add_argument("--lite-radar", choices=("off", "log", "notify"), default="off",
                        help="Optional early five-minute observations. Log locally or notify for manual review.")
    parser.add_argument("--burst-watch", choices=("off", "log", "notify"), default="off",
                        help="Rank Alpha A+/A breakouts and 15:00 Beijing supplements. Four daily, no orders.")
    parser.add_argument("--trend-watch", action="store_true",
                        help="Extend --burst-watch with 2x sustained buying, one 15:00+ slot and BE rechecks.")
    parser.add_argument("--buy-flow-watch", choices=("off", "log", "notify", "all"), default="off",
                        help="Grade the first 20 daily 6%% moves. notify sends sustained buying, all sends all tiers.")
    parser.add_argument("--surge-watch", choices=("off", "log", "notify"), default="off",
                        help="Track the first three Beijing-day 8%% moves and volume/OI breakouts. No orders.")
    parser.add_argument("--restart-watch", choices=("off", "log", "notify"), default="off",
                        help="Watch Beijing-day pullbacks and confirmed breaks of yesterday's high. No orders.")
    parser.add_argument("--restart-recheck", action="store_true",
                        help="Recheck the next five-minute close once after a restart breakout")
    parser.add_argument("--extended-retest", choices=("off", "log", "notify"), default="off",
                        help="Observe extra weak-market retests and breakouts separately. No orders.")
    parser.add_argument("--continuation-watch", choices=("off", "log", "notify"), default="off",
                        help="Observe strong-market pauses and volume breaks on 1m and 5m closes. No orders.")
    group = parser.add_argument_group("USDT risk references and optional paper stop limit")
    group.add_argument("--risk-guide", action="store_true", help="Show manual examples on A/B and breakout confirmations")
    group.add_argument("--risk-cap", action="store_true",
                       help="Limit initial risk on new paper positions and B examples after grading")
    group.add_argument("--margin-u", type=float, help="Example margin (default 250)")
    group.add_argument("--leverage", type=float, help="Example leverage (default 5)")
    group.add_argument("--risk-u", type=float, help="Loss budget for manual examples and optional paper cap (default 75)")
    group.add_argument("--breakeven-u", type=float, help="Profit to move stop to cost (default 25)")
    group.add_argument("--lock-trigger-u", type=float, help="Profit to start locking gains (default 100)")
    group.add_argument("--lock-u", type=float, help="Profit to protect (default 50)")
    group.add_argument("--reduce-u", type=float, help="Consider reducing above this profit (default 200)")
    args = parser.parse_args()
    if args.trend_watch and args.burst_watch == "off":
        parser.error("--trend-watch requires --burst-watch log or notify")
    if args.restart_recheck and args.restart_watch == "off":
        parser.error("--restart-recheck requires --restart-watch log or notify")
    settings = {f.name: getattr(args, f.name) for f in fields(RiskGuide) if getattr(args, f.name) is not None}
    sizing = {f.name: settings[f.name] for f in fields(RiskCap) if f.name in settings}
    if sizing and not (args.risk_guide or args.risk_cap):
        parser.error("USDT sizing requires --risk-guide or --risk-cap")
    if settings.keys()-sizing.keys() and not args.risk_guide:
        parser.error("Manual profit thresholds require --risk-guide")
    try:
        guide = RiskGuide(**settings) if args.risk_guide else None
        cap = RiskCap(**sizing) if args.risk_cap else None
    except ValueError as exc:
        parser.error(str(exc))
    default = Path(os.environ.get("BN_PAPER_DIR", scheduler_root()/"alpha-paper"))
    if args.isolated and (not args.state or args.state.expanduser().resolve() == default.expanduser().resolve()):
        parser.error("--isolated requires a separate test directory via --state")
    try:
        return run(args.state or default, prealerts=not args.no_prealerts, watch_b=args.watch_b, report=args.status,
                   skips=args.skips, isolated=args.isolated, lite=args.lite_radar,
                   restart=args.restart_watch, guide=guide, cap=cap, recheck=args.restart_recheck,
                   extended=args.extended_retest, continuation=args.continuation_watch, surge=args.surge_watch,
                   buy_flow=args.buy_flow_watch, burst=args.burst_watch, trend=args.trend_watch)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"BBN 模拟盘运行失败 | {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
