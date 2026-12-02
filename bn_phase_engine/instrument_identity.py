"""Dated, evidence-backed quarantines for known archive ticker collisions.

These are exclusions, not a complete historical instrument master. A listing
notice does not establish every actual trading or supersession boundary.
"""
from datetime import datetime,timezone
from instrument_boundaries import NOTICES

REVISION="archive_identity_and_notice_boundaries_v2"
COLLISIONS={
    "ACNUSDT":{"alpha_name":"AITECH Cloud Network","archive_underlying":"Accenture plc",
        "notice_date":"2026-09-29","source":"https://www.binance.com/en/support/announcement/detail/0c6ea14ba89b451db6ec9ec364045d22"},
    "KOUSDT":{"alpha_name":"Kyuzo's Friends","archive_underlying":"The Coca-Cola Company",
        "notice_date":"2026-08-06","source":"https://www.binance.com/en/support/announcement/detail/307687ad279e42e6909ee1be8c472b50"},
    "BOTUSDT":{"alpha_name":"HyperBot","archive_underlying":"RoboStrategy, Inc.",
        "notice_date":"2026-07-09","source":"https://www.binance.com/en-IN/support/announcement/detail/84ad610bdd284699bc451b7baaa0ff7d"},
}
PAIR_CONFLICTS={
    ("ALPHA_282","GUSDT"):{"alpha_name":"GIANTS","futures_name":"Gravity",
        "source":"https://www.binance.com/en/support/announcement/detail/44bfa36ce0014714bbe2ee096d94d982"},
    ("ALPHA_1130","AIUSDT"):{"alpha_name":"Artificial Inu","futures_name":"Sleepless AI",
        "source":"https://www.binance.com/en/support/announcement/detail/4667a7247a3e4e899bd11a7b10fae837"},
    ("ALPHA_1134","MEMEUSDT"):{"alpha_name":"A Meme Coin","futures_name":"Memecoin / Memeland",
        "source":"https://www.binance.com/en/support/announcement/detail/90ccca2c5d6946ef9439dae41a517578"},
}


def alpha_pair_conflict(alpha_id,symbol):
    return PAIR_CONFLICTS.get((alpha_id,symbol))


def next_boundary(symbol,timestamp):
    future=[n for n in NOTICES if n["symbol"]==symbol and n["settlement_ts"]>timestamp]
    return min(future,key=lambda n:n["settlement_ts"]) if future else None


def historical_identity(symbol,timestamp):
    evidence=COLLISIONS.get(symbol)
    if evidence is not None:
        boundary=int(datetime.fromisoformat(evidence["notice_date"]).replace(tzinfo=timezone.utc).timestamp()*1000)
        return {"allowed":False,"status":"known_tradfi_ticker_collision" if timestamp>=boundary
                else "unreviewed_incarnation_of_conflicting_ticker",**evidence}
    past=[n for n in NOTICES if n["symbol"]==symbol and timestamp>=n["new_position_stop_ts"]]
    if past:
        return {"allowed":False,"status":"announced_stop_relisting_unverified",
                "notice":min(past,key=lambda n:n["new_position_stop_ts"])}
    return {"allowed":True,"status":"name_join_not_historical_identity_proof",
            "next_announced_boundary":next_boundary(symbol,timestamp)}
