# Debug Session: studio-backtest-failure
- **Status**: [OPEN]
- **Issue**: 云端 Studio 回测页面仍未显示 workflow 版本号，且回测继续报 `Workflow did not produce vectorized signal rows for the requested backtest.`
- **Debug Server**: pending
- **Log File**: .dbg/trae-debug-log-studio-backtest-failure.ndjson

## Reproduction Steps
1. 重启前后端。
2. 打开云端 Studio 回测页，查看报告标题栏。
3. 运行 `TrendTracker 2.1 Pro` 回测。
4. 观察标题未显示 `- Vxx`，且回测失败。

## Hypotheses & Verification
| ID | Hypothesis | Likelihood | Effort | Evidence |
|----|------------|------------|--------|----------|
| A | 云端 Studio 前端当前加载的不是最新构建产物，标题版本号代码未生效。 | High | Med | Pending |
| B | 回测报告接口没有返回 `workflow.versionLabel/versionNumber`，前端无数据可显示。 | Med | Low | Pending |
| C | 当前后端实例没有加载到 `trade_plan` 的 backtest 修复，仍返回 `no_signal`。 | High | Med | Pending |
| D | 当前失败 workflow 的最终输出结构与回测 runner 仍不兼容，导致向量化信号抽取为空。 | Med | Med | Pending |

## Log Evidence
- `2026-06-10` 直接读取 `http://127.0.0.1:8112/strategy-studio/workflows/wf-179d25a865`，确认当前 workflow `versionNumber = 14`。
- 失败复现 `sbt_4e099db6c601` 的持久化 `request.json` 中 `workflowVersion = null`，说明版本号在创建回测时已经丢失，不是前端展示层问题。
- 调试日志 `.dbg/trae-debug-log-studio-backtest-failure.ndjson` 记录：
  - `full workflow signal extraction summary`
  - `status = completed`
  - `rows = 0`
  - `bars = 1380`
  说明完整 workflow 执行成功，但最终输出不包含历史 `signals[]`。
- `wf-179d25a865` 当前 `outputNodeId = trade_signal_batch`，最终节点 `execution.trade_signal_batch` 只输出当前态 `latestSignal`，最后一根 bar 为 `HOLD` 时会导致 `rows = 0`，从而触发 backtest runner 失败。
- 修复后真实新建回测 `sbt_a1dfaeb60ddb`：
  - `workflowVersion = 14`
  - `status = completed`
  - `processedBars = totalBars = 1380`
  - `error = null`
  - `report.workflow.workflowVersion = 14`

## Verification Conclusion
- **A rejected**: 当前加载的不是旧代码。重启后新 run 已写入 `workflowVersion = 14`。
- **B confirmed**: 回测创建链路此前未回填当前 workflow 版本，导致新 run 和报告都拿不到版本号。
- **C rejected for current root cause**: 本次失败 workflow 的最终输出节点不是 `signal.trade_plan`，此前 `trade_plan` 修复不覆盖此拓扑。
- **D confirmed**: `TrendTracker 2.1 Pro - V14` 这类 workflow 依赖 `decision.signal_rule_engine + risk.volatility_range_gate + execution.trade_signal_batch`，完整 workflow 一次运行不会自然产出历史 `signals[]`，需要 backtest runner 的优化路径直接向量化该规则，而不能强制依赖 full workflow output。

## Fix Summary
- `create_run()` 在请求未显式提供 `workflowVersion` 时，自动读取当前 workflow 版本并写入 run summary / report。
- 回测优化路径新增 `trendtracker_2_pro` 历史信号向量化。
- 回测优化路径新增 `risk.volatility_range_gate` 历史过滤。
- 前端报告标题版本提取兼容 `report.workflow.workflowVersion`。

## Status
- **Status**: [OPEN]
- 等待用户在页面中验证标题与回测均恢复正常，再执行清理调试埋点。
