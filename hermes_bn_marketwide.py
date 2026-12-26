#!/usr/bin/env python3
"""Emit current market alerts for a Hermes script-only cron job."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent / "research/alpha_marketwide_2026"))
from fetch_market import H, Q, fetch, parse_bars, scan_cutoff, unpack
from analyze_market import analyze, closed_activity


def configure_proxy():
    proxy = os.environ.get("BN_PROXY") or os.environ.get("BINANCE_FUTURES_PROXY")
    if not proxy:
        env_file = Path(os.environ.get("BN_ENV_FILE", Path.home() / ".hermes/.env"))
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == "BINANCE_FUTURES_PROXY":
                    proxy = value.strip().strip("\"'")
                    break
        except FileNotFoundError:
            pass
    if proxy:
        os.environ["https_proxy"] = proxy


def beijing(cutoff):
    stamp = datetime.fromtimestamp(cutoff / 1000, ZoneInfo("Asia/Shanghai"))
    return f"{stamp:%m-%d %H:%M} 北京时间"


def render_alerts(summary, replay, inputs):
    cutoff = summary["closed_scan_ms"]
    lines = []
    impulses = (
        (replay["rules"]["baseline"]["alerts"], "放量突破", "high", "前高"),
        (replay.get("short_breakdown_alerts", []), "空头观察·放量破位", "low", "前低"),
    )
    for alerts, title, boundary, boundary_label in impulses:
        for alert in alerts:
            if alert["signal_ts"] != cutoff:
                continue
            symbol, period = alert["symbol"], alert["impulse_period"]
            interval = Q if period == "15m" else H
            raw = unpack(inputs / f"{symbol}-{period}.json.gz")
            candles = parse_bars(raw[-25:], interval, cutoff // interval * interval, minimum=25)
            features = closed_activity(candles, interval, cutoff, period)
            change = features[f"price_change_{period}"]
            volume = features[f"volume_ratio_{period}"]
            close = features[f"price_close_{period}"]
            level = features[f"prior_{boundary}_{period}"]
            lines.append(f"{symbol}｜{period} {title}｜{change:+.2f}%｜量 {volume:.2f} 倍"
                         f"｜收 {close:.10g}｜{boundary_label} {level:.10g}")
    for alert in replay["rules"]["hour_up"]["alerts"]:
        if alert["signal_ts"] != cutoff:
            continue
        lines.append(f"{alert['symbol']}｜15m 缠论{alert['point']}｜1h 笔向上｜收 {alert['signal_close']:.10g}")
    if not lines:
        return ""
    market = "币安全部加密 USDT 永续" if summary["universe_scope"] == "crypto" else "币安 Alpha"
    header = f"{market}｜{beijing(cutoff)}｜扫描 {summary['roster']} 个合约"
    return "\n".join([header, *lines])


def emit_pending(directory):
    pending = directory / "pending.txt"
    if pending.is_file():
        print(pending.read_text(encoding="utf-8"), flush=True)
        pending.unlink()


def run(state, scope="online"):
    state.mkdir(parents=True, exist_ok=True)
    with (state / "scan.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        cutoff = scan_cutoff(time.time_ns() // 1_000_000)
        destination = state / str(cutoff)
        if destination.exists():
            emit_pending(destination)
            return
        configure_proxy()
        with TemporaryDirectory(prefix=".scan-", dir=state) as directory:
            inputs = Path(directory) / "input"
            output = Path(directory) / "output"
            with redirect_stdout(sys.stderr):
                capture = fetch(inputs, scope=scope, workers=16)
                if capture["cutoff_ms"] != cutoff:
                    raise ValueError("币安行情截止与本轮扫描时点不一致")
                if capture.get("repaired"):
                    print(beijing(cutoff), scope, "补采成功", json.dumps(capture["repaired"], ensure_ascii=False))
                if capture["errors"]:
                    details = json.dumps(capture["errors"], ensure_ascii=False)
                    raise ValueError(f"{beijing(cutoff)} {len(capture['errors'])} 路 K 线采集失败 {details}")
                analyze(inputs, output, scope)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            if summary["excluded_series"]:
                details = json.dumps(summary["excluded_series"], ensure_ascii=False)
                raise ValueError(f"{beijing(cutoff)} K 线未通过校验 {details}")
            if scan_cutoff(time.time_ns() // 1_000_000) != cutoff:
                raise ValueError("扫描已超过本轮时点")
            message = render_alerts(summary, unpack(output / "replay.json.gz"), inputs)
            if message:
                (output / "pending.txt").write_text(message, encoding="utf-8")
            output.rename(destination)
        emit_pending(destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("online", "crypto"), default="online")
    scope = parser.parse_args().scope
    state = Path(os.environ.get("BN_STATE_DIR", Path.home() / ".hermes/state/bbn"))
    try:
        run(state / ("crypto-marketwide" if scope == "crypto" else "alpha-marketwide"), scope)
    except (OSError, ValueError) as exc:
        print(f"{scope} 扫描失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
