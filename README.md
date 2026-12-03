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
