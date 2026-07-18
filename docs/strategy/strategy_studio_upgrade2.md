# Strategy Studio 升级方案（二）：节点协议与首批节点实现

## 0. 文档定位

本文档对应：

- `20.1 第一阶段` 的技术收口
- `20.2 第二阶段` 的具体设计与修改方案

第一阶段的 workflow-first 顶层结构已经在 [strategy_studio_upgrade.md](/Users/chenyu/work/opensource/algo-trader/docs/strategy/strategy_studio_upgrade.md) 里定义。

本文件只解决一件事：

> 在 workflow-first 框架下，如何定义稳定的节点协议，并落地首批 12~15 个可运行节点。

---

## 1. 第一阶段必须冻结的基础协议

在开始实现节点之前，以下对象必须冻结，不允许边写边改：

1. `BaseNode`
2. `NodeContext`
3. `NodeRunRecord`
4. `Workflow DSL`
5. `8 个核心输出对象 schema`

这些对象是第二阶段所有节点的公共底座。

---

## 2. BaseNode 设计

## 2.1 目标

`BaseNode` 必须同时满足：

- 多输入、单输出
- 支持 research / backtest / paper / live
- 统一日志、审计、metrics、artifact
- 统一 schema 校验
- 统一错误包装
- 统一 preview 生成

## 2.2 接口定义

```python
class BaseNode(ABC):
    type: str
    category: str
    version: str
    output_type: str

    @classmethod
    @abstractmethod
    def get_definition(cls) -> "NodeDefinition":
        ...

    @abstractmethod
    async def run(self, ctx: "NodeContext", inputs: dict[str, object]) -> dict[str, object]:
        ...

    async def validate_inputs(self, ctx: "NodeContext", inputs: dict[str, object]) -> None:
        ...

    async def validate_config(self, ctx: "NodeContext") -> None:
        ...

    async def before_run(self, ctx: "NodeContext", inputs: dict[str, object]) -> None:
        ...

    async def after_run(self, ctx: "NodeContext", output: dict[str, object]) -> None:
        ...

    async def on_error(self, ctx: "NodeContext", error: Exception) -> None:
        ...

    async def build_preview(self, ctx: "NodeContext", output: dict[str, object]) -> dict[str, object]:
        ...
```

## 2.3 BaseNode 必须承担的职责

- 校验 `configSchema`
- 校验输入契约
- 统一 `run -> output -> preview -> artifact` 流程
- 统一记录 `NodeRunRecord`
- 统一 `audit event`
- 统一错误模型

## 2.4 不放进 BaseNode 的职责

- provider 细节
- 具体 prompt 文案
- 具体信号逻辑
- 某个策略的状态机

这些放到节点子类。

---

## 3. NodeContext 设计

## 3.1 目标

节点不直接创建基础设施对象，而是全部从 `NodeContext` 读取。

## 3.2 NodeContext 结构

```python
@dataclass(slots=True)
class NodeContext:
    workflow_id: str
    workflow_version: str
    run_id: str
    node_id: str
    node_type: str
    mode: Literal["research", "backtest", "paper", "live"]

    logger: StructuredLogger
    audit: AuditEmitter
    metrics: MetricsReporter
    tracer: Tracer

    redis: RedisFacade | None
    mariadb: DatabaseFacade | None
    parquet: ParquetFacade | None
    llm: LlmFacade | None

    storage: ArtifactStore
    preview_builder: PreviewBuilder
    service_locator: ServiceLocator

    clock: Clock
    market_calendar: MarketCalendar
    config: dict[str, object]
    runtime_inputs: dict[str, object]
```

## 3.3 ServiceLocator 的职责

`ctx.service_locator` 用于复用现有服务能力，而不是节点自己拼 HTTP。

建议统一暴露：

- `market_data`
- `news`
- `account`
- `risk`
- `orders`
- `strategy`
- `audit`

---

## 4. NodeRunRecord 设计

## 4.1 目标

`NodeRunRecord` 是运行态记录，不属于 workflow definition。

## 4.2 结构

```python
@dataclass(slots=True)
class NodeRunRecord:
    node_run_id: str
    run_id: str
    workflow_id: str
    node_id: str
    node_type: str
    status: Literal["queued", "running", "completed", "failed", "skipped", "cancelled"]
    started_at: datetime | None
    finished_at: datetime | None
    attempt: int

    input_preview: dict[str, object]
    output_preview: dict[str, object] | None

    input_artifact_id: str | None
    output_artifact_id: str | None

    metrics: dict[str, object]
    error: dict[str, object] | None
```

## 4.3 状态规则

- 打开 workflow editor 时不显示历史节点状态
- 只有选择某个 `run` 时，才映射出 `NodeRunRecord`
- `completed` 永远是某次 run 的状态，不是节点实例本身状态

---

## 5. Workflow DSL 设计

## 5.1 DSL 目标

DSL 必须足够稳定，以支持：

- DAG
- fan-out / fan-in
- schema 驱动表单
- 子工作流嵌入
- replay

## 5.2 Definition 结构

```json
{
  "workflowId": "wf_trend_tracker_v2",
  "name": "Trend Tracker",
  "executionProfile": {},
  "nodes": [
    {
      "nodeId": "bars-source",
      "type": "source.market_bars",
      "title": "Market Bars",
      "config": {},
      "bindings": {}
    }
  ],
  "edges": [
    {
      "edgeId": "e1",
      "fromNodeId": "bars-source",
      "fromPath": "$.data",
      "toNodeId": "indicator-pack",
      "toInputKey": "bars",
      "transform": null
    }
  ],
  "outputNodeId": "signal-batch"
}
```

## 5.3 Binding 规则

节点输入来源分 3 类：

1. 上游 edge
2. workflow runtime input
3. 常量 config

不允许节点内部偷偷读 UI 状态。

---

## 6. 八个核心输出对象 Schema

第二阶段先冻结 8 个核心输出对象，所有首批节点只能输出其中之一。

## 6.1 `market_bars`

```json
{
  "type": "market_bars",
  "data": {
    "symbol": "MNQ",
    "timeframe": "5m",
    "rows": []
  },
  "meta": {},
  "trace": {},
  "artifacts": {},
  "stats": {}
}
```

适用：

- 历史 K 线
- 回放 K 线
- 聚合 K 线

## 6.2 `market_snapshot`

适用：

- quote
- dom
- options chain
- greeks
- account/position 实时快照

## 6.3 `content_bundle`

适用：

- 新闻
- 宏观事件
- transcript
- 外部文档

## 6.4 `feature_set`

适用：

- 技术指标
- 波动率统计
- 情绪分数
- 特征缓存结果

## 6.5 `selection_result`

适用：

- 选股
- 排名
- top-N
- 候选池过滤

## 6.6 `analysis_result`

适用：

- LLM 分析
- 文本分类
- 解释
- 市场状态判断

## 6.7 `decision_result`

适用：

- 信号判断
- 风险过滤后决策
- EE 信号

## 6.8 `trade_signal_batch`

适用：

- 可发布到策略服务的标准信号序列
- 用于图表叠加和自动发布

`trade_signal_batch` 是可发布 contract。

---

## 7. 第二阶段首批节点范围

要求覆盖：

- 历史/实时
- 新闻/分析
- 信号/EE
- 风控/执行
- 账户/仓位监控

建议第一批做 14 个节点。

---

## 8. 第二阶段首批 14 个节点

## 8.1 历史 / 实时（4 个）

### 1. `source.market_bars`

输入：

- `symbol`
- `timeframe`
- `duration`

输出：

- `market_bars`

数据策略：

- 小窗口优先走 API
- 大窗口优先走本地 Parquet

### 2. `source.market_quote`

输出：

- `market_snapshot`

### 3. `source.option_chain`

输出：

- `market_snapshot`

### 4. `source.realtime_subscription`

输出：

- `market_snapshot`

说明：

- 第二阶段先支持 research/paper 的快照模式
- streaming 模式放到第四阶段

---

## 8.2 新闻 / 分析（4 个）

### 5. `content.news_fetch`

输出：

- `content_bundle`

### 6. `analysis.news_sentiment`

输入：

- `content_bundle`

输出：

- `analysis_result`

### 7. `analysis.market_regime`

输入：

- `market_bars`
- `content_bundle`

输出：

- `analysis_result`

### 8. `selector.symbol_ranker`

输入：

- `feature_set`
- `analysis_result`

输出：

- `selection_result`

---

## 8.3 信号 / EE（3 个）

### 9. `feature.indicator_pack`

输入：

- `market_bars`

输出：

- `feature_set`

说明：

- 包含 HMA / RSI / ATR / ADX / percentile 等
- `Trend Tracker` 先依赖它

### 10. `decision.signal_rule_engine`

输入：

- `feature_set`

输出：

- `decision_result`

### 11. `decision.ee_signal_engine`

输入：

- `feature_set`
- `analysis_result`

输出：

- `decision_result`

---

## 8.4 风控 / 执行（2 个）

### 12. `risk.signal_guardrails`

输入：

- `decision_result`
- `market_snapshot`
- `account_snapshot`

输出：

- `decision_result`

### 13. `execution.trade_signal_batch`

输入：

- `decision_result`

输出：

- `trade_signal_batch`

说明：

- 将内部决策结果标准化为可发布信号序列

---

## 8.5 账户 / 仓位监控（1 个）

### 14. `source.account_positions`

输出：

- `market_snapshot`

说明：

- 第二阶段先输出账户/持仓快照
- 更复杂监控聚合放第四阶段

---

## 9. Trend Tracker 的推荐拆分

`trend_tracker_strategy.pinescript` 不建议直接作为单节点长期保留。

第二阶段应拆成：

1. `source.market_bars`
2. `feature.indicator_pack`
3. `decision.signal_rule_engine`
4. `execution.trade_signal_batch`

如果为了 MVP 过渡保留 `strategy.trend_tracker`，应标记为：

- `legacy`
- `composite node`

后续由上述 4 个节点替代。

---

## 10. 后端修改方案

## 10.1 新目录建议

```text
cloud/backend/src/strategy_studio_service/nodes/
  base.py
  context.py
  contracts.py
  registry.py
  source/
  content/
  feature/
  analysis/
  selector/
  decision/
  risk/
  execution/
```

## 10.2 需要新增的核心模块

- `base.py`
  - BaseNode
  - NodeDefinition
  - NodeRunRecord

- `context.py`
  - NodeContext
  - ServiceLocator

- `contracts.py`
  - 8 个核心输出对象 schema

- `registry.py`
  - NodeRegistry
  - Definition 查询
  - schema 导出

- `preview_builder.py`
  - preview 统一生成

## 10.3 运行时修改

运行时不再只认 `node.type -> executor` 字典，而是：

1. 从 registry 取 `NodeDefinition`
2. 构造节点实例
3. 注入 `NodeContext`
4. 调 `BaseNode.run`
5. 自动生成 preview / artifact / NodeRunRecord

---

## 11. 前端修改方案

第二阶段虽然重点是节点，但仍必须同步提供前端可见能力。

## 11.1 节点注册表基础页

新增页面区域：

- 节点分类列表
- 节点详情抽屉
- 查看输入 schema / 输出 schema / config schema

目的：

- 开发阶段能直接验证“节点是否注册成功”

## 11.2 Workflow Editor 最小增强

第二阶段先不追求完整拖拽体验，但必须做到：

- 在编辑页能看到新节点类型
- 能把节点插入 workflow definition
- 能编辑节点 `config`
- 能查看节点 `output_type`

## 11.3 节点调试入口

每个节点在 Editor 中都要有：

- `查看定义`
- `调试运行`

这样第二阶段就能快速测试单节点。

---

## 12. 第二阶段测试与验收

## 12.1 后端验收

必须满足：

1. `BaseNode / NodeContext / NodeRunRecord / Workflow DSL / 8 contracts` 全部固定
2. 14 个节点完成注册
3. 至少以下 workflow 可运行：
   - Trend Tracker signal workflow
   - News sentiment workflow
   - Symbol screener workflow
4. 节点运行结果统一输出 `preview + artifact`

## 12.2 前端验收

必须满足：

1. 页面能查看节点注册表
2. 页面能把新节点插入 workflow
3. 页面能查看节点 schema
4. 页面能对单个节点做调试运行

---

## 13. 第二阶段开发顺序

建议严格按下面顺序：

1. 固化协议：BaseNode / NodeContext / NodeRunRecord / DSL / contracts
2. 先实现 registry
3. 先做 4 个 source 节点
4. 再做 feature / analysis / selector
5. 再做 decision / risk / execution
6. 最后补前端 registry 页和节点调试入口

这样顺序最稳，不会先做 UI 后补协议。
