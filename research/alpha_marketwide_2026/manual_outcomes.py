"""Independent, long-only reference paths for manual alerts. No paper orders."""
from statistics import mean

from first_move import HOLD, MINUTE
from paper_feed import DATA_ERRORS, bounded_call
from risk_guide import RiskGuide


def measure(sample, bars):
    """Two independent paths per setup. Mark excursions even after a simulated exit."""
    g = RiskGuide(**sample["settings"])
    opened = bars[0][1]
    if opened <= 0 or bars[0][7] <= 0 or opened != sample.get("opened", opened):
        raise ValueError("Missing or revised reference open")

    def pnl(price):
        return round(g.margin_u*g.leverage*(price/opened-1), 9)

    stop, race, best, worst, last = -g.risk_u, "neither", 0., 0., 0.
    result = dict(opened=opened)
    for i, bar in enumerate(bars):
        if bar[0] != sample["at"]+(i+1)*MINUTE:
            raise ValueError("Non-contiguous reference path")
        if bar[7] <= 0:
            continue
        high, low, last = map(pnl, bar[2:5])
        if i < 15:
            best, worst = max(best, high), min(worst, low)
            up, down = high >= g.breakeven_u, low <= -g.breakeven_u
            if race == "neither" and (up or down):
                # The first trade precedes both intraminute extremes, even on a gap.
                op = pnl(bar[1])
                if op >= g.breakeven_u or not down:
                    race = "up"
                elif op <= -g.breakeven_u or not up:
                    race = "down"
                else:
                    race = "both"
            result.update(mfe15_u=best, mae15_u=worst, pnl15_u=last, race=race)
        if "manual_u" in result:
            continue
        if low <= stop:
            result.update(manual_u=min(stop, pnl(bar[1])), held=i+1)
        elif last >= g.lock_trigger_u:
            stop = g.lock_u
        elif last >= g.breakeven_u:
            stop = max(stop, 0.)
    if len(bars)*MINUTE == HOLD and "manual_u" not in result:
        result.update(manual_u=last, held=len(bars))
    return result


def settle(info, stages, feed, now):
    """At most one historical request on an already scheduled, quiet tick."""
    for row in info["rows"].values():
        for stage in stages:
            sample = row.get(stage)
            if not sample or "manual_u" in sample or sample.get("unresolved"):
                continue
            start = sample["at"]+MINUTE
            count = HOLD//MINUTE if now >= start+HOLD else 15
            if now < start+count*MINUTE or (count == 15 and "race" in sample):
                continue
            try:
                bars = bounded_call(2, feed.bars, row["symbol"], MINUTE, start+count*MINUTE, count)
                if len(bars) != count:
                    raise ValueError("Incomplete reference path")
                sample.update(measure(sample, bars))
                sample.pop("failures", None)
            except DATA_ERRORS as exc:
                sample["failures"] = sample.get("failures", 0)+1
                if sample["failures"] >= 3:
                    sample["unresolved"] = True
                info["last_error"] = dict(at=now, symbol=row["symbol"], message=str(exc))
            return True
    return False


def settle_one(state, feed, now, clock):
    """Share one historical request across both experiments, after live work."""
    if state["outbox"] or state["pending"] or feed.retry_after or clock() >= now+15000:
        return
    for key, stages in (("extended_retest", ("touch", "confirm")), ("continuation", ("early", "confirm"))):
        info = state.get(key)
        if info and info["mode"] != "off" and settle(info, stages, feed, now):
            return


def stats(samples):
    paths = [s for s in samples if "race" in s]
    returns = [s["manual_u"] for s in samples if "manual_u" in s]
    return dict(n=len(samples), measured_15m=len(paths),
                race={r: sum(s["race"] == r for s in paths) for r in ("up", "down", "both", "neither")},
                **{"mean_"+k: mean(s[k] for s in paths) if paths else None
                   for k in ("mfe15_u", "mae15_u", "pnl15_u")},
                completed=len(returns), unresolved=sum(bool(s.get("unresolved")) for s in samples),
                mean_manual_u=mean(returns) if returns else None, total_manual_u=sum(returns))
