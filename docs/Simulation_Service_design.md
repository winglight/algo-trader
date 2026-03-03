# 架构深研与独立 Simulation Service 集成设计报告

## 执行摘要

本次深研重点围绕交易链路 **Strategy → Risk(Guardrail/Exit Engine) → Orders → Audit** 的现状梳理与在此链路中引入 **方案 A：独立 Simulation Service** 的完整落地设计（后端/前端/数据库/API/配置/部署/可观测性/灰度与回滚）。核心结论如下。

现有实现中，“策略下单”由策略侧执行器生成下单请求并调用 Orders 服务；在策略侧会进行本地/远端风控评估、并对“退出/平仓类意图”进行委派（delegate）给 Risk 服务；Risk 服务既提供 **/risk/evaluate/order** 这类评估接口，也在自身 `RiskService` 中实现了与退出相关的运行态管理、去重/冷却、以及将风控动作转化为真实订单并发往 Orders 服务的机制；Orders 服务以 **/orders** 为核心入口，支持“extra=allow”并将多余字段合并进 `raw_payload`，天然具备一定的向后兼容扩展空间；Audit 服务提供审计漏斗（funnel）、事件检索、AI 分析与诊断工具箱等能力，可作为引入仿真后“因果归因/反事实评估”的承载层。fileciteturn65file1L1-L1 fileciteturn69file3L1-L1 fileciteturn70file0L1-L1 fileciteturn73file9L1-L1 fileciteturn65file12L1-L1

在此基础上，本报告按你指定的变更采用 **方案 A（独立 Simulation Service）**：将概率仿真（MC/重要抽样/SMC/ t-copula/简化 ABM/Almgren–Chriss）沉淀为独立服务，提供**同步低延迟估计**与**异步高精度批处理**两条运行模式；Risk 服务在“Exit Intent → Execution Plan”分拆之后，以 Simulation 输出驱动执行计划生成（ExecutionPlan），并将 `sim_run_id / exec_plan_id / decision_trace_id` 全链路透传到 Orders 与 Audit，从而实现：更好的退出执行质量（更低冲击/更可控尾部风险）、更可解释的风控决策链、以及可量化的反事实收益评估（例如“开启某个风险开关对 PnL 分布的影响区间”）。

最终交付覆盖：独立 Simulation Service 的模块与数据设计（DB+API+配置+部署契约+缓存与队列+日志标签）、概率仿真算法与默认决策规则、Exit Intent 与 Execution Plan 分拆的后端/前端改造清单、审计与性能分析增强（含反事实 API 与离线 replay 作业）、以及按阶段的实施计划（含 feature flags、测试、监控与校准指标如 Brier score）。外部理论依据以原始/官方来源为主：Glasserman 的金融工程蒙特卡罗教材、Glynn & Iglehart 的重要抽样经典论文、Gordon–Salmond–Smith 的 bootstrap/particle filter 原始论文、Demarta–McNeil 的 t-copula、Almgren–Chriss 的最优执行模型、以及 Santa Fe Institute 的零智能订单簿/连续双拍模型。citeturn1search3turn1search5turn3search22turn0search8turn0search4turn2search0

## 现有系统架构与数据流

本节整合“上一版报告的架构结论”并以仓库代码为锚点展开：现有系统是典型的多服务形态（Strategy / Risk / Orders / Audit 等），并带有服务发现与健康检查入口。服务发现相关实现位于 `src/server/discovery.py` 与 `src/common/discovery.py`。fileciteturn77file0L1-L1 fileciteturn77file1L1-L1

### 现状核心链路与职责边界

关键链路的“单点主责（single owner）”可概括为：

- **Strategy 侧（执行器）**：将策略信号翻译为 `OrderSubmissionRequest`，在本地做一层风险校验（含“退出冷却/持仓为零”等 guard），必要时调用 Risk 服务作远端评估；若判定为“退出意图”，则会将该意图委派给 Risk 服务处理，而非直接发单。相关逻辑集中在 `src/strategy/orders_client.py` 的 `StrategyOrderExecutor` 与 `AsyncOrdersClient`。fileciteturn65file1L1-L1
- **Risk Service**：提供 `/risk/evaluate/order`、`/risk/evaluate/position` 等 API（FastAPI 路由），并在 `RiskService` 中维护退出/冷却/去重/运行态统计等，最终将风险动作（close/reduce）转化为对 Orders 服务的真实下单请求。路由与服务实现分别可在 `src/risk_service/routes/evaluation.py` 与 `src/risk_service/service.py` 找到。fileciteturn69file3L1-L1 fileciteturn70file0L1-L1
- **Orders Service**：提供对外订单 API（`GET /orders`、`POST /orders` 等），并定义 `OrderRecord` 等持久化模型；其 `OrderSubmissionPayload` 允许 `extra="allow"` 并把未知字段并入 `raw_payload`，为后续透传 `sim_run_id/exec_plan_id` 提供了天然的向后兼容落点。路由与模型位于 `src/orders/routes/orders.py`、`src/orders/models.py`。fileciteturn73file9L1-L1 fileciteturn73file0L1-L1
- **Audit Service**：提供审计事件采集、漏斗分析、事件检索、AI 分析与工具箱任务（如服务健康检查、订单一致性检查等），适合承接“仿真结果→执行结果→归因/反事实”的分析闭环。API 入口在 `src/audit_service/api.py`。fileciteturn65file12L1-L1

另外，策略侧与 Risk 的“退出意图委派（delegate）”在资源装配层可看到 `create_exit_intent` 等注入点（`src/strategy/resources.py`）。fileciteturn72file2L1-L1

### 现状系统架构图

```mermaid
flowchart LR
  subgraph FE[Frontend]
    FE1[frontend\n(管理/监控界面)]
  end

  subgraph STRAT[Strategy Runtime / Strategy Service]
    SE[StrategyOrderExecutor\nsrc/strategy/orders_client.py]
    OC[AsyncOrdersClient\n(HTTP -> Orders)]
    RB[OrdersEventBridge\n(订阅订单/成交事件)]
  end

  subgraph RISK[Risk Service]
    REVAL[/POST /risk/evaluate/order\nroutes/evaluation.py/]
    RPOS[/POST /risk/evaluate/position/]
    RS[RiskService\nsrc/risk_service/service.py\n(Exit Engine/Guardrail)]
  end

  subgraph ORD[Orders Service]
    OAPI[/POST /orders\nGET /orders\nroutes/orders.py/]
    ODB[(orders, order_fills\nOrderRecord)]
  end

  subgraph AUD[Audit Service]
    AING[/POST /audit/events/ingest/]
    AFUN[/GET /audit/funnel/]
    AAI[/POST /audit/ai/analyze/]
    ADB[(audit DB)]
  end

  SE -->|构造 OrderSubmissionRequest| OC -->|POST /orders| OAPI --> ODB
  SE -->|远端风控评估| REVAL --> RS
  SE -->|退出意图 delegate| RS
  RS -->|风控动作→下单| OAPI
  OAPI -->|订单/成交事件| RB
  RB -->|审计事件| AING --> ADB
  FE1 -->|查询/配置| RS
  FE1 -->|查询| OAPI
  FE1 -->|分析| AFUN
```

（前端工程路径存在于 `frontend`，后端 Orders/Risk/Audit 路径如上。）fileciteturn76file0L1-L1 fileciteturn65file1L1-L1 fileciteturn69file3L1-L1 fileciteturn73file9L1-L1 fileciteturn65file12L1-L1

### 现状订单流（含退出委派）概念图

```mermaid
sequenceDiagram
  autonumber
  participant S as StrategyOrderExecutor
  participant R as Risk Service
  participant O as Orders Service
  participant A as Audit Service

  S->>R: POST /risk/evaluate/order (可选)
  R-->>S: permitted/blocked + reason

  alt exit-intent detected (close_position/reduce_only/_exit_)
    S->>R: create_exit_intent(payload)  (委派退出意图)
    R->>O: POST /orders (risk-generated close/reduce)
  else normal order
    S->>O: POST /orders (strategy order)
  end

  O-->>A: ingest events (orders/status/fills)
  A-->>A: funnel + AI analyze + toolbox diagnostics
```

该行为在策略执行器与 Orders/Risk 的接口设计中均有对应实现入口。fileciteturn65file1L1-L1 fileciteturn69file3L1-L1 fileciteturn73file9L1-L1 fileciteturn65file12L1-L1

### 现有模块与 API/数据结构快照表

| 组件 | 主要职责 | 代表性入口/对象 | 扩展点（与本次改造相关） |
|---|---|---|---|
| Strategy 执行器 | 信号→下单、风险校验、退出委派、订阅成交更新指标 | `StrategyOrderExecutor`, `OrderSubmissionRequest`, `OrdersEventBridge`（`src/strategy/orders_client.py`）fileciteturn65file1L1-L1 | `OrderSubmissionRequest` 增加可选字段（`sim_run_id/exec_plan_id/decision_trace_id`），并向 Orders 透传；退出委派 payload 中增加 `decision_trace_id` 等 |
| Risk Service | 订单评估、持仓评估、退出引擎（冷却/去重/动作→订单）、指标发布 | `/risk/evaluate/order`（`routes/evaluation.py`）、`RiskService`（`service.py`）fileciteturn69file3L1-L1 fileciteturn70file0L1-L1 | 新增 `SimulationClient`；Exit Intent → Execution Plan 分拆；生成并保存 `exec_plan_id`；将决策链写入 `decision_traces` |
| Orders Service | 接单、撤单、查询、同步；订单持久化与事件 | `/orders` 路由（`src/orders/routes/orders.py`）fileciteturn73file9L1-L1；`OrderRecord`（`src/orders/models.py`）fileciteturn73file0L1-L1 | DB 增列并索引 `exec_plan_id/sim_run_id/decision_trace_id`；事件载荷回传这些字段；为审计与归因提供查询维度 |
| Audit Service | 事件采集、漏斗、问题工单、AI 分析、诊断工具箱 | `src/audit_service/api.py` fileciteturn65file12L1-L1 | 新增：仿真/执行计划视图、反事实 API、校准漂移检测与归因模型输出 |

## 方案A：独立 Simulation Service 模块化设计

你指定采用 **Design Option A（独立 Simulation Service）**：概率仿真作为独立服务部署，通过清晰的契约与 Risk/Orders/Audit 交互；同时保持热插拔（hot-pluggable）与配置热切换（hot-switch）语义。

### 设计目标与非目标

目标：

1) 在不破坏现有 `RiskService` 与 Orders 接口兼容性的前提下，引入概率仿真输出，提升 **Exit Engine** 的执行质量（减少尾部 slippage、提高 fill 质量、可控退出时机与方式）。  
2) 提供**可审计的决策链**：对每次关键决策记录 `decision_trace_id`，并将 `sim_run_id`、`exec_plan_id` 贯穿传播到 Orders 与 Audit，实现可追溯、可复盘与可反事实评估。  
3) 支持双模运行：**同步低延迟（交易路径）** + **异步高精度（离线校准/重放/反事实批处理）**。  

非目标（明确不做/后续再做）：

- 不尝试在本期内把所有风险规则都“仿真化替代”；Guardrail 仍保留硬约束（硬风控），仿真用于“执行质量与软约束/概率约束”增强。

### Simulation Service 后端架构

```mermaid
flowchart TB
  subgraph SIM[Simulation Service (new)]
    API[HTTP/gRPC API\nFastAPI + pydantic]
    ORCH[Run Orchestrator\n(idempotency/caching)]
    Q[(Job Queue\nRedis Streams/Celery/RQ)]
    W1[Worker Pool\nCPU-bound sims]
    W2[Worker Pool\nSMC/ABM heavier jobs]
    C[(Cache\nRedis)]
    DB[(Sim DB\nPostgres/MySQL)]
    MR[Model Registry\nversioned configs]
  end

  RISK[Risk Service] -->|sync: /sim/estimate| API
  RISK -->|async: /sim/runs| API

  API --> ORCH --> C
  ORCH --> DB
  ORCH --> Q
  Q --> W1 --> DB
  Q --> W2 --> DB
  W1 --> C
  W2 --> C
  MR --> ORCH
  DB -->|query| AUDIT[Audit Service]
  FE[frontend] -->|admin/config/viewer| API
```

与仓库现有模式对齐：后端使用 FastAPI/Pydantic 在 Orders/Risk/Audit 已被采用（例如 Orders 路由与 payload 定义），因此 Simulation Service 建议沿用同栈以降低工程复杂度与复用现有基础设施（日志、配置隔离、docker-compose）。fileciteturn73file9L1-L1 fileciteturn69file3L1-L1 fileciteturn65file12L1-L1

### 数据库模式设计（核心表）

> 说明：仓库当前 Orders DB 已存在 `orders`、`order_fills` 等表结构（由 `OrderRecord`/`OrderFillRecord` 映射），本服务可独立数据库（推荐）或复用同 DB schema（慎用）。fileciteturn73file0L1-L1

以下以独立 DB（`sim_db`）为例。

| 表名 | 主键 | 关键列（示例） | 用途 |
|---|---|---|---|
| `sim_models` | `model_id` (uuid) | `name`, `model_type`, `version`, `artifact_uri`, `params_json`, `created_at`, `enabled` | 模型注册/版本管理（t-copula 参数、冲击模型参数等） |
| `sim_templates` | `template_id` (text) | `name`, `default_payoff_spec_json`, `default_exec_policy_json`, `owner`, `enabled` | “执行模板/风控模板”→仿真默认配置 |
| `sim_runs` | `sim_run_id` (uuid) | `correlation_id`, `decision_trace_id`, `trigger_service`(risk/audit), `run_mode`(sync/async), `status`, `priority`, `timeout_ms`, `budget`, `model_version_map_json`, `cache_key`, `created_at`, `started_at`, `finished_at`, `error` | 一次仿真运行的元数据与生命周期 |
| `sim_results` | `sim_run_id` (fk) | `summary_json`（EV, VaR, ES, P(loss) 等）, `dist_blob_uri`（可选）, `calibration_json`（Brier/coverage）, `notes` | 仿真输出（摘要+可选分布/轨迹） |
| `exec_plans` | `exec_plan_id` (uuid) | `sim_run_id`, `intent_id`, `strategy_id`, `symbol`, `side`, `qty`, `plan_json`（分片/订单类型/限价等）, `policy_tags`, `created_at` | “怎么执行退出/进场”的计划固化（供 Orders/Audit 追踪） |
| `decision_traces` | `decision_trace_id` (uuid) | `correlation_id`, `stages_json`（strategy→risk→sim→orders→fills）, `final_decision_json`, `created_at` | 全链路决策链；后续归因/反事实的核心索引 |

索引建议（示例）：

- `sim_runs(correlation_id)`, `sim_runs(cache_key)`, `sim_runs(created_at)`  
- `exec_plans(intent_id)`, `exec_plans(symbol, created_at)`  
- `decision_traces(correlation_id)`, `decision_traces(created_at)`  

数据保留策略（TTL）：

- 高频同步 `sim_runs/sim_results` 可保留 7–30 天，摘要保存更久；分布体（大对象）建议存对象存储并设置更短 TTL。

### REST/gRPC API 设计（含 JSON 示例）

#### 同步估计接口（交易路径）

- `POST /sim/estimate`（REST；也可补充 gRPC `SimService.Estimate`）

请求（示例）：

```json
{
  "correlation_id": "c_20260302_231501_9f3b",
  "decision_trace_id": "dt_7a3c0f...",
  "run_mode": "sync",
  "timeout_ms": 80,
  "budget": { "mc_paths": 5000, "particle_n": 0, "abm_steps": 2000 },
  "model_versions": {
    "slippage_abm": "abm_v1.3.2",
    "t_copula": "tcop_v0.9.1",
    "impact_ac": "ac_v1.0.0"
  },
  "trade_candidate": {
    "candidate_id": "tc_...",
    "strategy_id": "strat_12",
    "symbol": "MES",
    "side": "SELL",
    "quantity": 2,
    "entry_price": 5071.25,
    "mark_price": 5070.75,
    "time_in_position_s": 420,
    "venue": "IB",
    "account": "DU123456",
    "metadata": { "reason": "reverse_signal", "signal_family": "dom" }
  },
  "payoff_spec": {
    "horizon_s": 30,
    "objective": "min_es",
    "pnl_components": ["price_move", "slippage", "fees"],
    "risk_constraints": { "p_loss_max": 0.25, "es_pnl_min": -80.0 }
  }
}
```

响应（示例）：

```json
{
  "status": "ok",
  "sim_run_id": "sr_1c2f...",
  "cache_hit": false,
  "summary": {
    "ev_pnl": 12.3,
    "p_loss": 0.18,
    "var_95": -45.0,
    "es_95": -62.7,
    "expected_slippage": 6.25,
    "fill_prob_30s": 0.92
  },
  "recommendations": {
    "exit_urgency": "high",
    "suggested_exec_plan": {
      "plan_type": "time_sliced",
      "slices": 3,
      "slice_interval_s": 5,
      "order_type": "LIMIT",
      "limit_offset_ticks": 1,
      "fallback": { "order_type": "MARKET", "after_s": 12 }
    }
  },
  "diagnostics": {
    "latency_ms": 63,
    "weights_effective_n": null,
    "warnings": []
  }
}
```

#### 异步运行接口（离线/反事实/回放）

- `POST /sim/runs`：提交仿真任务，立即返回 `sim_run_id`
- `GET /sim/runs/{sim_run_id}`：查询状态
- `GET /sim/runs/{sim_run_id}/result`：取结果摘要/分布位置
- `POST /sim/runs/{sim_run_id}/cancel`：撤销（best-effort）

#### 模板/模型管理（管理面）

- `GET /sim/models`、`POST /sim/models`  
- `GET /sim/templates`、`POST /sim/templates`  
- `POST /sim/feature_flags`（受权限控制；写入配置中心/DB 并热加载）

### 配置参数（feature flags / 超时 / 资源限制 / 版本）

建议采用“分层配置 + 热切换”策略，与仓库现有 env 生成脚本和 compose 部署方式对齐（仓库包含多服务 env example 与生成脚本、compose 文件）。fileciteturn63file0L1-L1 fileciteturn63file10L1-L1 fileciteturn65file11L1-L1

**核心配置项（示例）**

| 配置键 | 默认 | 说明 | 热切换 |
|---|---:|---|---|
| `SIM_SERVICE_ENABLED` | `false` | 全局开关（Risk 是否调用 Sim） | 是 |
| `SIM_SYNC_TIMEOUT_MS` | `80` | 同步估计硬超时 | 是 |
| `SIM_SYNC_BUDGET_MC_PATHS` | `5000` | 同步 MC 样本数上限 | 是 |
| `SIM_ASYNC_QUEUE_MAX` | `5000` | 队列长度上限 | 否（重启） |
| `SIM_MODEL_VERSION_SLOPT_ABM` | `abm_v1.3.2` | 缺省 ABM/冲击模型版本 | 是 |
| `SIM_CACHE_TTL_S` | `60` | 同一 candidate+spec 的短期缓存 | 是 |
| `SIM_RESOURCE_CPU_LIMIT` | `2` | worker CPU 限制（容器级） | 否 |
| `SIM_RESOURCE_MEM_MB` | `2048` | worker 内存限制 | 否 |
| `SIM_LOG_SAMPLE_RATE` | `0.1` | 详细轨迹日志采样率 | 是 |
| `SIM_JOB_IDEMPOTENCY_WINDOW_S` | `30` | 幂等窗口（防重复跑） | 是 |

### 部署契约（注册、健康检查、容器化、env 生成）

**服务注册与发现**  
仓库存在基于 `RedisServiceDiscovery` 的服务发现实现，Simulation Service 应遵循同样的注册/心跳规范，以便 Risk 服务通过 resolver 动态解析 Sim 的 base_url。fileciteturn77file0L1-L1 fileciteturn77file1L1-L1

**健康检查**  
- `GET /healthz`：进程存活 + DB/Redis 依赖可用性  
- `GET /readyz`：worker 池就绪、模型 registry 已加载  
- `GET /metrics`：Prometheus（如已在仓库其他服务使用可复用）

**容器与 compose**  
仓库已有 `public/docker-compose.yml` 与多 Dockerfile（例如 orders/risk），建议增加：

- `docker/Dockerfile.sim`（新）
- `config/sim_service.env.example`（新，镜像外部化）
- `scripts/env/generate_sim_env.py`（新，仿照 orders env 生成器）
- `public/docker-compose.yml` 增加 `algo-trader-sim` service block  
fileciteturn65file11L1-L1 fileciteturn65file16L1-L1 fileciteturn65file17L1-L1

### 缓存与队列行为（低延迟 + 幂等 + 限流）

**缓存键（cache_key）建议：**

`hash(trade_candidate.core_fields + payoff_spec + model_versions + horizon + exec_mode)`

行为：

- 同步请求：先查 Redis cache（短 TTL）；cache miss → 执行快速估计 → 写回 cache  
- 异步请求：写 `sim_runs`，入队；如发现同 cache_key 近期已有成功结果，可直接“复用结果并返回引用”（节省资源）

**限流/降级：**

- 若队列长度超过 `SIM_ASYNC_QUEUE_MAX`，拒绝低优先级任务（HTTP 429），或只返回“部分摘要 + degraded 标志”
- 若同步超时：返回 `status="timeout"` + fallback 建议，Risk 服务按 guardrail 默认策略执行（保持交易链路安全）

### 日志与审计标签（贯穿全链路）

Simulation Service 的每个请求/任务必须强制携带并记录：

- `correlation_id`：贯穿 Strategy→Risk→Sim→Orders→Audit  
- `decision_trace_id`：决策链主键（由 Risk 生成）  
- `sim_run_id`：仿真运行主键（由 Sim 生成）  
- （可选）`exec_plan_id`：执行计划主键（由 Risk 或 Sim 输出后固化）  

这些字段需要在 Orders 的 `raw_payload`、最终订单事件与 Audit 事件中保持可见，以便后续归因/反事实。Orders payload 允许 extra 字段并入 `raw_payload` 的实现为此提供了兼容落点。fileciteturn73file9L1-L1

### 订单流与载荷变化（新增可选字段）

在不破坏现有字段的前提下新增（建议“显式字段 + raw_payload 冗余”双写一段时间）：

- `decision_trace_id`：string
- `sim_run_id`：string（可空）
- `exec_plan_id`：string（可空）
- `exec_plan`：object（可选，或只存引用）
- `sim_summary`：object（可选，或只存引用）
- `sim_policy_tags`：array<string>（可选）

#### 纳入 Simulation Service 后的系统架构与订单流图

```mermaid
flowchart LR
  SE[StrategyOrderExecutor] --> RISK[Risk Service\n(Guardrail + Exit Engine)]
  RISK -->|sync/async| SIM[Simulation Service]
  RISK -->|OrderSubmission + exec_plan_id + sim_run_id| ORD[Orders Service]
  ORD --> AUD[Audit Service]
  SIM -->|sim_runs/sim_results| AUD
```

```mermaid
sequenceDiagram
  autonumber
  participant S as Strategy
  participant R as Risk Service
  participant M as Simulation Service
  participant O as Orders Service
  participant A as Audit Service

  S->>R: exit intent (delegate)
  R->>R: build decision_trace_id
  R->>M: POST /sim/estimate (decision_trace_id + trade_candidate + payoff_spec)
  M-->>R: sim_run_id + summary + recommended_exec_plan
  R->>R: finalize exec_plan_id + decision rules
  R->>O: POST /orders (exec_plan_id, sim_run_id, decision_trace_id)
  O-->>A: order/fill events w/ ids
  M-->>A: sim_runs/sim_results (batch ingest or DB query)
```

## 概率仿真理论与算法实现清单

本节在“上一版报告的概率仿真选型比较”基础上，补齐你要求的理论/公式/复杂度/默认参数/数值问题与同步异步策略，并给出与 Exit Intent→Execution Plan 分拆相绑定的默认决策规则与 schema。

### Monte Carlo 与方差缩减（重要抽样）

**用途**：估计期望收益、VaR/ES、成交概率、滑点分布等。金融工程中 MC 是常用工具，且通常需要方差缩减来提高效率。citeturn1search3

**基本 MC 估计**  
对目标函数 \(g(X)\)，采样 \(X_i\sim p(x)\)：

\[
\hat{\mu}=\frac{1}{N}\sum_{i=1}^{N} g(X_i), \quad \mathrm{Var}(\hat{\mu})=\frac{\mathrm{Var}(g(X))}{N}
\]

复杂度：\(O(N)\)。

**重要抽样（Importance Sampling, IS）**  
当关注“罕见事件”（如尾部亏损、极端滑点）时，直接 MC 方差很大。IS 用提议分布 \(q(x)\) 替换 \(p(x)\)，并用权重修正：citeturn1search5

\[
\hat{\mu}_{IS}=\frac{1}{N}\sum_{i=1}^{N} g(X_i)\, w(X_i),\quad X_i\sim q,\quad
w(x)=\frac{p(x)}{q(x)}
\]

复杂度：仍为 \(O(N)\)，但有效样本数大幅提升取决于 \(q\) 的选取。

**默认参数建议（交易路径）**  
- `mc_paths=5k~20k`（同步）  
- `is_enabled=true` 仅对“尾部指标/触发概率”开启  
- `is_tilt_strength`：按近期波动/冲击模型自适应（避免权重爆炸）

**数值稳定注意**  
- 用 `log_w` 累积权重，最后再归一化（log-sum-exp）  
- 监控 `ESS = 1 / Σ \tilde{w}_i^2`，ESS 太低视为退化，触发降级/重采样或返回 `warnings`

**同步 vs 异步**  
- 同步：只跑“tail-aware 摘要”（EV、P(loss)、ES95 的近似）  
- 异步：跑更大样本并保存分布，用于校准与反事实

### Sequential MC / Particle Filter（在线状态估计）

**用途**：在线估计隐含状态（短期波动状态、流动性状态、冲击参数），把“状态不确定性”纳入退出执行计划（例如：波动突然升高→更激进退出）。SMC 体系与 particle filter 在经典文献中被归纳与系统化。citeturn1search1turn3search22

**基本形式（状态空间模型）**：

\[
x_t \sim p(x_t|x_{t-1}), \quad y_t \sim p(y_t|x_t)
\]

用粒子 \(\{x_t^{(i)}, w_t^{(i)}\}_{i=1}^N\) 近似后验 \(p(x_t|y_{1:t})\)。

**权重更新**（序贯重要抽样）：

\[
w_t^{(i)} \propto w_{t-1}^{(i)}\cdot \frac{p(y_t|x_t^{(i)})p(x_t^{(i)}|x_{t-1}^{(i)})}{q(x_t^{(i)}|x_{t-1}^{(i)},y_t)}
\]

**复杂度**：每步 \(O(N)\)；含重采样通常仍为 \(O(N)\)。

**权重退化与缓解**  
- ESS 触发重采样（systematic / stratified）  
- 加入 rejuvenation（MCMC move）或正则化粒子（regularized PF）  
- 采用更好的 proposal（例如局部线性化或 UKF proposal）降低退化风险

**默认参数**  
- 交易路径：`particle_n=0`（默认不跑，除非你有非常短的状态更新窗口且 CPU 充足）  
- 异步/准实时（例如每秒状态更新）：`particle_n=256~2048`  
- 重采样阈值：`ess_ratio=0.5`

**同步 vs 异步**  
- 同步：只消费最近一次“已更新状态”（由后台异步 SMC 线程/任务更新并缓存）  
- 异步：持续更新状态并写入 `state_snapshots`（可作为未来扩展表）

### t-Copula（尾部相关）

**用途**：在多因子驱动下建模尾部相关与联合极端事件（例如价格跳变与流动性枯竭同时发生），比高斯 copula 更能表达 tail dependence。Demarta 与 McNeil 的 t-copula 论文是经典参考。citeturn0search8

**形式**：令 \((U_1,\dots,U_d)\) 的 copula 来自多元 t 分布的边缘分布变换；参数包括相关矩阵 \(\Sigma\) 与自由度 \(\nu\)。

**复杂度**：采样通常 \(O(N d^2)\)（Cholesky），若 d 小（典型 2~5）可接受；同步路径只需低维。

**默认参数**  
- `d=2~3`：价格回报、点差/深度因子、波动因子  
- `nu=4~10`（自由度越小尾部越重）  
- `Sigma`：用滚动相关 + shrinkage

**同步 vs 异步**  
- 同步：读取已拟合参数（Risk/Sim 共享的 model registry）并采样  
- 异步：再拟合（MLE/IFM）并更新 `sim_models.params_json`

### 简化 ABM 与零智能订单簿（slippage/成交概率）

**用途**：用简化 agent-based / zero-intelligence 的订单流模型近似短期成交概率、价格冲击与滑点分布。Santa Fe Institute 的连续双拍零智能模型提供了“用少量可测 order-flow 参数预测市场微观结构量”的强参考。citeturn2search0turn2search48

**简化实现建议**（服务内可落地的版本）  
- 状态：最佳 bid/ask、盘口深度桶、短期到达率（market/limit/cancel）  
- 动作：你的执行策略（市价/限价/分片）  
- 输出：`fill_prob(horizon)`, `slippage_dist`, `impact_curve`

复杂度：\(O(T)\)（步进），步数 `abm_steps` 可控；同步路径用 `2k~10k steps` + coarse 粒度。

**何时同步**：  
- 退出非常紧急（horizon <= 30s）且你需要快速估计“限价是否能成交/会否被动错过”时。  

**何时异步**：  
- 回测/校准/反事实，需要更细仿真与更长 horizon。

### Almgren–Chriss 最优执行模型（Execution Plan 的解析骨架）

**用途**：在给定冲击与波动参数下，求解“期望成本 + 风险”的有效前沿，并生成时间分片式执行轨迹。Almgren 与 Chriss 的论文给出经典线性冲击下的解析结构与 L-VaR 讨论点。citeturn0search4turn0search6

典型目标（示意）：

\[
\min_{\{x_k\}} \ \mathbb{E}[C(\{x_k\})] + \lambda \cdot \mathrm{Var}(C(\{x_k\}))
\]

其中成本 \(C\) 含临时冲击与永久冲击项（简化线性/幂律均可）。

复杂度：若用解析解或凸优化，通常 \(O(K)\)~\(O(K^3)\)（K 为时间切片数）；同步路径 K 小（3~8）即可。

**默认参数**  
- `K=3`（同步），`K=8~20`（异步/离线）  
- `lambda`（风险厌恶）：由 PayoffSpec 的 `objective` 与 `p_loss_max` 映射

### Exit Intent → Execution Plan 默认规则与 schema

#### Schema（字段与类型）

| 对象 | 字段（示例） | 类型 |
|---|---|---|
| `TradeCandidate` | `candidate_id`, `strategy_id`, `symbol`, `side`, `quantity`, `entry_price`, `mark_price`, `time_in_position_s`, `account`, `venue`, `metadata` | string/number/object |
| `PayoffSpec` | `horizon_s`, `objective`(min_es/max_ev/min_var), `pnl_components`, `risk_constraints`(p_loss_max/es_pnl_min), `cost_model`(fees/slippage) | number/string/array/object |
| `SimResult` | `sim_run_id`, `summary`(ev,var,es,p_loss,fill_prob), `recommendations`, `diagnostics`(latency,ess,warnings) | object |
| `ExecutionPlan` | `exec_plan_id`, `intent_id`, `plan_type`, `slices`, `slice_interval_s`, `order_type`, `limit_offset_ticks`, `fallback`, `constraints`, `policy_tags` | object |

#### 示例 JSON（四件套）

```json
{
  "trade_candidate": {
    "candidate_id": "tc_c3f5",
    "strategy_id": "strat_12",
    "symbol": "MES",
    "side": "SELL",
    "quantity": 2,
    "entry_price": 5071.25,
    "mark_price": 5070.75,
    "time_in_position_s": 420,
    "account": "DU123456",
    "venue": "IB",
    "metadata": {
      "reason": "reverse_signal",
      "signal_family": "dom",
      "position_source": "account_snapshot"
    }
  },
  "payoff_spec": {
    "horizon_s": 30,
    "objective": "min_es",
    "pnl_components": ["price_move", "slippage", "fees"],
    "risk_constraints": {
      "p_loss_max": 0.25,
      "es_pnl_min": -80.0
    },
    "cost_model": {
      "fee_per_contract": 1.2,
      "slippage_model": "slippage_abm"
    }
  },
  "sim_result": {
    "sim_run_id": "sr_1c2f",
    "summary": {
      "ev_pnl": 12.3,
      "p_loss": 0.18,
      "var_95": -45.0,
      "es_95": -62.7,
      "expected_slippage": 6.25,
      "fill_prob_30s": 0.92
    },
    "recommendations": {
      "exit_urgency": "high",
      "suggested_plan_type": "time_sliced"
    },
    "diagnostics": { "latency_ms": 63, "warnings": [] }
  },
  "execution_plan": {
    "exec_plan_id": "ep_88aa",
    "intent_id": "intent_77d1",
    "plan_type": "time_sliced",
    "slices": 3,
    "slice_interval_s": 5,
    "order_type": "LIMIT",
    "limit_offset_ticks": 1,
    "fallback": { "order_type": "MARKET", "after_s": 12 },
    "policy_tags": ["sim_enabled", "min_es", "abm_v1.3.2"]
  }
}
```

#### 默认决策规则（EV 阈值 / P(loss) / ES sizing）

> 这部分是“上一版报告提出的 guardrail + 概率软约束”的延伸：硬风控不动，仿真用于退出方式与仓位/分片 sizing 的概率约束。

规则建议（可全部 feature flag 化）：

1) **硬约束优先**：任何硬规则触发（max loss / position limit / cooldown guard）直接执行硬动作，不等待高精度仿真。  
2) **执行方式选择**：  
   - 若 `P(loss) > p_loss_max` 或 `ES_95 < es_pnl_min` → 提升紧急度：优先更激进（market 或更近的 limit、缩短 horizon、减少 slices）。  
   - 若 `fill_prob(horizon) < fill_prob_min` → 避免“挂单不成交导致风险扩大”，选择更激进或增加 fallback。  
3) **分片与数量（sizing）**：  
   - 若预期滑点 ES 高 → 平均分片更小、更多 slices；但需考虑超时与错过风险。  
4) **风险提示**：当仿真 `ESS` 过低/警告出现（模型失配、参数过旧、超时）→ 降级并在 decision_trace 写入 `sim_degraded`。

## Exit Intent 与 Execution Plan 分拆：改造设计与集成点

本节是在“上一版报告的策略退出委派 + 风控单点主责”基础上，按你要求给出更细的**后端服务拆分、API、DB、前端页面、payload、序列图与伪代码**。现有代码已经存在“退出意图委派到 Risk”的机制（StrategyOrderExecutor 内部识别 exit 并调用 recorder；资源装配中注入 `create_exit_intent`）。fileciteturn65file1L1-L1 fileciteturn72file2L1-L1

### 后端服务改造要点

#### Risk Service：新增/强化的接口与内部对象

建议将 Risk Service 的退出链路显式拆成两段：

- **Exit Intent（为什么退出）**：策略信号/规则触发/人工干预等 → 形成意图对象，写库、写 trace  
- **Execution Plan（怎么退出）**：调用 Simulation Service 得到概率摘要 + 推荐 → 结合 guardrail 与策略偏好 → 生成执行计划 → 发往 Orders

新增/调整 API（建议）：

| API | 方法 | 说明 | 关键字段 |
|---|---|---|---|
| `/risk/exit/intents` | POST | 接收策略委派的退出意图（现有已注入调用点） | `intent_id`, `decision_trace_id`, `trade_candidate`, `reason` |
| `/risk/exit/plans` | POST | 根据 intent 创建执行计划（内部会调用 Sim） | `exec_plan_id`, `sim_run_id`, `plan_json` |
| `/risk/exit/execute` | POST | 按 plan 执行（落到 Orders） | `exec_plan_id`, `orders[]` |
| `/risk/exit/summary` | GET | 运行态摘要（现有 Audit 功能检查也会探测） | `items/logs/orders/intents` |

Risk 路由组与服务基础结构在仓库中已有（如 evaluation/rules/metrics 路由与 `RiskService`）。fileciteturn69file1L1-L1 fileciteturn69file2L1-L1 fileciteturn70file0L1-L1

#### Simulation Service：作为外部依赖注入 Risk（客户端）

参照 `AsyncOrdersClient` 的实现方式（支持 base_url resolver、超时、重试），在 Risk 中新增 `SimulationClient`：

- `estimate(trade_candidate, payoff_spec, timeout_ms)`：同步  
- `create_run(...)/get_run(...)`：异步  

并在 Risk 的关键路径（生成 ExecutionPlan 前）调用。

#### Orders Service：支持执行计划与仿真字段透传/持久化

Orders 路由 `OrderSubmissionPayload` 已经 `extra="allow"` 并将 extra 写入 `raw_payload`，因此首期可以“无需改 schema 就先透传”，但为了查询/索引与审计，建议二期把关键字段升格为显式列。fileciteturn73file9L1-L1

### DB 表与迁移（Risk/Sim/Orders/Audit）

#### Orders：增加索引字段（建议二期必须做）

在 `orders` 表上新增列（并同步到 `OrderRecord._COLUMN_MAP`）：

- `decision_trace_id` TEXT NULL  
- `sim_run_id` TEXT NULL  
- `exec_plan_id` TEXT NULL  
- `sim_summary` JSON/TEXT NULL（可选）  

模型位置：`src/orders/models.py`。fileciteturn73file0L1-L1

#### Audit：增加“决策链与反事实”表

Audit 侧可选择：

- 直接读 Sim DB + Orders DB 聚合（查询复杂但少写入）  
- 或在 Audit DB 中冗余写入（推荐）：`decision_traces`, `sim_runs`, `sim_results`, `exec_plans`, `counterfactual_jobs`, `counterfactual_results`

Audit 的 ingest/查询/AI 分析入口在 `src/audit_service/api.py`，可扩展 repository 与 schemas。fileciteturn65file12L1-L1

### 前端页面与组件规格（frontend）

仓库存在独立前端工程 `frontend`（package.json 明确存在），并且有运行脚本 `scripts/run/frontend.sh`。

建议新增页面（路由层级示例）：

1) **Decision Flow Editor（决策流编辑器）**  
   - 用于配置“Exit Intent → Plan”的规则图（阈值、优先级、降级策略、fallback 链）  
   - 组件：节点面板（条件/动作）、参数面板（per-template/per-symbol 覆盖）、校验与发布按钮  
2) **Per-Template Config（模板配置）**  
   - 对应 `sim_templates` 与 risk 的 `exit_config`（可双向镜像）  
3) **Sim Run Viewer（仿真运行查看器）**  
   - 查询 `sim_runs/sim_results`，展示摘要、分布图（VaR/ES 曲线）、warnings  
4) **Counterfactual Comparison Panel（反事实对比）**  
   - 选择同一批 intents/orders，切换 risk 开关或执行模板，展示 PnL 分布变化  
5) **Admin Feature Flags（开关管理）**  
   - 支持热切换（SIM_SERVICE_ENABLED、模型版本、预算）  
   - 权限控制（仅 admin）


**热切换语义（hot-switch）**  
- 对交易路径生效但需“版本化”：改动写入 `config_version`，Risk 在 decision_trace 记录本次使用版本，避免“同一笔交易链路中途变动导致不可复现”。

### 新流程序列图（Exit Intent → Sim → Execution Plan → Orders）

```mermaid
sequenceDiagram
  autonumber
  participant S as StrategyOrderExecutor
  participant R as Risk Service
  participant M as Simulation Service
  participant O as Orders Service
  participant A as Audit Service

  S->>R: POST /risk/exit/intents (intent + candidate)
  R->>R: decision_trace.start(stage="risk.exit_intent")
  R->>M: POST /sim/estimate (timeout=80ms)
  alt sim ok
    M-->>R: sim_run_id + sim_summary + rec_plan
    R->>R: build ExecutionPlan(exec_plan_id)
  else sim timeout/degraded
    M-->>R: status=timeout/degraded + warnings
    R->>R: fallback plan (guardrail default)
  end
  R->>O: POST /orders (exec_plan_id, sim_run_id, decision_trace_id)
  O-->>A: ingest order/status/fill events
  R-->>A: ingest decision_trace (optional) / or Audit queries Risk DB
  M-->>A: sim_runs/sim_results (optional ingest)
```

### Risk Service 调用 Sim 的伪代码（示例）

```python
def build_execution_plan(intent, candidate, config):
    dt_id = ensure_decision_trace(intent.correlation_id)

    if not config.SIM_SERVICE_ENABLED:
        return fallback_plan(intent, dt_id, reason="sim_disabled")

    sim_req = {
        "correlation_id": intent.correlation_id,
        "decision_trace_id": dt_id,
        "run_mode": "sync",
        "timeout_ms": config.SIM_SYNC_TIMEOUT_MS,
        "budget": budget_from_config(config, intent.urgency),
        "trade_candidate": candidate,
        "payoff_spec": payoff_spec_from_intent(intent, config),
        "model_versions": config.model_versions
    }

    sim_resp = sim_client.estimate(sim_req)
    if sim_resp.status != "ok":
        record_trace(dt_id, stage="sim", status="degraded", warnings=sim_resp.warnings)
        return fallback_plan(intent, dt_id, reason="sim_degraded")

    # Default decision rules
    if sim_resp.summary["p_loss"] > config.P_LOSS_MAX:
        urgency = "high"
    else:
        urgency = "normal"

    plan = merge_plan(sim_resp.recommendations["suggested_exec_plan"], config.exit_policy)
    exec_plan_id = persist_exec_plan(dt_id, sim_resp.sim_run_id, plan, intent)
    record_trace(dt_id, stage="plan", exec_plan_id=exec_plan_id)

    return exec_plan_id, plan, sim_resp.sim_run_id
```

（以上伪代码对应的真实落点：Risk 侧新增 `SimulationClient` 与 `exec_plans` 持久化；Orders 侧 payload 透传字段可直接放入 extra/raw_payload，再逐步升格为列。）fileciteturn70file0L1-L1 fileciteturn73file9L1-L1

## 订单流性能与审计分析增强（含反事实与 AI 集成）

本节在“上一版报告的审计/归因框架”上扩展：给出 DB、API、指标、可视化与 AI 模型/启发式的具体落地设计。Audit 服务现有能力包括：事件 ingest、funnel、事件检索、AI analyze、以及 toolbox 诊断任务（服务健康检查、订单一致性检查、同步回填等）。fileciteturn65file12L1-L1

### 需要新增/强化的审计数据对象

建议把“因果归因”标准化为 **Decision Trace**（链式事件）：

- `strategy_stage`: signal → order_request → (blocked/delegated/submitted)  
- `risk_stage`: guardrail checks、exit_intent_recorded、plan_generated  
- `sim_stage`: sim_run_started/finished、warnings、summary  
- `orders_stage`: accepted/rejected、latency、fills  
- `outcome_stage`: realized_pnl、slippage_actual、vs sim_pred  

这要求新增表（或在 audit_events.params 中结构化存储）：

- `decision_traces`：主对象（强推荐表化，便于查询、索引、画图）
- `sim_runs/sim_results`：可从 Sim DB 同步，或在 Audit DB 冗余
- `exec_plans`：同上
- `counterfactual_jobs/results`：反事实批处理产物

### 指标体系（metrics）与采集方法

| 指标组 | 指标 | 计算方式 | 用途 |
|---|---|---|---|
| 延迟 | `latency_p50/p95/p99`（按 stage） | decision_trace 时间戳差 | 识别瓶颈（sim 是否影响交易路径） |
| 仿真校准 | **Brier score**（二分类事件，如“30s 内是否成交”）、coverage（VaR/ES） | 预测概率 vs 实际事件citeturn1search3 | 检测模型漂移/失配；触发重新校准 |
| 执行质量 | fill ratio、fill time、slippage 分布（p50/p95） | Orders + fills | 判断 ExecutionPlan 优劣 |
| 风控影响 | blocked/delegated/forced_exit 比例 | Strategy/Risk 事件计数 | 风控对收益/交易频率影响 |
| 反事实收益 | ΔPnL 分布（开关切换） | replay + Sim counterfactual | 评估 risk switch 的收益/风险权衡 |

### 可视化 mock（示例：决策链时间线）

```mermaid
timeline
  title Decision Trace Timeline (example)
  2026-03-02 23:15:01 : strategy.signal_generated
  2026-03-02 23:15:01 : strategy.exit_intent_delegated
  2026-03-02 23:15:01 : risk.intent_received (decision_trace_id)
  2026-03-02 23:15:01 : sim.estimate_started
  2026-03-02 23:15:01 : sim.estimate_finished (sim_run_id)
  2026-03-02 23:15:01 : risk.exec_plan_persisted (exec_plan_id)
  2026-03-02 23:15:02 : orders.submitted (order_id)
  2026-03-02 23:15:05 : orders.filled (avg_fill_price)
  2026-03-02 23:15:05 : outcome.attributed (slippage_actual vs predicted)
```

### 反事实分析 API 与离线 replay 作业设计

#### 反事实 API（Audit 侧）

- `POST /audit/counterfactual/jobs`  
  输入：时间窗/策略/标的 + 需要切换的开关（例如 `SIM_SERVICE_ENABLED=false` 或某个 risk 阈值变化）  
  输出：`job_id`

- `GET /audit/counterfactual/jobs/{job_id}`  
  输出：状态、进度、结果引用

- `GET /audit/counterfactual/jobs/{job_id}/result`  
  输出：ΔPnL 分布摘要（EV/Var/ES）、按归因维度分解（strategy vs guardrail vs sim vs exit）

#### batch replay（离线）

- 数据源：Orders（真实 fills）、Risk 决策链、Sim 模型参数  
- 方法：对同一批历史决策（intent）重跑“如果关闭某开关/替换模板”会得到什么执行计划与预期分布；再用实际市场轨迹/简化价格模型生成“反事实 PnL 分布”。  
- 产物：`counterfactual_results`（分布摘要 + 不确定性区间）

### Audit AI 集成：消费 sim_runs/sim_results 的分析任务

Audit 已有 AI analyze 入口（`POST /audit/ai/analyze`）与 `AuditAiService` 框架，可扩展以下模型/启发式：

1) **异常检测（Anomaly Detection）**  
   - 输入特征：`expected_slippage` vs `actual_slippage`、`fill_prob` vs `filled_in_horizon`、latency、订单拒绝原因、market regime（波动/点差）  
   - 输出：异常分数、top contributors、建议动作（例如“降低 limit offset”“增大 fallback aggressiveness”）

2) **校准漂移检测（Calibration Drift）**  
   - 对 `fill_prob`、`p_loss` 等概率输出计算滚动 Brier score 与可靠性曲线（reliability diagram）  
   - 漂移触发：自动创建 issue（Audit issues）并建议回滚模型版本或降低同步预算

3) **因果归因（Causal Attribution）**  
   - 目标：将收益/损失分解到 `strategy decision`、`guardrail blocks`、`sim-induced plan changes`、`execution outcomes`  
   - 方法：以 decision_trace 为因果图骨架，结合反事实 job 的 ΔPnL 作为估计量

UI 输出（示例 widget）：

- “Sim 预测 vs 实际滑点散点图（按模板着色）”
- “P(loss) 校准曲线（每周滚动）”
- “Top 10 归因损失：开关/模板/策略维度”

（Audit 服务现有 issues、events、toolbox 输出结构已具备承接这些结果的落点。）fileciteturn65file12L1-L1

## 分阶段实施计划、变更清单与开发者上手

本节保留“上一版报告的 phased rollout + feature flag + 校准监控”的骨架，并按你要求补充：具体文件路径（以仓库结构为准）、DB 迁移、测试类型、风险与缓解、以及把 Simulation Service 上手步骤写入 `agent.md`。

> 注：仓库当前存在 `agents.md`（复数）文件。你要求新增写入 `agent.md`，因此建议 **新增 `agent.md`（根目录）**，并在 `agents.md` 顶部追加链接/索引指向新文件，避免团队成员只读到旧入口。fileciteturn63file1L1-L1

### 阶段化路线图与任务拆解

| 阶段 | 里程碑 | 代码/文件变更（路径） | 测试 | 估计工作量 | 主要风险与缓解 |
|---|---|---|---|---|---|
| Phase 0 | 契约与脚手架 | 新增 `src/sim_service/`（application/api/schemas/config/engine）；新增 `docker/Dockerfile.sim`；更新 `public/docker-compose.yml` 增加 sim；新增 `config/sim_service.env.example`、`scripts/env/generate_sim_env.py`；新增 `agent.md` | 单元测试（schemas/config）；compose 健康检查 e2e | 中 | 服务发现/依赖不一致 → 复用 `RedisServiceDiscovery` 与统一 `/healthz` |
| Phase 1 | “只读接入” + 透传 ID | Risk 新增 `SimulationClient`（`src/risk_service/`）；Risk 生成 `decision_trace_id` 并调用 `/sim/estimate` 但**不改变执行**（shadow mode）；Orders 透传 extra→`raw_payload`（无需 DB） | 集成测试（Risk↔Sim mock）；回归（Orders API） | 中 | 影响延迟 → shadow mode + 超时严格（80ms）+ 降级 |
| Phase 2 | 执行计划生效（有限范围灰度） | Risk 引入 ExecutionPlan 并对少量 symbol/策略启用；Orders 增列 `exec_plan_id/sim_run_id/decision_trace_id`（DB migration + `OrderRecord`） | e2e（从 intent 到 fills）；回滚测试 | 高 | 执行策略错误导致滑点变差 → feature flag + per-template 灰度 + offline backtest 验证 |
| Phase 3 | Audit 增强 + 反事实闭环 | Audit 新增 decision_traces/sim_runs/exec_plans 查询与 dashboard；新增 counterfactual jobs；Audit AI 增加漂移/异常/归因 | 端到端报表一致性；离线 replay 校验 | 高 | 归因不可信 → 明确不确定性区间 + 与实际对账（Brier/coverage） |

### 需要新增/修改的关键文件清单（以仓库路径为准）

**后端新增（Simulation Service）**  
- `src/sim_service/application.py`：FastAPI app、依赖注入、注册/健康检查（参照其他 service application）fileciteturn77file6L1-L1  
- `src/sim_service/api.py`：`/sim/estimate`、`/sim/runs`、`/sim/templates` 等  
- `src/sim_service/schemas.py`：TradeCandidate/PayoffSpec/SimResult/ExecutionPlan（你要求的接口契约）  
- `src/sim_service/engine/`：mc.py、importance_sampling.py、smc.py、tcopula.py、abm.py、almgren_chriss.py  
- `src/sim_service/repository.py` + migration：sim_runs/sim_results/exec_plans/decision_traces  
- `docker/Dockerfile.sim`（仿照 `docker/Dockerfile.orders` / `docker/Dockerfile.risk`）fileciteturn65file16L1-L1  
- `config/sim_service.env.example`（仿照 `config/orders_service.env.example`）fileciteturn63file0L1-L1  
- `scripts/env/generate_sim_env.py`（仿照 `scripts/env/generate_orders_env.py`）fileciteturn63file10L1-L1  
- `public/docker-compose.yml` 增加 sim service（现有 compose 文件存在）fileciteturn65file11L1-L1  

**Risk Service 修改**  
- 新增 `src/risk_service/sim_client.py`（类 AsyncOrdersClient 的结构）  
- 修改 `src/risk_service/service.py`：Exit Intent → Plan → Orders；写 decision_trace；保存 exec_plan fileciteturn70file0L1-L1  
- 修改/新增 `src/risk_service/routes/exit_*.py`（或在现有 routes 中加端点）fileciteturn69file1L1-L1  

**Strategy 修改**  
- 修改 `src/strategy/orders_client.py`：`OrderSubmissionRequest` 增加可选字段并在 `as_payload()` 输出；delegate exit intent 时携带 `decision_trace_id`（若已生成）fileciteturn65file1L1-L1  
- `src/strategy/resources.py`：注入/装配新增 client（若策略侧也需要调用 sim viewer 可选）fileciteturn72file2L1-L1  

**Orders 修改（Phase 2）**  
- `src/orders/models.py`：`OrderRecord` 增列映射与序列化（DB migration 同步）fileciteturn73file0L1-L1  
- `src/orders/routes/orders.py`：payload 显式字段（可先不做，依赖 extra→raw_payload 过渡）fileciteturn73file9L1-L1  
- `src/orders/repository.py`、`src/orders/service.py`：查询过滤支持新字段（可选）fileciteturn73file4L1-L1 fileciteturn73file5L1-L1  

**Audit 修改**  
- `src/audit_service/api.py`：新增 sim_runs/exec_plans/decision_traces/counterfactual API；AI analyze 接入新特征fileciteturn65file12L1-L1  
- `src/audit_service/repository.py`：新增查询与写入逻辑  
- `src/audit_service/ai.py`：新增异常/漂移/归因模块（若存在对应文件）

**前端修改（frontend-model-ops）**  
- 新增页面与组件：DecisionFlowEditor、SimRunViewer、CounterfactualPanel、FeatureFlagAdmin  
- 对接后端：Risk/Audit/Sim API  
（前端工程存在于 `frontend-model-ops/package.json`。）fileciteturn76file0L1-L1

### 测试策略（unit / integration / e2e）

- Unit：  
  - Sim engine 各算法：固定随机种子回归（输出分布摘要稳定）  
  - schema 校验：pydantic/类型边界  
- Integration：  
  - Risk↔Sim：mock Sim 返回/超时，验证降级路径与 trace 记录  
  - Risk↔Orders：带 `exec_plan_id` 下单，Orders 端 raw_payload/列写入一致  
- E2E：  
  - 从 Strategy exit intent → Risk plan → Orders fills → Audit trace → Counterfactual job 全链路 smoke

### 监控与校准（Brier score、回测、报警）

- 在线：  
  - stage latency（sim/risk/orders）  
  - sim degraded rate（timeout/ess_low）  
- 校准：  
  - Brier score（如 `fill_prob_30s`）与可靠性曲线（每周/每月）citeturn1search3turn1search1  
  - VaR/ES coverage（预测 95% 置信下实际落在尾部的比例）citeturn1search3  
- 报警：  
  - Brier/coverage 漂移超过阈值 → 自动降级到 `SIM_SERVICE_ENABLED=false` 或回滚模型版本

### developer onboarding：写入 `agent.md`（新文件，根目录）

建议在 `agent.md` 中加入以下内容（要点清单）：

1) **构建与运行**  
   - `docker build -f docker/Dockerfile.sim ...`  
   - `scripts/env/generate_sim_env.py` 生成 `.env.sim`（对齐 orders env 生成方式）fileciteturn63file10L1-L1  
   - `docker compose -f public/docker-compose.yml up algo-trader-sim`fileciteturn65file11L1-L1  

2) **服务注册与发现**  
   - 说明如何通过 `RedisServiceDiscovery` 注册服务名、health_url、ttl  
   - 如何在 Risk 中配置 resolver（Sim base_url 自动解析）fileciteturn77file1L1-L1  

3) **健康检查**  
   - `/healthz`、`/readyz` 的依赖判定  
   - 本地排障：Redis/DB 不通时的日志关键字

4) **日志格式**  
   - 强制字段：`correlation_id/decision_trace_id/sim_run_id/exec_plan_id`  
   - 采样率与敏感信息脱敏规则（如 account）

5) **CI/CD 注意事项**  
   - 单元测试命令、lint、镜像发布（仿照现有 services）  
   - feature flags 默认关闭，避免未配置就上交易路径

（同时在现有 `agents.md` 顶部加一句“Simulation Service onboarding 见 agent.md”。）fileciteturn63file1L1-L1

## 附录

### 本次检视的仓库文件与入口（按路径）

- `src/strategy/orders_client.py`：`StrategyOrderExecutor`/`AsyncOrdersClient`/`OrderSubmissionRequest`/`OrdersEventBridge`（策略下单、退出委派、事件订阅）fileciteturn65file1L1-L1  
- `src/strategy/resources.py`：装配与注入（含 `create_exit_intent` 相关注入点）fileciteturn72file2L1-L1  
- `src/risk_service/routes/evaluation.py`：`/risk/evaluate/order`、`/risk/evaluate/position`fileciteturn69file3L1-L1  
- `src/risk_service/service.py`：`RiskService`（含退出相关运行态、动作→订单的派发逻辑）fileciteturn70file0L1-L1  
- `src/orders/routes/orders.py`：`GET/POST /orders`、取消/同步等 APIsfileciteturn73file9L1-L1  
- `src/orders/models.py`：`OrderRecord`/`OrderFillRecord`/`OrderQuery`（订单持久化模型）fileciteturn73file0L1-L1  
- `src/audit_service/api.py`：审计 ingest、funnel、events、AI analyze、toolbox 等fileciteturn65file12L1-L1  
- `src/common/discovery.py`、`src/server/discovery.py`：服务发现/注册fileciteturn77file1L1-L1 fileciteturn77file0L1-L1  
- `public/docker-compose.yml`：本地 compose 入口fileciteturn65file11L1-L1  
- `config/orders_service.env.example`、`scripts/env/generate_orders_env.py`：env 例子与生成脚本参考fileciteturn63file0L1-L1 fileciteturn63file10L1-L1  
- `frontend-model-ops/package.json`、`scripts/run/frontend_model_ops.sh`：前端工程与运行脚本fileciteturn76file0L1-L1 fileciteturn76file2L1-L1  
- `agents.md`：现有 agent 指南入口（建议新增 `agent.md`）fileciteturn63file1L1-L1  
- `docs/modules/order_flow_and_responsibility.md`、`docs/exit_engine_design.md`：架构/职责/退出引擎设计文档fileciteturn65file18L1-L1 fileciteturn70file5L1-L1  

### 外部关键参考来源（论文/官方站点优先）

- entity["people","Paul Glasserman","author of mc finance book"]，《Monte Carlo Methods in Financial Engineering》（Springer）citeturn1search3  
- entity["people","P. W. Glynn","importance sampling author"] & entity["people","D. L. Iglehart","importance sampling author"]，“Importance Sampling for Stochastic Simulation”（Stanford 页面含 PDF）citeturn1search5  
- entity["people","N. J. Gordon","particle filter author"] / entity["people","D. J. Salmond","particle filter author"] / entity["people","A. F. M. Smith","particle filter author"]，1993 bootstrap/particle filter 原始论文 PDFciteturn3search22  
- entity["people","Stefano Demarta","t-copula author"] & entity["people","Alexander J. McNeil","t-copula author"]，“The t Copula and Related Copulas”（ETH 研究收藏条目）citeturn0search8  
- entity["people","Robert Almgren","optimal execution author"] & entity["people","Neil Chriss","optimal execution author"]，“Optimal execution of portfolio transactions”（Journal of Risk 页面）citeturn0search4  
- entity["organization","Santa Fe Institute","Santa Fe, NM, US"]，零智能订单簿/连续双拍模型 working paper（含 PDF）citeturn2search0turn2search48  

（如你希望补充中文资源：可在下一轮把你常用的中文教材/讲义、或 CNKI/高校课件链接给我，我可以按同样“契约—实现—校准”的框架把术语、公式与工程参数默认值进一步本地化。）