# Strategy Studio Upgrade4 详细设计方案与开发计划

开发进度记录：`docs/strategy_studio/strategy_studio_upgrade4_progress.md`

## 1. 文档目标

本文基于 `docs/strategy_studio/strategy_studio_upgrade4.md` 与当前代码实现，给出“策略研发自动化流程”的可开发设计方案。

目标读者是后续开发人员。本文需要回答：

1. 新增能力放在哪些后端模块、前端页面和数据库表中。
2. 如何与当前 `Strategy Studio` 的 Preset、Workflow、Backtest、Release/SPEC 包流程衔接。
3. 如何与本地新的 `strategy_spec_service` / SPEC Runtime 已有 runtime / performance 能力衔接。
4. 哪些步骤自动执行，哪些步骤必须人工触发。
5. 每个阶段如何开发、验证和上线。

本文只生成设计与开发计划，不开始业务代码开发。

---

## 2. 当前代码基线

### 2.1 云端 Studio 当前能力

当前 `Strategy Studio` 后端集中在：

```text
cloud/backend/src/strategy_studio_service/
  api.py
  application.py
  repository.py
  schemas.py
  service.py
  workflow_engine.py
  backtest_api.py
  backtest_runner.py
  backtest_schemas.py
```

已有能力：

1. Workflows / Workflow / Preset 管理。
2. Workflow 校验、运行和节点调试。
3. SPEC V2 运行契约生成与发布包管理。
4. Studio Backtest Runner：
   - `POST /strategy-studio/backtests/runs`
   - `GET /strategy-studio/backtests/runs`
   - `GET /strategy-studio/backtests/runs/{run_id}/report`
   - `GET /strategy-studio/backtests/runs/{run_id}/stream`
   - `POST /strategy-studio/backtests/compare`
   - batch preview / create。
5. `frontend-studio` 已有工作台与 Backtests 页面：
   - `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx`
   - `cloud/frontend-studio/src/pages/StudioBacktestsPage.tsx`
   - `cloud/frontend-studio/src/services/studioApi.ts`

### 2.2 本地 SPEC Runtime 当前能力

本地导入并运行 Studio 导出的 SPEC 策略时，运行环境不是旧的 `src/strategy` 策略服务，而是新的 `strategy_spec_service`。当前 SPEC Runtime 侧集中在：

```text
src/strategy_spec_service/
  api.py
  application.py
  config.py
  repository.py
  schemas.py
  service.py

src/server/routes/strategy_spec.py
```

已有能力：

1. SPEC 包导入与版本管理：
   - `POST /spec/packages/import`
   - `GET /spec/packages`
   - `GET /spec/packages/{package_id}`
   - `GET /spec/versions/{version_id}/bundle`
2. Cloud Workflow 导入：
   - `GET /spec/cloud/workflows`
   - `POST /spec/cloud/workflows/import`
3. Deployment 创建、启动、停止和更新：
   - `POST /spec/deployments`
   - `GET /spec/deployments`
   - `GET /spec/deployments/{deployment_id}/detail`
   - `POST /spec/deployments/{deployment_id}/start`
   - `POST /spec/deployments/{deployment_id}/stop`
4. SPEC Runtime 事件与摘要：
   - `GET /spec/runtime/events`
   - `GET /spec/runtime/summary`
   - `GET /spec/deployments/{deployment_id}/runtime-log-groups`
5. SPEC Runtime 绩效：
   - `GET /spec/performance/summary`
   - `GET /spec/performance/deployments`
   - `GET /spec/packages/{package_id}/performance`
   - `GET /spec/deployments/{deployment_id}/performance`

因此本文后续所有本地 SPEC Runtime 新增能力均落在 `src/strategy_spec_service` 与 `/spec/*` API 下，不在旧 `src/strategy` 服务中新增实现。

### 2.3 LLM 当前能力

统一 LLM 能力在：

```text
packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py
```

已有能力：

1. Provider 配置与 Prompt Template 存储。
2. `LlmService.run(module, variables, template_id)` 执行模板化调用。
3. LLM 请求日志。
4. 默认模板已包含 Strategy Studio Preset / Workflow 生成与修订相关模块。

Upgrade4 应复用 `packages/ati-shared-sdk/src/ati_shared_sdk/llm`，新增 prompt module，不单独实现新的 LLM 客户端。

---

## 3. 总体设计结论

Upgrade4 新增两个自动化子系统：

```text
Cloud Studio Research Automation
  - Strategy Ideas 采集
  - 去重
  - LLM 总结与初评
  - Research Inbox
  - 回测结果 LLM 评估

Local Paper Performance Automation
  - SPEC Deployment / Paper 运行绩效快照落库
  - Backtest vs Paper 偏差分析
  - 日报 / 周报 / 月报
  - LLM 绩效解释
  - 策略处理建议
```

二者通过人工导出的 SPEC 包和本地导入流程衔接，不做云端到本地的自动部署。

核心原则：

1. 不重写现有 Preset / Workflow / Backtest / Import / Runtime 流程。
2. 不允许前端实现业务判断；评分、去重、报告、建议由后端生成。
3. 不做静默 fallback；数据源、LLM、外部平台连接不可用时返回明确错误或任务失败状态。
4. 自动化只发生在单个阶段内部；跨阶段推进必须由用户点击。
5. 云端 Studio 不直接调用本地 orders / risk / strategy-spec / market_data 服务。
6. 本地 SPEC Runtime 绩效系统不自动从云端拉取策略，也不自动暂停、淘汰或修改 deployment。
7. Strategy Ideas 必须支持用户手工录入，手工录入与外部采集源走同一套去重、LLM 总结、初评和 Inbox 流程。

---

## 4. 新增后端模块设计

### 4.1 Cloud Studio Research Automation

新增模块建议：

```text
cloud/backend/src/strategy_studio_service/research_schemas.py
cloud/backend/src/strategy_studio_service/research_repository.py
cloud/backend/src/strategy_studio_service/research_collectors.py
cloud/backend/src/strategy_studio_service/research_dedup.py
cloud/backend/src/strategy_studio_service/research_llm.py
cloud/backend/src/strategy_studio_service/research_service.py
cloud/backend/src/strategy_studio_service/research_scheduler.py
cloud/backend/src/strategy_studio_service/research_api.py
```

职责拆分：

```text
research_schemas.py
  Pydantic request/response/domain schema。

research_repository.py
  strategy idea、source、evaluation、user action、report 的持久化。

research_collectors.py
  Reddit / YouTube / TradingView / GitHub / manual entry / upload 的采集适配器接口。

research_dedup.py
  URL、标题、正文摘要、source fingerprint 去重。

research_llm.py
  Strategy Idea 总结、初评、回测评估 LLM 编排。

research_service.py
  用例层：创建采集任务、处理采集结果、Inbox 查询、用户动作、回测评估。

research_scheduler.py
  定时采集和定时处理 collected idea。

research_api.py
  REST API。
```

`application.py` 需要注册：

```text
app.state.strategy_studio_research_service
app.state.strategy_studio_research_scheduler
include_router(research_router, prefix=settings.api_prefix)
```

### 4.2 Local SPEC Runtime Performance Automation

新增模块建议：

```text
src/strategy_spec_service/runtime_evaluation_schemas.py
src/strategy_spec_service/runtime_evaluation_repository.py
src/strategy_spec_service/runtime_evaluation_service.py
src/strategy_spec_service/runtime_evaluation_scheduler.py
src/strategy_spec_service/runtime_drift.py
src/strategy_spec_service/runtime_reports.py
src/strategy_spec_service/runtime_llm.py
```

职责拆分：

```text
runtime_evaluation_schemas.py
  SPEC deployment report、drift、recommendation、settings 的 Pydantic schema。

runtime_evaluation_repository.py
  本地 SPEC Runtime 绩效日报、报告、LLM 评估、回测基准引用和配置持久化。

runtime_evaluation_service.py
  聚合 StrategySpecService 现有 deployment performance、runtime events、orders projection、risk/EE events，生成报告。

runtime_evaluation_scheduler.py
  每日/每周/每月定时任务。

runtime_drift.py
  Backtest vs Paper 指标偏差分类。

runtime_reports.py
  日报、周报、月报生成。

runtime_llm.py
  本地 SPEC Runtime 绩效解释 LLM 编排。
```

`src/strategy_spec_service/api.py` 新增本地服务接口；`src/server/routes/strategy_spec.py` 只做代理/聚合，不放业务逻辑。

### 4.3 Settings / 参数管理模块

云端 Studio 新增：

```text
cloud/backend/src/strategy_studio_service/research_settings.py
cloud/backend/src/strategy_studio_service/research_settings_repository.py
```

本地 SPEC Runtime 新增：

```text
src/strategy_spec_service/runtime_settings.py
src/strategy_spec_service/runtime_settings_repository.py
```

设置必须后端持久化，前端只负责编辑与展示。配置来源优先级：

```text
数据库 settings
  > 服务环境变量默认值
  > 代码内保守默认值
```

不允许前端将阈值、采集源开关、LLM 开关、报告周期等业务参数写死。

---

## 5. 数据库设计

### 5.1 SQL 文件边界

新增表必须遵守现有 MariaDB 边界：

1. `data/algo_trader.sql`：本地交易系统 schema，包含本地 Runtime 表。
2. `cloud/data/cloud_platform.sql`：云平台 schema，包含云端 Studio Research 表，不包含本地 SPEC Runtime 运行绩效表。

### 5.2 云端 Studio Research 表

云端 Studio Research 表新增到 `cloud/data/cloud_platform.sql`：

```sql
CREATE TABLE IF NOT EXISTS studio_strategy_sources (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    source_id VARCHAR(191) NOT NULL,
    tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
    context_id VARCHAR(191) NOT NULL DEFAULT 'workflow-context',
    source_type VARCHAR(64) NOT NULL,
    title VARCHAR(512) NOT NULL,
    url TEXT NULL,
    author VARCHAR(255) NULL,
    published_at DATETIME NULL,
    collected_at DATETIME NOT NULL,
    raw_content_ref TEXT NULL,
    raw_content_hash VARCHAR(128) NULL,
    symbols_json LONGTEXT NULL,
    timeframes_json LONGTEXT NULL,
    has_code TINYINT(1) NOT NULL DEFAULT 0,
    public_code TINYINT(1) NOT NULL DEFAULT 0,
    rights_status VARCHAR(64) NOT NULL,
    processing_status VARCHAR(64) NOT NULL,
    duplicate_of_source_id VARCHAR(191) NULL,
    source_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_strategy_sources_source_id UNIQUE KEY (source_id),
    KEY idx_studio_strategy_sources_workflow context_status (context_id, processing_status),
    KEY idx_studio_strategy_sources_collected_at (collected_at),
    KEY idx_studio_strategy_sources_hash (raw_content_hash)
);

CREATE TABLE IF NOT EXISTS studio_strategy_ai_evaluations (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    evaluation_id VARCHAR(191) NOT NULL,
    source_id VARCHAR(191) NOT NULL,
    llm_log_id VARCHAR(191) NULL,
    overall_score DOUBLE NOT NULL DEFAULT 0,
    research_value_score DOUBLE NOT NULL DEFAULT 0,
    clarity_score DOUBLE NOT NULL DEFAULT 0,
    implementability_score DOUBLE NOT NULL DEFAULT 0,
    risk_score DOUBLE NOT NULL DEFAULT 0,
    overfitting_risk_score DOUBLE NOT NULL DEFAULT 0,
    source_reliability_score DOUBLE NOT NULL DEFAULT 0,
    studio_compatibility_score DOUBLE NOT NULL DEFAULT 0,
    recommended_action VARCHAR(64) NOT NULL,
    evaluation_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_strategy_ai_evaluations_eval_id UNIQUE KEY (evaluation_id),
    KEY idx_studio_strategy_ai_evaluations_source_id (source_id),
    KEY idx_studio_strategy_ai_evaluations_score (overall_score)
);

CREATE TABLE IF NOT EXISTS studio_strategy_idea_actions (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    action_id VARCHAR(191) NOT NULL,
    source_id VARCHAR(191) NOT NULL,
    user_id VARCHAR(191) NOT NULL DEFAULT 'guest',
    action_type VARCHAR(64) NOT NULL,
    note TEXT NULL,
    linked_workflow_id VARCHAR(191) NULL,
    linked_preset_id VARCHAR(191) NULL,
    linked_strategy_id VARCHAR(191) NULL,
    metadata_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_strategy_idea_actions_action_id UNIQUE KEY (action_id),
    KEY idx_studio_strategy_idea_actions_source_id (source_id),
    KEY idx_studio_strategy_idea_actions_type (action_type)
);

CREATE TABLE IF NOT EXISTS studio_backtest_ai_evaluations (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    evaluation_id VARCHAR(191) NOT NULL,
    backtest_run_id VARCHAR(191) NOT NULL,
    workflow_id VARCHAR(191) NULL,
    source_id VARCHAR(191) NULL,
    llm_log_id VARCHAR(191) NULL,
    overall_assessment VARCHAR(64) NOT NULL,
    paper_test_recommendation VARCHAR(64) NOT NULL,
    evaluation_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_backtest_ai_evaluations_eval_id UNIQUE KEY (evaluation_id),
    KEY idx_studio_backtest_ai_evaluations_run_id (backtest_run_id),
    KEY idx_studio_backtest_ai_evaluations_workflow_id (workflow_id)
);

CREATE TABLE IF NOT EXISTS studio_research_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    tenant_id VARCHAR(191) NOT NULL DEFAULT 'public-cloud',
    context_id VARCHAR(191) NOT NULL DEFAULT 'workflow-context',
    settings_key VARCHAR(191) NOT NULL DEFAULT 'default',
    settings_json LONGTEXT NOT NULL,
    updated_by VARCHAR(191) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_studio_research_settings_scope UNIQUE KEY (tenant_id, context_id, settings_key)
);
```

### 5.3 本地 SPEC Runtime 绩效评估表

本地 SPEC Runtime 绩效评估表新增到 `data/algo_trader.sql`：

```sql
CREATE TABLE IF NOT EXISTS spec_runtime_backtest_baselines (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    baseline_id VARCHAR(191) NOT NULL,
    deployment_id BIGINT UNSIGNED NULL,
    package_id VARCHAR(191) NULL,
    version_id VARCHAR(191) NULL,
    workflow_id VARCHAR(191) NULL,
    backtest_run_id VARCHAR(191) NULL,
    source_id VARCHAR(191) NULL,
    baseline_json LONGTEXT NOT NULL,
    imported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_backtest_baselines_baseline_id UNIQUE KEY (baseline_id),
    KEY idx_spec_runtime_backtest_baselines_deployment_id (deployment_id),
    KEY idx_spec_runtime_backtest_baselines_package_id (package_id)
);

CREATE TABLE IF NOT EXISTS spec_runtime_daily_performance (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    performance_id VARCHAR(191) NOT NULL,
    deployment_id BIGINT UNSIGNED NOT NULL,
    package_id VARCHAR(191) NULL,
    version_id VARCHAR(191) NULL,
    trade_date DATE NOT NULL,
    realized_pnl DOUBLE NOT NULL DEFAULT 0,
    unrealized_pnl DOUBLE NOT NULL DEFAULT 0,
    total_pnl DOUBLE NOT NULL DEFAULT 0,
    trade_count INT NOT NULL DEFAULT 0,
    win_rate DOUBLE NULL,
    average_win DOUBLE NULL,
    average_loss DOUBLE NULL,
    expectancy DOUBLE NULL,
    profit_factor DOUBLE NULL,
    max_drawdown DOUBLE NULL,
    consecutive_losses INT NULL,
    average_slippage DOUBLE NULL,
    order_rejections INT NOT NULL DEFAULT 0,
    kill_switch_events INT NOT NULL DEFAULT 0,
    metrics_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_daily_performance_id UNIQUE KEY (performance_id),
    CONSTRAINT uq_spec_runtime_daily_performance_deployment_date UNIQUE KEY (deployment_id, trade_date),
    KEY idx_spec_runtime_daily_performance_date (trade_date)
);

CREATE TABLE IF NOT EXISTS spec_runtime_performance_reports (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    report_id VARCHAR(191) NOT NULL,
    deployment_id BIGINT UNSIGNED NULL,
    package_id VARCHAR(191) NULL,
    version_id VARCHAR(191) NULL,
    period_type VARCHAR(32) NOT NULL,
    period_start DATETIME NOT NULL,
    period_end DATETIME NOT NULL,
    recommendation VARCHAR(64) NOT NULL,
    drift_type VARCHAR(64) NULL,
    llm_log_id VARCHAR(191) NULL,
    report_json LONGTEXT NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_performance_reports_report_id UNIQUE KEY (report_id),
    KEY idx_spec_runtime_performance_reports_deployment_period (deployment_id, period_type, period_start),
    KEY idx_spec_runtime_performance_reports_package_period (package_id, period_type, period_start),
    KEY idx_spec_runtime_performance_reports_created_at (created_at)
);

CREATE TABLE IF NOT EXISTS spec_runtime_evaluation_settings (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
    settings_key VARCHAR(191) NOT NULL DEFAULT 'default',
    settings_json LONGTEXT NOT NULL,
    updated_by VARCHAR(191) NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    CONSTRAINT uq_spec_runtime_evaluation_settings_key UNIQUE KEY (settings_key)
);
```

说明：

1. 信号、订单、成交优先复用 `strategy_spec_service` 现有 `spec_runtime_events`、`strategy_deployments`、orders projection 和 `/spec/*/performance` 查询结果，不立即新增重复明细表。
2. 如果后续确认当前 SPEC Runtime 事件无法稳定表达 signalId、latency、slippage、risk event，可再新增明细归因表。
3. `spec_runtime_backtest_baselines` 用于保存从 Studio 回测导入时携带的指标摘要和 LLM 回测评估，不要求本地回连云端。

---

## 6. 后端 API 设计

### 6.1 Research Inbox API

新增在 `cloud/backend/src/strategy_studio_service/research_api.py`：

```text
GET  /strategy-studio/research/sources
POST /strategy-studio/research/sources/manual
GET  /strategy-studio/research/sources/{source_id}
POST /strategy-studio/research/sources/{source_id}/evaluate
POST /strategy-studio/research/sources/{source_id}/actions
POST /strategy-studio/research/sources/{source_id}/generate-preset
POST /strategy-studio/research/collect-runs
GET  /strategy-studio/research/collect-runs
GET  /strategy-studio/research/reports/daily
GET  /strategy-studio/research/settings
PUT  /strategy-studio/research/settings
```

`GET /strategy-studio/research/sources` 支持：

```text
status
source_type
recommended_action
min_score
symbol
timeframe
query
page
page_size
sort
```

`POST /strategy-studio/research/sources/manual` 是 Strategy Ideas 手工录入入口，必须作为 MVP 必选能力。

请求：

```json
{
  "title": "MNQ VWAP Pullback Strategy",
  "description": "用户手工粘贴的策略说明、复盘笔记或外部内容摘要。",
  "sourceUrl": "optional",
  "author": "optional",
  "symbolsMentioned": ["MNQ"],
  "timeframesMentioned": ["5m"],
  "tags": ["manual", "vwap"],
  "rightsStatus": "user_provided",
  "note": "optional"
}
```

规则：

1. `description` 必填，后端保存原文 hash，用于去重。
2. `source_type` 固定为 `manual`。
3. `rights_status` 默认 `user_provided`。
4. 手工录入后状态为 `collected` 或 `summary_pending`，由后端设置决定是否立即触发 LLM。
5. 手工录入不得绕过后端去重、LLM schema 校验和用户动作审计。

`POST /strategy-studio/research/sources/{source_id}/actions`：

```json
{
  "actionType": "reject | watch | review | mark_duplicate | link_strategy | add_note",
  "note": "人工备注",
  "duplicateOfSourceId": "optional",
  "linkedStrategyId": "optional",
  "linkedWorkflowId": "optional",
  "linkedPresetId": "optional"
}
```

`POST /strategy-studio/research/sources/{source_id}/generate-preset` 不直接生成 Workflow。它只调用现有 Preset 生成入口所需的内部服务，并记录来源关联：

```json
{
  "sourceId": "src_001",
  "evaluationId": "eval_001",
  "presetId": "preset_001",
  "nextStep": "open_preset_detail"
}
```

### 6.2 Backtest LLM Evaluation API

新增：

```text
POST /strategy-studio/backtests/runs/{run_id}/ai-evaluation
GET  /strategy-studio/backtests/runs/{run_id}/ai-evaluation
```

规则：

1. 只读取 Studio Backtest Runner 已持久化的 request、report、trades、curves、logs。
2. 不重新执行回测。
3. 若 run 未完成，返回 `409 backtest_not_completed`。
4. 若 LLM 未配置，返回结构化失败，不写成功评估。
5. 若用户重复触发，默认返回最新评估；可用 `force=true` 重新生成。

### 6.3 本地 SPEC Runtime Report API

新增在 `src/strategy_spec_service/api.py`，由 `src/server/routes/strategy_spec.py` 做主程序代理：

```text
GET  /spec/runtime/evaluation/reports
POST /spec/runtime/evaluation/reports/generate
GET  /spec/runtime/evaluation/reports/{report_id}
GET  /spec/deployments/{deployment_id}/evaluation/baseline
PUT  /spec/deployments/{deployment_id}/evaluation/baseline
GET  /spec/deployments/{deployment_id}/evaluation/drift
POST /spec/deployments/{deployment_id}/evaluation/evaluate
GET  /spec/deployments/{deployment_id}/evaluation/recommendation
GET  /spec/runtime/evaluation/settings
PUT  /spec/runtime/evaluation/settings
```

`POST /spec/runtime/evaluation/reports/generate`：

```json
{
  "periodType": "daily | weekly | monthly",
  "deploymentId": 12,
  "packageId": "optional",
  "periodStart": "2026-06-01T00:00:00Z",
  "periodEnd": "2026-06-02T00:00:00Z",
  "includeLlm": true
}
```

规则：

1. deployment 维度是本地 SPEC Runtime 的主维度。
2. package 维度用于跨 deployment 汇总，但不能替代 deployment 明细。
3. 不再新增 `/strategies/{strategy_id}/paper/*` 接口。

### 6.4 Settings API

云端 Research Settings：

```json
{
  "collectEnabled": false,
  "allowedSources": ["manual", "github", "youtube", "reddit", "tradingview"],
  "manualEntryAutoEvaluate": true,
  "collectCron": "0 8 * * *",
  "maxSourcesPerRun": 100,
  "dedup": {
    "enabled": true,
    "titleSimilarityThreshold": 0.86,
    "contentHashEnabled": true
  },
  "llm": {
    "enabled": true,
    "summaryTemplateId": "strategy-research-summary-default",
    "evaluationTemplateId": "strategy-research-evaluation-default"
  },
  "thresholds": {
    "rejectBelow": 40,
    "watchBelow": 60,
    "reviewBelow": 75
  }
}
```

本地 SPEC Runtime Evaluation Settings：

```json
{
  "enabled": true,
  "dailyReportTime": "01:00",
  "weeklyReportDay": "MON",
  "monthlyReportDay": "LAST_TRADING_DAY",
  "llmEnabled": true,
  "minPaperTradesForJudgement": 30,
  "driftThresholds": {
    "tradeCountDeviationWarning": 0.4,
    "winRateDeviationWarning": 0.15,
    "profitFactorDeviationWarning": 0.35,
    "slippageDeviationWarning": 2.0,
    "maxDrawdownWarningMultiplier": 1.25
  },
  "baseline": {
    "requireBacktestBaseline": true,
    "allowManualBaseline": true
  }
}
```

---

## 7. LLM 设计

### 7.1 新增 Prompt Modules

在 `packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py::default_prompt_templates()` 增加：

```text
strategy_research_summary
  Strategy Idea 摘要与字段提取。

strategy_research_evaluation
  Strategy Idea 多维评分与 recommendedAction。

strategy_backtest_evaluation
  Studio Backtest 结果解释与 Paper 测试建议。

strategy_spec_runtime_daily_report
  本地 SPEC Runtime 日报解释。

strategy_spec_runtime_periodic_report
  本地 SPEC Runtime 周报/月报解释。

strategy_spec_runtime_drift_analysis
  Backtest vs Paper 偏差分类。
```

### 7.2 LLM 输出约束

所有 LLM 调用必须：

1. 要求“只输出 JSON”。
2. 使用 `extract_json_payload()` 解析。
3. 后端用 Pydantic schema 校验。
4. 校验失败时将任务标记为 `llm_parse_failed`，不生成伪造 fallback 结果。
5. 保存 `llm_log_id`，便于排查。

### 7.3 LLM 失败处理

失败状态必须显式进入数据库或 API 响应：

```text
llm_not_configured
llm_request_failed
llm_empty_response
llm_parse_failed
llm_schema_invalid
```

不允许：

1. 用空分数假装成功。
2. 前端临时拼接“AI 建议”。
3. 无声跳过评估。

---

## 8. 前端设计

### 8.1 frontend-studio 新增页面

新增：

```text
cloud/frontend-studio/src/pages/StudioResearchInboxPage.tsx
cloud/frontend-studio/src/pages/StudioResearchInboxPage.module.css
cloud/frontend-studio/src/pages/StudioResearchSettingsPage.tsx
cloud/frontend-studio/src/pages/StudioResearchSettingsPage.module.css
cloud/frontend-studio/src/services/studioResearchApi.ts
```

并在：

```text
cloud/frontend-studio/src/store/studioShellSlice.ts
cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx
cloud/frontend-studio/src/router/index.tsx
```

增加 `research` 视图。

### 8.2 Research Inbox 页面布局

页面目标是高密度筛选，不做营销式页面。

主要区域：

1. 顶部筛选条：
   - source type
   - recommended action
   - min score
   - symbol
   - timeframe
   - status
   - keyword
2. 左侧候选列表：
   - title
   - source type
   - overall score
   - recommended action
   - symbols/timeframes
   - processing status
3. 右侧详情：
   - source metadata
   - AI summary
   - key logic
   - score breakdown
   - missing information
   - risk warnings
   - user notes/actions
4. 操作按钮：
   - New Manual Idea
   - Reject
   - Watch
   - Add Note
   - Mark Duplicate
   - Link to Existing Strategy
   - Generate Preset

`Generate Preset` 后跳转到现有 Preset/Workflow 入口，不新增 Intent 页面。

### 8.3 手工录入 Strategy Idea

Research Inbox 必须提供手工录入入口。

交互要求：

1. 使用 modal 或右侧 drawer，不单独跳转到空白页面。
2. 字段包含 title、description、sourceUrl、author、symbols、timeframes、tags、note。
3. `description` 为必填，title 可由用户填写；若 title 为空，后端可用描述前缀生成临时标题。
4. 保存后立即出现在 Inbox 列表。
5. 若 `manualEntryAutoEvaluate=true`，保存后进入 evaluation running 状态；否则显示待评估并提供 Evaluate 按钮。
6. 重复命中时展示 duplicate warning，由用户决定 Mark Duplicate 或保留。

### 8.4 Cloud Studio Settings 页面

云端 Studio 新增 Settings 页面或 Workbench 内 Settings tab，用于配置 Upgrade4 云端能力。

页面建议：

```text
cloud/frontend-studio/src/pages/StudioResearchSettingsPage.tsx
```

设置项：

1. Strategy Ideas 采集总开关。
2. 允许来源：manual / GitHub / YouTube / Reddit / TradingView。
3. 手工录入后是否自动 LLM 评估。
4. 定时采集 cron。
5. 单次最大采集数量。
6. 去重开关和阈值。
7. LLM 开关、summary template、evaluation template。
8. AI 推荐动作阈值。
9. Research Daily Report 开关。

所有保存操作调用 `PUT /strategy-studio/research/settings`。页面不直接修改环境变量。

### 8.5 Backtests 页面增强

在 `cloud/frontend-studio/src/pages/StudioBacktestsPage.tsx` 的已选 run 详情中新增 `AI Evaluation` panel：

1. Generate / Regenerate 按钮。
2. Overall assessment。
3. Paper test recommendation。
4. Strengths / weaknesses / risks。
5. Suggested next step。
6. LLM 失败状态和 log id。

不改变现有 Run Backtest、Report、Compare、Trades、Curves 流程。

### 8.6 本地 SPEC Runtime 前端页面

在主程序前端的 SPEC Runtime 页面新增或增强，入口基于当前已有路由：

```text
frontend/src/router/index.tsx
  /spec-runtime
```

建议新增：

```text
frontend/src/pages/SpecRuntimeEvaluationReportsPage.tsx
frontend/src/pages/SpecRuntimeSettingsPage.tsx
frontend/src/services/strategySpecRuntimeEvaluationApi.ts
```

页面入口建议：

1. `/spec-runtime` deployment 详情新增 `Evaluation` 区块。
2. deployment 列表展示系统建议状态。
3. 新增 `Reports` tab 查看日报/周报/月报。
4. 新增 `Settings` tab 配置 SPEC Runtime Evaluation 参数。

本地页面只展示后端给出的报告和建议，不在前端计算 drift 或 recommendation。

SPEC Runtime Settings 页面设置项：

1. Evaluation 总开关。
2. 日报/周报/月报生成时间。
3. LLM 解释开关。
4. 最小判断交易数。
5. drift 阈值。
6. baseline 是否必需。
7. 是否允许手动 baseline。

所有保存操作调用 `PUT /spec/runtime/evaluation/settings`。

---

## 9. 自动化任务设计

### 9.1 Cloud Studio 定时任务

`research_scheduler.py` 管理：

```text
daily_collect_strategy_sources
  每日采集 Strategy Ideas。

process_collected_sources
  对 collected 状态执行去重、摘要、初评。

generate_research_daily_report
  生成 Strategy Ideas 日报。
```

配置项建议：

```text
STUDIO_RESEARCH_COLLECT_ENABLED=false
STUDIO_RESEARCH_COLLECT_CRON=0 8 * * *
STUDIO_RESEARCH_LLM_ENABLED=true
STUDIO_RESEARCH_MAX_SOURCES_PER_RUN=100
STUDIO_RESEARCH_ALLOWED_SOURCES=manual,github,youtube,reddit,tradingview
```

默认采集可先关闭，只保留用户手工录入和手动 collect run，降低外部平台接入风险。

### 9.2 本地 SPEC Runtime 定时任务

`runtime_evaluation_scheduler.py` 管理：

```text
generate_daily_paper_reports
generate_weekly_paper_reports
generate_monthly_paper_reports
```

配置项建议：

```text
SPEC_RUNTIME_EVALUATION_ENABLED=true
SPEC_RUNTIME_EVALUATION_DAILY_TIME=01:00
SPEC_RUNTIME_EVALUATION_WEEKLY_DAY=MON
SPEC_RUNTIME_EVALUATION_MONTHLY_DAY=LAST_TRADING_DAY
SPEC_RUNTIME_EVALUATION_LLM_ENABLED=true
```

调度任务只生成报告与建议，不调用暂停、恢复、淘汰等生命周期操作。

---

## 10. 生命周期与状态机

### 10.1 Strategy Idea 状态

```text
collected
  -> duplicate
  -> summary_pending
  -> evaluated
  -> rejected
  -> watched
  -> preset_requested
  -> preset_generated
  -> linked_to_strategy
  -> failed
```

失败状态细分写入 `source_json` 或 `metadata_json`：

```text
collector_failed
dedup_failed
llm_not_configured
llm_parse_failed
schema_invalid
```

手工录入的 Strategy Idea 初始状态同样进入该状态机，区别仅是：

```text
source_type = manual
rights_status = user_provided
collector_run_id = null
```

### 10.2 Backtest Evaluation 状态

```text
not_requested
  -> evaluation_running
  -> evaluated
  -> evaluation_failed
```

Backtest evaluation 不改变 backtest run 状态。

### 10.3 SPEC Runtime Recommendation 状态

```text
insufficient_data
continue_observation
pause_suggested
optimize_suggested
retire_suggested
```

这些都是建议状态，不等同于策略真实运行状态。

---

## 11. 与现有流程的衔接

### 11.1 Research Inbox 到 Preset

流程：

```text
Research Inbox
  -> 用户点击 Generate Preset
  -> 后端读取 source + evaluation
  -> 组装现有 Preset 生成输入
  -> 调用现有 Preset 创建/导入能力
  -> 记录 source_id / evaluation_id 到 preset metadata
```

不得：

1. 自动生成 Workflow。
2. 自动执行 Backtest。
3. 自动导出 SPEC 包。

### 11.2 Backtest 到 LLM Evaluation

流程：

```text
Studio Backtest completed
  -> 用户点击 Generate AI Evaluation 或配置自动评估
  -> 读取 report/trades/request/spec 摘要
  -> LLM 生成评估
  -> 保存 studio_backtest_ai_evaluations
```

### 11.3 Studio 到本地 SPEC Runtime

流程仍为人工：

```text
Studio export SPEC package
  -> 用户下载/导入本地 strategy_spec_service
  -> 本地创建 SPEC deployment
  -> 用户以 paper runtime profile 启动 deployment
```

导入时建议本地保存：

```text
package_id
version_id
deployment_id
workflow_id
source_id
backtest_run_id
backtest metrics summary
backtest ai evaluation summary
```

这部分写入 `spec_runtime_backtest_baselines`，作为后续 drift 分析基线。

---

## 12. Drift Analysis 设计

### 12.1 输入

```text
backtest baseline:
  tradeCount
  winRate
  averageWin
  averageLoss
  expectancy
  profitFactor
  maxDrawdown
  assumedSlippage
  assumedCommission
  signalFrequency
  holdingDuration

paper metrics:
  同周期交易次数
  胜率
  平均盈利
  平均亏损
  expectancy
  profitFactor
  maxDrawdown
  realizedSlippage
  commission
  signal count
  order rejection count
  latency
  runtime exceptions
```

### 12.2 规则分类

先用确定性规则生成初步 drift，再交给 LLM 解释：

```text
Execution Drift
  realizedSlippage 明显大于 baseline，或 order rejection / latency 异常。

Signal Drift
  signal/trade frequency 与 baseline 偏离超过阈值，且执行异常不明显。

Market Drift
  PnL/胜率偏离，但信号频率和执行质量接近 baseline。

Data Drift
  runtime 记录中存在行情缺口、订阅异常、bar timeframe 不一致。

Logic Drift
  live runtime metadata / SPEC hash / package version 与 baseline 不一致。

Random Variation
  样本数量低于最小阈值。
```

默认阈值建议：

```text
minPaperTradesForJudgement = 30
tradeCountDeviationWarning = 0.4
winRateDeviationWarning = 0.15
profitFactorDeviationWarning = 0.35
slippageDeviationWarning = 2.0
maxDrawdownWarningMultiplier = 1.25
```

阈值写入配置，不硬编码在前端。

---

## 13. 开发计划

### Phase 0：设计确认与基线补充

目标：

1. 确认本文设计边界。
2. 确认首批 Strategy Ideas 来源先做用户手工录入，外部采集源延后。
3. 确认本地 SPEC Runtime 报告先按 deployment 生成，再做 package / portfolio 级报告。

交付：

1. 本文档确认版。
2. API/schema 变更清单确认。
3. 云端 Research Settings 与本地 SPEC Runtime Settings 字段确认。

### Phase 1：Research Inbox MVP

后端：

1. 新增 research schemas/repository/service/api。
2. 新增 `studio_strategy_sources`、`studio_strategy_ai_evaluations`、`studio_strategy_idea_actions`。
3. 支持用户手工录入 Strategy Idea。
4. 支持 LLM 总结和初评。
5. 支持列表、详情、Reject、Watch、Note、Mark Duplicate。
6. 支持 Research Settings 查询和保存。

前端：

1. 新增 Research Inbox 页面。
2. 增加筛选、详情、评分展示和人工操作。
3. 新增手工录入 modal/drawer。
4. 新增 Cloud Studio Research Settings 页面。

验证：

```text
POST /strategy-studio/research/sources/manual
POST /strategy-studio/research/sources/{source_id}/evaluate
GET  /strategy-studio/research/sources
POST /strategy-studio/research/sources/{source_id}/actions
GET  /strategy-studio/research/settings
PUT  /strategy-studio/research/settings
```

前端验证：

1. 打开 `http://127.0.0.1:5174`。
2. 进入 Research Inbox。
3. 手工录入一个策略描述。
4. 触发 AI 初评。
5. 执行 Reject / Watch / Add Note。
6. 进入 Settings 修改手工录入后自动评估开关并保存。

### Phase 2：Research 到 Preset 衔接

后端：

1. 实现 `generate-preset`。
2. 将 `source_id/evaluation_id` 写入 preset metadata。
3. 保持现有 Preset validate 流程。

前端：

1. Research Inbox 增加 Generate Preset。
2. 成功后跳转 Preset 或 Workflow 工作台。

验证：

```text
POST /strategy-studio/research/sources/{source_id}/generate-preset
GET  /strategy-studio/presets/{preset_id}
POST /strategy-studio/presets/{preset_id}/validate
```

### Phase 3：Backtest LLM Evaluation

后端：

1. 新增 `studio_backtest_ai_evaluations`。
2. 实现 run report/trades/curves 摘要构造。
3. 新增 LLM prompt `strategy_backtest_evaluation`。
4. 新增 API。

前端：

1. Backtests 页面新增 AI Evaluation panel。

验证：

```text
POST /strategy-studio/backtests/runs
GET  /strategy-studio/backtests/runs/{run_id}/report
POST /strategy-studio/backtests/runs/{run_id}/ai-evaluation
GET  /strategy-studio/backtests/runs/{run_id}/ai-evaluation
```

### Phase 4：本地 SPEC Runtime Baseline、设置与日报

后端：

1. 新增 `spec_runtime_backtest_baselines`。
2. 新增 `spec_runtime_daily_performance`。
3. 新增 `spec_runtime_evaluation_settings`。
4. 实现 deployment baseline 保存/查询。
5. 基于 `StrategySpecService.get_deployment_performance()` / repository 查询生成日绩效快照。
6. 实现 SPEC Runtime Evaluation Settings 查询/保存。
7. 生成不含 LLM 的 deterministic daily report。

前端：

1. `/spec-runtime` deployment 详情展示 baseline 和日绩效报告。
2. `/spec-runtime` 新增 Settings tab。

验证：

```text
GET /spec/deployments/{deployment_id}/performance
PUT /spec/deployments/{deployment_id}/evaluation/baseline
GET /spec/runtime/evaluation/settings
PUT /spec/runtime/evaluation/settings
POST /spec/runtime/evaluation/reports/generate
GET /spec/runtime/evaluation/reports?period_type=daily
```

### Phase 5：周报/月报、Drift、LLM 建议

后端：

1. 新增 `spec_runtime_performance_reports`。
2. 实现 weekly/monthly 聚合。
3. 实现 `runtime_drift.py` 确定性分类。
4. 新增 LLM prompt。
5. 输出 recommendation。

前端：

1. 新增 SPEC Runtime Reports 页面。
2. deployment 列表展示建议状态。
3. deployment 详情展示 drift analysis。

验证：

```text
POST /spec/runtime/evaluation/reports/generate
GET  /spec/deployments/{deployment_id}/evaluation/drift
POST /spec/deployments/{deployment_id}/evaluation/evaluate
GET  /spec/deployments/{deployment_id}/evaluation/recommendation
```

---

## 14. 测试计划

### 14.1 后端单元测试

新增：

```text
tests/strategy_studio/test_research_repository.py
tests/strategy_studio/test_research_service.py
tests/strategy_studio/test_research_llm.py
tests/strategy_studio/test_backtest_ai_evaluation.py
tests/strategy_spec/test_runtime_evaluation_service.py
tests/strategy_spec/test_runtime_drift.py
```

重点覆盖：

1. source 去重。
2. LLM JSON parse/schema invalid。
3. recommended action 阈值。
4. Backtest 未完成时拒绝评估。
5. SPEC Runtime paper profile 样本不足时输出 `insufficient_data`。
6. Execution / Signal / Logic / Data drift 分类。

### 14.2 API 测试

使用 FastAPI test client 覆盖：

1. Research source CRUD/action。
2. Backtest AI evaluation。
3. SPEC Runtime report generate/list/detail。
4. LLM 未配置错误。

### 14.3 前端测试

新增：

```text
cloud/frontend-studio/src/pages/StudioResearchInboxPage.test.tsx
cloud/frontend-studio/src/pages/StudioBacktestsPage.aiEvaluation.test.tsx
frontend/src/services/strategySpecRuntimeEvaluationApi.test.ts
```

重点覆盖：

1. 筛选和列表渲染。
2. 操作按钮状态。
3. LLM failed 状态展示。
4. Generate Preset 成功跳转。
5. SPEC Runtime recommendation 展示。

### 14.4 手工验证

Studio：

```text
./scripts/run/backend.sh restart strategy_studio agents
./cloud/scripts/run/frontend_studio.sh dev
GET  http://127.0.0.1:8000/strategy-studio/research/sources
POST http://127.0.0.1:8000/strategy-studio/research/sources/manual
```

Backtest：

```text
GET  http://127.0.0.1:8000/strategy-studio/backtests/runs
POST http://127.0.0.1:8000/strategy-studio/backtests/runs/{run_id}/ai-evaluation
```

本地 SPEC Runtime：

```text
GET  http://127.0.0.1:8000/spec/deployments/{deployment_id}/performance
POST http://127.0.0.1:8000/spec/runtime/evaluation/reports/generate
GET  http://127.0.0.1:8000/spec/runtime/evaluation/reports
```

---

## 15. 使用说明草案

### 15.1 Strategy Ideas

1. 打开 Cloud Studio。
2. 进入 Settings，确认 Strategy Ideas 手工录入、LLM 初评、阈值和采集源配置。
3. 进入 Research Inbox。
4. 点击 New Manual Idea，手工录入策略标题、描述、symbol/timeframe 和备注。
5. 查看 AI 摘要、评分、缺失信息和风险提示。
6. 对候选执行 Watch / Reject / Add Note。
7. 对值得继续的候选点击 Generate Preset。
8. 后续按现有流程生成 Workflow、运行 Backtest。

### 15.2 Backtest AI Evaluation

1. 在 Backtests 页面选择一个 completed run。
2. 点击 Generate AI Evaluation。
3. 查看策略优势、弱点、风险和 Paper Test Recommendation。
4. 人工决定重新回测、忽略、导出或导入本地 SPEC Runtime。

### 15.3 Local SPEC Runtime Evaluation

1. 在 `/spec-runtime` 人工导入 SPEC 包。
2. 创建 SPEC deployment，并以 paper runtime profile 启动。
3. 进入 SPEC Runtime Settings，配置报告时间、LLM 开关、最小交易数和 drift 阈值。
4. 保存或确认该 deployment 的 backtest baseline。
5. 等待系统生成日报/周报/月报，或手动触发生成。
6. 查看 drift analysis 与 recommendation。
7. 人工决定继续观察、暂停、优化或淘汰 deployment。

---

## 16. 风险与约束

### 16.1 外部平台采集风险

MVP 建议先做用户手工录入，再逐步接 GitHub、YouTube、Reddit、TradingView。

原因：

1. 平台权限、速率限制和内容许可需要单独确认。
2. TradingView protected / invite-only script 只能保存公开描述和链接，不允许绕过权限。
3. 不应大规模镜像外部平台内容。

### 16.2 LLM 可靠性风险

所有 LLM 结果都是建议，不是交易决策。

系统必须展示：

1. assumptions。
2. missing information。
3. risk warnings。
4. llm_log_id。

### 16.3 本地 SPEC Runtime 样本不足

交易次数不足时必须输出 `insufficient_data`，不得给出强烈暂停或淘汰建议。

### 16.4 Schema 漂移风险

后续开发每新增或调整 MariaDB 表，必须同步检查：

```text
data/algo_trader.sql
cloud/data/cloud_platform.sql
```

---

## 17. 验收标准

### 17.1 MVP 验收

1. 用户能在 Research Inbox 手工录入 Strategy Idea。
2. 系统能对 idea 生成 LLM 摘要和评分。
3. 用户能 Watch / Reject / Note / Mark Duplicate。
4. 用户能从 idea 手动触发 Generate Preset。
5. completed backtest 能手动生成 LLM evaluation。
6. 本地 SPEC deployment 能生成至少 daily report。
7. 所有 LLM 失败都有明确状态。
8. Cloud Studio Settings 能保存 Strategy Ideas 相关参数。
9. `/spec-runtime` Settings 能保存 SPEC Runtime Evaluation 参数。
10. 不出现跨阶段自动推进。

### 17.2 完整验收

1. 支持定时采集与定时 Research Daily Report。
2. 支持 Backtest vs Paper drift analysis。
3. 支持 daily / weekly / monthly SPEC Runtime reports。
4. 支持 LLM 绩效解释和建议状态。
5. 前端能完整展示 Research、Backtest Evaluation、SPEC Runtime Reports、Cloud Studio Settings、SPEC Runtime Settings。
6. 文档中的 API 均可用，并有测试覆盖。

---

## 18. 待确认问题

开发前需要确认：

1. MVP 外部采集源是否只做 `manual`，还是同时做 `github`。
2. Research Inbox 是否只放在 `frontend-studio`，主程序前端是否不展示云端研究入口。
3. Backtest AI Evaluation 是否默认手动触发，还是 completed run 自动触发。
4. 本地 SPEC Runtime baseline 在导入 SPEC 包或创建 deployment 时自动写入，还是先提供手动 API/UI。
5. SPEC Runtime report 是否先支持单 deployment，再支持 package / portfolio 级报告。
6. 是否允许 LLM 未配置时仍生成 deterministic report，但明确标记 `llmStatus=not_configured`。

建议默认答案：

1. Phase 1 只做 `manual`。
2. Research Inbox 只放 `frontend-studio`。
3. Backtest AI Evaluation 默认手动触发。
4. Phase 4 先提供手动 baseline API/UI。
5. 先单 deployment，后 package / portfolio 级。
6. 允许 deterministic report，但 LLM 解释必须明确缺失，不能伪造。
