"""Replay the frozen baseline and rolling_24h alert on recent November data."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from run_study import HERE, RESEARCH, ROOT, digest, load_inputs, millis, read, replay_window, write
from run_followup import DAY, H, Q
from stream_history import REST_URLS, validate_rows

WINDOW_UTC = ("2026-11-11", "2026-11-12")
WARMUP_UTC = "2026-11-08"
START, END = map(millis, WINDOW_UTC)
WARMUP = millis(WARMUP_UTC)
SOURCE_START = START - DAY
PURGE = 510 * 60_000
# The decision was recorded at 11:58:26 UTC. Start at the next quarter boundary.
POST_FREEZE_UTC = "2026-11-11T12:00:00Z"
POST_FREEZE_START = millis(POST_FREEZE_UTC)
DIRECT_PURGE = Q + 6 * H
REST = REST_URLS["www.binance.com"]


def history_url(symbol, end):
    params = urlencode({"symbol": symbol, "interval": "15m", "startTime": SOURCE_START,
                        "endTime": end - 1, "limit": (end - SOURCE_START) // Q})
    return f"{REST}?{params}"


def fetch_symbol_history(symbol, end):
    url = history_url(symbol, end)
    request = Request(url, headers={"Accept-Encoding": "identity", "User-Agent": "bn-phase-research/1"})
    for attempt in range(2):
        try:
            with urlopen(request, timeout=12) as response:
                payload = response.read(1_000_000)
                if response.headers.get("Content-Encoding") == "gzip":
                    payload = gzip.decompress(payload)
            return {"url": url, "sha256": hashlib.sha256(payload).hexdigest(),
                    "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
                    "payload": payload.decode("utf-8")}
        except HTTPError as exc:
            if exc.code < 500 or attempt:
                raise
        except (URLError, TimeoutError):
            if attempt:
                raise


def validate_and_merge(warmup, responses, end=END):
    if set(warmup) != set(responses):
        raise ValueError("REST bundle does not match the frozen cohort")
    raw = {}
    for symbol, history in warmup.items():
        response = responses[symbol]
        if response["url"] != history_url(symbol, end):
            raise ValueError(f"{symbol}: REST response source changed")
        payload = response["payload"]
        if hashlib.sha256(payload.encode("utf-8")).hexdigest() != response["sha256"]:
            raise ValueError(f"{symbol}: REST response hash changed")
        original_rows = json.loads(payload)
        rows = validate_rows(original_rows, "15m", (SOURCE_START, end))
        if len(original_rows) != len(rows) or [row[0] for row in rows] != list(range(SOURCE_START, end, Q)):
            raise ValueError(f"{symbol}: REST 15-minute grid is incomplete")
        overlap = [row for row in history if SOURCE_START <= row[0] < START]
        if rows[:len(overlap)] != overlap or len(overlap) != DAY // Q:
            raise ValueError(f"{symbol}: REST disagrees with the pinned November 10 archive")
        raw[symbol] = [row for row in history if row[0] >= WARMUP] + rows[len(overlap):]
    return raw


def run(args):
    start, end, purge = START, END, PURGE
    evaluation_window = WINDOW_UTC
    if args.post_freeze_until:
        boundary = datetime.fromisoformat(args.post_freeze_until)
        if boundary.tzinfo is None:
            raise ValueError("Include the UTC offset in the end timestamp")
        start, end, purge = POST_FREEZE_START, int(boundary.timestamp() * 1000), DIRECT_PURGE
        if end % Q or not start + purge < end <= int(datetime.now(timezone.utc).timestamp() * 1000):
            raise ValueError("Use a completed UTC quarter boundary after the first six-hour path")
        if (end - SOURCE_START) // Q > 1500:
            raise ValueError("Window exceeds the size of one exchange K-line request")
        evaluation_window = (POST_FREEZE_UTC, boundary.astimezone(timezone.utc).isoformat())

    followup_dir = RESEARCH / "november_followup_2026"
    followup_plan = read(followup_dir / "plan.json")
    archive_history = load_inputs(followup_plan, args.november_cache, args.followup_cache)
    plan_path = HERE / "plan.json"
    plan = read(plan_path)
    plan["alternatives"] = {"rolling_24h": plan["alternatives"]["rolling_24h"]}
    signal_path, execution_path = (ROOT / followup_plan[key] for key in ("signal_plan", "execution_plan"))
    signal, config = read(signal_path), read(execution_path)
    if args.post_freeze_until and config["max_hold_hours"] != 6:
        raise ValueError("The fixed direct-entry replay requires the original six-hour hold")

    args.output.mkdir(parents=True, exist_ok=True)
    bundle_path = args.output / "rest_responses.json.gz"
    if bundle_path.exists():
        responses = json.loads(gzip.decompress(bundle_path.read_bytes()))
    elif args.download:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {symbol: pool.submit(fetch_symbol_history, symbol, end) for symbol in archive_history}
            responses = {symbol: future.result() for symbol, future in futures.items()}
    else:
        raise SystemExit(f"Missing {bundle_path}. Use --download to fetch the fixed window.")
    raw = validate_and_merge(archive_history, responses, end)
    if not bundle_path.exists():
        bundle_path.write_bytes(gzip.compress(json.dumps(responses, ensure_ascii=False).encode(), mtime=0))
    summary, ledgers = replay_window(raw, start, end, purge, plan, signal, config)
    result = {
        "evaluation_window_utc": evaluation_window,
        "last_eligible_scan_boundary_utc": datetime.fromtimestamp((end - purge) / 1000, timezone.utc).isoformat(),
        "warmup_start_utc": WARMUP_UTC,
        "purge_minutes": purge // 60_000,
        "rest_source": REST,
        "new_closed_bars": len(raw) * (end - START) // Q,
        "archive_overlap_matched_bars": len(raw) * DAY // Q,
        "inputs_sha256": {path.name: digest(path) for path in (
            bundle_path, followup_dir / "archives.json", ROOT / followup_plan["cohort"], plan_path,
        )},
        "signal_plan_sha256": digest(signal_path),
        "execution_plan_sha256": digest(execution_path),
        "runner_sha256": digest(Path(__file__)),
        "comparison_sha256": digest(HERE / "run_study.py"),
        **summary,
    }
    write(args.output / "results.json", result)
    (args.output / "ledgers.json.gz").write_bytes(gzip.compress(
        json.dumps(ledgers, ensure_ascii=False).encode(), mtime=0,
    ))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--november-cache", type=Path, required=True)
    parser.add_argument("--followup-cache", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--post-freeze-until", metavar="UTC_TIMESTAMP")
    run(parser.parse_args())
