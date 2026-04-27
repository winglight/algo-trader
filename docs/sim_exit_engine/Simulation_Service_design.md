# 架构深研与独立 Simulation Service 集成设计报告

## 执行摘要

本次深研重点围绕交易链路 **Strategy → Risk(Guardrail/Exit Engine) → Orders → Audit** 的现状梳理与在此链路中引入 **方案 A：独立 Simulation Service** 的完整落地设计（后端/前端/数据库/API/配置/部署/可观测性/灰度与回滚）。核心结论如下。

现有实现中，“策略下单”由策略侧执行器生成下单请求并调用 Orders 服务；在策略侧会进行本地/远端风控评估、并对“退出/平仓类意图”进行委派（delegate）给 Risk 服务；Risk 服务既提供 **/risk/evaluate/order** 这类评估接口，也在自身 `RiskService` 中实现了与退出相关的运行态管理、去重/冷却、以及将风控动作转化为真实订单并发往 Orders 服务的机制；Orders 服务以 **/orders** 为核心入口，支持“extra=allow”并将多余字段合并进 `raw_payload`，天然具备一定的向后兼容扩展空间；Audit 服务提供审计漏斗（funnel）、事件检索、AI 分析与诊断工具箱等能力，可作为引入仿真后“因果归因/反事实评估”的承载层。

在此基础上，本报告按你指定的变更采用 **方案 A（独立 Simulation Service）**：将概率仿真（MC/重要抽样/SMC/ t-copula/简化 ABM/Almgren–Chriss）沉淀为独立服务，提供**同步低延迟估计**与**异步高精度批处理**两条运行模式；Risk 服务在“Exit Intent → Execution Plan”分拆之后，以 Simulation 输出驱动执行计划生成（ExecutionPlan），并将 `sim_run_id / exec_plan_id / decision_trace_id` 全链路透传到 Orders 与 Audit，从而实现：更好的退出执行质量（更低冲击/更可控尾部风险）、更可解释的风控决策链、以及可量化的反事实收益评估（例如“开启某个风险开关对 PnL 分布的影响区间”）。

最终交付覆盖：独立 Simulation Service 的模块与数据设计（DB+API+配置+部署契约+缓存与队列+日志标签）、概率仿真算法与默认决策规则、Exit Intent 与 Execution Plan 分拆的后端/前端改造清单、审计与性能分析增强（含反事实 API 与离线 replay 作业）、以及按阶段的实施计划（含 feature flags、测试、监控与校准指标如 Brier score）。外部理论依据以原始/官方来源为主：Glasserman 的金融工程蒙特卡罗教材、Glynn & Iglehart 的重要抽样经典论文、Gordon-Salmond-Smith 的 bootstrap/particle filter 原始论文、Demarta-McNeil 的 t-copula、Almgren-Chriss 的最优执行模型、以及 Santa Fe Institute 的零智能订单簿/连续双拍模型。

## 现有系统架构与数据流

本节整合“上一版报告的架构结论”并以仓库代码为锚点展开：现有系统是典型的多服务形态（Strategy / Risk / Orders / Audit 等），并带有服务发现与健康检查入口。服务发现相关实现位于 `src/server/discovery.py` 与 `src/common/discovery.py`。

### 现状核心链路与职责边界

关键链路的“单点主责（single owner）”可概括为：

- **Strategy 侧（执行器）**：将策略信号翻译为 `OrderSubmissionRequest`，在本地做一层风险校验（含“退出冷却/持仓为零”等 guard），必要时调用 Risk 服务作远端评估；若判定为“退出意图”，则会将该意图委派给 Risk 服务处理，而非直接发单。相关逻辑集中在 `src/strategy/orders_client.py` 的 `StrategyOrderExecutor` 与 `AsyncOrdersClient`。
- **Risk Service**：提供 `/risk/evaluate/order`、`/risk/evaluate/position` 等 API（FastAPI 路由），并在 `RiskService` 中维护退出/冷却/去重/运行态统计等，最终将风险动作（close/reduce）转化为对 Orders 服务的真实下单请求。路由与服务实现分别可在 `src/risk_service/routes/evaluation.py` 与 `src/risk_service/service.py` 找到。
- **Orders Service**：提供对外订单 API（`GET /orders`、`POST /orders` 等），并定义 `OrderRecord` 等持久化模型；其 `OrderSubmissionPayload` 允许 `extra="allow"` 并把未知字段并入 `raw_payload`，为后续透传 `sim_run_id/exec_plan_id` 提供了天然的向后兼容落点。路由与模型位于 `src/orders/routes/orders.py`、`src/orders/models.py`。
- **Audit Service**：提供审计事件采集、漏斗分析、事件检索、AI 分析与工具箱任务（如服务健康检查、订单一致性检查等），适合承接“仿真结果→执行结果→归因/反事实”的分析闭环。API 入口在 `src/audit_service/api.py`。

另外，策略侧与 Risk 的“退出意图委派（delegate）”在资源装配层可看到 `create_exit_intent` 等注入点（`src/strategy/resources.py`）。

### 现状系统架构图

```mermaid
flowchart LR
  subgraph FE["Frontend"]
    FE1["frontend<br/>管理/监控界面"]
  end

  subgraph STRAT["Strategy Runtime / Strategy Service"]
    SE["StrategyOrderExecutor<br/>src/strategy/orders_client.py"]
    OC["AsyncOrdersClient<br/>HTTP to Orders"]
    RB["OrdersEventBridge<br/>订阅订单/成交事件"]
  end

  subgraph RISK["Risk Service"]
    REVAL["POST /risk/evaluate/order<br/>routes/evaluation.py"]
    RPOS["POST /risk/evaluate/position"]
    RS["RiskService<br/>src/risk_service/service.py<br/>Exit Engine / Guardrail"]
  end

  subgraph ORD["Orders Service"]
    OAPI["POST /orders<br/>GET /orders<br/>routes/orders.py"]
    ODB[("orders, order_fills<br/>OrderRecord")]
  end

  subgraph AUD["Audit Service"]
    AING["POST /audit/events/ingest"]
    AFUN["GET /audit/funnel"]
    AAI["POST /audit/ai/analyze"]
    ADB[("audit DB")]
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

（前端工程路径存在于 `frontend`，后端 Orders/Risk/Audit 路径如上。）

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

该行为在策略执行器与 Orders/Risk 的接口设计中均有对应实现入口。

### 现有模块与 API/数据结构快照表

| 组件 | 主要职责 | 代表性入口/对象 | 扩展点（与本次改造相关） |
|---|---|---|---|
| Strategy 执行器 | 信号→下单、风险校验、退出委派、订阅成交更新指标 | `StrategyOrderExecutor`, `OrderSubmissionRequest`, `OrdersEventBridge`（`src/strategy/orders_client.py`） | `OrderSubmissionRequest` 增加可选字段（`sim_run_id/exec_plan_id/decision_trace_id`），并向 Orders 透传；退出委派 payload 中增加 `decision_trace_id` 等 |
| Risk Service | 订单评估、持仓评估、退出引擎（冷却/去重/动作→订单）、指标发布 | `/risk/evaluate/order`（`routes/evaluation.py`）、`RiskService`（`service.py`） | 新增 `SimulationClient`；Exit Intent → Execution Plan 分拆；生成并保存 `exec_plan_id`；将决策链写入 `decision_traces` |
| Orders Service | 接单、撤单、查询、同步；订单持久化与事件 | `/orders` 路由（`src/orders/routes/orders.py`）；`OrderRecord`（`src/orders/models.py`） | DB 增列并索引 `exec_plan_id/sim_run_id/decision_trace_id`；事件载荷回传这些字段；为审计与归因提供查询维度 |
| Audit Service | 事件采集、漏斗、问题工单、AI 分析、诊断工具箱 | `src/audit_service/api.py` | 新增：仿真/执行计划视图、反事实 API、校准漂移检测与归因模型输出 |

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
  subgraph SIM["Simulation Service (new)"]
    API["HTTP API<br/>FastAPI + pydantic"]
    ORCH["Run Orchestrator<br/>idempotency / caching"]
    Q[("Job Queue<br/>Redis Streams / Celery / RQ")]
    W1["Worker Pool<br/>CPU-bound sims"]
    W2["Worker Pool<br/>SMC / ABM heavier jobs"]
    C[("Cache<br/>Redis")]
    DB[("Sim DB<br/>Postgres / MySQL")]
    MR["Model Registry<br/>versioned configs"]
  end

  RISK["Risk Service"] -->|sync: /sim/estimate| API
  RISK -->|async: /sim/runs| API

  API --> ORCH --> C
  ORCH --> DB
  ORCH --> Q
  Q --> W1 --> DB
  Q --> W2 --> DB
  W1 --> C
  W2 --> C
  MR --> ORCH
  DB -->|query| AUDIT["Audit Service"]
  FE["frontend"] -->|/exit-engine| API
```

与仓库现有模式对齐：后端使用 FastAPI/Pydantic 在 Orders/Risk/Audit 已被采用（例如 Orders 路由与 payload 定义），因此 Simulation Service 建议沿用同栈以降低工程复杂度与复用现有基础设施（日志、配置隔离、docker-compose）。

### 数据库模式设计（核心表）

> 说明：仓库当前 Orders DB 已存在 `orders`、`order_fills` 等表结构（由 `OrderRecord`/`OrderFillRecord` 映射），本服务可独立数据库（推荐）或复用同 DB schema（慎用）。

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

### REST API 设计（含 JSON 示例）

#### 同步估计接口（交易路径）

- `POST /sim/estimate`（REST `SimService.Estimate`）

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

#### 主程序配置中心（Order Flow Studio 对应）

- `GET /config/order-flow`：读取当前生效的跨服务订单流配置快照
- `PUT /config/order-flow`：更新订单流配置（按配置组覆盖）
- `POST /config/order-flow/validate`：对当前配置执行静态校验
- `POST /config/order-flow/dry-run`：对指定场景执行回放，返回命中路径、建议执行计划、预期审计事件

说明：

- 这组接口应由主程序（统一配置中心）提供，而不是由 Simulation Service 或 Risk Service 单独提供。
- 首期不引入复杂的版本化资源模型；配置更新采用“当前配置 + 配置组启停 + dry-run 验证”的模式。
- 若后续需要审批流或多人并发编辑，再升级为显式版本表与发布记录表。

### 配置参数（feature flags / 超时 / 资源限制 / 版本）

建议采用“分层配置 + 热切换”策略，与仓库现有 env 生成脚本和 compose 部署方式对齐（仓库包含多服务 env example 与生成脚本、compose 文件）。

**配置归属原则（定稿）**

- 与概率仿真模型、仿真预算、模型版本、仿真模板直接相关的配置，归 `Simulation Service` 管理，落在 `sim_templates` 及其配套配置表。
- 与硬风控、退出约束、冷却、白名单、阻断策略直接相关的配置，归 `Risk Service` 管理。
- 与跨服务编排、Order Flow Studio、全局开关、dry-run 开关、配置组启停、跨服务路由选择直接相关的配置，归主程序（`src/server`）管理，作为统一配置中心的事实源。
- 因此，`Order Flow Studio` 是跨 Strategy / Risk / Orders / Simulation 的配置中心，其配置事实源应放在主程序，而不是某一个单独服务。

**核心配置项（示例）**

| 配置键 | 默认 | 说明 | 热切换 |
|---|---:|---|---|
| `SIM_SERVICE_ENABLED` | `false` | 全局开关（是否允许仿真结果真正影响订单流） | 是 |
| `SIM_SERVICE_DRY_RUN` | `true` | dry-run 开关（开启时只产生日志与审计事件，不改变真实执行） | 是 |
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
仓库存在基于 `RedisServiceDiscovery` 的服务发现实现，Simulation Service 应遵循同样的注册/心跳规范，以便 Risk 服务通过 resolver 动态解析 Sim 的 base_url。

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

**本地运行约定（Docker 挂载项目目录，定稿）**

- 当前本地运行环境采用 Docker 容器方式，并将项目目录挂载进容器；新增服务必须保持和现有服务一致的开发/运行方式。
- Simulation Service 与相关前端页面必须支持“容器内运行、代码目录来自宿主机挂载”的模式，避免形成单独的运行惯例。
- 新增服务启动时必须自动生成或校验 env 配置文件：
  - 若缺少服务专属 env，则在容器启动阶段自动执行 env 生成脚本。
  - 生成时要自动替换容器名、服务名、容器内可访问 host，避免沿用宿主机 `localhost` 导致容器间不可达。
- 服务启动后必须完成以下一致性要求：
  - 按统一规范注册到服务发现（含服务名、健康检查地址、TTL）。
  - 被主程序纳入统一转发或聚合入口，避免前端直接依赖容器内部地址。
  - 日志写入挂载后的 `logs` 目录，便于宿主机直接查看与归档。
  - 启动脚本风格与现有 `scripts/run/backend.sh`、`scripts/run/frontend.sh` 保持一致，支持本地单服务启动、重启、状态检查。
  - 优先复用现有公共模块（配置、日志、发现、数据层、Redis 客户端、队列、共享 schema），不要在新服务内重复造轮子。
- 前端若新增 dev server 或 build 入口，也要遵循同一容器挂载模式，确保热更新、日志和环境变量注入方式与现有前端一致。

### 缓存与队列行为（低延迟 + 幂等 + 限流）

**缓存键（cache_key）建议：**

`hash(trade_candidate.core_fields + payoff_spec + model_versions + horizon + exec_mode)`

行为：

- 同步请求：先查 Redis cache（短 TTL）；cache miss → 执行快速估计 → 写回 cache  
- 异步请求：写 `sim_runs`，入队；如发现同 cache_key 近期已有成功结果，可直接“复用结果并返回引用”（节省资源）

**限流/降级：**

- 若队列长度超过 `SIM_ASYNC_QUEUE_MAX`，拒绝低优先级任务（HTTP 429），或只返回“部分摘要 + degraded 标志”
- 若同步超时：返回 `status="timeout"` + fallback 建议，Risk 服务按 guardrail 默认策略执行（保持交易链路安全）
- 若 `SIM_SERVICE_DRY_RUN=true`：允许完整生成仿真摘要与建议执行计划，但 Risk 不将该建议执行到真实 Orders，仅写入 Audit 事件并标记 `dry_run=true`

### 日志与审计标签（贯穿全链路）

Simulation Service 的每个请求/任务必须强制携带并记录：

- `correlation_id`：贯穿 Strategy→Risk→Sim→Orders→Audit  
- `decision_trace_id`：决策链主键（由 Risk 生成）  
- `sim_run_id`：仿真运行主键（由 Sim 生成）  
- （可选）`exec_plan_id`：执行计划主键（由 Risk 或 Sim 输出后固化）  

这些字段需要在 Orders 的 `raw_payload`、最终订单事件与 Audit 事件中保持可见，以便后续归因/反事实。Orders payload 允许 extra 字段并入 `raw_payload` 的实现为此提供了兼容落点。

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
  SE["StrategyOrderExecutor"] --> RISK["Risk Service<br/>Guardrail + Exit Engine"]
  RISK -->|sync / async| SIM["Simulation Service"]
  RISK -->|OrderSubmission + exec_plan_id + sim_run_id| ORD["Orders Service"]
  ORD --> AUD["Audit Service"]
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

**用途**：估计期望收益、VaR/ES、成交概率、滑点分布等。金融工程中 MC 是常用工具，且通常需要方差缩减来提高效率。

**基本 MC 估计**  
对目标函数 \(g(X)\)，采样 \(X_i\sim p(x)\)：

\[
\hat{\mu}=\frac{1}{N}\sum_{i=1}^{N} g(X_i), \quad \mathrm{Var}(\hat{\mu})=\frac{\mathrm{Var}(g(X))}{N}
\]

复杂度：\(O(N)\)。

**重要抽样（Importance Sampling, IS）**  
当关注“罕见事件”（如尾部亏损、极端滑点）时，直接 MC 方差很大。IS 用提议分布 \(q(x)\) 替换 \(p(x)\)，并用权重修正：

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

**用途**：在线估计隐含状态（短期波动状态、流动性状态、冲击参数），把“状态不确定性”纳入退出执行计划（例如：波动突然升高→更激进退出）。SMC 体系与 particle filter 在经典文献中被归纳与系统化。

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

**用途**：在多因子驱动下建模尾部相关与联合极端事件（例如价格跳变与流动性枯竭同时发生），比高斯 copula 更能表达 tail dependence。Demarta 与 McNeil 的 t-copula 论文是经典参考。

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

**用途**：用简化 agent-based / zero-intelligence 的订单流模型近似短期成交概率、价格冲击与滑点分布。Santa Fe Institute 的连续双拍零智能模型提供了“用少量可测 order-flow 参数预测市场微观结构量”的强参考。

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

**用途**：在给定冲击与波动参数下，求解“期望成本 + 风险”的有效前沿，并生成时间分片式执行轨迹。Almgren 与 Chriss 的论文给出经典线性冲击下的解析结构与 L-VaR 讨论点。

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

本节是在“上一版报告的策略退出委派 + 风控单点主责”基础上，按你要求给出更细的**后端服务拆分、API、DB、前端页面、payload、序列图与伪代码**。现有代码已经存在“退出意图委派到 Risk”的机制（StrategyOrderExecutor 内部识别 exit 并调用 recorder；资源装配中注入 `create_exit_intent`）。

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

Risk 路由组与服务基础结构在仓库中已有（如 evaluation/rules/metrics 路由与 `RiskService`）。

#### Simulation Service：作为外部依赖注入 Risk（客户端）

参照 `AsyncOrdersClient` 的实现方式（支持 base_url resolver、超时、重试），在 Risk 中新增 `SimulationClient`：

- `estimate(trade_candidate, payoff_spec, timeout_ms)`：同步  
- `create_run(...)/get_run(...)`：异步  

并在 Risk 的关键路径（生成 ExecutionPlan 前）调用。

#### Orders Service：支持执行计划与仿真字段透传/持久化

Orders 路由 `OrderSubmissionPayload` 已经 `extra="allow"` 并将 extra 写入 `raw_payload`，因此首期可以“无需改 schema 就先透传”，但为了查询/索引与审计，建议二期把关键字段升格为显式列。

### DB 表与迁移（Risk/Sim/Orders/Audit）

#### Orders：增加索引字段（建议二期必须做）

在 `orders` 表上新增列（并同步到 `OrderRecord._COLUMN_MAP`）：

- `decision_trace_id` TEXT NULL  
- `sim_run_id` TEXT NULL  
- `exec_plan_id` TEXT NULL  
- `sim_summary` JSON/TEXT NULL（可选）  

模型位置：`src/orders/models.py`。

#### Audit：增加“决策链与反事实”表

Audit 采用**冗余写入**作为正式方案：`decision_traces`, `sim_runs`, `sim_results`, `exec_plans`, `counterfactual_jobs`, `counterfactual_results` 均在 Audit DB 中保留独立副本。

这样设计的原因：

- Audit 必须保持独立查询能力，不依赖跨服务实时读库。
- dry-run 模式下需要完整记录“仿真建议结果”与“真实执行结果”的对照，只有 Audit 冗余写入才能稳定承载这种对比。
- 审计、反事实和绩效评估属于离线/准实时分析链路，不应把查询压力反压到 Orders 或 Simulation 服务。

Audit 的 ingest/查询/AI 分析入口在 `src/audit_service/api.py`，可扩展 repository 与 schemas。

### 前端页面与组件规格（frontend）

仓库存在独立前端工程 `frontend`（package.json 明确存在），并且有运行脚本 `scripts/run/frontend.sh`。

前端应统一收敛为一个单页控制台：**Exit & Simulation Workspace**。该页面使用左侧边栏承载一级导航，主内容区承载各功能标签；现有 `/exit-engine` 页面不再独立割裂，而是作为此工作台中的 **Exit Engine** 标签直接复用。

推荐信息架构：

1. 左侧固定边栏
   - 顶部为全局筛选：账户、策略、标的、环境（prod/sim）、时间范围。
   - 中部为一级标签：`Exit Engine`、`Order Flow Studio`、`Templates`、`Sim Runs`、`Counterfactual`、`Feature Flags`。
   - 底部为全局状态卡：当前配置版本、最近发布时间、仿真服务健康度、降级开关状态。

2. 顶部全局工具栏
   - 左侧展示当前工作区上下文：策略、模板、版本号、是否存在未发布变更。
   - 右侧提供统一动作：保存配置、参数校验、场景试跑、差异对比、启用/停用配置组、切换 dry-run、开启真实生效。

3. 主内容区
   - 每个标签页共享一致布局：主视图区 + 右侧详情抽屉 + 底部结果或日志区。
   - 标签切换不丢失上下文，便于在 Exit、仿真、反事实之间来回对照。

各标签页布局建议：

1. **Exit Engine**
   - 主视图区沿用现有 `/exit-engine` 能力，显示退出规则总览、策略命中情况、近实时状态。
   - 左栏显示退出意图列表：最近触发、冷却中、被阻断、已委派。
   - 中栏显示当前命中的规则卡片：`P_loss`、`ES`、冷却窗口、重复去重、reduce-only 约束。
   - 底部显示 24 小时决策统计：通过、阻断、降级、超时，以及主要原因分布。
   - 点击任意意图后，右侧抽屉展示对应的 `decision_trace` 摘要和关联执行计划。

2. **Order Flow Studio**
   - 这是订单流参数配置的核心页面，采用三栏布局：左侧场景清单，中间流程画布，右侧节点配置面板。
   - 中间流程画布使用固定骨架流程，自左向右展示，不允许删除主节点，但允许在节点内配置条件分支：
     - `Intent Ingest`：配置输入字段映射、策略白名单、标的过滤、紧急度映射。
     - `Risk Gate`：配置硬风控阈值、冷却规则、最小持仓、是否允许 reduce-only、阻断原因模板。
     - `Sim Estimate`：配置同步/异步模式、`timeout_ms`、`mc_paths`、模型版本、缓存策略、超时降级动作。
     - `Plan Builder`：配置切片数量、限价偏移、时间分片、urgency 到执行策略的映射、fallback chain。
     - `Orders Emit`：配置订单类型、TIF、venue、最大滑点、失败重试、是否允许市场单兜底。
     - `Audit Trace`：配置 trace 级别、采样率、标签、是否写入反事实候选集。
   - 右侧节点配置面板分为四个折叠区：
     - 基础参数：当前节点的核心字段和默认值。
     - 条件覆盖：按 `symbol`、`strategy_id`、`intent_type`、`urgency` 设置覆盖规则。
     - 前后依赖：展示该节点依赖上游哪些输出字段，会产出哪些下游字段。
     - 生效范围：展示当前修改影响的模板、策略和账户。
   - 底部增加“流程预览”区，用于保存后验证订单流运行逻辑：
     - `Scenario Matrix`：内置场景包括 `sim_timeout`、`p_loss_breach`、`cooldown_hit`、`reduce_only`、`max_slippage_hit`、`orders_reject`，也支持自定义输入。
     - `Path Replay`：根据场景高亮流程图中的命中路径，并逐节点展示输入、命中规则、输出结果。
     - `Execution Plan Preview`：展示最终生成的执行计划，包括切片表、订单类型、价格偏移、预期成交概率、预期风险指标。
     - `Orders Output Preview`：展示实际会提交给 Orders 的 payload 示例，以及降级时的替代 payload。
     - `Dry-Run Compare`：并排对比“当前真实订单流结果”和“仿真建议订单流结果”，显示差异节点、建议动作、预期收益/风险变化。
   - 首期生效机制：
     - 保存配置后立即写入主程序配置中心，但是否生效取决于配置组启用状态。
     - 默认开启 `SIM_SERVICE_DRY_RUN=true`，此时仿真仅产生日志与 Audit 事件，不改变真实订单流。
     - 只有在 `SIM_SERVICE_ENABLED=true` 且显式关闭 dry-run 后，仿真生成的 Execution Plan 才可真正影响真实下单。
     - 首期不要求“回滚”能力；若要停用，直接关闭配置组或重新开启 dry-run。

3. **Templates**
   - 左侧列表展示 `sim_templates`、退出模板和执行模板，含版本、状态、负责人、最近修改时间。
   - 中间详情区展示模板结构：输入假设、仿真预算、执行策略、降级策略。
   - 右侧展示该模板当前绑定的 Order Flow 版本，以及被哪些策略/标的引用。
   - 支持“克隆模板后编辑”，避免直接改线上模板。

4. **Sim Runs**
   - 顶部筛选包含 `run_id`、`decision_trace_id`、`symbol`、时间范围、状态、模型版本。
   - 中部摘要卡展示 EV、VaR、ES、`P(loss)`、告警信息。
   - 下半区拆为两块：左侧是分布图（曲线/箱线图/分位数），右侧是输入快照与模型版本明细。
   - 点击单次 run 可联动打开对应的 `Execution Plan Preview`。

5. **Counterfactual**
   - 左侧选择同一批 intents 或 orders，并设定对照版本。
   - 中间显示反事实结果：PnL 分布变化、成交概率变化、滑点变化。
   - 右侧显示导致差异的关键节点：是 Risk Gate、Sim Estimate 还是 Plan Builder 发生了分支变化。
   - 底部保留关联链接，可直接跳转到对应 `decision_trace` 或 `sim_run_id`。

6. **Feature Flags**
   - 以表格方式管理 `SIM_SERVICE_ENABLED`、`SIM_SERVICE_DRY_RUN`、模型版本、预算上限、降级策略、灰度范围。
   - 每项开关显示当前值、生效范围、发布者、发布时间。
   - 变更必须带审计备注，并支持按账户/策略维度灰度发布。

7. **Dry-Run Performance**
   - 专门用于评估 dry-run 模式下仿真建议的绩效，不影响真实订单流。
   - 左侧筛选真实订单、对应 `decision_trace`、时间区间、策略、标的。
   - 中部展示“真实执行 vs 仿真建议”的对照：
     - 真实订单路径：实际提交的 Orders payload、真实成交、真实滑点、真实耗时。
     - 仿真建议路径：建议 Execution Plan、预期成交概率、预期滑点、预期风险敞口。
   - 右侧展示绩效指标：
     - `delta_expected_pnl`
     - `delta_expected_slippage`
     - `fill_prob_gap`
     - `risk_reduction_score`
     - `would_block` / `would_reduce` / `would_accelerate_exit`
   - 底部展示按策略、标的、模板聚合的 dry-run 成效统计，用于决定是否关闭 dry-run、进入真实生效阶段。


**热切换语义（hot-switch）**  
- 对交易路径生效但需“配置快照化”：每次命中订单流时，都要在 `decision_trace` 中记录本次使用的配置快照摘要（配置组、模型版本、dry-run 状态、enabled 状态），避免“同一笔交易链路中途变动导致不可复现”。
- `SIM_SERVICE_DRY_RUN` 与 `SIM_SERVICE_ENABLED` 必须可独立切换：
  - `DRY_RUN=true, ENABLED=false/true`：允许生成建议并写审计，但不影响真实下单。
  - `DRY_RUN=false, ENABLED=true`：仿真建议可真正参与执行计划生成并影响订单流。
  - `DRY_RUN=false, ENABLED=false`：视为仿真关闭，不调用或只保留最小探活。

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
    alt dry-run enabled
      R->>A: ingest sim_dry_run event + suggested plan
      R->>R: keep current order flow
    else sim enabled for execution
      R->>R: build ExecutionPlan(exec_plan_id)
      R->>O: POST /orders (exec_plan_id, sim_run_id, decision_trace_id)
    end
  else sim timeout/degraded
    M-->>R: status=timeout/degraded + warnings
    R->>R: fallback plan (guardrail default)
    R->>O: POST /orders (fallback path)
  end
  O-->>A: ingest order/status/fill events
  R-->>A: ingest decision_trace
  M-->>A: ingest sim_runs/sim_results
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

    if config.SIM_SERVICE_DRY_RUN:
        record_trace(
            dt_id,
            stage="sim_dry_run",
            sim_run_id=sim_resp.sim_run_id,
            suggested_plan=sim_resp.recommendations["suggested_exec_plan"],
            dry_run=True,
        )
        emit_audit_dry_run_event(
            dt_id,
            intent=intent,
            sim_summary=sim_resp.summary,
            suggested_plan=sim_resp.recommendations["suggested_exec_plan"],
        )
        return fallback_plan(intent, dt_id, reason="sim_dry_run")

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

（以上伪代码对应的真实落点：Risk 侧新增 `SimulationClient` 与 `exec_plans` 持久化；Orders 侧 payload 透传字段可直接放入 extra/raw_payload，再逐步升格为列。）

## 订单流性能与审计分析增强（含反事实与 AI 集成）

本节在“上一版报告的审计/归因框架”上扩展：给出 DB、API、指标、可视化与 AI 模型/启发式的具体落地设计。Audit 服务现有能力包括：事件 ingest、funnel、事件检索、AI analyze、以及 toolbox 诊断任务（服务健康检查、订单一致性检查、同步回填等）。

### 需要新增/强化的审计数据对象

建议把“因果归因”标准化为 **Decision Trace**（链式事件）：

- `strategy_stage`: signal → order_request → (blocked/delegated/submitted)  
- `risk_stage`: guardrail checks、exit_intent_recorded、plan_generated  
- `sim_stage`: sim_run_started/finished、warnings、summary  
- `orders_stage`: accepted/rejected、latency、fills  
- `outcome_stage`: realized_pnl、slippage_actual、vs sim_pred  

这要求新增表（或在 audit_events.params 中结构化存储）：

- `decision_traces`：主对象（强推荐表化，便于查询、索引、画图）
- `sim_runs/sim_results`：由 Audit 冗余写入保存，作为审计查询事实源
- `exec_plans`：由 Audit 冗余写入保存，支持真实执行与 dry-run 对照
- `counterfactual_jobs/results`：反事实批处理产物

### 指标体系（metrics）与采集方法

| 指标组 | 指标 | 计算方式 | 用途 |
|---|---|---|---|
| 延迟 | `latency_p50/p95/p99`（按 stage） | decision_trace 时间戳差 | 识别瓶颈（sim 是否影响交易路径） |
| 仿真校准 | **Brier score**（二分类事件，如“30s 内是否成交”）、coverage（VaR/ES） | 预测概率 vs 实际事件 | 检测模型漂移/失配；触发重新校准 |
| 执行质量 | fill ratio、fill time、slippage 分布（p50/p95） | Orders + fills | 判断 ExecutionPlan 优劣 |
| 风控影响 | blocked/delegated/forced_exit 比例 | Strategy/Risk 事件计数 | 风控对收益/交易频率影响 |
| 反事实收益 | ΔPnL 分布（开关切换） | replay + Sim counterfactual | 评估 risk switch 的收益/风险权衡 |

### 可视化 mock（示例：决策链时间线）

```mermaid
flowchart TB
  T1["2026-03-02 23:15:01<br/>strategy.signal_generated"]
  T2["2026-03-02 23:15:01<br/>strategy.exit_intent_delegated"]
  T3["2026-03-02 23:15:01<br/>risk.intent_received<br/>decision_trace_id assigned"]
  T4["2026-03-02 23:15:01<br/>sim.estimate_started"]
  T5["2026-03-02 23:15:01<br/>sim.estimate_finished<br/>sim_run_id assigned"]
  T6["2026-03-02 23:15:01<br/>risk.exec_plan_persisted<br/>exec_plan_id assigned"]
  T7["2026-03-02 23:15:02<br/>orders.submitted<br/>order_id assigned"]
  T8["2026-03-02 23:15:05<br/>orders.filled<br/>avg_fill_price finalized"]
  T9["2026-03-02 23:15:05<br/>outcome.attributed<br/>slippage_actual vs predicted"]

  T1 --> T2 --> T3 --> T4 --> T5 --> T6 --> T7 --> T8 --> T9
```

### 反事实分析 API 与离线 replay 作业设计

#### dry-run 绩效评估（正式要求）

首期不直接让仿真影响真实订单流，因此必须把 dry-run 绩效评估作为正式能力交付。评估逻辑如下：

- 对每一笔真实发生的 exit intent，Risk 在 dry-run 模式下额外生成一份“仿真建议执行计划”，但真实仍走现有订单流。
- Audit 同时保存两类记录：
  - `actual_execution`：真实执行路径、真实订单、真实成交与真实结果
  - `simulated_execution_candidate`：仿真建议路径、建议执行计划、预测指标
- 绩效评估按“同一 intent / 同一市场窗口”比较两者，输出：
  - `delta_expected_pnl`
  - `delta_expected_slippage`
  - `delta_fill_prob`
  - `delta_p_loss`
  - `delta_es_95`
  - `would_exit_faster` / `would_reduce_size` / `would_use_market_fallback`
- 当 dry-run 数据累计达到约定样本量后，才允许人工评估是否关闭 dry-run 并进入真实生效。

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

（Audit 服务现有 issues、events、toolbox 输出结构已具备承接这些结果的落点。）

## 分阶段实施计划、变更清单与开发者上手

本节保留“上一版报告的 phased rollout + feature flag + 校准监控”的骨架，并按你要求补充：具体文件路径（以仓库结构为准）、DB 迁移、测试类型、风险与缓解、以及把 Simulation Service 上手步骤写入 `agent.md`。

> 注：仓库当前存在 `agents.md`（复数）文件。你要求新增写入 `agent.md`，因此建议 **新增 `agent.md`（根目录）**，并在 `agents.md` 顶部追加链接/索引指向新文件，避免团队成员只读到旧入口。

### 阶段化路线图与任务拆解

阶段性交付统一要求（所有阶段都必须满足）：

- 每个阶段完成时，除了代码变更，还必须同步交付技术文档、使用说明、验证方法。
- 技术文档至少包含：架构变化、接口变化、配置变化、数据结构变化、兼容性影响。
- 使用说明至少包含：如何启动、如何配置、如何查看日志、如何关闭或降级。
- 验证方法至少包含：最小可复现实验步骤、预期结果、失败排查入口、回归检查点。
- 若阶段内涉及多个模块（前端、主程序、Risk、Orders、Simulation、Audit）的联动，必须在同阶段提交时给出联调说明。

| 阶段 | 里程碑 | 代码/文件变更（路径） | 测试 | 估计工作量 | 主要风险与缓解 |
|---|---|---|---|---|---|
| Phase 0 | 契约与脚手架 | 新增 `src/sim_service/`（application/api/schemas/config/engine）；新增 `docker/Dockerfile.sim`；更新 `public/docker-compose.yml` 增加 sim；新增 `config/sim_service.env.example`、`scripts/env/generate_sim_env.py`；新增 `agent.md` | 单元测试（schemas/config）；compose 健康检查 e2e | 中 | 服务发现/依赖不一致 → 复用 `RedisServiceDiscovery` 与统一 `/healthz` |
| Phase 1 | “只读接入” + dry-run 评估 | Risk 新增 `SimulationClient`（`src/risk_service/`）；Risk 生成 `decision_trace_id` 并调用 `/sim/estimate`，但仅写入 Audit dry-run 事件，不改变真实执行；Orders 透传 extra→`raw_payload`（无需 DB） | 集成测试（Risk↔Sim mock）；回归（Orders API）；dry-run 审计对账 | 中 | 影响延迟 → dry-run + 超时严格（80ms）+ 降级 |
| Phase 2 | 执行计划生效（有限范围灰度） | 在 dry-run 评估达标后，Risk 引入真实 ExecutionPlan 生效，并对少量 symbol/策略启用；Orders 增列 `exec_plan_id/sim_run_id/decision_trace_id`（DB migration + `OrderRecord`） | e2e（从 intent 到 fills）；灰度回退测试 | 高 | 执行策略错误导致滑点变差 → 先 dry-run 验证 + feature flag + per-template 灰度 |
| Phase 3 | Audit 增强 + 反事实闭环 | Audit 新增 decision_traces/sim_runs/exec_plans 查询与 dashboard；新增 counterfactual jobs；Audit AI 增加漂移/异常/归因 | 端到端报表一致性；离线 replay 校验 | 高 | 归因不可信 → 明确不确定性区间 + 与实际对账（Brier/coverage） |

首期 MVP 定义：

- 以 Phase 1 为交付边界。
- 必须包含 `SIM_SERVICE_DRY_RUN=true` 的完整链路。
- 仿真结果必须进入 Audit，并能在前端查看 dry-run 绩效对比。
- 首期不要求仿真结果真正影响真实订单流。

文档同步要求（正式要求）：

- 所有涉及多个模块的前后端联动改动，必须同步更新 `docs/specification.md`，作为跨模块规格的统一落点。
- 所有涉及运行环境、脚本、容器启动、env 生成、服务发现、日志路径等公共约定，必须同步更新 `agent.md`。
- 若某阶段只改了单一服务内部实现，且不改变跨模块契约，可以只更新服务内文档；但一旦影响跨模块接口或运行约定，`docs/specification.md` 与 `agent.md` 的同步更新就是必选项。

### 需要新增/修改的关键文件清单（以仓库路径为准）

**后端新增（Simulation Service）**  
- `src/sim_service/application.py`：FastAPI app、依赖注入、注册/健康检查（参照其他 service application）  
- `src/sim_service/api.py`：`/sim/estimate`、`/sim/runs`、`/sim/templates` 等  
- `src/sim_service/schemas.py`：TradeCandidate/PayoffSpec/SimResult/ExecutionPlan（你要求的接口契约）  
- `src/sim_service/engine/`：mc.py、importance_sampling.py、smc.py、tcopula.py、abm.py、almgren_chriss.py  
- `src/sim_service/repository.py` + migration：sim_runs/sim_results/exec_plans/decision_traces  
- `docker/Dockerfile.sim`（仿照 `docker/Dockerfile.orders` / `docker/Dockerfile.risk`）  
- `config/sim_service.env.example`（仿照 `config/orders_service.env.example`）  
- `scripts/env/generate_sim_env.py`（仿照 `scripts/env/generate_orders_env.py`）  
- `public/docker-compose.yml` 增加 sim service（现有 compose 文件存在）  

**Risk Service 修改**  
- 新增 `src/risk_service/sim_client.py`（类 AsyncOrdersClient 的结构）  
- 修改 `src/risk_service/service.py`：Exit Intent → Plan → Orders；写 decision_trace；保存 exec_plan  
- 修改/新增 `src/risk_service/routes/exit_*.py`（或在现有 routes 中加端点）  

**Strategy 修改**  
- 修改 `src/strategy/orders_client.py`：`OrderSubmissionRequest` 增加可选字段并在 `as_payload()` 输出；delegate exit intent 时携带 `decision_trace_id`（若已生成）  
- `src/strategy/resources.py`：注入/装配新增 client（若策略侧也需要调用 sim viewer 可选）  

**主程序（配置中心）修改**  
- 新增/修改 `src/server` 下的配置中心路由：提供 `GET/PUT /config/order-flow`、`POST /config/order-flow/validate`、`POST /config/order-flow/dry-run`  
- 新增主程序配置模型：承载跨服务 Order Flow Studio 配置、配置组启停、`SIM_SERVICE_DRY_RUN` 与 `SIM_SERVICE_ENABLED` 统一管理  
- 增加配置分发/快照逻辑：为 Risk、Simulation、Orders 提供可追踪的配置快照摘要  

**Orders 修改（Phase 2）**  
- `src/orders/models.py`：`OrderRecord` 增列映射与序列化（DB migration 同步）  
- `src/orders/routes/orders.py`：payload 显式字段（可先不做，依赖 extra→raw_payload 过渡）  
- `src/orders/repository.py`、`src/orders/service.py`：查询过滤支持新字段（可选）  

**Audit 修改**  
- `src/audit_service/api.py`：新增 sim_runs/exec_plans/decision_traces/counterfactual API；AI analyze 接入新特征  
- `src/audit_service/repository.py`：新增查询与写入逻辑  
- `src/audit_service/ai.py`：新增异常/漂移/归因模块（若存在对应文件）

**前端修改（frontend）**  
- 新增页面与组件：DecisionFlowEditor、SimRunViewer、CounterfactualPanel、FeatureFlagAdmin  
- 对接后端：Risk/Audit/Sim API  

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
  - Brier score（如 `fill_prob_30s`）与可靠性曲线（每周/每月）  
  - VaR/ES coverage（预测 95% 置信下实际落在尾部的比例）  
- 报警：  
  - Brier/coverage 漂移超过阈值 → 自动降级到 `SIM_SERVICE_ENABLED=false` 或回滚模型版本

### developer onboarding：写入 `agent.md`（新文件，根目录）

建议在 `agent.md` 中加入以下内容（要点清单）：

1) **构建与运行**  
   - `docker build -f docker/Dockerfile.sim ...`  
   - `scripts/env/generate_sim_env.py` 生成 `.env.sim`（对齐 orders env 生成方式）  
   - `docker compose -f public/docker-compose.yml up algo-trader-sim`  

2) **服务注册与发现**  
   - 说明如何通过 `RedisServiceDiscovery` 注册服务名、health_url、ttl  
   - 如何在 Risk 中配置 resolver（Sim base_url 自动解析）  

3) **健康检查**  
   - `/healthz`、`/readyz` 的依赖判定  
   - 本地排障：Redis/DB 不通时的日志关键字

4) **日志格式**  
   - 强制字段：`correlation_id/decision_trace_id/sim_run_id/exec_plan_id`  
   - 采样率与敏感信息脱敏规则（如 account）

5) **CI/CD 注意事项**  
   - 单元测试命令、lint、镜像发布（仿照现有 services）  
   - feature flags 默认关闭，避免未配置就上交易路径

6) **文档同步职责**  
   - 涉及跨模块前后端规格的变更，必须同步更新 `docs/specification.md`
   - 涉及运行环境、脚本、容器、日志、服务发现的公共约定，必须同步更新 `agent.md`

7) **容器本地运行约定**  
   - 说明本地环境采用 Docker 容器挂载项目目录的方式运行
   - 说明启动阶段如何自动生成 env，并自动替换容器名/容器内访问地址
   - 说明新服务如何接入主程序转发、服务发现、日志目录与统一启动脚本

（同时在现有 `agents.md` 顶部加一句“Simulation Service onboarding 见 agent.md”。）

## 附录

### 本次检视的仓库文件与入口（按路径）

- `src/strategy/orders_client.py`：`StrategyOrderExecutor`/`AsyncOrdersClient`/`OrderSubmissionRequest`/`OrdersEventBridge`（策略下单、退出委派、事件订阅）  
- `src/strategy/resources.py`：装配与注入（含 `create_exit_intent` 相关注入点）  
- `src/risk_service/routes/evaluation.py`：`/risk/evaluate/order`、`/risk/evaluate/position`  
- `src/risk_service/service.py`：`RiskService`（含退出相关运行态、动作→订单的派发逻辑）  
- `src/orders/routes/orders.py`：`GET/POST /orders`、取消/同步等 APIs  
- `src/orders/models.py`：`OrderRecord`/`OrderFillRecord`/`OrderQuery`（订单持久化模型）  
- `src/audit_service/api.py`：审计 ingest、funnel、events、AI analyze、toolbox 等  
- `src/common/discovery.py`、`src/server/discovery.py`：服务发现/注册  
- `public/docker-compose.yml`：本地 compose 入口  
- `config/orders_service.env.example`、`scripts/env/generate_orders_env.py`：env 例子与生成脚本参考  
- `frontend/package.json`、`scripts/run/frontend.sh`：前端工程与运行脚本  
- `agents.md`：现有 agent 指南入口（建议新增 `agent.md`）  
- `docs/modules/order_flow_and_responsibility.md`、`docs/exit_engine_design.md`：架构/职责/退出引擎设计文档  

### 外部关键参考来源（论文/官方站点优先）

- Paul Glasserman，《Monte Carlo Methods in Financial Engineering》（Springer）  
- P. W. Glynn 与 D. L. Iglehart，“Importance Sampling for Stochastic Simulation”（Stanford 页面含 PDF）  
- N. J. Gordon、D. J. Salmond、A. F. M. Smith，1993 bootstrap/particle filter 原始论文 PDF  
- Stefano Demarta 与 Alexander J. McNeil，“The t Copula and Related Copulas”（ETH 研究收藏条目）  
- Robert Almgren 与 Neil Chriss，“Optimal execution of portfolio transactions”（Journal of Risk 页面）  
- Santa Fe Institute，零智能订单簿/连续双拍模型 working paper（含 PDF）  

（如你希望补充中文资源：可在下一轮把你常用的中文教材/讲义、或 CNKI/高校课件链接给我，我可以按同样“契约—实现—校准”的框架把术语、公式与工程参数默认值进一步本地化。）
