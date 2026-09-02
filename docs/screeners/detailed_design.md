# Screeners 共享架构与 V1（IB）详细设计

状态：Design Baseline
目标版本：V1 / Admin Preview；同时冻结 V2 所需扩展契约
目标模块：ATI Local Runtime
首个 preset：Small Cap - High of Day Momentum

## 1. 背景与目标

当前仓库已经存在嵌在 Strategy service 中的 Screener 实现：单个 `scan_code`、周期调度、结果写入 `screener_results`，并在 Strategy Editor/Detail 中作为一种 Strategy 展示。该模型不适合实时 HOD Momentum：

- Screener 的产物是动态 Symbol 集合，而 Strategy/Workflow 的产物是交易 Signal；
- IB scanner 既有请求/响应，也有持续订阅，不能抽象成固定时间执行一次；
- RVOL、HOD、新闻、Float 等字段来自不同数据路径，且包含状态计算；
- 用户需要逐 Stage 预览和逐 Symbol Trace，而不是只看最终列表；
- 筛选命中后还要通知，并将 Symbol 交给可部署 Workflow/Strategy SPEC，形成交易闭环。

因此新增本地独立服务 `screeners`。从 V1 开始即使用 Adapter-neutral Logical Definition 和统一 UI；V1 的唯一 Physical Provider 是 IB。V1 必须完成以下闭环：

```text
Definition Wizard
  -> compile + preflight
  -> one IB Primary Scan Code + native filter_options through Broker Runner
  -> ranked candidate snapshot
  -> enrich / calculate / filter
  -> watch set
  -> HOD event
  -> notification
  -> manual or automatic Strategy SPEC deployment
  -> observable result and 7-day trace
```

### 1.1 跨版本产品架构

- 一套 Logical Screener Definition、一套 API、一套四步 Wizard、一套 Preview/Results/Logs UI；
- Adapter 通过 Capability Profile、Catalog、parameter schema、semantic notices 和 Physical Plan compiler 插入；
- 前端只渲染 canonical step/control，不理解 `reqScannerSubscription`、REST URL、WebSocket channel 或 vendor field；
- 创建入口明确显示当前 Adapter；各字段 Hint 和真实 WARNING/BLOCKING notice 显示计划/Feed、数据覆盖、限制和语义差异，不通过重复横幅或隐藏差异制造“能力相同”的错觉；
- 单个 Screener 只绑定一个 Adapter，不能混用、切换、转换或自动映射；
- V1 只实现 IB physical executor；V2 Alpaca 设计见 [V2 Alpaca 设计](./v2_design.md)。

### 1.2 V1 实现范围

- 独立 FastAPI 服务、MariaDB 持久化、Redis Pub/Sub、服务注册发现、统一日志、env 生成、Docker/Watchdog 接入；
- 管理员预览权限与 Cloud 会员计划配置接入；
- IB Catalog 每日同步、本地索引、Searchable Combobox；
- 受约束 Pipeline、每步 Preview、运行时 Trace；
- Small Cap - High of Day Momentum preset；
- 浏览器/Telegram 通知；
- 手动/自动创建并启动 Strategy SPEC deployment；
- Desktop 首页完整面板和大弹窗；Mobile Monitor 精简摘要；
- 直接删除旧 Strategy Screener 的全部前后端代码。

### 1.3 V2 设计边界

V2 只在独立设计文档中定义 Alpaca Basic 和付费能力升级后的行为。本文件冻结 V2 所需的公共 seam，但当前不实现 Alpaca Adapter、REST Discovery executor、Alpaca quota manager 或 Alpaca Catalog。当前开发计划不得包含 V2 任务。

### 1.4 非目标

- 不把 Screener 放进 Cloud Studio；
- 不提供 Backtest、Simulation 或任意 Workflow DAG 编辑器；
- 不支持 Scan Code/Filter 的 OR 或 UNION；
- 不支持任意用户代码、Python、Pine Script 或 JavaScript；
- V1 不运行非 IB adapter；这不允许前端写成 IB 专用页面；
- V1 不承诺 Live 自动交易；自动 Deployment 首期限定 Paper；
- public 安装包不安装、不启动 `screeners`。

## 2. 核心领域边界

### 2.1 Screener 与 Workflow/Strategy

| 项目 | Screener | Workflow / Strategy SPEC |
|---|---|---|
| 核心问题 | 现在有哪些 Symbol 值得关注 | 已知 Symbol 后是否交易、如何交易 |
| 输出 | Candidate / Qualified Symbol / Event | Signal / Order Intent / Position |
| 结构 | 固定 Stage 类型的受约束 Pipeline | 可组合 Workflow DAG / Runtime Spec |
| 时间语义 | Session 内持续订阅和增量更新 | Bar/Tick 驱动的交易状态机 |
| Backtest/Simulation | V1 不支持 | 支持 |
| 连接点 | Event 携带 Symbol 创建 deployment | deployment 接收 symbol override |

筛选命中不得直接伪装为 BUY/SELL signal。Action Stage 只负责创建/启动已审核 Strategy SPEC deployment，具体入场由该策略决定。

### 2.2 不可变 Adapter Binding

创建 Screener 时先选择当前可用 Adapter。保存后以下绑定不可修改：

```json
{
  "adapterBinding": {
    "adapterId": "ibkr_paper",
    "provider": "ib",
    "environment": "PAPER",
    "connectionProfileId": "broker-profile-...",
    "createdWithCapabilityVersion": "ibkr_paper:0.2.0:scanner-v1"
  }
}
```

`PATCH /screeners/{id}` 遇到 `adapterBinding` 变更返回 `409 screener_adapter_binding_immutable`。Definition、Custom Field、Filter、Discovery、News、History 和 Event Detector 的所有数据依赖都必须由该 binding 提供；不能用 IB Discovery + Alpaca Market Data，也不能用另一个 Adapter 补 Float/News。

不提供 Change Adapter、Convert、Compatibility Analyzer、自动替换 Discovery Source、跨 Adapter copy/clone。用户要使用另一个 Adapter，只能从空 Definition 或该 Adapter 自己的 preset 新建 Screener。全局 active broker 改变不修改 binding；已绑定但当前不可用的 Screener 进入 `ADAPTER_UNAVAILABLE`，停止/阻断运行。

### 2.3 Logical Definition 与 Physical Plan

前端和持久化层只使用 Logical Definition：

```text
Basics -> Primary Scan Code + Native Filters -> Custom Fields
       -> Filters -> Event Detector -> Runtime -> Actions
```

Compiler 根据绑定 Adapter 的 capability/catalog 生成 Physical Plan：

```text
V1 IB
DISCOVERY_SUBSCRIPTION -> MARKET_STREAM -> HISTORY_QUERY
                       -> FEATURE_EVAL -> FILTER -> DETECTOR

V2 Alpaca design only
DISCOVERY_REST_REFRESH -> SNAPSHOT_BATCH -> MARKET_STREAM
                       -> HISTORY_QUERY -> FEATURE_EVAL -> FILTER -> DETECTOR
```

Physical task 统一为：

```json
{
  "taskType": "DISCOVERY_SUBSCRIPTION|DISCOVERY_REST_REFRESH|MARKET_STREAM|SNAPSHOT_BATCH|HISTORY_QUERY|NEWS_STREAM",
  "logicalStageKey": "discovery.source.1",
  "adapterBindingId": "...",
  "input": {},
  "schedule": {"mode": "SUBSCRIPTION|INTERVAL|ON_SYMBOL_ENTER|ON_FIELD_UPDATE"},
  "budget": {},
  "semanticProfile": {},
  "outputContract": "screener.symbol_snapshot.v1"
}
```

Preview、Runtime、Trace 和 UI 只消费 normalized `Task/Input/Output/Status/Error`，不能根据 Physical task 调用 vendor API 或选择另一套组件。

### 2.4 内部 Pipeline

```text
DISCOVER
  -> ENRICH
  -> CALCULATE
  -> FILTER
  -> WATCH
  -> DETECT
  -> ACT
```

用户通过 Wizard 配置，Compiler 生成 Execution Plan。Pipeline 内部允许字段依赖 DAG 和异步任务，但不向用户暴露任意节点连线。

### 2.5 Candidate 生命周期

```text
DISCOVERED
  -> ENRICHING
  -> READY
  -> QUALIFYING
  -> REJECTED | QUALIFIED
  -> WATCHING
  -> EVENT_TRIGGERED
  -> ACTION_PENDING | ACTION_COMPLETED | ACTION_FAILED
  -> EXPIRED
```

`PENDING` 与 `ERROR` 不能当作 `FAIL`：字段尚未准备好时状态保持 `ENRICHING`；只有所有必需字段 READY 后才执行最终资格判断。Symbol 从 Primary Scan snapshot 消失后进入 `MISSING_FROM_DISCOVERY`，达到 `candidateTtlSeconds` 后再退出，防止集合抖动。

## 3. 总体架构

```mermaid
flowchart LR
  UI["Local frontend\nDesktop / Mobile"]
  API["Local API Gateway\n/auth + admin gate + WS"]
  SCR["screeners service\ncompiler + runtime + trace"]
  BR["broker-runner\nonly owner of active broker adapter"]
  REDIS[(Redis)]
  DB[(MariaDB)]
  SPEC["strategy-spec service"]
  NOTIFY["existing notification dispatcher"]
  ADAPTER["V1: IB Gateway / TWS\nfuture: other provider endpoints"]

  UI -->|REST initial/detail/actions| API
  API -->|discovered REST| SCR
  SCR -->|discovery/catalog/snapshot/history queries| BR
  BR --> ADAPTER
  BR -->|broker_runner.stream.*| REDIS
  REDIS -->|discovery/price/news stream| SCR
  SCR --> DB
  SCR -->|screeners.* events| REDIS
  REDIS --> API
  API -->|existing WebSocket| UI
  SCR -->|idempotent internal action| SPEC
  SCR -->|notification request event| REDIS
  REDIS --> NOTIFY
```

### 3.1 强制依赖方向

`screeners` 可以依赖：

- `ati-shared-sdk`：日志、Redis、数据库、服务注册、共享 Feature/Formula Engine；
- `algo-trader-broker-sdk`：仅使用 vendor-neutral DTO/capability contract；
- Broker Runner 的 REST 和 Redis event contract；
- Strategy Spec 的内部 deployment contract；
- 现有 Notification request event contract。

`screeners` 禁止：

- import `src.ib`、`ib_async`、`ib_insync` 或任何 vendor adapter；
- import `src.broker_adapters.*`；
- 读取 `IB_GATEWAY_*`、`IB_CLIENT_ID`；
- 自行建立 IB/TWS socket；
- 直接调用 active adapter Python object；
- 保存 Telegram bot token/chat ID；
- 通过前端轮询维持运行状态。

增加 architecture test 扫描 import/env 引用，作为 CI 硬门禁。

### 3.2 Screener Capability Profile

Broker manifest 的原始能力由 Screeners 转换为统一的 `ScreenerCapabilityProfile`。前端只读取该 profile，不能检查 `adapterId === "ibkr_paper"`：

```json
{
  "profileId": "ibkr_paper:0.2.0:screener-v1",
  "adapter": {
    "id": "ibkr_paper",
    "provider": "ib",
    "displayName": "Interactive Brokers",
    "environment": "PAPER",
    "plan": null
  },
  "supported": true,
  "definitionSchemaVersion": "screener.definition.v1",
  "steps": {
    "basics": {"supported": true},
    "discovery": {
      "supported": true,
      "catalogKind": "discovery_source",
      "multiple": false,
      "combination": ["ALL"],
      "executionModes": ["SUBSCRIPTION"],
      "maxSources": 1
    },
    "fields": {"supported": true, "catalog": true},
    "customFields": {"supported": true, "expressionVersion": "formula_feature_expression.v1"},
    "filters": {"supported": true, "combination": ["ALL"]},
    "detector": {"supported": true, "types": ["NEW_HIGH_OF_DAY"]},
    "runtime": {"supported": true, "scheduleModes": ["SESSION", "SUBSCRIPTION"]},
    "actions": {"supported": true}
  },
  "coverage": {
    "market": "US_EQUITIES",
    "realtimeFeed": "IB_ENTITLEMENT_DEPENDENT",
    "consolidation": "ENTITLEMENT_DEPENDENT"
  },
  "limits": {
    "discoverySources": {"value": 10, "scope": "CONNECTION"},
    "rowsPerSource": {"value": 50, "scope": "REQUEST"}
  },
  "semanticNotices": [
    {
      "code": "ib.market_data_entitlement_required",
      "steps": ["basics", "fields", "detector", "review"],
      "severity": "INFO",
      "titleKey": "screeners.notices.ibEntitlement.title",
      "messageKey": "screeners.notices.ibEntitlement.message",
      "values": {}
    }
  ],
  "catalogVersions": {},
  "probedAt": "..."
}
```

Contract 规则：

- `supported`、control schema、limits 和 notices 都来自后端，前端不复制 capability 决策；
- `semanticNotices.code` 是稳定语义，文案走本地 i18n key；后端不能下发 HTML；
- notice 可绑定 step、field、Discovery Source 或 detector，支持 `INFO/WARNING/BLOCKING`；
- 所有限额带 `scope`、`source`、`verifiedAt`；未知值用 `null`，不能猜；
- `coverage` 随 Field/Source 进一步细分，运行结果必须保留 provenance；
- Profile 发生变化时 Definition 不自动重写。Compiler 用新 profile 重新验证，必要时进入 `CAPABILITY_CHANGED`，由用户确认或修正；
- V1 实现 IB profile，并用 synthetic REST adapter fixture 验证统一 UI/Compiler seam；fixture 不表示实现 Alpaca V2。

## 4. 服务约定

### 4.1 标识与端口

| 项目 | 冻结值 |
|---|---|
| Python package | `src/screeners` |
| FastAPI factory | `src.screeners.application:create_app` |
| registry name | `screeners` |
| local command key | `screeners` |
| Compose service | `screeners-service` |
| container | `algo-trader-screeners` |
| port | `8116` |
| API prefix | `/screeners` |
| Redis prefix | `screeners` |
| log module | `screeners_service` |
| log directory | `logs/screeners_service` |

本地 `8116` 与 Cloud 项目中的 `cloud-studio-market-data:8116` 属于不同 Compose/服务注册域；Cloud 宿主机使用 `8216`。若未来需要同时直接暴露两个本机端口，再通过 env 改本地 published port，不改变 registry 内部端口。

### 4.2 健康与就绪

- `GET /healthz`：仅表示进程存活，不能因 IB 断线返回非 200；
- `GET /readyz`：数据库、Redis、服务注册和 Broker Runner 可解析时返回 200；Adapter 是否可运行属于 `/capabilities` 和 Definition Preflight。V1 没有 IB Scanner capability 时服务仍可管理草稿，但 Start 返回稳定 capability error；
- `GET /capabilities`：返回 Screeners service 版本、schema、active adapter projection、Catalog 版本、可用字段/函数能力和当前限制；不返回 secret。

就绪 reason code 至少包括：

```text
screeners_database_unavailable
screeners_redis_unavailable
broker_runner_unavailable
screener_adapter_not_supported
screener_catalog_unavailable
screener_feature_registry_incompatible
```

Catalog 已有旧快照但刷新失败时服务仍可 ready，并报告 `catalog.status=stale`。Catalog 是新建/编辑时的 authoring metadata；已保存 Definition 的 Preview、Start 和 Runtime 使用其中固化的 normalized key/operator，不因 Catalog 版本变化、缺项或同步失败而编译失败。当前 Broker 是否接受这些参数，以 Adapter 的真实调用结果为准。

### 4.3 服务注册元数据

遵循 `ServiceRegistrationConfig` 和 `build_service_metadata()`：

```json
{
  "version": "0.1.0",
  "docs_url": "/docs",
  "openapi_url": "/openapi.json",
  "config": {
    "rest": {"base_url": "http://screeners-service:8116"},
    "redis": {
      "channel_prefix": "screeners",
      "channels": {
        "summary": "screeners.summary",
        "runtime": "screeners.runtime",
        "trace": "screeners.trace",
        "result": "screeners.result",
        "event": "screeners.event",
        "action": "screeners.action",
        "catalog": "screeners.catalog"
      }
    }
  },
  "restart_mode": "watchdog",
  "docker_container": "algo-trader-screeners"
}
```

服务启动时注册，按统一 heartbeat 更新，关闭时注销。主 API 通过 Redis registry 解析 `screeners`，不能硬编码 `http://screeners-service:8116` 作为运行 fallback。

### 4.4 env

新增 `config/screeners_service.env.example` 与 `scripts/env/generate_screeners_env.py`，并加入 private `generate_all_envs.sh`。建议初始配置：

```env
SCREENERS_APP_NAME="Screeners Service"
SCREENERS_APP_VERSION="0.1.0"
SCREENERS_HOST="0.0.0.0"
SCREENERS_PORT=8116

SCREENERS_SERVICE_REGISTRY_ENABLED=true
SCREENERS_SERVICE_REGISTRY_NAME="screeners"
SCREENERS_SERVICE_REGISTRY_HOST="screeners-service"
SCREENERS_SERVICE_REGISTRY_PORT=8116
SCREENERS_SERVICE_REGISTRY_KEY="services:registry"
SCREENERS_SERVICE_REGISTRY_HEARTBEAT=30
SCREENERS_SERVICE_REGISTRY_REGISTRATION_ATTEMPTS=10

SCREENERS_BROKER_RUNNER_SERVICE_NAME="broker-runner"
SCREENERS_BROKER_RUNNER_REQUEST_TIMEOUT_SECONDS=20
SCREENERS_BROKER_RUNNER_MARKET_DATA_TIMEOUT_SECONDS=330
SCREENERS_BROKER_EVENT_CHANNEL_PREFIX="broker_runner"

SCREENERS_STRATEGY_SPEC_SERVICE_NAME="strategy-spec"
SCREENERS_INTERNAL_SERVICE_TOKEN=""

SCREENERS_CATALOG_REFRESH_TIME="03:15"
SCREENERS_CATALOG_REFRESH_TIMEZONE="America/New_York"
SCREENERS_CATALOG_STALE_AFTER_HOURS=48
SCREENERS_CATALOG_REFRESH_MAX_RETRIES=3
SCREENERS_CATALOG_SYNC_LOCK_TTL_SECONDS=300
SCREENERS_CATALOG_MAX_XML_BYTES=10485760
SCREENERS_CATALOG_MAX_DROP_PERCENT=30
SCREENERS_CATALOG_SEARCH_MIN_CHARS=3
SCREENERS_CATALOG_SEARCH_LIMIT=30
SCREENERS_CANDIDATE_TTL_SECONDS=120
SCREENERS_PREVIEW_TIMEOUT_SECONDS=120
SCREENERS_MAX_ACTIVE_DEFINITIONS=10
SCREENERS_TRACE_RETENTION_DAYS=7
SCREENERS_LOG_RETENTION_DAYS=7
SCREENERS_AUTO_ACTION_PAPER_ONLY=true
SCREENERS_RUNTIME_ENABLED=true

LOG_DIR=logs
LOG_LEVEL=INFO
LOG_STREAM=true
REDIS_URL=redis://127.0.0.1:6379/0
MARIADB_URL=mariadb://...
```

Scanner subscription 数量和每次结果上限不能由 UI 固定写死。Broker Runner capability 返回 `maxConcurrentSubscriptions`、`maxRowsPerScan`；Screeners 使用较小的本地安全上限与 adapter 上限。没有 capability 值时采用 IB adapter 自身的保守默认，并在 `/capabilities` 明示来源。

### 4.5 可选操作：二次排序与 HOD

Definition 可以选择 `secondarySort`，但它不是第二个 IB Scan Code。执行顺序固定为：

```text
IB native filters + Primary Scan
  -> Primary ranked rows（由 discoverySources[0].maxRows 控制，默认/上限 50）
  -> 获取 secondarySort.fieldKey
  -> ATI 本地 ASC/DESC 稳定排序（相同值保留 Primary rank 顺序）
  -> runtime.resultLimit 控制默认展示数量
```

V1 只允许 `price/change_pct/volume/relative_volume/high_of_day` 等已知可获取或可计算的常见字段。编译器要求排序字段同时出现在 `fields` 中；字段未就绪前不生成该周期的最终排序结果，字段失败时空值排在末尾并保留具体补充数据错误。`secondarySort` 省略时完全保留 Primary Scan 的 IB rank。

`TOP_PERC_GAIN` 是某一扫描时刻的横截面排名：IB 在满足原生条件的市场范围中按相对前收盘价的涨幅排序。`NEW_HIGH_OF_DAY` detector 是候选进入后的时间序列事件：持续观察该 Symbol，只有新价格突破它此前的当日最高价（以及 `minBreakPct`）才产生事件。前者回答“现在谁涨得最多”，后者回答“这只已经入选的股票刚才是否再次创出日内新高”；两者不等价，也不互相替代。

UI 将二次排序与 HOD 合并在 Custom fields 后的“可选操作”步骤中，两项分别启用。`detector=null` 表示不启用 HOD：筛选结果和二次排序照常产生，但 Runtime 不创建 HighOfDayDetector，也不会发布 HOD 事件或执行其事件动作。新建 Definition 默认关闭 HOD；已有 Definition 保留原 detector 配置。

### 4.6 日志与保留

使用 `ati_shared_sdk.app_logging.build_logging_config/setup_logging`，`module_name=screeners_service`。文件日志和业务 Trace 都保留 7 天，但职责不同：

- 文件日志：启动、依赖、异常堆栈、性能、恢复、清理；
- 业务 Trace：某个 run/stage/symbol 的结构化输入、输出、判断、耗时和错误。

正常的周期筛选输出不是日志。Runtime 在有效 session 内按 `scanIntervalSeconds`
形成一个不可变的结果周期，保存 `cycleId/cycleAt/rank` 与 Adapter 返回的完整 ranked snapshot
（V1 默认最多 50 条）。`resultLimit` 只控制每组默认展开的前 N 条；Candidates 的 Details
可以展开该周期完整列表。Overview 展示最近周期，Candidates 默认展示最近一个有结果的交易日，
也可按 Screener 配置时区下的 `session_date` 查看某一交易日的全部周期，并按 `cycleAt`
分组。Logs 只展示异常
Trace。补充展示字段失败时结果保留为 `PARTIAL_DATA`，不得把已成功取得的筛选结果标成
`ERROR`；错误 Trace 必须包含上游资源、HTTP method/path，以及底层 client 可提供的 URL。
周期完整列表属于 `screeners_stage_symbol_results` 运行明细，和 Trace 一样严格保留 7 天，
过期由 retention job 删除。

每日 maintenance job 清理：

- `screener_stage_symbol_results`、`screener_run_stages`、preview/run details 超过 7 天；
- 已完成 action trace 超过 7 天；
- Catalog 只保留当前版本和最近一次成功版本，便于原子回滚；
- Definition、版本、当前 runtime summary、最终事件/部署引用不随 Trace 清理；最终事件按产品历史策略另行保留。

Trace 必须记录足够调试的信息，同时执行：secret redaction、单字段大小限制、payload 总大小限制、二进制/完整 XML 不落逐次 Trace。Catalog 原始 XML 可压缩存一份版本快照，不在 API/日志直接回显。

## 5. Broker Runner 扩展与数据路径

### 5.1 现有能力

Broker Runner 已提供：

- `GET /broker/scanner/parameters`；
- `POST /broker/scanner/data`；
- market snapshot / historical bars / historical ticks；
- historical bars / realtime price / tick-by-tick Redis stream；
- `DELETE /broker/streams/{stream_id}`；
- manifest/capabilities。

V1 复用这些能力，并补齐长期 scanner stream、scanner capability detail 和 Screeners 所需的新闻/元数据 vendor-neutral contract。不能让 Screeners 为补缺口直接调用 IB Python client。

### 5.2 SDK/capability 扩展

Broker SDK 使用唯一的 Adapter-neutral `supportsScreener/screener` capability；provider 原生 scanner 的能力细节由 `native.scanner` 描述。V1 IB 同时声明公共能力和 `native.scanner` 细节：

```json
{
  "supportsScreener": true,
  "screener": {
    "contractVersion": "screener-adapter.v1",
    "discoveryModes": ["SUBSCRIPTION"],
    "fieldCatalog": true,
    "semanticNotices": true
  },
  "native": {
    "scanner": {
      "provider": "ib",
      "catalog": true,
      "catalogSource": "reqScannerParameters",
      "snapshot": true,
      "stream": true,
      "emitsFullSnapshot": true,
      "nativeFilterPushdown": true,
      "maxConcurrentSubscriptions": 10,
      "maxRowsPerScan": 50,
      "supportsNews": true,
      "supportsFundamentals": true
    }
  }
}
```

数值由 adapter contract test 冻结，不由 Screeners 猜测。V1 Start gate 要求 `supportsScreener=true`、provider 为 IB，并具备 `native.scanner` streaming 声明或受支持的 interval discovery mode。尚未实现 Screener contract 的 Adapter 声明 `supportsScreener=false`；未来 Alpaca V2 可以声明 `supportsScreener=true` 并使用 REST Discovery，不需要伪装成 IB scanner。

### 5.3 IB Adapter 修改方案

IB Adapter 是 V1 唯一需要实现 Scanner 能力的 adapter。改动位于独立包：

```text
adapters/packages/ibkr-paper/src/algo_trader_broker_adapter_ibkr_paper/
  adapter.py
  client.py
  exceptions.py
  tests/
```

主应用中不得复制 IB 类型、`ib_async` 调用或 error code 解析。职责边界如下：

| 层 | 职责 |
|---|---|
| IB Adapter client | 调用 `reqScannerParameters`、创建/取消 `reqScannerSubscription`、监听更新、IB 类型转换、IB 错误归一化 |
| IB Adapter facade | 实现 Broker SDK contract、声明精确 capability、连接状态和 iterator lifecycle |
| Broker Runner | 暴露 REST、拥有 stream task、生成公共 envelope/sequence、发布 Redis、重试和 owner 回收 |
| Screeners | 定时同步 Catalog、编译一个 Primary Scan Code、区分 native filter 与本地 custom condition 并执行业务 Pipeline；不导入 adapter 包 |

Broker SDK/Adapter 增加 vendor-neutral contract：

```python
async def stream_scanner_data(
    request: ScreenerDiscoveryRequest,
) -> AsyncIterator[ScannerSnapshot]: ...
```

`ScannerSnapshot` 至少包含 `snapshot_id`、`scan_code`、`replace=True`、`items`、`received_at`；item 至少包含 `rank`、`symbol`、`local_symbol`、`con_id`、`sec_type`、`exchange`、`primary_exchange`、`currency`。DTO 不暴露 `ib_async` object 或 repr。

具体实现要求：

1. `request_scanner_parameters()` 保留为原始 Catalog source contract，由 Runner 返回 XML；Adapter 不负责每日调度或数据库版本管理。
2. `stream_scanner_data()` 使用 `reqScannerSubscription` 的更新事件。每次更新复制当前完整 Top-N 并产出 `replace=true` snapshot，不能把单条 callback 误当增量集合。
3. iterator 使用有界队列；消费者落后时只保留最新完整 snapshot，并记录 coalesced count，避免 IB callback 阻塞或无界内存增长。
4. iterator `finally` 必须解绑事件并调用 `cancelScannerSubscription`，且无论正常关闭、Runner DELETE、断线还是 task cancel 都只能取消一次。
5. 断线时 iterator 以稳定的 `BrokerConnectionError` 结束；由 Broker Runner `retry_factory` 重建 subscription。Adapter 不同时注册第二套自动重订阅，避免重复 scanner 和泄漏配额。
6. `request_scanner_data()` 改为复用同一 stream primitive：等待首个完整 snapshot 或明确 timeout，复制 items 后立即 `aclose()`；移除固定 `sleep(stream_seconds)` 后读取列表的非确定实现。
7. `_build_scanner_subscription()` 不再对任意 payload key 直接 `setattr`。只接受 Broker SDK 标准字段和当前 Catalog 标记为 `subscriptionProperty` 的字段；未知 key、错误类型和非法枚举返回稳定 validation error。
8. Tag Filter 始终转换为 IB `TagValue(string, string)`；保留原始 key/value 的脱敏结构化日志，但不记录账户、连接参数或完整 XML。
9. `_scanner_data_to_dict()` 改为构造强类型 DTO，并以 `conId` 为首选 identity；缺少 symbol 或 contract identity 的行作为 adapter normalization error 计数，不静默进入候选集合。
10. `capabilities().native.scanner` 声明 provider、catalog/snapshot/stream、full-snapshot、native filter pushdown、已验证限制、验证时间和 Catalog source。未经真实 IB Paper 验证的限制必须是 `null`，不得伪造默认值为 IB 官方上限。

建议 capability 投影补充为：

```json
{
  "provider": "ib",
  "catalog": true,
  "catalogSource": "reqScannerParameters",
  "snapshot": true,
  "stream": true,
  "emitsFullSnapshot": true,
  "nativeFilterPushdown": true,
  "maxConcurrentSubscriptions": 10,
  "maxRowsPerScan": 50,
  "limitsVerifiedAt": "2026-08-10T00:00:00Z"
}
```

上例数值只是 schema 示例；实际值由 Paper baseline fixture 冻结。Adapter 将 IB 异常映射为公共 code：`scanner_invalid_subscription`、`scanner_subscription_limit`、`scanner_permission_denied`、`scanner_pacing_violation`、`scanner_connection_lost`。具体 IB code 到公共 code 的映射通过 fixture/contract test 固定，Screeners 不读取 IB error number 或 message 文本。

V1 的非 IB adapter 不实现 `stream_scanner_data()`，声明 `supportsScreener=false`；若被调用，由 Runner 在进入 adapter 前返回 `scanner_not_supported`。这不是要求其他 adapter 增加空 Scanner 实现。

Runner 的 Catalog query 响应同时补充来源元数据，XML 内容仍只来自 active Adapter：

```json
{
  "xml": "<ScannerParameters>...</ScannerParameters>",
  "adapterId": "ibkr_paper",
  "adapterVersion": "0.2.0",
  "provider": "ib",
  "fetchedAt": "2026-08-10T19:15:00Z",
  "sourceContentType": "application/xml"
}
```

Runner 必须先校验 active capability 为 IB Scanner，并为该请求设置独立 timeout、响应大小上限和稳定错误码；它不缓存或解析 XML，Catalog 版本所有权仍在 Screeners。

### 5.4 Scanner stream

新增：

```http
POST /broker/streams/scanner
DELETE /broker/streams/{stream_id}
```

请求：

```json
{
  "subscription": {
    "instrument": "STK",
    "locationCode": "STK.US.MAJOR",
    "scanCode": "TOP_PERC_GAIN",
    "numberOfRows": 50,
    "filters": [
      {"tag": "priceAbove", "value": "2"},
      {"tag": "priceBelow", "value": "20"},
      {"tag": "floatSharesBelow", "value": "20000000"}
    ]
  },
  "owner": {
    "service": "screeners",
    "definitionId": "scr_...",
    "runId": "run_...",
    "scanId": "scan_1"
  }
}
```

响应沿用 `BrokerStreamHandle`：

```json
{
  "stream_id": "...",
  "stream_type": "scanner",
  "channel": "broker_runner.stream....",
  "req_id": 42
}
```

Redis envelope 沿用 BrokerStreamManager 的 sequence/target/adapter 信息，payload 增加 scanner snapshot 版本：

```json
{
  "streamId": "...",
  "streamType": "scanner",
  "sequence": 12,
  "adapterId": "ibkr_paper",
  "payload": {
    "snapshotId": "ib-scan-...-12",
    "scanCode": "TOP_PERC_GAIN",
    "replace": true,
    "items": [
      {"rank": 0, "symbol": "ABCD", "contract": {"conId": 123, "secType": "STK"}}
    ],
    "receivedAt": "..."
  }
}
```

`replace=true` 表示这是 Primary Scan 当前完整 Top-N 集合。`scanCode` 与全部 IB 原生 `filter_options` 必须由 Adapter 在同一次 `reqScannerSubscription` 调用中提交；不能先取 Top-N 再在 Screeners 中补做原生条件，否则会丢失本应进入排名的候选。sequence gap、active broker change、stream error 必须使 runtime 进入 `DEGRADED` 并重建该 scanner stream；active broker change 不修改 Definition binding，也不能在旧 stream 上继续运行。

### 5.5 一次性 Preview

Discovery Preview 可以调用现有 `POST /broker/scanner/data`，但 Screeners 仍负责：

- 以一个 Primary Scan Code 和全部 native filter options 创建一次请求；
- 收到第一个完整 snapshot、超时或失败后取消临时 subscription；
- snapshot 返回后立即完成 Preview；Preview 的主要结果是 Scanner 已应用
  Primary Scan Code 与 native filter options 后返回的 Symbol；
- custom/display field 不阻塞 Preview，只对 Preview 当前展示的 Symbol 按 Symbol
  进入有界后台队列；行情、合约信息、历史 K 线和新闻各自使用 60 秒上限，
  每个阶段成功后立即增量写入独立的 24 小时 Preview 缓存并推送页面；下一次
  Preview 先返回已有值，缓存缺失、部分失败或过期时自动补查；
- Preview 字段值只由 Screeners 后端通过 `screener.preview.enrichment.updated`
  推送；当当前 Preview 被替换、编辑器卸载或浏览器页面隐藏时，前端调用该
  `runId` 的 cancel endpoint，后端只取消尚未完成的 Preview enrichment task，
  已写入的阶段缓存保留且不得影响正式 Screener runtime；
- 保存 scan count、rank、样例、原生输入和错误；
- `dryRun=true`、`actionsEnabled=false`。

### 5.6 Snapshot、历史数据、新闻和基础信息

V1 数据来源矩阵：

| Field | Screeners 获取方式 | 运行方式 |
|---|---|---|
| scan membership/rank | Broker Runner scanner stream | SUBSCRIPTION |
| last/volume | Broker Runner realtime price stream | SUBSCRIPTION |
| historical 5m volume | Broker Runner historical bars REST | ON_SYMBOL_ENTER + cache |
| previous close | Broker Runner historical/snapshot REST | ON_SYMBOL_ENTER |
| HOD seed | Broker Runner historical bars REST | ON_SYMBOL_ENTER |
| HOD updates | realtime/tick stream | ON_FIELD_UPDATE |
| native float field | scanner Catalog/native result or vendor-neutral metadata REST | ON_SYMBOL_ENTER |
| news | Broker Runner vendor-neutral news query/event contract | ON_SYMBOL_ENTER / EVENT |
| RVOL/change/HOD | shared Feature Engine + Screeners state | COMPUTED / STATEFUL |

字段缓存必须按用途隔离，不能用 Preview 或 UI 展示缓存参与正式资格判定：

| 用途/字段 | 获取时机 | 缓存策略 | 可用于正式筛选 |
|---|---|---|---|
| Preview supplemental fields | Scanner snapshot 返回且 Preview 已完成后，按 Symbol 后台排队 | 本地持久缓存 24 小时 | 否 |
| realtime price/volume/change | 正式运行中订阅或 snapshot | 不跨运行复用；以实时流为准 | 是 |
| historical 5m bars / RVOL / HOD seed | 正式运行中仅当条件、公式或 detector 需要时 | single-flight，5 分钟 TTL（一个 bar 周期） | 是 |
| news/has_news | 正式运行中仅当条件需要时 | 候选进入时查询；短生命周期运行态结果 | 是 |
| sector/industry/subIndustry | 用户打开 Candidates 页面后按 Symbol 后台排队 | 独立 UI 展示缓存 7 天 | 否 |

Preview 的终态只取决于 Primary Scan snapshot。补充字段不得延长 Preview
的 `RUNNING` 状态，也不得把多个 Symbol 合并为同步批任务；每个 Symbol 是独立的、
受全局并发上限约束的后台任务。缓存命中时先返回 last-known value，过期项再后台刷新。

若 Broker SDK 尚无 news/fundamental 方法，先扩展 vendor-neutral protocol 和 IB adapter，再接 Screeners。精确 `float_shares` 不可用时必须在 Preset Preflight 标记 launch blocker；不得静默改成 market cap、shares outstanding 或其他代理。

### 5.7 资源所有权与恢复

- Broker Runner 是 scanner、price/tick stream 的 owner；Screeners 保存 handle；
- Screeners stop/pause/session end 时逐一 DELETE stream；
- Screeners 崩溃后，Broker Runner 对 owner heartbeat 过期的 stream 自动回收；
- Screeners 恢复时不复用未知旧 handle，而是读取 Definition/current session 后重建；
- active broker change 前，现有 Broker switch gate 将 active Screener runtime 视为 blocker；受控 stop 后才能改变全局连接，但 Screener adapter binding 不变；
- adapter 断线重连由 Runner 管理，Screeners 根据 stream lifecycle event 重建状态并发布 `DEGRADED/RECOVERING/RUNNING`。

## 6. Catalog

### 6.1 Catalog item

统一结构：

```json
{
  "catalogVersion": "ib-2026-08-10-01",
  "adapterProvider": "ib",
  "kind": "discovery_source",
  "key": "TOP_PERC_GAIN",
  "name": "Top % Gainers",
  "description": "Stocks ranked by percentage gain.",
  "nativeKind": "ib_scan_code",
  "nativeKey": "TOP_PERC_GAIN",
  "keywords": ["percent", "gain", "gainers"],
  "dataType": null,
  "unit": null,
  "operators": [],
  "executionMode": "SUBSCRIPTION",
  "instrumentTypes": ["STK"],
  "locationCodes": ["STK.US.MAJOR"],
  "source": "ib_scanner_parameters",
  "descriptionSource": "ib",
  "updatedAt": "..."
}
```

共享 `kind` 至少包含：

```text
discovery_source
native_filter
instrument
location
base_field
function
event_detector
```

前端只查询共享 kind；`nativeKind/nativeKey` 只供 Compiler 生成 Physical Plan。V1 normalizer 将 IB Scan Code 映射为 `discovery_source`，未来 Alpaca REST source 也映射到同一 kind，但 parameter schema、execution mode、coverage 和 notices 不同。

Catalog Override 可以补充缺失 name/description/keywords，但不能更改 IB native key 语义；保存 `descriptionSource=ati`。

### 6.2 IB Scan Code 与 Native Field 定时同步

```text
service start
  -> no successful IB catalog: block catalog-dependent authoring and refresh immediately; saved definitions continue to run
  -> successful catalog older than 24h: serve old version and refresh in background
  -> otherwise use local active version and wait for next daily schedule
```

默认每天在 `America/New_York 03:15` 执行一次，可通过 `SCREENERS_CATALOG_REFRESH_TIME` 和 `SCREENERS_CATALOG_REFRESH_TIMEZONE` 配置。不能用前端定时器触发。多实例部署时先竞争 Redis 分布式锁 `screeners:catalog-sync:ib`，锁包含 owner token、TTL 和续租；只有持锁实例访问 Runner，其他实例等待 Catalog update event。

单次 refresh 流程：

```text
Catalog scheduler/admin mutation
  -> service discovery resolve Broker Runner
  -> GET /broker/scanner/parameters
  -> Runner calls active IB Adapter request_scanner_parameters()
  -> receive XML + adapterId + adapterVersion + fetchedAt + sourceContentType
  -> size/encoding/XML safety validation
  -> parse Scan Codes + Native Fields from the same document
  -> normalize key/name/description/type/operator/enums/compatibility
  -> apply reviewed ATI description/keyword overrides
  -> validate counts, unique keys, references and anomalous drop threshold
  -> calculate sourceSha256
  -> unchanged: update lastCheckedAt/lastSuccessAt only
  -> changed: write immutable version/items in one transaction
  -> atomically switch one active IB Catalog version
  -> publish screeners.catalog.updated
```

Scan Code 与 Native Field 必须来自同一次 XML fetch、共享 `catalogVersion/sourceSha256` 并在同一数据库事务激活，不能出现新 Scan Code 搭配旧 Field 的混合版本。解析内容至少包括：

- Scan Code：native key、display name、description、instrument/location compatibility；
- Native Field：native key、display name、description、data type、unit、允许 operator、enum/range、可用于 subscription property 或 Tag Filter；
- Instrument/Location：key、name、description 和相互兼容关系。

IB 原始描述为空时，item 仍保留 exact native key；name 先使用可读化 key，description 显示 “Description not provided by IB”。只有代码审查过的 override 才能补充说明，并标记 `descriptionSource=ati`，不能由 AI 自动编造。管理员手动添加的 Scan Code/Field 作为 `catalog_override` 保存，必须包含 key/name/description/source reason；下一次 IB 同步不会覆盖 override，但运行前仍需由 Preview 验证 IB 是否接受。

安全与可用性约束：XML 最大字节数、禁止 DTD/外部实体、解析超时；空目录、重复 key、必需关系缺失或 item 数较上一版本异常下降超过配置阈值时拒绝激活。原始 XML 压缩保存为受限版本证据，不写普通日志、不经前端返回。

自动同步失败按短退避最多重试 3 次；仍失败则保留上一成功版本、写 `catalog_sync_run` 完整错误 Trace，并发布 `screeners.catalog.refresh_failed`。自 `lastSuccessAt` 起超过 48 小时标记 `STALE`，后台继续静默刷新并在 Admin UI 告警，但不得阻断已保存 Definition 的 Preview、Start 或 Runtime。没有任何成功版本时 Catalog API 返回 `503 catalog_unavailable`，只影响依赖 Catalog 的新建/编辑，不影响已有 Definition。

同步状态字段至少包括 `lastCheckedAt`、`lastChangedAt`、`lastSuccessAt`、`nextScheduledAt`、`activeVersion`、`sourceSha256`、`itemCountsByKind`、`stale`、`lastErrorCode`。服务内部 status API 和 Admin UI 展示这些字段，但不包含原始 XML。

提供管理员 mutation：

```http
POST /screeners/catalog/refresh
Idempotency-Key: <uuid>
```

接口返回 `202 + syncRunId`；进度/完成/失败经既有 Gateway WebSocket 事件推送，完成后页面最多执行一次 status GET。相同 Idempotency-Key 返回同一任务；已有 refresh 时返回当前任务，不并发访问 IB。普通用户无 API 权限。

为满足 IB 新增或暂未下发目录项时的人工维护，提供仅平台管理员可用的 override CRUD：

```http
POST   /screeners/catalog/overrides
PATCH  /screeners/catalog/overrides/{overrideId}
DELETE /screeners/catalog/overrides/{overrideId}
```

override 必须指定 `kind/key/name/description`、适用 instrument/location、字段类型/操作符（Native Field）、`reason` 和 `enabled`；`key` 不可在创建后修改，修改 key 必须禁用旧项并新建。删除为审计可追踪的 tombstone。Override 与 IB source item 按 `(provider, kind, key)` 合并：可补充 name/description/keywords/compatibility，但不能把 IB 声明的数据类型改成不兼容类型。纯手工 native key 标记 `source=admin_override`、`unverified=true`，保存 Definition 时给出警告，Preview/Start 必须先经 IB Adapter 实际请求验证；IB 拒绝后将该项标记 `runtimeRejectedAt/lastErrorCode`，但不自动删除。

### 6.3 Combobox 契约

适用于 Scan Code、Native Field、Base Field、Location、Instrument、Custom Field Reference、Function：

- 输入少于 3 个字符：不发请求，显示 “Type at least 3 characters”；
- 3 个及以上：debounce 250ms，取消上一个 in-flight request；
- 查询 Screeners 本地 Catalog，不查询 IB；
- `key/name/keywords` 大小写不敏感 contains/prefix 综合排序；
- 默认最多 30 个，API 最大 50；
- 列表显示 name + key；Hint/FieldHelp 显示 description、source、updatedAt、兼容范围；
- 已选失效 item 仍显示，并带 `Unavailable in active catalog` 供编辑者诊断；已保存 Definition 的运行不被阻断，Broker Adapter 返回的真实 validation error 才会使本次 Preview/Start 失败。

```http
GET /screeners/catalog/items?kind=discovery_source&q=perc&instrument=STK&location=STK.US.MAJOR&limit=30
```

## 7. Definition、Wizard 与 Preview

### 7.1 Wizard 步骤

```text
1. Basics & Screening Conditions
2. Custom Fields
3. Event Detector
```

Create 模式使用底部 Previous/Next，并在最后一步保存。Edit 模式直接通过左侧步骤
导航，不显示底部 Previous/Next/Save；Configuration 标签页激活时，弹窗右上角显示
唯一 Save 按钮。

只要当前步骤已有可执行条件就显示 Preview；没有条件且没有执行过时不显示空预览区域。Preview 使用当前内存中的 draft definition，不要求先保存 Screener。它是异步 dry run：创建后立即返回 `202 + previewId`，进度和最终 Stage 结果全部经 WebSocket 推送；运行中只显示 Running，不把 Discovery/Fields 等中间 Stage 列表当成最终结果。Wizard 不调用 Preview GET、不轮询，也不执行 Actions。

四步的路由、布局、组件树和 API 对所有 Adapter 固定。Adapter/connection 在创建入口选定，Wizard 内不在每页重复显示 Adapter banner。Capability Profile 只改变选项、参数 schema、enabled 状态和必要提示，不能改变步骤或切换页面组件。INFO notice 默认不占用页面；只有真实 WARNING/BLOCKING 状态才显示，不能把 entitlement requirement 等能力说明伪装成当前错误。

前端 Dynamic Form 只支持 allowlist 控件：`combobox/text/number/boolean/enum/time/duration`。Adapter Catalog 提供 JSON parameter schema，统一 renderer 负责 label、Hint、range、unit 和 validation；禁止 Adapter 返回 JSX、HTML、组件名或可执行脚本。

### 7.2 Basics & Screening Conditions

- Name；不显示或要求用户输入 Screener Key，ID 由后端生成；
- Name 下方直接设置运行开始、运行结束和 timezone，默认 `America/New_York`；不再提供独立 Runtime 步骤；
- Create 时先展示已安装 Adapter 的 Screener Capability Profile；V1 只有 IB profile 可选择，Alpaca 等 `supported=false` 并明确 “Not available for Screeners V1”；
- Adapter binding 创建后不可变，但不在 Wizard 每页重复展示；
- Preflight：Runner connected、scanner/catalog、market data、history、news、fundamental/float；
- 只有检查实际失败时显示对应 Adapter notice；
- 非 IB adapter 的 V1 页面文案为 “Screeners V1 is available only with Interactive Brokers”，Select/Next disabled。

本页合并 Primary Scan Code、Adapter Scanner 参数、canonical Field 和普通 Filter：

- Primary Scan Code 通过 Set 按钮打开弹窗选择，不默认常驻空输入框；一个 Definition 只能有一个，但 Set 始终可用，确认新选项后直接替换当前值；
- Field 通过 Add 按钮打开弹窗添加，不默认常驻空输入框；
- 弹窗中的大型 Catalog 使用至少输入 3 个字符后搜索的 Combobox，并显示 key、name、description hint；
- Field 条目必须同时设置 operator 和 threshold/value，不能只选择字段名；
- 常见 Field 按 Descriptive/Fundamental/Technical/News/ETF/All 等 capability-driven 分类展示快捷入口，但最终仍保存统一 FieldDefinition；
- Primary Scan Code 可删除或重新设置；Condition 可增加、编辑、删除、禁用和排序；
- Combobox 查询当前 `adapterBinding.provider + kind=discovery_source`，Primary Scan Code 使用 Catalog parameter schema 渲染；
- V1 IB Catalog 中 Source 的 native kind 是 Scan Code；前端不调用或显示 `reqScannerSubscription`；
- 所有 Condition 固定 AND；UI 不出现 OR/Union 控件；
- IB native field key 与 operator 必须匹配，例如 `priceAbove` 只允许 `>=`、`priceBelow` 只允许 `<=`；
- 编译结果把 Primary Scan Code 和 native field values 放进同一个 discovery task，运行前检查 adapter subscription limit；
- 只有 custom/computed condition 在 IB snapshot 返回后由 Screeners 后端继续筛选，前端不参与筛选；其他 Adapter 将由各自 semantic notice 提供不同提示。
- Basics、Custom Fields 和最后的 Event Detector 页面均提供无保存 Preview；最后一步展示截至 Filters 的筛选结果，不伪造需要持续实时数据才能产生的 HOD event。

Preview 示例：

```text
TOP_PERC_GAIN + native filter_options       50
After custom/local conditions               11

Symbol  Primary Rank  Native Match  Custom Match  Candidate
ABCD         4             yes           yes          yes
WXYZ         9             yes           no           no
```

FieldDefinition 是 canonical field，不等于任何 Adapter 的 native filter/property。字段搜索强制限定当前不可变 Adapter Binding；不可选择的字段可以显示 disabled + reason，但不能保存。字段类型：


```text
NATIVE_FILTER
SNAPSHOT
SUBSCRIPTION
HISTORICAL
METADATA
EVENT
COMPUTED
STATEFUL
```

Compiler 必须明确区分 native scanner condition 与 local condition：

```text
IB price >= 2 and price <= 20
  -> priceAbove/priceBelow are submitted with TOP_PERC_GAIN
  -> not repeated as a Screeners local condition

relative_volume >= 5
  -> calculate relative_volume after the IB snapshot
  -> evaluate locally in the Screeners backend
```

每个 Field Hint 显示 canonical name、当前 Adapter source、execution mode、coverage、entitlement 和 staleness；同名 `volume/HOD/RVOL` 在不同 Feed 下必须显示不同 semantic profile。

### 7.3 Custom Fields

不新增独立的任意表达式语言。共享 SDK 抽出/复用 `formula_feature_expression.v1` 的 parser、type checker、dependency resolver、function registry 和 evaluator；Workflow 与 Screeners 使用同一份 registry/version。

自定义 Field 独占一步，但只能通过 Add/Edit 弹窗输入。每条记录必须同时定义名称、表达式、operator 和 threshold/value；页面主体显示已添加条件摘要，不常驻裸 textarea。已有可执行条件时允许无保存 Preview。

允许：

- 默认字段；
- 已定义的 custom field；
- 注册函数；
- 数值/布尔常量；
- 括号；
- `+ - * /`。

禁止：attribute traversal 到未注册对象、文件/网络访问、动态 import、赋值、循环、lambda、任意函数调用。

持久化规范：

```json
{
  "key": "relative_volume",
  "name": "Relative Volume",
  "resultType": "number",
  "expression": "session_cum_volume / mean_by_session_time(session_cum_volume, 20)",
  "expressionVersion": "formula_feature_expression.v1",
  "dependencies": ["session_cum_volume"],
  "requiredLookbackSessions": 20
}
```

Compiler 必须完成：未知字段/函数、类型、除零策略、缺失值、dependency order、cycle detection、lookback/cost budget。错误返回 path 和稳定 code，例如 `custom_field_cycle: A -> B -> A`。

所有 dependency 必须能由同一个 `adapterBinding` 解析。禁止 `price` 来自 IB、`news` 来自 Alpaca 或 `float_shares` 来自未绑定 provider；缺失能力返回 `field_unavailable_for_bound_adapter`，不能静默换来源。

### 7.4 RVOL V1 语义

```text
relative_volume(t) =
  current_session_cumulative_volume(start, t)
  / mean(previous N comparable sessions cumulative volume(start, t))
```

默认 `N=20`、5m 基础 bars、`America/New_York` session calendar。Extended/RTH 必须是 Definition 中显式 session；历史 session 使用相同边界和相同 time bucket。缺少足够历史时返回 PENDING 或 ERROR（由字段 missing policy 决定），不能补零。

V1 在共享 Function Registry 增加：

```text
mean_by_session_time(series, sessions)
```

该函数必须有 Workflow/Screeners parity test。它不是 Screeners runtime 中对 `relative_volume` 名称的 hard-code 分支。

普通 Filter 已合并到第一步，custom field filter 已合并到第二步，不再提供独立 Filters 页面。所有 filter 固定 AND：

```text
price BETWEEN 2, 20
change_pct >= 10
float_shares < 20_000_000
relative_volume >= 5
has_recent_news == true
```

每个 Filter 是用户可观察 Stage，即使 Compiler 为性能调整物理执行顺序，也要按 logical order 保存输入/输出和结果：

```text
PASS | FAIL | PENDING | ERROR
```

Field Combobox 仅包含当前 Adapter canonical fields + 当前 Screener custom fields。弹窗中的字段 hint 说明哪些条件可 native pushdown、哪些在 ATI 本地计算，以及数据覆盖范围。

### 7.5 Event Detector

V1 `NEW_HIGH_OF_DAY`：

```json
{
  "type": "NEW_HIGH_OF_DAY",
  "priceField": "last",
  "session": "EXTENDED_AND_RTH",
  "sessionStart": "04:00:00",
  "minimumBreak": 0.01,
  "cooldownSeconds": 2,
  "repeat": true
}
```

Symbol 进入 Watch Set 时，先用 session start 到当前时刻的历史数据初始化 HOD；不能把入池价格当作初始 HOD。事件具备 `eventId`、previous/current high、price、timestamp、source sequence 和 detector version。

页面必须用普通语言解释：HOD 是当前所选运行时段内截至此刻的最高价；最小突破比例是新价格必须高于旧 HOD 的最小百分比；事件冷却秒数是在同一 Symbol 再次通知前至少等待的时间。Detector 输入字段的 coverage/provenance 放在字段 hint 中。只有 entitlement 检查确实失败时才显示 IB blocking notice；未来 Alpaca Basic 则显示 IEX-only HOD blocking/semantic warning，不能沿用 IB 文案。

### 7.6 Runtime 语义

运行开始、运行结束、timezone 已合并在第一步 Name 下方；该设置称为 Screener 运行时间，不称为 Session 起止时间。用户不配置一串启动时刻。

Compiler 支持执行策略：

```text
SESSION_START / SESSION_END
SUBSCRIPTION
INTERVAL
ON_SYMBOL_ENTER / ON_SYMBOL_EXIT
ON_FIELD_UPDATE
ON_EVENT
```

UI 只显示 Capability Profile 允许的 schedule mode 和可配置参数；V1 IB 是长期 subscription，未来 REST Adapter 可编译为 interval，但不能因此增加另一套 Runtime 页面。

跨 session 时清空当日 HOD、session volume 和 event cooldown；Definition/config version 在 session 中冻结。编辑产生新 revision，默认下个 session 生效；管理员选择 Apply now 时执行受控 restart 并保留 audit。

### 7.7 Review、保存与详情 Actions

通知动作：

- browser 固定 true，用户不能关闭或修改；
- Telegram 默认 false，只有全局已配置时可选；
- 发送 `screeners.notification.request`，由现有 Notification Dispatcher 读取模块偏好；
- 去重 key=`screenerId:eventId:channel`。

交易动作不属于 Screener 创建向导。用户在 Screener 详情中按结果决定：

- 选中一个已知 Symbol，手动创建普通固定 Symbol Deployment；
- 增加一个 `SCREENER_ONE_SHOT` Deployment，创建时绑定 Screener 和 Strategy、不绑定 Symbol；
- one-shot 先读取当前合格候选快照的第一名，快照为空时订阅后续候选；领取并持久化一个 Symbol 后自动启动；
- Strategy 完成至少一次开仓，随后该 Deployment 净持仓归零且无 working orders 时自动停止并进入终态。

自动路径不得直接按每个事件创建普通 Deployment，不得修改运行中普通 Deployment 的 Symbol，也不得引入父级 Deployment。数据模型、状态机、幂等、恢复与安全门禁见 [SCREENER_ONE_SHOT Deployment 详细设计](./screener-one-shot-deployment-design.md)。

## 8. V1 Preset

Preset 是可编辑 Definition starter，不是 hard-coded runtime：

```yaml
name: Small Cap - High of Day Momentum
adapterBinding:
  adapterId: ibkr_paper
  provider: ib
  environment: PAPER
  connectionProfileId: broker-profile-default
universe:
  instrument: STK
  location: STK.US.MAJOR
  session: EXTENDED_AND_RTH
  timezone: America/New_York
discovery:
  primaryScanCode:
    key: TOP_PERC_GAIN
    nativeKind: ib_scan_code
    enabled: true
  nativeFilterOptions:
    priceAbove: 2
    priceBelow: 20
    floatSharesBelow: 20000000
fields:
  - last
  - previous_close
  - session_cum_volume
  - float_shares
  - has_recent_news
customFields:
  - key: change_pct
    expression: (last - previous_close) / previous_close * 100
  - key: relative_volume
    expression: session_cum_volume / mean_by_session_time(session_cum_volume, 20)
filters:
  combine: all
  items:
    - field: change_pct
      operator: gte
      value: 10
    - field: float_shares
      operator: lt
      value: 20000000
    - field: relative_volume
      operator: gte
      value: 5
    - field: has_recent_news
      operator: eq
      value: true
detector:
  type: NEW_HIGH_OF_DAY
  minimumBreak: 0.01
  cooldownSeconds: 2
runtime:
  weekdays: [MON, TUE, WED, THU, FRI]
  start: "04:00:00"
  end: "16:00:00"
  candidateTtlSeconds: 120
  scanIntervalSeconds: 300
  resultLimit: 3
actions:
  notification:
    browser: true
    telegram: false
  deployment:
    mode: manual
    paperOnly: true
```

保存 preset 时记录 `catalogVersion`、`capabilityProfileId`、`featureRegistryVersion`、`definitionSchemaVersion` 作为 authoring provenance。运行时直接提交 Definition 固化的 normalized key/operator，由 Broker Adapter 验证当前支持情况；Catalog 变化只触发后台刷新和编辑界面诊断，不作为运行门禁。该 Preset 只属于 IB，不提供 Alpaca 转换或 suggested replacement；V2 必须提供自己的 Alpaca-native preset。

## 9. 数据模型

新服务使用 `screeners_*` 前缀，避免与旧 `screener_results`/`screener_result_symbols` 冲突。

### 9.1 核心表

| 表 | 关键字段 | 说明 |
|---|---|---|
| `screeners_definitions` | id, name, adapter_binding_json, enabled, active_revision_id, status, created_by | 稳定业务身份；adapter binding 创建后不可变 |
| `screeners_definition_revisions` | definition_id, revision, schema_version, definition_json, compiled_plan_json, hashes | 不可变版本 |
| `screeners_adapter_capability_snapshots` | adapter_id, provider, profile_id, profile_json, status, probed_at | Definition compile/create 使用的安全能力证据 |
| `screeners_catalog_versions` | provider, version, status, source_hash, fetched_at, activated_at, error | Catalog 原子版本 |
| `screeners_catalog_items` | version_id, kind, key, name, description, compatibility_json, search_text | 搜索目录 |
| `screeners_catalog_sync_runs` | trigger, status, adapter_id/version, source_hash, counts_json, started/finished_at, error_code/detail | 每日/手动同步审计与排错 |
| `screeners_catalog_overrides` | provider, kind, key, name, description, compatibility_json, reason, enabled, unverified, audit fields | 管理员新增/修订目录项 |
| `screeners_runs` | run_id, definition_id, revision_id, mode, session_date, status, counts_json, timestamps | preview/manual/session run |
| `screeners_run_stages` | run_id, stage_key, logical_order, status, input_count, output_count, input_json, output_json, error_json, duration_ms | Stage trace |
| `screeners_stage_symbol_results` | stage_id, symbol_key, status, input_json, output_json, reason_code, error_json | 逐 Symbol trace |
| `screeners_candidates` | definition_id, run_id, symbol_key, lifecycle, fields_json, discovery_json, last_seen_at, expires_at | 当前候选投影 |
| `screeners_events` | event_id, definition_id, run_id, symbol_key, event_type, payload_json, occurred_at | 最终事件 |
| `screeners_actions` | action_id, event_id, type, status, idempotency_key, target_json, result_json, error_json | 通知/deployment 动作 |
| `screeners_runtime_state` | definition_id, revision_id, session_date, state, stream_handles_json, summary_json, heartbeat_at | 可恢复运行投影 |

### 9.2 Identity

不要只用 ticker 做全局 identity。`symbol_key` 至少由 adapter target + conId/instrumentId + local symbol 组成；展示 Symbol 仅是 label。IB snapshot 优先用 conId，相同 Symbol 但不同合约/交易所不能误合并。

### 9.3 Definition revision 和并发

- `POST /screeners` 必须提交可用的 `adapterBinding`；服务保存 capability evidence；
- `PATCH /screeners/{id}` 要求 `If-Match` 或 revision，并拒绝任何 adapter binding 变更；
- 成功创建新 immutable revision，并 CAS 更新 active revision；
- 运行引用固定 revision；
- 删除 Definition 使用软删除；有 active runtime/deployment 时拒绝；
- API payload 使用 camelCase，数据库 Python 内部可 snake_case，mapper 集中转换。

### 9.4 索引和分页

至少：

```text
definitions(status, updated_at)
adapter_capability_snapshots(adapter_id, probed_at desc)
runs(definition_id, started_at desc)
run_stages(run_id, logical_order)
stage_symbol_results(stage_id, status, symbol_key)
candidates(definition_id, lifecycle, last_seen_at)
events(definition_id, occurred_at desc)
actions(idempotency_key unique)
catalog_items(version_id, kind, key)
catalog_items(version_id, kind, search_text)
catalog_sync_runs(provider, started_at)
catalog_overrides(provider, kind, key, enabled)
```

所有 history、trace、result list 必须 cursor/page 分页；首页 summary 不能嵌入 logs、完整 Definition 或逐 Symbol Trace。

## 10. API 契约

浏览器只调用 Local API Gateway。Gateway 执行认证、管理员/feature/service gate，再通过服务发现代理/typed client 调用 Screeners。

### 10.1 Summary/CRUD

```http
GET    /screeners?cursor=&limit=20
POST   /screeners
GET    /screeners/{screenerId}
PATCH  /screeners/{screenerId}
DELETE /screeners/{screenerId}
POST   /screeners/{screenerId}/compile
```

`POST` 必须携带 `adapterBinding`；`PATCH` schema 不暴露该字段，绕过 schema 提交也返回 `409 screener_adapter_binding_immutable`。不提供 convert/compatibility/clone-to-adapter endpoint。

列表只返回：id/name/status/adapter/session/candidateCount/qualifiedCount/watchingCount/eventsToday/lastEvent/updatedAt/revision。详情在打开弹窗后按 ID 获取。

### 10.2 Runtime

```http
POST /screeners/{id}/start
POST /screeners/{id}/pause
POST /screeners/{id}/resume
POST /screeners/{id}/stop
GET  /screeners/{id}/runtime
GET  /screeners/{id}/runtime/candidates?session_date=2026-08-13&offset=0&limit=10
GET  /screeners/{id}/runtime/candidate-calendar?month=2026-08-01
GET  /screeners/{id}/runtime/logs?offset=0&limit=50
```

mutation 接受 `Idempotency-Key`。Start 先 compile/preflight，错误返回结构化 issues，不创建半运行 runtime。
Candidates 先由后端按 `session_date` 分组，再按 `cycle_id/cycleAt` 选择该交易日内的一次筛选；
`offset/limit` 只对所选周期内的 Candidate 记录分页。响应同时返回当日周期总数、所选周期候选总数、
相邻周期、相邻交易日和 Screener 时区。省略 `session_date` 时，交易日当天默认当天，非交易日默认
前一个交易日；省略 `cycle_id` 时默认选择该交易日最近一次筛选。
月历接口按 Screener 时区返回当月交易日以及有 Candidates 的日期；交易日判定跳过周末和美股休市日。
所有事件时间、周期时间和 deadline 持久化为 UTC；Screener 弹窗和主面板显示时统一转换为 Definition 的
`runtime.timezone`（默认 `America/New_York`），日期查询也使用同一时区下的 `session_date`。

### 10.3 Preview

```http
POST /screeners/{id}/previews
GET  /screeners/previews/{previewId}
GET  /screeners/previews/{previewId}/stages/{stageKey}/symbols?cursor=&status=
POST /screeners/previews/{previewId}/cancel
```

POST 请求包含 draft revision 或未保存 draft payload、`throughStage`；响应 202。进度、错误和最终结果全部由 WebSocket event payload 更新，Wizard 不调用上述 GET。GET 只供按需打开历史 Preview/Trace 详情，不得作为运行中 Preview 的状态同步机制。

### 10.4 Runs/Trace/Results

```http
GET /screeners/{id}/runs?cursor=&limit=
GET /screeners/runs/{runId}
GET /screeners/runs/{runId}/stages
GET /screeners/runs/{runId}/stages/{stageKey}/symbols?cursor=&status=&symbol=
GET /screeners/{id}/events?cursor=&limit=
GET /screeners/events/{eventId}
```

### 10.5 Adapter Capability

```http
GET /screeners/adapter-capabilities
GET /screeners/adapter-capabilities/{adapterId}
```

列表用于 Create Adapter cards，详情用于 Wizard/Compiler。响应只包含安全投影、Catalog version、limits、coverage、semantic notices 和 probe 状态；不返回凭证或 vendor endpoint。V1 中只有 IB profile `supported=true`，其他已安装 Adapter 可以返回 `supported=false + reasonCode=screener_not_implemented_v1`。

### 10.6 Catalog

```http
GET  /screeners/catalog/status
GET  /screeners/catalog/items?kind=&q=&instrument=&location=&limit=
POST /screeners/catalog/refresh
```

Refresh 仅管理员、幂等、异步；不能由 Combobox 触发。

### 10.7 Action

```http
POST /screeners/events/{eventId}/notifications/retry
POST /screeners/events/{eventId}/deployments
GET  /screeners/events/{eventId}/actions
```

Deployment 请求必须引用精确 package/version/template，不能只传 display name。

### 10.8 错误结构

```json
{
  "detail": {
    "code": "screener_adapter_not_supported",
    "message": "Screeners V1 requires an Interactive Brokers scanner-capable adapter.",
    "requestId": "...",
    "issues": [
      {"path": "basics.adapter", "code": "adapter_capability_missing", "message": "..."}
    ]
  }
}
```

稳定 code 至少覆盖权限、revision conflict、catalog item missing、compile invalid、subscription limit、preview timeout、stream gap、field unavailable、history unavailable、action duplicate/blocked。

## 11. Redis 和 WebSocket

### 11.1 Screeners service channels

```text
screeners.summary
screeners.runtime
screeners.capabilities
screeners.trace
screeners.result
screeners.event
screeners.action
screeners.catalog
screeners.notification.request
```

事件 envelope：

```json
{
  "schemaVersion": "screeners.event.v1",
  "eventId": "evt_...",
  "event": "screeners.summary.updated",
  "sequence": 123,
  "screenerId": "scr_...",
  "runId": "run_...",
  "occurredAt": "...",
  "payload": {}
}
```

每个 Screener sequence 单调递增。Frontend reducer 丢弃旧 sequence；sequence gap 时只执行一次 explicit snapshot refresh，不开启定时轮询。

### 11.2 Gateway bridge

复用现有 `/ws/events` 与 `websocketHub`：

- 首页挂载 ScreenersPanel 后订阅 `screeners.summary`、`screeners.event`；
- Detail Modal 打开时追加 `screeners.runtime/result/action`；
- Logs/Trace tab 可见时追加 `screeners.trace`；
- 关闭 tab/modal 立即 unsubscribe，停止关联详情请求；
- WebSocket 断线沿用 hub 重连；重连成功后一次 GET visible snapshot；
- 严禁 `setInterval/fetch` fallback。连接失败显示 stale/degraded 和手动 Refresh。

高频 field/tick 不直接广播给浏览器。Screeners 侧合并 summary，建议每个 Screener UI 更新不超过 4 次/秒；Trace 行按 Stage 聚合，避免将每个 market tick 推给前端。

## 12. 权限、会员与发布门禁

### 12.1 三重门禁

当前 Admin Preview 只有同时满足以下条件才可见/可调用：

```text
deployment feature: screeners runtime enabled
AND cloud runtime lease: is_admin == true
AND allowed_services contains "screeners"
```

前端隐藏不是安全边界。Gateway 每个 `/screeners` 路由调用统一 guard；Screeners service 的 mutation endpoint 还验证可信 service principal/forwarded actor，防止绕过 Gateway。

普通用户：

- 首页不渲染 Screeners panel；
- Mobile 不渲染 Screeners section；
- 不预加载 summary/catalog；
- 不订阅 Screeners topic；
- 不显示锁图标或升级 CTA；
- 直接调用返回 403 `screeners_admin_preview_required`。

### 12.2 Cloud 会员计划

Cloud 增加：

```text
service key: screeners
entitlement: local_trading.screeners.enabled
rollout policy: local_trading.screeners.admin_only = true
```

当前：

- Free/Research/Pro 预置计划均不包含 `screeners`，entitlement false/缺失；
- `_admin_plan()` 和 `_runtime_allowed_services_for_principal()` 为平台管理员加入 `screeners`；
- 管理员 Membership Plan Editor 的 service catalog 能显示 Screeners，但在 `admin_only` policy 下普通计划 toggle disabled 并显示 Hint；
- 后端保存计划时也验证 rollout policy，不能只靠前端 disabled；
- Marketing/会员对比页不将其宣传为普通会员能力。

未来开放时只需：关闭 admin-only policy、在目标计划添加 service + entitlement、更新产品文案；不改 API/schema。

### 12.3 本地 feature projection

主 API 在现有初始化响应（system/license projection）增加：

```json
{
  "features": {
    "screeners": {
      "enabled": true,
      "visible": true,
      "adminOnly": true,
      "serviceReady": true
    }
  }
}
```

`visible` 由服务器计算，前端不复制角色/entitlement 业务规则。public 环境 `SCREENERS_SERVICE_ENABLED` 缺省 false，projection 为 false。

## 13. Frontend

### 13.1 首页位置与布局

ScreenersPanel 放在 `DashboardPage` 右列 `StrategiesPanel` 的紧邻下方，保持现有 `PanelCard`、颜色、边框、间距、按钮和 `LazyOnVisible` 约定。只有 `features.screeners.visible=true` 时才动态 import/mount。

每个 Screener 独占一行，不使用多列卡片：

```text
Screeners                                                  + Screener
-----------------------------------------------------------------------
Small Cap - High of Day Momentum                 RUNNING       Details
IB · US Stocks · 04:00–16:00 ET
Candidates 12  Qualified 4  Watching 4  Events today 17
Last: XXII  $4.80  +84.6%  RVOL 8.08  HOD $4.80  07:58:56 ET
                                                        Pause  ...
```

第二行使用统一 `adapterDisplayName · plan/feed/coverage · session` formatter；V1 示例为 IB，V2 设计可显示 `Alpaca · Basic · IEX only`，不创建另一种 row/card。

状态：`STOPPED / PREPARING / RUNNING / PAUSED / DEGRADED / RECOVERING / ERROR`。列表响应只含摘要。多行时分页/窗口化，不能一次加载所有 Trace。

### 13.2 Detail 大弹窗

复用共享 `Modal size="xl"`、CSS variables/现有控件，不创建另一个 portal/backdrop 系统。Tabs：

```text
Overview | Results | Pipeline | Logs | Configuration | Actions
```

- Overview：运行状态、counts、last event、依赖健康；
- Results：Qualified/Watching/Events，分页；
- Pipeline：各 Stage count 和 Preview/运行结果；
- Logs：7 天 run/stage/symbol trace，按需加载；
- Configuration：3-step 配置表单；编辑保存按钮位于弹窗右上角；
- Actions：通知与 deployment 历史/重试。

关闭方式必须与系统 Modal 一致：右上角 X、顶层 backdrop、Escape 都走同一 `onRequestClose`。Wizard 有未保存修改时，这三个入口统一打开 “Discard changes?” 顶层确认；不能 backdrop 直接丢弃。关闭时取消 draft search/preview 请求并 unsubscribe detail topics，不停止正在后台运行的正式 Screener。

### 13.3 Wizard 交互

- 左侧 step navigation、中央表单、右侧/底部 Preview；
- Create 使用统一 Adapter cards；编辑时 binding 锁定，但不在每一步重复显示 Adapter banner；
- Create 保留 Previous/Next 流程；Edit 不显示向导 Next，用户可直接切换步骤并点击弹窗右上角 Save；
- 保存旧 revision 时只用其 `adapterBinding` 做不可变校验，允许一次保存把旧多 Scan 数据归一为单 Primary Scan；
- 每一步从 Capability Profile 读取 controls、limits、coverage 和真实 WARNING/BLOCKING notices；
- `DynamicParameterForm` 只渲染 allowlist schema，不接受 provider component；
- Desktop Preview 可并排，窄屏改为折叠 section；
- 每个字段使用现有 `FieldHelp` 展示 Hint；
- Combobox 至少 3 字符、250ms debounce、键盘导航、ARIA；
- Next 前运行当前 Step client validation；Review 执行 server compile；
- Preview 进度由 WS；取消按钮调用 mutation；
- Save Draft 不启动；Start 必须再次 Preflight；
- destructive Delete/Stop/Apply-now 使用现有确认模式。

源码硬门禁：`frontend/src/features/screeners/**` 不得出现 `IBScreenerForm`、`AlpacaScreenerForm`、vendor API 名称或 `adapterId/provider` 分支选择页面。允许按稳定 `semanticNotice.code` 选择 i18n 文案，但不允许该 code 改变 Wizard 结构。

### 13.4 Mobile Monitor

在 Mobile 的 Strategies module 内增加 “Screeners” section，不新增底部一级 tab。每行只显示：

```text
name + status
Candidates / Qualified / Events today
last symbol + price + HOD time
```

点击进入移动端 bottom sheet：Overview/Results 精简视图；V1 不在移动端编辑复杂 Wizard 或启用自动 Deployment。允许 Pause/Resume/Stop 和手动通知/deployment 前的确认操作，均需管理员 gate。普通用户完全不挂载。

### 13.5 前端状态与请求

新增：

```text
frontend/src/features/screeners/**
frontend/src/services/screenersApi.ts
frontend/src/services/screenersRealtime.ts
frontend/src/store/slices/screenersSlice.ts
frontend/src/store/thunks/screeners.ts
```

行为约束：

- visible panel mount：一次 list summary + WebSocket；
- modal open：一次 detail/runtime；
- tab visible：只加载当前 tab；
- logs/result 分页按 scroll/user action；
- modal close：abort pending request/unsubscribe；
- reconnect/gap：一次 snapshot；
- 手动 Refresh：用户点击才执行；
- 禁止 timer polling。

## 14. Adapter 能力文案与统一 UI 更新

V1 可用性文案统一为：

> Screeners V1 currently requires an Interactive Brokers adapter with scanner capability. Sim, Alpaca, ProjectX and CCXT adapters do not support this module yet.

架构文案统一补充：

> Screeners uses one shared editor for every adapter. Each screener is permanently bound to one adapter, and the editor shows that adapter's supported sources, fields, data coverage, semantics, and limits. Settings are never mixed or converted between adapters.

至少更新/核对：

- `frontend/src/components/modals/BrokerAdapterHelpModal.tsx`：capability/limits；
- `frontend/src/components/layout/BrokerAdapterSelector.tsx` 和帮助 Hint；
- `frontend/src/features/screeners/components/AdapterContextBanner.tsx`；
- `frontend/src/features/screeners/components/DynamicParameterForm.tsx`；
- 新 Wizard Basics/Preflight；
- `frontend/src/i18n/locales/en.json`、`zh.json`；
- `docs/broker_runner/broker_runner_service.md`；
- `docs/broker_runner/broker_adapter_development.md`；
- `docs/specification.md`；
- 旧 Strategy Screener 页面、Editor 入口和相关描述随旧代码一并删除。

页面不能按 adapter ID 自己猜 capability；显示内容来自 Screener Capability Profile。V1 provider gate 明确要求 IB scanner capability；未来 Alpaca 通过同一 contract 接入，不改变页面结构。

## 15. public/private 部署边界

### 15.1 Private/local admin environment

加入：

- `docker/Dockerfile.screeners`；
- private `docker/docker-compose.yml` 的 `screeners-service`；
- backend `APP_MANAGED_SERVICES` 和 `OPTIONAL_DISCOVERY_SERVICES`；
- service-watchdog target/dependency；
- private env generator；
- `scripts/run/backend.sh screeners`；
- logs/data volume；
- 主 API dynamic discovered client。

初期把 Screeners 作为 optional discovery，服务缺失不影响核心交易服务启动；管理员面板显示 service unavailable only when private feature is enabled。

### 15.2 Public exclusion

明确不修改/不加入：

- `algo-trader-ib/docker-compose.yml`；
- `algo-trader-ib/setup_and_run.sh` service list；
- `algo-trader-ib/config/screeners_service.env.example`；
- `scripts/deploy/update_public_files.sh` 的 `PUBLIC_CONFIG_EXAMPLES`；
- `scripts/deploy/build_and_push_public_images.sh` image list；
- public Watchdog targets；
- public installer docs。

公共 frontend/backend 镜像即使包含通用代码，也必须由 runtime feature projection 默认关闭，不发 Screeners 请求。增加 CI negative assertions，防止未来同步脚本把 Screeners env/compose/image 意外带入 public。

## 16. 可观测性与指标

结构化事件：

```text
screeners.catalog.refresh.started/completed/failed
screeners.definition.compiled/invalid
screeners.runtime.started/degraded/recovered/stopped
screeners.stream.created/gap/recreated/stopped
screeners.stage.completed/failed
screeners.candidate.entered/qualified/rejected/expired
screeners.event.hod
screeners.notification.sent/failed
screeners.deployment.created/blocked/failed
screeners.retention.completed/failed
```

指标：

- active definitions/scanner streams/price streams；
- primary discovery input/native-filtered/custom-filtered/qualified/watching counts；
- per-stage latency/error/pending；
- historical/news/metadata request latency and cache hit；
- stream sequence gap/reconnect；
- event and action success/duplicate/blocked；
- Catalog age/refresh duration/item counts；
- trace cleanup lag。

告警：Catalog 超过 48h、runtime DEGRADED 超过阈值、sequence gap 连续发生、Stage error rate、action failure、retention job failure、接近 adapter scanner subscription limit。

## 17. 安全与数据保护

- Browser -> Gateway 使用现有 auth；禁止浏览器直连 8116；
- service-to-service mutation 使用受限 token，日志中 redaction；
- 所有 Definition/Action 记录 actor、requestId、revision、source event；
- Catalog XML、broker payload 限长；
- Telegram secret 仅在既有 notification settings store；
- 自动 Deployment 需要 explicit enable、Paper-only、idempotency 和限额；
- user formula 只能执行 allowlist AST；设置 cost/lookback budget 防止资源耗尽；
- response/list 过滤完整 logs/definition，避免过度返回；
- 删除、stop、apply-now、auto action enable 写 audit。

## 18. 关键验收场景

1. 普通用户 Desktop/Mobile 无 Screeners DOM、API、WS subscription；直接 API 403。
2. 平台管理员在 private feature enabled 环境看到面板；public 环境即使管理员也不发请求。
3. Create/Editor 对所有 Adapter 使用相同四步组件树；active Sim/Alpaca/ProjectX/CCXT 在 V1 显示 profile-driven unsupported reason，Start 409，无 fallback。
4. active IB 时每日从同一份 Scanner Parameters 原子更新 Scan Code/Native Field，3-char search、key/name/description/Hint 正确；失败保留上一版本且不跨版本混用。
5. Definition 拒绝两个以上 Scan Code；V1 IB Primary Scan Code 与全部 native filter options 在一次 scanner request 中正确映射；operator 与 native key 不匹配时编译阻断。
6. Preview 各 Stage 显示 count、Top 10、逐 Symbol PASS/FAIL/PENDING/ERROR 和输入输出。
7. Screeners 源码无 IB/vendor import/env，数据只来自 Runner REST/Redis。
8. RVOL 与共享 Workflow Feature Engine 同输入结果一致，并只在 IB snapshot 返回后由 Screeners 后端筛选；缺历史不补零。
9. HOD 使用 session history seed，不在入 Watch Set 时产生假事件；cooldown/repeat 正确。
10. 浏览器通知默认发送；Telegram 只有全局配置+动作开启才发送，Screeners 不含 secret。
11. 手动 fixed-Symbol Deployment 幂等创建；`SCREENER_ONE_SHOT` 当前仅有设计，不计入 V1 已实现验收。
12. WebSocket 更新，无 timer polling；断线后显示 stale，重连只补一次 snapshot。
13. Trace 与日志 7 天清理；Definition/最终部署引用保留。
14. 每个 Desktop Screener 独占一行；Mobile 显示精简 counts 和 last event。
15. public compose/install/image/env/Watchdog 无 Screeners service。
16. IB Adapter scanner iterator 每次发布完整 snapshot，背压可控，任何关闭路径只取消一次 subscription；一次性 Preview 无遗留 IB request。
17. Adapter binding 创建后 API/UI 均不可修改；不存在 convert、compatibility、suggested replacement 或跨 Adapter clone。
18. synthetic REST capability fixture 能驱动同一 Wizard 显示不同 controls/notices 并编译 normalized task，但 V1 不连接或实现 Alpaca。

## 19. 待实现前确认的外部事实

以下内容必须在实现 Phase 0 通过真实 IB Paper/capability fixture 冻结，不能凭 UI 假设：

- 当前 IB scanner Catalog 的精确 Scan Code/native filter key；
- Scanner Parameters XML 中 Scan Code/Field/name/description/type/compatibility 的真实节点结构及不同 IB Gateway 版本差异；
- `reqScannerSubscription` 首次数据、update event 和 cancel 的真实生命周期；
- scanner subscription/rows 实际上限及错误码；
- `float_shares` 的精确、非代理数据源；
- 新闻 provider 权限和缺少订阅时的错误语义；
- Extended/RTH 下 volume/history 的 session 一致性；
- Strategy SPEC deployment 的 symbol override/internal idempotency contract。

任一项不满足时，先在 Broker Runner/SDK 或共享 runtime 补齐 contract；不得让 Screeners 直接绕过架构边界。
