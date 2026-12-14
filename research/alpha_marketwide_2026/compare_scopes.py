"""Compare independent Alpha and crypto rankings on the same frozen 72-hour market."""
import argparse
from collections import Counter
from pathlib import Path
from statistics import mean, median

from fetch_market import (KlineBudget, alpha_online, eligible_coin_perps, fetch,
                          parse_tokens, resolve, unpack)
from replay_entries import P, replay

SCOPES = ("online", "crypto")


def capture_pair(root, workers):
    budget = KlineBudget()
    for scope in SCOPES:
        capture = fetch(root / scope, scope=scope, entry_timing=True, workers=workers, budget=budget,
                        seed_online=root / "online" if scope == "crypto" else None)
        if capture["errors"]:
            raise ValueError(f"Incomplete {scope} capture. Resume the same directory after checking errors.")


def validate_pair(root):
    online, crypto = [P.read(root / scope / "capture.json") for scope in SCOPES]
    for scope, info in zip(SCOPES, (online, crypto)):
        if info.get("capture_scope") != scope or "timing_asof_ms" not in info or info["errors"]:
            raise ValueError(f"Expected a complete {scope} timing capture")
    if any(online[k] != crypto[k] for k in ("server_ms", "cutoff_ms", "timing_asof_ms", "hour_limit")):
        raise ValueError("Different capture clocks or warmup")
    required = {"server.json.gz", "official_contracts.json.gz", "official_tickers.json.gz", "alpha.json.gz"}
    if not required <= online["sha256"].keys():
        raise ValueError("Missing roster inputs")
    for name, digest in online["sha256"].items():
        if name != "alpha.json.gz" and crypto["sha256"].get(name) != digest:
            raise ValueError("Different shared input: " + name)
    # Verify both full rosters, not just that the smaller one is a subset.
    server = int(unpack(root / "online/server.json.gz")["serverTime"])
    exchange = unpack(root / "online/official_contracts.json.gz")
    tokens = parse_tokens(unpack(root / "online/alpha.json.gz"))
    matches, _ = resolve(tokens, exchange, server, reviewed_pairs=True)
    expected = {s: inst for s, inst in matches.items() if alpha_online(inst)}
    full = {s["symbol"]: {"perp_onboard_ts": int(s["onboardDate"])}
            for s in eligible_coin_perps(exchange, server)}
    if not expected or online["server_ms"] != server or expected != online["matches"] or full != crypto["matches"]:
        raise ValueError("Roster disagrees with the frozen exchange or Alpha list")
    return dict(server_ms=server, asof_ms=online["timing_asof_ms"], cutoff_ms=online["cutoff_ms"],
                alpha_tokens=len(tokens), matched_perps=len(matches), online=len(expected),
                inactive_alpha=len(matches)-len(expected), crypto=len(full))


def signal_key(row):
    return row["symbol"], row["signal_ts"], row["side"]


def paired_continuation(ledgers, side):
    """Conditional diagnostic only. Both independent accounts must have filled."""
    direct = {signal_key(t): t for t in ledgers[f"direct_0_{side}"]["all"]["base"]}
    waited = {signal_key(t): t for t in ledgers[f"continuation_15_{side}"]["all"]["base"]}
    common = sorted(direct.keys() & waited.keys())
    delta = [waited[k]["R"] - direct[k]["R"] for k in common]
    # A full stop can be -1 R to within machine precision in both accounts.
    delta = [d if abs(d) > 1e-10 else 0.0 for d in delta]
    by_symbol = Counter()
    for key, d in zip(common, delta):
        by_symbol[key[0]] += d
    top = max(by_symbol, key=by_symbol.get, default=None)
    rest = [d for k, d in zip(common, delta) if k[0] != top]
    return dict(pairs=len(common), improved=sum(d > 0 for d in delta), tied=delta.count(0),
                direct_mean_R=mean(direct[k]["R"] for k in common) if common else None,
                continuation_mean_R=mean(waited[k]["R"] for k in common) if common else None,
                mean_delta_R=mean(delta) if common else None,
                median_delta_R=median(delta) if common else None,
                top_delta_symbol=top, pairs_ex_top=len(rest),
                mean_delta_ex_top_R=mean(rest) if rest else None)


def compare_scopes(root, output):
    report = validate_pair(root)
    report["scopes"] = {}
    impulses = {}
    for scope in SCOPES:
        folder = output / scope
        summary, rows = replay(root / scope, folder)
        coverage = summary["coverage"]
        ledgers = unpack(folder / "entries.json.gz")["ledgers"]["full"]
        impulses[scope] = {signal_key(r) for r in rows if r["route"] == "direct"}
        report["scopes"][scope] = dict(
            source_sha256=summary["source_sha256"], with_history=summary["with_history"],
            latest=coverage["latest"], ever_eligible=coverage["ever_eligible"],
            breakouts=dict(Counter(k[2] for k in impulses[scope])),
            paired_continuation={side: paired_continuation(ledgers, side) for side in ("多", "空")})
    alpha, full = impulses["online"], impulses["crypto"]
    report["shared_breakouts"] = len(alpha & full)
    report["alpha_only_breakouts"] = sorted(alpha - full)
    P.dump(output / "scope_comparison.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="A new snapshot directory or one to resume.")
    parser.add_argument("output", type=Path)
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--offline", action="store_true", help="Use complete snapshots only, without requests.")
    args = parser.parse_args()
    if not args.offline:
        capture_pair(args.directory, args.workers)
    report = compare_scopes(args.directory, args.output)
    for scope in SCOPES:
        counts = report["scopes"][scope]
        print(scope, "roster", report[scope], "ever eligible", counts["ever_eligible"],
              "eligible at cutoff", counts["latest"].get("eligible", 0))
    print(args.output / "scope_comparison.json")


if __name__ == "__main__":
    main()
