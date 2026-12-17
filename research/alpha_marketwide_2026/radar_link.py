"""Read-only context for confirmed paper alerts. No ranking or execution decisions."""
import gzip
import json
from math import isfinite
import zlib

from first_move import FIVE, MINUTE, Q

SCOPES = {"online": ("alpha-marketwide", "Alpha"), "crypto": ("crypto-marketwide", "全市场")}


def snapshot(source, grid, five, order):
    """Freeze the impulse and the traded path ending at confirmation, before the fill."""
    period = source.get("impulse_period")
    if period not in ("15m", "1h"):
        return None
    start, end = order["signal_ts"], order["decision_ts"]
    close, ratio = source.get("close"), source.get("volume_ratio_"+period)
    if not all(isinstance(n, (float, int)) and isfinite(n) and n > 0 for n in (close, ratio)):
        return None
    if any(t not in grid for t in range(start, end, MINUTE)):
        return None
    path = [grid[t] for t in range(start, end, MINUTE) if grid[t][7] > 0]
    if not path or source.get("side") not in ("多", "空"):
        return None
    # Compare equal five-minute windows even when the original impulse was hourly.
    prior = five.get(start-FIVE)
    buy = prior[10]/prior[7] if prior and prior[7] > 0 else None
    side = source["side"]
    extreme = max(b[2] for b in path) if side == "多" else min(b[3] for b in path)
    return dict(signal_ts=start, decision_ts=end, period=period, side=side,
                elapsed_min=(order["entry_ts"]-start)//MINUTE,
                relation="same" if side == order["side"] else "opposite",
                level=source["level"], close=close, volume_ratio=ratio,
                extreme=extreme, extreme_pct=100*(extreme/close-1),
                buy_at_signal=buy, buy_at_decision=order["context"]["buy"])


def describe(radar, opened, stamp):
    up = radar["side"] == "多"
    impulse, boundary, extreme, flow = (("上破", "前高", "最高", "买入") if up else
                                        ("下破", "前低", "最低", "卖出"))
    level = radar["level"]
    if opened == level:
        position = f"首价回到{boundary}"
    elif up:
        position = "首价仍高于前高" if opened > level else "首价已跌回前高下方"
    else:
        position = "首价仍低于前低" if opened < level else "首价已收复前低"
    lines = [f"{stamp(radar['signal_ts'])} 北京时间 · {radar['period']} 放量{impulse}"
             f" · 成交额 {radar['volume_ratio']:.2f} 倍",
             f"确认前{extreme}价较异动收盘 {radar['extreme_pct']:+.2f}%"
             f" · {position}（{level:.9g}）",
             f"异动至首价 {radar['elapsed_min']} 分钟"]
    before, after = radar["buy_at_signal"], radar["buy_at_decision"]
    if before is not None and after is not None:
        if not up:
            before, after = 1-before, 1-after
        lines[-1] += f" · 主动{flow}占比（各5分钟）{before:.1%} → {after:.1%}"
    return "\n".join(lines)


def read_json(stream, limit):
    raw = stream.read(limit+1)
    if len(raw) > limit:
        raise ValueError("Oversized marketwide output")
    return json.loads(raw)


def read_scan(folder, scope, ts):
    """Read only the finalized scan at ts. Each replay also contains older alerts."""
    try:
        with (folder/"summary.json").open("rb") as stream:
            summary = read_json(stream, 512*1024)
        if (summary["universe_scope"] != scope or summary["closed_scan_ms"] != ts
                or summary["excluded_series"] or not isinstance(summary["server_ms"], int)
                or summary["server_ms"] < ts):
            return "invalid"
        with gzip.open(folder/"replay.json.gz", "rb") as stream:
            replay = read_json(stream, 8*1024*1024)
        alerts = (("多", replay["rules"]["baseline"]["alerts"]), ("空", replay["short_breakdown_alerts"]))
        keys = {(r["symbol"], side, r["impulse_period"]) for side, rows in alerts
                for r in rows if r["signal_ts"] == ts}
        return summary["server_ms"], keys
    except FileNotFoundError:
        return "missing"
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, RecursionError):
        return "invalid"


def link_alerts(items, root):
    """Attach exact matches once, after trading decisions and before saving the outbox."""
    cache = {}
    for item in items:
        radar = item.get("radar")
        if not radar or "scans" in radar:
            continue
        ts = radar["signal_ts"]
        scans = radar["scans"] = {}
        matched = []
        for scope, (folder, label) in SCOPES.items():
            if ts % (2*Q) != Q:
                scans[scope] = "off_cycle"
                continue
            if (scope, ts) not in cache:
                cache[scope, ts] = read_scan(root/folder/str(ts), scope, ts)
            scan = cache[scope, ts]
            if isinstance(scan, str):
                scans[scope] = scan
            elif scan[0] > radar["observed_ts"]:
                scans[scope] = "later"
            elif (item["symbol"], radar["side"], radar["period"]) in scan[1]:
                scans[scope] = "matched"
                matched.append(label)
            else:
                scans[scope] = "no_match"
        if matched:
            relation = "同向" if radar["relation"] == "same" else "反向"
            item["text"] += f"\n主扫描也记录了该异动（{'、'.join(matched)}）· 本次信号与异动{relation}"
