# 第一阶段的详细修改方案

## Strategy SPEC V2 / Strategy Studio V2 / Strategy Spec Service

---

## 1. 文档目标

第一阶段目标是建立一套全新的 **SPEC V2 策略定义、仿真、部署、运行与绩效归因体系**。

本阶段重点是：

```text
1. 新建 strategy-spec-service，作为 SPEC V2 策略运行服务。
2. Strategy Studio 改造为 SPEC V2 Package Designer。
3. 新建 strategy_packages / versions / deployments / simulation 等表。
4. 支持完整 Strategy Package 生命周期：
   创建 → 编辑 → 校验 → 编译 → Preview → Simulation → 发布 → 部署 → 运行 → 绩效统计。
5. 订单服务增加 SPEC V2 归因字段。
6. PnL Calendar、策略绩效弹窗支持 package / deployment / position_group 维度。
7. 所有新增服务遵循现有服务约定：日志、配置、容器、启动脚本、健康检查、服务注册、运行事件。
```

V2 使用独立分支开发，不在 V2 中兼容 V1 策略导入和 V1 workflow 部署逻辑。

---

# 2. 第一阶段系统架构

## 2.1 服务关系

```text
Strategy Studio V2
    ↓
strategy-spec-service
    ├── package / version 管理
    ├── validate / compile
    ├── preview run
    ├── simulation run
    ├── deployment runtime
    ├── runtime events
    └── performance API

strategy-spec-service
    ↓
market-data-service
    负责行情订阅、历史数据、实时数据读取

strategy-spec-service
    ↓
orders-service
    负责订单提交、成交记录、V2 归因字段保存

strategy-spec-service
    ↓
risk-service
    负责统一风控检查接口，第一阶段可先支持 Risk SPEC 校验和基础入场检查

strategy-spec-service
    ↓
account-service / performance / pnl-calendar
    负责 position group、订单归因、绩效聚合
```

---

## 2.2 V2 分支中的核心对象

V2 不再以旧 strategy record 为中心，而是以以下对象为中心：

```text
strategy_package
    用户正在编辑的策略定义包

strategy_package_version
    某次保存、编译或发布后的不可变版本

strategy_deployment
    某个 published version 的运行实例

strategy_simulation_run
    某个 package version 的仿真运行

position_group
    一次策略交易生命周期的开仓/平仓归因对象

spec_runtime_event
    SPEC 编译、预览、仿真、部署、运行、订单、绩效等事件记录
```

---

# 3. Strategy Package V2 定义

## 3.1 顶层结构

```json
{
  "schemaVersion": "spec.v2",
  "packageType": "STRATEGY_DEFINITION_PACKAGE",

  "metadata": {},
  "workflowConfig": {},
  "universeSpec": {},
  "dataSubscriptionSpec": {},

  "signalGraph": {
    "nodes": [],
    "edges": []
  },

  "runtimeSpecs": {
    "riskSpec": {},
    "eeSpec": {},
    "orderSpec": {}
  },

  "simulationSpec": {},
  "metricsSpec": {},

  "tradePlan": {},
  "runtimeBindings": {},
  "uiLayout": {}
}
```

---

## 3.2 metadata

```json
{
  "metadata": {
    "name": "MNQ 5m Trend Strategy",
    "description": "5-minute trend-following strategy for MNQ",
    "tags": ["MNQ", "trend", "5m"],
    "author": "user",
    "notes": ""
  }
}
```

---

## 3.3 workflowConfig

```json
{
  "workflowConfig": {
    "assetFamily": "NON_OPTION",
    "runtimeMode": "PAPER",
    "timezone": "America/New_York",
    "stateful": true,
    "positionScope": "STRATEGY_DEPLOYMENT",
    "previewSupported": true,
    "simulationSupported": true,
    "liveTradingEnabled": false
  }
}
```

---

## 3.4 universeSpec

```json
{
  "universeSpec": {
    "symbols": ["MNQ"],
    "instrumentType": "FUT",
    "exchange": "CME",
    "currency": "USD",
    "primaryTimeframe": "5m"
  }
}
```

---

## 3.5 dataSubscriptionSpec

`dataSubscriptionSpec.subscriptions` 中的 `bars` 项是 SPEC V2 workflow 的 timeframe 业务来源；`source.market_bars` / `input.market_bars` 节点只是同一订阅的图形化编辑入口。`executionProfile.timeframe`、`universeSpec.primaryTimeframe`、Risk / EE / Simulation 中的 `timeframe`、`monitorTimeframe`、`requiredTimeframe` 必须由该订阅周期派生同步。

约束：

- 不允许在非市场数据节点中定义与 bars 订阅不同的主 timeframe；若节点保留 `config.timeframe`，必须与 market bars timeframe 一致。
- 修改 symbol/timeframe 时，必须同步 market bars 节点、`dataSubscriptionSpec`、`executionProfile.subscriptionTargets`、`executionProfile.timeframe`、`universeSpec.primaryTimeframe`、Risk/EE/Simulation 中所有周期字段。
- 如果多个 market bars 节点或节点 `config.timeframe` 不一致，validator 必须返回具体 JSON path；不得通过选择最小 timeframe 或旧订阅值来兜底。

```json
{
  "dataSubscriptionSpec": {
    "subscriptions": [
      {
        "id": "mnq_5m_bars",
        "type": "BARS",
        "symbol": "MNQ",
        "instrumentType": "FUT",
        "barSize": "5m",
        "useRTH": false,
        "requiredBy": ["trend_feature", "entry_signal", "simulation_default"]
      },
      {
        "id": "mnq_ticker",
        "type": "TICKER",
        "symbol": "MNQ",
        "instrumentType": "FUT",
        "requiredBy": ["order_spec"]
      }
    ]
  }
}
```

---

## 3.6 signalGraph

`signalGraph` 只包含真正参与信号生成的数据流节点。

```json
{
  "signalGraph": {
    "nodes": [
      {
        "nodeId": "bars",
        "nodeType": "DataInputNode",
        "nodeRole": "EXECUTION_NODE",
        "subscriptionRef": "mnq_5m_bars"
      },
      {
        "nodeId": "trend_feature",
        "nodeType": "FeatureNode",
        "nodeRole": "EXECUTION_NODE",
        "inputs": ["bars"],
        "config": {
          "emaFast": 20,
          "emaSlow": 50
        }
      },
      {
        "nodeId": "entry_signal",
        "nodeType": "EntrySignalNode",
        "nodeRole": "EXECUTION_NODE",
        "inputs": ["trend_feature"],
        "config": {
          "condition": "ema_fast > ema_slow"
        }
      }
    ],
    "edges": [
      {
        "from": "bars",
        "to": "trend_feature",
        "edgeType": "DATA_EDGE"
      },
      {
        "from": "trend_feature",
        "to": "entry_signal",
        "edgeType": "DATA_EDGE"
      }
    ]
  }
}
```

---

## 3.7 runtimeSpecs

### riskSpec

```json
{
  "riskSpec": {
    "id": "risk_spec.default",
    "type": "NON_OPTION_RISK_SPEC",
    "maxRiskPerTrade": 100,
    "maxOpenPositions": 1,
    "maxDailyLoss": 500,
    "maxTradesPerDay": 5
  }
}
```

### eeSpec

第一阶段 EE 作为策略级配置节点保存，支持非期权基础退出规则。

```json
{
  "eeSpec": {
    "id": "ee_spec.default",
    "type": "NON_OPTION_EE_SPEC",
    "scope": "STRATEGY_POSITION",
    "templates": [
      {
        "templateId": "FIXED_STOP_TAKE_PROFIT",
        "params": {
          "stopLossPct": 0.005,
          "takeProfitPct": 0.01
        }
      }
    ]
  }
}
```

### orderSpec

```json
{
  "orderSpec": {
    "id": "order_spec.default",
    "type": "NON_OPTION_ORDER_SPEC",
    "entry": {
      "mode": "DIRECT_LIMIT",
      "limitFormula": "last",
      "fallback": "REJECT_IF_NO_PRICE"
    },
    "exit": {
      "mode": "DIRECT_LIMIT",
      "limitFormula": "last",
      "fallback": "REJECT_IF_NO_PRICE"
    },
    "riskGuards": {
      "maxSlippageTicks": 1,
      "rejectIfStaleQuoteSeconds": 10
    }
  }
}
```

---

## 3.8 simulationSpec

```json
{
  "simulationSpec": {
    "enabled": true,
    "defaultProfileId": "default_historical_replay",
    "profiles": [
      {
        "profileId": "default_historical_replay",
        "name": "Default Historical Replay",
        "simulationType": "HISTORICAL_REPLAY",
        "dataSource": {
          "type": "HISTORICAL_BARS",
          "subscriptionRefs": ["mnq_5m_bars"],
          "lookbackDays": 60
        },
        "executionModel": {
          "fillModel": "NEXT_BAR_OPEN",
          "slippageModel": "FIXED_TICKS",
          "fixedSlippageTicks": 1,
          "commissionModel": "IBKR_DEFAULT"
        },
        "riskModel": {
          "useRiskSpec": true
        },
        "exitModel": {
          "useEESpec": true
        },
        "orderModel": {
          "useOrderSpec": true
        },
        "parameterSweep": {
          "enabled": true,
          "targets": [
            {
              "path": "runtimeSpecs.eeSpec.templates[0].params.stopLossPct",
              "values": [0.003, 0.005, 0.008]
            },
            {
              "path": "runtimeSpecs.eeSpec.templates[0].params.takeProfitPct",
              "values": [0.006, 0.01, 0.015]
            }
          ]
        }
      }
    ]
  }
}
```

---

## 3.9 metricsSpec

```json
{
  "metricsSpec": {
    "primaryMetric": "netPnl",
    "metrics": [
      "netPnl",
      "grossPnl",
      "winRate",
      "profitFactor",
      "maxDrawdown",
      "avgTradePnl",
      "avgTradeDuration",
      "maxConsecutiveLosses",
      "tradeCount",
      "fillRate",
      "slippageCost"
    ],
    "acceptanceRules": [
      {
        "metric": "profitFactor",
        "operator": ">=",
        "value": 1.2
      },
      {
        "metric": "maxDrawdown",
        "operator": "<=",
        "value": 500
      }
    ]
  }
}
```

---

## 3.10 tradePlan

```json
{
  "tradePlan": {
    "nodeId": "trade_plan",
    "type": "TradePlanNode",
    "entrySignalRef": "entry_signal",
    "riskSpecRef": "risk_spec.default",
    "eeSpecRef": "ee_spec.default",
    "orderSpecRef": "order_spec.default",
    "onEntrySignal": {
      "buildTradePlan": true,
      "checkRisk": true,
      "submitEntryOrder": true
    },
    "onEntryFill": {
      "createPositionGroup": true,
      "attachEESpec": true,
      "attachOrderSpec": true
    }
  }
}
```

---

# 4. 节点与边的规范

## 4.1 nodeRole

```text
EXECUTION_NODE
    参与 signalGraph 执行

CONFIG_NODE
    配置节点，不参与 signalGraph 顺序执行

RUNTIME_NODE
    表示运行时绑定、部署、事件和监控

VIEW_NODE
    用于展示审计、绩效、运行状态
```

---

## 4.2 edgeType

```text
DATA_EDGE
    signalGraph 内的数据流

CONFIG_EDGE
    metadata / workflowConfig / universe 等配置引用

SPEC_EDGE
    riskSpec / eeSpec / orderSpec / simulationSpec 到 tradePlan 的连接

RUNTIME_EDGE
    tradePlan 到 runtimeBindings / deployment 的连接
```

示例：

```json
{
  "from": "order_spec",
  "to": "trade_plan",
  "edgeType": "SPEC_EDGE"
}
```

---

# 5. 数据库设计

## 5.1 strategy_packages

```sql
CREATE TABLE strategy_packages (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    package_key VARCHAR(128) NOT NULL UNIQUE,

    name VARCHAR(255) NOT NULL,
    description TEXT NULL,

    schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
    package_type VARCHAR(64) NOT NULL DEFAULT 'STRATEGY_DEFINITION_PACKAGE',
    asset_family VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION',

    lifecycle_status VARCHAR(32) NOT NULL DEFAULT 'draft',
    source_type VARCHAR(32) NOT NULL DEFAULT 'studio',

    current_draft_version_id BIGINT NULL,
    latest_published_version_id BIGINT NULL,

    tags JSON NULL,
    metadata_json JSON NULL,

    created_by VARCHAR(128) NULL,
    updated_by VARCHAR(128) NULL,

    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    deleted_at DATETIME(6) NULL,

    KEY idx_strategy_packages_status (lifecycle_status),
    KEY idx_strategy_packages_asset_family (asset_family),
    KEY idx_strategy_packages_schema (schema_version)
);
```

---

## 5.2 strategy_package_versions

```sql
CREATE TABLE strategy_package_versions (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,

    package_id BIGINT NOT NULL,
    version_no INT NOT NULL,
    version_label VARCHAR(64) NULL,

    state VARCHAR(32) NOT NULL DEFAULT 'draft',
    schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',

    package_manifest_json JSON NOT NULL,
    normalized_spec_json JSON NULL,
    compile_diagnostics_json JSON NULL,
    validation_json JSON NULL,
    ui_layout_json JSON NULL,

    spec_hash CHAR(64) NULL,
    compiler_version VARCHAR(64) NULL,

    created_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),

    compiled_at DATETIME(6) NULL,
    published_at DATETIME(6) NULL,

    CONSTRAINT fk_spv_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),

    UNIQUE KEY uk_package_version (package_id, version_no),
    KEY idx_spv_state (state),
    KEY idx_spv_hash (spec_hash)
);
```

---

## 5.3 strategy_deployments

```sql
CREATE TABLE strategy_deployments (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    deployment_key CHAR(36) NOT NULL UNIQUE,

    package_id BIGINT NOT NULL,
    version_id BIGINT NOT NULL,

    environment VARCHAR(32) NOT NULL DEFAULT 'paper',
    runner_kind VARCHAR(32) NOT NULL DEFAULT 'spec_runtime',
    runtime_status VARCHAR(32) NOT NULL DEFAULT 'created',

    account_scope VARCHAR(128) NULL,
    broker_account VARCHAR(128) NULL,

    compiled_spec_hash CHAR(64) NOT NULL,

    runtime_overrides_json JSON NULL,
    subscription_bindings_json JSON NULL,
    runtime_state_json JSON NULL,

    started_at DATETIME(6) NULL,
    stopped_at DATETIME(6) NULL,
    last_heartbeat_at DATETIME(6) NULL,

    created_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),

    CONSTRAINT fk_sd_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),

    CONSTRAINT fk_sd_version
        FOREIGN KEY (version_id) REFERENCES strategy_package_versions(id),

    KEY idx_sd_status (runtime_status),
    KEY idx_sd_env (environment),
    KEY idx_sd_package_version (package_id, version_id)
);
```

---

## 5.4 strategy_simulation_runs

```sql
CREATE TABLE strategy_simulation_runs (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    simulation_key CHAR(36) NOT NULL UNIQUE,

    package_id BIGINT NOT NULL,
    version_id BIGINT NOT NULL,

    simulation_type VARCHAR(64) NOT NULL,
    profile_id VARCHAR(128) NULL,

    status VARCHAR(32) NOT NULL DEFAULT 'created',

    run_config_json JSON NOT NULL,
    result_summary_json JSON NULL,
    diagnostics_json JSON NULL,

    best_parameter_set_json JSON NULL,
    metrics_json JSON NULL,

    started_at DATETIME(6) NULL,
    completed_at DATETIME(6) NULL,
    failed_at DATETIME(6) NULL,

    created_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    CONSTRAINT fk_sim_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),

    CONSTRAINT fk_sim_version
        FOREIGN KEY (version_id) REFERENCES strategy_package_versions(id),

    KEY idx_sim_package_version (package_id, version_id),
    KEY idx_sim_status (status),
    KEY idx_sim_type (simulation_type)
);
```

---

## 5.5 strategy_simulation_artifacts

```sql
CREATE TABLE strategy_simulation_artifacts (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,

    simulation_run_id BIGINT NOT NULL,

    artifact_type VARCHAR(64) NOT NULL,
    artifact_name VARCHAR(255) NOT NULL,

    artifact_uri TEXT NULL,
    artifact_json JSON NULL,

    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    CONSTRAINT fk_sim_artifact_run
        FOREIGN KEY (simulation_run_id) REFERENCES strategy_simulation_runs(id),

    KEY idx_sim_artifact_run (simulation_run_id),
    KEY idx_sim_artifact_type (artifact_type)
);
```

---

## 5.6 spec_runtime_events

```sql
CREATE TABLE spec_runtime_events (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,

    package_id BIGINT NOT NULL,
    version_id BIGINT NULL,
    deployment_id BIGINT NULL,
    simulation_run_id BIGINT NULL,

    run_id CHAR(36) NULL,

    event_type VARCHAR(64) NOT NULL,
    event_name VARCHAR(128) NOT NULL,
    severity VARCHAR(16) NOT NULL DEFAULT 'info',

    node_id VARCHAR(128) NULL,
    order_id BIGINT NULL,
    position_group_id BIGINT NULL,
    correlation_id VARCHAR(128) NULL,

    payload_json JSON NULL,

    occurred_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    KEY idx_sre_package_time (package_id, occurred_at),
    KEY idx_sre_deployment_time (deployment_id, occurred_at),
    KEY idx_sre_simulation_time (simulation_run_id, occurred_at),
    KEY idx_sre_run (run_id),
    KEY idx_sre_type (event_type, event_name)
);
```

---

## 5.7 position_groups

```sql
CREATE TABLE position_groups (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    group_key CHAR(36) NOT NULL UNIQUE,

    package_id BIGINT NOT NULL,
    version_id BIGINT NOT NULL,
    deployment_id BIGINT NOT NULL,

    asset_family VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION',
    underlying_symbol VARCHAR(64) NOT NULL,
    instrument_type VARCHAR(32) NOT NULL,

    grouping_mode VARCHAR(32) NOT NULL DEFAULT 'STRATEGY_SYMBOL',
    status VARCHAR(32) NOT NULL DEFAULT 'open',

    entry_order_id BIGINT NULL,
    exit_order_id BIGINT NULL,

    net_quantity DECIMAL(24,8) NULL,
    avg_entry_price DECIMAL(24,8) NULL,
    avg_exit_price DECIMAL(24,8) NULL,

    realized_pnl DECIMAL(24,8) NULL,
    unrealized_pnl DECIMAL(24,8) NULL,

    metadata_json JSON NULL,

    opened_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    closed_at DATETIME(6) NULL,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),

    KEY idx_pg_status (status),
    KEY idx_pg_underlying (underlying_symbol),
    KEY idx_pg_deployment (deployment_id),
    KEY idx_pg_package (package_id)
);
```

---

# 6. Orders Service 修改

## 6.1 orders 表扩展

```sql
ALTER TABLE orders
    ADD COLUMN package_id BIGINT NULL,
    ADD COLUMN package_version_id BIGINT NULL,
    ADD COLUMN deployment_id BIGINT NULL,
    ADD COLUMN position_group_id BIGINT NULL,

    ADD COLUMN order_spec_id VARCHAR(128) NULL,
    ADD COLUMN signal_node_id VARCHAR(128) NULL,
    ADD COLUMN ee_rule_id VARCHAR(128) NULL,

    ADD COLUMN intent_type VARCHAR(64) NULL,
    ADD COLUMN intent_id VARCHAR(128) NULL,
    ADD COLUMN correlation_id VARCHAR(128) NULL,

    ADD COLUMN pricing_policy VARCHAR(64) NULL,
    ADD COLUMN pricing_trace_json JSON NULL,

    ADD KEY idx_orders_package (package_id, package_version_id),
    ADD KEY idx_orders_deployment (deployment_id),
    ADD KEY idx_orders_position_group (position_group_id),
    ADD KEY idx_orders_correlation (correlation_id);
```

---

## 6.2 OrderSubmissionRequest 扩展

```json
{
  "symbol": "MNQ",
  "sec_type": "FUT",
  "side": "BUY",
  "quantity": 1,
  "order_type": "LMT",
  "limit_price": 18650.25,

  "package_id": 101,
  "package_version_id": 202,
  "deployment_id": 303,
  "position_group_id": 404,

  "order_spec_id": "order_spec.default_entry",
  "signal_node_id": "entry_signal",
  "intent_type": "ENTRY",
  "intent_id": "intent_abc",
  "correlation_id": "corr_xyz",

  "pricing_policy": "DIRECT_LIMIT",
  "pricing_trace": {
    "source": "orderSpec",
    "formula": "last",
    "quote": {
      "last": 18650.25
    }
  }
}
```

---

## 6.3 订单生命周期关联

开仓订单：

```text
intent_type = ENTRY
position_group_id = 新建或预分配 position group
```

平仓订单：

```text
intent_type = EXIT
position_group_id = 已存在 position group
```

PnL 统计时通过：

```text
position_group.entry_order_id
position_group.exit_order_id
orders.position_group_id
```

建立开仓和平仓关联。

---

# 7. strategy-spec-service 后端设计

## 7.1 目录结构

```text
src/strategy_spec_service/
    __init__.py
    application.py
    config.py
    api.py
    schemas.py
    repository.py

    compiler/
        validator.py
        graph_validator.py
        binding_resolver.py
        capability_checker.py
        canonicalizer.py
        spec_hash.py
        compiler.py

    runtime/
        deployment_controller.py
        runtime_host.py
        subscription_manager.py
        signal_graph_runner.py
        trade_plan_builder.py
        order_intent_builder.py
        runtime_event_store.py

    preview/
        preview_runner.py
        artifact_store.py

    simulation/
        simulation_runner.py
        simulation_engine.py
        parameter_sweep.py
        execution_model.py
        metrics_calculator.py
        simulation_artifact_store.py

    adapters/
        market_data_client.py
        orders_client.py
        risk_client.py
        account_client.py
```

---

## 7.2 服务启动约定

服务需要提供：

```http
GET /health
GET /ready
GET /service-info
GET /metrics
```

`/service-info`：

```json
{
  "service": "strategy-spec-service",
  "version": "0.1.0",
  "schemaVersion": "spec.v2",
  "capabilities": {
    "strategyPackages": true,
    "compile": true,
    "preview": true,
    "simulation": true,
    "deployment": true,
    "paperRuntime": true,
    "performance": true
  }
}
```

---

## 7.3 配置

```env
STRATEGY_SPEC_SERVICE_NAME=strategy-spec-service
STRATEGY_SPEC_SERVICE_HOST=0.0.0.0
STRATEGY_SPEC_SERVICE_PORT=8098

MARIADB_HOST=mariadb
MARIADB_PORT=3306
MARIADB_DATABASE=algo_trader
MARIADB_USER=algo
MARIADB_PASSWORD=...

REDIS_URL=redis://redis:6379/0

MARKET_DATA_SERVICE_URL=http://market-data-service:8102
ORDERS_SERVICE_URL=http://orders-service:8103
RISK_SERVICE_URL=http://risk-service:8104
ACCOUNT_SERVICE_URL=http://account-service:8105

SPEC_V2_ENABLE_PREVIEW=true
SPEC_V2_ENABLE_SIMULATION=true
SPEC_V2_ENABLE_DEPLOYMENT=true
SPEC_V2_ENABLE_PAPER=true

SPEC_COMPILER_VERSION=0.1.0
SPEC_RUNTIME_HEARTBEAT_SECONDS=15
SPEC_SIMULATION_MAX_PARALLEL_RUNS=2
SPEC_SIMULATION_ARTIFACT_RETENTION_DAYS=30

LOG_LEVEL=INFO
SERVICE_REGISTRY_ENABLED=true
```

---

## 7.4 Docker Compose

```yaml
strategy-spec-service:
  build:
    context: .
    dockerfile: Dockerfile
  command: ["python", "-m", "src.strategy_spec_service.application"]
  env_file:
    - .env
  environment:
    STRATEGY_SPEC_SERVICE_PORT: "8098"
  ports:
    - "8098:8098"
  depends_on:
    - redis
    - mariadb
    - market-data-service
    - orders-service
    - risk-service
    - account-service
  healthcheck:
    test: ["CMD", "curl", "-f", "http://localhost:8098/health"]
    interval: 30s
    timeout: 5s
    retries: 3
```

---

# 8. API 设计

## 8.1 Package API

```http
GET /strategy-packages
POST /strategy-packages
GET /strategy-packages/{package_id}
PATCH /strategy-packages/{package_id}
DELETE /strategy-packages/{package_id}
```

创建请求：

```json
{
  "name": "MNQ Trend V2",
  "description": "MNQ trend following strategy",
  "assetFamily": "NON_OPTION",
  "sourceType": "studio",
  "initialManifest": {}
}
```

---

## 8.2 Version API

```http
GET /strategy-packages/{package_id}/versions
POST /strategy-packages/{package_id}/versions
GET /strategy-package-versions/{version_id}
PUT /strategy-package-versions/{version_id}
POST /strategy-package-versions/{version_id}/validate
POST /strategy-package-versions/{version_id}/compile
POST /strategy-package-versions/{version_id}/publish
```

Compile 响应：

```json
{
  "versionId": 202,
  "status": "COMPILED",
  "specHash": "abc123",
  "diagnostics": {
    "errors": [],
    "warnings": [],
    "resolvedSubscriptions": [],
    "resolvedRuntimeBindings": []
  }
}
```

---

## 8.3 Preview API

```http
POST /strategy-package-versions/{version_id}/preview-runs
GET /preview-runs/{run_id}
GET /preview-runs/{run_id}/events
GET /preview-runs/{run_id}/artifacts
```

请求：

```json
{
  "inputMode": "mock_or_recent_data",
  "runtimeOverrides": {},
  "nodeIds": ["data_source", "feature", "entry_signal"]
}
```

---

## 8.4 Simulation API

```http
POST /strategy-package-versions/{version_id}/simulation-runs
GET /strategy-package-versions/{version_id}/simulation-runs
GET /simulation-runs/{simulation_run_id}
GET /simulation-runs/{simulation_run_id}/events
GET /simulation-runs/{simulation_run_id}/artifacts
POST /simulation-runs/{simulation_run_id}/cancel
```

创建请求：

```json
{
  "simulationType": "HISTORICAL_REPLAY",
  "profileId": "default_historical_replay",
  "overrides": {
    "lookbackDays": 30,
    "parameterSweep": {
      "enabled": true
    }
  }
}
```

结果响应：

```json
{
  "simulationRunId": 501,
  "status": "completed",
  "summary": {
    "netPnl": 845.5,
    "maxDrawdown": -220.0,
    "winRate": 0.58,
    "profitFactor": 1.42,
    "tradeCount": 36,
    "bestParameterSet": {
      "stopLossPct": 0.005,
      "takeProfitPct": 0.01
    }
  }
}
```

---

## 8.5 Deployment API

```http
POST /strategy-package-versions/{version_id}/deployments
GET /strategy-deployments
GET /strategy-deployments/{deployment_id}
POST /strategy-deployments/{deployment_id}/start
POST /strategy-deployments/{deployment_id}/stop
GET /strategy-deployments/{deployment_id}/runtime-summary
GET /strategy-deployments/{deployment_id}/events
```

---

## 8.6 Performance API

```http
GET /strategy-packages/{package_id}/performance
GET /strategy-deployments/{deployment_id}/performance
GET /strategy-packages/{package_id}/pnl-calendar
```

响应：

```json
{
  "packageId": 101,
  "packageName": "MNQ Trend V2",
  "realizedPnl": 1250.5,
  "unrealizedPnl": 120.0,
  "tradeCount": 42,
  "winRate": 0.57,
  "profitFactor": 1.35,
  "maxDrawdown": -430.0,
  "byDay": []
}
```

---

# 9. Strategy Studio 前端设计

## 9.1 页面结构

```text
src/pages/strategy-spec/
    StrategySpecListPage.tsx
    StrategyPackageEditorPage.tsx
    StrategyDeploymentDetailPage.tsx
    StrategySimulationResultPage.tsx
```

API client：

```text
src/services/strategySpecApi.ts
```

功能组件：

```text
src/features/strategy-spec/
    components/
        PackageList.tsx
        PackageEditor.tsx
        PackageCanvas.tsx
        PackageInspector.tsx
        CompilePanel.tsx
        PreviewPanel.tsx
        SimulationPanel.tsx
        SimulationResultPanel.tsx
        DeploymentPanel.tsx
        RuntimeEventTimeline.tsx
        PackagePerformancePanel.tsx
```

---

## 9.2 SPEC V2 列表页

字段：

```text
Name
Status
Asset Family
Draft Version
Published Version
Compile Status
Last Simulation
Active Deployment
PnL
Updated At
Actions
```

操作：

```text
New Package
AI Generate Preset
Open Designer
Validate
Compile
Preview
Run Simulation
Publish
Deploy
View Performance
Archive
```

---

## 9.3 Package Designer 布局

```text
┌──────────────────────────────────────────────────────────────┐
│ Header: Package Name | Draft v3 | Validate | Compile | Publish │
├───────────────┬──────────────────────────────┬───────────────┤
│ Package Tree  │ Canvas                       │ Inspector     │
│               │                              │               │
│ Metadata      │ Data → Feature → Signal      │ Node Config   │
│ Universe      │              ↓               │ Diagnostics   │
│ Subscriptions │          Trade Plan           │               │
│ Runtime Specs │     Risk / EE / Order         │               │
│ Simulation    │     Simulation / Metrics      │               │
│ Deployment    │                              │               │
├───────────────┴──────────────────────────────┴───────────────┤
│ Bottom Panel: Compile | Preview | Simulation | Runtime Events │
└──────────────────────────────────────────────────────────────┘
```

---

## 9.4 Canvas 节点类型

```text
Execution Nodes
    DataInputNode
    FeatureNode
    TransformNode
    EntrySignalNode

Config Nodes
    MetadataNode
    WorkflowConfigNode
    UniverseSpecNode
    DataSubscriptionSpecNode
    RiskSpecNode
    EESpecNode
    OrderSpecNode
    SimulationSpecNode
    MetricsSpecNode

Runtime Nodes
    TradePlanNode
    RuntimeBindingNode
    DeploymentNode
    RuntimeEventNode
```

---

## 9.5 Inspector 面板

选中不同节点显示不同表单：

```text
MetadataNode
    name / description / tags

WorkflowConfigNode
    runtimeMode / timezone / assetFamily / stateful

UniverseSpecNode
    symbols / instrumentType / exchange / timeframe

DataSubscriptionSpecNode
    subscription type / symbol / barSize / requiredBy

RiskSpecNode
    maxRiskPerTrade / maxDailyLoss / maxOpenPositions

EESpecNode
    template / params / scope

OrderSpecNode
    entry mode / exit mode / limit formula / slippage guard

SimulationSpecNode
    profile / data source / execution model / parameter sweep / metrics

TradePlanNode
    signalRef / riskSpecRef / eeSpecRef / orderSpecRef / simulationSpecRef
```

---

## 9.6 Simulation Panel

```text
Simulation Profiles
Data Source
Execution Model
Parameter Sweep
Metrics
Run History
Result Comparison
Recommended Parameters
```

Result 表格：

```text
Run ID
Profile
Parameter Set
Net PnL
Max Drawdown
Win Rate
Profit Factor
Trade Count
Fill Rate
Recommended
```

---

# 10. AI 生成 Preset

## 10.1 API

```http
POST /strategy-packages/ai-generate
```

请求：

```json
{
  "prompt": "生成一个 MNQ 5分钟趋势跟随策略",
  "targetSchemaVersion": "spec.v2",
  "assetFamily": "NON_OPTION"
}
```

响应：

```json
{
  "packageManifest": {
    "metadata": {},
    "workflowConfig": {},
    "universeSpec": {},
    "dataSubscriptionSpec": {},
    "signalGraph": {},
    "runtimeSpecs": {},
    "simulationSpec": {},
    "metricsSpec": {},
    "tradePlan": {},
    "runtimeBindings": {}
  },
  "notes": [],
  "warnings": []
}
```

AI 生成结果保存为 draft package，然后进入：

```text
Validate → Compile → Preview → Simulation → Publish
```

---

# 11. PnL Calendar 与绩效统计

## 11.1 V2 聚合维度

```text
package
version
deployment
position_group
symbol
date
entry_order
exit_order
```

---

## 11.2 PnL Calendar API

```http
GET /pnl-calendar?source=spec_v2
GET /pnl-calendar?package_id=101
GET /pnl-calendar?deployment_id=303
```

响应：

```json
{
  "date": "2026-05-03",
  "source": "SPEC_V2",
  "packageId": 101,
  "packageName": "MNQ Trend V2",
  "versionId": 202,
  "deploymentId": 303,
  "positionGroupId": 404,
  "symbol": "MNQ",
  "instrumentType": "FUT",
  "entryOrderId": 9001,
  "exitOrderId": 9002,
  "realizedPnl": 125.5,
  "orderCount": 2
}
```

---

## 11.3 Package Performance Panel

显示：

```text
Total PnL
Realized PnL
Unrealized PnL
Trade Count
Win Rate
Profit Factor
Max Drawdown
Average Trade
Best Day
Worst Day
PnL Calendar
Order List
Position Groups
Runtime Events
Simulation Results
```

---

# 12. Market Data Service 修改

第一阶段需要提供统一订阅接口给 strategy-spec-service。

## 12.1 订阅绑定接口

```http
POST /subscriptions/resolve
```

请求：

```json
{
  "subscriptions": [
    {
      "id": "mnq_5m_bars",
      "type": "BARS",
      "symbol": "MNQ",
      "instrumentType": "FUT",
      "barSize": "5m"
    }
  ]
}
```

响应：

```json
{
  "resolved": [
    {
      "id": "mnq_5m_bars",
      "status": "OK",
      "streamKey": "bars:MNQ:5m",
      "cacheKey": "md:bars:MNQ:5m"
    }
  ],
  "errors": []
}
```

---

## 12.2 历史数据接口

Simulation 需要历史数据：

```http
GET /historical-bars?symbol=MNQ&barSize=5m&lookbackDays=60
```

响应：

```json
{
  "symbol": "MNQ",
  "barSize": "5m",
  "bars": []
}
```

---

# 13. Risk Service 修改

第一阶段 risk-service 提供标准 Risk SPEC 检查接口。

```http
POST /risk/spec-check
```

请求：

```json
{
  "packageId": 101,
  "versionId": 202,
  "deploymentId": 303,
  "riskSpec": {},
  "tradeIntent": {
    "symbol": "MNQ",
    "side": "BUY",
    "quantity": 1,
    "estimatedRisk": 100
  }
}
```

响应：

```json
{
  "allowed": true,
  "riskDecision": "ALLOW",
  "reasons": [],
  "limits": {}
}
```

---

# 14. 运行流程

## 14.1 创建与编辑

```text
User creates package
    ↓
strategy-spec-service creates strategy_packages
    ↓
creates draft strategy_package_versions
    ↓
Studio opens Package Designer
    ↓
User edits package manifest and uiLayout
    ↓
Save draft version
```

---

## 14.2 Validate / Compile

```text
User clicks Validate
    ↓
schema validator
graph validator
node role validator
subscription validator
runtime binding validator
    ↓
validation_json saved

User clicks Compile
    ↓
canonicalizer
binding resolver
capability checker
spec_hash generator
    ↓
normalized_spec_json saved
compile_diagnostics_json saved
```

---

## 14.3 Preview Run

```text
User clicks Preview
    ↓
preview_runner loads normalized_spec
    ↓
loads mock/recent data
    ↓
executes signalGraph
    ↓
creates tradePlan preview
    ↓
writes spec_runtime_events
    ↓
returns node outputs and artifacts
```

---

## 14.4 Simulation Run

```text
User clicks Run Simulation
    ↓
simulation_runner loads normalized_spec + simulation profile
    ↓
loads historical bars
    ↓
runs parameter sweep
    ↓
applies execution model
    ↓
applies riskSpec / eeSpec / orderSpec
    ↓
calculates metrics
    ↓
saves result_summary_json
    ↓
saves artifacts
```

---

## 14.5 Publish / Deploy

```text
User publishes version
    ↓
version state = published
    ↓
create deployment
    ↓
strategy_deployments row created
    ↓
start deployment
    ↓
runtime_host loads normalized_spec
    ↓
subscription_manager resolves subscriptions
    ↓
signal_graph_runner runs
    ↓
trade_plan_builder builds intents
    ↓
risk-service checks
    ↓
orders-service receives order intent
    ↓
orders saved with package/deployment metadata
    ↓
position_group tracks entry/exit lifecycle
```

---

# 15. 日志、事件与审计

所有关键动作写入 `spec_runtime_events`。

事件类型：

```text
package.created
package.updated
version.validated
version.compiled
version.published
preview.started
preview.node.completed
preview.completed
simulation.started
simulation.completed
deployment.created
deployment.started
deployment.heartbeat
deployment.stopped
signal.generated
trade_plan.created
risk.checked
order.intent.created
order.submitted
order.filled
position_group.opened
position_group.closed
```

日志字段必须包含：

```text
service
deployment_id
package_id
version_id
run_id
correlation_id
event_type
node_id
severity
timestamp
```

---

# 16. 文档输出

新增文档：

```text
docs/strategy-spec-service/README.md
docs/strategy-spec-service/SPEC_V2_SCHEMA.md
docs/strategy-spec-service/API.md
docs/strategy-spec-service/DB_SCHEMA.md
docs/strategy-spec-service/RUNTIME_FLOW.md
docs/strategy-spec-service/SIMULATION_SPEC.md
docs/strategy-spec-service/SIMULATION_API.md
docs/strategy-spec-service/ORDER_ATTRIBUTION.md
docs/strategy-spec-service/PERFORMANCE_AND_PNL.md
docs/strategy-studio/SPEC_V2_EDITOR.md
docs/strategy-studio/AI_PRESET_GENERATION.md
docs/ops/strategy-spec-service-deployment.md
```

---

# 17. 第一阶段实施计划

## 17.1 Step 1：创建 V2 分支与服务骨架

交付：

```text
spec-v2 branch
strategy-spec-service skeleton
Docker service
env config
health / ready / service-info
logging
service registry
```

---

## 17.2 Step 2：数据库迁移

交付：

```text
strategy_packages
strategy_package_versions
strategy_deployments
strategy_simulation_runs
strategy_simulation_artifacts
spec_runtime_events
position_groups
orders V2 attribution columns
```

---

## 17.3 Step 3：Package / Version API

交付：

```text
Package CRUD
Version CRUD
Draft save
Version history
uiLayout save
metadata save
```

---

## 17.4 Step 4：Compiler

交付：

```text
schema validator
graph validator
node role validator
edge type validator
subscription resolver
runtime binding resolver
canonicalizer
spec_hash
diagnostics output
```

---

## 17.5 Step 5：Strategy Studio V2 Designer

交付：

```text
SPEC V2 Package List
Package Designer
Canvas
Inspector
Package Tree
Config Nodes
Compile Panel
Preview Panel
Simulation Panel
Deployment Panel
Performance Panel
```

---

## 17.6 Step 6：Preview Run

交付：

```text
preview run API
preview events
node output artifacts
tradePlan preview
Studio preview panel
```

---

## 17.7 Step 7：Simulation Run

交付：

```text
simulationSpec schema
metricsSpec schema
simulation API
historical replay runner
parameter sweep
execution model
metrics calculator
simulation artifacts
simulation result UI
result comparison
recommended params
```

---

## 17.8 Step 8：Deployment Runtime

交付：

```text
publish version
create deployment
start / stop deployment
runtime heartbeat
subscription binding
signalGraph runtime
tradePlan builder
order intent builder
runtime events
```

---

## 17.9 Step 9：Orders / PnL / Performance

交付：

```text
orders V2 metadata
position_group linkage
entry / exit order linkage
PnL Calendar source=spec_v2
Package performance API
Deployment performance API
Performance panel
```

---

# 18. 第一阶段验收标准

## 18.1 Strategy Studio

```text
可以创建 SPEC V2 Package
可以编辑 package manifest
可以编辑 signalGraph
可以编辑 riskSpec / eeSpec / orderSpec / simulationSpec
可以保存 uiLayout
可以 validate / compile
可以 preview
可以 run simulation
可以 publish
可以 create deployment
```

---

## 18.2 strategy-spec-service

```text
服务可启动
健康检查正常
服务注册正常
数据库读写正常
Package API 正常
Compiler 正常
Preview 正常
Simulation 正常
Deployment 状态正常
Runtime events 正常
Performance API 正常
```

---

## 18.3 orders-service

```text
订单可以保存 package_id
订单可以保存 deployment_id
订单可以保存 position_group_id
订单可以保存 order_spec_id
订单详情可以返回 V2 metadata
```

---

## 18.4 PnL Calendar

```text
可以按 source=spec_v2 过滤
可以按 package 聚合
可以按 deployment 聚合
可以展示 entry_order / exit_order 关联
可以跳转到 package / deployment / position group
```

---

# 19. 推荐执行顺序

```text
1. strategy-spec-service skeleton
2. DB migration
3. Package / Version API
4. Compiler
5. Studio Package List + Designer
6. Preview
7. Simulation
8. Deployment runtime
9. Orders attribution
10. PnL Calendar / Performance
11. 文档补齐
12. 端到端测试
```

---

# 20. 最终交付形态

第一阶段完成后，系统应具备以下完整闭环：

```text
Strategy Studio V2
    创建策略定义包
    编辑 DAG 与配置节点
    AI 生成 preset
    配置 Simulation
    Validate
    Compile
    Preview
    Simulation
    Publish
    Deploy

strategy-spec-service
    管理 package/version/deployment/simulation
    运行 compiled spec
    生成 runtime events
    生成 order intent
    输出 performance

orders-service
    接收 V2 归因
    保存开仓/平仓订单关系

PnL Calendar
    展示 SPEC V2 策略绩效
    支持 package/deployment/position_group 维度
```

核心形态是：

```text
Strategy Package
    ↓
Compiled SPEC
    ↓
Preview / Simulation
    ↓
Deployment
    ↓
Orders / Position Groups
    ↓
PnL / Performance
```

这就是第一阶段应完成的新版策略系统基础。
