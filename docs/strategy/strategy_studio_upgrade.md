# Strategy Studio 升级方案（Workflow-First）

## 0. 目标

本次升级不再把 `Strategy Studio` 设计为“策略编辑页 + 一个 workflow 属性”。

新的核心定义是：

> `Workflow` 才是 Strategy Studio 的一等对象。  
> `Strategy` 只是某些工作流的一种发布形态，适用于“最终输出交易信号”的工作流。

这意味着：

- Studio 中的主对象从 `workflow context/strategy` 切换为 `workflow`
- 旧的 `workflowNodes/stageRuns/binding` 线性模型整体废弃
- 工作流允许输出交易信号，也允许只输出中间分析结果
- 工作流之间允许复用、嵌套、被其他工作流调用
- “绑定策略”不再是手工维护动作，而是基于当前 workflow 的信号输出协议自动生成策略模板和策略记录

本文档给出完整的前后端设计和实施方案，并要求每个开发阶段都带有前端可见更新，方便直接测试。

---

## 1. 当前问题与重构原则

### 1.1 当前问题

1. Studio 仍以策略为中心，workflow 只是一个属性，导致模型方向错误。
2. 节点执行状态被持久化成“永久 completed”，缺少“本次运行视图”和“历史运行记录”的分离。
3. 大体量输入输出缺少分页、摘要和专用 viewer，K 线信号难以理解。
4. 最终结果虽然能输出 `buy/sell`，但没有叠加到图表上。
5. 绑定策略仍偏手工，没有把 workflow 输出协议自动转换成策略实例。
6. 前后端为了兼容旧阶段式流程保留了太多旧对象，拖累后续扩展。

### 1.2 重构原则

- `Workflow First`：工作流是一等对象。
- `Run Is Ephemeral`：节点状态属于某次运行，不属于 workflow 本身。
- `Definition / Run / Publish` 分离：
  - Definition：工作流定义
  - Run：某次执行结果
  - Publish：把某个 workflow 发布成策略
- 大对象不直接全量渲染，统一走 `preview + page + artifact viewer`
- 前端每个阶段必须先提供“可见、可点击、可验证”的功能，不允许纯后端阶段长期悬空

---

## 2. 新的核心对象模型

## 2.1 顶层对象

Studio 改为 5 个核心对象：

1. `workflow_definition`
2. `workflow_run`
3. `workflow_run_node`
4. `workflow_publish_binding`
5. `workflow_template`

其中：

- `workflow_definition`：用户创建、编辑、版本化的工作流
- `workflow_run`：某次运行
- `workflow_run_node`：某次运行里的节点状态与产物
- `workflow_publish_binding`：某个工作流发布后的策略绑定关系
- `workflow_template`：可复用子工作流模板

### 2.2 Workflow Definition

```json
{
  "workflowId": "wf_trend_tracker_v2",
  "name": "Trend Tracker",
  "category": "signal",
  "description": "读取行情并生成趋势跟踪交易信号",
  "tags": ["signal", "trend", "futures"],
  "status": "draft",
  "entryWorkflow": true,
  "executionProfile": {
    "mode": "research",
    "symbol": "MNQ",
    "timeframe": "5m",
    "duration": "10d",
    "timezone": "America/New_York"
  },
  "outputContract": {
    "type": "trade_signal_batch",
    "publishable": true
  },
  "nodes": [],
  "edges": [],
  "layout": {},
  "settings": {},
  "metadata": {}
}
```

### 2.3 Workflow Run

```json
{
  "runId": "run_20260322_001",
  "workflowId": "wf_trend_tracker_v2",
  "status": "running",
  "startedAt": "...",
  "finishedAt": null,
  "trigger": {
    "type": "manual",
    "userId": "..."
  },
  "runtimeContext": {
    "mode": "research",
    "symbol": "MNQ",
    "timeframe": "5m",
    "duration": "10d"
  },
  "summary": {},
  "outputArtifactId": null,
  "error": null
}
```

### 2.4 Workflow Run Node

节点状态不再存回 definition。

```json
{
  "nodeRunId": "nr_001",
  "runId": "run_20260322_001",
  "nodeId": "trend-tracker",
  "status": "running",
  "startedAt": "...",
  "finishedAt": null,
  "attempt": 1,
  "inputPreview": {},
  "outputPreview": {},
  "inputArtifactId": "artifact_xxx",
  "outputArtifactId": "artifact_yyy",
  "metrics": {
    "durationMs": 1820,
    "inputRows": 620,
    "outputRows": 12
  },
  "error": null
}
```

### 2.5 Publish Binding

```json
{
  "bindingId": "bind_wf_trend_tracker_v2",
  "workflowId": "wf_trend_tracker_v2",
  "strategyId": "123",
  "strategyTemplate": "strategy_studio_signal",
  "signalContract": {
    "type": "trade_signal_batch",
    "channel": "strategy_studio.trade_signals"
  },
  "status": "online",
  "publishedAt": "...",
  "updatedAt": "..."
}
```

---

## 3. 废弃对象与迁移结论

以下对象不再作为未来主模型保留：

- `StrategyStudioWorkflowContext`
- `workflowNodes`
- `stageRuns`
- `screener / technical / options / signal` 线性阶段对象
- `binding` 直接挂在 workflow context 上的做法

兼容策略：

- MVP 阶段仅保留只读兼容转换器，允许旧对象加载后转换成新 workflow definition
- 新页面、新接口、新表结构全部基于新模型
- 一旦新页面可用，旧接口进入冻结态，不再继续扩展

---

## 4. 后端设计

## 4.1 新目录结构

建议新增：

```text
cloud/backend/src/strategy_studio_service/
  api/
    workflows.py
    runs.py
    publish.py
    artifacts.py
    registry.py
  domain/
    models.py
    contracts.py
  repository/
    workflow_repository.py
    workflow_run_repository.py
    publish_binding_repository.py
    artifact_repository.py
  runtime/
    engine.py
    planner.py
    context.py
    artifact_store.py
    preview_builder.py
    node_runner.py
    subworkflow.py
  nodes/
    source/
    transform/
    feature/
    analysis/
    decision/
    output/
  publish/
    strategy_template_builder.py
    strategy_binding_service.py
```

现有 `schemas.py/service.py/api.py` 单文件模式不适合继续扩展，应拆分。

## 4.2 新表结构

### 表 1：`studio_workflow_definitions`

字段：

- `id`
- `workflow_id`
- `name`
- `category`
- `description`
- `status`
- `entry_workflow`
- `current_version`
- `workflow_json`
- `layout_json`
- `settings_json`
- `created_at`
- `updated_at`
- `created_by`
- `updated_by`

### 表 2：`studio_workflow_versions`

字段：

- `id`
- `workflow_id`
- `version`
- `workflow_json`
- `change_note`
- `created_at`
- `created_by`

### 表 3：`studio_workflow_runs`

字段：

- `id`
- `run_id`
- `workflow_id`
- `workflow_version`
- `status`
- `trigger_type`
- `runtime_context_json`
- `summary_json`
- `output_artifact_id`
- `error_text`
- `started_at`
- `finished_at`
- `created_by`

### 表 4：`studio_workflow_run_nodes`

字段：

- `id`
- `node_run_id`
- `run_id`
- `node_id`
- `node_type`
- `status`
- `attempt`
- `input_preview_json`
- `output_preview_json`
- `input_artifact_id`
- `output_artifact_id`
- `metrics_json`
- `error_text`
- `started_at`
- `finished_at`

### 表 5：`studio_workflow_publish_bindings`

字段：

- `id`
- `binding_id`
- `workflow_id`
- `strategy_id`
- `strategy_template`
- `signal_contract_json`
- `status`
- `published_at`
- `updated_at`

### 表 6：`studio_artifacts`

字段：

- `id`
- `artifact_id`
- `run_id`
- `node_id`
- `artifact_type`
- `storage_type`
- `storage_path`
- `preview_json`
- `metadata_json`
- `created_at`

---

## 4.3 API 设计

### 工作流定义

- `GET /strategy-studio/workflows`
- `POST /strategy-studio/workflows`
- `GET /strategy-studio/workflows/{workflow_id}`
- `PUT /strategy-studio/workflows/{workflow_id}`
- `POST /strategy-studio/workflows/{workflow_id}/clone`
- `POST /strategy-studio/workflows/{workflow_id}/validate`
- `POST /strategy-studio/workflows/{workflow_id}/draft-version`
- `POST /strategy-studio/workflows/{workflow_id}/archive`

### 运行

- `POST /strategy-studio/workflows/{workflow_id}/run`
- `GET /strategy-studio/runs/{run_id}`
- `GET /strategy-studio/runs/{run_id}/nodes`
- `GET /strategy-studio/runs/{run_id}/nodes/{node_id}`
- `POST /strategy-studio/runs/{run_id}/cancel`
- `POST /strategy-studio/runs/{run_id}/replay`

### 产物与分页预览

- `GET /strategy-studio/artifacts/{artifact_id}/preview`
- `GET /strategy-studio/artifacts/{artifact_id}/page`
- `GET /strategy-studio/artifacts/{artifact_id}/chart`
- `GET /strategy-studio/artifacts/{artifact_id}/download`

### 发布与绑定策略

- `POST /strategy-studio/workflows/{workflow_id}/publish-strategy`
- `GET /strategy-studio/workflows/{workflow_id}/binding`
- `POST /strategy-studio/workflows/{workflow_id}/binding/online`
- `POST /strategy-studio/workflows/{workflow_id}/binding/offline`

### 节点与模板

- `GET /strategy-studio/node-registry`
- `GET /strategy-studio/workflow-templates`
- `POST /strategy-studio/workflow-templates`

---

## 4.4 Runtime 设计

### 运行状态规则

节点状态只属于本次 `run`：

- `idle`
- `queued`
- `running`
- `completed`
- `failed`
- `skipped`
- `cancelled`

页面每次打开 workflow definition 时不显示“历史 completed 节点”，默认显示空白编辑态。
只有在用户选择某个 run 后，才展示对应 run 的节点状态。

### 输入输出展示规则

节点运行结果拆成三层：

1. `preview`
2. `artifact`
3. `viewer`

例如 K 线：

- preview：前 20 条 + 总条数 + 时间范围
- artifact：Parquet/JSON 文件或引用
- viewer：图表分页/缩放/切 timeframe

### 大对象约定

| 类型 | 页面默认展示 | 明细方式 |
| --- | --- | --- |
| K 线 | 摘要 + 前 N 条 | 图表 viewer + 分页表格 |
| options chain | 摘要 + 前 N 条 | 分页表格 |
| signal batch | 统计摘要 + 最近 N 条 | 图表叠加 + 分页 |
| 文本分析 | markdown 摘要 | 全文展开 |
| 特征矩阵 | 列摘要 | 分页表格 |

---

## 4.5 K 线与信号图表设计

对于 `trade_signal_batch` / `signal_result_series`：

后端需返回专用 chart contract：

```json
{
  "chartType": "candles_with_markers",
  "symbol": "MNQ",
  "timeframe": "5m",
  "duration": "10d",
  "candlesArtifactId": "artifact_candles",
  "markers": [
    {
      "timestamp": "...",
      "side": "buy",
      "price": 21345.5,
      "label": "BUY"
    }
  ]
}
```

这样前端可直接复用主界面的 K 线图组件，而不是为 Strategy Studio 单独造图。

---

## 4.6 Workflow 复用与嵌套

新增节点类型：

- `workflow.subflow`

配置：

```json
{
  "workflowId": "wf_market_sentiment_v1",
  "inputMapping": {},
  "outputPath": "$.data"
}
```

运行时：

- 子工作流作为独立 run 执行
- 父 run 持有子 run 引用
- 页面中可点击跳转查看子 run

这对应你提到的“类似 n8n 的重用和嵌入”。

---

## 4.7 数据源策略

以 `source.market_bars` 为例：

- 小窗口：优先走 `market_data` API
- 大窗口：优先走本地 Parquet
- 本地不存在：明确报错，不伪造数据

运行输出必须记录：

```json
{
  "source": "market_data_service | local_parquet",
  "requestedBars": 620,
  "effectiveBars": 620,
  "windowStart": "...",
  "windowEnd": "..."
}
```

---

## 5. 前端设计

## 5.1 页面结构重构

当前页面标签：

- 策略配置
- 工作流
- 绑定上线
- 运行状态
- Prompt

改为：

- `Workflows`
- `Editor`
- `Run Inspector`
- `Publish`
- `Templates`

### Workflows

职责：

- 列出所有 workflow definitions
- 创建、复制、归档
- 搜索、按 category/status 过滤

### Editor

职责：

- 工作流属性编辑
- 节点画布
- 节点配置面板
- 节点 schema / 输入连线 / output contract

### Run Inspector

职责：

- 历史 runs 列表
- 选中 run 后展示节点执行状态
- 节点输入/输出摘要
- artifact viewer
- 图表叠加信号

### Publish

职责：

- 展示当前 workflow 是否可发布
- 自动生成策略草稿
- 自动创建策略记录
- 上下线

### Templates

职责：

- 管理子工作流模板
- 管理 prompt template

---

## 5.2 前端状态设计

前端 store 建议拆成：

- `workflowDefinitions`
- `selectedWorkflowId`
- `workflowEditorDraft`
- `workflowRunsByWorkflowId`
- `selectedRunId`
- `artifactPreviewCache`
- `nodeRegistry`

不要再把“运行结果”直接塞回 workflow 对象。

---

## 5.3 Run Inspector 设计

### 左栏

- 历史 runs 列表
- 状态、开始时间、持续时间、触发方式

### 中栏

- 本次 run 的 DAG 节点状态
- 颜色：
  - gray idle
  - blue running
  - green completed
  - red failed
  - yellow partial/skipped

### 右栏

根据选中的 node run 动态渲染：

- `Summary`
- `Input Preview`
- `Output Preview`
- `Artifacts`
- `Chart`
- `Logs`

---

## 5.4 图表与分页

### K 线 viewer

必须支持：

- 跟主界面一致的 candle chart 组件
- timeframe 切换
- duration 切换
- buy/sell marker 叠加
- hover 时显示信号理由/分数

### 大表格分页

统一 viewer 协议：

- `page`
- `pageSize`
- `total`
- `columns`
- `rows`

适用于：

- K 线表格
- signal list
- options chain
- screener candidate list

---

## 5.5 Publish 页面设计

点击“发布为策略”时：

1. 读取当前 workflow 的 `outputContract`
2. 校验是否 `publishable=true`
3. 基于 `signal_contract` 构造 `strategy template payload`
4. 自动调用策略服务创建记录
5. 自动写入 `workflow_publish_binding`

前端展示：

- 当前策略 ID
- 模板类型
- 当前在线状态
- 最近发布时间
- 一键上线/下线

---

## 6. 绑定策略自动生成设计

## 6.1 设计结论

发布策略不再由用户手工“先生成草稿，再创建绑定”。

改为：

> 由 workflow definition 的输出契约自动生成通用策略模板，再自动创建策略记录。

## 6.2 后端逻辑

`POST /strategy-studio/workflows/{workflow_id}/publish-strategy`

步骤：

1. 校验 workflow `outputContract.type`
2. 校验当前 workflow 至少存在一条成功 run
3. 提取 signal contract
4. 构造策略模板参数：
   - `workflow_id`
   - `signal_source`
   - `symbol_whitelist`
   - `signal_contract`
   - `default_quantity`
5. 调用现有策略服务创建策略
6. 保存 publish binding
7. 返回策略记录与 binding

## 6.3 模板类型

第一版统一使用：

- `strategy_studio_signal`

后续可扩展：

- `strategy_studio_signal_series`
- `strategy_studio_allocation_signal`
- `strategy_studio_exit_signal`

---

## 7. 节点输出与 artifact 设计

## 7.1 Preview Builder

后端统一提供 `preview_builder`：

- bars -> `bars_preview`
- signals -> `signal_preview`
- table -> `table_preview`
- text -> `markdown_preview`

示例：

```json
{
  "type": "bars_preview",
  "rows": 620,
  "timeRange": {
    "start": "...",
    "end": "..."
  },
  "head": [],
  "artifactId": "artifact_bars_xxx"
}
```

## 7.2 Artifact Store

artifact 存储支持：

- json
- parquet
- markdown
- chart payload

优先存在：

- 本地文件 + DB 索引

后续可扩展：

- MinIO / S3

---

## 8. 开发阶段规划

要求：每个阶段都必须带前端可见成果。

## Phase 1：Workflow Definition 替换旧 Workflows

### 后端

- 新建 `workflow_definition` 模型与表
- 新建 CRUD API
- 旧 workflow context 只做只读转换
- node registry 从 workflow-first 模型返回

### 前端

- 左侧从“策略列表”改为“工作流列表”
- 概览页替换为 workflow 基本属性编辑页
- 可以创建/复制/删除 workflow
- 可以看到 `Trend Tracker` 已经作为一个 workflow definition 加载

### 验证

- 打开 `/strategy-studio`
- 看到 workflow 列表
- 创建新 workflow
- 打开 `Trend Tracker`
- 保存 definition

---

## Phase 2：Run 模型与节点状态重构

### 后端

- 新建 `workflow_run` / `workflow_run_node`
- 运行状态不再回写 definition
- `run` API 返回新的 run 对象

### 前端

- 新增 `Run Inspector`
- 每次打开 workflow 默认看不到 completed 节点
- 选择某次 run 后才显示节点状态

### 验证

- 运行 workflow
- 返回 run 记录
- 重新打开页面，编辑态节点状态为空
- 点开历史 run，可看到本次 run 节点状态

---

## Phase 3：Artifact、分页预览、图表 viewer

### 后端

- 增加 `studio_artifacts`
- 节点输出改为 `preview + artifact`
- 增加 `preview/page/chart/download` API

### 前端

- 节点详情页改成：
  - summary
  - input preview
  - output preview
  - artifact viewer
- 大表格支持分页
- K 线信号支持图表叠加

### 验证

- `Trend Tracker` 运行后可查看 bars 分页
- 可查看 signals 分页
- 图表中能看到 buy/sell marker

---

## Phase 4：Subworkflow 与模板复用

### 后端

- 实现 `workflow.subflow`
- 支持 workflow template

### 前端

- 画布中可插入 subworkflow 节点
- 模板列表页可创建/引用模板

### 验证

- 创建“市场情绪分析”子工作流
- 在主工作流中作为节点嵌入
- 能跳转查看子 run

---

## Phase 5：发布策略自动化

### 后端

- `publish-strategy` API
- 自动创建策略记录
- 自动生成 binding

### 前端

- Publish 页面显示“发布为策略”
- 一键创建并绑定
- 一键上线/下线

### 验证

- 从 `Trend Tracker` workflow 自动生成策略记录
- 策略表新增记录
- binding 正确写回
- 上线后可消费 workflow 输出信号

---

## 9. Trend Tracker 对应工作流建议

`docs/strategy/strategy_idea/trend_tracker_strategy.pinescript`

建议拆为：

1. `source.market_bars`
2. `feature.trend_tracker_indicators`
3. `decision.trend_tracker_signal_series`
4. `output.signal_chart`
5. `output.trade_signal_batch`

这样：

- 图表展示与信号生成分开
- 一个 run 既能查看指标，也能查看信号，也能发布策略
- 后续能把 `feature.trend_tracker_indicators` 复用于别的 workflow

---

## 10. 建议的实施顺序

严格按下面顺序做，不要再在旧 workflow context 模型上继续加字段：

1. 先上 `workflow_definition` 与新列表页
2. 再上 `workflow_run` 与 `Run Inspector`
3. 再上 artifact / chart / pagination
4. 再上 subworkflow
5. 最后上 publish-strategy 自动化

如果顺序反过来，会继续把旧对象拖进新模型，最后维护成本更高。

---

## 11. 本轮开发结论

本次升级的核心不是“再补几个接口”，而是彻底完成以下范式切换：

- 从 `strategy-centric` 切到 `workflow-centric`
- 从 `definition 挂运行状态` 切到 `definition / run / artifact` 分层
- 从 `信号文本展示` 切到 `图表 + 分页 + viewer`
- 从 `手工绑定策略` 切到 `workflow 自动发布策略`

这套方案能同时覆盖：

- 选股 workflow
- 市场情绪 workflow
- 信号生成 workflow
- 可发布的策略 workflow
- 可嵌套、可复用的子工作流

这才是后续可持续扩展的 Strategy Studio 结构。
