# Strategy Studio Monte Carlo 使用说明

## 适用范围

Monte Carlo Analysis 是 Backtest 和 Simulation 完成后的后处理分析，不替代原始 Backtest/Simulation 结果。

当前支持：

- Backtest 单 run：可靠性、运气成分、最大回撤范围、破产概率、仓位建议、cost stress、日内停机规则候选。
- Backtest batch：参数平台、窗口/OOS 衰减、过拟合风险、综合 evidence。
- Studio Simulation：execution stress、risk rule stress、parameter fragility。
- 本地 Simulation Service：通过共享 MC engine 运行本地 simulation stress。

## 手动触发

Backtest 页面：

1. 打开 Cloud Studio Backtests。
2. 选择一个 `completed` backtest run。
3. 点击 `Run MC`。
4. 完成后在 `Monte Carlo` 区块查看 summary、cost stress 表和 intraday stop rules 表。
5. 如果 run 属于 batch，可点击 `Run Batch MC` 查看 overfit risk。

Simulation 页面：

1. 打开 Cloud Studio Simulations。
2. 选择一个 `completed` simulation run。
3. 点击 `Run MC Stress`。
4. 查看 worst fill/slippage/commission、risk block/order reject、risk breakdown 和 parameter fragility。

## 自动触发

Backtest create request 可设置：

```json
{
  "workflowId": "workflow_id",
  "symbols": ["MNQ"],
  "timeframe": "5m",
  "startTime": "2026-01-01T00:00:00Z",
  "endTime": "2026-02-01T00:00:00Z",
  "postRunAnalyses": {
    "monteCarlo": {
      "enabled": true,
      "profile": "deployment_readiness",
      "seed": 20260613,
      "iterationCount": 2000,
      "stress": {
        "slippageTicks": [0, 1, 2, 4],
        "commissionMultipliers": [1, 1.5, 2],
        "fillFailureRates": [0, 0.02, 0.05],
        "latencySeconds": [0, 5, 30]
      }
    }
  }
}
```

Simulation create request 可设置：

```json
{
  "workflowId": "workflow_id",
  "symbols": ["MNQ"],
  "timeframe": "5m",
  "startTime": "2026-01-01T00:00:00Z",
  "endTime": "2026-02-01T00:00:00Z",
  "template": {
    "templateIds": ["deployment_readiness", "execution_readiness"]
  },
  "postRunAnalyses": {
    "monteCarloStress": {
      "enabled": true,
      "profile": "execution_readiness",
      "seed": 20260613,
      "iterationCount": 1000,
      "stress": {
        "slippageTicks": [0, 1, 2, 4],
        "fillFailureRates": [0, 0.02, 0.05],
        "latencySeconds": [0, 5, 30],
        "commissionMultipliers": [1, 1.5, 2]
      }
    }
  }
}
```

自动触发只在原 run 成功完成后排队 MC analysis。MC 排队或运行失败不会把原 Backtest/Simulation run 改成 failed。

## 状态 Badge

Run list 中会显示 MC badge：

- `MC ready`：最近一次 MC 已完成且 verdict 为 `ready`。
- `MC warning`：最近一次 MC 完成但 verdict 为 `watch`/`not_ready`，或 MC analysis failed。
- `MC blocked`：MC 因输入不足等原因被阻断。
- `MC running`：MC 正在 queued/running。
- 无 badge：该 run 尚未创建 MC analysis。

## 注意事项

- 所有 MC 结果基于已持久化的数据库 artifact，不读取前端分页片段。
- 同一 input hash、seed、iterationCount 下结果应可复现。
- Backtest 横评只展示 MC 绩效字段，不展示 recommendations 或 patch。
- Intraday stop rule patch 只标记 `manual_review`，不会自动写入 risk 配置。
- Batch overfit analysis 至少需要两个 completed backtest runs；少于五个 run 时只作为方向性参考。
- 没有 simulation MC evidence 时，batch combined evidence 会显示 `not_evaluated`，不会臆测实盘适配性。
- 自动触发失败会记录 warning 日志，可手动 rerun MC，无需 rerun 原始 Backtest/Simulation。
