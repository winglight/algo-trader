# SPEC Runtime Reports 独立页面设计

## 1. 背景

当前 `/spec-runtime` 页面中的 `Reports` 标签页以单个 deployment 为中心展示报告，页面状态依赖 Runtime 标签页中的选中对象，数据结构也偏向单 deployment 的 evaluation list。这个设计无法承载周期性绩效报告的真实需求：

1. 报告应是独立工作台，不应依附 `/spec-runtime` 的运行管理页面。
2. 报告应以周期内的整体 SPEC paper trading 绩效为主，而不是按策略分别生成多份孤立报告。
3. LLM 应负责最终评价和改进建议，本地后端应先完成确定性的绩效计算、周期对比和策略横评。
4. 报告格式必须固定，方便日报、周报、月报之间做同比、环比和历史追踪。

因此新增独立页面 `/reports`，作为 SPEC Runtime 周期绩效报告入口。原 `/spec-runtime` 的 `Reports` 标签页需要直接删除，不保留旧入口或跳转占位。

## 2. 目标

### 2.1 页面目标

`/reports` 是完整独立页面：

1. 页面自身完成周期选择、范围选择、报告生成、历史报告切换和报告详情查看。
2. 页面不依赖 `/spec-runtime` 当前选中的 deployment。
3. 默认作用域是所有运行中的 SPEC deployment。
4. 支持按 `daily`、`weekly`、`monthly` 查看和生成报告。
5. 报告内包含总体绩效和每个策略的单独绩效，但报告本身不是按策略单独生成。

### 2.2 分析目标

报告生成流程：

1. 后端读取周期内的 SPEC paper trading 订单、成交、PnL 和运行元数据。
2. 后端完成本地基础绩效分析。
3. 后端根据周期类型完成固定格式的周期对比。
4. 后端把结构化分析结果交给 LLM。
5. LLM 输出策略表现优缺点、风险提示、改进方向和是否继续观察。
6. 后端保存完整报告。
7. 前端展示报告，不在浏览器端做业务计算。

### 2.3 非目标

1. 不在前端计算绩效指标。
2. 不在前端对业务数据做排序或分页假排序。
3. 不通过前端轮询刷新报告状态。
4. 不在 LLM 中重新计算 PnL、胜率、回撤等确定性指标。
5. 不让 LLM 自动修改、暂停、删除或发布策略。

## 3. 页面路由与导航

新增主程序前端路由：

```text
/reports
```

导航建议：

1. 左侧导航新增 `Reports`。
2. `/spec-runtime` 中原 `Reports` 标签页直接删除。
3. 不在 `/spec-runtime` 中保留 Reports 空状态、跳转按钮或兼容入口。

页面名称建议：

```text
SPEC Runtime Reports
```

## 4. 周期语义

所有交易相关周期按 `America/New_York` 解释，持久化和接口返回保持 UTC 语义。

### 4.1 Daily

日报覆盖上一个已完成交易日。

重点：

1. 汇总当天整体绩效。
2. 与上一个有交易的交易日对比。
3. 标出主要贡献策略和主要拖累策略。
4. 样本不足时以 `observe` 为主，不做激进结论。

### 4.2 Weekly

周报覆盖上一个已完成自然交易周，默认周一至周五。

重点：

1. 汇总整周整体绩效。
2. 拆分每天绩效。
3. 分析每天之间的环比变化。
4. 与上一周做同比或环比对比。
5. 标出策略在本周不同交易日的稳定性。

### 4.3 Monthly

月报覆盖上一个已完成自然月。

重点：

1. 汇总整月整体绩效。
2. 拆分每周和每个交易日。
3. 做更完整的策略横评。
4. 分析策略贡献度、稳定性、风险暴露、回撤集中度。
5. 给出是否继续观察、优化、暂停或淘汰的建议。

## 5. 无交易数据处理

周期内没有交易数据时，后端必须自动跳过：

1. 不调用 LLM。
2. 不生成 completed 报告。
3. 可记录轻量 skip event，但不保存伪绩效报告。
4. 接口返回 `status=skipped` 和明确原因。

示例：

```json
{
  "status": "skipped",
  "dataStatus": "no_trades",
  "skipReason": "No SPEC paper trades in the selected period.",
  "periodType": "daily",
  "period": {
    "timezone": "America/New_York",
    "periodStart": "2026-06-09T04:00:00Z",
    "periodEnd": "2026-06-10T04:00:00Z",
    "label": "2026-06-09"
  }
}
```

前端展示：

```text
No trades in this period. Report skipped.
```

## 6. 后端 API 设计

新增聚合报告 API。旧的 `/spec/runtime/evaluation/reports*` 可保留给兼容，但 `/reports` 页面不再依赖旧接口。

### 6.1 生成报告

```text
POST /spec/runtime/reports/generate
```

请求：

```json
{
  "periodType": "daily",
  "periodStart": null,
  "periodEnd": null,
  "includeLlm": false,
  "scope": {
    "deploymentIds": [],
    "packageIds": [],
    "statuses": ["running"]
  }
}
```

说明：

1. `periodStart` 和 `periodEnd` 为空时，后端解析上一个已完成周期。
2. `scope.deploymentIds` 为空表示全部符合条件的 deployment。
3. 报告生成始终只执行本地分析，不自动调用 LLM。`includeLlm` 仅为旧客户端兼容字段，传入 `true` 也不会触发 LLM。
4. 若无交易，返回 `skipped`。

响应：

```json
{
  "reportId": "spec_report_01H...",
  "periodType": "daily",
  "period": {},
  "status": "completed",
  "dataStatus": "has_trades",
  "overall": {},
  "strategies": [],
  "comparison": {},
  "localAnalysis": {},
  "llmEvaluation": {},
  "createdAt": "2026-06-10T01:30:00Z"
}
```

### 6.2 列出报告

```text
GET /spec/runtime/reports?period_type=daily&limit=50
```

响应：

```json
{
  "items": [
    {
      "reportId": "spec_report_01H...",
      "periodType": "daily",
      "periodLabel": "2026-06-09",
      "status": "completed",
      "dataStatus": "has_trades",
      "tradeCount": 42,
      "strategyCount": 5,
      "netPnl": 128.5,
      "llmStatus": "evaluated",
      "finalRecommendation": "observe",
      "createdAt": "2026-06-10T01:30:00Z"
    }
  ],
  "total": 1
}
```

### 6.3 获取报告详情

```text
GET /spec/runtime/reports/{report_id}
```

返回完整 report JSON。

### 6.4 预览周期数据

```text
GET /spec/runtime/reports/preview?period_type=daily&period_start=...&period_end=...
```

用途：

1. 生成前查看周期内是否有交易。
2. 展示可生成报告的数据范围。
3. 不保存报告，不调用 LLM。

响应：

```json
{
  "periodType": "daily",
  "period": {},
  "dataStatus": "has_trades",
  "tradeCount": 42,
  "strategyCount": 5,
  "availableDeploymentIds": [12, 15, 18]
}
```

## 7. 报告固定 Schema

完整报告必须保持稳定主结构。

```json
{
  "reportId": "spec_report_01H...",
  "schemaVersion": "spec-runtime-report-v1",
  "periodType": "daily",
  "period": {
    "timezone": "America/New_York",
    "periodStart": "2026-06-09T04:00:00Z",
    "periodEnd": "2026-06-10T04:00:00Z",
    "label": "2026-06-09",
    "tradingDates": ["2026-06-09"]
  },
  "status": "completed",
  "dataStatus": "has_trades",
  "scope": {
    "deploymentIds": [12, 15],
    "packageIds": ["pkg_a", "pkg_b"],
    "statuses": ["running"]
  },
  "overall": {},
  "strategies": [],
  "comparison": {},
  "localAnalysis": {},
  "llmEvaluation": {},
  "appendix": {},
  "createdAt": "2026-06-10T01:30:00Z"
}
```

### 7.1 Overall

```json
{
  "tradeCount": 42,
  "activeStrategyCount": 5,
  "tradedStrategyCount": 3,
  "netPnl": 128.5,
  "realizedPnl": 120.1,
  "unrealizedPnl": 8.4,
  "commission": 12.3,
  "grossProfit": 280.0,
  "grossLoss": -151.5,
  "winRate": 0.5714,
  "profitFactor": 1.85,
  "expectancy": 3.06,
  "averageWin": 18.6,
  "averageLoss": -11.2,
  "maxDrawdown": -64.2,
  "largestWin": 52.1,
  "largestLoss": -38.4,
  "riskRewardRatio": 1.66
}
```

### 7.2 Strategies

```json
{
  "deploymentId": 12,
  "packageId": "pkg_x",
  "versionId": "v1",
  "strategyName": "MNQ Breakout",
  "symbol": "MNQ",
  "tradeCount": 18,
  "netPnl": 84.2,
  "realizedPnl": 84.2,
  "commission": 5.3,
  "winRate": 0.61,
  "profitFactor": 2.1,
  "maxDrawdown": -28.5,
  "expectancy": 4.67,
  "contributionPct": 0.655,
  "rank": 1,
  "localRating": "strong",
  "warnings": ["drawdown_cluster"]
}
```

### 7.3 Comparison

`comparison` 保持同一结构，但不同周期填充不同深度。

```json
{
  "previousPeriod": {
    "reportId": "spec_report_prev",
    "periodLabel": "2026-06-08",
    "netPnlDelta": 42.1,
    "tradeCountDelta": -3,
    "winRateDelta": 0.08,
    "profitFactorDelta": 0.24,
    "maxDrawdownDelta": -12.5
  },
  "dailyBreakdown": [
    {
      "date": "2026-06-09",
      "tradeCount": 12,
      "netPnl": 35.2,
      "winningStrategyCount": 2,
      "losingStrategyCount": 1
    }
  ],
  "weeklyBreakdown": [],
  "strategyRanking": {
    "topContributors": [],
    "bottomContributors": [],
    "mostStable": [],
    "highestDrawdown": []
  }
}
```

### 7.4 Local Analysis

本地分析只给确定性结论和规则触发，不生成自然语言长文。

```json
{
  "rating": "mixed",
  "findings": [
    {
      "severity": "info",
      "code": "positive_net_pnl",
      "message": "Net PnL is positive for the selected period."
    }
  ],
  "riskWarnings": [
    {
      "severity": "warning",
      "code": "drawdown_cluster",
      "message": "Losses are concentrated in one trading session."
    }
  ],
  "sampleQuality": {
    "tradeCount": 42,
    "minTradeThreshold": 30,
    "status": "sufficient"
  }
}
```

### 7.5 LLM Evaluation

LLM Evaluation 只能通过报告页的 `Evaluate with LLM` 按钮或对应显式 API 触发。定时生成、手动生成和报告持久化流程均不得自动调用 LLM。

```json
{
  "status": "evaluated",
  "llmLogId": "be5c...",
  "summary": "The portfolio was profitable but uneven across strategies.",
  "strengths": [],
  "weaknesses": [],
  "riskWarnings": [],
  "strategyComments": [
    {
      "deploymentId": 12,
      "strategyName": "MNQ Breakout",
      "assessment": "Strong contributor with acceptable drawdown.",
      "recommendation": "keep"
    }
  ],
  "actionPlan": [
    {
      "priority": "medium",
      "action": "Continue observing NQ mean reversion for another week.",
      "reason": "Sample size is still limited."
    }
  ],
  "finalRecommendation": "observe",
  "confidenceScore": 0.72,
  "error": null
}
```

允许的 `recommendation`：

```text
keep
observe
optimize
pause
retire
```

含义：

1. `keep`：表现稳定，可继续运行。
2. `observe`：不改动，继续观察。
3. `optimize`：需要调参、回测或修正策略逻辑。
4. `pause`：建议暂停 paper deployment，先排查风险。
5. `retire`：建议淘汰候选策略，除非发现数据或执行缺陷。

## 8. LLM 设计

LLM 输入必须是后端生成的结构化摘要，禁止把大量原始订单无控制地塞给 LLM。

输入变量：

```json
{
  "periodType": "weekly",
  "period": {},
  "overall": {},
  "strategies": [],
  "comparison": {},
  "localAnalysis": {},
  "outputSchema": "SpecRuntimeReportLlmEvaluationV1"
}
```

LLM 任务：

1. 分析策略表现的优点。
2. 分析策略表现的缺点。
3. 识别风险和不确定性。
4. 给出改进方向。
5. 明确哪些策略不需要改动、哪些策略继续观察。
6. 输出固定 JSON schema。

LLM 不做：

1. 不重新计算 PnL。
2. 不覆盖本地指标。
3. 不直接改变系统状态。
4. 不给出无法追溯到输入数据的结论。

## 9. 数据库设计

新增聚合报告表：

```sql
CREATE TABLE IF NOT EXISTS spec_runtime_period_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    report_id VARCHAR(191) NOT NULL,
    schema_version VARCHAR(64) NOT NULL,
    period_type VARCHAR(32) NOT NULL,
    period_start DATETIME NOT NULL,
    period_end DATETIME NOT NULL,
    timezone VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL,
    data_status VARCHAR(32) NOT NULL,
    trade_count INT NOT NULL DEFAULT 0,
    strategy_count INT NOT NULL DEFAULT 0,
    net_pnl DOUBLE NOT NULL DEFAULT 0,
    final_recommendation VARCHAR(64) NULL,
    llm_status VARCHAR(64) NULL,
    llm_log_id VARCHAR(191) NULL,
    report_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_period_reports_report_id UNIQUE KEY (report_id),
    KEY idx_spec_runtime_period_reports_period (period_type, period_start, period_end),
    KEY idx_spec_runtime_period_reports_created_at (created_at),
    KEY idx_spec_runtime_period_reports_status (status, data_status)
);
```

SQL 文件同步边界：

1. `data/algo_trader.sql`：必须包含该本地 Runtime 表。
2. `cloud/data/cloud_platform.sql`：不包含该本地运行表，除非后续云平台也实现同名功能。

## 10. 前端页面设计

### 10.1 页面结构

页面整体：

```text
SPEC Runtime Reports
Daily / Weekly / Monthly paper performance reports with local analysis and LLM review.

[Daily] [Weekly] [Monthly]    [Period picker] [Scope] [Generate] [Generate with LLM]
```

主体：

```text
┌────────────────────────────────────────────────────────────────┐
│ Report Header                                                   │
│ daily · 2026-06-09 · America/New_York · completed · evaluated   │
└────────────────────────────────────────────────────────────────┘

┌──────────┬──────────┬──────────┬──────────┬──────────┬──────────┐
│ Net PnL  │ Trades   │ Win Rate │ PF       │ Max DD   │ Strategies│
└──────────┴──────────┴──────────┴──────────┴──────────┴──────────┘

┌──────────────────────────────┬─────────────────────────────────┐
│ Period Comparison             │ LLM Evaluation                   │
│ vs previous day/week/month    │ recommendation, summary, risks   │
└──────────────────────────────┴─────────────────────────────────┘

┌────────────────────────────────────────────────────────────────┐
│ Strategy Breakdown                                              │
│ Strategy | Symbol | Trades | PnL | Win Rate | PF | DD | Rating  │
└────────────────────────────────────────────────────────────────┘

┌──────────────────────────────┬─────────────────────────────────┐
│ Daily / Weekly Breakdown      │ Local Findings / Risk Signals    │
└──────────────────────────────┴─────────────────────────────────┘

┌────────────────────────────────────────────────────────────────┐
│ Report History                                                  │
└────────────────────────────────────────────────────────────────┘
```

### 10.2 顶部控件

1. 周期 segmented control：`Daily`、`Weekly`、`Monthly`。
2. 周期选择器：
   - Daily：交易日选择。
   - Weekly：周选择。
   - Monthly：月份选择。
3. Scope 菜单：
   - 默认 `All running SPEC deployments`。
   - 可后续扩展按 symbol、package、deployment 筛选。
4. 操作按钮：
   - `Generate`
   - `Generate with LLM`
   - `Refresh reports`

短暂结果提示使用右上角 toast。

### 10.3 空状态

无报告：

```text
No reports generated for this period yet.
```

无交易跳过：

```text
No trades in this period. Report skipped.
```

LLM 失败：

```text
Local report generated. LLM evaluation failed.
```

LLM 失败不影响本地报告展示。

### 10.4 表格

策略表默认由后端按 `rank` 返回。

如果后续需要排序，使用后端参数：

```text
GET /spec/runtime/reports/{report_id}?sort=netPnl&direction=desc
```

前端禁止对业务数据做当前页假排序。

## 11. 后端实现计划

### Phase 1：Schema 和持久化

1. 新增聚合报告 Pydantic schemas。
2. 新增 `spec_runtime_period_reports` repository 方法。
3. 同步 SQL 初始化文件。
4. 保留旧 `runtime_evaluation_*`，避免破坏现有接口。

### Phase 2：本地绩效聚合

1. 新增聚合 report service。
2. 支持解析 daily / weekly / monthly 周期。
3. 拉取周期内所有符合 scope 的 SPEC deployment performance。
4. 计算 overall、strategies、comparison、localAnalysis。
5. 实现无交易 skip。

### Phase 3：LLM 评估

1. 新增 LLM module，例如 `strategy_spec_runtime_period_report_v1`。
2. 固定 LLM 输入和输出 schema。
3. 保存 `llmStatus`、`llmLogId`、错误信息。
4. LLM 失败时保留本地报告。

### Phase 4：API

1. 新增 generate/list/detail/preview API。
2. 增加参数校验。
3. 增加错误语义：
   - 400：非法周期。
   - 409：evaluation disabled。
   - 200 skipped：周期内无交易。
4. 增加后端测试。

## 12. 前端实现计划

### Phase 1：路由和服务

1. 新增 `/reports` 路由。
2. 新增 `frontend/src/services/specReportsApi.ts` 或扩展 `specApi.ts`。
3. 新增 TypeScript 类型。
4. 左侧导航加入 `Reports`。

### Phase 2：页面骨架

1. 新增 `SpecReportsPage.tsx`。
2. 实现顶部周期和操作区。
3. 实现报告历史列表。
4. 实现报告详情加载。

### Phase 3：报告展示

1. 实现 KPI cards。
2. 实现周期对比区块。
3. 实现 LLM Evaluation 区块。
4. 实现 Strategy Breakdown 表。
5. 实现 Local Findings / Risk Signals。
6. 实现 daily / weekly / monthly breakdown。

### Phase 4：旧入口删除

1. `/spec-runtime` 直接删除 Reports 标签按钮和对应渲染分支。
2. 报表相关 settings 移入 `/reports` 页面。
3. `/spec-runtime` 只保留 deployment baseline 等运行管理能力。

### Phase 5：验证

1. 前端 typecheck。
2. 页面空状态验证。
3. 生成成功 toast。
4. LLM 失败状态验证。
5. 浏览器检查桌面和移动宽度布局。

## 13. 测试计划

### 13.1 后端测试

1. daily 周期解析使用纽约时区。
2. weekly 周期解析使用上一个完整交易周。
3. monthly 周期解析使用上一个完整自然月。
4. 无交易周期返回 skipped，且不调用 LLM。
5. 有交易周期生成 completed report。
6. overall 指标计算正确。
7. strategies 贡献度和 rank 正确。
8. daily 对比上一有交易日。
9. weekly 包含 dailyBreakdown。
10. monthly 包含 strategyRanking。
11. LLM 成功写入 evaluation。
12. LLM 失败保留本地报告。

### 13.2 前端测试

1. `/reports` 页面可独立打开。
2. 初始加载最近报告。
3. 切换 daily / weekly / monthly 不依赖 `/spec-runtime`。
4. 生成报告按钮调用正确 API。
5. skipped 返回展示空状态。
6. completed 返回展示 KPI、策略表、LLM 区块。
7. 操作反馈使用 toast。

## 14. 验收标准

1. 用户可直接访问 `/reports` 完成报告查看和生成。
2. `/reports` 不依赖 `/spec-runtime` 的选中 deployment。
3. 周期内无交易时自动跳过，且不调用 LLM。
4. 每份 completed 报告包含总体绩效和每个策略的绩效。
5. daily / weekly / monthly 使用同一固定 schema。
6. daily 报告包含上一个交易日对比。
7. weekly 报告包含每日拆分和周对比。
8. monthly 报告包含策略横评。
9. LLM 输出固定 schema，包含优点、缺点、风险、策略级建议和最终建议。
10. 前端只展示后端返回结果，不做业务含义计算或假排序。

## 15. 推荐落地顺序

推荐先后端后前端：

1. 先实现 report schema、repository、service 和 API。
2. 用后端测试锁定周期、无交易 skip 和指标计算。
3. 再实现 `/reports` 页面。
4. 最后删除 `/spec-runtime` 的旧 Reports 标签页。

这样可以先把报表数据契约固定下来，避免前端先行后再被后端结构推翻。
