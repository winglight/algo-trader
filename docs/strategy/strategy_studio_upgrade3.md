# Strategy Studio 升级方案（三）：Studio 集成、运行调试与增强能力

## 0. 文档定位

本文档对应：

- `20.3 第三阶段`
- `20.4 第四阶段`

前提：

- 第一阶段已完成 workflow-first 顶层模型
- 第二阶段已完成节点协议、8 个核心 output contract、首批节点

本文件专注两个问题：

1. 如何把节点系统接入 Strategy Studio 页面和运行时
2. 如何继续增强成可扩展的平台能力

---

## 1. 第三阶段目标

第三阶段必须完成以下集成：

1. 节点注册表
2. schema 驱动配置面板
3. 输入绑定面板
4. 节点调试页
5. 运行回放页

第三阶段的关键词是：

> 不是先做复杂炫目的 DAG 画布，而是把“节点定义 -> 配置 -> 绑定 -> 调试 -> 回放”这条链打通。

---

## 2. 第三阶段总体设计

## 2.1 Strategy Studio 前端结构

第三阶段前端页面拆成 5 个核心区域：

1. `Workflow List`
2. `Workflow Canvas`
3. `Node Inspector`
4. `Node Debug`
5. `Run Replay`

### Workflow List

职责：

- 列出 workflow definitions
- 搜索 / 过滤 / clone / archive

### Workflow Canvas

职责：

- 展示 DAG 结构
- 选择节点
- 编辑边

### Node Inspector

职责：

- schema 驱动配置面板
- 输入绑定面板
- 输出 contract 展示

### Node Debug

职责：

- 单节点调试运行
- 查看输入解析结果
- 查看输出 preview / artifact

### Run Replay

职责：

- 选历史 run
- 查看节点级状态
- 查看输入输出回放
- 查看信号图表

---

## 3. 节点注册表设计

## 3.1 目标

前端所有节点 UI 不再写死，而由后端 registry 驱动。

## 3.2 Node Registry 返回结构

```json
{
  "items": [
    {
      "nodeType": "source.market_bars",
      "category": "source",
      "title": "Market Bars",
      "description": "Load historical bars",
      "inputSchema": {},
      "outputSchema": {},
      "configSchema": {},
      "uiSchema": {},
      "runtime": {}
    }
  ]
}
```

## 3.3 `uiSchema` 必须包含

- 字段顺序
- 字段控件类型
- 默认值
- placeholder
- help text
- 是否高级配置

示例：

```json
{
  "fields": [
    {
      "name": "timeframe",
      "component": "select",
      "options": ["1m", "5m", "1h", "1d"]
    },
    {
      "name": "duration",
      "component": "duration_input"
    }
  ]
}
```

---

## 4. schema 驱动配置面板设计

## 4.1 核心规则

配置面板必须由 `configSchema + uiSchema` 驱动，不允许前端为每个节点写一套 JSX。

## 4.2 字段控件类型

统一支持：

- `text`
- `number`
- `boolean`
- `select`
- `multi_select`
- `json_editor`
- `symbol_input`
- `duration_input`
- `timeframe_input`
- `code_editor`
- `template_selector`
- `workflow_selector`

## 4.3 配置校验

分两层：

- 前端即时校验
- 后端 schema 严格校验

前端只负责体验，后端负责真实约束。

---

## 5. 输入绑定面板设计

## 5.1 绑定面板必须解决的问题

节点输入来源不再隐式决定，而由用户显式配置。

每个输入键都必须可选：

- `上游节点输出`
- `workflow runtime input`
- `常量`
- `表达式映射`

## 5.2 Binding UI 结构

以 `decision.signal_rule_engine` 为例：

| input key | source type | source value | transform |
| --- | --- | --- | --- |
| `features` | `edge` | `indicator-pack.$.data` | none |
| `marketRegime` | `edge` | `market-regime.$.data` | none |
| `symbol` | `runtime` | `symbol` | none |

## 5.3 表达式能力

第三阶段先支持：

- `$.path`
- `map`
- `pick`
- `constant`

不先做复杂脚本引擎。

---

## 6. 节点调试页设计

## 6.1 目标

每个节点都可以脱离整张图单独调试。

## 6.2 调试页必须展示

1. 节点定义
2. 当前配置
3. 输入绑定解析结果
4. 手工覆盖输入
5. 运行结果 preview
6. artifact 链接
7. log / audit / metrics

## 6.3 调试运行接口

- `POST /strategy-studio/nodes/{node_type}/debug-run`

输入：

- config
- resolved inputs
- runtime mode

输出：

- `NodeRunRecord`

## 6.4 前端意义

这一步是第三阶段最重要的可见成果之一。
没有节点调试页，开发节点会非常慢。

---

## 7. 运行回放页设计

## 7.1 Run Replay 的目标

回放页不是简单日志页，而是：

> 从某次 workflow run 反向查看每个节点当时到底收到了什么、产生了什么。

## 7.2 页面结构

### 左栏：Run List

- run id
- workflow version
- trigger type
- status
- startedAt / duration

### 中栏：Node Timeline / DAG State

- 节点按 DAG 展示
- 当前 run 中每个节点的状态颜色
- 可点击切换 node run

### 右栏：Node Replay Panel

- input preview
- output preview
- artifact viewer
- chart viewer
- metrics
- logs
- audit trace

## 7.3 图表回放

对于 `trade_signal_batch`：

- 叠加 K 线
- 支持 `timeframe`
- 支持 `duration`
- 支持 marker click 查看解释

---

## 8. 第三阶段后端修改方案

## 8.1 新模块

建议新增：

```text
cloud/backend/src/strategy_studio_service/ui/
  registry_service.py
  config_schema_service.py
  binding_resolution_service.py
  debug_run_service.py
  replay_service.py
```

## 8.2 新 API

### Registry

- `GET /strategy-studio/node-registry`

### Workflow 编辑

- `GET /strategy-studio/workflows/{workflow_id}`
- `PUT /strategy-studio/workflows/{workflow_id}`

### 调试

- `POST /strategy-studio/nodes/{node_type}/debug-run`
- `POST /strategy-studio/workflows/{workflow_id}/resolve-bindings`

### 回放

- `GET /strategy-studio/runs/{run_id}`
- `GET /strategy-studio/runs/{run_id}/nodes/{node_id}`
- `GET /strategy-studio/artifacts/{artifact_id}/preview`
- `GET /strategy-studio/artifacts/{artifact_id}/page`
- `GET /strategy-studio/artifacts/{artifact_id}/chart`

---

## 9. 第三阶段前端修改方案

## 9.1 画布层

即使暂时不用复杂拖拽，也必须有：

- 节点列表视图
- 边列表视图
- 节点选中高亮

后续再替换成真正的 graph editor。

## 9.2 Inspector 层

必须统一成三块：

1. `Definition`
2. `Config`
3. `Bindings`

## 9.3 Debug 层

增加：

- “调试运行节点”按钮
- 输入解析结果预览
- 输出 preview + artifact + chart

## 9.4 Replay 层

增加：

- 历史 runs 列表
- 节点状态图
- 右侧回放详情

---

## 10. 第三阶段验收

必须做到：

1. 所有节点从 registry 加载
2. 配置面板由 schema 驱动
3. 每个节点可打开调试页
4. 工作流某次 run 可回放
5. `Trend Tracker` 的历史信号可叠加在 K 线图上

---

## 11. 第四阶段目标

第四阶段增强项：

1. streaming runtime
2. 子图执行
3. 节点缓存策略
4. pipeline 模板市场
5. 审计检索与可解释性增强

第四阶段关键词是：

> 从“可编辑、可运行”升级成“可复用、可扩展、可实时化的平台”。

---

## 12. Streaming Runtime 设计

## 12.1 目标

第二、三阶段主要是 request/response 执行。

第四阶段要支持：

- 实时订阅
- 增量事件流
- 节点持续运行
- 窗口聚合

## 12.2 运行模式

新增节点运行模式：

- `stateless`
- `stateful`
- `streaming`

`streaming` 节点需要：

- state store
- checkpoint
- watermark / event time
- backpressure

## 12.3 实现建议

先不引入重框架，先在现有 runtime 中实现：

- event bus abstraction
- stream scheduler
- node state store

支持的首批 streaming 节点：

- `source.realtime_subscription`
- `transform.window_aggregate`
- `decision.signal_rule_engine`
- `execution.trade_signal_batch`

---

## 13. 子图执行设计

## 13.1 目标

允许 workflow 引用 workflow。

## 13.2 形式

新增节点：

- `control.subworkflow`

运行规则：

- 子图有独立 run id
- 父图 node run 持有子 run 引用
- 回放页可下钻

## 13.3 前端支持

画布中：

- 子图节点显示为特殊容器
- 点击可跳转模板或子工作流定义

---

## 14. 节点缓存策略设计

## 14.1 为什么第四阶段再做

缓存策略必须建立在：

- 节点 schema 稳定
- artifact store 稳定
- replay 稳定

之后才值得做。

## 14.2 缓存键模型

缓存键建议由以下组成：

- `node_type`
- `node_version`
- `config_hash`
- `resolved_input_hash`
- `runtime_mode`

## 14.3 缓存策略类型

- `none`
- `memory`
- `redis`
- `parquet`
- `db_indexed_artifact`

## 14.4 前端可见能力

节点面板增加：

- cache policy
- cache hit/miss 指标
- “跳过缓存重新运行”

---

## 15. Pipeline 模板市场设计

## 15.1 目标

支持：

- 子工作流模板
- 行业模板
- 策略模板
- 研究模板

## 15.2 模板结构

```json
{
  "templateId": "tpl_trend_tracker",
  "name": "Trend Tracker",
  "category": "signal",
  "workflowJson": {},
  "parameterSchema": {},
  "previewImage": "...",
  "author": "...",
  "version": "1.0.0"
}
```

## 15.3 前端能力

- 模板列表
- 一键安装
- 参数初始化向导
- 预览模板结构

---

## 16. 审计检索与可解释性增强

## 16.1 后端增强

新增 audit 查询维度：

- workflow id
- run id
- node id
- node type
- artifact id
- signal id

## 16.2 Explainability

对于 `analysis_result` / `decision_result` / `trade_signal_batch`：

统一支持：

- reason codes
- source references
- model metadata
- threshold values
- upstream snapshot references

## 16.3 前端展示

在 Run Replay 中新增：

- `Explain` 标签
- `Why this signal?`
- `Upstream evidence`
- `Threshold trace`

---

## 17. 第四阶段后端修改方案

新增模块建议：

```text
cloud/backend/src/strategy_studio_service/runtime/
  streaming/
    scheduler.py
    state_store.py
    checkpoint.py
    event_bus.py
  cache/
    cache_policy.py
    cache_store.py
  templates/
    marketplace.py
    installer.py
  explain/
    explanation_builder.py
```

---

## 18. 第四阶段前端修改方案

必须提供的前端可见成果：

1. streaming 节点状态页
2. 子图节点可跳转
3. cache hit/miss 展示
4. 模板市场页
5. explainability 面板

不允许只有后端增强而无前端入口。

---

## 19. 第三、四阶段开发顺序

建议顺序：

### 第三阶段

1. registry API
2. schema-driven config panel
3. binding panel
4. node debug page
5. run replay page
6. chart overlay

### 第四阶段

1. subworkflow
2. cache policy
3. streaming runtime
4. template marketplace
5. explainability + audit search

---

## 20. 最终落地结论

后续的 Studio 迭代不应再围绕“把旧页面做得更顺一点”，而应围绕以下固定路线：

1. 第一阶段：workflow-first 顶层模型
2. 第二阶段：节点协议 + 首批节点
3. 第三阶段：registry / config / binding / debug / replay
4. 第四阶段：streaming / subworkflow / cache / template market / explainability

其中第三、四阶段的关键验收标准不是接口数量，而是：

- 页面是否能直接看到节点定义
- 节点是否能单独调试
- 某次 run 是否能回放
- K 线信号是否能图表化解释
- 子图和模板是否能真正复用

只有做到这些，Strategy Studio 才算从 MVP 进入真正可扩展的平台阶段。
