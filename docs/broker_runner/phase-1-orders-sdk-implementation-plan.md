# Phase 1 最终实施方案：Orders 通用字段硬切换与 Broker SDK

> 阶段状态：`ACCEPTED`
> 生成时间：`2026-07-15T01:27:30Z`  
> 当前分支：`alpaca_adapter`  
> 代码基线：`main@dc52e23f171ce51013426e818aa79763087f5788`  
> 前置阶段：Phase 0 已于 `2026-07-15T01:27:30Z` 验收通过  
> 约束：未收到明确的“批准 Phase 1 开发，并确认第 16 节审核结论”前，不修改 Phase 1 生产源码、不执行数据库 reset、不构建或发布 SDK

## 1. 阶段目标

Phase 1 只解决两个基础问题：

1. 将 Orders 领域中与 IBKR 绑定的持久化、DTO、API 和事件字段硬切换为 adapter 通用字段。
2. 把 adapter 与核心系统之间的最小稳定协议抽成可独立构建的 Broker SDK，供后续统一 adapters 开源仓库中的 IBKR Paper、Alpaca Paper 及其他 adapter 使用。

本阶段不接入 Alpaca、不迁移 IBKR 到外部仓库、不增加 adapter profile、运行时切换、顶部栏 UI 或 Public 安装选项。现有 Sim/IBKR 的业务行为必须保持一致；唯一有意的破坏性变化是删除订单历史以及移除旧字段和旧 API。

已验收的产品边界继续有效：Alpaca V1 只支持美股/ETF，不承诺 futures。后续要支持 futures，必须选择确实提供 futures API 的 adapter，不能在 Alpaca capability 中虚报。

## 2. 为什么 Phase 1 不能拆成长期双轨

用户已明确“不需要兼容和迁移历史数据”。因此不采用双写、旧字段 alias、数据库 view、旧 JSON key 或逐条 backfill。若让旧、新订单模型长期并存，反而会让 reconcile、取消、成交去重和前端标识出现两套权威来源。

实施仍按小步骤推进，但最终切换必须在同一维护窗口完成：

```mermaid
flowchart LR
    A["先增加独立 SDK 与维护窗口能力"] --> B["在隔离库演练 reset"]
    B --> C["一次性切换 schema + 后端 + 前端"]
    C --> D["Sim/IBKR 合约回归"]
    D --> E["人工验收"]
```

SDK/维护控制可以先完成和测试；schema、服务和前端不能以半兼容状态部署。

## 3. 当前代码审计结论

### 3.1 数据库

`data/algo_trader.sql` 与 `public/algo_trader.sql` 当前一致包含：

- `orders.ib_order_id VARCHAR(191)`，全局唯一。
- `orders.ib_perm_id VARCHAR(191)`，全局唯一。
- `orders.ib_open_close VARCHAR(16)`。
- `order_fills.exec_id VARCHAR(191)`，全局唯一。

关联清理边界：

- `order_fills.order_id -> orders.id ON DELETE CASCADE`。
- `news_trade_execution.order_id -> orders.id ON DELETE SET NULL`。
- `position_groups.entry_order_id/exit_order_id` 与 `spec_runtime_events.order_id` 没有数据库 FK，reset 必须显式置空，不能留下悬空业务引用。

MariaDB DDL 会隐式提交，所以旧设计中“单事务完成全部 DDL”的表述不可作为实现保证。最终 reset 必须是停止写入后的、可重复检查的分步状态机；任何一步失败均保持服务关闭并输出恢复指令。

### 3.2 代码扩散面

本次 `rg` 审计发现 40 个文件包含 `ib_order_id/ib_perm_id/ib_open_close/IBOpenClose`，另有 7 个 Orders/SQL 文件包含需要 adapter scope 的 `exec_id/execId`。主要扩散包括：

- `OrderRecord`、`OrderFillRecord`、repository 查询/唯一冲突释放及运行时 `ALTER TABLE`。
- Orders submit、sync、reconcile、cancel、modify stop、fill reassignment、通知与日志。
- `TradeUpdate`、`OrderResult`、三个订单 request DTO、Sim/IBKR mapping。
- 主 API、Orders API、Audit/Risk/Strategy/Strategy Spec 调用方。
- 前端 Orders API、WebSocket 标识合并、订单详情和策略/监控视图。

当前 `OrderResult.order_id` 是 `int`，三个 request DTO 的 `order_id` 是 `int | None`，stop modify 路径仍会把 native ID 强转为整数；这些位置会阻断 Alpaca UUID，必须在本阶段一起消除。

### 3.3 已可复用的能力

- Broker Runner 已提供 `GET /broker/manifest` 与 `BrokerRunnerClient.get_manifest()`。
- Orders Service 已有 manifest cache，可在创建订单前取得 active adapter identity。
- `orders.id`、`client_order_id`、`command_id` 已经是通用标识，不需要重命名。
- Phase 0 已固定 Sim/IBKR manifest、capabilities、订单事件顺序和 watchdog restart HTTP 合约。

## 4. 冻结后的目标数据模型

### 4.1 `orders`

删除：

```sql
ib_order_id
ib_perm_id
ib_open_close
uq_orders_ib_order_id
uq_orders_ib_perm_id
```

增加：

```sql
adapter_id VARCHAR(64) NOT NULL,
adapter_order_id VARCHAR(191) NULL,
adapter_order_ref VARCHAR(191) NULL,
adapter_metadata JSON NOT NULL,
UNIQUE KEY uq_orders_adapter_order (adapter_id, adapter_order_id),
UNIQUE KEY uq_orders_adapter_ref (adapter_id, adapter_order_ref),
KEY idx_orders_adapter_created (adapter_id, created_at, id)
```

语义：

- `orders.id` 仍是内部 `BIGINT` 主键。
- `adapter_id` 是该订单生命周期不可变的执行命名空间。Phase 1 使用 active manifest 的 `adapter_id`（`sim`/`ibkr_paper`）；Phase 2 引入 profile 后，该值必须是唯一 profile identity，不能跨 profile 猜测。
- `adapter_order_id` 是不透明字符串，数字文本和 UUID 同等处理，禁止 `int()`、hash 或截断。
- `adapter_order_ref` 是可索引的第二稳定标识；IB 使用 `permId`，没有此概念的 adapter 写 `NULL`。
- `position_effect` 表达通用 OPEN/CLOSE 语义；IB native `openClose` 只允许进入 metadata。

创建订单前，Orders Service 必须从 Broker Runner manifest 取得 `adapter_id`。manifest 不可达、缺失或为空时下单 fail-closed，不写入 `adapter_id='unknown'`，也不回退到 Sim。

### 4.2 `order_fills`

删除 `exec_id` 与 `uq_order_fills_exec`，增加：

```sql
adapter_id VARCHAR(64) NOT NULL,
adapter_execution_id VARCHAR(191) NOT NULL,
adapter_metadata JSON NOT NULL,
UNIQUE KEY uq_order_fills_adapter_exec (adapter_id, adapter_execution_id),
KEY idx_order_fills_order_id (order_id)
```

所有 fill lookup、dedupe、move/reassignment cache 都以 `(adapter_id, adapter_execution_id)` 为 key。不能只改数据库索引而继续在内存中按裸 execution ID 去重。

### 4.3 metadata 规范

Orders 与 fills 共用 SDK 中的 envelope validator：

```json
{
  "schemaVersion": 1,
  "native": {},
  "diagnostics": {},
  "extensions": {}
}
```

规则固定为：

- 顶层只允许 `schemaVersion/native/diagnostics/extensions`。
- `schemaVersion` 是正整数；序列化后的 UTF-8 JSON 最大 65,536 bytes。
- key 递归大小写归一后命中 `apiKey/apiSecret/secret/password/authorization/accessToken/refreshToken/sessionToken/privateKey` 即拒绝。
- 只接受 JSON scalar/list/object；拒绝 bytes、datetime 和自定义对象，调用方必须先规范化。
- repository insert 必须显式写入最小 envelope，不能依赖 MariaDB JSON default。
- 普通 API 只返回后端 allowlist 投影；前端不得解析 `native` 决定业务语义。
- 现有 `raw_payload` 保留用于既有通用审计，不替代 `adapter_metadata`，也不得被当作 adapter identity 来源。

## 5. Broker SDK 1.0 合约

### 5.1 包与源码布局

新增独立、可直接迁出仓库的 package：

```text
packages/broker-sdk/
  pyproject.toml
  README.md
  src/algo_trader_broker_sdk/
    __init__.py
    adapter.py
    capabilities.py
    dto.py
    errors.py
    metadata.py
    serialization.py
    contract_testing.py
  tests/
```

- distribution：`algo-trader-broker-sdk`。
- import package：`algo_trader_broker_sdk`。
- 首个稳定协议版本：SDK package `1.0.0`、`protocol_version="1.0"`。
- Python：`>=3.11`；运行时不依赖 core 的 `src.*` 模块。
- SDK 不包含 IB contract builder、IB error 或任何 broker vendor SDK。

`packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/adapter.py`、`dto.py`、`errors.py` 与 `packages/ati-shared-sdk/src/ati_shared_sdk/common/trade_update.py` 改为从新 package 明确 re-export，作为 core 内部 import-path 过渡；只兼容模块导入路径，不提供旧 `ib_*` 字段 property、constructor 参数或 JSON alias。

因为本地容器挂载源码，不依赖重新 build 才能看到 SDK 修改：运行脚本与 compose 的 `PYTHONPATH` 增加 `/app/packages/broker-sdk/src`；发布镜像的相关 Dockerfile 同时 `COPY` 并安装/包含该 package。不得只修改开发机环境而遗漏镜像构建。

### 5.2 核心 DTO

```python
@dataclass(slots=True, frozen=True)
class BrokerAdapterManifest:
    adapter_id: str
    display_name: str
    adapter_version: str
    protocol_version: str
    environment: Literal["SIMULATED", "PAPER", "LIVE"]
    capabilities: BrokerCapabilities

@dataclass(slots=True)
class OrderResult:
    adapter_id: str
    adapter_order_id: str
    adapter_order_ref: str | None
    adapter_metadata: Mapping[str, JSONValue]
    status: str
    filled: float
    remaining: float
    avg_fill_price: float | None
    contract: Mapping[str, JSONValue]

@dataclass(slots=True)
class TradeUpdate:
    adapter_id: str
    adapter_order_id: str | None
    adapter_order_ref: str | None = None
    adapter_execution_id: str | None = None
    adapter_metadata: Mapping[str, JSONValue] | None = None
    # existing normalized status/fill/commission/time fields remain
```

三个下单 request DTO：

- 原 native `order_id` 改为 `adapter_order_id: str | None`。
- 原 `open_close` 改为通用 `position_effect: Literal["OPEN", "CLOSE"] | None`。
- 增加受 validator 限制的 `adapter_parameters`，只供 adapter-native 下单参数；通用风控字段不得放入其中。
- IB adapter 边界内再把 `position_effect` 映射为 IB `openClose`，把字符串数字 order ID 转为 IB SDK 所需整数；该转换不得泄漏回共享 DTO。

Runner 收到 adapter 返回结果或事件时校验 `adapter_id == active manifest.adapter_id`；不一致即拒绝事件、记录结构化错误，不能改写成 active ID。

### 5.3 capability 默认值

所有 capability boolean 默认 `False`，尤其将当前 `supports_futures=True` 改为安全默认 `False`；Sim 与 IBKR manifest 显式声明现有支持项，Phase 0 golden 行为保持不变。协议新增字段只能以安全默认进入 minor version；修改字段语义、删除/重命名字段必须提升 protocol major。

## 6. API、事件与前端硬切换

### 6.1 API JSON

统一输出/输入 camelCase 投影：

- `adapterId`
- `adapterOrderId`
- `adapterOrderRef`
- `adapterMetadata`（安全投影）
- `adapterExecutionId`（fill/event 适用）

内部 Python/数据库使用 snake_case。

取消和修改请求允许三种互斥定位方式：

1. 内部 `id`；
2. `clientOrderId`；
3. `adapterId + adapterOrderId`。

只传 `adapterOrderId`、混合多种定位方式、或 adapter 与订单记录不一致均返回可解释的 4xx 业务校验错误。主 API 与 Orders Service 使用同一 Pydantic 规则。

### 6.2 事件与通知

- Redis/WebSocket order payload 同步改名，不发送旧 key。
- `orders.ib_rejected` 改为 `orders.adapter_rejected`。
- 日志字段改为 `orders.adapter_id/orders.adapter_order_id/orders.adapter_order_ref/orders.adapter_execution_id`。
- reconcile 顺序固定为同 adapter namespace 内：`adapter_order_id -> adapter_order_ref -> client_order_id`；禁止跨 adapter 猜测。

### 6.3 前端

- `OrderRecordPayload`、`OrderItem`、Realtime identifier resolver、详情/监控/策略视图改用新字段。
- 展示 adapter label 与通用标识；不显示 `IBOpenClose`，关闭/开仓标签只使用后端 `positionEffect`/安全摘要。
- 前端不增加排序、轮询或 adapter 业务判断。
- API 破坏性切换后不保留旧字段 fallback。

## 7. 破坏性 reset 工具

新增：

```text
scripts/maintenance/reset_order_adapter_schema.py
```

唯一允许执行的确认形式：

```bash
conda run -n py311 python scripts/maintenance/reset_order_adapter_schema.py \
  --confirm-delete-order-history \
  --expected-database <database-name>
```

工具规则：

1. 默认 dry-run；缺少完整确认 flag 或数据库名不匹配立即退出，且不执行 DML/DDL。
2. 拒绝连接 database name 为空、系统库，或未能读取当前 schema/version 的连接。
3. 先验证 watchdog 维护租约、无运行策略、broker/local 均无挂单、broker/Account 均无持仓；任一依赖不可达即 fail-closed。
4. 获取 MariaDB named lock，生成唯一 `reset_run_id`，把每一步及 UTC 时间写入本地审计日志；不得打印 DSN secret。
5. 先清理数据引用：`news_trade_execution.order_id`、`position_groups.entry_order_id/exit_order_id`、`spec_runtime_events.order_id` 置空，删除 fills 与 orders。
6. 再按可检测步骤 drop old indexes/columns、add new columns/indexes、调整 fills。每步先查 `INFORMATION_SCHEMA`，已在目标状态则标记 skipped；遇到不符合预期的中间状态停止。
7. 运行 schema invariant 与空表检查，只有全部通过才释放维护状态进入恢复流程。
8. 工具不会 backfill、复制旧 ID、创建 legacy view，也不会从应用 startup 自动调用。

reset 可重入只表示能从已知 DDL checkpoint 继续，不表示保留旧订单数据。MariaDB DDL 非原子，失败后禁止自动启动服务。

## 8. Watchdog 维护窗口前置能力

现有通用 watchdog 只有 restart action，无法安全地让破坏性 DDL 期间持续停止业务写入；直接 Docker 操作又违反项目边界。因此 Phase 1 必须先为 `tools/service_watchdog.py` 增加受限维护租约：

```text
POST /watchdog/actions/maintenance/acquire
POST /watchdog/actions/maintenance/release
GET  /watchdog/actions/maintenance/status
```

固定行为：

- 请求只接受 `reason/reset_run_id/services/ttl_seconds`；services 必须属于 watchdog allowlist。
- Phase 1 固定维护集合为 `strategy,strategy-spec,risk,account,orders,broker-runner`。
- acquire/release/status 都要求独立的 `SERVICE_WATCHDOG_MAINTENANCE_TOKEN`，使用常量时间比较；token 只从环境读取，不进入请求日志、状态文件或审计 payload。
- acquire 先停止上游下单源，再停止 broker-runner 与 orders，并在租约期间抑制这些服务的自动恢复。
- 状态复用 `SERVICE_WATCHDOG_STATE_PATH` 的持久化文件并改为临时文件 + `os.replace` 原子写；watchdog 重启后仍能恢复未过期租约，不能只放进程内存。
- TTL 到期不自动启动服务，只将状态改为 `expired_requires_operator`，避免 schema 半切换时复活旧进程。
- release 只有在 reset 工具提交 schema verification token 后才按 `broker-runner -> orders -> account/risk -> strategy-spec -> strategy` 顺序恢复；失败即停在明确步骤，不做第二控制 fallback。
- 所有动作写审计与通知；不得把 Docker/container metadata 暴露给主程序或脚本。

这是一项 Phase 1 新增范围，原因是现有 restart-only API 不足以安全部署硬切换。实现前需要在本方案审核中明确批准。

## 9. 实施工作包与顺序

### P1-A：协议冻结与 SDK（可先行，不改变交易行为）

1. 建立 `packages/broker-sdk`、1.0 DTO/protocol/errors/metadata validator/contract test kit。
2. 增加 manifest `protocol_version`，capability 默认 false，Sim/IB 显式声明。
3. 设置 core re-export、运行时 `PYTHONPATH` 与镜像构建输入。
4. 先让现有 Sim/IB contract tests 在新 SDK 下通过；此时不改数据库。

### P1-B：维护租约与 reset 演练（可与 A 并行开发）

1. 实现 watchdog maintenance acquire/status/release 及其持久化、TTL、allowlist、审计测试。
2. 实现 reset dry-run、schema state machine、invariant checker。
3. 在一次性 MariaDB 测试库用“旧 schema + fixture 数据 + 悬空引用风险”完整演练，并再次在已完成的新 schema 上运行，验证可检测重入。

### P1-C：Orders/服务硬切换（A 的 DTO 冻结后开始）

1. 修改两份初始化 SQL、models、repository 与 fill cache key。
2. 移除 repository 对 `ib_open_close` 的运行时自动加列；新增 schema 不匹配时 readiness fail-closed，不由 repository 自动做破坏性 DDL。
3. 修改 Orders submit/cancel/modify/sync/reconcile/fill/notification 全链路。
4. 修改 Audit/Risk/Strategy/Strategy Spec 与 legacy IB client 边界映射。
5. 修改主 API、前端 types/view/realtime；不保留旧 key。

### P1-D：集成与验收（必须串行）

1. 在干净库验证初始化 SQL；在旧结构隔离库验证 reset 后 schema 与干净库完全一致。
2. 运行 Sim/IB 数字 native ID、UUID contract fake、取消、修改、成交、重复成交和 reconnect/reconcile 场景。
3. 运行后端/前端回归、静态扫描和 SDK clean-environment wheel test。
4. 输出实施偏差、测试证据、部署演练记录，等待 Phase 1 人工验收；未验收不进入 Phase 2。

## 10. 并行与不并行流程

允许并行：

- P1-A SDK 与 P1-B watchdog/reset 工具在本方案冻结后可并行开发。
- P1-C 中后端调用方清单与前端类型修改可在 DTO/API schema 冻结后并行。

禁止并行：

- schema 字段定义、metadata schema、API identifier 规则由一个变更集先冻结，不能多人各自定义。
- 数据库 reset、服务/前端硬切换和最终全链路测试必须串行。
- 不能一边运行 reset，一边启动任何会写 Orders 的服务。
- 不能在 Phase 1 同时接入 Alpaca 或迁移 IB 仓库；这会把“基础协议 bug”和“新 adapter bug”混在一起。

## 11. 文件级修改范围

### 11.1 新增

```text
packages/broker-sdk/**
scripts/maintenance/reset_order_adapter_schema.py
tests/broker_sdk/**
tests/maintenance/test_reset_order_adapter_schema.py
docs/broker_runner/phase-1-deployment-runbook.md
docs/broker_runner/phase-1-verification-report.md   # 开发完成后生成
```

### 11.2 必改核心文件/目录

```text
data/algo_trader.sql
public/algo_trader.sql
packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/{__init__,adapter,dto,errors,client}.py
packages/ati-shared-sdk/src/ati_shared_sdk/common/trade_update.py
src/broker_runner/**
src/broker_adapters/sim/**
src/broker_adapters/ibkr_paper/**
src/ib/client.py
src/orders/{models,repository,service,display_semantics,resources}.py
src/orders/routes/orders.py
src/server/{orders}.py
src/server/routes/orders.py
src/audit_service/api.py
src/risk_service/service.py
src/strategy/orders_client.py
src/strategy_spec_service/{repository,service}.py
tools/service_watchdog.py
scripts/run/backend.sh
docker/Dockerfile*
docker/docker-compose*.yml
public/docker-compose.yml
frontend/src/services/{ordersApi,ordersRealtime,pnlCalendarApi,strategyApi}.ts
frontend/src/components/modals/OrderDetailModal.tsx
frontend/src/features/dashboard/components/MarketMonitorPanel.tsx
frontend/src/features/strategies/components/StrategyDetailPanel.tsx
frontend/src/pages/MobileMonitorPage.tsx
frontend/src/utils/orderLabels.ts
frontend/src/i18n/locales/{en,zh}.json
docs/specification.md
```

仅在实际 import/build 检查证明需要时修改具体 Dockerfile；不得用修改所有镜像掩盖依赖边界问题。实施前再次执行 `rg`，若生产文件超出上述范围，必须先更新本方案 change list 并重新审核。

### 11.3 测试重命名/扩展

当前命中旧字段的测试包括：

```text
tests/audit_service/test_orders_sync_reconcile.py
tests/orders/test_fill_reassignment_guards.py
tests/orders/test_ib_order_id_reuse.py
tests/orders/test_manual_sync_background.py
tests/orders/test_merge_reassigned_trade_metrics.py
tests/orders/test_order_display_semantics.py
tests/orders/test_status_event_dedupe.py
tests/orders/test_submit_order_idempotency.py
tests/orders/test_sync_backfill_lookback.py
tests/orders/test_trade_attribution.py
tests/strategy_spec_service/test_runtime_risk_gate.py
tests/test_ib_client_order_submit_ack.py
```

它们必须改成 adapter namespace 语义，并保留原有冲突释放、fill reassignment 和 attribution 安全断言，不能只做机械字段替换。

## 12. 验证方法

### 12.1 自动测试

至少执行：

```bash
conda run -n py311 pytest tests/broker_sdk tests/broker_runner tests/maintenance -q
conda run -n py311 pytest tests/orders tests/audit_service -q
conda run -n py311 pytest \
  tests/test_account_service_refresh_budget.py \
  tests/test_market_data_contract_resolution.py \
  tests/test_service_watchdog_modes.py \
  tests/test_server_routes_services_notifications.py \
  tests/strategy_spec_service/test_runtime_risk_gate.py \
  tests/test_ib_client_order_submit_ack.py -q
conda run -n py311 python -m compileall -q packages/broker-sdk/src src
./scripts/run/frontend.sh check
```

若 focused suites 全部通过，再运行全量 `conda run -n py311 pytest`；全量失败必须区分本阶段回归与基线/环境问题，并提供可复现证据，不能以“无关”口头跳过。

### 12.2 Schema invariants

- `orders`/`order_fills` 无旧 column/index。
- 新旧初始化 SQL 中相关 table 定义一致。
- reset 后结构与全新安装结构一致。
- 不同 adapter 可使用相同 native order/execution ID；同 adapter 重复被唯一约束拒绝。
- metadata `schemaVersion/size/type/secret denylist` 全覆盖。
- reset 缺确认、数据库名不符、维护租约缺失、运行策略/挂单/持仓存在、依赖不可达时均为零写入失败。

### 12.3 Contract scenarios

- Sim 数字文本 ID：submit/query/cancel/fill/reconcile。
- IB 数字文本 ID 与 `permId`：冲突释放、重连、completed order、fill reassignment。
- UUID fake adapter：submit/query/cancel/modify，不出现整数转换。
- 事件 adapter ID 与 active manifest 不一致：拒绝且可审计。
- 相同 ID 跨 adapter：不串单、不串 fill、不串 notification dedupe。
- `position_effect` 与 IB native openClose mapping 双向边界测试；core 不读取 metadata 决定该语义。

### 12.4 静态扫描

在共享 DTO、Orders、server API 和前端执行零命中检查：

```bash
rg -n "ib_order_id|ib_perm_id|ib_open_close|IBOpenClose" \
  packages/ati-shared-sdk/src/ati_shared_sdk/common src/orders src/server frontend/src data/algo_trader.sql public/algo_trader.sql
```

允许 IB adapter/legacy IB client 内部出现 vendor 原生命名，但它们离开 adapter 边界的 DTO/JSON/log key 必须是通用字段。另执行 `git diff --check` 和 secret scan。

### 12.5 SDK artifact

- 构建 sdist + wheel。
- 在全新临时 venv 安装 wheel，只导入 `algo_trader_broker_sdk`，不得依赖仓库 `src`。
- 用 SDK contract test kit 对 Sim 与 IBKR adapter 执行相同测试。
- manifest protocol major 不兼容时 Runner not-ready，禁止 fallback。

## 13. 部署/运行说明

开发完成时必须新增 `phase-1-deployment-runbook.md`，包含以下固定流程。

### 13.1 部署前

1. 选择维护窗口；确认用户接受订单历史永久删除。
2. 保存 schema-only dump 和可选全库安全备份。备份只用于整体人工恢复，不用于本阶段数据迁移。
3. 部署同一 release 的 SDK、后端、前端、watchdog 代码，但尚不启动使用新 schema 的服务。
4. 调用主程序策略停止 API，确认传统策略和 Spec deployments 全部停止。
5. 通过 `SERVICE_WATCHDOG_URL` 获取 Phase 1 维护租约；禁止直接 Docker CLI/API。

### 13.2 reset 与启动

1. 运行 reset 工具 dry-run，保存 `reset_run_id` 和预检报告。
2. 带完整确认参数执行 reset。
3. 对照 `INFORMATION_SCHEMA` 和初始化 SQL 校验 schema token。
4. watchdog release 按依赖顺序恢复服务。
5. 验证 `broker-runner :8115`、`orders :8101`、`account :8100`、`risk :8103`、`strategy :8104` health/ready。
6. 先用 Sim 做一笔最小 paper/sim 下单、取消及成交事件验证；再按配置验证 IBKR Paper。人工确认前不恢复策略自动运行。

### 13.3 非滚动发布

本阶段 API 与 schema 破坏性变化不能滚动部署。旧 Orders 进程不能连接新 schema，新进程也不能连接旧 schema。任一步失败时保持维护租约并停止，不允许 fallback 到旧字段或 Sim。

## 14. 回滚与失败恢复

代码回滚不能保留 Phase 1 之后产生的订单：

1. 获取/保持 watchdog 维护租约，停止写入。
2. 回退到 Phase 0 release。
3. 用 Phase 0 初始化 SQL 重建 Orders/fills 结构；清空 Phase 1 期间的订单域数据。
4. 如确实需要旧历史，只能整体恢复部署前备份，由人工确认恢复点。
5. 通过 watchdog 恢复并重新执行 Phase 0 contract tests。

禁止写反向字段迁移脚本，也不把新字段偷偷映射回 `ib_*`。如果 DDL 中途失败，按 reset state/checkpoint 修复到完整新 schema，或整体恢复备份；不能让服务在混合 schema 上运行。

## 15. 阶段完成条件

全部满足才可请求 Phase 1 验收：

- SDK `1.0.0` wheel 可独立安装，protocol `1.0` contract tests 通过。
- Sim/IB manifest 的既有能力不回退，所有 capability 均显式声明。
- Orders/fills schema、Python model、API、WebSocket 和前端没有旧字段或 alias。
- UUID native order ID 全链路无整数转换。
- adapter-scoped order/fill lookup、唯一约束、cache 与 notification 去重验证通过。
- reset 在隔离旧库和全新安装两条路径得到一致 schema。
- watchdog 维护租约能阻止服务自动复活，失败保持 fail-closed。
- focused、全量后端测试及前端 check 有完整证据。
- 部署 runbook、验证报告、`docs/specification.md` 已同步。
- Phase 1 实施偏差已单独列出并经人工接受。

## 16. 本阶段人工审核结论

批准 Phase 1 前，需要同时确认以下 9 项：

1. 接受删除全部历史订单、成交以及相关订单引用，不做迁移或兼容。
2. 接受旧数据库字段、API key、WebSocket key、Python property/constructor 立即失效。
3. 接受 `order_fills.exec_id` 同阶段改为 adapter-scoped `adapter_execution_id`。
4. 接受 `adapter_id` 为订单生命周期不可变命名空间，创建时 manifest 不可达则拒绝下单。
5. 接受 `ib_open_close` 不设通用一对一列，通用语义只使用 `position_effect`。
6. 接受独立 SDK package `1.0.0` 与 protocol `1.0`，core 只保留 import-path re-export，不保留字段 alias。
7. 接受新增 watchdog 维护租约作为破坏性 reset 的唯一容器维护控制路径。
8. 接受 Phase 1 非滚动部署；失败时保持服务停止，不 fallback 到旧 schema 或 Sim。
9. 确认本阶段不接 Alpaca、不迁移 IB 仓库、不做 adapter 切换 UI/安装器。

批准措辞必须明确，例如：

```text
批准 Phase 1 开发，并确认 Phase 1 最终实施方案第 16 节的 9 项审核结论。
```

审批记录：用户已明确回复“批准 Phase 1 开发，并确认 Phase 1 最终实施方案第 16 节的 9 项审核结论。”

当前状态：`ACCEPTED`。2026-07-15 已完成真实 MariaDB reset、watchdog acquire/release、服务恢复与 IBKR Paper 单笔精确 cancel 验证；目标订单取消后另一笔保持挂单，最终两笔均精确清理、Broker open orders 为空且 position 为零。详细根因、验收订单和环境偏差见 [phase-1-verification-report.md](phase-1-verification-report.md)。用户已明确验收 Phase 1 并授权开始 Phase 2。

## 附录 A：旧字段 `rg` 文件清单（2026-07-15）

```text
data/algo_trader.sql
frontend/src/components/modals/OrderDetailModal.tsx
frontend/src/features/dashboard/components/MarketMonitorPanel.tsx
frontend/src/features/strategies/components/StrategyDetailPanel.tsx
frontend/src/i18n/locales/en.json
frontend/src/i18n/locales/zh.json
frontend/src/pages/MobileMonitorPage.tsx
frontend/src/services/ordersApi.ts
frontend/src/services/ordersRealtime.ts
frontend/src/services/pnlCalendarApi.ts
frontend/src/services/strategyApi.ts
frontend/src/utils/orderLabels.ts
public/algo_trader.sql
src/audit_service/api.py
src/broker_adapters/sim/adapter.py
packages/ati-shared-sdk/src/ati_shared_sdk/common/trade_update.py
src/ib/client.py
src/orders/display_semantics.py
src/orders/models.py
src/orders/repository.py
src/orders/routes/orders.py
src/orders/service.py
src/risk_service/service.py
src/server/orders.py
src/server/routes/orders.py
src/strategy/orders_client.py
src/strategy_spec_service/repository.py
src/strategy_spec_service/service.py
tests/audit_service/test_orders_sync_reconcile.py
tests/orders/test_fill_reassignment_guards.py
tests/orders/test_ib_order_id_reuse.py
tests/orders/test_manual_sync_background.py
tests/orders/test_merge_reassigned_trade_metrics.py
tests/orders/test_order_display_semantics.py
tests/orders/test_status_event_dedupe.py
tests/orders/test_submit_order_idempotency.py
tests/orders/test_sync_backfill_lookback.py
tests/orders/test_trade_attribution.py
tests/strategy_spec_service/test_runtime_risk_gate.py
tests/test_ib_client_order_submit_ack.py
```
