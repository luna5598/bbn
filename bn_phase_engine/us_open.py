"""US stock perpetual opening range. Inputs are closed minutes since 09:30 ET."""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import median
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
MINUTE = 60_000
ORIGINAL = tuple(s+"USDT" for s in (
    "AAPL AMD AMZN AVGO BABA COIN CRCL GOOGL HOOD INTC META MSFT MSTR MU "
    "NVDA PLTR QCOM SNDK TSLA TSM").split())
CHIPS = frozenset(s+"USDT" for s in "AMD AVGO INTC MU NVDA QCOM TSM".split())
# The focus study kept the old seven-stock peer calculation unchanged.
# Only new semiconductors use the full fifteen-stock group for grading.
FOCUS = {
    "AI算力": tuple(s+"USDT" for s in "CRWV NBIS IREN APLD".split()),
    "光通信": tuple(s+"USDT" for s in "LITE COHR AAOI CIEN".split()),
    "半导体": tuple(s+"USDT" for s in "MRVL ARM CBRS ALAB CRDO TXN STM SKHY".split()),
}
ADDED = {s: sector for sector, symbols in FOCUS.items() for s in symbols}
STOCKS = (*ORIGINAL, *ADDED)
BENCH = "QQQUSDT"
# Keep all original requests, including the benchmark, ahead of the expansion.
UNIVERSE = (*ORIGINAL, BENCH, *ADDED)

# https://www.nyse.com/trade/hours-calendars — early closes have normal opens.
CLOSED = {
    2026: "0101 0119 0216 0403 0525 0619 0703 0907 1126 1225",
    2027: "0101 0118 0215 0326 0531 0618 0705 0906 1125 1224",
    2028: "0117 0221 0414 0529 0619 0704 0904 1123 1225",
}


def session(day: date):
    if day.year not in CLOSED:
        raise ValueError(f"NYSE calendar unavailable for {day.year}")
    return day.weekday() < 5 and day.strftime("%m%d") not in CLOSED[day.year].split()


def opening(day):
    return int(datetime.combine(day, time(9, 30), NY).timestamp()) * 1000


def history_days(day):
    days = []
    while len(days) < 10:
        day -= timedelta(days=1)
        if session(day):
            days.append(day)
    return days


@dataclass(frozen=True)
class Bar:
    op: float
    high: float
    low: float
    close: float
    quote: float
    trades: int
    buy: float

    @property
    def delta(self):
        return 2*self.buy - self.quote


def change(rows, t):
    if rows and len(rows) >= t and rows[0].trades and rows[t-1].trades:
        return 100*(rows[t-1].close/rows[0].op-1)
    return None


def focus_peer(symbol, panel, listed, minute, side):
    sector = ADDED[symbol]
    group = set(FOCUS[sector])
    if sector == "半导体":
        group.update(CHIPS)
    # Failed requests still count in the denominator. Exclude the signal itself.
    peers = group.intersection(listed) - {symbol}
    values = [v for s in peers if (v := change(panel.get(s), minute)) is not None]
    if len(values) < 2 or 2*len(values) < len(peers):
        return None
    return side*median(values)


def opening_break(symbol, panel, minute):
    """Screen closed bars before requesting a missing ten-day baseline."""
    bars = panel.get(symbol)
    if symbol not in STOCKS or not 6 <= minute <= 16:
        return None, "范围外"
    if not bars or len(bars) != minute or not bars[0].trades:
        return None, "缺开盘成交或分钟线"
    active = [i for i in range(5) if bars[i].trades]
    high = max(bars[i].high for i in active)
    low = min(bars[i].low for i in active)
    # Always reconstruct the FIRST break, even after a restart or failed filter.
    for j in range(5, min(15, minute)):
        if bars[j].trades and not low <= bars[j].close <= high:
            break
    else:
        return None, "未突破"
    t = j+1
    if minute > t+1:
        return None, "首破已过期"
    recent = bars[t-5:t]
    if not all(b.trades for b in recent) or sum(b.quote for b in recent) < 50_000:
        return None, "近五分钟成交不足"
    return (t, high, low, active, recent), None


def evaluate(symbol, panel, history, minute, *, listed=UNIVERSE, min_rvol=2.0):
    """Return only a confirmation due now. History is 10 cumulative quote curves."""
    candidate, reason = opening_break(symbol, panel, minute)
    if candidate is None:
        return None, reason
    t, high, low, active, recent = candidate
    bars = panel[symbol]
    j = t-1
    if len(history) != 10 or any(len(row) < t for row in history):
        return None, "缺十日基线"
    base = median(row[j] for row in history)
    if base <= 0:
        return None, "基线为零"
    rvol = sum(b.quote for b in bars[:t])/base
    if rvol < min_rvol:
        return None, "量比不足"

    side = 1 if bars[j].close > high else -1
    # R and P are fixed at the original break, including for delayed alerts.
    qqq = change(panel.get(BENCH), t)
    if qqq is None:
        return None, "缺 QQQ 成交"
    relative = side*(change(bars, t)-qqq)
    peer = None
    if symbol in CHIPS:
        peers = [change(panel.get(s), t) for s in CHIPS-{symbol}]
        if None in peers:
            return None, "缺芯片同行成交"
        peer = side*median(peers)
    elif symbol in ADDED:
        if relative < 1:
            return None, "新增合约相对强度不足"
        peer = focus_peer(symbol, panel, listed, t, side)
    score = int(relative >= 1) + int(peer is not None and peer > 0)
    if not score:
        return None, "强度和共振均未通过"

    if side > 0:
        edge = high
        anchor = max(i for i in active if bars[i].high == high)
        line = min(b.low for b in recent)*.999
    else:
        edge = low
        anchor = max(i for i in active if bars[i].low == low)
        line = max(b.high for b in recent)*1.001
    total = side*sum(b.delta for b in bars[:t])
    since = side*sum(b.delta for b in bars[anchor+1:t])
    wait = total <= 0 or since <= 0
    if wait:
        if minute == t:
            return None, "等待下一分钟"
        b = bars[t]
        adverse = b.low if side > 0 else b.high
        if (not b.trades or side*(adverse-line) <= 0 or side*(b.close-edge) <= 0
                or side*b.delta <= 0):
            return None, "补确认失败"
    elif minute != t:
        return None, "首破已过期"
    return dict(symbol=symbol, grade="S" if score == 2 else "A", side=side,
                minute=t, wait=wait, close=bars[-1].close, edge=edge, line=line,
                rvol=rvol, relative=relative, peer=peer, total=total, since=since,
                delta=side*bars[-1].delta), "已确认"
