"""Save point-in-time online Alpha perpetual membership without downloading bars."""
import argparse
from bisect import bisect_right
import hashlib
import json
from pathlib import Path

from fetch_market import API, ALPHA_URL, H, alpha_online, parse_tokens, request, resolve, store, unpack


def record(folder):
    exchange = json.loads(request(API + "exchangeInfo"))
    tokens = parse_tokens(json.loads(request(ALPHA_URL)))
    # Timestamp after both responses. Never backfill from a later listing snapshot.
    available = int(json.loads(request(API + "time"))["serverTime"])
    matches, _ = resolve(tokens, exchange, available, reviewed_pairs=True)
    online = {s: inst for s, inst in matches.items() if alpha_online(inst)}
    if not online:
        raise ValueError("Empty online Alpha perpetual roster")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"alpha-{available}.json.gz"
    if path.exists():
        raise FileExistsError(path)
    store(path, json.dumps(dict(available_ms=available, scope="online", matches=online),
                           sort_keys=True, allow_nan=False).encode())
    return path


class AlphaHistory:
    """Use the last observed Alpha ID and listing incarnation for up to one hour."""

    def __init__(self, folder):
        self.times = []
        self.rosters = []
        digest = hashlib.sha256()
        for path in sorted(folder.glob("alpha-*.json.gz")):
            raw = unpack(path)
            at = raw["available_ms"]
            if raw["scope"] != "online" or (self.times and at <= self.times[-1]):
                raise ValueError("Expected strictly ordered online Alpha snapshots")
            members = {}
            for symbol, inst in raw["matches"].items():
                onboard = int(inst["perp_onboard_ts"])
                ids = {t["alphaId"] for t in inst["tokens"]
                       if t["offline"] is False and t["fullyDelisted"] is False
                       and 0 < int(t["listingTime"]) <= at}
                if len(ids) == 1 and 0 < onboard <= at:
                    members[symbol] = (ids.pop(), onboard)
            self.times.append(at)
            self.rosters.append(members)
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        if not self.times:
            raise ValueError("No Alpha snapshots. Run alpha_roster.py before the evaluation period.")
        self.sha256 = digest.hexdigest()

    def at(self, ts):
        index = bisect_right(self.times, ts) - 1
        if index < 0 or ts - self.times[index] > H:
            return {}
        return self.rosters[index]

    def unchanged(self, symbol, start, end):
        identity = self.at(start).get(symbol)
        if not identity or self.at(end).get(symbol) != identity:
            return False
        left = bisect_right(self.times, start)
        right = bisect_right(self.times, end)
        return all(self.rosters[i].get(symbol) == identity and self.times[i] - self.times[i-1] <= H
                   for i in range(left, right))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(record(parser.parse_args().directory))
