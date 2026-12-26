# BBN

币安 Alpha USDT 永续合约信号扫描。输出向上放量突破、向下放量破位观察、缠论提醒和历史回放。使用公开行情，Python 3.10+。

```bash
mkdir -p runs
run=$(mktemp -d runs/scan.XXXXXX)
python3 research/alpha_marketwide_2026/fetch_market.py "$run/input" --scope online
python3 research/alpha_marketwide_2026/analyze_market.py "$run/input" "$run/output" --scope online
```

扫描全部在交易的 USDT 加密资产永续时，两条命令都改用 `--scope crypto`。名单按币安合约信息动态生成。

扫描结果见 `summary.json` 和 `market.csv`。每轮使用独立目录。VPS 定时执行可设在每小时 :16、:46。

### Hermes → Telegram

已有 Hermes 任务可将脚本里的执行命令改为 `python3 /你的仓库路径/hermes_bn_marketwide.py`。克隆到 `~/bbn` 时，新任务可用：

```bash
mkdir -p ~/.hermes/scripts
printf '%s\n' '#!/bin/sh' 'exec python3 "$HOME/bbn/hermes_bn_marketwide.py"' > ~/.hermes/scripts/bbn-alpha.sh
hermes cron create '16,46 * * * *' --name bbn-alpha --script bbn-alpha.sh --no-agent --deliver telegram
```

全市场提醒使用 `python3 ~/bbn/hermes_bn_marketwide.py --scope crypto`，结果按扫描范围分目录保存。

### 美股开盘 S / A 提醒

独立入口 `hermes_bn_us_open.py` 默认只输出美股开盘第一波的 S、A 级多空信号，由 Hermes 转发。
可选跟踪风险参考线，不接交易账户或下单，不修改 Alpha、全市场或原有定时器。仅更新代码不会启用该任务。

**范围**　固定跟踪 36 只美股个股 USDT 永续。原 20 只保持原有分级，其中芯片组为 AMD、AVGO、INTC、MU、NVDA、QCOM、TSM，
其余为 AAPL、AMZN、BABA、COIN、CRCL、GOOGL、HOOD、META、MSFT、MSTR、PLTR、SNDK、TSLA。

新增 16 只按扩池回测的 `focus` 方案分组，同一任务内扫描、分级和跟踪。新增标的在消息中显示所属板块。

| 板块 | 新增合约（省略 USDT） | 新标的评级所用同行 |
| --- | --- | --- |
| AI 算力 | CRWV、NBIS、IREN、APLD | 本组其他 3 只 |
| 光通信 | LITE、COHR、AAOI、CIEN | 本组其他 3 只 |
| 半导体 | MRVL、ARM、CBRS、ALAB、CRDO、TXN、STM、SKHY | 本组其他 7 只和原芯片组 7 只 |

QQQUSDT 仅作基准，不计入 36 只。每轮入场扫描用 `exchangeInfo` 核对 TRADING、USDT、TRADIFI_PERPETUAL、EQUITY。
不纳入港股、新上市的其他股票或加密合约。原 `--scope crypto` 筛选 COIN 类加密永续，其中仅部分属于在线 Alpha。

**部署**　以下示例使用风险跟踪分支 `feature/us-open-risk`，目录为 `~/bbn-paper`，与原部署共用 Linux、Python 3.10+、
系统时区数据和行情代理设置。按实际路径调整。先检查当前分支和同名任务，保留并行运行的 main 目录。

```bash
cd ~/bbn-paper
git branch --show-current
git fetch origin
git switch feature/us-open-risk
git pull --ff-only origin feature/us-open-risk
.venv/bin/python -m unittest tests.test_us_open tests.test_us_open_risk
.venv/bin/python hermes_bn_us_open.py --warmup
.venv/bin/python hermes_bn_us_open.py --status
hermes cron list
```

手动预热只准备本次或下次开盘的基线。完整时返回 `"ready": 36`、`"missing": []` 和 `"errors": {}`。
首次需拉取 360 段历史分钟线，同一天从完整 20 只缓存升级只需补 160 段。缓存后按交易日增量更新。若有超时可再运行一次，已完成的部分会保留。
仅在没有同名任务时执行一次下列命令，脚本不要加 `--status` 或 `--warmup`。

```bash
mkdir -p ~/.hermes/scripts
printf '%s\n' '#!/bin/sh' 'exec "$HOME/bbn-paper/.venv/bin/python" "$HOME/bbn-paper/hermes_bn_us_open.py"' > ~/.hermes/scripts/bbn-us-open.sh
chmod +x ~/.hermes/scripts/bbn-us-open.sh
hermes cron create '* * * * *' --name bbn-us-open --script bbn-us-open.sh --no-agent --deliver telegram
hermes cron list
```

**时间和分级**　按纽约 09:30 开盘，自动切换夏冬令时。使用 [NYSE 2026–2028 休市表](https://www.nyse.com/trade/hours-calendars)，
提前收市日仍扫描，临时休市需手动维护。超出日历范围停止扫描。开盘前 5 分钟开始自动预热，预热完毕后等到第 6 分钟。
北京时间夏令时 21:36–21:46、冬令时 22:36–22:46 每分钟检查，最后一分钟仅补确认。预热和入场窗口外，只有开启风险跟踪且存在待跟踪信号才请求行情。

1. 开盘首分钟须有成交。以头五分钟有成交的最高、最低价画区间。第 6–15 分钟第一次有成交的收盘越界定方向，
   首破筛选失败后不追第二次。最近五分钟每分钟都有成交且合计至少 5 万 USDT。开盘累计成交额至少为前十个交易日同期中位数的 2 倍。
2. 相对强度为个股与 QQQ 永续自开盘以来的涨跌幅之差，做多至少领先 1 个百分点，做空至少落后 1 个百分点。
   原芯片组仍要求其他六只都有数据，同期涨跌幅中位数顺向为共振。相对强度和共振都通过为 S，仅一项通过为 A。其余原池标的只能以相对强度进入 A。
   新增 16 只必须通过相对强度，另有同行共振时为 S，否则为 A。同行剔除自身，开盘首分钟和首破分钟均有成交才可用，至少 2 只可用且覆盖当时在交易的同行数的一半。缺行情的在交易同行仍计入分母。
3. 用[币安合约分钟线](https://github.com/binance/binance-public-data)的主动买入额 × 2 减总成交额估计净主动成交额。
   开盘以来及最后一次形成区间边界的分钟收盘后，两段累计值都同向则直接确认。否则只等下一分钟，
   要求当分钟净主动成交同向、收盘仍守住边界，且期间未触及结构参考线（首破时最近五分钟极值外 0.1%）。
   强度和共振固定在首破时。提醒中的相对强度和同行涨跌幅已经按方向调整，正数为有利，价格为确认收盘价。

**扫描耗时**　预热阶段用 8 个并发任务准备十日基线。入场阶段先检查服务器时间和合约列表，再用最多 20 个并发任务查询分钟线，优先查询 QQQ 和跟踪中的合约。预热完整时每轮通常请求 39 次（含 QQQ 和两个元数据请求，不含重试）。实时行情请求共用 8 秒等待预算，单次最多等待 2 秒，可重试一次。缺缓存时只给当分钟仍可能确认的标的补基线，补取时间包含在总预算内，最多 2 秒。超时可能导致漏报，缺必需数据时不会放宽过滤条件。

实时扫描遇到暂时性网络错误、服务端故障或 QQQ 行情采集失败时，预算允许则间隔 0.3 秒再试一次。复用当分钟已取到的行情，共用原截止时间。若首次预算耗尽，且未处理已有风险跟踪或提交输出，同一分钟再次调用仍可补试一次。每分钟最多两轮，限流、跨分钟或已提交的提醒不重放，无需新增定时任务。

用 `--status` 查看 `ticks` 中的 `attempts`、`previous_error` 和 `status`。状态包括 `ok`（成功无提醒）、`partial`（部分数据缺失）、`retryable`（本分钟还可重试）、`failed`（失败）及 `committed`（输出前已存入防重账本，不代表 Telegram 已送达）。

`--status` 中每轮的 `start_delay_ms` 为分钟收盘到任务启动的间隔，`scan_ms` 为任务内耗时（含等到收盘后 1.5 秒、取行情及判断），`delay_ms` 为收盘至扫描完毕的总延迟。均不含后续风险处理、落盘和 Telegram 投递。`live_ok` / `live_requested` 显示有效和计划查询的当日行情数，完整入场扫描为 37 / 37。`history_requested` 为本轮计划补取的历史段数，预热完整时为 0。

**排查**　`--status` 离线显示最近交易日，`ticks` 的数字键为相对开盘分钟，`results` 记录各合约判断，
`errors`、`error` 和 `missing` 记录异常。缺基线、QQQ 或原芯片组必需同行数据时跳过受影响的信号。新增标的同行不足时只允许评 A。仅使用已收盘的连续分钟线，
采集跨分钟时不补发过期信号。同一系统用户共用 `~/.hermes/state/bbn/us-open/` 的锁和记录，换日归档为日期 JSON。
同标的每日最多输出一次入场信号，同分钟合并且 S 在前。`alerts` 在写标准输出前落盘以防重复，无法证明 Telegram 已送达；
如中途退出或转发失败，需核对 Hermes 投递日志。手动运行无参数命令也会占用该分钟的提醒。

#### 美股风险跟踪（可选）

沿用已有 `bbn-us-open` 每分钟任务。开盘前修改 `~/.hermes/scripts/bbn-us-open.sh` 原有的执行行即可，
不要创建第二个任务。示例先保留 S/A 推送并在本地记录风险变化。

```sh
exec "$HOME/bbn-paper/.venv/bin/python" "$HOME/bbn-paper/hermes_bn_us_open.py" --risk log --margin 250
```

- `--risk off` 为默认。只发原有入场提醒。改为 `log` 会记录三组参考线，改为 `notify` 还会在入场消息附上初始线，并推送 ATR 线变动和结束提醒。只为启用后新确认的信号创建记录。每条记录沿用创建时的保证金和调整步长。
- 按确认收盘价、模拟保证金（正整数 U）和固定 5 倍计算。4 × 最近五根已收盘 1 分钟真实波幅的简单均值，除以确认价，距离限制在 2%–6%。真实波幅为最高价与前收的较大值减最低价与前收的较小值。每分钟重算，始终相对原确认价，只收紧。默认 250U 对应名义 1250U，初始参考亏损为 25–75U。可选 `--risk-step 5` 或 `10` 要求亏损侧累计改善达到相应 U 数才移动参考线，默认 0。该参数会改变模拟路径。
- 三组都按分钟检查。先检查是否触及上一条线，再根据本分钟有利极值达到 +25U、收盘达到 +25U、收盘达到 +100U，分别把保护提高到至少 +5、+10、+50U。若收盘时已经越过新线，记录结束。参考金额不代表实际成交盈亏。没有逐笔监控或回测中的 15 秒生效模拟。
- `notify` 在入场时标记近 10 分钟仍在 ATR 跟踪中的同板块同向信号，包含同分钟确认。半导体按全部 15 只合并提示，AI 算力、光通信各自分组。其余分组为 AAPL/AMZN/GOOGL/META/MSFT、COIN/CRCL/MSTR，其余各自独立。仅提示集中风险，不拦截信号、不自动调仓。
- `--status` 的 `risk` 中，`atr` 是滚动参考，`ladder` 是仅记录的分段对照（初始 6%，第 5、15 分钟收盘分别缩至 3%、2%）。各自记录 `stop`（U）、`events` 和结束分钟 `end`，分钟数从开盘起算。每组最多跟踪确认后 60 分钟，最晚北京时间夏令时 22:46、冬令时 23:46。入场窗口结束后仅查询仍有任一组未结束的合约。中断后在窗口内补算，只报最新变化，已结束的 ATR 跟踪只补记一次结束分钟。
- 新记录增加仅供对照的 `lock20`，沿用 ATR 规则，额外在分钟收盘浮盈达到 50U 时把保护提高到至少 20U，不改变 ATR 通知。旧记录无需迁移。结束时 `result_u` 记录模拟结果，跳空越过旧线按更差的开盘价，收盘越过新线或到期按收盘价，到期无成交记为空。

#### 美股低量共振观察（可选）

正式任务继续扫描 36 只股票并使用 2 倍量比。独立任务 `bbn-us-observe` 对同一批 36 只寻找观察机会，使用[固定的 164 只美股名单](bn_phase_engine/us_observe.py)度量市场活跃度。两者使用各自的进程、缓存和锁。仅更新代码不会启动观察任务。

在上面的 `feature/us-open-risk` 分支更新后检查环境。自动预热从开盘前 25 分钟开始，每轮最多补 120 段。首次最多需要 1640 段，此后按交易日增量更新。也可以提前运行 `.venv/bin/python hermes_bn_us_observe.py --warmup`，每次最多补 500 段，未全部就绪时退出码为 1，已完成部分会保留。交易日开盘前 7 分钟至开盘后第 16 分钟暂停手动预热。

```bash
cd ~/bbn-paper
.venv/bin/python -m unittest tests.test_us_open tests.test_us_open_risk tests.test_us_observe
.venv/bin/python hermes_bn_us_observe.py --status
hermes cron list
```

保留原有 `bbn-us-open` 任务。仅在没有 `bbn-us-observe` 时执行一次下列命令。只想采样时把 `--mode notify` 换成默认的 `--mode log`，不会推送。两种模式都不访问账户或下单。

```bash
mkdir -p ~/.hermes/scripts
printf '%s\n' '#!/bin/sh' 'exec "$HOME/bbn-paper/.venv/bin/python" "$HOME/bbn-paper/hermes_bn_us_observe.py" --mode notify --margin 250' > ~/.hermes/scripts/bbn-us-observe.sh
chmod +x ~/.hermes/scripts/bbn-us-observe.sh
hermes cron create '* * * * *' --name bbn-us-observe --script bbn-us-observe.sh --no-agent --deliver telegram
hermes cron list
```

- **正式任务优先**　两个任务须用同一系统用户、同一版本运行。开盘第 6–16 分钟，观察任务只读正式记录，确认当天同一分钟的扫描已落盘才采集，不占用正式任务锁。正式任务未启动时只等约 0.4 秒，已启动时最多等 10 秒。未等到、正式扫描失败、待重试或限流冷却时跳过本轮观察。正式任务无需等待观察任务。在串行调度环境下，若观察任务总是先启动，可能漏掉观察提醒，请检查任务顺序与并行配置。
- **时间与覆盖**　观察采集最早在整分后 10 秒开始，预算 25 秒，自动任务最迟按第 50 秒截止安排请求，给下一分钟留出余量。先取 QQQ 和主池，有符合初筛的候选才扩展至 164 只。十日基线及首破时有效量比样本均须至少 148 只（含自身），缺 QQQ、限流或跨分钟时跳过新增提醒。两任务仍会共享机器和出口 IP，注意检查延迟及限流。开盘第 16 分钟后只跟踪已有记录，最晚到第 76 分钟。
- **低量共振**　保留正式信号的首破、流动性、分级及订单流条件。M 为首破时剔除自身后的市场量比中位数，补确认不重算 M。仅在 M < 0.8、满足 S 级其他条件、量比 ≥ max(0.5, 0.8 × M) 且 < 2、板块强共振且主动成交持续时标记 `low`。只有此类新增观察可推送，每只每天最多一次。
- **五项评分**　相对 QQQ 顺向 ≥ 1 个百分点、板块强共振、量比 ≥ 1.5 × M、主动成交持续、确认收盘位于顺向端 25% 内，各 1 分。板块剔除自身后至少 2 只有效且覆盖在交易同行的一半，至少 2/3 同向且顺向中位涨跌幅 ≥ 0.5% 才算强共振。主动成交持续要求截至确认的近 3 分钟里至少 2 分钟、最后一分钟和合计净主动成交额均同向。
- **后台对照**　`formal` 表示观察任务复算达到原门槛，不能证明原任务已送达。量比不足 2 倍但满足 S 级其他条件、评分 ≥ 4 且量比 ≥ max(0.5, 1.5 × M) 的标记为 `shadow`，单凭此项不提醒。重叠时只存一条。评分不改变原评级。
- **核对记录**　`--status` 离线读取 `~/.hermes/state/bbn/us-observe/observe.json`，换日归档。看 `ticks` 的 primary_status（正式扫描状态）、primary_wait_ms（等待正式任务耗时）、start_delay_ms（整分到准备采集）、delay_ms（整分到完成）、ready、samples、errors、error 和 committed（输出前登记）。看 `records` 的 signal、first15 和 risk。first15 从确认后下一分钟开盘起模拟 5 倍，记录 15 分钟先触 ±25U 的方向，同分钟先后无法确定则单列。risk 按确认收盘价和默认调整步长 0 对照三组参考线。两项均不计手续费、资金费和滑点，未模拟通知延迟或人工成交。

### Alpha 分层模拟盘

独立入口 `python3 hermes_bn_paper.py --no-prealerts` 每次只执行一轮。每分钟调度时，正常每 15 分钟更新在线 Alpha 合约池，
每 5 分钟检查候选，仅对待确认信号、待入场和模拟持仓使用分钟行情。没有任务的分钟不访问交易所。
这个模式输出模拟开仓、调整止损、退出和到期数据异常。去掉 `--no-prealerts` 可额外接收提前预警。
希望多看一些已确认的信号时，给原任务加上 `--watch-b`，组合为 `--no-prealerts --watch-b`。
满足主动成交条件的 B 级信号只供人工观察，不占模拟仓位，不发送后续止损或退出提醒。

可选的[轻量异动雷达](research/alpha_marketwide_2026/LITE_RADAR.md)在两个完整扫描之间检查第 5 和第 10 分钟。
给原任务加 `--lite-radar log` 可只做记录，改为 `--lite-radar notify` 才推送异动。按北京时间每天最多选中 20 条，同币冷却 30 分钟。默认关闭，不影响原策略分级。

可选的[二次启动观察与仓位参考](research/alpha_marketwide_2026/RESTART_WATCH.md)也沿用原任务。
本分支的扫描和提醒统一使用北京时间。每日名额和昨日高点在北京时间 00:00 切换。
`--restart-watch notify` 在昨日冲高回调、今天放量靠近昨高时提醒，随后首次 5 分钟收盘突破昨高时再确认一次。
确认时显示观察耗时、收盘价相对昨高的偏离和近一小时振幅。加 `--restart-recheck` 可在下一根 5 分钟线收盘时复核一次。
`--risk-guide` 在 A/B 和突破确认中展示手动保护价，突破按确认收盘价估算。
`--risk-cap` 单独启用新模拟仓位的初始风险上限，默认以 250U × 5X 估算，取原结构风险和 75U 中较小者。
A/B 提醒自动显示首价采集和脚本输出延迟。A 级以及启用仓位参考或风险上限的 B 级显示新鲜盘口相对首价的顺向偏离。
达到 1% 时提示追价风险，不屏蔽信号。`--status` 可查[入场时效及止损组合研究](research/alpha_marketwide_2026/PAPER.md#ab-入场时效)。
所有操作均为模拟或观察，不连接交易账户。

可选的[扩展回踩观察](research/alpha_marketwide_2026/PAPER.md#扩展回踩观察)默认关闭。
在原任务追加 `--extended-retest notify` 可接收弱市上破后的回踩与确认提醒，改用 `log` 仅记录。
两阶段各自统计，不计入 A/B 评级或模拟仓位。

可选的[强市二次放量观察](research/alpha_marketwide_2026/PAPER.md#强市二次放量观察)默认关闭。
在同一任务追加 `--continuation-watch notify`，跟踪强市向上突破后的缩量整理。
首次 1 分钟放量突破时提前提醒，首次 5 分钟放量突破时确认，同一分钟合并。用 `log` 只记录。
仅供人工观察，不创建模拟仓位。

A 级入场和 B 级观察都会附带原始放量异动、主动成交变化和首价位置。若同机运行半小时扫描，
新版会从 `BN_STATE_DIR`（默认 `~/.hermes/state/bbn`）读取已完成的 Alpha、全市场记录并标明同向或反向。
见[关联条件和排查方法](research/alpha_marketwide_2026/PAPER.md#关联主扫描记录)。

用 `python3 hermes_bn_paper.py --status` 查看调度目录、统计和近期异常，`python3 hermes_bn_paper.py --skips` 查看逐条跳过原因。
同一用户下默认只允许一个模拟盘目录持续执行。升级已有任务无需重新创建定时器。无需交易密钥，不下单，原有半小时扫描任务保持不变。
详见[模拟盘部署、数据延迟和验证结果](research/alpha_marketwide_2026/PAPER.md)。

### 多空入场试验（离线模拟）

原命令和 Hermes 的提醒时点不变。常规扫描的 `summary.json` 新增
`short_breakdown.portfolios`，空头逐笔成交在 `replay.json.gz` 的
`short_breakdown_trades` 中，多空账户独立统计。

入场试验默认只扫描 **币安 Alpha 在线且有在交易的 USDT 加密永续合约** 的币种。
离线、已下架、无对应永续合约或身份不明确的币种不参与排名，名单异常时不会转为全市场。
使用新的目录采集 5 分钟行情，同时对照直接突破、缩量回踩或反抽、趋势延续、
假突破反转和缠论共振。下列命令只生成本地报告，不发送消息或下单。

```bash
mkdir -p runs
run=$(mktemp -d runs/timing.XXXXXX)
python3 research/alpha_marketwide_2026/fetch_market.py "$run/input" --scope online --entry-timing
python3 research/alpha_marketwide_2026/replay_entries.py "$run/input" "$run/output"
```

上述 72 小时试验按本轮 Alpha 名单回看。可另行运行
`python3 research/alpha_marketwide_2026/alpha_roster.py runs/alpha-rosters`
记录当时的在线合约，供未来分时复验。只有显式使用 `--scope crypto` 才改用全部加密 USDT 永续。
结果见 `entry_summary.json` 和
`entries.json.gz`。详见[入场规则、历史数据与复验说明](research/alpha_marketwide_2026/ENTRY_TIMING.md)。
离线测试运行 `python3 -m unittest discover -s tests -v`。

### 对照 Alpha 与全市场

要核对实际合约数量和全市场排名对 Alpha 入场机会的影响，可单独运行下列命令。
它先采集在线 Alpha，再补齐其他加密 USDT 永续，两组使用同一批已收盘行情，各自排名和记账。

```bash
mkdir -p runs
run=$(mktemp -d runs/pools.XXXXXX)
python3 research/alpha_marketwide_2026/compare_scopes.py "$run/input" "$run/output"
```

查看 `$run/output/scope_comparison.json` 及 `online`、`crypto` 下的入场报告。
完整采集后加 `--offline` 可离线复验。全市场包含在线 Alpha，两组数字不能相加。

### Alpha 长周期回看

使用 `snapshot_study.py` 对当前在线 Alpha 名单做月度 K 线回放，可同时查看连续 90 天和
三个独立的 30 天账户。使用 `funding_sensitivity.py` 核对固定交易账本在历史资金费率下的表现。
当前名单无法还原历史移除的币种，结果仅适合探索。见[数据准备、分段和资金费说明](research/alpha_marketwide_2026/ENTRY_TIMING.md#用一份当前名单做-90-天回看)。

### Alpha 多空入场时机复验

`entry_validation.py` 用同一批向上放量突破，对比首次缩量回踩做多、涨后首次跌回做空与再破低点做空。
它分别回放五种过滤条件，并对同一信号的实际模拟成交时间和价格进行配对。
见[规则、运行命令与两个 90 天区间的结果](research/alpha_marketwide_2026/ENTRY_VALIDATION.md)。

### Alpha 提前预警和市场方向切换

`early_signals.py` 按 5 分钟收盘回放突破前量价异动和涨后主动买盘转弱。它记录没有得到后续确认的预警，
比较提前与等待的独立账户，并核对按 Alpha 上涨占比切换方向的结果。
见[预警条件、复验命令和结果](research/alpha_marketwide_2026/EARLY_SIGNALS.md)。仅离线研究，不更改实时信号。

### Alpha 假突破与资金行为

`flow_study.py` 复用提前预警，对比主动买盘趋势、持仓量变化和历史突破次数，区分未确认、确认后失效与交易亏损。
另设混合波动率止损和止盈对照。详见[判断规则、数据口径和复验结果](research/alpha_marketwide_2026/FLOW_STUDY.md)。

### Alpha 固定 2.5R 止盈与入场概率

`rr_signals.py` 用两种止损对比六类多空信号，分开统计止盈、止损和 6 小时到期。
`rr_probability.py` 只用上一段 90 天的数据筛选下一段。见[运行方法、逐段结果与样本限制](research/alpha_marketwide_2026/RR_SIGNALS.md)。
这两项研究不接入实时提醒或下单。

追加 `--zero-cost` 可按纯价格距离计算 2.5R，`--downside-longs` 可增加两种下跌反转做多信号。
两项均为可选的离线对照。见[零成本结果与固定入场后的 24 小时追踪](research/alpha_marketwide_2026/RR_ZERO_COST.md)。

`rr_timing.py` 在同一批 Alpha 信号上独立回放确认后立即与等待 5 分钟的成交，对照三种止损及市场方向。
见[360 天入场时机复验和逐笔配对方法](research/alpha_marketwide_2026/RR_TIMING.md)。

`first_move.py` 用 1 分钟线对照预警、价格确认和延迟成交，统计前 15 分钟的有利波动，并回放保本及逐级跟踪止损。
见[先手、保本和动态退出](research/alpha_marketwide_2026/FIRST_MOVE.md)。仅用于离线研究。

`entry_grade.py` 对照提前预警、原确认和按方向分级的入场，分别统计 0.5R 与固定 0.5% 的先手率。
见[分级复验与 12 月失效样本](research/alpha_marketwide_2026/ENTRY_GRADE.md)。不改变线上信号。

`regime_check.py` 在相同确认时点复验 Alpha 市场涨跌、持仓量及主动成交对做空的影响，区分首次触及 +0.5R 后收稳与回吐。
见[市场环境与盈利保护复验](research/alpha_marketwide_2026/REGIME_CHECK.md)。仅离线评估，未启用新的入场限制。
