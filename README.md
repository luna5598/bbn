# BBN

币安 Alpha USDT 永续合约信号扫描。输出放量突破、缠论提醒和历史回放。使用公开行情，Python 3.10+。

```bash
mkdir -p runs
run=$(mktemp -d runs/scan.XXXXXX)
python3 research/alpha_marketwide_2026/fetch_market.py "$run/input"
python3 research/alpha_marketwide_2026/analyze_market.py "$run/input" "$run/output" --scope online
```

扫描结果见 `summary.json` 和 `market.csv`。每轮使用独立目录。VPS 定时执行可设在每小时 :16、:46。
