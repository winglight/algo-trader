# Optimizer 服务回测与性能验证说明

本文档记录“Optimizer | 回测与性能验证”阶段的实现要点，作为后续扩展真实策略或引擎时的参考。

## 1. 回测引擎概述

- 新增 `GridSearchBacktestEngine`，基于历史价格序列执行参数网格搜索：
  - 支持均值回归（`mean-reversion`）与动量（`momentum`）两类内置策略模拟器，默认根据任务中的 `strategy_id` 自动匹配。
  - 对每个参数组合输出收益率、年化收益、平均收益、波动率、Sharpe、最大回撤、胜率与成交次数，最终挑选满足目标函数（`sharpe`、`return`、`max_drawdown` 等）的最佳组合。 【F:src/optimizer_service/backtest.py†L1-L219】
  - 在执行过程中调用服务注入的 `ProgressReporter`，上报当前组合序号、得分与累计进度，服务层会持久化并广播进度。 【F:src/optimizer_service/backtest.py†L130-L173】【F:src/optimizer_service/service.py†L78-L164】

- 数据集由 `BacktestDataset` 封装，校验历史价格点位数量与正值约束。新增的 `DOMDatasetLoader` 会从 `data/market-data/dom` 目录读取 Parquet 持久化的盘口快照，自动聚合 `mid_price`/买卖价推导出价格序列并缓存，供 `GridSearchBacktestEngine` 按 `metadata.symbol` 等字段加载。 【F:src/optimizer_service/backtest.py†L1-L219】【F:src/optimizer_service/data_loader.py†L1-L147】

## 2. 服务层能力增强

- `OptimizerService` 引入 `_ServiceProgressReporter`，在队列消费期间将优化引擎的阶段性进度写入内存/数据库，并通过 `optimizer.progress` 通道发布。完成或失败时会清理临时的 `_last_progress` 元数据。 【F:src/optimizer_service/service.py†L66-L229】
- `SimpleOptimizerEngine` 兼容新的进度回调接口，保持基础链路在无回测数据时仍可运行。 【F:src/optimizer_service/service.py†L48-L86】

## 3. 指标解释

| 指标 | 含义 | 计算方式 |
| --- | --- | --- |
| `total_return` | 组合净收益率 | 累乘每日收益 `(1 + r)` 后减 1 |
| `annualized_return` | 年化收益率 | `pow(1 + total_return, 252 / N) - 1`，不足时保留默认值 |
| `average_return` | 平均单期收益 | 所有收益序列的算术平均 |
| `volatility` | 年化波动率 | 收益标准差乘以 `sqrt(252)` |
| `sharpe_ratio` | Sharpe 比率 | 平均收益除以标准差后年化 |
| `max_drawdown` | 最大回撤 | 基于权益曲线的峰值回撤比 |
| `win_rate` | 胜率 | 正收益交易次数 / 总交易次数 |
| `trades` | 触发交易次数 | 信号不为 0 的步数 |

上述指标会随任务结果一并写入数据库与 REST API 响应，前端可直接使用 `metrics.evaluations` 列表渲染回测明细。 【F:src/optimizer_service/backtest.py†L130-L219】【F:src/optimizer_service/routes/tasks.py†L1-L57】

## 4. 后续扩展建议

1. 在现有 DOM Parquet 数据的基础上扩展对 K 线、成交明细等更多行情快照的加载策略，为不同类型策略提供更丰富的回测样本。
2. 在 `GridSearchBacktestEngine` 中增加自定义目标函数与更多策略模拟器（如多因子、风险平价）。
3. 将评估结果推送到 Redis 事件流或对象存储，便于长周期任务下载完整明细。
4. 为大规模参数网格引入分批提交与批量持久化，避免单次任务数据量过大。
