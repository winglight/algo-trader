# 多资产策略与交易基础设施渐进式演进方案

## 1. 文档信息

| 项目 | 内容 |
| --- | --- |
| 文档状态 | FINAL（总体方案最终版；各阶段详细设计仍需逐阶段人工审核） |
| 版本 | 1.0 |
| 日期 | 2026-07-14 |
| 代码基线分支 | `broker_adapter` |
| 评估基线提交 | `9d725b2b9d242807f9aa487f1c7b08025300e6eb` |
| 目标 | 在不推翻现有策略、风控、订单和 IBKR 链路的前提下，逐步支持股票、期货、Crypto 现货、Crypto 永续合约和美股期权 |

说明：评估时工作区存在未提交修改，主要涉及 Strategy Studio、Risk、Market Data 和 Agents。本方案以当前可见代码为依据，但每个阶段开始前必须重新记录实际基线提交和未提交变更，避免把未稳定代码当作正式接口。

## 2. 最终结论

当前系统已经具有渐进式演进的基础，不需要重写：

1. 已有独立 `broker-runner`、动态 adapter entrypoint、manifest 和 capability。
2. 已有跨策略运行时使用的统一 `OrderIntent`。
3. Account、Orders、Market Data 已通过 Broker Runner 接入。
4. Strategy Studio Workflow 已有 `assetFamily`、`instrumentType`、`runtimeSpecs` 和 `runtimeBindings` 等扩展位置。
5. 现有股票、期货和 Strategy Studio Workflow 图可以原样保留。

推荐路线是：

> 保持现有 IBKR 股票/期货执行路径运行，在旁路新增 V2 资产身份、broker-neutral 协议、显式 execution target 和资产规则；新资产只走 V2，旧资产在 shadow 对比和小范围 canary 后按部署逐步迁移。

以下做法不属于本计划：

- 一次性替换 Orders Service、Risk Service、Market Data Service 或 Strategy Runtime。
- 先把全部 MNQ/股票代码重写成抽象插件，再开始支持新资产。
- 在异常时把新资产订单自动 fallback 到股票、IBKR 或其他 broker。
- 允许前端或 Workflow 直接传任意 exchange-native 参数。
- 一次性开放 Crypto 永续、复杂期权、多腿组合和真实资金交易。

## 3. 当前代码基础与主要缺口

### 3.1 可以直接复用

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/broker/adapter.py`：已有 BrokerAdapter、manifest 和 capabilities。
- `src/broker_runner/`：已有独立 Runner、REST/Redis 接入和动态 adapter 加载。
- `src/broker_adapters/sim/`、`src/broker_adapters/ibkr_paper/`：已有参考 adapter。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/runtime_objects.py`：已有统一 `OrderIntent` 和 `ExitSignal`。
- `src/orders/service.py`：已有 intent 幂等、持久化、订单状态恢复和风险入口。
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/workflow_runtime/schemas.py`：已有 SPEC V2 Workflow、Universe、Runtime 和 Simulation 字段。

本次评估执行的相关回归测试：

```text
45 passed in 79.40s
```

覆盖范围包括 Broker Runner、Sim/IBKR adapter、订单提交校验、市场时段和 IB 合约构造。这组测试只能作为后续基线的一部分，不能替代每个阶段的完整测试。

### 3.2 必须渐进收敛的缺口

1. Adapter 协议仍按 `place_stock_order`、`place_future_order`、`place_option_order` 拆分，带有 IBKR 形状。
2. `PositionItem.contract_id` 是整数，`TradeUpdate` 使用 `ib_order_id`，不适合多 broker 和 CEX 字符串标识。
3. Orders 会根据 symbol、`sec_type` 和硬编码 root 推断资产类别，未知类型可能落入股票路径。
4. tick size、point value、合约格式、交易日历和 PnL multiplier 在多个服务中重复推断。
5. `orders` 表以 `ib_order_id` / `ib_perm_id` 作为唯一标识，无法安全支持多个 execution target。
6. Account summary 以 broker tag 列表为中心，不足以表达多币种余额、可用余额、冻结余额和保证金账户。
7. 市场数据和缓存大量使用 `symbol + timeframe` 标识，无法区分相同 symbol 的不同 venue、现货和永续合约。
8. 全局风控使用单一市场时区和 CME 周五处理规则，不能直接应用到 Crypto 24/7。
9. Strategy Studio 已支持部分期权研究和行情能力检查，但 Broker Runner V1 明确不支持期权交易。

## 4. 不可违反的实施原则

### 4.1 Legacy 链路优先稳定

现有路径保持：

```text
Strategy / Strategy Spec
        -> OrderIntent
        -> Orders Service
        -> Legacy IB compiler
        -> Broker Runner V1
        -> IBKR / Sim Adapter
```

新增路径：

```text
Strategy / Strategy Spec
        -> OrderIntent + instrumentId + executionTargetId
        -> Orders Service
        -> V2 compiler and explicit policies
        -> Broker Runner V2
        -> V2 Adapter
```

V1 与 V2 是显式选择的版本化路径，不是异常重试或 fallback 关系。

### 4.2 新资产 fail closed

以下任一条件不满足时，必须在部署或下单前明确拒绝：

- 无明确 `instrumentId`。
- 无明确 `assetClass`。
- 无对应 instrument metadata。
- 无 `executionTargetId`。
- 无对应资产规则实现。
- adapter capability 不满足策略要求。
- 关键 instrument metadata 已过期或发生不兼容变化。
- 风控要求的 mark、funding、Greeks 等数据缺失或过期。

禁止自动当作 `STK`、自动替换 broker、自动改变 order type 或自动降低风控要求。

### 4.3 Workflow 不迁移、不携带秘密

- 一个策略继续只维护一个 Workflow，使用现有 Workflow version 机制迭代。
- 不创建带 `_v2`、`crypto_v1` 等后缀的重复 Workflow 来承载架构迁移。
- 现有图仍必须以 `execution.trade_signal_batch` 作为可发布输出。
- Workflow 只声明资产类型、数据和交易能力需求。
- API key、broker secret、完整 adapter 配置和管理员绑定不进入普通 Workflow 明文或普通业务接口。
- 后端在 deployment 编译阶段生成内部 `InstrumentBindingSnapshot`、`ExecutionTargetBinding`、`RiskDomainBinding` 和 `MarketDataTargetBinding`。

### 4.4 业务逻辑在后端

- instrument 解析、数量/价格量化、交易日历、PnL、保证金和资产风控必须在后端实现。
- 前端只展示安全摘要并收集用户选择。
- 不通过前端排序、轮询或 Workflow 修复隐藏后端协议问题。

### 4.5 变更必须可观察、可灰度、可回滚

- 新逻辑先 shadow，只记录新旧结果差异，不影响真实行为。
- 切换粒度使用 `deploymentId + account + instrumentId + executionTargetId`。
- 数据库字段采用先新增、再双写、后切读、最后清理旧字段的顺序。
- 回滚优先切换 deployment binding 或关闭 V2 路由，不回滚已应用的增量 schema migration。

## 5. 目标设计

### 5.1 Canonical Instrument

新增版本化 `InstrumentRef V1`，示例：

```json
{
  "schemaVersion": "instrument.v1",
  "instrumentId": "crypto-perpetual:BTC-USDT:USDT",
  "assetClass": "CRYPTO_PERPETUAL",
  "symbol": "BTC/USDT",
  "venue": "BINANCE",
  "baseCurrency": "BTC",
  "quoteCurrency": "USDT",
  "settlementCurrency": "USDT",
  "expiry": null,
  "strike": null,
  "optionRight": null,
  "contractMultiplier": "1",
  "tickSize": "0.10",
  "quantityStep": "0.001",
  "minimumQuantity": "0.001",
  "minimumNotional": "5",
  "tradingCalendarId": "CRYPTO_24X7",
  "metadataVersion": 1
}
```

平台身份和 broker 绑定分离：

```json
{
  "executionTargetId": "crypto-paper-1",
  "adapterId": "ccxt-crypto",
  "brokerSymbol": "BTC/USDT:USDT",
  "nativeInstrumentId": "BTCUSDT",
  "instrumentMetadataVersion": 1
}
```

不得用 IB conId、CCXT symbol 或交易所 market id 代替平台 `instrumentId`。

### 5.2 小型资产规则端口

只新增职责单一的后端规则：

```text
InstrumentValidator
PriceQuantityQuantizer
TradingCalendarPolicy
ValuationPolicy
AssetRiskEvaluator
ExecutionCostPolicy
```

规则按显式 `assetClass` 注册：

```text
EQUITY
FUTURE
OPTION
CRYPTO_SPOT
CRYPTO_PERPETUAL
```

不建立同时负责行情、订单、风控、回测和 PnL 的巨型 `AssetPlugin`。

### 5.3 Broker Runner 部署模型

每个 Broker Runner 进程仍只加载一个 adapter。通过多个实例隔离：

```text
broker-runner-ibkr-paper
broker-runner-crypto-paper
broker-runner-crypto-live
```

每个实例必须具有独立的：

- service registry name。
- Redis event channel prefix。
- adapter 配置和 secret 边界。
- health/readiness 状态。
- 限速、重连和 reconciliation 状态。

Orders Service 根据 `executionTargetId` 显式选择实例。Market Data 使用独立 `marketDataTargetId`，不得假设行情来源与执行 broker 相同。

### 5.4 Broker V2 协议

V1 endpoint 保留，新增 V2：

```text
POST /broker/v2/orders
GET  /broker/v2/orders/{nativeOrderId}
POST /broker/v2/orders/{nativeOrderId}/cancel
GET  /broker/v2/open-orders
GET  /broker/v2/executions
GET  /broker/v2/balances
GET  /broker/v2/positions
```

核心订单示例：

```json
{
  "schemaVersion": "broker-order.v2",
  "commandId": "...",
  "clientOrderId": "...",
  "executionTargetId": "crypto-paper-1",
  "instrument": {},
  "side": "BUY",
  "quantity": "0.010",
  "orderType": "LIMIT",
  "limitPrice": "60000.10",
  "timeInForce": "GTC",
  "reduceOnly": false,
  "executionPolicyId": "crypto-spot-default-v1"
}
```

V2 金额、价格和数量使用十进制字符串/`Decimal`，避免 float 精度进入 Crypto 数量步长和期权价格计算。

交易所 native params 只能由 adapter 或经过审核的 `executionPolicyId` 生成，不能由普通 Workflow 或前端透传。

### 5.5 Broker-neutral OMS 持久化

在本地交易系统初始化 schema `data/algo_trader.sql` 中增量增加：

```text
instrument_id
asset_class
venue
adapter_id
execution_target_id
broker_order_id
broker_permanent_id
broker_native_status
quantity_decimal
price_decimal
```

新增唯一约束：

```text
(execution_target_id, broker_order_id)
```

现有 `ib_order_id`、`ib_perm_id` 保留并由 IBKR 路径双写。在 V2 已稳定且历史数据迁移经过单独审核前，不删除旧字段和旧索引。

### 5.6 Risk Domain

现有全局风控先保留为 `legacy_us` 语义，不立即重写。

为新资产增加显式 risk domain：

```text
legacy_us_equity_future
crypto_spot_24x7
crypto_perpetual_24x7
us_option
```

每个 domain 独立配置：

- 交易日历和日切边界。
- PnL currency 和换算规则。
- daily loss、exposure、position 限额。
- 周末/闭市行为。
- 必需市场数据及新鲜度。
- asset-specific evaluator。

Crypto domain 不得执行现有 CME 周五强平和纽约午夜日切规则。

### 5.7 Market Data V2 identity

Legacy topic 和缓存继续使用现有格式。V2 新增以 `instrumentId` 为主键的 topic/cache，不在原 key 上改变语义：

```text
market.v2.bar.<instrumentId>.<timeframe>
market.v2.ticker.<instrumentId>
market:v2:bars:<instrumentId>:<timeframe>
```

事件必须携带：

```text
instrumentId
assetClass
venue
timeframe/interval
source
eventTime UTC
```

Funding、mark/index price、option chain、Greeks 使用独立数据类型，不伪装成普通 OHLCV。

## 6. 强制阶段审核门禁

### 6.1 每个阶段开始前的固定步骤

对 Phase 0 到 Phase 6，必须依次完成：

1. 重新记录当前 git commit、工作区状态、相关服务版本和已知问题。
2. 创建 `docs/V2/phases/phase-N-design.md`。
3. 创建 `docs/V2/phases/phase-N-runbook.md`。
4. 创建 `docs/V2/phases/phase-N-review.md`，状态设为 `UNDER_REVIEW`。
5. 向人工审核人提交上述文档，不开始代码修改。
6. 根据审核意见修订设计和 runbook。
7. 由人工审核人在 review 文档中明确记录：
   - `decision: APPROVED`
   - 审核人。
   - 审核时间（UTC）。
   - 批准的设计文档 commit/hash。
   - 限制条件或批准例外。
8. 只有以上字段完整，才可以把阶段状态改为 `IN_PROGRESS` 并开始开发。

测试通过、上一阶段完成、排期紧张或 AI 判断低风险，都不能替代人工批准。

### 6.2 阶段设计文档必填内容

每份 `phase-N-design.md` 至少包含：

- 阶段目标和非目标。
- 当前代码证据和基线。
- 文件级修改范围。
- 新增/修改的数据协议及版本兼容策略。
- 数据库、Redis topic/cache、配置和环境变量变更。
- 服务依赖和调用方向。
- 并行/不并行开发流程及合并顺序。
- feature flag、shadow、canary 和切换策略。
- 单元、契约、集成、回归、故障和性能测试计划。
- 安全、权限、secret 和审计边界。
- 部署、监控和回滚设计。
- 已知风险、未决问题和需要人工选择的事项。

### 6.3 Runbook 必填内容

每份 `phase-N-runbook.md` 至少包含：

- 前置条件和依赖版本。
- 配置/环境变量清单，不写入 secret 明文。
- schema migration 顺序和验证 SQL。
- 本地命令行启动、停止和健康检查方式。
- 容器部署时的 service-watchdog action，不允许业务服务直接调用 Docker API/CLI。
- 验证接口、Redis channel、日志文件和关键指标。
- canary 选择、扩大和停止条件。
- 回滚步骤和回滚后数据处理。
- 故障诊断和人工联系人/决策点。

## 7. 阶段计划

## Phase 0：建立不可破坏的行为基线

### 阶段目标

在不改变生产行为的前提下，固定现有股票、期货、策略、风控、订单、行情和 adapter 的可观察行为，为所有后续阶段提供回归基线。

### 开发前设计与人工审核

先创建并审核：

```text
docs/V2/phases/phase-0-design.md
docs/V2/phases/phase-0-runbook.md
docs/V2/phases/phase-0-review.md
```

本阶段也必须等待人工 `APPROVED`，不能因为“只加测试”跳过审核。

### 修改范围

- 新增 characterization/golden tests。
- 固定 MNQ、MES、SPY、NVDA 的订单、合约、position、PnL、交易日历 fixtures。
- 固定 Strategy Spec `trade_signal_batch -> OrderIntent -> Orders` 关键输入输出。
- 固定 Broker Runner V1 manifest、capability、订单状态和断线恢复行为。
- 建立后续 shadow diff 的日志/指标格式。

非范围：业务逻辑重构、schema 变更、新 adapter、新资产。

### 并行流程

允许并行，但只并行编写互不修改生产代码的测试：

1. Broker/Orders characterization。
2. Risk/PnL/Calendar characterization。
3. Strategy Studio/Strategy Spec characterization。
4. Market Data identity/cache characterization。

最终由一个集成流程统一冻结 fixture 和 CI 入口，避免不同测试重复定义资产常量。

### 验证方法

- 运行现有后端完整 `pytest`。
- 运行 Broker Runner、Orders、Risk、Market Data、Strategy Spec 聚焦测试。
- 运行 Studio 后端 validator 测试。
- 运行主前端和 Studio 前端 `check`。
- 对 golden fixture 做确定性重复执行。
- 记录测试总数、耗时、失败和 flaky 项，不能隐去已有失败。

### 部署/运行说明

- 本阶段不部署业务行为变更。
- 测试使用 `conda activate py311` 或 `conda run -n py311`。
- 如需检查运行服务，优先读取 `logs/`，不为查看日志直接调用 `docker logs`。
- 如需重启本地命令行服务，使用项目脚本；容器重启必须通过 service-watchdog HTTP action。
- Runbook 必须记录基线服务版本、fixture 生成方式和 CI 命令。

### 完成门槛

- 基线测试经过人工确认可作为阻断门禁。
- Legacy 行为 fixtures 已版本化。
- 无生产逻辑和 schema 行为变化。

## Phase 1：InstrumentRef 和显式资产校验 Shadow

### 阶段目标

建立统一、broker-neutral 的资产身份和元数据契约，但不改变任何真实下单、行情订阅、PnL 或风控结果。

### 开发前设计与人工审核

必须先审核 `phase-1-design.md`、`phase-1-runbook.md`、`phase-1-review.md`。设计中需给出 InstrumentRef 完整 JSON Schema、ID 稳定性规则、metadata version 规则和旧 symbol 映射策略。

### 修改范围

- `packages/ati-shared-sdk/src/ati_shared_sdk/common` 新增 `AssetClass`、`InstrumentRef`、`BrokerInstrumentBinding`。
- `OrderIntent` 增加可选 `instrumentId`、`assetClass`、`executionTargetId`、`marketDataTargetId`。
- Strategy Studio/Strategy Spec 后端部署编译生成内部 binding snapshot。
- 为现有 MNQ/MES/SPY/NVDA 建立 instrument fixtures。
- 新 resolver 仅 shadow 计算并记录和旧逻辑的差异。
- 新资产校验要求显式 identity；旧 Workflow 继续 Legacy 行为。

非范围：Broker V2 下单、数据库切换、多 Runner、Crypto/Option 执行。

### 并行流程

有限并行：

1. 先不并行冻结 InstrumentRef schema 和 ID 规则。
2. schema 批准后，可并行开发 common DTO/validator 与 golden fixture/shadow diff。
3. Strategy Spec deployment compiler 必须在 DTO 稳定后开发。
4. 最后串行完成跨服务契约测试和安全审查。

### 验证方法

- 旧 OrderIntent 反序列化和执行结果保持一致。
- 新字段缺省时 Legacy fixture 结果完全一致。
- Shadow resolver 对既有 corpus 的 symbol、expiry、tick、multiplier、calendar 结果达到审核批准的 parity 门槛；建议目标 100%。
- 未注册新资产和不完整 InstrumentRef 必须明确失败。
- 普通 Workflow/API 响应不泄露 broker secret 或管理员 binding。
- Studio validator、backtest 和 simulation workflow graph contract 保持不变。

### 部署/运行说明

- 默认只开启 shadow 记录，不参与真实决策。
- 通过配置限定 shadow symbol/deployment 范围，不能全量产生不可控日志。
- 重点监控 instrument resolve diff、metadata miss、stale metadata。
- 回滚只关闭 shadow resolver；新增可选字段保留。
- Runbook 需给出 Strategy Spec、Strategy Studio、Orders 的本地重启和健康检查命令，以及日志查询路径。

### 完成门槛

- Legacy 链路无行为变化。
- InstrumentRef schema 和 version policy 经人工验收。
- 所有新资产请求均能 fail closed。

## Phase 2：Broker-neutral OMS 字段与 Broker V2 协议

### 阶段目标

在保留 V1 endpoint 和 IB 字段的前提下，建立新资产可使用的通用订单、更新、余额和持仓协议。

### 开发前设计与人工审核

必须先审核 `phase-2-design.md`、`phase-2-runbook.md`、`phase-2-review.md`。审核重点包括 V2 状态机、Decimal 传输、幂等、数据库唯一键、双写一致性、事件版本和 migration 回滚。

### 修改范围

- 新增 `BrokerOrderRequestV2`、`BrokerOrderUpdateV2`、`BalanceItemV2`、`PositionItemV2`。
- Broker Runner 新增 `/broker/v2/*` endpoint 和独立 V2 event channel。
- Orders 新增 V2 compiler，但 IBKR 仅 shadow translation。
- `data/algo_trader.sql` 增加 broker-neutral 字段和组合唯一键。
- Orders repository/model 增加 nullable 字段并双写。
- IBKR adapter 把 V1 结果映射到 V2 shadow event；不改变真实提交接口。

非范围：删除 `ib_*` 字段、把全部消费者切到 V2、真实 Crypto 下单。

### 并行流程

有限并行：

1. 先串行冻结 V2 DTO、状态机和 migration 设计。
2. 可并行开发 Broker Runner V2 API 与 Orders nullable schema/repository。
3. V2 event consumer 和 IB shadow mapper 在协议冻结后并行开发。
4. 双写、reconciliation 和故障测试必须串行集成。

### 验证方法

- V1 contract tests 全部保持通过。
- V2 schema round-trip、Decimal 精度和跨进程 JSON 测试。
- 相同 broker order id 在不同 target 下不会冲突。
- command/client id 幂等、部分成交、拒单、撤单、UNKNOWN、重连恢复测试。
- 双写记录的新旧 identifier/status/quantity 一致性检查。
- migration 在空库、现有库和包含历史订单的副本上验证。
- 故障注入：V2 event 丢失、重复、乱序、数据库短暂不可用。

### 部署/运行说明

- 先应用向前兼容的 nullable schema，再部署写入新字段的代码。
- 默认 `V2_ROUTE_ENABLED=false`，只允许 shadow/dual-write。
- 初始化 schema 只修改 `data/algo_trader.sql`；不得写入废弃 MariaDB init 文件。
- 容器服务恢复/重启通过 service-watchdog；本地命令行可使用 `./scripts/run/backend.sh restart orders broker_runner`（最终命令以阶段 runbook 对当前脚本核对结果为准）。
- 监控 dual-write mismatch、unknown status、event lag、duplicate identifier。
- 回滚应用代码后保留新增 nullable 字段，不执行破坏性 down migration。

### 完成门槛

- V1 无回归。
- IBKR shadow translation 达到人工批准的 parity 门槛。
- V2 幂等和恢复测试通过。
- 数据库变更经过备份恢复演练。

## Phase 3：多 Broker Runner 实例与按部署显式路由

### 阶段目标

让同一套 Orders/Account/Market Data 服务可以按 deployment binding 选择明确的 execution/market-data target，同时保持每个 Runner 单 adapter、单故障域。

### 开发前设计与人工审核

必须先审核 `phase-3-design.md`、`phase-3-runbook.md`、`phase-3-review.md`。设计必须列出服务发现名称、channel prefix、target 配置、secret 边界、路由失败语义和 canary/rollback 方案。

### 修改范围

- 新增 `ExecutionTargetResolver` 和 `MarketDataTargetResolver`。
- 服务发现支持多个 broker runner 逻辑名称。
- Orders、Account、Market Data client 按 target 建立独立连接/事件订阅。
- deployment binding 固化 `executionTargetId`、`marketDataTargetId`、`riskDomainId`。
- 增加 target readiness/capability 快照和审计事件。
- 先只配置 `ibkr-paper-default` 验证路由层。

非范围：跨 broker 自动最优路由、故障时转投、一个订单拆给多个 broker。

### 并行流程

核心交易路由不并行开发：

1. 服务发现和 target 数据模型。
2. Orders 路由和 event correlation。
3. Account target-aware snapshot。
4. Market Data target-aware subscription。
5. Strategy deployment binding。

监控面板、审计和文档可在协议冻结后并行，但必须在集成 canary 前完成。

### 验证方法

- 没有 target 的 Legacy deployment 继续使用原路径。
- V2 deployment 缺少 target 时直接拒绝。
- target 不可用时不得转投其他 runner。
- 多实例相同 native order id 不冲突。
- Redis channel 隔离、重复订阅、重连和服务发现地址漂移测试。
- 同一 deployment 的 execution/account/position event 能完整关联。
- canary 只允许指定 account/deployment/instrument。

### 部署/运行说明

- 新 Runner 使用独立 service registry name 和 Redis prefix。
- 本地进程和容器配置必须分别在阶段 runbook 中列出。
- 新业务容器的 start/stop/restart 必须由 service-watchdog action 执行，不能由 backend 或其他服务调用 Docker。
- 先部署第二实例但不绑定任何 deployment，再验证 health/readiness/capabilities。
- canary 从 Sim/IBKR Paper 单个 deployment 开始。
- 回滚通过解除 deployment binding 或关闭 target route，Runner 实例可继续保留用于诊断。

### 完成门槛

- 单 target 行为与原系统一致。
- 多 target 隔离和关联测试通过。
- 明确无 fallback。
- canary 经过人工复核后完成。

## Phase 4：Crypto Spot Paper Adapter

### 阶段目标

通过统一 Crypto 交易库在受控 Paper/Sandbox 环境支持首个新资产类别，验证 V2 基础设施，不开放真实资金。

### 开发前设计与人工审核

必须先审核 `phase-4-design.md`、`phase-4-runbook.md`、`phase-4-review.md`。设计必须包含统一库版本、目标 exchange capability matrix、sandbox 条件、限速、重连、私有流、reconciliation、API key 权限和依赖升级风险。

### 修改范围

- 新增 `src/broker_adapters/ccxt_crypto/`（最终命名由阶段审核确定）。
- 统一库只封装在 adapter 内，不进入 Orders/Risk/Strategy。
- 首批仅 BTC/USDT、ETH/USDT 现货。
- 支持 Market、Limit、Cancel、余额、订单、成交和现货持仓/资产。
- 支持公共行情和私有订单更新。
- 增加 tick/quantity/min-notional validator 和 quantizer。
- 增加 Crypto Spot fee/cost policy。

非范围：margin、借币、提现、staking、永续、跨交易所路由、Live。

### 并行流程

有限并行：

1. 先串行完成 library/exchange spike 和 capability matrix，由人工审核选定首个平台。
2. adapter REST 与 WebSocket/private stream 可在统一 DTO 冻结后并行。
3. quantizer/cost policy 与 deterministic adapter tests 可并行。
4. reconciliation、安全审核和端到端 Paper 流程串行完成。

### 验证方法

- adapter certification：manifest、capability、lifecycle、balance、order、cancel、fills、reconnect。
- 每个目标 exchange 独立 contract tests，不根据统一库接口存在推断支持。
- quantity step、tick size、minimum quantity/notional 边界测试。
- WebSocket 断线、丢事件、重复事件后 REST reconciliation。
- API key 无 withdraw 权限检查和 secret 日志扫描。
- Strategy Spec backtest/simulation 使用明确 fee/slippage；实盘 Paper 信号链有 signal/order/fill 计数。
- 连续至少 48 小时 Paper soak，无未知持仓、订单漂移或未解释余额变化。

### 部署/运行说明

- API key 只放在 adapter/Runner 专属 env 或 secret store，不进入数据库 config、Workflow、日志或前端。
- 首次部署只启公共行情；私有账户和交易能力经人工确认后再启。
- Sandbox/Paper Runner 使用独立 service name、channel prefix 和 account。
- 所有容器操作通过 service-watchdog。
- 监控 rate limit、WS reconnect、nonce/time skew、order reconciliation lag、balance drift。
- 回滚解绑 Crypto deployment、撤销 API key、停止对应 Runner；不得影响 IBKR Runner。

### 完成门槛

- 48 小时 Paper soak 通过。
- 无 withdraw 权限和 secret 泄漏。
- reconciliation 能解释所有订单、成交和余额变化。
- 仍保持 Live capability 禁用。

## Phase 5：Crypto Perpetual Paper

### 阶段目标

在 Crypto Spot 已稳定的基础上，支持范围受限的 USDT 永续合约 Paper，建立 24/7 risk domain、funding 和 liquidation 风控。

### 开发前设计与人工审核

必须先审核 `phase-5-design.md`、`phase-5-runbook.md`、`phase-5-review.md`。设计必须明确 position mode、margin mode、leverage 上限、settlement、funding、mark/index price、liquidation、reduce-only 和日切规则。

### 修改范围

- 仅 BTC/USDT、ETH/USDT USDT-settled perpetual。
- 仅 one-way position mode。
- 仅 isolated margin。
- 固定并受风控限制的最大 leverage。
- 新增 mark/index price、funding rate、funding ledger、liquidation price/distance。
- 新增 `crypto_perpetual_24x7` risk domain。
- 新增 perpetual valuation、margin、cost 和 risk evaluator。
- backtest/simulation 加入 funding、maker/taker fee、数量步长和 liquidation 约束。

非范围：cross margin、hedge mode、inverse contract、portfolio margin、自动调 leverage、Live。

### 并行流程

核心风险语义不并行：

1. 先冻结 position/margin/funding/liquidation contract。
2. 实现 24/7 calendar 和 risk domain。
3. 实现 adapter perpetual mapping。
4. 实现 valuation/cost/backtest/simulation。
5. 实现端到端 Paper 和故障演练。

行情采集和历史 funding 数据管道可在步骤 2 后并行，但不得先于 risk domain 开启下单。

### 验证方法

- 缺少或过期 mark/funding/liquidation 数据时禁止开仓，但允许经过明确规则的 reduce-only 平仓。
- one-way/isolated 模式启动前校验，模式不匹配时 readiness blocked。
- leverage、maintenance margin、liquidation distance 边界和压力测试。
- Funding ledger 与 broker 账单 reconciliation。
- Crypto 不受纽约午夜、CME 周五强平和周末暂停影响。
- 回测、simulation、Paper 对同一 fee/funding fixture 结果一致。
- 断线期间禁止扩大风险敞口，恢复后先 reconciliation 再开放。

### 部署/运行说明

- Phase 5 范围澄清（2026-08-15）：同一 broker 的 Spot/Perpetual 使用单一 `ccxt_crypto` adapter/Runner profile；内部 execution/market target、reconciliation、cache、cursor 与 risk state 严格隔离，Demo credential boundary 统一管理。
- 初始 leverage 和 symbol allowlist 由管理员配置并审计。
- 先行情只读，再账户只读，再 reduce-only，最后开放 Paper 开仓。
- 每一级扩大都需要 runbook 中的人工确认记录。
- 监控 liquidation distance、margin ratio、funding exposure、mark freshness、reconciliation lag。
- 回滚先禁止新开仓并执行受控 reduce-only 处理，不能直接停服务遗留无人管理的 Paper position。

### 完成门槛

- 风控故障演练和 24/7 soak 通过。
- funding/liquidation 可解释。
- Live 仍禁用。
- 人工确认后才允许进入期权阶段。

## Phase 6：美股单腿期权 Paper

### 阶段目标

复用现有期权链/Greeks 研究能力，补齐 broker-neutral 单腿期权执行、估值和风控闭环，范围限定在 IBKR Paper。

### 开发前设计与人工审核

必须先审核 `phase-6-design.md`、`phase-6-runbook.md`、`phase-6-review.md`。设计必须包含 OCC/IB contract identity、expiry/strike/right/multiplier、Greeks 新鲜度、行权/指派边界和允许的持仓类型。

### 修改范围

- 单腿 Call/Put。
- 明确 expiry、strike、right、multiplier 和 underlying。
- 首期只支持 Limit order。
- 允许 long option；covered position 是否开放由阶段人工审核决定。
- Broker Runner/IBKR adapter 正式实现并声明 option execution capability。
- 新增 option valuation 和 delta/gamma/theta/vega evaluator。
- qualification 成功后才生成可交易 InstrumentRef/binding。
- Strategy Studio 使用现有 Workflow/version，不复制策略 Workflow。

非范围：多腿组合、naked short、自动行权、自动指派处理、0DTE Live、复杂 portfolio margin。

### 并行流程

有限并行：

1. 先串行冻结 Option InstrumentRef 和 qualification contract。
2. option market data freshness 与 IBKR order mapping 可并行。
3. Greeks risk evaluator 与 Paper simulation fixture 可并行。
4. assignment/expiry 边界审查和端到端 Paper 串行完成。

### 验证方法

- contract qualification、chain、snapshot、Greeks 和下单 identity 一致。
- multiplier 必须来自已确认 instrument metadata，不允许 symbol 默认。
- Greeks 缺失/过期时禁止新增风险敞口；明确允许的平仓路径保持可用。
- expiry、到期前风控、无流动性、宽 spread 和部分成交测试。
- Broker Runner capabilities 与真实实现一致。
- Strategy Studio validator、backtest、simulation 和 Paper 输出均包含 signal/order/trade counts。
- 单腿 Paper soak 和 broker reconciliation 通过。

### 部署/运行说明

- 先启用 option market data capability，再启 qualification，再启 Paper execution。
- 只对 symbol/account/deployment allowlist 开放。
- IBKR Paper Runner readiness 必须显示 option data 和 execution 分项能力。
- 监控 quote/Greeks freshness、spread、expiry proximity、delta/gamma exposure、order rejection。
- 回滚关闭 option execution capability 和 deployment binding，保留只读行情/研究能力。

### 完成门槛

- 单腿 Paper 闭环稳定。
- 无隐式 naked short 或多腿拆单。
- 到期/指派未自动化前，系统明确阻断不受支持场景。

## 8. 阶段依赖和总体顺序

```text
Phase 0 基线
   -> Phase 1 InstrumentRef shadow
   -> Phase 2 Broker/OMS V2
   -> Phase 3 多 Runner 显式路由
   -> Phase 4 Crypto Spot Paper
   -> Phase 5 Crypto Perpetual Paper
   -> Phase 6 美股单腿期权 Paper
```

原则上不得跨阶段开发。允许的例外仅限：

- 不修改生产代码的调研 spike。
- 测试 fixture 和外部 capability 调查。
- 文档准备。

任何跨阶段代码开发必须在当前阶段 review 文档中由人工明确批准，并写明隔离方式和不合并条件。

## 9. 预计工期

| 阶段 | 预计工期 | 默认是否影响现有交易 |
| --- | ---: | --- |
| Phase 0 行为基线 | 1 周 | 否 |
| Phase 1 InstrumentRef Shadow | 1–2 周 | 否 |
| Phase 2 Broker-neutral OMS/V2 | 2–3 周 | 仅 schema/双写/shadow |
| Phase 3 多 Runner 路由 | 2 周 | 小范围 Paper canary |
| Phase 4 Crypto Spot Paper | 3–4 周 | 否 |
| Phase 5 Crypto Perpetual Paper | 3–5 周 | 否 |
| Phase 6 美股单腿期权 Paper | 4–6 周 | 否 |

工期不包含人工审核等待时间、外部交易所 sandbox 审核时间和 soak 运行时间。任何阶段不得因为工期压力跳过人工审核或缩短明确规定的 soak。

## 10. 全局验证矩阵

每个阶段根据实际范围选择并在设计文档中具体化：

| 验证类型 | 必须验证的内容 |
| --- | --- |
| Schema/DTO | 版本、round-trip、extra field、Decimal、UTC |
| Unit | validator、quantizer、calendar、valuation、risk policy |
| Contract | Orders/Broker Runner/Account/Market Data/Strategy Spec |
| Characterization | Legacy IBKR/Sim 行为保持 |
| Integration | signal -> intent -> risk -> order -> fill -> position -> PnL |
| Reconciliation | REST/stream、重复/丢失/乱序事件、重启恢复 |
| Failure | broker 断线、Redis 恢复、DB 短暂失败、stale metadata/data |
| Security | secret、权限、withdraw 禁止、普通 API 明文边界 |
| Performance | event lag、order latency、subscription capacity、rate limit |
| Backtest/Simulation | signal/order/trade counts、fee/funding/Greeks 语义 |
| Soak | Paper 连续运行、余额/持仓/订单漂移 |

## 11. 全局部署与运行约束

1. 本地 Python 环境使用 `conda activate py311`。
2. 主程序、Orders、Risk、Market Data、Broker Runner 的命令行运行使用仓库脚本，最终命令必须在对应阶段 runbook 中针对当时脚本重新核对。
3. Strategy Studio/Agents 本地调试继续使用 Cloud Platform/Gateway 和根目录真实业务服务，不把 Studio API 指向独立业务端口。
4. 所有业务容器的 start/stop/restart 必须委托 service-watchdog HTTP action；业务服务和主 backend 不得直接调用 Docker API/CLI。
5. 日志优先读取 `logs/`，不为普通排查直接提权读取容器日志。
6. Redis/MariaDB/API key 等 secret 只放在 `.env`、`config/*.env` 或批准的 secret store，文档不记录明文。
7. 新增本地交易系统 schema 只更新 `data/algo_trader.sql` 及经审核的迁移实现；不得修改废弃 init SQL。
8. 前端短暂操作结果使用右上角 toast；普通业务校验失败不得表现为系统异常。
9. 所有时间持久化和接口输出保持 UTC；交易日历由 risk/instrument domain 明确选择。

## 12. 项目级停止条件

出现以下任一情况时，当前阶段停止扩大范围并回到人工审核：

- Legacy IBKR/Sim 回归出现无法解释的行为差异。
- 同一订单在多个 target 重复提交。
- 持仓、余额或成交无法 reconciliation。
- 新资产进入默认 STK/IBKR 路径。
- adapter capability 与真实行为不一致。
- secret、完整 Workflow 明文或管理员 binding 泄露到普通接口/日志。
- Risk 所需数据缺失时仍能扩大仓位。
- canary 之外的 deployment/account 被切换。
- rollback 无法恢复到已知安全执行路径。
- 阶段设计或 runbook 的实际实现发生实质偏离且未经人工重新批准。

## 13. 下一步

本总体方案完成后，不直接开始 Phase 0 代码开发。下一项工作应当是：

1. 创建 Phase 0 的 design、runbook 和 review 文档。
2. 重新扫描当时最新代码、工作区状态和 CI 基线。
3. 将 Phase 0 文档提交人工审核。
4. 等待 `phase-0-review.md` 明确记录 `APPROVED`。
5. 获得批准后才开始 Phase 0 测试和基线建设。
