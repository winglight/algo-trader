下面这版是**第一阶段的详细修改方案**。我会先给结论：

> **第一阶段不建议强行把旧策略服务完全废掉，也不建议让 V1/V2 workflow 在同一套部署链路里混用。**
> 推荐方案是：
> **旧策略继续由 legacy strategy service 维护；SPEC V2 新增独立 strategy-spec-service；Strategy Studio 中明确分成 Legacy Strategy 与 SPEC V2 Package 两类对象；旧策略可“一键重新生成 V2 Package”，但不是原地迁移。**

这样做的核心目标是：

```text
第一阶段：
    完成 SPEC V2 定义、编辑、校验、编译、预览、部署壳、绩效归因框架

不在第一阶段强行完成：
    单腿期权实盘
    多腿期权实盘
    完整 EE live 执行
    全量旧策略自动迁移
```

---

# 1. 第一阶段总体目标

第一阶段的目标不是“期权实盘交易”，而是建立新的策略定义与运行基础设施。

## 1.1 需要交付的能力

```text
1. 新建 strategy-spec-service
   专门管理和运行 Strategy Package / SPEC V2

2. Strategy Studio 升级为 Strategy Package Designer
   支持 Workflow/SPEC V2 定义、AI 生成 preset、校验、编译、预览、发布

3. 新增 V2 策略列表
   与现有 strategy service 维护的 Legacy 策略列表分开

4. 新增 SPEC V2 绩效统计
   支持 package/version/deployment 维度统计

5. 扩展订单服务
   订单可以关联 strategy_package、version、deployment、position_group

6. PnL Calendar 兼容 V2
   可以展示开仓订单、平仓订单、position group、package 归因

7. 保持旧策略不受影响
   旧股票/期货策略继续走原 strategy service
```

---

# 2. V1 与 V2 的关系：不要混用部署链路

这是整个设计里最关键的选择。

## 2.1 当前 V1 的本质

V1 的 workflow / preset 主要服务于：

```text
Strategy Studio 生成 workflow
    ↓
绑定到 legacy strategy
    ↓
strategy service 根据旧 strategy 表字段运行
    ↓
strategy service 自己控制订单队列、风控、退出逻辑
```

它的核心对象是：

```text
legacy strategy record
```

也就是类似：

```text
strategy_id
primary_symbol
strategy_template
instrument_type
data_timeframe
order_quantity
risk_limit_amount
exit_config
order_execution_queue
custom_config
```

## 2.2 V2 的本质

V2 的核心对象不是 legacy strategy，而是：

```text
Strategy Definition Package
```

完整结构是：

```text
strategy package
    ├── metadata
    ├── workflowConfig
    ├── universeSpec
    ├── dataSubscriptionSpec
    ├── signalGraph
    ├── riskSpec
    ├── eeSpec
    ├── orderSpec
    ├── tradePlan
    ├── runtimeBindings
    └── uiLayout
```

V2 的运行链路是：

```text
Strategy Studio 生成 Strategy Package
    ↓
strategy-spec-service validate / compile
    ↓
publish version
    ↓
create deployment
    ↓
strategy-spec-service runtime host 运行 compiled spec
    ↓
调用 market-data / risk / order / account
```

## 2.3 结论：V1/V2 不应该兼容到同一套部署流程

不推荐这样做：

```text
同一个 workflow 页面
    既能 deploy 到 strategy service
    又能 deploy 到 strategy-spec-service
```

这样会导致：

```text
1. 用户不知道当前 workflow 到底运行在哪里
2. 后端接口需要大量 if/else
3. V1 的 strategy_id 与 V2 的 package_id 混淆
4. PnL、订单、运行日志归因混乱
5. 未来期权策略无法保持清晰边界
```

推荐做法是：

```text
Legacy Strategy
    继续由 strategy service 维护和运行

SPEC V2 Package
    由 strategy-spec-service 维护和运行

二者在 UI 上统一入口展示，但运行链路彻底分开
```

---

# 3. 前端交互设计：双列表，但统一导航

## 3.1 顶层导航建议

当前策略列表仍然由 strategy service 维护，这是合理的。新增 V2 后，不要把 V2 强行塞进旧策略列表，而是增加一个新的 SPEC 列表。

建议导航结构：

```text
Strategies
    ├── Legacy Strategies
    ├── SPEC V2 Packages
    ├── Deployments
    └── Performance
```

或者在现有策略页面中增加 tabs：

```text
[ Legacy Strategies ] [ SPEC V2 Packages ] [ Deployments ] [ Performance ]
```

## 3.2 Legacy Strategies 列表

数据来源：

```text
strategy service
GET /strategies
```

展示：

```text
策略名称
primary symbol
runtime status
template
health
PnL
orders
risk status
```

操作：

```text
查看详情
启动/停止
编辑 legacy 配置
查看绩效
生成 SPEC V2 Package
```

重点是新增按钮：

```text
Generate SPEC V2 Package
```

这个按钮不是“迁移”，而是：

```text
基于旧策略配置重新生成一个 V2 package draft
```

## 3.3 SPEC V2 Packages 列表

数据来源：

```text
strategy-spec-service
GET /strategy-packages
```

展示字段：

```text
package name
asset_family: NON_OPTION / OPTION
schema_version: spec.v2
latest_draft_version
latest_published_version
compile_status
active_deployments
last_preview_run
PnL
created_at
updated_at
```

操作：

```text
Open Designer
Validate
Compile
Preview
Publish
Deploy Paper
View Deployments
View Performance
Archive
Clone
```

---

# 4. Strategy Studio：V1 与 V2 的兼容策略

## 4.1 不建议继续扩展 V1 workflow

V1 workflow 可以保留只读或维护模式：

```text
V1 Workflow:
    继续支持打开
    继续支持旧 preset 安装
    继续支持旧 deploy
    不再新增 Order SPEC / EE SPEC / Option SPEC
```

V2 才支持：

```text
Order SPEC
EE SPEC
Runtime Profile
Strategy Package Version
Deployment
Package-level performance
Option-ready schema
```

## 4.2 UI 上明确标识版本

每个 workflow/package 都必须有徽标：

```text
Legacy Workflow V1
SPEC Package V2
```

打开时顶部显示：

```text
This is a Legacy Workflow.
It deploys to legacy strategy service.

[Open Legacy Editor] [Generate SPEC V2 Package]
```

V2 打开时显示：

```text
This is a SPEC V2 Package.
It deploys to strategy-spec-service.

[Validate] [Compile] [Preview] [Publish] [Deploy]
```

## 4.3 V1 到 V2 的转换方式

提供转换器：

```http
POST /strategy-packages/import/legacy-strategy/{strategy_id}
POST /strategy-packages/import/legacy-workflow/{workflow_id}
```

转换后的对象是一个新的 draft package：

```text
legacy strategy
    ↓
new strategy package draft
```

不修改原 legacy strategy。

---

# 5. 是否可以全部迁移后废弃旧策略服务？

理论上可以，但第一阶段不建议直接这么做。

## 5.1 完全迁移的可行性

可以迁移的部分：

```text
1. candle strategy
2. DOM strategy
3. simple breakout strategy
4. fixed symbol futures strategy
5. fixed risk / fixed order quantity strategy
```

这些可以转为：

```text
SignalGraph + RuntimeSpecs + OrderSpec
```

例如旧 candle 策略：

```text
primary_symbol = MNQ
data_timeframe = 5m
strategy_template = candle_breakout
risk_limit_amount = 100
exit_config = trail_atr
```

可以生成：

```text
Strategy Package V2
    ├── universeSpec: MNQ FUT
    ├── dataSubscriptionSpec: MNQ 5m bars
    ├── signalGraph: CandleBreakoutNode
    ├── riskSpec: maxRiskPerTrade
    ├── orderSpec: market/limit/futures order policy
    └── eeSpec: legacy linear asset EE reference
```

## 5.2 难迁移的部分

难点在这里：

```text
1. 旧策略代码中隐含的运行状态
2. 旧策略直接调用 order queue
3. 旧策略内部自带 exit decision
4. 旧策略依赖 custom_config 中非结构化字段
5. DOM 策略依赖实时盘口状态
6. 某些策略可能直接写死 symbol / exchange / quantity
7. 旧策略绩效和订单归因不是 package/version/deployment 维度
```

## 5.3 全量迁移的风险

如果第一阶段就废弃旧服务，会出现：

```text
1. 旧策略运行中断风险
2. V2 runtime 尚未经过实盘验证
3. PnL 与 order linkage 可能不一致
4. 回滚困难
5. option 支持尚未完成，却已经重构主交易链路
```

所以我建议：

```text
第一阶段：
    保留旧 strategy service
    V2 独立运行

第二阶段：
    新策略默认使用 V2

第三阶段：
    旧策略逐个生成 V2 package，并灰度替换

第四阶段：
    legacy strategy service 降级为 compatibility runner 或废弃
```

---

# 6. 第一阶段后端总体架构

```text
strategy-spec-service
    ├── package API
    ├── version API
    ├── compiler
    ├── preview runner
    ├── deployment controller
    ├── passive runtime host
    ├── performance API
    └── event store

strategy service
    └── legacy strategies only

orders service
    ├── existing order execution
    └── add SPEC V2 attribution fields

account service
    └── Phase 1 only read order attribution / optional position_group skeleton

strategy studio frontend
    ├── Legacy Strategy list
    ├── SPEC V2 Package list
    ├── Package Designer
    ├── Deployment Detail
    └── Performance / PnL integration
```

---

# 7. 新建 strategy-spec-service 详细设计

## 7.1 服务职责

`strategy-spec-service` 第一阶段负责：

```text
1. 管理 strategy_packages
2. 管理 strategy_package_versions
3. validate / compile SPEC V2
4. preview run
5. publish version
6. create deployment
7. start / stop deployment
8. 记录 runtime events
9. 提供 deployment runtime summary
10. 提供 SPEC V2 performance summary
```

第一阶段不负责：

```text
1. 不直接支持 option live
2. 不直接支持 multi-leg order
3. 不直接替代旧 strategy service
4. 不执行真实 EE 平仓
```

## 7.2 服务目录结构

建议新增：

```text
src/strategy_spec_service/
    __init__.py
    application.py
    config.py
    api.py
    schemas.py
    repository.py

    compiler/
        __init__.py
        validator.py
        graph_validator.py
        binding_resolver.py
        capability_checker.py
        canonicalizer.py
        spec_hash.py
        compiler.py

    runtime/
        __init__.py
        deployment_controller.py
        runtime_host.py
        preview_runner.py
        signal_graph_runner.py
        subscription_manager.py
        event_store.py
        performance_service.py

    adapters/
        market_data_client.py
        orders_client.py
        strategy_legacy_client.py
        risk_client.py
        account_client.py

    templates/
        default_packages.py
        ai_preset_schema.py
```

## 7.3 application.py 约定

需要和其他服务保持一致：

```text
FastAPI app factory
health endpoint
readiness endpoint
structured logging
audit middleware
service registration
Redis client manager
MariaDB repository
startup/shutdown hooks
```

建议 endpoint：

```http
GET /health
GET /ready
GET /metrics
GET /service-info
```

`service-info` 返回：

```json
{
  "service": "strategy-spec-service",
  "version": "0.1.0",
  "schemaVersion": "spec.v2",
  "capabilities": {
    "packages": true,
    "compile": true,
    "preview": true,
    "deployments": true,
    "liveTrading": false,
    "optionLive": false
  }
}
```

---

# 8. 第一阶段数据库表结构

## 8.1 strategy_packages

代表可编辑策略包。

```sql
CREATE TABLE IF NOT EXISTS strategy_packages (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    package_key VARCHAR(128) NOT NULL UNIQUE,
    name VARCHAR(255) NOT NULL,
    description TEXT NULL,

    package_family VARCHAR(32) NOT NULL DEFAULT 'SPEC_V2',
    asset_family VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION',
    package_status VARCHAR(32) NOT NULL DEFAULT 'draft',

    source_kind VARCHAR(32) NOT NULL DEFAULT 'manual',
    legacy_strategy_id BIGINT NULL,
    legacy_workflow_id VARCHAR(128) NULL,

    current_draft_version_id BIGINT NULL,
    latest_published_version_id BIGINT NULL,

    tags JSON NULL,
    metadata_json JSON NULL,

    created_by VARCHAR(128) NULL,
    updated_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    deleted_at DATETIME(6) NULL,

    KEY idx_strategy_packages_status (package_status),
    KEY idx_strategy_packages_asset_family (asset_family),
    KEY idx_strategy_packages_legacy_strategy (legacy_strategy_id)
);
```

字段说明：

| 字段                            | 说明                                                       |
| ----------------------------- | -------------------------------------------------------- |
| `package_key`                 | 外部稳定 ID，例如 `pkg_spy_orb_001`                             |
| `asset_family`                | `NON_OPTION` / `OPTION`                                  |
| `source_kind`                 | `manual` / `ai_generated` / `legacy_import` / `template` |
| `legacy_strategy_id`          | 如果由旧策略生成，记录来源                                            |
| `current_draft_version_id`    | 当前草稿                                                     |
| `latest_published_version_id` | 最新发布版本                                                   |

---

## 8.2 strategy_package_versions

代表 package 的不可变版本。

```sql
CREATE TABLE IF NOT EXISTS strategy_package_versions (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    package_id BIGINT NOT NULL,

    version_no INT NOT NULL,
    version_label VARCHAR(64) NULL,
    version_state VARCHAR(32) NOT NULL DEFAULT 'draft',

    schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
    compiler_version VARCHAR(64) NULL,
    spec_hash CHAR(64) NULL,

    package_manifest_json JSON NOT NULL,
    normalized_spec_json JSON NULL,
    compile_diagnostics_json JSON NULL,
    validation_json JSON NULL,
    ui_layout_json JSON NULL,

    created_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
    compiled_at DATETIME(6) NULL,
    published_at DATETIME(6) NULL,

    CONSTRAINT fk_spv_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),

    UNIQUE KEY uk_spv_package_version (package_id, version_no),
    KEY idx_spv_state (version_state),
    KEY idx_spv_hash (spec_hash)
);
```

状态：

```text
draft
validated
compile_failed
compiled
published
archived
```

---

## 8.3 strategy_deployments

代表某个发布版本的运行实例。

```sql
CREATE TABLE IF NOT EXISTS strategy_deployments (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    deployment_key CHAR(36) NOT NULL UNIQUE,

    package_id BIGINT NOT NULL,
    version_id BIGINT NOT NULL,
    compiled_spec_hash CHAR(64) NOT NULL,

    environment VARCHAR(32) NOT NULL DEFAULT 'paper',
    runner_kind VARCHAR(32) NOT NULL DEFAULT 'spec_runtime',
    runtime_status VARCHAR(32) NOT NULL DEFAULT 'created',

    account_scope VARCHAR(128) NULL,
    broker_account VARCHAR(128) NULL,

    runtime_overrides_json JSON NULL,
    subscription_bindings_json JSON NULL,
    runtime_state_json JSON NULL,

    started_at DATETIME(6) NULL,
    stopped_at DATETIME(6) NULL,
    last_heartbeat_at DATETIME(6) NULL,
    error_message TEXT NULL,

    created_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),

    CONSTRAINT fk_sd_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),
    CONSTRAINT fk_sd_version
        FOREIGN KEY (version_id) REFERENCES strategy_package_versions(id),

    KEY idx_sd_status (runtime_status),
    KEY idx_sd_env (environment),
    KEY idx_sd_package (package_id)
);
```

第一阶段 environment 支持：

```text
preview
paper
```

`live` 字段可以保留，但第一阶段禁止启动 live：

```text
if environment == live:
    return 400 "Live SPEC runtime is disabled in Phase 1"
```

---

## 8.4 spec_runtime_events

统一记录编译、预览、部署、运行事件。

```sql
CREATE TABLE IF NOT EXISTS spec_runtime_events (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,

    package_id BIGINT NOT NULL,
    version_id BIGINT NULL,
    deployment_id BIGINT NULL,

    run_id CHAR(36) NULL,
    event_type VARCHAR(64) NOT NULL,
    event_name VARCHAR(128) NOT NULL,
    severity VARCHAR(16) NOT NULL DEFAULT 'info',

    node_id VARCHAR(128) NULL,
    correlation_id VARCHAR(128) NULL,

    order_id BIGINT NULL,
    position_group_id BIGINT NULL,

    payload_json JSON NULL,
    occurred_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),

    CONSTRAINT fk_sre_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),

    KEY idx_sre_package_time (package_id, occurred_at),
    KEY idx_sre_deployment_time (deployment_id, occurred_at),
    KEY idx_sre_run (run_id),
    KEY idx_sre_type (event_type, event_name)
);
```

事件类型：

```text
package.created
package.updated
version.validated
version.compile_started
version.compile_succeeded
version.compile_failed
version.published
preview.started
preview.node_completed
preview.signal_generated
preview.completed
deployment.created
deployment.started
deployment.heartbeat
deployment.stopped
deployment.failed
order.intent_created
order.submitted
order.filled
risk.checked
```

---

## 8.5 position_groups

第一阶段只建立骨架，用于未来期权与订单归因。

```sql
CREATE TABLE IF NOT EXISTS position_groups (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    group_key CHAR(36) NOT NULL UNIQUE,

    package_id BIGINT NOT NULL,
    version_id BIGINT NOT NULL,
    deployment_id BIGINT NOT NULL,

    asset_family VARCHAR(32) NOT NULL DEFAULT 'NON_OPTION',
    underlying_symbol VARCHAR(64) NULL,
    grouping_mode VARCHAR(32) NOT NULL DEFAULT 'STRATEGY_DEPLOYMENT',

    status VARCHAR(32) NOT NULL DEFAULT 'open',

    entry_order_id BIGINT NULL,
    exit_order_id BIGINT NULL,

    realized_pnl DECIMAL(24,8) NULL,
    unrealized_pnl DECIMAL(24,8) NULL,
    metadata_json JSON NULL,

    opened_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    closed_at DATETIME(6) NULL,
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),

    CONSTRAINT fk_pg_package
        FOREIGN KEY (package_id) REFERENCES strategy_packages(id),
    CONSTRAINT fk_pg_version
        FOREIGN KEY (version_id) REFERENCES strategy_package_versions(id),
    CONSTRAINT fk_pg_deployment
        FOREIGN KEY (deployment_id) REFERENCES strategy_deployments(id),

    KEY idx_pg_status (status),
    KEY idx_pg_underlying (underlying_symbol),
    KEY idx_pg_deployment (deployment_id)
);
```

第一阶段非期权可以不用强制创建 position group，但订单服务要能接收这个字段。

---

# 9. 订单服务第一阶段修改

## 9.1 目标

第一阶段订单服务不用支持期权 live，但必须支持 SPEC V2 归因。

也就是说，订单表需要知道：

```text
这个订单来自哪个 package
哪个 version
哪个 deployment
哪个 position_group
哪个 orderSpec
哪个 node
```

## 9.2 orders 表扩展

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

如果数据库迁移脚本不支持重复执行，需要用类似：

```sql
ALTER TABLE orders ADD COLUMN IF NOT EXISTS ...
```

或在 repository 中做 `ensure_spec_v2_columns()`。

## 9.3 OrderSubmissionRequest 增加字段

订单 API 请求增加：

```json
{
  "package_id": 101,
  "package_version_id": 202,
  "deployment_id": 303,
  "position_group_id": 404,
  "order_spec_id": "order_spec.default_entry",
  "signal_node_id": "entry_signal",
  "intent_type": "ENTRY",
  "intent_id": "intent_abc",
  "correlation_id": "corr_xyz",
  "pricing_policy": "direct_limit",
  "pricing_trace": {}
}
```

## 9.4 订单关联逻辑

第一阶段订单服务只需要做到：

```text
1. 接收 V2 metadata
2. 保存 V2 metadata
3. 查询订单时返回 V2 metadata
4. PnL Calendar 聚合时可按 package/deployment/position_group 过滤
5. 不改变 legacy strategy 的订单提交逻辑
```

不要在第一阶段让 orders service 主动解释完整 Order SPEC。Order SPEC 的解释器可以先放在 `strategy-spec-service` 中，生成标准 order intent 后再提交。

---

# 10. PnL Calendar 修改方案

## 10.1 当前问题

现在 PnL Calendar 多半是按：

```text
date
symbol
strategy
order
realized_pnl
```

聚合。

V2 需要支持：

```text
package
version
deployment
position_group
entry_order
exit_order
```

## 10.2 后端 API 扩展

在 PnL Calendar API 中增加 filters：

```http
GET /pnl-calendar?source=all
GET /pnl-calendar?source=legacy
GET /pnl-calendar?source=spec_v2
GET /pnl-calendar?package_id=101
GET /pnl-calendar?deployment_id=303
GET /pnl-calendar?position_group_id=404
```

返回记录增加字段：

```json
{
  "date": "2026-05-03",
  "source": "SPEC_V2",
  "packageId": 101,
  "packageName": "SPY ORB SPEC V2",
  "versionId": 202,
  "deploymentId": 303,
  "positionGroupId": 404,
  "underlyingSymbol": "SPY",
  "symbol": "SPY",
  "assetFamily": "OPTION",
  "entryOrderId": 9001,
  "exitOrderId": 9002,
  "realizedPnl": 125.5,
  "orderCount": 2
}
```

## 10.3 前端显示

PnL Calendar 侧边栏中增加：

```text
Source:
    All
    Legacy
    SPEC V2

Group by:
    Strategy / Package
    Symbol / Underlying
    Deployment
    Position Group
```

订单详情中增加：

```text
Open Order
Close Order
Package
Version
Deployment
Position Group
```

---

# 11. Strategy SPEC V2 schema 第一阶段定义

第一阶段需要先定好 schema，哪怕部分能力不执行。

## 11.1 顶层结构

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
  "tradePlan": {},
  "runtimeBindings": {},
  "uiLayout": {}
}
```

## 11.2 workflowConfig

```json
{
  "workflowConfig": {
    "assetFamily": "NON_OPTION",
    "runtimeMode": "PAPER",
    "timezone": "America/New_York",
    "stateful": true,
    "positionScope": "STRATEGY_DEPLOYMENT",
    "previewSupported": true,
    "backtestSupported": false,
    "liveTradingEnabled": false
  }
}
```

## 11.3 节点角色

节点必须区分：

```text
EXECUTION_NODE
CONFIG_NODE
RUNTIME_BINDING_NODE
```

示例：

```json
{
  "nodeId": "order_spec",
  "nodeType": "OrderSpecNode",
  "nodeRole": "CONFIG_NODE",
  "executionPhase": "COMPILE_TIME",
  "participatesInSignalGraph": false
}
```

执行节点：

```text
DataInputNode
FeatureNode
TransformNode
SignalNode
LLMNode
SelectorNode
```

配置节点：

```text
PackageMetadataNode
RuntimeProfileNode
SubscriptionSpecNode
RiskSpecNode
EESpecNode
OrderSpecNode
```

## 11.4 Edge 类型

```text
DATA_EDGE
CONFIG_EDGE
SPEC_EDGE
RUNTIME_EDGE
```

示例：

```json
{
  "from": "order_spec",
  "to": "trade_plan",
  "edgeType": "SPEC_EDGE"
}
```

## 11.5 Order SPEC 第一阶段

```json
{
  "orderSpec": {
    "id": "order_spec.default",
    "templates": {
      "entry": {
        "mode": "DIRECT_LIMIT",
        "limitFormula": "last",
        "fallback": "REJECT_IF_NO_PRICE"
      },
      "exit": {
        "mode": "DIRECT_LIMIT",
        "limitFormula": "last",
        "fallback": "REJECT_IF_NO_PRICE"
      }
    },
    "riskGuards": {
      "maxSlippagePct": 0.002,
      "rejectIfStaleQuoteSeconds": 10
    }
  }
}
```

第一阶段只需要支持：

```text
DIRECT_LIMIT
MARKET_DISABLED
REJECT_IF_NO_PRICE
```

期权用的 `MID_TO_WORST_WALK`、`PANIC_CLOSE_LIMIT` 先只定义 schema，不启用 live。

## 11.6 EE SPEC 第一阶段

```json
{
  "eeSpec": {
    "id": "ee_spec.default",
    "enabled": false,
    "scope": "STRATEGY_POSITION_GROUP",
    "templates": [],
    "phase1Behavior": "VALIDATE_ONLY"
  }
}
```

如果是 option package，可以允许配置模板，但编译时标记：

```json
{
  "warnings": [
    {
      "path": "runtimeSpecs.eeSpec",
      "message": "Option EE templates are validate-only in Phase 1."
    }
  ]
}
```

---

# 12. strategy-spec-service API 详细设计

## 12.1 Package APIs

### 创建 package

```http
POST /strategy-packages
```

请求：

```json
{
  "name": "SPY ORB SPEC",
  "description": "SPY opening range breakout",
  "assetFamily": "NON_OPTION",
  "sourceKind": "manual",
  "packageManifest": {}
}
```

响应：

```json
{
  "packageId": 101,
  "packageKey": "pkg_...",
  "draftVersionId": 201
}
```

### 列表

```http
GET /strategy-packages?asset_family=OPTION&status=draft
```

响应：

```json
{
  "items": [
    {
      "packageId": 101,
      "name": "SPY ORB SPEC",
      "assetFamily": "NON_OPTION",
      "packageStatus": "draft",
      "latestDraftVersionId": 201,
      "latestPublishedVersionId": null,
      "compileStatus": "not_compiled",
      "activeDeployments": 0,
      "updatedAt": "2026-05-03T10:00:00Z"
    }
  ]
}
```

---

## 12.2 Version APIs

### 保存草稿

```http
PUT /strategy-package-versions/{version_id}
```

请求：

```json
{
  "packageManifest": {},
  "uiLayout": {}
}
```

### 校验

```http
POST /strategy-package-versions/{version_id}/validate
```

响应：

```json
{
  "status": "VALID",
  "errors": [],
  "warnings": [
    {
      "path": "runtimeSpecs.eeSpec",
      "message": "EE SPEC is validate-only in Phase 1."
    }
  ]
}
```

### 编译

```http
POST /strategy-package-versions/{version_id}/compile
```

响应：

```json
{
  "status": "COMPILED",
  "specHash": "abc123",
  "normalizedSpec": {},
  "diagnostics": {
    "errors": [],
    "warnings": []
  }
}
```

### 发布

```http
POST /strategy-package-versions/{version_id}/publish
```

请求：

```json
{
  "changeNote": "First V2 package version"
}
```

---

## 12.3 Preview APIs

```http
POST /strategy-package-versions/{version_id}/preview-runs
```

请求：

```json
{
  "inputMode": "snapshot",
  "mockData": {},
  "runtimeOverrides": {}
}
```

响应：

```json
{
  "runId": "uuid",
  "status": "running"
}
```

查询：

```http
GET /preview-runs/{run_id}
GET /preview-runs/{run_id}/events
GET /preview-runs/{run_id}/artifacts
```

第一阶段 preview runner 可以只跑：

```text
DATA_MOCK
FEATURE
SIGNAL
TRADE_PLAN_PREVIEW
```

不跑：

```text
真实下单
真实 EE
真实 broker execution
```

---

## 12.4 Deployment APIs

```http
POST /strategy-package-versions/{version_id}/deployments
```

请求：

```json
{
  "environment": "paper",
  "accountScope": "default",
  "runtimeOverrides": {
    "liveTradingEnabled": false
  }
}
```

响应：

```json
{
  "deploymentId": 301,
  "deploymentKey": "uuid",
  "status": "created"
}
```

启动：

```http
POST /strategy-deployments/{deployment_id}/start
```

停止：

```http
POST /strategy-deployments/{deployment_id}/stop
```

运行摘要：

```http
GET /strategy-deployments/{deployment_id}/runtime-summary
```

响应：

```json
{
  "deploymentId": 301,
  "packageId": 101,
  "versionId": 201,
  "status": "running",
  "lastHeartbeatAt": "2026-05-03T10:00:00Z",
  "subscriptions": [],
  "lastSignal": null,
  "orders": [],
  "events": []
}
```

---

# 13. Strategy Studio 前端详细修改

## 13.1 新增 API client

新增：

```text
src/services/strategySpecApi.ts
```

包含：

```ts
listStrategyPackages()
createStrategyPackage()
getStrategyPackage()
updatePackageVersion()
validatePackageVersion()
compilePackageVersion()
publishPackageVersion()
createDeployment()
startDeployment()
stopDeployment()
getDeploymentRuntimeSummary()
getSpecPerformance()
importLegacyStrategyAsPackage()
generatePackageFromAIPreset()
```

## 13.2 新增页面结构

建议新增：

```text
src/pages/StrategySpecPage.tsx
```

或者在现有 `StrategyStudioPage.tsx` 中增加 mode：

```ts
type StudioMode = 'legacy_workflow' | 'spec_v2_package'
```

但从长期维护看，推荐拆出：

```text
StrategyStudioLegacyPage
StrategySpecPackagePage
```

## 13.3 SPEC V2 Package List

组件：

```text
src/features/strategy-spec/components/StrategyPackageList.tsx
```

列：

```text
Name
Asset Family
Status
Draft Version
Published Version
Compile Status
Deployments
PnL
Updated At
Actions
```

按钮：

```text
New Package
Generate with AI
Import Legacy Strategy
Open Designer
Compile
Publish
Deploy
Performance
```

## 13.4 Package Designer 布局

```text
┌────────────────────────────────────────────────────────────┐
│ Header: Package name | Draft v3 | Compile | Publish | Deploy│
├───────────────┬──────────────────────────────┬─────────────┤
│ Package Tree  │ Canvas                       │ Inspector   │
│               │                              │             │
│ Metadata      │ Data Source → Feature → Signal│ Node Config │
│ Workflow      │                              │             │
│ Universe      │ [Order Spec] [EE Spec]        │ Diagnostics │
│ Subscriptions │ [Runtime Profile]             │ Preview     │
│ Runtime Specs │                              │             │
├───────────────┴──────────────────────────────┴─────────────┤
│ Bottom Panel: Validate / Compile diagnostics / Preview logs │
└────────────────────────────────────────────────────────────┘
```

## 13.5 节点 UI

执行节点颜色：

```text
蓝色：Data / Feature / Signal
```

配置节点颜色：

```text
紫色：Risk / EE / Order / Runtime
```

Runtime 节点颜色：

```text
灰色：Deployment / Binding / Audit
```

节点上显示：

```text
EXEC
CONFIG
RUNTIME
```

避免用户误以为 EE/Order 会在 signal DAG 中顺序执行。

---

# 14. AI 生成 Preset 的 V2 设计

## 14.1 AI 生成输出不再是旧 workflow，而是 package manifest

AI 生成接口：

```http
POST /strategy-packages/ai-generate
```

请求：

```json
{
  "prompt": "生成一个 MNQ 5m ORB 策略",
  "assetFamily": "NON_OPTION",
  "targetSchemaVersion": "spec.v2"
}
```

响应：

```json
{
  "packageManifest": {},
  "explanation": {},
  "warnings": []
}
```

## 14.2 AI 生成后必须经过 validate / compile

不能直接保存为可运行策略。

流程：

```text
AI generate
    ↓
create draft package
    ↓
validate
    ↓
compile
    ↓
preview
    ↓
publish
```

## 14.3 Preset 表

建议新增：

```sql
CREATE TABLE IF NOT EXISTS strategy_package_presets (
    id BIGINT PRIMARY KEY AUTO_INCREMENT,
    preset_key VARCHAR(128) NOT NULL UNIQUE,
    name VARCHAR(255) NOT NULL,
    asset_family VARCHAR(32) NOT NULL,
    schema_version VARCHAR(32) NOT NULL DEFAULT 'spec.v2',
    preset_manifest_json JSON NOT NULL,
    created_by VARCHAR(128) NULL,
    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)
);
```

---

# 15. 旧策略重新生成 V2 Package 的设计

## 15.1 不做原地迁移

旧策略保留：

```text
legacy strategy_id = 123
```

生成新 package：

```text
strategy_package.legacy_strategy_id = 123
source_kind = legacy_import
```

## 15.2 Import API

```http
POST /strategy-packages/import/legacy-strategy/{strategy_id}
```

请求：

```json
{
  "mode": "draft",
  "targetSchemaVersion": "spec.v2",
  "conversionProfile": "best_effort"
}
```

响应：

```json
{
  "packageId": 101,
  "draftVersionId": 201,
  "conversionReport": {
    "status": "PARTIAL",
    "mappedFields": [
      "name",
      "primary_symbol",
      "data_timeframe",
      "order_quantity"
    ],
    "unmappedFields": [
      "custom_config.some_legacy_field"
    ],
    "warnings": [
      "Legacy exit_config converted to placeholder EE SPEC."
    ]
  }
}
```

## 15.3 旧代码策略如何迁移

对于以前直接代码实现的策略，有两种方式：

### 方案 A：封装为 LegacyCodeSignalNode

```json
{
  "nodeId": "legacy_signal",
  "nodeType": "LegacyCodeSignalNode",
  "config": {
    "strategyTemplate": "dom_momentum",
    "legacyModule": "src.strategy.templates.dom_momentum",
    "parameters": {}
  }
}
```

优点：

```text
迁移快
能复用旧代码
```

缺点：

```text
仍然带有旧逻辑黑盒
不是纯 SPEC
```

### 方案 B：重写为 V2 原生节点

例如：

```text
DOMDataNode
DOMImbalanceFeatureNode
MomentumSignalNode
```

优点：

```text
最干净
最符合 SPEC V2
```

缺点：

```text
成本高
```

建议：

```text
第一阶段使用方案 A 生成可运行壳
第二/三阶段逐步替换为方案 B
```

---

# 16. 原策略服务与新 SPEC 服务运行流程对比

## 16.1 Legacy strategy service 流程

```text
用户创建 strategy
    ↓
strategy 表保存 symbol / timeframe / risk / order 字段
    ↓
strategy service 加载 strategy
    ↓
策略代码订阅行情
    ↓
策略代码生成信号
    ↓
strategy order executor 构造订单
    ↓
risk / order service
    ↓
orders / positions / pnl
```

特点：

```text
策略服务很重
策略代码知道交易细节
订单流程由策略服务内部队列控制
难以支持 option 多合约结构
```

## 16.2 SPEC V2 流程

```text
用户创建 Strategy Package
    ↓
保存 package manifest
    ↓
validate / compile
    ↓
publish version
    ↓
create deployment
    ↓
strategy-spec-service runtime 加载 compiled spec
    ↓
dataSubscriptionSpec 订阅行情
    ↓
signalGraph 生成 Entry Signal
    ↓
tradePlan 合成 Order Intent
    ↓
risk service 检查
    ↓
order service 执行
    ↓
orders 带 package/deployment 归因
    ↓
performance 按 package/deployment/position_group 统计
```

特点：

```text
策略服务轻量
交易行为由 SPEC 定义
订单服务只执行标准 intent
未来支持 option 单腿/多腿更自然
```

---

# 17. 第一阶段是否运行真实交易？

这里要明确。

我建议第一阶段支持：

```text
Preview Run
Passive Paper Deployment
Signal-only Runtime
Order Intent Preview
```

谨慎支持：

```text
NON_OPTION paper order submission
```

不支持：

```text
OPTION live order
OPTION multi-leg order
EE live close
```

原因：

```text
第一阶段主要是打通 SPEC V2 基础设施
不应该把期权市场数据、期权定价、EE、订单追价一起做
```

如果你确实想第一阶段就运行非期权实盘/纸交易，可以限定：

```text
assetFamily = NON_OPTION
orderSpec.mode in [DIRECT_LIMIT, MARKET_DISABLED]
liveTradingEnabled = false by default
需要手动开启 paper only
```

---

# 18. strategy-spec-service 配置与容器

## 18.1 环境变量

新增：

```env
STRATEGY_SPEC_SERVICE_HOST=0.0.0.0
STRATEGY_SPEC_SERVICE_PORT=8098
STRATEGY_SPEC_SERVICE_NAME=strategy-spec-service

MARIADB_HOST=mariadb
MARIADB_PORT=3306
MARIADB_DATABASE=algo_trader
MARIADB_USER=algo
MARIADB_PASSWORD=...

REDIS_URL=redis://redis:6379/0

MARKET_DATA_SERVICE_URL=http://market-data:8000
ORDERS_SERVICE_URL=http://orders:8000
RISK_SERVICE_URL=http://risk:8000
ACCOUNT_SERVICE_URL=http://account:8000
STRATEGY_SERVICE_URL=http://strategy:8000

SPEC_V2_ENABLE_PREVIEW=true
SPEC_V2_ENABLE_PAPER_DEPLOYMENT=true
SPEC_V2_ENABLE_LIVE=false
SPEC_V2_ENABLE_OPTION_LIVE=false

SPEC_COMPILER_VERSION=0.1.0
SPEC_RUNTIME_HEARTBEAT_SECONDS=15
SPEC_RUNTIME_EVENT_RETENTION_DAYS=30

LOG_LEVEL=INFO
SERVICE_REGISTRY_ENABLED=true
```

## 18.2 docker-compose

新增服务：

```yaml
strategy-spec:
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
    - market-data
    - orders
    - risk
    - account
  healthcheck:
    test: ["CMD", "curl", "-f", "http://localhost:8098/health"]
    interval: 30s
    timeout: 5s
    retries: 3
```

## 18.3 服务注册

注册 metadata：

```json
{
  "name": "strategy-spec-service",
  "version": "0.1.0",
  "baseUrl": "http://strategy-spec:8098",
  "capabilities": [
    "strategy_packages",
    "spec_v2_compile",
    "preview_run",
    "paper_deployment",
    "runtime_events"
  ],
  "disabledCapabilities": [
    "option_live",
    "multi_leg_option"
  ]
}
```

---

# 19. 文档输出要求

第一阶段应该新增这些文档：

```text
docs/strategy-spec-service/README.md
docs/strategy-spec-service/SPEC_V2_SCHEMA.md
docs/strategy-spec-service/API.md
docs/strategy-spec-service/DB_SCHEMA.md
docs/strategy-spec-service/RUNTIME_FLOW.md
docs/strategy-spec-service/MIGRATION_FROM_LEGACY.md
docs/strategy-spec-service/ORDER_ATTRIBUTION.md
docs/strategy-studio/SPEC_V2_EDITOR.md
docs/strategy-studio/AI_PRESET_GENERATION.md
docs/ops/strategy-spec-service-deployment.md
```

每份文档核心内容：

| 文档                         | 内容                                             |
| -------------------------- | ---------------------------------------------- |
| `README.md`                | 服务定位、启动方式、依赖                                   |
| `SPEC_V2_SCHEMA.md`        | package manifest schema                        |
| `API.md`                   | package/version/compile/preview/deployment API |
| `DB_SCHEMA.md`             | 新表与字段说明                                        |
| `RUNTIME_FLOW.md`          | preview、deploy、runtime 流程                      |
| `MIGRATION_FROM_LEGACY.md` | legacy strategy → V2 package 转换                |
| `ORDER_ATTRIBUTION.md`     | 订单如何关联 package/deployment/group                |
| `SPEC_V2_EDITOR.md`        | 前端编辑器交互                                        |
| `AI_PRESET_GENERATION.md`  | AI 生成 preset 的输入输出约束                           |
| `deployment.md`            | Docker、env、health、logs、rollback                |

---

# 20. 第一阶段实施计划

## Phase 1A：数据层与服务骨架

目标：

```text
strategy-spec-service 可以启动、注册、访问数据库、返回健康状态
```

任务：

```text
1. 新增 strategy_spec_service 目录
2. 新增 application/config/api/repository/schemas
3. 新增数据库 migration
4. 新增 docker-compose 服务
5. 新增 health/ready/service-info
6. 接入统一日志、audit、service registry
```

验收：

```text
curl /health OK
curl /service-info OK
数据库表创建成功
服务出现在 service registry
```

---

## Phase 1B：Package / Version CRUD

目标：

```text
前端可以创建、保存、读取 SPEC V2 package
```

任务：

```text
1. 实现 strategy_packages CRUD
2. 实现 strategy_package_versions CRUD
3. 保存 package_manifest_json 和 ui_layout_json
4. 实现 list/filter/search
5. 实现 legacy import skeleton
```

验收：

```text
可以创建 package
可以保存草稿
可以查看版本
可以从 legacy strategy 生成 draft package
```

---

## Phase 1C：Compiler

目标：

```text
SPEC V2 package 可以 validate / compile
```

任务：

```text
1. schema validator
2. graph validator
3. config node validator
4. binding resolver
5. capability checker
6. canonicalizer
7. spec_hash
8. diagnostics 输出
```

验收：

```text
非法 package 返回 errors
合法 package 生成 normalized_spec_json
同一 package 生成稳定 spec_hash
```

---

## Phase 1D：Preview Runner

目标：

```text
可以在 Studio 中 preview signalGraph
```

任务：

```text
1. preview run API
2. runtime event 写入
3. mock data input
4. node output artifacts
5. tradePlan preview
6. 前端 preview panel
```

验收：

```text
用户点击 Preview
看到节点输出
看到 signal preview
看到 compile diagnostics
不产生真实订单
```

---

## Phase 1E：Deployment 壳

目标：

```text
可以 create/start/stop deployment，但默认 signal-only/passive
```

任务：

```text
1. strategy_deployments CRUD
2. deployment controller
3. runtime heartbeat
4. runtime summary
5. event timeline
6. subscription binding preview
```

验收：

```text
可以创建 paper deployment
可以 start/stop
可以看到 running/stopped 状态
可以看到 heartbeat
```

---

## Phase 1F：订单归因与 PnL Calendar

目标：

```text
V2 order attribution 和 PnL Calendar 兼容
```

任务：

```text
1. orders 表新增 package/deployment/group 字段
2. OrderSubmissionRequest 支持 metadata
3. order detail 返回 metadata
4. PnL Calendar 支持 source=spec_v2
5. 前端显示 package/deployment/group
```

验收：

```text
模拟 V2 order 能保存 package_id
PnL Calendar 能按 SPEC V2 过滤
订单详情能跳转到 package/deployment
```

---

## Phase 1G：前端 SPEC V2

目标：

```text
Strategy Studio 可以完整编辑 SPEC V2 package
```

任务：

```text
1. strategySpecApi.ts
2. StrategyPackageList
3. Package Designer
4. Config Node Inspector
5. Validate/Compile/Preview/Publish toolbar
6. Deployment Detail
7. SPEC V2 Performance Modal
8. Legacy Strategy → Generate V2 Package
```

验收：

```text
从 UI 创建 package
AI 生成 preset draft
编辑 config nodes
compile
preview
publish
deploy paper
查看 performance
```

---

# 21. 旧策略全量迁移路线

## 21.1 第一阶段：只生成，不替换

```text
Legacy Strategy
    ↓ Generate V2 Package
V2 Draft Package
```

不停止旧策略。

## 21.2 第二阶段：双跑对比

```text
Legacy Strategy live/paper
SPEC V2 passive/paper
```

比较：

```text
signal time
signal direction
intended order
PnL simulation
```

## 21.3 第三阶段：V2 接管新开仓

```text
Legacy Strategy stop opening new trades
SPEC V2 starts paper/live
```

## 21.4 第四阶段：Legacy 退役

前提：

```text
所有核心策略都有 V2 package
V2 order attribution 稳定
V2 performance 稳定
V2 runtime 可恢复
V2 risk/order 链路稳定
```

---

# 22. 最终建议

第一阶段的正确路线是：

```text
1. 不在旧 strategy service 上继续硬壳化。
2. 新建 strategy-spec-service。
3. Strategy Studio 明确区分 Legacy 与 SPEC V2。
4. V1 workflow 不再扩展 Order/EE/Option。
5. V2 package 才支持 Order SPEC、EE SPEC、Runtime Profile。
6. 旧策略不做原地迁移，只支持重新生成 V2 package。
7. orders service 第一阶段只做归因字段扩展，不急着做期权执行。
8. PnL Calendar 第一阶段就兼容 package/deployment/position_group。
9. 第一阶段运行能力以 preview、passive paper、signal-only 为主。
10. 等 V2 稳定后，再逐步迁移旧代码策略。
```

一句话总结：

> **第一阶段要建立“新策略定义与运行底座”，不是把旧策略服务改造成万能运行器；V1 和 V2 在 UI 上可并列展示，但后端部署链路必须分开，旧策略通过重新生成 V2 Package 的方式逐步迁移。**
