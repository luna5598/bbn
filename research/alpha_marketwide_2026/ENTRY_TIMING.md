# 多空入场回放

本实验只使用已收盘的 K 线。沿用原版雷达的量价门槛和历史合约识别规则，
多空按实际入场方向分别建账。回放不修改 Hermes 定时任务，也不连接交易账户。

## 默认币池

新采集命令 `--entry-timing` 默认使用 `online`。先核对 Alpha 身份、上市时间和合约信息，
再筛选 `offline=false`、`fullyDelisted=false`，且合约为 `TRADING / PERPETUAL / USDT / COIN`。
同名资产沿用原项目的链与合约地址复核规则。缺少名单时停止采集。全市场对照需显式选择
`--scope crypto`。不带实验参数的历史采集命令保留原默认值。

`membership_basis=current_snapshot` 表示用一份当前名单回看 72 小时，无法恢复历史移除记录。
需要严格的分时成分时使用下面的 `--alpha-rosters`。

## 同一时点对照两个币池

[README](../../README.md) 中的 `compare_scopes.py` 只使用公开行情。两个币池的合约数由
本轮名单决定。先采集在线 Alpha，再以硬链接共享时间、合约信息、行情快照和重叠的 K 线文件。
输入目录需要支持硬链接，两个子目录需位于同一文件系统。两次扫描使用同一组截止时间，
分别执行前四名筛选、去重和仓位限制。全市场包含在线 Alpha，不能视为独立的样本外验证。

入场试验的 K 线请求共用进程内每 60 秒 1500 权重的预算，重试也计入。
权重取自币安 [USDⓈ-M K 线接口](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data)。
其他进程和非 K 线请求另计。遇到 418 或 429 会停止继续请求，按交易所要求等待后用原命令续传。
若缺少 Alpha 名单、合约范围不全、共享行情哈希或时钟不一致，程序停止对照。

| 字段 | 含义 |
| --- | --- |
| `online` / `crypto` | 在线 Alpha 合约数 / 全部在交易的加密 USDT 永续合约数。 |
| `matched_perps` / `inactive_alpha` | 可匹配到 Alpha 记录的合约数 / 其中未通过在线标志检查的合约数。 |
| `latest` / `ever_eligible` | 最近一次 15 分钟收盘的准入状态计数 / 72 小时内至少一次符合历史长度、身份和 24 小时成交额要求的合约数。 |
| `breakouts` | 按原方向统计的放量突破或破位信号，含未到收益评估时间的信号。等待窗口只计一次，缠论另计。 |
| `shared_breakouts` / `alpha_only_breakouts` | 按合约、信号时间和方向匹配的共同信号数 / 仅在 Alpha 排名中入选的明细。 |
| `paired_continuation` | 直接入场与两根 5 分钟线确认均成交的同源样本。统计基础成本下后者减前者的 R 差值、改善笔数和持平笔数。 |
| `mean_delta_ex_top_R` | 去掉累计 R 差值最大的合约后，剩余配对的平均差值。无剩余样本时为空。 |

两个子目录的 `entry_summary.json` 中，`coverage.symbols` 给出每个合约最新状态、可用时的
24 小时成交额和窗口内达标时点数。窗口两端都包含时共 289 个 15 分钟时点。
配对结果只衡量两组共同成交的部分，受确认条件、止损距离和仓位冲突影响。完整业绩仍以各组
独立账户为准。使用 `--offline` 只读已完成的两份采集，不会请求行情。

## 从同一份快照复验

先执行 [README](../../README.md) 中的入场试验命令。每轮新建目录，失败时用原参数
重试同一目录。完整快照冻结后会检查 SHA-256。常规快照和实验快照不可混用。
实验额外请求每个合约的 5 分钟 K 线。大币池需留意数据量和限流。

```bash
script=research/alpha_marketwide_2026/replay_entries.py
python3 "$script" "$run/input" "$run/hour" --period 1h
python3 "$script" "$run/input" "$run/taker" --filter taker
python3 "$script" "$run/input" "$run/preview" --preview retest --wait 30
```

预览仅打印本次快照最后一个 5 分钟收盘时点的状态变化，可选预警、确认、失效或超时。
同一份快照重复运行会重复输出。预览展示原始规则，筛选项只用于对照统计。
预览没有实际送达时间，也没有跨任务的投递去重保证。

## 信号和入场规则

每小时的 00、15、30、45 分检查 15 分钟线。小时线仅在整点判断一次。
`--period both` 沿用雷达的 15 分钟优先级，`--period 15m` 和 `--period 1h`
可单独复验某个周期。放量事件先做跨合约前四名排序和同方向 60 分钟去重。
确认时沿用原事件前 24 根同周期 K 线的高低点，不随行情移动。

| 方案 | 判断方法 |
| --- | --- |
| direct | 以原放量信号时间为确认时间，供其他入场方式比较。 |
| retest | 5 分钟线触及突破位、收盘仍在突破侧，且成交额低于触发线折算的每 5 分钟均值。之后另一根收盘越过首次合格回踩线的高点，空头则跌破反抽线的低点。 |
| continuation | 触发后前两根 5 分钟线都收在突破侧。最早 10 分钟确认，三个等待上限通常给出相同结果。 |
| reversal | 触发后首根严格收回突破位另一侧的 5 分钟线确认反向交易。记录原方向和实际方向。 |
| chanlun | 独立检测 15 分钟二买、三买或二卖、三卖。要求小时笔同向、结构止损仍有效、端点年龄不超过 3 小时，同方向同端点只检查一次。按 24 小时成交额取前四，不要求先出现放量事件。 |

回踩、延续和反转分别测试 15、30、60 分钟上限，含最后一根收盘。收盘触及或穿回参考位
会终止尚未确认的回踩和延续。首次确认即冻结，之后的变化由持仓规则处理。
三个等待窗口使用相同行情，不能加总为独立样本。

### 交易模拟与报告

- 同一比较内，所有路径均在确认后推迟 5 分钟，按届时开盘成交。拟成交的 5 分钟线成交额为零时，
  保留确认记录并标为 `no_entry_volume`，不按沿用的旧价格撮合，也不顺延。只用确认时最近已收盘的
  15 分钟线计算 14 期 ATR。初始止损距离 2 ATR，移动止损距离 3 ATR，收盘更新后下一根生效。
  最多持有 6 小时。常规版仍采用 15 分钟的成交延迟和撮合周期，两份结果不可直接归因于入场逻辑。
- 账户参数来自 [short_term_2026/plan.json](../short_term_2026/plan.json)。
  基础情景每边手续费、滑点各 0.05%，压力情景各 0.10%。未模拟实际资金费、订单深度、
  强平或真实网络延迟。不同方向、方案、等待期、筛选组和成本情景均为独立账户。
- 每个评估窗口预留 60 分钟等待、5 分钟成交延迟和 6 小时持仓。窗口末尾不足 7 小时 5 分钟的
  原始信号只保留观察记录，不计入收益。可在看结果前用 `--split-ms` 指定 UTC 15 分钟整点
  的毫秒时间戳，生成 `before` 和 `holdout` 两段。跨界信号排除，账户分段重置。
- `entry_summary.json` 的 `windows.full.arms.direct_0_空.all.base` 是未分段时的直接空头基准。
  可查看成交数、覆盖合约数、胜率、平均 R、盈利因子、5 分钟收盘权益最大回撤及拒绝原因计数。
  R 分母为该笔预估初始止损损失（含成本）。无交易时平均 R 为空，无亏损时盈利因子为空。
- `entries.json.gz` 包含 `observations` 和 `ledgers`。前者记录来源、方向、参考位、时间、
  确认延迟和排除原因；后者是扣费后的成交记录。成交时间均为 UTC 毫秒。
  `eligible` 是通过准入的候选数，仓位冲突、容量等限制还会影响实际成交数。

## 单因素检验

每次只选一个 `--filter`。比较 `all`（全部）、`observed`（指标有值）与对应筛选组。
缺值不当作零。主动买入占比取信号时的 15 分钟线。市场和 BTC 的 4 小时变化也冻结在信号时点。
OI、费率、ATR 距离取确认时点。

| 参数 | 试验条件 |
| --- | --- |
| taker | 主动买入占比做多高于 50%，做空低于 50% |
| market | 排除本合约后至少 24 个同池样本，上涨比例做多至少 60%，做空至多 40% |
| btc | BTCUSDT 在同一份行情中且 4 小时变化与交易方向相同 |
| atr | 确认收盘到参考位的距离不超过 1 ATR，缠论参考位为结构止损 |
| oi | 1 小时持仓量变化为正 |
| funding | 费率做多非正、做空非负，仅作为筛选指标 |

`oi` 和 `funding` 需给出 `--context context.json`。文件为 JSON 数组，每个合约按实际可用时间
严格递增。仅使用确认时已可见、观测时间不超过 1 小时的最新记录。以下为格式示例。

```json
[{"symbol":"SAMPLEUSDT","observed_ms":1800000000000,"available_ms":1800000005000,"oi_change_1h_pct":1.2,"funding_rate":0.0001}]
```

## 按当时的 Alpha 名单做长周期复验

```bash
python3 research/alpha_marketwide_2026/alpha_roster.py runs/alpha-rosters
```

上面的轻量命令只保存本次在线 Alpha 合约名单，不下载 K 线。每次记录使用读取两份名单后
获取的服务器时间。建议每 15 分钟保留一份，数据积累后再复验。下面的回放命令需要
`runs/archive` 中的 5 分钟归档，并要求时间与已有名单重叠。两个时间参数均为 UTC 毫秒。

```bash
python3 research/alpha_marketwide_2026/replay_entries.py runs/archive runs/alpha-history \
  --alpha-rosters runs/alpha-rosters --history-start-ms "$start_ms" --split-ms "$split_ms"
```

`membership_basis=asof_snapshots` 仅使用信号时刻已保存、年龄不超过一小时的最新名单，
先筛选后排名。信号到确认及拟成交期间一旦移除、失去覆盖、Alpha ID 或合约上市时间改变，
不再入场。持仓后的退出仍按原止损和时间规则执行。快照无法反映两次采集之间未观察到的变化。
检查 `alpha_history` 中有名单覆盖的时间点数和最大匹配合约数。只评价归档与当时币池的交集，
不将缺失覆盖的时段当作全池样本。没有匹配名单则停止，不使用未来快照补齐。

## 准备历史归档与固定币池对照

下例从仓库根目录运行，通过现有归档模块下载公开 5 分钟 K 线月包，计算 15 分钟和小时线。
用于 Alpha 复验时，请把示例标的和月份换成已有名单中对应标的和覆盖月份。
下载和回放分开，已缓存的数据可离线复验。选择较多合约或月份时注意内存占用。

```bash
PYTHONPATH=bn_phase_engine python3 - <<'PY'
from archive_cache import fetch_monthly
fetch_monthly("runs/archive", ["BTCUSDT"], ["2025-01", "2025-02"], interval="5m")
PY
python3 research/alpha_marketwide_2026/replay_entries.py runs/archive runs/history \
  --fixed-panel --history-start-ms 1738368000000 --split-ms 1739577600000
```

`--fixed-panel` 不筛 Alpha 成分，仅用于对照。本例从 2025-02-01 00:00 UTC 开始，2 月 15 日切分。合约须覆盖相同连续时间范围，
并在起点前保留至少 199 小时。缺档、哈希不符、K 线缺口和时间重叠会终止实验。
固定币池和实时 Alpha 名单均不能还原已下架币种的历史成员关系。

把历史对照和未参与调参的前向观察分开。优先检查多空各自是否达到 100 笔成交、
平均 R 超过 0.1、盈利因子超过 1.2、双倍成本仍盈利且回撤改善。样本不足时保留模拟状态。

## 用一份当前名单做 90 天回看

仅在缺少分时 Alpha 名单、需要研究当前在线合约过去的表现时使用。
此模式单独标记为 `retrospective_online_snapshot`。它无法还原已移除的币种和临时离线时段，
存在幸存者偏差。已积累历史名单时，优先使用上文的 `--alpha-rosters`。

下例使用 UTC 2026-09-02 至 2026-12-01（不含结束日）的 90 个完整交易日。
只选用在评估结束后获取的一份在线 Alpha 名单。每轮使用独立的缓存和输出目录。

```bash
mkdir -p runs
run=$(mktemp -d runs/alpha-history.XXXXXX)
src=research/alpha_marketwide_2026
snapshot=$(python3 "$src/alpha_roster.py" "$run/roster")
python3 "$src/snapshot_study.py" "$snapshot" "$run/klines" "$run/output" \
  --start 2026-09-02 --end 2026-12-01 --block-days 30 --workers 4 --download
python3 "$src/funding_sensitivity.py" "$run/output" "$run/funding" --download
```

- `--download` 只为本次复验准备公开数据。保留原名单和缓存，去掉后两条命令中的
  `--download` 可离线重放。资金费缓存按交易合约保存，按合约串行分页下载。切换日期需新建缓存。
- 月包来自 [Binance Public Data](https://github.com/binance/binance-public-data)，核对 SHA-256。
  在开始日前预留 199 小时。上市前的月包允许缺失，挂牌后首个 5 分钟时段无行情时，
  允许首根线晚一根并记录 `first_bar_ms`。不补价格，其他缺口或重叠会终止回放。
- 只聚合完整的 15 分钟线和小时线。聚合时忽略没有成交的子线对开高低收的影响，
  整段零成交时保留行情源价格。按合约上市时间和 Alpha 上线时间中较晚的时刻限制信号。
  各合约可以并行计算，所有合约汇总后才统一排名、去重和分配仓位。
- `entry_summary.json` 中 `windows.full` 是连续账户，`block_1` 等为独立区间。
  每段重新初始化资金，各自排除最后 7 小时 5 分钟内无法完整评估的信号。
  分段只重置账户，保留历史行情和信号去重状态。分段笔数不一定加总为全期笔数。
  `--block-days 0` 只输出连续账户。非零分段天数须能整除研究期。
- `entries.json.gz` 保存观察和成交。多空按实际交易方向分组。
  `paired_continuation` 使用实际共同成交的信号，口径见前文。
- `funding_sensitivity.json` 对已成交的固定账本估算资金费影响。
  依据 [合约历史资金费率](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data)
  中的结算费率和标记价格，按模拟数量估算收付。费率为正时多头支付、空头收取。
  处在入场前后 1 分钟，或最早到最晚可能离场区间及其前后 1 分钟的结算，分别按收付和未收付
  计算边界。输出 `mean_R_low` 和 `mean_R_high`，不重新分配仓位或复投。
  覆盖检查拒绝空响应、乱序和超过 8 小时加 1 分钟的缺口，不能识别所有更短的漏报。
  常规账户收益和最大回撤仍未计资金费，也未模拟盘口深度或强平。
- 同一文件下的 `before_funding` 另外报告未计资金费的收益集中度。`mean_R_ex_top3`
  剔除 R 最高的三笔，`mean_R_ex_top_symbol` 剔除累计 R 最高合约的全部交易。
  两项都不补入原先因仓位不足被拒绝的交易，没有剩余交易时输出空值。
