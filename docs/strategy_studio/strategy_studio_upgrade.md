# 新一代 Strategy Studio 设计与落地实施研究报告

## 执行摘要

本次重构的核心目标是：把 **Strategy Studio** 从“在前端拖拽实现策略逻辑/订单流程”的方向，收敛为“**策略配置与部署平面（control plane）**”，用 **事件驱动（Redis Pub/Sub）+ 代码插件（Python/JS）** 来承载信号逻辑，并把可变部分限定在 **数据订阅、信号逻辑代码、风控配置** 三块；运行仍然复用既有 Strategy / Risk / Orders 服务的职责边界，不在 Studio 里重复实现订单生命周期。该定位与仓库中既有的 Strategy Studio 架构文档（“不负责下单、只负责产出信号/编排”）一致，可在现有基础上演进而非推倒重来。fileciteturn41file0

落地后的关键变化可以概括为十点：

- **统一 Spec**：新增（或固化）`DataSubscriptionSpec / HistoricalStorageSpec(月度 parquet) / RealtimeCacheSpec(Redis) / CodeInjectionSpec / StageGraphSpec / RiskManagementSpec / ExecutionWiringSpec`，并将所有运行时输入输出标准化为一组对象（`MarketEvent / DataBundle / GateResult / TradeSignal / RiskScore / ExitSignal / OrderIntent ...`），用 JSON Schema（建议 Draft 2020-12）做校验与版本化。citeturn6search0  
- **Market Data Service**：实时数据只进 Redis（带 TTL），历史 K 线通过 backfill 写入“**按 timeframe、按自然月**”的 parquet；当前月支持增量补齐到“最新时间”。仓库中 `HistoricalDataProvider` 已经按 `YYYYMM_symbol_timeframe.parquet` 存储并做月度合并，是良好起点。fileciteturn26file0  
- **Strategy Service**：把“warmup（历史初始化）”与“realtime（实时事件处理）”严格分离；引入 **Stage Graph Runtime**，每个节点支持多输入但只有一个输出，节点内可调用代码插件/风控服务/数据订阅结果；并增强运行时状态存储、触发策略与可观测性。节点化/流式执行的方向与仓库已有的 Strategy Studio upgrade 设计文档一致。fileciteturn11file0turn12file0  
- **Risk Service**：从“允许/拒绝（bool）”扩展为“**置信度评分 [0,1]** + 可解释因子”，并通过订阅模型产出 `RiskScore / ExitSignal`；同时保持现有 Exit Engine 能力可复用/平滑迁移。风险服务已具备订阅市场数据与发布指标/告警/退出摘要的基础设施。fileciteturn52file0turn34file0  
- **Orders Service**：新增对 `OrderIntent` 的 Redis 订阅（以及幂等执行、失败重试、风控退出信号处理）；Orders 侧已有全局熔断键与大量“去重/保护”逻辑，可作为安全底座。fileciteturn50file0  
- **Redis wiring**：按服务边界定义频道（topics）与 key 规范；需正视 Redis Pub/Sub 的 **at-most-once** 语义（丢消息可能），对关键链路（OrderIntent、ExitSignal）必须做幂等与补偿，必要时可在 Spec 中允许切换到 Streams（可选增强）。citeturn5search0  
- **插件沙箱**：Node `vm` 明确“不是安全机制”，因此 JS 插件不应在主进程直接 `vm.runInContext` 执行；应使用进程/容器级隔离与资源限制（Docker `--memory/--cpus` 等）。Python 动态执行同样要避免“把 `eval/exec` 当沙箱”，需要隔离与审计。citeturn7search0turn8search0turn10search7  
- **前端改造**（ati-frontend）：复用现有 StrategyStudio DAG 编辑器（已基于 `@xyflow/react` 的节点图），新增“数据源面板 / 插件面板 / Gate 与 Risk 面板 / Signal 与 Intent 面板 / 运行状态面板”。fileciteturn36file0turn37file0  
- **分阶段交付**：建议以“最小可跑（MVP）→ 确定契约 → 接入实时/回测 → 风控评分与退出 → 稳定性与观测 → 上线灰度”推进，并通过 feature flag 与版本化 Spec 做回滚。citeturn6search1  
- **端到端示例**：报告末尾给出 Mermaid 时序图、一个 StrategySpec YAML 示例与 Python/JS 插件骨架，便于快速落地验证。

---

## 现状盘点与差距

### 现有仓库中已具备的关键基建

**Strategy Studio 的定位与 DAG 模型**  
仓库文档明确：Strategy Studio 是“策略工作台”，负责策略配置/信号生成/验证，但 **不负责直接下单**；其结果由 Strategy Service/Risk Service/Orders Service 接管执行链路。这与本次重新定位方向一致。fileciteturn41file0  
同时，后端 `strategy_studio_service` 已具备工作流定义与默认 workflow（例如 `trend-tracker-v1`），且节点定义中已经出现多数据源（market bars、gate/strategy/signal 节点）的雏形，说明“节点化 + 图执行”并非从零开始。fileciteturn43file0

**Strategy Service 已经在消费 Strategy Studio 的信号**  
`strategy_service/application.py` 中已经实现了 trade signal listener，会订阅 `strategy_studio_signal_channel` 并将消息 dispatch 给目标策略（`strategy_type="strategy_studio_signal"`）。这为“Studio 只发布事件，Strategy 负责执行”的 Control Plane → Runtime 模式提供了现成挂载点。fileciteturn57file0  
此外，`src/strategies/strategy_studio_signal_strategy.py` 已作为信号策略模板存在，可继续作为“通用执行策略壳”或被新 StageGraphStrategy 替代。fileciteturn30file0

**市场数据月度 parquet 的基础已在**  
`src/market_data/storage.py` 的 `HistoricalDataProvider.cache_bars()` 已按自然月聚合并写入 `YYYYMM_symbol_timeframe.parquet`，并在写入时做合并去重（按 timestamp 排序）——这与“历史数据按月份存 parquet”的目标高度一致。fileciteturn26file0  
回填脚本 `scripts/data/run_backfill.py` 已能按时间区间拉取并调用 `HistoricalDataProvider` 落盘；目前主要差距是“回填窗口必须是自然月整数倍/当前月增量更新规则”的约束还未强制。fileciteturn29file0turn27file0

**Risk/Orders 已有可复用安全机制**  
Risk Service 已实现订阅市场数据、维护内部状态、发布 risk metrics/alerts/exit summary，并且内置 Exit Engine 的 intent 记录与去重/冷却机制，为“RiskScore/ExitSignal 事件化”奠基。fileciteturn52file0turn34file0  
Orders Service 已实现若干风险保护与幂等/防重复提交（例如基于 command_id 的去重与 global risk gate 键），这对“OrderIntent 事件驱动”至关重要。fileciteturn50file0

### 与目标架构的关键差距

- **Spec 与数据契约尚未统一**：后端 `schemas.py` 目前以“workflow + node config”方式组织，但缺少本次要求的：`DataSubscriptionSpec / HistoricalStorageSpec / RealtimeCacheSpec / CodeInjectionSpec / RiskManagementSpec / ExecutionWiringSpec` 的明确分层与版本化校验。fileciteturn43file0turn42file0  
- **实时与历史的数据处理语义仍混杂**：回放/历史注入与实时订阅在运行链路中仍容易走同一入口（你已指出“不合理”），需要通过 StageGraph runtime 强制区分 warmup vs realtime，并定义“warmup 只用于状态初始化、不可产生交易”之类的语义约束。fileciteturn12file0  
- **Pub/Sub 的可靠性缺口**：Redis Pub/Sub 为 at-most-once（网络抖动/订阅者重启会丢消息），如果将 OrderIntent/ExitSignal 完全依赖 Pub/Sub，必须在 Orders/Risk/Strategy 侧强制幂等与补偿（或允许 Streams）。citeturn5search0  
- **插件执行安全边界不足**：Node 的 `vm` 不可作为安全沙箱；Python 的动态执行也不宜在主进程直接 `exec` 未受信任代码；需要设计 Plugin Host 与资源/权限限制。citeturn7search0turn8search0turn10search7  
- **前端面板仍偏“工作流运行/节点调试”**：需要增加对交易域（订阅、Gate、Risk、Signal、Intent、Exit）的展示与审计视图。fileciteturn36file0turn37file0  

---

## 目标架构与关键设计原则

### 服务边界与责任拆分

延续仓库既有的“Studio 不下单”原则，建议采用如下拆分（其中 Studio 为控制平面，Strategy/Risk/Orders 为数据与执行平面）：fileciteturn41file0turn57file0  

- **Market Data Service**：  
  负责外部行情接入、实时事件发布、实时缓存（Redis TTL）、历史回填（backfill）与历史存储（按月 parquet）。
- **Strategy Service**：  
  负责加载 StrategySpec、构建 Stage Graph Runtime、调用代码插件生成 `TradeSignal`，并将信号转换为 `OrderIntent`（或调用 Risk gating 后再产出 Intent）。
- **Risk Service**：  
  负责订阅必要数据（市场/账户/仓位/策略意图），输出 `RiskScore ∈ [0,1]` 与 `ExitSignal`，并提供策略可配置的聚合/阈值策略。
- **Orders Service**：  
  负责接收 `OrderIntent`、在本地进行幂等与风控门禁（包含全局熔断）、并提交到券商/模拟撮合，同时发布 order status/fills。
- **Strategy Studio（后端 + 前端）**：  
  负责编辑/保存/版本化 StrategySpec、上传/管理插件代码、部署/下线 workflow，并提供运行状态/审计/回测入口。

### “事件驱动 + 代码插件”的约束与推导

- **事件驱动通信**：Redis Pub/Sub 很适合市场事件与信号广播，因为发布者与订阅者解耦；但其 delivery 语义为 at-most-once，因此关键链路要建立幂等与补偿机制（例如 OrderIntent 添加 `intent_id` 并在 Orders 做去重；必要时要允许 Streams）。citeturn5search0  
- **实时缓存 TTL**：Redis `EXPIRE` 将 key 变为“易失 key”，到期 automatically deleted；适合“最近 N 分钟”的 bars/dom/ticker 快照缓存。citeturn4search0  
- **插件隔离**：  
  - JS：Node `node:vm` 明确不是安全机制，不能用于运行不受信任代码；必须隔离到独立进程/容器（并限制资源/网络/文件系统）。citeturn7search0turn8search0  
  - Python：官方与社区均持续强调对动态执行/限制 builtins 不能当作安全机制（2026-03 CPython checkins 甚至专门补充 warning），因此应采用容器隔离 + 资源限制 + 审计的 Plugin Host。citeturn10search7turn8search0  

### 现有模块到目标服务的映射与需要改动的文件

下表以“目标服务 → 当前仓库模块 → 需要改造点 → 具体文件”为主线（**不是新旧对比**，而是落地清单）。文件路径均来自两个仓库现有实现或需要新增的落点。

| 目标服务 | 当前模块/入口 | 必改点（摘要） | 需要修改/新增的文件（精确路径） |
|---|---|---|---|
| Market Data Service | 月度历史存储/回填脚本已存在 | 强制自然月 backfill 规则；当前月增量；实时只入 Redis；历史仅 backfill 落 parquet；统一 key/topic/spec | `src/market_data/storage.py`fileciteturn26file0；`scripts/data/run_backfill.py`fileciteturn29file0；`src/common/market_data/history_chunks.py`fileciteturn27file0；`src/market_data/service.py`（存在与需要调整）fileciteturn53file0；`src/market_data/config.py`fileciteturn54file0 |
| Strategy Service | 已监听 strategy studio trade signals | 新增 StageGraph runtime；warmup/realtime 分离；代码插件加载；输出 OrderIntent；支持 Spec 部署事件 | `src/strategy_service/application.py`fileciteturn57file0；（新增）`src/strategy_service/stage_graph/*`；（新增）`src/strategy_service/plugin_host/*`；（修改）`src/strategies/strategy_studio_signal_strategy.py` 或新增 `StageGraphStrategy`fileciteturn30file0 |
| Risk Service | 已有 exit engine、订阅、发布 summary | 输出 RiskScore [0,1]；聚合规则；订阅模型从 Spec 注入；发布 ExitSignal；与 Orders 的 wiring 调整 | `src/risk_service/service.py`fileciteturn52file0；`src/risk_service/config.py`fileciteturn34file0；`docs/risk_service/*`（更新文档）fileciteturn31file0turn32file0 |
| Orders Service | 现有服务具备 gate/去重/执行 | 新增 OrderIntent subscriber；消费 ExitSignal；持久化/幂等/重试；与现有执行路径映射 | `src/orders/application.py`fileciteturn47file0；`src/orders/service.py`fileciteturn50file0；（新增）`src/orders/intent_consumer.py`；（新增）`src/orders/schemas_intent.py` |
| Strategy Studio（后端） | 已有 API 与 schemas/workflow defs | 扩展 Spec 模型；插件上传/版本管理；部署事件发布；运行/审计接口 | `src/strategy_studio_service/api.py`fileciteturn42file0；`src/strategy_studio_service/schemas.py`fileciteturn43file0；（新增）`src/strategy_studio_service/spec_store.py`；（新增）`src/strategy_studio_service/plugin_store.py` |
| Strategy Studio（前端，ati-frontend） | 已有 node graph + API types | 新增交易域节点类型、Spec 编辑器、插件面板、Gate/Risk/Signal/Intent 面板、运行状态与审计 | `src/pages/StrategyStudioPage.tsx`fileciteturn36file0；`src/services/strategyStudioApi.ts`fileciteturn37file0；（新增/调整）`src/components/StrategyStudio/*`（按现有项目结构落地）fileciteturn36file0 |

---

## 数据契约与 Spec 定义

### 设计原则

- **Spec 只描述“输入/阶段/阈值/配置/代码注入点”，不描述策略逻辑本身**：信号逻辑由 Python/JS 插件代码承载（支持热加载或重启加载）。该点与现有 Strategy Studio “workflow + nodes”很契合，只是把核心信号计算从“节点表达式”迁移到“代码节点”。fileciteturn43file0turn11file0  
- **每个节点多输入、单输出**：符合你最新约束，也与仓库 upgrade 文档里的节点抽象一致。fileciteturn11file0turn12file0  
- **所有对象可 JSON Schema 校验**：建议以 JSON Schema 2020-12 为方言，便于 `$defs` 复用与版本化。citeturn6search0turn6search1  

### 标准对象（Runtime DTO）

以下给出关键对象的 **JSON Schema 示例**（节选，建议放入 `algo-trader/src/common/schemas/*`，并在 Studio/Strategy/Risk/Orders 共用同一份 schema）。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:winglight:trade:schemas:MarketEvent",
  "title": "MarketEvent",
  "type": "object",
  "required": ["event_id", "type", "symbol", "ts", "payload"],
  "properties": {
    "event_id": {"type": "string", "minLength": 8},
    "type": {"type": "string", "enum": ["bar", "ticker", "dom", "news", "calendar", "custom"]},
    "symbol": {"type": "string"},
    "timeframe": {"type": ["string", "null"], "description": "e.g. 1m/5m/1h/1d; null for non-bar events"},
    "ts": {"type": "string", "format": "date-time"},
    "source": {"type": ["string", "null"], "description": "market_data_service/news_service/etc"},
    "payload": {"type": "object"},
    "trace": {
      "type": "object",
      "properties": {
        "workflow_id": {"type": ["string", "null"]},
        "run_id": {"type": ["string", "null"]},
        "node_id": {"type": ["string", "null"]},
        "correlation_id": {"type": ["string", "null"]}
      },
      "additionalProperties": true
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:winglight:trade:schemas:TradeSignal",
  "title": "TradeSignal",
  "type": "object",
  "required": ["signal_id", "symbol", "action", "confidence", "ts"],
  "properties": {
    "signal_id": {"type": "string"},
    "symbol": {"type": "string"},
    "action": {"type": "string", "enum": ["buy", "sell", "close", "hold"]},
    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
    "timeframe": {"type": ["string", "null"]},
    "ts": {"type": "string", "format": "date-time"},
    "reason": {"type": ["string", "null"]},
    "features": {"type": "object", "additionalProperties": true},
    "limits": {
      "type": "object",
      "properties": {
        "max_position": {"type": ["number", "null"]},
        "cooldown_s": {"type": ["number", "null"]}
      },
      "additionalProperties": false
    },
    "trace": {"$ref": "urn:winglight:trade:schemas:MarketEvent#/$defs/trace"}
  },
  "$defs": {
    "trace": {
      "type": "object",
      "properties": {
        "workflow_id": {"type": ["string", "null"]},
        "run_id": {"type": ["string", "null"]},
        "decision_trace_id": {"type": ["string", "null"]}
      },
      "additionalProperties": true
    }
  },
  "additionalProperties": false
}
```

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:winglight:trade:schemas:RiskScore",
  "title": "RiskScore",
  "type": "object",
  "required": ["risk_id", "scope", "score", "ts"],
  "properties": {
    "risk_id": {"type": "string"},
    "scope": {"type": "string", "enum": ["global", "symbol", "strategy", "workflow"]},
    "symbol": {"type": ["string", "null"]},
    "workflow_id": {"type": ["string", "null"]},
    "score": {"type": "number", "minimum": 0.0, "maximum": 1.0},
    "factors": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["name", "score"],
        "properties": {
          "name": {"type": "string"},
          "score": {"type": "number", "minimum": 0.0, "maximum": 1.0},
          "detail": {"type": ["object", "null"], "additionalProperties": true}
        },
        "additionalProperties": false
      }
    },
    "ts": {"type": "string", "format": "date-time"}
  },
  "additionalProperties": false
}
```

> 说明：RiskScore 使用 `[0,1]` 的连续值以保留置信度（你提出的要求），并可拆解 factors 以便 UI 展示可解释性；Risk Service 本身已发布 metrics/alerts/exit summary 的基础设施，可新增此类 message type。fileciteturn52file0turn34file0  

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "urn:winglight:trade:schemas:OrderIntent",
  "title": "OrderIntent",
  "type": "object",
  "required": ["intent_id", "symbol", "side", "quantity", "order_type", "ts"],
  "properties": {
    "intent_id": {"type": "string"},
    "symbol": {"type": "string"},
    "side": {"type": "string", "enum": ["buy", "sell"]},
    "quantity": {"type": "number", "exclusiveMinimum": 0},
    "order_type": {"type": "string", "enum": ["market", "limit", "stop", "stop_limit"]},
    "limit_price": {"type": ["number", "null"]},
    "time_in_force": {"type": "string", "default": "DAY"},
    "reduce_only": {"type": "boolean", "default": false},
    "source": {"type": "string", "enum": ["strategy", "risk", "manual", "studio"]},
    "workflow_id": {"type": ["string", "null"]},
    "strategy_id": {"type": ["string", "null"]},
    "risk": {
      "type": "object",
      "properties": {
        "risk_score": {"type": ["number", "null"], "minimum": 0.0, "maximum": 1.0},
        "threshold": {"type": ["number", "null"], "minimum": 0.0, "maximum": 1.0}
      },
      "additionalProperties": true
    },
    "ts": {"type": "string", "format": "date-time"},
    "trace": {"type": "object", "additionalProperties": true}
  },
  "additionalProperties": false
}
```

> 说明：Orders Service 已具备多处“幂等/保护/全局 gate”逻辑（例如全局熔断键与防重复提交），可将 `intent_id` 作为第一等幂等键；否则在 Pub/Sub 丢消息或重复投递场景下会出现不可控行为。fileciteturn50file0turn5search0  

### 核心 Spec（StrategySpec v0）

建议在 Studio 存储/发布的顶层 Spec 采用 YAML（人类可读），并在后端持久化时同时保存“规范化 JSON + schema version + hash”。

下面给出 **结构定义建议**（字段可裁剪，但建议保留版本与可扩展性）：

- `DataSubscriptionSpec`：定义数据源（symbol、timeframe、streams）、warmup 窗口、实时通道与历史来源（disk path / provider）。  
- `HistoricalStorageSpec`：定义月度 parquet 的根目录、命名规则、回填约束（自然月）、当前月增量策略。  
- `RealtimeCacheSpec`：定义 Redis keys、list 长度、TTL。Redis EXPIRE 可用于 TTL。citeturn4search0  
- `CodeInjectionSpec`：定义插件 artifact（inline/script/git blob/registry）、语言、入口函数、依赖、资源限制与签名。  
- `StageGraphSpec`：定义节点与边（多输入、单输出），节点类型包含数据输入、gate、risk、signal(code)。  
- `RiskManagementSpec`：定义 risk subscriptions、评分聚合、阈值、exit policies。  
- `ExecutionWiringSpec`：定义 Redis topics（Pub/Sub 或可选 Streams）、消息路由与 mapping（TradeSignal → OrderIntent）。

---

## 服务改造与实现细节

本节按服务给出 **可直接开工的实现方案**，并明确将改动落到仓库已有文件/新增文件上。

### Market Data Service

#### 历史 backfill 与月度 parquet 规则

**现状可复用点**：`HistoricalDataProvider.cache_bars()` 已按月份分组并写入单文件 `YYYYMM_symbol_timeframe.parquet`，同时会合并旧文件并去重排序。fileciteturn26file0  
**现状缺口**：回填脚本可以传任意 start/end，因此“必须是自然月整数倍”未被强制；另外“当前月”的数据需要持续补齐。fileciteturn29file0turn27file0  

**改造建议（落地规则）**：

- **回填请求规范化**（新增函数 `normalize_backfill_range()`，落在 `src/common/market_data/history_chunks.py` 或新文件 `src/market_data/backfill_rules.py`）：  
  - 对历史月份：`start` 必须对齐到 month start；`end` 必须对齐到 month end；跨度是整月整数倍。  
  - 对当前月份：允许 `end = now`（或 now 向下取整到 bar timeframe 边界），以支持增量更新。  
- **回填执行分层**：  
  - 外层“按月切片”（强制自然月规则）  
  - 内层“按 provider 限制做 chunk ranges”（沿用 `iter_chunk_ranges` 的限制：最大 bars、最大 duration 等）。fileciteturn27file0  
- **不包含 DOM backfill**：保持现状（`HistoricalDataProvider` 仅 bars），并在 backfill API 层明确拒绝 dom 类型。

**需要修改文件**：  
- `scripts/data/run_backfill.py`：加入 month range 归一化；当前月增量模式；写入成功后输出 summary。fileciteturn29file0  
- `src/common/market_data/history_chunks.py`：增加“按月切片 + chunk ranges”工具函数（或拆出新模块）。fileciteturn27file0  
- `src/market_data/storage.py`：补充“只允许月粒度文件名/目录约束”的断言与更清晰的错误信息（当前错误提示仍带 legacy 目录结构痕迹）。fileciteturn26file0  

#### 实时 Redis 缓存：keys、list 长度、TTL

建议把实时缓存规范化为 `RealtimeCacheSpec`，核心点是：**每个 (symbol, timeframe, stream) 映射到一个 Redis key**，存储最近 N 条事件，使用 `EXPIRE` 或写入时刷新 TTL。Redis `EXPIRE` 语义可确保 key 到期自动删除，适合“最近窗口”。citeturn4search0  

推荐 key 规范（示例）：

- bars：`md:bars:{symbol}:{timeframe}`（list，右进 `RPUSH`，超长 `LTRIM`）  
- ticker：`md:ticker:{symbol}`（string/hash，可存 last snapshot）  
- dom：`md:dom:{symbol}`（hash 或 string json；如需保留 N 条快照则 list）  
- health：`md:health:{symbol}`

需要注意：Redis Pub/Sub 与 keyspace 无关；频道命名应包含环境前缀，避免跨环境串台。citeturn5search0  

**需要修改文件**：  
- `src/market_data/service.py`：  
  - 禁止“实时流 + persistence worker 写 parquet”混用（如果当前存在，需在 settings 中显式关闭，或将 live persistence 转入独立 feature flag/独立目录）。fileciteturn53file0  
  - 将 redis keys/TTL/list length 抽出至 `RealtimeCacheSpec`，并允许 per-subscription 覆盖（例如 DOM 只保留 200 条，bars 保留 2000 条）。  
- `src/market_data/config.py`：  
  - 扩展可订阅 timeframe（至少补齐 5m/15m/30m/4h 等），避免把 5m 强行归一到 1m（当前存在 `_SUPPORTED_BAR_TIMEFRAMES` 的限制）。fileciteturn54file0  

#### Pub/Sub topics（市场事件）

建议对外暴露统一的频道规范给 `DataSubscriptionSpec` 使用（通过 `ExecutionWiringSpec` 注入前缀、环境），例如：

- `md.bar.{symbol}.{timeframe}`  
- `md.ticker.{symbol}`  
- `md.dom.{symbol}`  
- `md.news` / `md.calendar`

同时保留现有 channel prefix/配置方式，避免影响既有策略订阅（Strategy Service 当前依赖 `market_data_*_channel` 配置与 resolver）。fileciteturn57file0  

---

### Strategy Service

#### warmup 与 realtime 的严格分离

Strategy Service 目前已经具备 market data bootstrapper、pubsub listener 与策略 runner 的运行体系，并且已经对外提供 trade signal channel 的桥接。fileciteturn57file0  
本次改造的关键是把 StageGraph runtime 引入，且强制：

- **Warmup 阶段**：只读历史（parquet backfill + 必要的 redis 快照），只允许更新节点状态，不允许产生 OrderIntent（可允许产生 debug signal）。  
- **Realtime 阶段**：只消费实时 MarketEvent（pubsub），允许产生 TradeSignal/OrderIntent，且必须经过 Gate/Risk 阈值。  
- **Replay/Backtest**：属于“历史事件驱动”，但语义上仍分为 warmup window（初始化）和 replay window（产出 signal 的区间），可复用同一 runtime，但入口不同（避免“历史注入走实时入口”的混乱）。该思想与仓库 upgrade3 文档讨论的“流式/回放执行差异”一致。fileciteturn12file0  

#### StageGraph runtime（多输入、单输出节点）

建议新增模块：`src/strategy_service/stage_graph/`，包含：

- `graph_spec.py`：StageGraphSpec（nodes/edges/trigger policy）  
- `node_base.py`：统一 BaseNode（inputs: dict[str, Any], output: Any），并约束单输出（与现有节点化设计一致）fileciteturn11file0  
- `runtime.py`：GraphRuntime（state store、订阅触发、事件路由、metrics）  
- `node_types/`：内建节点类型  
  - `InputBarsNode`（历史/实时 bars）  
  - `GateNode`（趋势限制、FOMC 时间窗、情绪阈值等，输出 GateResult）  
  - `RiskNode`（调用 Risk Service，输出 RiskScore）  
  - `SignalCodeNode`（调用插件，输出 TradeSignal）  
  - `IntentMapperNode`（TradeSignal → OrderIntent）

**触发策略（Node Trigger Policies）**  
建议支持三类 trigger：

1. `on_event(stream=bar/ticker/dom/news/calendar)`：市场事件到达触发。  
2. `on_schedule(cron/interval)`：定时刷新 gate（例如每 5 分钟更新趋势判定）。  
3. `on_dependency(node_id)`：上游节点产出变化触发下游（带 debounce）。

在 Pub/Sub 语义下，Strategy Service 必须容忍消息丢失，因此 runtime 应支持“周期性 state refresh”（例如每 X 秒从 Redis key 拉最新快照做纠偏），并在重要节点上记录 “last_processed_event_ts”。citeturn5search0turn4search0  

#### CodeInjectionSpec：动态加载与热更新

建议在 Strategy Service 增加 **Plugin Host 管理器**（`src/strategy_service/plugin_host/`）：

- 支持 `python` 与 `js` 两类 plugin runtime；  
- 每个 plugin 有 version/hash；  
- StrategySpec 部署时，Strategy Service 拉取 plugin artifact 并加载到隔离执行环境；  
- 热更新策略（可选）：  
  - **safe reload**：新版本加载成功后切换；旧版本保留一段时间支持回滚；  
  - 发生异常时自动降级到上一版本。

由于 Node `vm` 不是安全机制，不要在 Strategy Service 进程直接运行 JS；建议最小可行方案是：  
- Python 插件：独立子进程（或同进程但强限制，推荐进程隔离）；  
- JS 插件：独立 node 子进程或独立 sidecar 容器。citeturn7search0turn8search0turn10search7  

#### StrategySpec 部署事件的接入

建议新增 Redis topic：`studio.spec.deploy`（或 `strategy.spec.deploy`），由 Strategy Studio 发布“启用/停用/更新 spec”。Strategy Service 在 `application.py` 的 lifespan 中注册 listener（类似现有 trade signal listener），收到后：

- 校验 Spec（JSON Schema）citeturn6search0  
- 建立/更新 StageGraph runtime 实例  
- 调用 market data bootstrapper 确保订阅（已存在确保订阅逻辑）fileciteturn57file0  
- 启动/停止相关策略实例（按 workflow_id）

---

### Risk Service

Risk Service 目前是“Orchestration layer + RiskEngine + ExitEngine”，并且已支持市场数据订阅、风险事件发布、Exit summary 发布与策略 intent 处理。fileciteturn52file0  
本次需要在 **不破坏现有能力** 的前提下扩展：

#### 风险输出从 bool → score [0,1]

新增两类输出事件（Redis publish）：

- `RiskScore`：范围 `[0,1]`，并携带 factors。  
- `ExitSignal`：可作为 Orders 的被动退出触发（close/reduce），也可仅作为策略 gate 输入。

聚合建议（实现简单且可解释）：

- 单因子得分：`s_i ∈ [0,1]`  
- 聚合：  
  - **保守型**：`score = Π s_i`（任一因子低会显著降低整体）  
  - **最弱项**：`score = min(s_i)`（最易解释）  
  - **加权**：`score = Σ w_i s_i`（需 w 配置）

阈值应用：  
- Strategy（或 workflow）配置 `accept_threshold`（例如 0.7），当 `RiskScore < threshold` 时 Gate fail；当低于 `exit_threshold` 时触发 ExitSignal。

#### 订阅模型与配置注入

建议 Risk Service 也订阅 `studio.spec.deploy`，按 workflow_id 维护运行配置：

- 订阅哪些 symbol/timeframe/streams（可能复用现有 market data bootstrapper 机制）。fileciteturn52file0  
- 计算哪些因子：仓位限制、交易频率、全局风险、趋势/新闻情绪等（其中趋势/情绪可由外部事件或策略节点输出，再作为 risk input）。

Risk Service settings 中已有 channels（alerts/metrics/exit_summary），可新增：

- `risk.score.channel`（默认 `risk.score`）  
- `risk.exit_signal.channel`（默认 `risk.exit`）

并保留现有 `exit_summary_channel` 作为 UI 观测入口。fileciteturn34file0turn52file0  

---

### Orders Service

Orders Service 现有实现里已经包含全局风险门禁、订单提交去重、以及与风险相关的多个保护机制（例如 redis keys `risk:global:halt:*`）。fileciteturn50file0  
本次建议把 Orders Service 扩展为：

#### 订阅 OrderIntent 并映射到现有下单路径

新增 Redis consumer（Pub/Sub）：

- 订阅：`orders.intent`（或按环境前缀）  
- 消息：`OrderIntent`（必须带 `intent_id`）  
- 执行：调用现有订单提交函数（内部可能已形成 `submit_order`、`place_order` 等路径），并沿用既有幂等逻辑（command_id/intent_id）。

同时订阅可选：

- `risk.exit`：收到 ExitSignal 直接转换为“平仓/减仓 OrderIntent”（source=risk），并进入同一幂等执行链路。

> 注意：Pub/Sub at-most-once 会导致 intent 丢失，因此 Orders 落地必须：  
> 1) 幂等；2) 允许 Strategy/Risk 侧重复发布；3) 失败重试与死信（可写入 Redis list/stream 作为补偿）。citeturn5search0turn4search0  

---

### Strategy Studio Service（后端）

`src/strategy_studio_service/api.py` 已提供 workflows、runs、templates 等 API。fileciteturn42file0  
`schemas.py` 已定义 workflow nodes/edges，并内置默认 workflow。fileciteturn43file0  

需要新增/扩展的部分：

- `StrategySpec` 存储与版本管理：  
  - 保存 YAML 原文 + 规范化 JSON + schema_version + hash  
  - 维护 active spec 列表与 deployment history  
- 插件管理：  
  - 上传（或引用 git blob）  
  - 版本化（hash）  
  - 签名/校验（至少 sha256）  
- 部署通道：  
  - 发布 `studio.spec.deploy`（payload：workflow_id、spec_hash、action=deploy/undeploy、effective_at）  
  - 发布 `studio.plugin.update`（如需）  
- 运行观测：  
  - 聚合 Strategy/Risk/Orders 的状态流（以便 UI 展示）

---

## 交付计划、测试、部署与示例

### 迭代路线与里程碑

下面给出一个 **可执行的阶段计划**（以两周一个 sprint 为粒度；可按团队速度压缩/拉长）。

```mermaid
gantt
  title Strategy Studio 重构里程碑
  dateFormat  YYYY-MM-DD
  axisFormat  %m/%d

  section 规范与契约
  Spec v0 + JSON Schema + 校验库           :a1, 2026-04-06, 14d
  Redis topics/key 规范 & ExecutionWiring :a2, 2026-04-06, 14d

  section Market Data
  月度 backfill 规则强制 + 当前月增量       :b1, 2026-04-20, 14d
  RealtimeCacheSpec + 仅 Redis 实时缓存     :b2, 2026-04-20, 14d

  section Strategy
  StageGraph runtime MVP（Input→Code→Signal） :c1, 2026-05-04, 14d
  warmup/realtime 分离 + 状态存储/触发策略     :c2, 2026-05-18, 14d
  插件 Host（Python/JS）+ 热更新/回滚         :c3, 2026-06-01, 14d

  section Risk & Orders
  RiskScore[0,1] + 聚合/阈值 + ExitSignal     :d1, 2026-06-15, 14d
  Orders Intent Subscriber + 幂等/补偿         :d2, 2026-06-29, 14d

  section Studio Frontend
  Spec/插件面板 + Gate/Risk/Signal/Intent UI  :e1, 2026-05-18, 28d

  section 验收与上线
  回测/仿真/联调 + 观测告警 + 灰度发布         :f1, 2026-07-13, 21d
```

### 测试策略

- **单元测试（Unit）**：  
  - JSON Schema 校验：Spec 与 DTO 的 validate（边界值、缺字段、非法 enum）。citeturn6search0  
  - StageGraph runtime：拓扑排序、触发策略、状态存储一致性、幂等处理。fileciteturn11file0turn12file0  
  - Plugin Host：超时、内存限制、输出校验、异常隔离（确保不会影响主进程）。citeturn8search0turn7search0  

- **集成测试（Integration）**：  
  - Market Data backfill：跨月边界、当前月增量、parquet 合并去重正确性。fileciteturn26file0turn29file0  
  - Strategy↔Risk↔Orders：用本地 Redis + 模拟 market events 驱动全链路，验证：  
    - RiskScore 阈值 gate 正确；  
    - OrderIntent 幂等；  
    - ExitSignal 能触发平仓；  
    - Pub/Sub 丢消息时可通过重复发布/状态刷新恢复。citeturn5search0turn4search0  

- **回测/仿真（Backtest/Live-sim）**：  
  - warmup window 与 replay window 分离的正确性（warmup 不产出订单）；  
  - 插件输出稳定性（相同输入产生确定性结果，或输出带随机种子/版本信息）。

### 部署、回滚与监控

- **回滚策略**：  
  - Spec 版本化（hash），Strategy/Risk/Orders 都保留“最后可用版本”；  
  - 插件热更新采用“双版本并存 + 原子切换”；  
  - Orders 的 OrderIntent 以 intent_id 幂等，允许上游重放。fileciteturn50file0  

- **安全护栏**：  
  - JS 插件禁止使用 `node:vm` 作为沙箱；必须进程/容器隔离。citeturn7search0turn8search0  
  - Python 插件禁止“只靠覆盖 builtins 当沙箱”，应隔离并审计；CPython 社区对这种方式给出明确 warning。citeturn10search7turn10search0  
  - Docker 资源限制：对插件容器设定 `--memory/--cpus` 等硬限制，防止资源耗尽拖垮宿主机。citeturn8search0  

- **观测指标（建议）**：  
  - StageGraph：每节点耗时、失败率、last_event_ts、state_size；  
  - Plugin：invoke_count、timeout_count、avg_latency、stderr_bytes；  
  - Orders：intent_dedup_hit、submit_fail、retry_count；  
  - Risk：risk_score 分布、exit_signal 触发率。

### 端到端执行流程示例

```mermaid
sequenceDiagram
  participant UI as Studio UI
  participant ST as StrategyStudioService
  participant R as Redis
  participant MD as MarketDataService
  participant S as StrategyService
  participant RS as RiskService
  participant O as OrdersService

  UI->>ST: 保存 StrategySpec + 上传插件
  ST->>R: PUBLISH studio.spec.deploy {workflow_id,spec_hash,action:deploy}

  S->>R: SUBSCRIBE studio.spec.deploy
  RS->>R: SUBSCRIBE studio.spec.deploy
  S->>MD: ensure_subscription(DataSubscriptionSpec)
  RS->>MD: ensure_subscription(Risk inputs)

  MD->>R: PUBLISH md.bar.<symbol>.<tf> MarketEvent(bar)
  S->>R: SUBSCRIBE md.bar.<symbol>.<tf>
  S->>S: warmup(load parquet) -> realtime(process MarketEvent)
  S->>RS: (optional) request risk score / or RS subscribes and publishes
  RS->>R: PUBLISH risk.score RiskScore
  S->>S: Gate + Risk threshold -> TradeSignal
  S->>R: PUBLISH orders.intent OrderIntent

  O->>R: SUBSCRIBE orders.intent
  O->>O: Idempotency check(intent_id) + global gate
  O->>R: PUBLISH orders.status / orders.fills
  RS->>R: (optional) PUBLISH risk.exit ExitSignal
  O->>R: SUBSCRIBE risk.exit -> convert to close intent
```

> Redis Pub/Sub 为 at-most-once；如果 subscriber 宕机或网络断开，消息可能丢失，因此关键链路要做幂等与补偿（或在 ExecutionWiringSpec 允许改用 Streams）。citeturn5search0  

### StrategySpec YAML 示例

下面示例体现：  
- 多输入（1m bars + 1h bars + calendar events）  
- 多阶段 Gate（趋势 gate、FOMC 时间窗 gate）  
- RiskScore 评分阈值  
- 信号逻辑通过 Python 插件注入  
- 最终输出 OrderIntent

```yaml
apiVersion: winglight.trade/v0
kind: StrategySpec
metadata:
  workflow_id: "mnq-intraday-v1"
  name: "MNQ Intraday (plugin-driven)"
  owner: "winglight"
  created_at: "2026-04-03T00:00:00Z"
  schema_version: "2020-12"

dataSubscriptionSpec:
  instruments:
    - symbol: "MNQ"
      streams: ["bar"]
      timeframes: ["1m", "1h"]
      realtime:
        pubsub_topics:
          bar_1m: "md.bar.MNQ.1m"
          bar_1h: "md.bar.MNQ.1h"
      warmup:
        history_source: "parquet"
        lookback:
          bar_1m: "10 D"
          bar_1h: "90 D"

historicalStorageSpec:
  parquet_root: "data/market-data"
  partitioning: "month"
  filename_pattern: "{yyyymm}_{symbol}_{timeframe}.parquet"
  backfill:
    enforce_full_month_for_past: true
    allow_current_month_incremental: true
    current_month_end: "now"

realtimeCacheSpec:
  redis:
    keys:
      bars: "md:bars:{symbol}:{timeframe}"
    list_maxlen:
      bar_1m: 2000
      bar_1h: 600
    ttl_seconds:
      bar_1m: 7200
      bar_1h: 86400

codeInjectionSpec:
  plugins:
    - plugin_id: "mnq_signal_py"
      language: "python"
      mode: "hot_reload"
      entrypoint: "plugin:generate_signal"
      sandbox:
        timeout_ms: 50
        memory_mb: 256
        cpu: 0.5
        network: "deny"
      artifact:
        kind: "inline"
        sha256: "<sha256-of-code>"
        code: |
          # see below in Python plugin snippet

stageGraphSpec:
  nodes:
    - node_id: "in_bar_1m"
      type: "input.market_bars"
      config:
        symbol: "MNQ"
        timeframe: "1m"
    - node_id: "in_bar_1h"
      type: "input.market_bars"
      config:
        symbol: "MNQ"
        timeframe: "1h"
    - node_id: "gate_trend"
      type: "gate.trend_filter"
      inputs:
        bars_1h: "in_bar_1h"
      config:
        method: "ema_slope"
        min_score: 0.6
    - node_id: "gate_fomc"
      type: "gate.calendar_window"
      inputs:
        calendar: "in_calendar"
      config:
        block_event_tags: ["FOMC"]
        block_minutes_before: 30
        block_minutes_after: 10
    - node_id: "risk_eval"
      type: "risk.score"
      inputs:
        bars_1m: "in_bar_1m"
      config:
        accept_threshold: 0.70
    - node_id: "signal"
      type: "signal.code_plugin"
      inputs:
        bars_1m: "in_bar_1m"
        bars_1h: "in_bar_1h"
        gate_trend: "gate_trend"
        gate_fomc: "gate_fomc"
        risk: "risk_eval"
      config:
        plugin_id: "mnq_signal_py"
    - node_id: "intent"
      type: "execution.intent_mapper"
      inputs:
        trade_signal: "signal"
      config:
        default_order_type: "market"
        reduce_only: false

riskManagementSpec:
  scoring:
    aggregation: "min"
  exits:
    enable_exit_signal: true
    exit_threshold: 0.25

executionWiringSpec:
  redis:
    mode: "pubsub"
    topics:
      deploy: "studio.spec.deploy"
      order_intent: "orders.intent"
      risk_score: "risk.score"
      exit_signal: "risk.exit"
```

### 插件接口定义与骨架

#### 插件接口（约定）

统一约束插件返回“交易信号”而非下单：

- 生命周期（可选）：`on_init(spec, context)`、`on_warmup(data_bundle, context)`、`on_event(market_event, data_bundle, context)`、`on_shutdown()`  
- 强制入口：`generate_signal(inputs: dict, context: dict) -> dict(TradeSignal)`  
- 输出必须满足 `TradeSignal` JSON Schema（否则 runtime 拒绝并计数）。citeturn6search0  

#### Python 插件骨架（示例）

```python
# plugin.py
from __future__ import annotations
from datetime import datetime, timezone

def on_init(spec: dict, context: dict) -> None:
    # 可加载参数、预计算、建立缓存
    pass

def generate_signal(inputs: dict, context: dict) -> dict:
    """
    inputs:
      bars_1m: { ... DataBundle/Series ... }
      bars_1h: { ... }
      gate_trend: {score, pass}
      gate_fomc: {score, pass}
      risk: {score, ...}
    """
    symbol = context.get("symbol", "UNKNOWN")
    now = datetime.now(timezone.utc).isoformat()

    # 这里只演示：如果 gate 不通过则 HOLD
    if not inputs.get("gate_trend", {}).get("pass", True):
        return {
            "signal_id": f"sig-{now}",
            "symbol": symbol,
            "action": "hold",
            "confidence": 0.2,
            "ts": now,
            "reason": "trend_gate_blocked",
            "features": {},
        }

    risk_score = float(inputs.get("risk", {}).get("score", 1.0))
    if risk_score < 0.7:
        return {
            "signal_id": f"sig-{now}",
            "symbol": symbol,
            "action": "hold",
            "confidence": 0.2,
            "ts": now,
            "reason": "risk_score_too_low",
            "features": {"risk_score": risk_score},
        }

    # TODO: 你的核心信号逻辑（可由 AI 生成）
    return {
        "signal_id": f"sig-{now}",
        "symbol": symbol,
        "action": "buy",
        "confidence": 0.75,
        "ts": now,
        "reason": "plugin_decision",
        "features": {"risk_score": risk_score},
    }
```

#### JS 插件骨架（示例）

```javascript
// plugin.mjs
export function onInit(spec, context) {
  // init caches
}

export function generateSignal(inputs, context) {
  const symbol = context.symbol ?? "UNKNOWN";
  const ts = new Date().toISOString();

  const riskScore = Number(inputs?.risk?.score ?? 1.0);
  if (riskScore < 0.7) {
    return {
      signal_id: `sig-${ts}`,
      symbol,
      action: "hold",
      confidence: 0.2,
      ts,
      reason: "risk_score_too_low",
      features: { risk_score: riskScore },
    };
  }

  return {
    signal_id: `sig-${ts}`,
    symbol,
    action: "sell",
    confidence: 0.72,
    ts,
    reason: "plugin_decision",
    features: {},
  };
}
```

> 安全说明：不要在主进程用 Node `vm` 执行此类代码，Node 官方明确其不是安全机制；应使用独立进程/容器并设置资源限制（Docker resource constraints）。citeturn7search0turn8search0  

---

### ati-frontend 前端改造要点

现有 `StrategyStudioPage.tsx` 已包含基于 `@xyflow/react` 的节点图编辑、workflow 持久化、运行状态等基础能力，可直接复用为“StageGraph 编辑器”。fileciteturn36file0  
`strategyStudioApi.ts` 当前类型主要覆盖 screener/technical/options/signal 等 workflow，需要扩展为本次 Spec 的结构与 DTO。fileciteturn37file0  

建议新增 UI 子面板（按现有布局落地即可）：

- **Data Sources 面板**：展示 DataSubscriptionSpec（symbol/timeframe/streams，实时 topic，warmup lookback）。  
- **Plugins 面板**：上传/选择插件、显示版本 hash、运行资源限制与最近错误。  
- **Stage 面板**：按 Gate → Risk → Signal → Intent 的 pipeline 展示每阶段输出（单输出对象），并提供阈值可视化（RiskScore/GateResult）。  
- **Runtime 面板**：节点级 metrics（latency、last event ts、error），支持一键导出 run trace（用于复盘）。  
- **Audit/Deploy 面板**：展示 spec history、部署记录、回滚按钮（按 hash）。

---

**结论**：在 `winglight/algo-trader` 与 `winglight/ati-frontend` 的现有基础上，新的 Strategy Studio（事件驱动、代码插件驱动）不仅可行，而且“关键骨架已经存在”：Studio 的 DAG 与 API、Strategy 对 Studio 信号的订阅桥接、Market Data 的月度 parquet 存储、Risk/Orders 的风控与幂等等。真正需要工程化攻坚的是：**Spec 与数据契约统一、warmup/realtime 语义分离、插件沙箱隔离、Pub/Sub 可靠性补偿**——这些在本报告给出的模块划分、文件改造清单、JSON Schema、示例 Spec 与插件骨架、以及里程碑计划中均已具体化到可实施程度。fileciteturn41file0turn57file0turn26file0turn52file0turn50file0turn36file0turn5search0turn7search0turn8search0