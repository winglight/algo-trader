# algo-trader 节点化与 DAG 工作流引擎可行性验证设计包

## 执行摘要

本报告以 winglight/algo-trader 代码仓库为“主事实来源”，在其已具备的微服务与 Strategy Studio（含 LLM、审计、Redis 发布/订阅、数据库可选持久化）基础上，给出一套**“单输出、多输入”的通用 Node 定义 + DAG 工作流编排**方案，目标是把当前系统功能（市场数据、筛选、爬取、AI 分析、信号、风控、下单、监控）统一抽象为可扩展、可组合的节点，并能方便集成到现有 Strategy Studio。核心约束为：**节点仅允许一个输出（但输出可为结构化对象），允许多个输入**；节点默认具备 log/audit/parquet/redis/mariadb/llm 等垂直能力调用入口。

该仓库已经实现/规划了与 entity["company","Interactive Brokers","brokerage"] 网关集成、基于 FastAPI 的主程序网关与多微服务拆分、以 Redis 为消息总线与服务发现（registry）、以 MariaDB（可选）为结构化持久化、以 Parquet 为历史与批量行情落盘的架构；Strategy Studio 服务已具备 workflow context/workflowNodes、分阶段 dataContext→LLM→审计与日志落地、Redis 推送作业状态等能力，适合作为 DAG 引擎的**首个承载点**并逐步泛化为统一 “Strategy Studio / Strategy Graph Runtime”。fileciteturn29file0L1-L1 fileciteturn33file0L1-L1

对外参考方面，本报告仅采纳近 3 个月仍持续更新的开源可视化/编排项目的官方来源，重点借鉴：entity["organization","Langflow","low-code ai builder"]（支持 flow 导出 JSON、逐步调试、部署为 API/MCP server）、entity["organization","n8n","workflow automation platform"]（可视化+代码节点、权限与隔离的重要性）、entity["company","Elementl","dagster vendor"] 的 Dagster（可观测性与资产图理念）、entity["company","Prefect","workflow orchestration"]（Python 编排与执行/重试/可观测模式）。citeturn0search0turn0search3turn2search1turn2search2turn2search6

---

## algo-trader 代码库与系统现状分析

### 架构概览与服务边界

仓库规范文档明确：系统以 FastAPI 为主，采取微服务拆分（主程序网关、Account、Orders、Market Data、Strategy、Risk 等），服务间通过 REST + Redis 消息总线协作；Redis 同时承担实时发布/订阅；MariaDB 用于结构化持久化；Parquet/本地缓存用于历史或批量行情数据。fileciteturn29file0L1-L1

**核心微服务/模块（以目录指针为准）**
- 主程序网关：`src/server/`（FastAPI 应用工厂、服务聚合、WebSocket 网关、配置中心等）。fileciteturn17file0L1-L1
- 市场数据服务：`src/market_data/`（IB 行情订阅、历史查询、Redis 发布、Parquet 落盘、订阅幂等/复用、服务注册）。fileciteturn35file0L1-L1 fileciteturn36file0L1-L1
- Strategy Studio：`cloud/backend/src/strategy_studio_service/`（workflow context、workflowNodes、阶段执行、LLM、审计、Redis Job 推送）。fileciteturn33file0L1-L1 fileciteturn31file0L1-L1
- Orders / Risk / Strategy / Audit 等服务：规范文档列为既定边界（目录位置也在文档中约定），其中 Orders/Risk/Strategy 的 `.env` 生成脚本与 Dockerfile/docker-compose 已存在，说明部署路径已走向容器化与多服务编排。fileciteturn29file0L1-L1

**前端现状**
- `frontend/` 被定义为 git submodule，指向 `winglight/ati-frontend.git`（SSH URL），意味着本仓库内无法直接静态分析其源码，但可通过接口与 workflow context schema 驱动 UI。fileciteturn25file0L1-L1
- `frontend-model-ops/` 在仓库内可见，使用 React + Vite + TypeScript（脚本内含 `vite build`/`vitest`），说明前端工程化与测试工具链已引入。fileciteturn24file0L1-L1

### 数据面：历史/实时/缓存的既有实现

Market Data 服务文档与实现代码表明：
- 提供历史查询与聚合接口：`GET /market/historical`、`GET /market/kline`、`GET /market/availability`，并对 timeframe 合法性做标准化校验与错误返回。fileciteturn34file0L1-L1
- 服务实现中已具备：
  - IB 订阅流（bars/dom/ticker）、订阅 owner 复用与元数据聚合、watchdog 监控与 stream 重启、degraded mode 降级等。fileciteturn36file0L1-L1
  - Redis 缓存（bars list、dom snapshots/metrics window）与 TTL/裁剪策略，并对 key 命名做了统一前缀拼装。fileciteturn36file0L1-L1
  - ParquetPersistenceWorker：bars/dom/metrics 的落盘队列化写入（异步 worker），并处理 persistence degraded/recovered 状态。fileciteturn35file0L1-L1 fileciteturn36file0L1-L1

这些能力决定了：**工作流“历史数据下载/实时订阅/特征计算缓存”的底座不需要从 0 开始**，而是应以“Node 包装器（adapter node）”方式复用 market_data_service，统一到 DAG 引擎。

### 认证、安全与审计基础

- 后端已实现 JWT（HS256）签发与校验，且完全基于标准库实现，附带 `roles`、`iat`、`exp` 等字段；并封装了 `get_current_user` 依赖，用于 FastAPI 路由层鉴权。fileciteturn28file0L1-L1
- 统一中间件包含 Request ID 绑定（便于链路追踪）与 AuthMiddleware（从 Authorization header/cookie 解析 Bearer token，失败时返回额外诊断 header）。fileciteturn27file0L1-L1
- Strategy Studio 服务启动时会装配审计 reporter、HTTP 审计中间件、审计日志 handler，并在执行阶段把 logId/auditEventId 写入节点运行状态；同时可选启用 Redis publisher 与 DB repository。fileciteturn33file0L1-L1 fileciteturn31file0L1-L1

结论：**“节点默认支持 audit/log”不是额外负担，而是与现有通用模块一致的工程化延伸**，应当抽象进 NodeContext 并强制所有节点走同一种审计事件结构。

### Strategy Studio 的现状与可泛化点

现有 Strategy Studio 的 workflow context schema 体现了“节点化”的雏形：
- `workflowNodes[]`：目前是按 `stageId`（screener/technical/options/signal）组织的节点数组，节点含 `nodeId/title/enabled/promptTemplateId/config`。fileciteturn31file0L1-L1 fileciteturn32file0L1-L1
- `stageRuns`：每个 nodeId 对应最近一次执行结果，含 `dataContext/jsonPayload/text/error/durationMs/model/logId/auditEventId/logs[]`。fileciteturn31file0L1-L1 fileciteturn32file0L1-L1
- 服务应用工厂已将 LLM、workflow context store（文件 + DB 可选）、Redis publisher、market_data client、审计 reporter 等依赖注入到 `app.state`。fileciteturn33file0L1-L1

**最关键差距**：当前 workflowNodes 更像“线性阶段列表”，还不是任意 DAG；node 的输入/输出关系“隐式”存在于 stage 逻辑中。要满足你提出的“模块化、节点化 + DAG 编排”，需要把 **输入绑定（bindings）与边（edges）显式化**，并把执行机制从“按 stage 写死”升级为“按 DAG 拓扑执行 + 事件触发”。

### 体系结构示意图（现状 → DAG 引擎落点）

```mermaid
flowchart TB
  UI[Frontend / Strategy Studio UI] -->|REST/WS| GW[Main Gateway: src/server]
  GW -->|REST| MD[Market Data Service: src/market_data]
  GW -->|REST| STS[Strategy Studio Service: cloud/backend/src/strategy_studio_service]
  GW -->|REST| STRAT[Strategy Service]
  GW -->|REST| RISK[Risk Service]
  GW -->|REST| ORD[Orders Service]
  GW -->|REST| AUD[Audit Service]
  MD <--> REDIS[(Redis: pubsub + registry)]
  STRAT <--> REDIS
  RISK <--> REDIS
  ORD <--> REDIS
  STS <--> REDIS
  STS --> DB[(MariaDB: optional)]
  ORD --> DB
  RISK --> DB
  MD --> PQ[(Parquet data lake)]
```

---

## 统一 Node 与 Workflow JSON Schema

### 核心设计原则清单

- 单输出：每个 node 的运行结果只有一个 `output`（JSON 对象），严禁多 output 端口；需要多种结果时用结构化字段表达，并允许下游按 JSONPath/字段引用。
- 多输入：每个 node 可声明多输入键（例如 `bars`、`position`、`news`、`config`），由边（edge）或 binding 映射到上游输出。
- 垂直能力默认可用：NodeContext 默认提供 log/audit/parquet/redis/mariadb/llm 的统一访问入口（节点可声明依赖能力）。
- side-effect 显式化：任何会产生外部影响（下单、写 DB、写 Redis、发消息）的 node 必须在定义中声明 sideEffect 类型，并在运行时强制幂等/可回放策略。
- 面向 Strategy Studio：schema 本身必须可驱动 UI（节点面板表单、输入连线、节点执行、输出预览、导入导出）。现有 `workflowNodes` 与 `stageRuns` 需要可迁移/兼容。fileciteturn31file0L1-L1

### Workflow 文档结构（草案）

```json
{
  "schemaVersion": "1.0",
  "workflow": {
    "workflowId": "wf_trendtracker_v1",
    "name": "TrendTracker Strategy",
    "description": "从 Market Data 取 bars → 计算指标与信号 → 风控 → 下单/退出 → 监控与审计",
    "tags": ["strategy", "paper", "trend"],
    "executionProfile": {
      "mode": "paper",
      "timezone": "America/New_York",
      "symbol": "NVDA",
      "timeframe": "5m",
      "maxConcurrency": 4
    },
    "nodes": [
      {
        "nodeId": "n_trigger_bar_close",
        "type": "trigger.bar_close",
        "version": "1.0.0",
        "title": "Bar Close Trigger",
        "enabled": true,
        "config": {
          "symbol": "NVDA",
          "timeframe": "5m"
        }
      }
    ],
    "edges": [
      {
        "fromNodeId": "n_trigger_bar_close",
        "toNodeId": "n_fetch_bars",
        "toInputKey": "event"
      }
    ],
    "outputs": {
      "primary": {
        "nodeId": "n_orders_execute",
        "jsonPath": "$.output"
      }
    }
  }
}
```

### NodeDefinition（注册表）与 NodeInstance（工作流实例）区分

**NodeDefinition（“类型”）**：由系统/插件提供，描述能力、输入 schema、config schema、side-effect、默认 artifact 规范等。
**NodeInstance（“节点实例”）**：工作流中的一个节点，绑定 config，连接 edges。

建议在 Strategy Studio 引入 `GET /node-registry` 返回 NodeDefinition 列表，用于 UI 自动渲染表单与连线（这与 Langflow “可视化构建 + 导出 JSON”路径一致）。citeturn0search0turn0search3

### NodeDefinition JSON Schema（单输出、多输入）

```json
{
  "nodeType": "market_data.fetch_bars",
  "version": "1.0.0",
  "title": "Fetch Historical Bars",
  "category": "market_data",
  "description": "从 market_data_service 拉取指定窗口 OHLCV bars（可回放/可缓存）",
  "runtime": {
    "kind": "python",
    "entrypoint": "src.workflow_nodes.market_data.FetchBarsNode"
  },
  "capabilitiesRequired": ["log", "audit", "redis", "parquet"],
  "sideEffects": {
    "kind": "read_only",
    "externalCalls": ["market_data_service"]
  },
  "inputs": {
    "type": "object",
    "additionalProperties": false,
    "required": ["event"],
    "properties": {
      "event": { "type": "object" },
      "overrides": { "type": "object" }
    }
  },
  "config": {
    "type": "object",
    "additionalProperties": false,
    "required": ["symbol", "timeframe", "lookbackBars"],
    "properties": {
      "symbol": { "type": "string" },
      "timeframe": { "type": "string", "description": "1m/5m/1h/1d..." },
      "lookbackBars": { "type": "integer", "minimum": 10, "maximum": 5000 },
      "preferCache": { "type": "boolean", "default": true }
    }
  },
  "output": {
    "type": "object",
    "additionalProperties": false,
    "required": ["symbol", "timeframe", "bars"],
    "properties": {
      "symbol": { "type": "string" },
      "timeframe": { "type": "string" },
      "bars": {
        "type": "array",
        "items": {
          "type": "object",
          "required": ["timestamp", "open", "high", "low", "close", "volume"],
          "properties": {
            "timestamp": { "type": "string" },
            "open": { "type": "number" },
            "high": { "type": "number" },
            "low": { "type": "number" },
            "close": { "type": "number" },
            "volume": { "type": "number" }
          }
        }
      },
      "source": { "type": "string", "enum": ["redis_cache", "market_data_api"] }
    }
  }
}
```

---

## Node 基类与运行时上下文定义

### NodeContext 与 NodeResult（通用）

**NodeContext（关键字段）**：统一承载“垂直能力”；Strategy Studio 当前已能装配审计、LLM、Redis、DB repository、market_data client 等，适合抽象为 NodeContext 并推广到 DAG 引擎。fileciteturn33file0L1-L1

```ts
// TypeScript (用于 UI 侧类型对齐 + 未来可选 TS 节点运行时)
export type ExecutionMode = "research" | "backtest" | "paper" | "live" | "replay";

export interface NodeContext {
  runId: string;
  workflowId: string;
  nodeId: string;
  mode: ExecutionMode;
  nowIso: string;

  // 垂直能力（默认可用）
  log: {
    info(msg: string, extra?: Record<string, unknown>): void;
    warn(msg: string, extra?: Record<string, unknown>): void;
    error(msg: string, extra?: Record<string, unknown>): void;
  };
  audit: {
    emit(eventType: string, payload: Record<string, unknown>): Promise<string>; // returns auditEventId
  };
  redis?: {
    get(key: string): Promise<string | null>;
    set(key: string, value: string, ttlSeconds?: number): Promise<void>;
    publish(channel: string, message: unknown): Promise<void>;
  };
  mariadb?: {
    // 这里用抽象 repository/DAO 更符合现有代码风格
    query<T = unknown>(sql: string, params?: unknown[]): Promise<T[]>;
    exec(sql: string, params?: unknown[]): Promise<void>;
  };
  parquet?: {
    write(path: string, rows: unknown[], schema?: Record<string, unknown>): Promise<void>;
    read(path: string): Promise<unknown[]>;
  };
  llm?: {
    runTemplate(templateId: string, dataContext: Record<string, unknown>): Promise<{
      text?: string;
      json?: unknown;
      model?: string;
      logId?: string;
    }>;
  };

  // 运行保障
  idempotencyKey(scope: "node" | "side_effect", extra?: string): string;
  artifactsBasePath: string;
}
```

```py
# Python (实际后端执行引擎建议以 Python 为主，因为现有服务/模块均为 Python)
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Generic, Optional, TypeVar, Dict, List, Literal

ExecutionMode = Literal["research", "backtest", "paper", "live", "replay"]
TOut = TypeVar("TOut")

@dataclass(frozen=True)
class NodeArtifacts:
    parquet_paths: List[str]
    redis_keys: List[str]
    db_rows: List[Dict[str, Any]]

@dataclass(frozen=True)
class NodeResult(Generic[TOut]):
    ok: bool
    output: Optional[TOut]
    error: Optional[str]
    duration_ms: float
    audit_event_id: Optional[str]
    log_id: Optional[str]
    artifacts: NodeArtifacts
    side_effects: List[Dict[str, Any]]  # e.g. {"kind":"order","idempotency_key":...}

class NodeContext:
    run_id: str
    workflow_id: str
    node_id: str
    mode: ExecutionMode

    # vertical capabilities (default)
    logger: Any
    audit_reporter: Any
    redis: Any | None
    db: Any | None
    parquet: Any | None
    llm: Any | None

    artifacts_base_path: str

    def idempotency_key(self, scope: str, extra: str | None = None) -> str: ...
```

### Node 基类（Python/TypeScript）与“单输出”约束落地

```py
from typing import Any, Dict, Generic, TypeVar

TIn = TypeVar("TIn")
TOut = TypeVar("TOut")

class BaseNode(Generic[TIn, TOut]):
    node_type: str
    version: str
    capabilities_required: tuple[str, ...] = ("log", "audit", "parquet", "redis", "mariadb", "llm")

    async def run(self, ctx: NodeContext, inputs: TIn, config: Dict[str, Any]) -> NodeResult[TOut]:
        """
        必须返回单一 output（结构化对象），禁止多输出端口。
        """
        raise NotImplementedError
```

```ts
export abstract class BaseNode<I, O> {
  abstract nodeType: string;
  abstract version: string;
  capabilitiesRequired: string[] = ["log", "audit", "parquet", "redis", "mariadb", "llm"];

  abstract run(ctx: NodeContext, inputs: I, config: Record<string, unknown>): Promise<{
    ok: boolean;
    output: O | null;
    error?: string;
    durationMs: number;
    auditEventId?: string;
    logId?: string;
    artifacts?: Record<string, unknown>;
  }>;
}
```

### 运行模式与可回放性（必须项）

结合 repo 已有：Market Data 具备历史查询与落盘、Redis 缓存；Strategy Studio 已有阶段运行记录与 audit/logId；因此工作流引擎应原生支持以下执行模式：

- research：单次运行/手动触发，用于交互式探索（Strategy Studio 默认形态）。fileciteturn31file0L1-L1
- backtest：对历史 bars 批处理迭代（节点需支持批量输入/或 engine 做循环驱动）。
- replay：以已落盘 Parquet/已保存 NodeRun 输入输出进行逐步重放（保证 determinism）。
- paper/live：允许 side-effect 节点（下单等），必须强制幂等键与权限控制，并将“副作用”写入审计链。

---

## algo-trader 模块映射与改造清单

### 现有模块 → 适配节点（adapter/wrapper）映射表

> 说明：表内“代码改动/新增端点/DB 变更/工期”用于可行性评估（POC 级）。未在仓库中明确的细节标记为 **unspecified**。

| 现有模块/目录指针 | 建议适配节点（nodeType） | 需要的代码改动（精确到文件/目录层级） | 新增/调整 API | 配置/DB 变更 | 估时(小时) |
|---|---|---|---|---|---:|
| `cloud/backend/src/strategy_studio_service/`（已有 workflow context + LLM + audit + Redis publisher）fileciteturn33file0L1-L1 | `workflow.engine.run`、`workflow.engine.validate`、`workflow.engine.replay` | 新增 `cloud/backend/src/strategy_studio_service/workflow_engine/`：拓扑排序、输入绑定解析、运行编排、NodeRegistry；扩展 `schemas.py` 以支持 DAG（见下文 schema）。fileciteturn31file0L1-L1 | `POST /strategy-studio/workflows/validate`、`POST /strategy-studio/workflows/run`、`GET /strategy-studio/runs/{runId}`、`POST /strategy-studio/runs/{runId}/cancel` | DB：新增 `workflow_definitions`、`workflow_runs`、`workflow_node_runs`（或复用 config 表 + 新 key）。建议存 `workflow_json` + `run_state`。 | 32 |
| `packages/ati-shared-sdk/src/ati_shared_sdk/common/audit*`（STS 已集成）fileciteturn33file0L1-L1 | `util.audit_emit`（隐式能力） | 抽象 `AuditEmitter` 到 NodeContext；统一事件结构：`workflowId/runId/nodeId/phase/status/duration/artifacts/sideEffects` | 无（内部能力） | DB：若 audit_service 有表，按现有；否则输出到现有审计通道（unspecified）。 | 8 |
| `packages/ati-shared-sdk/src/ati_shared_sdk/llm/*`（STS 已装配 LlmService、template store、log store）fileciteturn33file0L1-L1 | `ai.llm_analyze_template` | 增加 “Node 级模板执行”包装：输入 `dataContext`，输出 `{text,json,model,logId}`；强制“先数据后 LLM”的模式与现有规范一致。fileciteturn29file0L1-L1 | 可复用现有 `POST /strategy-studio/stages/run` 语义或新建 `POST /strategy-studio/nodes/run` | DB：模板与 provider config 已支持 repository 注入（见 STS application 的 repository 初始化路径）。fileciteturn33file0L1-L1 | 12 |
| Market Data API（`docs/market_data_service/market_data_service_api.md`）fileciteturn34file0L1-L1 | `market_data.fetch_bars`、`market_data.fetch_kline`、`market_data.availability` | 新增节点实现调用 `GET /market/historical` / `GET /market/kline`；并实现可选 Redis cache 优先（利用 market_data/service.py 的 Redis bars key 策略）。fileciteturn36file0L1-L1 | 无（复用现有端点） | Redis：定义 `workflow:*` 命名空间缓存键；Parquet：落 `data/workflows/...` | 16 |
| Market Data Streaming（`src/market_data/service.py` 支持订阅/缓存/watchdog）fileciteturn36file0L1-L1 | `market_data.subscribe`、`market_data.latest_snapshot` | 增加 wrapper 调用订阅 start/stop（端点在规范中要求幂等）。fileciteturn29file0L1-L1 | 若缺少统一 `POST /market/subscription/start` 等 API，则补齐（unspecified：需对照现有 routes）。 | Redis：订阅 ownerId 绑定为 `workflowId:nodeId`，便于复用/释放。 | 20 |
| `packages/ati-shared-sdk/src/ati_shared_sdk/redis_client/*`（PubSubChannel/serialize）fileciteturn33file0L1-L1 | `util.redis_publish`、`util.cache_get_set` | NodeContext 提供 Redis client；统一 publish payload（包含 requestId/runId）；缓存 TTL 策略与键规范。 | 无 | Redis key 规范见后文示例。 | 10 |
| `packages/ati-shared-sdk/src/ati_shared_sdk/database/*`（MariaDB DSN、repository、迁移工具在规范中约定）fileciteturn29file0L1-L1 | `storage.db_upsert`（隐式能力） | 在 STS 新增 repo：WorkflowDefinitionRepository/WorkflowRunRepository；迁移脚本目录按现有 MigrationManager 约定（unspecified：需落具体目录）。 | 无（内部） | MariaDB：新增 3 张表（见后文）。 | 24 |
| Orders / Risk / Strategy 服务边界（规范文档定义闭环）fileciteturn29file0L1-L1 | `trade.signal_generate`、`risk.evaluate`、`orders.place`、`orders.cancel`、`monitor.account_snapshot`、`monitor.position_snapshot` | 以“HTTP client + schema”方式先封装为 adapter nodes；逐步把现有策略模板（`strategy_studio_signal`）接到新 DAG 输出的 tradeIntent。fileciteturn29file0L1-L1 | 如现有端点未覆盖 “dry-run / idempotency / simulate”，需补：`POST /orders/place` 增加 `idempotency_key`；Risk 增加 `POST /risk/evaluate`（unspecified：需对照实现）。 | DB：orders 表增加 `workflow_id/run_id/node_id/idempotency_key`（或 metadata JSON）。 | 40 |
| `data/strategy_studio/workflow context.json`（fallback 工作区）fileciteturn32file0L1-L1 | `workflow.import_export` | 增加 workflowGraph 字段并提供迁移器：把旧 `workflowNodes[]` 转为线性 DAG（node[i] → node[i+1]），并保留 stageRuns。fileciteturn31file0L1-L1 | `POST /strategy-studio/workflows/import`、`GET /strategy-studio/workflows/export` | DB config key：`strategy_studio.workflow context` 扩展 schema（向后兼容）。fileciteturn29file0L1-L1 | 14 |

### 建议的 MariaDB 表（最小集）

> 仅用于 POC 可追溯与 UI 回放；可后续与现有 config/audit 表合并。

- `workflow_definitions(workflow_id PK, name, version, json, created_at, updated_at, owner, tags)`
- `workflow_runs(run_id PK, workflow_id FK, mode, status, started_at, finished_at, error, trigger_event_json)`
- `workflow_node_runs(run_id FK, node_id, status, started_at, finished_at, input_json, output_json, error, audit_event_id, log_id, artifacts_json, side_effects_json, PRIMARY KEY(run_id,node_id))`

---

## MVP 实施计划与测试验收场景

### 里程碑规划（建议 3 个阶段）

**阶段一：DAG 引擎最小闭环（只读 + 可回放）**
- 交付物：
  - NodeRegistry（最少 10 个节点类型）
  - WorkflowGraph validate（拓扑、缺输入、schema 校验、循环检测）
  - run/replay（research、replay 两种模式）
  - NodeRun 持久化（DB 或 workflow context.json）
- 验收场景：
  - 导入一个 workflow JSON，能 validate 并运行，产出每个节点 output、auditEventId。
  - replay 模式可用：利用已保存 input/output 逐步重放，结果一致（determinism 在无 LLM 节点时强制）。

**阶段二：接入 Market Data + 指标/特征缓存**
- 交付物：
  - `market_data.fetch_bars` / `market_data.fetch_kline` / `market_data.subscribe` 节点（复用现有 API 与 Redis cache）fileciteturn34file0L1-L1
  - `feature.compute_python` 节点（将指标计算封装为 Python 节点，输出 features 对象）
  - Parquet artifact 写入（`data/workflows/.../features.parquet`）
- 验收场景：
  - 对同一 symbol/timeframe 连续触发运行，缓存命中率可观测（Redis key/TTL 生效）。
  - `GET /market/availability` 能用于数据缺失诊断，工作流能将缺失原因写入 node error。fileciteturn34file0L1-L1

**阶段三：信号 → 风控 → 下单（paper 优先）**
- 交付物：
  - tradeIntent schema（统一信号对象）
  - `risk.evaluate` 节点（先 dry-run/纸面）
  - `orders.place` 节点（paper 模式：可写入 orders DB 但不真实发单；live 模式 gated）
  - Account/Position monitor 节点（订阅/拉取快照并推送到 UI）
- 验收场景：
  - paper 模式：信号能落地为“模拟订单/计划”，可在 UI 回放。
  - live 模式：没有授权/没有风险通过则不执行副作用。

### CI/CD 与工程化改动（最小）

- 新增测试：
  - `tests/workflow_engine/test_validate.py`：循环图/缺失输入/版本不兼容。
  - `tests/workflow_engine/test_replay_determinism.py`：replay 一致性。
- Docker：Strategy Studio service 镜像需包含新 workflow_engine 模块（当前 STS 本就按 FastAPI app factory 方式构建）。fileciteturn33file0L1-L1
- 运行脚本/环境生成：复用现有 `.env.example → service template → .env → os.environ` 合并逻辑，新增 `WORKFLOW_*` 配置项（例如 artifacts 路径、并发上限、回放保留天数）。fileciteturn29file0L1-L1

---

## Pinescript TrendTracker 策略到 Workflow JSON 的翻译示例

### Pinescript 逻辑要点（严格按文件）

该策略（Pine v6）核心要点：
- 信号引擎：HMA、RSI、ADX(DMI)、成交量 spike、ATR 归一化斜率、absSlope 的百分位阈值（autoLen/autoPct）与 cap；趋势状态机（trend ∈ {-2,-1,0,1,2}）含 hysteresis；信号过滤（barsBetween、cooldownBars、maxSignalsDay、reverseOK、armed 状态）；可选 re-entry。fileciteturn39file0L1-L1
- 交易执行：`process_orders_on_close=true`；出现反向信号时先 `strategy.close()`，并可选择“下一根 bar 再 entry”（pendingDir/pendingSetBar 实现）。fileciteturn39file0L1-L1
- 风控/退出：基于 ATR 的分批止盈止损（TP1/TP2/TP3 + SL），多次 `strategy.exit()`，满足“先平（ATR）再开（信号）”。fileciteturn39file0L1-L1

### 对应 DAG（示意）

```mermaid
flowchart LR
  T[trigger.bar_close] --> B[market_data.fetch_bars]
  B --> S[strategy.trendtracker_compute_intent]
  S --> R[risk.evaluate]
  R --> O[orders.execute_plan]
  S --> ST[storage.state_save]
  O --> ST
  S --> PUB[util.redis_publish_metrics]
```

### Workflow JSON（示例：单输出、多输入）

> 说明：为满足“单输出”，`strategy.trendtracker_compute_intent` 输出一个 `tradeIntent` 对象，包含 entry/exit 计划与下一步状态；Orders 节点的 output 也是单一对象（执行摘要）。

```json
{
  "schemaVersion": "1.0",
  "workflow": {
    "workflowId": "wf_trendtracker_nvda_5m",
    "name": "TrendTracker 2.0 Pro (NVDA 5m)",
    "executionProfile": { "mode": "paper", "timezone": "America/New_York" },
    "nodes": [
      {
        "nodeId": "n_trigger",
        "type": "trigger.bar_close",
        "version": "1.0.0",
        "title": "Bar Close",
        "enabled": true,
        "config": { "symbol": "NVDA", "timeframe": "5m" }
      },
      {
        "nodeId": "n_fetch_bars",
        "type": "market_data.fetch_bars",
        "version": "1.0.0",
        "title": "Fetch Bars Window",
        "enabled": true,
        "config": {
          "symbol": "NVDA",
          "timeframe": "5m",
          "lookbackBars": 800,
          "preferCache": true
        }
      },
      {
        "nodeId": "n_load_state",
        "type": "storage.state_load",
        "version": "1.0.0",
        "title": "Load Strategy State",
        "enabled": true,
        "config": { "stateKey": "strategy:trendtracker:nvda:5m" }
      },
      {
        "nodeId": "n_trendtracker",
        "type": "strategy.trendtracker_compute_intent",
        "version": "1.0.0",
        "title": "Compute Signals & ATR Exits",
        "enabled": true,
        "config": {
          "hmaLen": 30,
          "rsiLen": 14,
          "rsiMid": 50,
          "minBarsConfirm": 1,
          "useAdxFilter": true,
          "adxLen": 14,
          "adxSmooth": 14,
          "adxThresh": 15,
          "useBasicFilter": true,
          "minBarsBetweenSig": 8,
          "useAtrNormSlope": true,
          "slopeLookback": 4,
          "atrLenSlope": 14,
          "autoSlopeThresh": true,
          "autoLen": 600,
          "autoPct": 75,
          "capMult": 1.8,
          "capFloor": 6.0,
          "strongSlopePct": 10,
          "strongRsiThresh": 30,
          "volSpikeMult": 1.5,
          "trendHystPct": 2.0,
          "useReentry": false,
          "reSlopeMult": 1.5,
          "minBarsSinceLastSig": 1,
          "cooldownBars": 24,
          "maxSignalsDay": 3,
          "revSlopeMult": 1.2,
          "revAdxMin": 18,
          "revPct": 60,
          "atrLenTrade": 14,
          "useScaledTP": true,
          "tp1Mult": 0.8,
          "tp2Mult": 1.6,
          "tp3Mult": 2.4,
          "slMult": 0.6,
          "tp1Pct": 33,
          "tp2Pct": 33,
          "tp3Pct": 34,
          "enterNextBarAfterClose": true
        }
      },
      {
        "nodeId": "n_risk",
        "type": "risk.evaluate",
        "version": "1.0.0",
        "title": "Risk Check",
        "enabled": true,
        "config": { "profile": "default" }
      },
      {
        "nodeId": "n_orders",
        "type": "orders.execute_plan",
        "version": "1.0.0",
        "title": "Execute Orders (paper)",
        "enabled": true,
        "config": { "mode": "paper" }
      },
      {
        "nodeId": "n_save_state",
        "type": "storage.state_save",
        "version": "1.0.0",
        "title": "Save Strategy State",
        "enabled": true,
        "config": { "stateKey": "strategy:trendtracker:nvda:5m", "ttlSeconds": 86400 }
      }
    ],
    "edges": [
      { "fromNodeId": "n_trigger", "toNodeId": "n_fetch_bars", "toInputKey": "event" },
      { "fromNodeId": "n_trigger", "toNodeId": "n_load_state", "toInputKey": "event" },

      { "fromNodeId": "n_fetch_bars", "toNodeId": "n_trendtracker", "toInputKey": "barsWindow" },
      { "fromNodeId": "n_load_state", "toNodeId": "n_trendtracker", "toInputKey": "state" },

      { "fromNodeId": "n_trendtracker", "toNodeId": "n_risk", "toInputKey": "tradeIntent" },
      { "fromNodeId": "n_risk", "toNodeId": "n_orders", "toInputKey": "riskDecision" },
      { "fromNodeId": "n_trendtracker", "toNodeId": "n_orders", "toInputKey": "tradeIntent" },

      { "fromNodeId": "n_trendtracker", "toNodeId": "n_save_state", "toInputKey": "statePatch" },
      { "fromNodeId": "n_orders", "toNodeId": "n_save_state", "toInputKey": "executionResult" }
    ],
    "outputs": { "primary": { "nodeId": "n_orders", "jsonPath": "$.output" } }
  }
}
```

---

## Strategy Studio 集成规范、安全与最小节点集

### Strategy Studio 集成规范（面向工程交接）

**Node Registry**
- 后端：`GET /strategy-studio/node-registry` 返回 NodeDefinition 列表（含输入/输出/config JSON schema、capabilities、sideEffects）。
- 前端：根据 schema 自动渲染 config 表单（JSONSchema form）与输入端口；连线保存为 edges。
- 参考：Langflow 明确支持导出 JSON、逐步控制与部署为 API，适合作为“schema 驱动 UI”的对照实现。citeturn0search0turn0search3

**导入/导出**
- `POST /strategy-studio/workflows/import`：校验 schemaVersion/nodeType，执行迁移（旧 `workflowNodes[]` → DAG）。fileciteturn31file0L1-L1
- `GET /strategy-studio/workflows/export?workflowId=...`：输出完整 workflow JSON（含 nodes/edges/metadata）。

**调试/运行/回放 UI（最小必备）**
- Debug：点选 node，显示 inputs resolved（按 jsonPath 展开）、output 预览、artifacts（parquet、redis key、db rows）、logs（结构化）、auditEventId。fileciteturn31file0L1-L1
- Run：支持 run entire graph 或 run selected node（自动补齐上游依赖）。
- Replay：从已保存的 runId 逐节点重放，允许“替换某节点输入并从该节点向下游重算”。
- 实时：保持现有“通过 Redis → 主程序 WebSocket → 前端订阅”的推送要求，避免轮询。fileciteturn29file0L1-L1

### 运行时关键注意事项（state、幂等、副作用）

**Stateful vs Stateless**
- Stateless 节点：纯函数（特征计算、LLM 分析、解析/转换），可完全 replay。
- Stateful 节点：策略状态机（如 TrendTracker 的 `trend/armed/lastSigBar/sigCountToday/pendingDir` 等）必须显式读写 state（Redis/MariaDB），否则无法在实时持续运行中保持一致性。fileciteturn39file0L1-L1

**Caching**
- Market data：优先复用 market_data_service 内置 Redis bars cache 与 Parquet 数据集；节点侧仅补“workflow 命名空间缓存”用于减少重复请求。fileciteturn36file0L1-L1
- Feature cache：以 Parquet 为主（可回放），Redis 为辅（低延迟）。

**Idempotency 与 side-effect handling**
- `orders.execute_plan` 必须强制 `idempotency_key = hash(workflowId, runId, nodeId, planDigest)`；若重复触发不得重复下单。
- replay 模式禁止真实副作用：若 workflow 处于 replay/backtest/research，sideEffect 节点自动降级为 dry-run（只写审计与计划）。

### Live Trading 安全与权限提示（必须）

- 鉴权：主程序已具备 JWT+roles；Strategy Studio service 当前应用工厂仅装配 RequestIdMiddleware/CORS，未显式装配 AuthMiddleware，因此建议：
  - 由主程序网关代理 STS，统一在网关层鉴权；或
  - 给 STS 自身加入 AuthMiddleware（与 server/security.py 对齐），并设置只允许内网访问。fileciteturn27file0L1-L1 fileciteturn28file0L1-L1 fileciteturn33file0L1-L1
- 代码执行风险：可视化工作流系统往往提供“代码节点/脚本节点”，历史上 n8n 这类平台曾曝出与代码节点隔离相关的高危漏洞与 RCE 风险，因此 live 环境必须：
  - 限制可编辑/可发布 workflow 的角色；
  - 将代码执行放入独立 sandbox/runner（容器/VM/受限权限），并默认关闭高危能力；
  - 强制审计与全量变更追踪。citeturn2news48turn2news49turn2news50

### 最小节点集（优先级）与示例工件规范

**P0（必须先做）**
- 触发：`trigger.schedule`、`trigger.bar_close`、`trigger.webhook`
- 数据：`market_data.fetch_bars`、`market_data.fetch_kline`、`market_data.availability`
- 计算：`feature.compute_python`（指标/特征）、`util.json_transform`
- AI：`ai.llm_analyze_template`（带 promptTemplateId）fileciteturn31file0L1-L1
- 状态：`storage.state_load`、`storage.state_save`（Redis 优先，DB 备份）
- 审计/可观测：`util.audit_emit`、`util.redis_publish`

**P1（形成交易闭环）**
- `trade.signal_normalize`（把策略输出归一为 tradeIntent）
- `risk.evaluate`（dry-run/paper/live）
- `orders.execute_plan`（带幂等）
- `monitor.account_snapshot`、`monitor.position_snapshot`

**示例 artifacts**
- Parquet：`data/workflows/wf_trendtracker_nvda_5m/runs/{runId}/node=n_fetch_bars/bars.parquet`
- Redis keys：
  - `workflow:wf_trendtracker_nvda_5m:run:{runId}:node:n_trendtracker:output`
  - `strategy:trendtracker:nvda:5m`（策略状态）
- DB 表：见前述 `workflow_*` 三表；Orders 表建议增加 `workflow_id/run_id/node_id/idempotency_key` 字段（或 JSON metadata）。

---

### 参考实现来源（近 3 个月内更新，官方/主仓库优先）

- Langflow：支持可视化构建、导出 JSON、逐步控制与部署为 API/MCP server；且 release 在 2026-01-07 左右仍活跃。citeturn0search0turn0search3turn0search1
- n8n：可视化编排 + 原生 AI 能力，release 最新可见 2026-01-09；同时其安全事件提示“代码节点隔离/权限控制”是必须项。citeturn2search1turn2news48
- Dagster（Elementl）：强调资产图与可观测性，release 最新可见 2026-02-05，可作为“运行追踪/元数据/事件流”设计参考。citeturn2search2turn2search0
- Prefect：Python 工作流编排与执行/重试/可观测模式，2025-12-24 仍有 release，处于本次窗口内。citeturn2search6