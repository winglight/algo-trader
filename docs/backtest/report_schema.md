# Backtest Report Schema

`backtest_reports.report_json` 建议遵循如下结构，便于后续审计与 AI 分析复用。

```json
{
  "run_id": "bt_20260226_0001",
  "strategy": {
    "id": 12,
    "name": "PairMnqNvda",
    "type": "pair"
  },
  "window": {
    "from": "2026-01-01T00:00:00Z",
    "to": "2026-01-31T23:59:59Z",
    "timezone": "UTC"
  },
  "universe": {
    "symbols": ["MNQ", "NVDA"],
    "timeframes": ["1m"]
  },
  "execution": {
    "initial_cash": 100000.0,
    "ending_equity": 102350.25,
    "total_return": 0.0235,
    "max_drawdown": 0.0112
  },
  "trades": {
    "total_orders": 28,
    "filled_orders": 28,
    "win_rate": 0.57,
    "avg_holding_seconds": 1240.4
  },
  "risk": {
    "blocked_by_risk": 3,
    "largest_loss": -320.5,
    "largest_gain": 540.75
  },
  "notes": []
}
```

## CSV 导出建议

- `orders.csv`: `run_id,order_id,symbol,side,quantity,status,avg_fill_price,created_at`
- `fills.csv`: `run_id,order_id,symbol,side,quantity,fill_price,fill_time`
- `equity_curve.csv`: `run_id,timestamp,equity,drawdown`
