"""Alpha membership joined to USDT coin perpetuals; no spot-listing flag gate.

Current membership is a snapshot, not a survivorship-free historical universe.
Ambiguous tickers are excluded and reported rather than silently guessed.
"""
from __future__ import annotations

import hashlib
import json
import time
import urllib.request
from instrument_identity import alpha_pair_conflict

ALPHA_URL = "https://www.binance.com/bapi/defi/v1/public/wallet-direct/buw/wallet/cex/alpha/all/token/list"
REVISION = "alpha_perps_identity_v2"
# Exact Alpha IDs prevent confusing similarly named assets. Official contract
# announcements are retained alongside aliases so each exception is reviewable.
ALIASES = {
    "ALPHA_557": ("SPORTFUN", "https://www.binance.com/en/support/announcement/detail/31ec31401a8f43ae821f80351fa94857"),
    "ALPHA_23": ("1000000BOB", "https://www.binance.com/en/support/announcement/detail/9d12cbfb72bb46e6835313471b6b3c85"),
    "ALPHA_149": ("1000000MOG", "https://www.binance.com/en/support/announcement/detail/209355888f0042f788899dd1a04a0052"),
    "ALPHA_49": ("1000WHY", "https://www.binance.com/en/support/announcement/detail/3dd2c1e3f5f040ac9f7a94c6597ef842"),
}
TOKEN_FIELDS = ("alphaId", "tokenId", "symbol", "name", "chainId", "contractAddress",
                "cexCoinName", "listingTime", "offline", "fullyDelisted")


def parse_tokens(payload):
    if isinstance(payload, dict):
        if payload.get("code") != "000000" or payload.get("success") is not True:
            raise ValueError("Alpha token-list response is unsuccessful")
        payload = payload.get("data")
    if not isinstance(payload, list) or not payload:
        raise ValueError("Alpha token-list is empty or malformed; refusing all-market fallback")
    if any(not isinstance(t, dict) or not t.get("alphaId") or not t.get("symbol")
           or not t.get("chainId") or not t.get("contractAddress") for t in payload):
        raise ValueError("Alpha token identity is incomplete")
    return [{k: t.get(k) for k in TOKEN_FIELDS} for t in payload]


def fetch_tokens(opener=None, timeout=20):
    request = urllib.request.Request(ALPHA_URL, headers={"User-Agent": "bn-phase-engine/1.0"})
    with (opener.open(request, timeout=timeout) if opener else
          urllib.request.urlopen(request, timeout=timeout)) as response:
        return parse_tokens(json.loads(response.read().decode("utf-8")))


def token_base(token):
    if token["alphaId"] in ALIASES:
        return ALIASES[token["alphaId"]][0], "documented_alias"
    cex = (token.get("cexCoinName") or "").strip()
    return (cex or token["symbol"]).upper(), "cex_name" if cex else "unique_symbol"


def membership(tokens, as_of_ts=None):
    """Keep Alpha-offline/graduated tokens; listingCex does not mean futures.

    Timestamp filtering uses the current API's listingTime and cannot restore
    historical removals. A missing timestamp is excluded, never backdated.
    """
    tokens = parse_tokens(tokens)
    groups, excluded = {}, []
    for token in tokens:
        try:
            listed = int(token.get("listingTime") or 0)
        except (ValueError, TypeError, OverflowError):
            listed = 0
        if listed <= 0 or (as_of_ts is not None and listed > as_of_ts):
            excluded.append({"alpha_id": token["alphaId"], "reason": "unknown_or_future_listing"})
            continue
        base, method = token_base(token)
        conflict=alpha_pair_conflict(token["alphaId"],base+"USDT")
        if conflict:
            excluded.append({"alpha_id":token["alphaId"],"base":base,
                             "reason":"known_different_futures_underlying",**conflict})
            continue
        groups.setdefault(base, []).append({**token, "match_method": method})
    unique = {}
    for base, candidates in groups.items():
        explicit = [t for t in candidates if (t.get("cexCoinName") or "").strip().upper() == base]
        if explicit and len(explicit) < len(candidates):
            excluded.append({"base": base, "alpha_ids": sorted(
                {t["alphaId"] for t in candidates if t not in explicit}),
                "reason": "shadowed_by_explicit_cex_mapping"})
            candidates = explicit
        if len({t["alphaId"] for t in candidates}) > 1:
            excluded.append({"base": base, "alpha_ids": sorted({t["alphaId"] for t in candidates}),
                             "reason": "ambiguous_ticker"})
        else:
            unique[base] = candidates
    return unique, excluded


def eligible_coin_perps(exchange_info, as_of_ts=None):
    return [s for s in exchange_info.get("symbols", [])
            if s.get("status") == "TRADING" and s.get("contractType") == "PERPETUAL"
            and s.get("quoteAsset") == "USDT" and s.get("underlyingType") == "COIN"
            and (as_of_ts is None or int(s.get("onboardDate") or 0) <= as_of_ts)]


def resolve(tokens, exchange_info, as_of_ts=None):
    groups, excluded = membership(tokens, as_of_ts)
    matches = {}
    for spec in eligible_coin_perps(exchange_info, as_of_ts):
        candidates = groups.get(str(spec.get("baseAsset") or "").upper())
        if candidates:
            matches[spec["symbol"]] = {"tokens": candidates, "perp_onboard_ts": spec.get("onboardDate")}
    canonical = json.dumps(tokens, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    meta = {"revision": REVISION, "source": ALPHA_URL, "resolved_ts": int(time.time()*1000),
            "as_of_ts": as_of_ts, "token_count": len(tokens),
            "membership_sha256": hashlib.sha256(canonical).hexdigest(),
            "matched_perps": len(matches), "excluded": excluded,
            "matches": matches, "historical_membership_complete": False}
    return matches, meta
