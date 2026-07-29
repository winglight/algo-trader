# Strategy Studio Monte Carlo Validation Design

## 背景与目标

Cloud Studio 当前已经有两条不同语义的验证路径：

- Backtest：以历史窗口为输入，产出交易列表、权益曲线、回撤曲线、交易指标、报告、对比指标和 AI evaluation。
- Simulation：以同一个 StrategySpec V2 为输入，执行 historical replay、Risk/Exit Engine、任务级 asset execution simulation、parameter sweep，并产出事件级诊断、verdict、confidence、recommendation patch。workflow Order Spec 仅用于真实交易，不参与 Simulation。

Monte Carlo 不应替代 Backtest 或 Simulation，也不应在前端临时拼装结论。建议新增一个共享的后处理与压力测试模块：`Monte Carlo Analysis`。它在 Backtest 或 Simulation run 完成后读取已经持久化的交易、权益、订单/风险/执行事件，生成可复现的随机实验、稳健性评估和可执行建议。

目标覆盖：

1. 验证回测结果是否可靠。
2. 重排交易顺序，评估收益曲线里的运气成分。
3. 估计最大回撤的真实范围，而不是只看一次历史路径的最大回撤。
4. 测试滑点、手续费、延迟、成交失败对结果的影响。
5. 检查参数选择是否可能过拟合。
6. 评估资金曲线的破产概率。
7. 在 Backtest 或 Simulation 完成后给出仓位、日内停机规则、降低过度交易、止损止盈结构、是否继续实盘观察等建议。

## 设计原则

- MC 是后端业务逻辑，前端只展示、触发和查看结果。
- 不做静默 fallback。缺少交易列表、权益曲线、订单事件、候选参数或样本量不足时，MC analysis 必须返回 `blocked` 或 `insufficient_sample`，并说明缺失数据。
- Backtest 与 Simulation 不共享“结论语义”，但共享纯 MC 计算组件。
- 所有 MC 结果必须带 `seed`、`iterationCount`、输入 run id、输入 artifact hash、算法版本，保证可复现。
- MC 不应伪造数据。没有真实交易或真实 replay event 时，只能输出样本不足诊断。
- 时间存储和 API 返回保持 UTC；涉及日内停机规则、交易日分组、session 统计时使用 `America/New_York`。
- MC 结论分为 `verified_recommendation`、`risk_warning`、`next_experiment`、`blocked`，只有被当前实验数据验证的建议才能进入自动 patch。

## 功能分配建议

不是 Backtest 和 Simulation 都需要完整 MC 能力。建议按输入数据质量与业务语义分配。

| 目标 | Backtest 后 MC | Simulation 后 MC | 说明 |
| --- | --- | --- | --- |
| 回测可靠性 | 必做 | 可引用 | Backtest 有完整 PnL、trades、equity，是可靠性主入口。 |
| 交易顺序运气成分 | 必做 | 可选 | Backtest trade PnL 序列最适合做 trade reshuffle/bootstrap。Simulation 只有在产生可归因 PnL/EV 序列时才做。 |
| 最大回撤真实范围 | 必做 | 可选 | 基于 trade returns、daily returns、block bootstrap 估计 DD 分布。 |
| 滑点/手续费/延迟/成交失败 | 必做轻量，Simulation 深度 | Simulation 必做 | Backtest 用交易级扰动做快速敏感性；Simulation 用 order/risk/asset execution event 做更真实压力测试。 |
| 参数过拟合 | 批量 Backtest 必做 | Parameter sweep 必做 | Backtest batch 评估窗口/参数稳定性；Simulation sweep 评估行为层稳定性。 |
| 破产概率 | 必做 | 可选 | Backtest 用收益分布和仓位模型估计 risk of ruin；Simulation 可对 runtime candidate 输出补充。 |
| 更合理仓位 | 必做 | 可补充执行约束 | Backtest 负责 risk sizing；Simulation 校验该仓位下 order/risk/exec 是否可接受。 |
| 日内停机规则 | 必做 | 必做 | Backtest 从 daily/session loss streak 提取规则；Simulation 验证 Risk policy 配置效果。 |
| 降低过度交易 | 可从 trade frequency 发现 | 必做 | Simulation 已有 signal spacing/frequency 和 candidate sweep，更适合给出 Risk/Signal 侧建议。 |
| 止损止盈结构 | Backtest 评估收益与 MAE/MFE | Simulation 验证 EE 行为 | Backtest 量化 PnL 和 drawdown，Simulation 验证 Exit Engine 触发/订单可执行性。 |
| 是否继续实盘观察 | 必做 | 必做 | 最终结论应合并 Backtest MC 与 Simulation MC。 |

## 推荐产品形态

### Backtest Report 增加 MC 面板

Backtest run 完成后，用户可点击 `Run Monte Carlo`，也可以在创建 Backtest 时勾选 `Run MC after completion`。

面板展示：

- Reliability：样本量、有效交易数、胜率稳定性、expectancy 置信区间、Sharpe/Sortino 置信区间。
- Luck：原始 PnL/Max DD 在随机重排分布中的 percentile。
- Drawdown Range：P50/P75/P90/P95/P99 max drawdown 和最长回撤恢复期。
- Risk of Ruin：按当前仓位、建议仓位、用户目标最大回撤计算破产概率。
- Cost Stress：滑点、手续费、延迟、成交失败组合下的 PnL/DD/ruin 变化。
- Position Sizing：建议仓位、最大合约数/股数、建议 risk per trade。
- Intraday Stop Rules：日内最大亏损、连续亏损、日内最大交易次数、cooldown 建议。
- Live Observation Verdict：`continue_observation`、`paper_only`、`stop_and_refactor`。

### Simulation Report 增加 MC/Stress Section

Simulation run 完成后，MC 作为 `execution_readiness` 和 `deployment_readiness` 的扩展 section，不建议独立成另一个大型任务。

展示：

- Execution Stress：滑点 ticks、commission model、latency buckets、fill failure rate 的矩阵结果。
- Risk Rule Stress：候选日内停机规则、max daily loss、consecutive loss cooldown、max trades/day 的 replay 对比。
- Overtrade Robustness：信号频率降低候选是否降低执行成本和 risk rejection，同时不把信号压到不可用。
- Exit Structure Robustness：止损/止盈/追踪止损候选在 Simulation replay 中的触发质量、订单可执行性、预期滑点。
- Parameter Fragility：候选参数对 verdict/confidence 的敏感性。

## 算法设计

### 1. Trade Reshuffle Monte Carlo

输入：

- Backtest `tradeList` 或 `/trades` 全量分页数据。
- 每笔交易的 `pnl`、`entryTime`、`exitTime`、`side`、`quantity`、`mae`、`mfe`、`exitReason`。
- 初始资金与当前仓位模型。

方法：

- 对 trade PnL 序列做无放回随机重排，保留单笔盈亏分布，只改变路径顺序。
- 每次迭代重建 equity curve、max drawdown、longest drawdown duration、loss streak、ruin event。
- 输出原始路径在 MC 分布中的 percentile。

适用：

- 判断“这次回测是不是刚好把亏损排在后面/盈利排在前面”。
- 估算真实最大回撤范围。

限制：

- 不改变交易之间的市场依赖关系，因此不能单独证明策略稳健。
- 样本交易数低于 30 时只输出 warning；低于 10 时阻断。

### 2. Bootstrap / Block Bootstrap

输入：

- Backtest `dailyPnl`、trade returns、或按纽约交易日聚合后的 day/session returns。

方法：

- Trade bootstrap：有放回抽样交易结果，估计 expectancy、profit factor、win rate 分布。
- Daily block bootstrap：按交易日或固定窗口抽样，保留同一天内交易簇和波动聚集。
- Regime block bootstrap：如果报告中已有 volatility/trend regime，可按 regime 分层抽样。

适用：

- 估计收益指标置信区间。
- 检查少数大盈利是否支配结果。
- 评估参数是否只在少数窗口有效。

### 3. Cost / Execution Stress

Backtest 快速版：

- 在交易级别扰动 entry/exit price。
- 参数：`slippageTicksDistribution`、`commissionMultiplier`、`latencyBars`、`fillFailureRate`。
- 对没有成交的 trade 直接移除或延迟到后续 bar 价格，必须在报告中标明所用模型。

Simulation 深度版：

- 读取 `studio_simulation_order_events` 和 asset execution simulation 结果。
- 对 order event 重新应用 fill probability、expected slippage、latency bucket、reject/fail rate。
- 输出 Risk/EE/Order 事件层面的失败原因分布，而不是只输出 PnL。

适用：

- 检查策略是否对成本过敏。
- 判断是否需要限制 order type、max slippage、交易时段、波动区间。

### 4. Risk Of Ruin / Position Sizing

输入：

- 初始资金、单笔 trade return 或 R-multiple。
- 用户风险目标：最大允许破产概率、最大可承受回撤、最低现金权益阈值。
- 合约 point value、tick size、commission model。

方法：

- 用 MC 路径模拟不同仓位规模。
- 破产事件定义可配置：equity <= 0、drawdown 超过阈值、equity 低于 margin/cash buffer。
- 搜索最大可接受仓位：满足 `P(ruin) <= threshold` 且 `P(maxDD > limit) <= threshold`。

输出：

- `recommendedDefaultQuantity`
- `maxQuantityByRuin`
- `riskPerTradePct`
- `p95MaxDrawdownPct`
- `ruinProbability`
- `reason`

### 5. Overfitting / Parameter Fragility

Backtest：

- 以 batch runs 为输入，比较不同参数、symbol、timeframe、window 的指标稳定性。
- 输出 parameter plateau：不是找单点最优，而是找相邻参数结果都可接受的区域。
- 检查 in-sample/out-of-sample 或 rolling windows。如果没有窗口拆分，则输出 `next_experiment`。

Simulation：

- 复用现有 `parameterSweep.candidates`。
- 对 candidateComparisons 增加 MC 置信区间和 sensitivity score。
- 若某候选只在一个指标上改善但显著增加 execution stress 或 risk rejection，则不能生成自动 patch。

输出：

- `overfitRisk`: `low | medium | high | unknown`
- `fragileParameters`
- `stableParameterBands`
- `requiredNextRuns`

### 6. Intraday Stop Rule Synthesis

输入：

- 按 `America/New_York` 分组的交易、daily/session PnL、loss streak、trade count。
- Simulation risk events 可验证规则触发后的交易减少和损益变化。

候选规则：

- `maxDailyLossPct`
- `maxDailyLossAmount`
- `maxConsecutiveLosses`
- `cooldownMinutesAfterLossStreak`
- `maxTradesPerDay`
- `stopAfterDrawdownFromIntradayPeak`

方法：

- Backtest MC 先生成候选阈值，例如 P75/P90 日内亏损、loss streak 分位数。
- Simulation replay 验证这些规则会阻断多少信号、减少多少 tail loss、是否过度压低交易数。

输出：

- Risk config patch 候选，默认只作为 recommendation。
- 只有经过 Simulation replay 验证且没有明显过度过滤，才允许 `applicable=true`。

## 后端模块设计

MC 的运行处理模块需要在云端 Studio 和本地 Simulation Service 之间共享。建议把可复用的算法、schema 片段和输入标准化逻辑放在 `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo`，Strategy Studio 与 `src/sim_service` 只保留服务适配、持久化、API、权限和页面所需的聚合逻辑。

共享内核：

```text
packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo/
  __init__.py
  schemas.py                 # shared request/report/domain models
  engine.py                  # trade reshuffle/bootstrap/risk-of-ruin/cost stress
  inputs.py                  # normalize trades, daily returns, order events, sim estimates
  metrics.py                 # quantile, drawdown, CI, score helpers
  recommendations.py         # pure recommendation classifier, no DB/API side effects
```

服务适配：

```text
cloud/backend/src/strategy_studio_service/
  monte_carlo_schemas.py     # Studio API schemas, imports shared common models
  monte_carlo_repository.py
  monte_carlo_api.py
  monte_carlo_worker.py      # 可选，耗时任务独立 worker
  monte_carlo_inputs.py      # Backtest/Simulation run artifact loaders

src/sim_service/
  monte_carlo_schemas.py     # local sim API schemas, imports shared common models
  monte_carlo_repository.py
  monte_carlo_api.py
  monte_carlo_worker.py
  monte_carlo_inputs.py      # Simulation run/result/template loaders
```

核心职责：

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo/engine.py`：纯算法，不访问数据库，不依赖 FastAPI，不导入 Strategy Studio 或 sim_service。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo/inputs.py`：把 Backtest trades/equity、Studio Simulation events、本地 sim_service estimates 标准化为统一 `MonteCarloInputSet`。
- `strategy_studio_service/monte_carlo_repository.py`：持久化 Studio MC runs、artifacts、summary。
- `sim_service/monte_carlo_repository.py`：持久化本地资产级 Simulation MC runs、artifacts、summary。
- `monte_carlo_api.py`：创建任务、查询任务、读取 summary/detail。
- `monte_carlo_worker.py`：运行耗时迭代，支持取消和恢复标记。

Backtest runner、Studio Simulation runner 和本地 Simulation Service 不直接内嵌 MC 计算，只负责在完成后可选触发 MC analysis，或为 MC input loader 提供已持久化 artifact。这样 MC 计算版本、随机种子、样本质量门禁和指标口径在云端 Studio 与本地 Simulation Service 中保持一致。

共享边界：

- 可以共享：随机实验、统计指标、成本压力模型、risk of ruin、position sizing、sample quality、推荐分类规则。
- 不共享：HTTP 路由、权限、数据库 repository、服务发现、toast 文案、页面状态。
- 本地 `src/sim_service` 的 MC 输入以单次或批量 `SimEstimateResponse` / `sim_run_id` 为主，只能输出资产级 execution/risk stress；除非输入显式包含 PnL/EV 时间序列，否则不得输出 Backtest 型收益分布。
- Strategy Studio Backtest 的 MC 输入以 trades/equity/dailyPnl 为主，是绩效 MC 的主入口。
- Strategy Studio Simulation 的 MC 输入以 signal/risk/exit/order events 和 asset simulation estimates 为主，是执行压力与规则压力 MC 的主入口。

## 数据模型

新增 MariaDB 表时，云端 Studio 功能写入 `cloud/data/cloud_platform.sql`；本地 Runtime 功能写入 `data/algo_trader.sql`。不得创建或写入任何 `mariadb_init.sql` / `public/mariadb_init.sql` 文件。

```sql
CREATE TABLE IF NOT EXISTS studio_monte_carlo_runs (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    analysis_id VARCHAR(191) NOT NULL,
    source_type VARCHAR(32) NOT NULL,
    source_run_id VARCHAR(191) NOT NULL,
    workflow_id VARCHAR(191) NULL,
    workflow_version INT NULL,
    status VARCHAR(64) NOT NULL,
    progress DOUBLE NOT NULL DEFAULT 0,
    seed BIGINT NOT NULL,
    iteration_count INT NOT NULL,
    request_json LONGTEXT NOT NULL,
    input_hash VARCHAR(128) NOT NULL,
    algorithm_version VARCHAR(64) NOT NULL,
    verdict VARCHAR(64) NULL,
    reliability_score DOUBLE NULL,
    error_message TEXT NULL,
    created_at DATETIME NOT NULL,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_mc_runs_analysis_id UNIQUE KEY (analysis_id),
    KEY idx_studio_mc_runs_source (source_type, source_run_id),
    KEY idx_studio_mc_runs_status (status),
    KEY idx_studio_mc_runs_created_at (created_at)
);

CREATE TABLE IF NOT EXISTS studio_monte_carlo_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    analysis_id VARCHAR(191) NOT NULL,
    report_json LONGTEXT NOT NULL,
    generated_at DATETIME NOT NULL,
    CONSTRAINT uq_studio_mc_reports_analysis_id UNIQUE KEY (analysis_id)
);
```

如果需要保留分布明细，可增加：

```sql
CREATE TABLE IF NOT EXISTS studio_monte_carlo_artifacts (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    analysis_id VARCHAR(191) NOT NULL,
    artifact_type VARCHAR(64) NOT NULL,
    payload_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL,
    KEY idx_studio_mc_artifacts_analysis (analysis_id, artifact_type)
);
```

## API 设计

统一入口：

```http
POST /strategy-studio/monte-carlo/analyses
GET  /strategy-studio/monte-carlo/analyses
GET  /strategy-studio/monte-carlo/analyses/{analysis_id}
GET  /strategy-studio/monte-carlo/analyses/{analysis_id}/report
POST /strategy-studio/monte-carlo/analyses/{analysis_id}/cancel
POST /strategy-studio/monte-carlo/analyses/{analysis_id}/rerun
```

创建请求：

```json
{
  "sourceType": "backtest",
  "sourceRunId": "bt_abc123",
  "profile": "deployment_readiness",
  "seed": 20260613,
  "iterationCount": 5000,
  "methods": [
    "trade_reshuffle",
    "trade_bootstrap",
    "daily_block_bootstrap",
    "cost_stress",
    "risk_of_ruin",
    "position_sizing",
    "intraday_stop_rules",
    "overfit_fragility"
  ],
  "constraints": {
    "maxRuinProbability": 0.01,
    "maxP95DrawdownPct": 0.2,
    "minTrades": 30,
    "targetTradesPerDay": 3
  },
  "stress": {
    "slippageTicks": [0, 1, 2, 4],
    "commissionMultipliers": [1, 1.5, 2],
    "latencyBars": [0, 1, 2],
    "fillFailureRates": [0, 0.02, 0.05, 0.1]
  },
  "positionSizing": {
    "candidateQuantities": [1, 2, 3, 4],
    "ruinEquityPct": 0.5,
    "maxDrawdownPct": 0.2
  }
}
```

Simulation 创建请求示例：

```json
{
  "sourceType": "simulation",
  "sourceRunId": "ssim_abc123",
  "profile": "execution_readiness",
  "seed": 20260613,
  "iterationCount": 3000,
  "methods": [
    "execution_stress",
    "risk_rule_stress",
    "parameter_fragility"
  ],
  "stress": {
    "slippageTicks": [0, 1, 2, 4],
    "fillFailureRates": [0, 0.02, 0.05],
    "latencySeconds": [0, 5, 30]
  }
}
```

## Report Contract

```json
{
  "analysisId": "mc_abc123",
  "source": {
    "type": "backtest",
    "runId": "bt_abc123",
    "workflowId": "wf_123",
    "workflowVersion": 12,
    "inputHash": "sha256..."
  },
  "config": {
    "seed": 20260613,
    "iterationCount": 5000,
    "algorithmVersion": "mc.v1"
  },
  "verdict": "paper_observe",
  "reliabilityScore": 0.72,
  "sampleQuality": {
    "status": "usable",
    "tradeCount": 132,
    "dailyReturnCount": 41,
    "warnings": []
  },
  "reliability": {
    "expectancyCi": [-8.2, 42.5],
    "sharpeCi": [0.4, 1.6],
    "profitFactorCi": [1.05, 1.85],
    "originalPnlPercentile": 0.78,
    "luckAssessment": "moderate_tailwind"
  },
  "drawdown": {
    "originalMaxDrawdownPct": 0.12,
    "p50MaxDrawdownPct": 0.1,
    "p90MaxDrawdownPct": 0.18,
    "p95MaxDrawdownPct": 0.22,
    "p99MaxDrawdownPct": 0.31
  },
  "riskOfRuin": {
    "currentQuantity": 2,
    "currentRuinProbability": 0.034,
    "recommendedQuantity": 1,
    "recommendedRuinProbability": 0.006
  },
  "costStress": {
    "status": "sensitive",
    "worstAcceptableScenario": {
      "slippageTicks": 2,
      "commissionMultiplier": 1.5,
      "fillFailureRate": 0.02
    }
  },
  "overfit": {
    "risk": "medium",
    "reason": "Best run is not clearly stable across neighboring windows."
  },
  "recommendations": [
    {
      "type": "position_sizing",
      "recommendationType": "verified_recommendation",
      "change": "Set defaultQuantity to 1 before paper observation.",
      "reason": "Current size exceeds p95 drawdown target in MC paths.",
      "patch": {
        "target": "execution.defaultQuantity",
        "value": 1
      }
    }
  ],
  "generatedAt": "2026-06-13T00:00:00Z"
}
```

## Backtest 横评表格字段

Backtest 横评表格需要增加 MC 产出的绩效相关字段，但不展示建议内容、patch、自然语言 reason，也不把 Simulation-only stress 字段混入绩效横评。字段应来自最新 completed MC analysis，且必须标明状态；没有 MC 结果时显示 `MC Pending` / `Not Run`，禁止前端用现有 report 临时计算替代。

建议在 `/strategy-studio/backtests/compare` 的 `StudioBacktestCompareEntry` 增加可选 `mc` 对象，前端横评表格可选择展开 MC 列组：

```json
{
  "runId": "bt_abc123",
  "totalPnl": 12450.0,
  "sharpeRatio": 1.2,
  "maxDrawdownPct": 0.12,
  "mc": {
    "status": "completed",
    "analysisId": "mc_abc123",
    "reliabilityScore": 0.72,
    "sampleStatus": "usable",
    "tradeCount": 132,
    "originalPnlPercentile": 0.78,
    "originalMaxDrawdownPercentile": 0.64,
    "expectancyCiLow": -8.2,
    "expectancyCiHigh": 42.5,
    "sharpeCiLow": 0.4,
    "sharpeCiHigh": 1.6,
    "profitFactorCiLow": 1.05,
    "profitFactorCiHigh": 1.85,
    "p50MaxDrawdownPct": 0.1,
    "p90MaxDrawdownPct": 0.18,
    "p95MaxDrawdownPct": 0.22,
    "p99MaxDrawdownPct": 0.31,
    "currentRuinProbability": 0.034,
    "costStressBreakEvenSlippageTicks": 2,
    "costStressWorstPnlPct": -0.08,
    "overfitRisk": "medium"
  }
}
```

默认显示列：

- `MC Status`
- `Reliability`
- `Sample`
- `PnL Percentile`
- `P95 DD`
- `Ruin Prob`
- `Expectancy CI`
- `Sharpe CI`
- `Cost Stress`
- `Overfit Risk`

可选展开列：

- `Original DD Percentile`
- `P90 DD`
- `P99 DD`
- `Profit Factor CI`
- `Break-even Slippage`
- `Worst Stress PnL %`

排序规则：

- 横评表格排序仍然由后端完成。当前系统禁止前端对分页表格做业务排序，因此 MC 列排序需要扩展 compare/list API 的排序参数，由后端在完整数据集上排序后返回。
- `MC Status` 的排序优先级建议为 `completed` > `blocked` > `failed` > `running` > `not_run`，绩效字段只对 `completed` run 参与数值排序。
- MC 字段缺失时不得按 0 排序，应按 null-last 或 null-first 的明确规则处理。

不进入横评表格的字段：

- `recommendations`
- `patch`
- `reason`
- `intradayStopRuleCandidates`
- `positionSizing.recommendedQuantity`
- `liveObservationVerdict`

这些内容只在单个 Backtest report 的 MC detail 中展示，避免横评表格承载策略修改建议。

## Recommendation 与 Patch 规则

### 仓位建议

自动 patch 条件：

- trade count >= 30。
- `recommendedQuantity < currentQuantity`。
- 推荐后 `ruinProbability` 和 `p95MaxDrawdownPct` 同时满足用户约束。

不自动增大仓位。增大仓位只能作为人工审查建议。

### 日内停机规则

自动 patch 条件：

- Backtest MC 找到规则能显著降低 tail drawdown。
- Simulation risk rule stress 验证该规则不会让有效信号低于最小样本阈值。
- patch 目标只能是 `runtimeSpecs.riskSpec` 或已有 Risk config section。

### 降低过度交易

自动 patch 条件：

- Simulation parameter sweep 已验证候选。
- 候选降低交易频率或 signal count，同时未显著降低 expectancy proxy、未显著增加 missed favorable move。

否则输出 `next_experiment`，提示继续跑参数候选。

### 止损止盈结构

自动 patch 条件：

- Backtest MAE/MFE、MC drawdown、Simulation EE replay 都支持该候选。
- 对 hard stop、take profit、trailing stop 的 patch 必须保留现有 EE V2 schema。

### 是否继续实盘观察

建议映射：

- `continue_observation`：MC reliability usable，p95 DD 可接受，ruin probability 低，Simulation execution stress 未阻断。
- `paper_only`：收益有边际但成本或 drawdown 敏感，需要继续 paper 观察。
- `stop_and_refactor`：样本不足、MC 后 expectancy CI 跨明显负值、破产概率高、成本压力后失效、参数高度脆弱。

## 前端设计

### 云端 Studio Backtests 页面

Backtests 页面需要同时覆盖单 run MC detail 和横评表格 MC 字段。

单 run detail：

- 在 completed run detail 中增加 `Monte Carlo` section。
- 按钮：`Run MC`、`Rerun`、`Cancel`。
- 展示 summary metrics：Reliability、Luck、P95 DD、Ruin、Recommended Qty、Verdict。
- 图表：Max DD distribution、Equity path fan chart、Cost stress heatmap。
- Recommendation 表格：type、status、change、reason、apply availability。
- `Run MC` 弹窗允许设置 seed、iterationCount、methods、成本压力矩阵、risk of ruin 阈值；提供 `Use default profile` 快捷项。
- section 顶部显示 `inputHash`、`algorithmVersion`、`seed`、`iterationCount`，方便复现。
- 样本不足或 artifact 缺失时显示阻断诊断和需要补跑的 Backtest/Batch，不展示伪指标。

横评表格：

- 在现有 compare table 增加 `MC` 列组，只展示绩效字段。
- 默认列为 `Reliability`、`PnL Percentile`、`P95 DD`、`Ruin Prob`、`Sharpe CI`、`Overfit Risk`。
- 提供 `Show MC columns` 开关和 `Run MC for selected completed runs` 批量动作。
- 批量动作只对 completed backtest run 可用；对 running/failed/cancelled run 禁用并通过 toast 告知。
- 表格中的 MC 状态 chip 使用 `completed / blocked / failed / running / not_run`，点击 chip 跳转到对应 MC detail。
- 表格排序、筛选、分页全部走后端 compare/list API，不在前端对当前页 MC 字段做排序。

### 云端 Studio Simulations 页面

- 在 report 中增加 `MC Stress` section。
- 重点展示 Execution Stress、Risk Rule Stress、Parameter Fragility。
- 如果 MC 由 Backtest 和 Simulation 合并生成，展示 source badges。
- `Run MC Stress` 放在 completed simulation report 操作区，默认 profile 为 `execution_readiness`。
- 展示 order-level stress matrix：slippage ticks、latency、fill failure rate、commission multiplier 对 fill probability、expected slippage、EV proxy、blocked/degraded count 的影响。
- 展示 Risk Rule Stress：每个候选规则的阻断信号数、减少 tail loss proxy、误伤比例、是否需要下一轮 replay。
- 展示 Parameter Fragility：candidateComparisons 的 MC sensitivity score、信号频率置信区间、execution cost sensitivity。
- Simulation 页面不展示 Backtest 型 PnL percentile、Sharpe CI、profit factor CI，除非 simulation report 明确包含可归因 PnL 序列。
- `Apply to Workflow Draft` 仍只接受 verified recommendation patch；MC Stress 的 warning 默认只是 review item。

### 本地 Simulation Service 页面

本地 Simulation Service 的前端入口在主程序 `/exit-engine`，现有页面已经包含 `概率仿真`、`Templates`、`Sim Runs`、`Counterfactual / Dry-Run / Audit`、`Feature Flags`。增加 MC 后建议新增一个 `Monte Carlo` tab，或在 `概率仿真` 与 `Sim Runs` 中增加 MC 子区块。

`概率仿真` 中：

- 在单次 asset-level estimate 结果旁增加 `Run MC Stress` 按钮。
- 输入项包含 iterationCount、seed、slippage ticks、latency seconds、fill failure rates、commission multiplier、quantity candidates。
- 输出只展示本地 simulation 语义的字段：P(loss) 分布、EV 分布、VaR/ES 分布、fill probability 分布、expected slippage 分布、exec plan 稳定性。
- 如果用户选择多个最近 sim runs，支持基于这些结果做 batch MC stress；缺少相同 symbol/side/quantity 维度时返回样本不一致 warning。

`Sim Runs` 中：

- 列表增加 `MC` 状态列：`not_run / running / completed / blocked / failed`。
- 选中 run 后展示 MC summary：`pLossP95`、`evP10`、`fillProbP10`、`slippageP95`、`executionFragility`、`stressVerdict`。
- 详情中显示 stress scenario table，按后端返回顺序展示，不在前端重排业务顺序。

`Counterfactual / Dry-Run / Audit` 中：

- 增加 `Run MC on filtered rows`，将当前后端筛选条件提交给 MC API，由后端基于完整筛选结果创建任务。
- 输出对比 dry-run 与真实执行/模拟执行的 stress gap，例如 `pLossDeltaP95`、`fillProbGapP10`、`slippageDeltaP95`。

本地页面不提供 Backtest 横评字段，不展示仓位增大建议；只允许显示降低风险或需要继续观察的执行建议。

交互规则：

- MC 创建、完成、失败用右上角 toast。
- 持续状态、样本不足、阻断原因显示在 MC section 内。
- 不在前端计算业务结论。

## 与现有能力的集成

### Backtest

当前 Backtest runner 已提供：

- `/strategy-studio/backtests/runs/{run_id}/trades`
- `/strategy-studio/backtests/runs/{run_id}/curves`
- `/strategy-studio/backtests/runs/{run_id}/report`
- `/strategy-studio/backtests/compare`

MC 应直接读取后端 runner/repository 的完整 trades 和 curves。不要依赖前端当前页的 trade slice，也不要用浏览器端排序后的片段。

Backtest 当前 runner 仍以本地文件 artifact 为主。MC MVP 可以先通过 runner API 读取，但云端长期应把 Backtest artifacts 迁到 MariaDB 或对象存储索引，否则跨实例部署和任务恢复会受限。

### Simulation

当前 Simulation 已有 MariaDB：

- `studio_simulation_runs`
- `studio_simulation_reports`
- `studio_simulation_signal_events`
- `studio_simulation_risk_events`
- `studio_simulation_exit_events`
- `studio_simulation_order_events`

MC 可直接读取事件表与 report。Simulation 的 MC 不应强行生成 PnL 分布，除非 run 里有明确的 PnL/EV 序列。

### 本地 Simulation Service

本地 `src/sim_service` 当前是资产级 Simulation Service，负责 `SimEstimateRequest`、`SimEstimateResponse`、simulation run 状态、模板和结果持久化。MC 接入方式：

- 使用 `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo` 的共享 engine 和 shared schemas。
- `src/sim_service/monte_carlo_inputs.py` 从 sim run detail、estimate result、template config、dry-run/counterfactual rows 中构造 `MonteCarloInputSet`。
- `src/sim_service/monte_carlo_api.py` 提供本地接口，例如：
  - `POST /sim/monte-carlo/analyses`
  - `GET /sim/monte-carlo/analyses`
  - `GET /sim/monte-carlo/analyses/{analysis_id}`
  - `GET /sim/monte-carlo/analyses/{analysis_id}/report`
  - `POST /sim/monte-carlo/analyses/{analysis_id}/cancel`
- 本地 sim_service 的 MC report 使用同一个 shared report envelope，但 `source.type` 为 `local_simulation`，并且只填充 execution/risk stress 相关 section。
- 如果本地 sim_service 未来把多次 estimate 组织成 portfolio/session 级结果，可以复用 Backtest 的 risk-of-ruin/position-sizing 算法；在此之前不得输出 Sharpe、profit factor、PnL percentile 等 Backtest 绩效字段。

### AI Evaluation

AI evaluation 可以消费 MC summary，但不能替代 MC 计算。建议把 MC report 中的 `sampleQuality`、`drawdown`、`riskOfRuin`、`costStress`、`overfit` 作为结构化输入，要求 AI 只解释和排序建议，不编造未计算指标。

## 开发计划

### Phase 0：共享 MC 内核与双服务契约

目标：先建立云端 Studio 与本地 Simulation Service 可共享的 MC 计算内核，避免后续两边各自实现一套口径。

任务：

1. 新增 `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo`：shared schemas、engine、inputs、metrics、recommendations。
2. 定义 `MonteCarloInputSet`：支持 trades、daily returns、equity curve、Studio Simulation events、本地 sim estimates。
3. 定义 shared report envelope：source、config、sampleQuality、distribution summaries、stress summaries、recommendations。
4. 建立算法版本号、seed、input hash、iterationCount 的统一规则。
5. 增加 shared 单元测试：deterministic seed、quantile、drawdown、sample gate、cost stress monotonic sanity。

验收：

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo` 不导入 FastAPI、repository、Strategy Studio、sim_service。
- Studio 与 sim_service 适配层可以用同一份 input/report schema。
- 同一 input + seed 在两个服务适配层下得到一致核心指标。

### Phase 1：Backtest MC MVP

目标：先解决回测可靠性、运气成分、真实回撤范围、破产概率、基础仓位建议。

任务：

1. 新增 Strategy Studio `monte_carlo_repository.py` 与 schema 初始化。
2. 新增 Strategy Studio `monte_carlo_api.py`：create/list/get/report/cancel/rerun。
3. 新增 Backtest artifact loader，读取完整 trades、curves、dailyPnl 和 report summary。
4. Backtest completed run 支持手动触发 MC。
5. Backtests 页面增加 MC summary 和 distributions。
6. Backtest 横评 compare entry 增加 MC 绩效字段。
7. 单元/集成测试覆盖样本不足、DD 分布、ruin 计算、仓位约束、横评字段为空值排序。

验收：

- 同一 seed 和同一 input hash 结果完全一致。
- 交易数不足时不输出仓位建议。
- 不读取前端分页 trade slice。
- 输出 P50/P90/P95/P99 max DD 与 current path percentile。
- 横评表格只展示 MC 绩效字段，不展示 recommendations/patch/reason。

### Phase 2：Cost Stress 与日内停机规则

目标：覆盖滑点、手续费、延迟、成交失败，以及 risk 配置建议。

任务：

1. Backtest trade-level cost stress。
2. 按纽约交易日/session 聚合 loss streak、daily loss、trade count。
3. 生成 stop-rule candidates。
4. 增加 recommendation patch contract，但默认不自动 apply。
5. 云端 Studio Backtests 页面增加 cost stress heatmap 和 intraday stop rule table。

验收：

- 不同 slippage/commission/fill failure 场景有独立 summary。
- 日内规则候选包含触发次数、阻断交易数、tail loss 改善、收益影响。
- Patch 只指向后端认可的 riskSpec/config path。

### Phase 3：Simulation MC Stress

目标：让云端 Studio Simulation 的 execution readiness 真正覆盖 execution stress、risk rule stress、parameter fragility。

任务：

1. 从 simulation repository 读取 order/risk/exit events。
2. 实现 execution stress：fill failure、latency、slippage、commission。
3. 实现 risk rule stress：候选日内停机规则 replay。
4. 实现 parameter fragility：基于 candidateComparisons 和事件级指标打分。
5. 云端 Studio Simulations 页面增加 MC Stress section。

验收：

- 缺少 order events 时返回 blocked，不生成 fake execution stress。
- risk rule stress 能解释每条规则阻断了哪些类型事件。
- 不把 Simulation MC 输出伪装成 Backtest PnL 预测。

### Phase 3.5：本地 Simulation Service MC Stress

目标：把共享 MC 内核接入本地 `src/sim_service` 和主程序 `/exit-engine` 页面，覆盖资产级执行压力测试。

任务：

1. 新增 `src/sim_service/monte_carlo_repository.py`、`monte_carlo_api.py`、`monte_carlo_inputs.py`。
2. 增加 `/sim/monte-carlo/analyses*` API。
3. 从 `sim_run_id`、recent sim runs、counterfactual/dry-run filtered rows 构造本地 MC input。
4. 前端 `ExitSimulationWorkflowsPage` 增加 `Monte Carlo` tab 或在 `概率仿真` / `Sim Runs` 中增加 MC 子区块。
5. 展示 P(loss)、EV、VaR/ES、fill probability、expected slippage、exec plan stability 的分布与压力矩阵。

验收：

- 本地 sim_service MC 使用 `packages/ati-shared-sdk/src/ati_shared_sdk/common/monte_carlo`，不复制算法。
- 没有 PnL/EV 时间序列时不输出 Backtest 型绩效字段。
- 对当前筛选条件运行 MC 时，由后端基于完整筛选结果创建任务，前端不对当前页片段做业务聚合。

### Phase 4：Batch / Overfit Analysis

目标：检查参数过拟合，支持是否适合继续实盘观察的综合结论。

任务：

1. 支持以多个 Backtest run 或 batch id 创建 MC analysis。
2. 实现 rolling window / OOS / parameter plateau 检查。
3. 合并 Backtest MC 与 Simulation MC verdict。
4. 更新 AI evaluation 输入，让 AI 解释 MC + Simulation + Backtest 的结构化结果。

验收：

- 单点最优但邻域不稳定时输出 high overfit risk。
- 没有 batch/window 输入时只输出 `next_experiment`，不臆测 overfit。
- 综合 verdict 可追溯到具体 MC 和 Simulation evidence。

### Phase 5：自动触发与工作流集成

目标：把 MC 变成完成后质量门禁。

任务：

1. Backtest create request 增加 `postRunAnalyses.monteCarlo`。
2. Simulation create request 增加 `postRunAnalyses.monteCarloStress`。
3. completed run 自动排队 MC analysis。
4. Recommendation patch 合并到 workflow draft 的人工审核流程。
5. 增加 run list badge：`MC ready`、`MC warning`、`MC blocked`。

验收：

- 自动触发失败不影响原 Backtest/Simulation run 完成状态。
- MC failure 有独立错误状态和日志。
- 用户可以 rerun MC 而无需 rerun 原始 Backtest/Simulation。

## 测试计划

后端单元测试：

- deterministic seed。
- trade reshuffle DD percentile。
- bootstrap confidence interval。
- risk of ruin threshold。
- position sizing 不自动放大仓位。
- sample insufficient blocked。
- cost stress monotonic sanity：成本上升不应改善成本调整后 PnL。
- NY trading day grouping。

后端集成测试：

- completed backtest run -> create MC -> report ready。
- completed simulation run with order events -> execution stress report ready。
- missing artifacts -> blocked。
- cancel/rerun。

前端测试：

- completed run 展示 MC 按钮。
- running/failed/blocked 状态显示。
- sample insufficient 显示阻断原因。
- recommendation patch 只在 `applicable=true` 时可点击。

## 风险与开放问题

- Backtest artifacts 当前主要在本地文件，云端多实例部署下需要 MariaDB 或对象存储 artifact 索引。
- 交易样本太少时 MC 容易给出过度精确的假象，必须强制样本质量门禁。
- Simulation 事件不等同于真实 PnL；没有 PnL/EV 序列时只能做 execution/risk stress，不能输出收益 MC。
- 延迟和成交失败模型必须明确写入报告，不能默认为真实市场微结构模拟。
- 参数过拟合分析需要 batch/window 输入；单个 run 只能给出 fragility warning，不能证明不过拟合。

## 推荐优先级

最优先做 Phase 1 和 Phase 2，因为它们直接利用 Backtest 已有 trades/equity artifacts，能最快回答“回测是否可靠、最大回撤真实范围、破产概率、仓位和日内停机规则”。

随后做 Phase 3，把 Simulation 现有 Risk/EE/Order/event 表转化为 execution stress 和 risk rule stress。最后再做 Batch/Overfit 与自动质量门禁，避免在样本和 artifact 还不稳定时提前给出过强结论。
