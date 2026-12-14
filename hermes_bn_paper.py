#!/usr/bin/env python3
"""One idempotent Alpha paper tick. Only new notifications go to Hermes stdout."""
import argparse
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import sys
import time
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent/"research/alpha_marketwide_2026"))
from hermes_bn_marketwide import configure_proxy
from paper_feed import PublicFeed, now_ms
from paper_runner import MINUTE, due, initial, status, tick


def save(path, state):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def emit(path, state):
    if not state["outbox"]:
        return
    ready = now_ms()
    label = datetime.fromtimestamp(ready/1000, ZoneInfo("Asia/Tokyo")).strftime("%m-%d %H:%M:%S")
    lines = [f"BBN Alpha 模拟盘 · {label} JST"]
    for item in state["outbox"]:
        item["ready_ts"] = ready
        item["ready_delay_ms"] = ready-item["at"]
        lines.append(item["text"])
    print("\n\n".join(lines), flush=True)
    state.setdefault("events", []).extend(state["outbox"])
    state["outbox"] = []
    save(path, state)


def run(directory, *, prealerts=True, report=False):
    directory.mkdir(exist_ok=True, parents=True)
    path = directory/"paper.json"
    with (directory/"paper.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if report:
                print("模拟盘正在更新", file=sys.stderr)
            return
        state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else initial()
        if state.get("version") != 1:
            raise ValueError("Unsupported paper state")
        if report:
            print(json.dumps(status(state), ensure_ascii=False, indent=2))
            return
        emit(path, state)
        at = now_ms()//MINUTE*MINUTE
        if not due(state, at, prealerts=prealerts):
            return
        # Allow a just-closed candle to become available. Never shift the signal clock.
        time.sleep(max(0, (at+2000-now_ms())/1000))
        configure_proxy()
        errors = tick(state, PublicFeed(), at, prealerts=prealerts)
        save(path, state)
        emit(path, state)
        if errors:
            print("模拟盘数据异常 | "+" | ".join(errors), file=sys.stderr)
            return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(os.environ.get(
        "BN_PAPER_DIR", Path.home()/".hermes/state/bbn/alpha-paper")))
    parser.add_argument("--status", action="store_true", help="Show local stats without fetching or sending")
    parser.add_argument("--no-prealerts", action="store_true", help="Only emit simulated opens, stop changes and exits")
    args = parser.parse_args()
    try:
        return run(args.state, prealerts=not args.no_prealerts, report=args.status)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"BBN 模拟盘运行失败 | {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
