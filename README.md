# BBN

币安 Alpha USDT 永续合约信号扫描。输出向上放量突破、向下放量破位观察、缠论提醒和历史回放。使用公开行情，Python 3.10+。

```bash
mkdir -p runs
run=$(mktemp -d runs/scan.XXXXXX)
python3 research/alpha_marketwide_2026/fetch_market.py "$run/input" --scope online
python3 research/alpha_marketwide_2026/analyze_market.py "$run/input" "$run/output" --scope online
```

扫描全部在交易的 USDT 加密资产永续时，两条命令都改用 `--scope crypto`。名单按币安合约信息动态生成。

扫描结果见 `summary.json` 和 `market.csv`。每轮使用独立目录。提醒使用北京时间。建议 Alpha 定在每小时 16、46 分，全市场定在 18、48 分，错开采集高峰。两组任务分别使用同一轮 15、45 分的已收盘行情。

### Hermes → Telegram

已有 Hermes 任务可将脚本里的执行命令改为 `python3 /你的仓库路径/hermes_bn_marketwide.py`。克隆到 `~/bbn` 时，新任务可用：

```bash
mkdir -p ~/.hermes/scripts
printf '%s\n' '#!/bin/sh' 'exec python3 "$HOME/bbn/hermes_bn_marketwide.py"' > ~/.hermes/scripts/bbn-alpha.sh
hermes cron create '16,46 * * * *' --name bbn-alpha --script bbn-alpha.sh --no-agent --deliver telegram
```

全市场提醒使用 `python3 ~/bbn/hermes_bn_marketwide.py --scope crypto`，结果按扫描范围分目录保存。

### 采集失败与补采

元数据请求在网络故障、服务端错误或数据格式异常时最多重试一次。K 线沿用原来的一次重试，全池扫描结束后只针对仍有暂时性错误的合约和周期再补采一次。沿用同一批名单和截止时点。遇到 HTTP 418 或 429 时停止发起新请求，跳过补采。

Hermes 将补采成功的合约、周期和最终失败明细写入标准错误，标准输出只用于提醒。如仍有 K 线缺失或校验失败，整轮不发布，避免用残缺样本计算市场强弱。独立执行采集脚本时，可在 `capture.json` 中检查 `repaired`、`errors`。沿用原目录重跑会继续处理同一份快照。

运行测试用 `python3 -m unittest discover -s tests`。
