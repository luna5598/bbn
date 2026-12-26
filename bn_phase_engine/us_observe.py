"""Read-only US open experiment. Keep all changes to entry eligibility here."""
from statistics import median

from .us_open import STOCKS, change

# Frozen US164 research membership, intersected with live trading equities.
GROUPS = {
    'AI算力': 'CRWV NBIS IREN APLD',
    '光通信': 'LITE COHR AAOI CIEN',
    '半导体': 'NVDA AMD AVGO INTC QCOM MU TSM MRVL ARM CBRS ALAB CRDO TXN STM SKHY',
    '半导体设备与材料': 'AMAT ASML LRCX KLAC TER AXTI',
    '服务器与网络': 'SMCI HPE DELL CSCO ANET FLEX PENG VRT GLW NOK',
    '存储': 'SNDK WDC',
    '大型科技与AI平台': 'AMZN META GOOGL MSFT AAPL ORCL IBM ANT',
    '算力与矿业转型': 'HUT MARA AGPU SHAZ',
    '航空航天与国防': 'RKLB SPCX ASTS ONDS RDW',
    '量子计算': 'QNTX IONQ',
    '软件与网络安全': 'PLTR NOW CRM CRWD ADBE ZM SNOW PANW NET DDOG TEAM MDB ZS GTLB PATH ACN AKAM SNPS FTNT BSP',
    '数字资产相关': 'MSTR CRCL COIN BMNR BOT BNC FWDI CYPH SECZ USDEX',
    '金融与支付': 'HOOD PAYP JPM V BRKB BX SOFI PYPL GS BAC IBKR NU FRHC',
    '汽车与交通': 'TSLA UBER RIVN CVNA NIO',
    '电商与消费': 'KO BABA DIS HD WMT COST EBAY WEN SHOP PDD HIMS NKE MCD MELI',
    '文娱与社交': 'NFLX DKNG GME SONY TTWO APP RDDT DJT GPRO AMC RUM RBLX',
    '医药与健康': 'LLY NVO MRNA TEM MRK UNH VKTX MDT ABBV AMGN PFE JNJ TWST',
    '能源与工业': 'USAR FLNC BE CAT GEV VST OKLO XOM CRML MP CEG EQT SMR OXY CCJ ETN',
    '其他科技': 'BBX',
}
SECTOR = {s+"USDT": sector for sector, group in GROUPS.items() for s in group.split()}
MARKET = tuple(SECTOR)


def activity(panel, histories, t):
    """Only use volume through the FIRST break, even for delayed confirmations."""
    ratios = {}
    for s, history in histories.items():
        rows = panel.get(s, ())
        if len(rows) < t or len(history) != 10 or any(len(v) < t for v in history):
            continue
        baseline = median(v[t-1] for v in history)
        if baseline > 0:
            ratios[s] = sum(b.quote for b in rows[:t])/baseline
    return ratios


def classify(alert, panel, ratios, listed):
    """Score an already confirmed candidate. Missing market data never implies quiet."""
    symbol, t, side = alert["symbol"], alert["minute"], alert["side"]
    if symbol not in STOCKS or symbol not in ratios:
        return None
    others = [value for s, value in ratios.items() if s != symbol]
    if not others:
        return None
    market = median(others)
    if market <= 0:
        return None
    sector = SECTOR[symbol]
    peers = [s for s in listed if s != symbol and SECTOR.get(s) == sector]
    moves = [side*v for s in peers if (v := change(panel.get(s), t)) is not None]
    peer = median(moves) if moves else None
    breadth = sum(v > 0 for v in moves)/len(moves) if moves else None
    strong = (len(moves) >= 2 and 2*len(moves) >= len(peers)
              and peer >= .5 and breadth >= 2/3)
    rows = panel[symbol][:t+int(alert["wait"])]
    flow = [side*b.delta for b in rows[-3:]]
    persistent = flow[-1] > 0 and sum(flow) > 0 and sum(v > 0 for v in flow) >= 2
    bar = rows[-1]
    width = bar.high-bar.low
    position = (bar.close-bar.low if side > 0 else bar.high-bar.close)/width if width else 0
    rv = alert["rvol"]
    factors = dict(relative=alert["relative"] >= 1, sector=strong,
                   volume=rv >= 1.5*market, flow=persistent, close=position >= .75)
    score = sum(factors.values())
    low_floor = min(2., max(.5, .8*market))
    score_floor = min(2., max(.5, 1.5*market))
    extra = alert["grade"] == "S" and rv < 2
    low = extra and market < .8 and rv >= low_floor and strong and persistent
    shadow = extra and rv >= score_floor and score >= 4
    return dict(alert, market=market, sample=len(others), sector=sector,
                sector_move=peer, breadth=breadth, peers=len(moves), listed_peers=len(peers),
                score=score, factors=factors, low_floor=low_floor, score_floor=score_floor,
                formal=rv >= 2, low=low, shadow=shadow)


def first_move(alert, bars, margin):
    """15 closed minutes starting at the next open. Independent of protective stops."""
    k = alert["minute"] + int(alert["wait"])
    if len(bars) < k+15:
        return None
    side = alert["side"]
    entry = bars[k].op
    if not bars[k].trades or side*(entry-alert["line"]) <= 0:
        return {"result": "不可入场"}
    result = "未到"
    best = worst = 0.
    for bar in bars[k:k+15]:
        if not bar.trades:
            continue
        op, high, low = [round((p/entry-1)*side*5*margin, 8)
                         for p in (bar.op, bar.high, bar.low)]
        best, worst = max(best, high, low), min(worst, high, low)
        if result == "未到":
            if op >= 25 or (best >= 25 and worst > -25):
                result = "先盈"
            elif op <= -25 or (worst <= -25 and best < 25):
                result = "先亏"
            elif best >= 25 and worst <= -25:
                result = "同分钟不明"
    return dict(result=result, entry=entry, best=best, worst=worst)
