# Order Spec Exit Protection Runtime Design

更新时间：2026-06-16

## 1. 背景与问题

订单 `7750` 的退出日志显示：

- Strategy EE `strategy_ee` 触发 `EXIT_POSITION: current_stop_crossed`
- LONG 止损阈值：`30931.5`
- 触发时行情：`30929.25`
- 实际成交价：`30914.1300`

这说明本次损失的关键不在止损阈值计算，而在执行链路：价格穿越止损阈值后，系统再生成平仓动作并提交市价单，成交价暴露给行情推送延迟、服务调度延迟、订单提交延迟和快速下跌。

约束条件：

1. IB 当前执行能力只允许使用 `MKT` 和 `LMT`。
2. 不使用 broker-side stop / stop-limit / take-profit / bracket order。
3. 设计必须基于 `order.v2` order spec 配置。
4. 执行逻辑必须由通用 Order Runner / Runtime 实现，不能写在单个策略、前端或临时兜底逻辑中。
5. 默认禁止 fallback。只有 order spec 显式配置并经过人工审核的执行降级，才允许从限价升级到市价。

## 2. 设计目标

1. 将止损执行从“穿越后被动市价平仓”改为“接近阈值时提前进入退出执行状态”。
2. 用 `LMT` 的 marketable limit 控制可接受的最差成交价。
3. 用 Order Runner 负责限价重试、放宽、取消、最终市价升级等执行编排。
4. 所有执行降级必须由 order spec 显式声明，且产生审计事件。
5. Risk / EE 只负责产生退出意图和目标价格，不直接决定具体下单算法。
6. Orders 服务只负责提交订单、取消订单、查询状态和维护成交事实，不承载策略化执行编排。
7. 云端 Studio 的 backtest / simulation 任务必须复用同一份 order spec schema 和同一套 Order Runner planner，不能另起一套只在云端生效的执行配置。

## 3. 职责边界

### 3.1 Exit Engine

Exit Engine 负责：

- 根据持仓、行情和 EE 规则计算 `targetStopPrice`。
- 产生 `PLACE_PROTECTION`、`MOVE_PROTECTION`、`EXIT_POSITION` 等退出意图。
- 在 `current_stop_crossed` 时标记退出原因、目标价格、触发价格和 breach points。

Exit Engine 不负责：

- 决定使用裸市价、marketable limit 或重试放宽。
- 维护多次订单尝试状态。
- 直接做执行 fallback。

### 3.2 Order Runner / Runtime

Order Runner 是本设计新增或抽象出的通用执行编排层，负责：

- 读取 `order.v2.exitProtection`。
- 将 EE / Risk 的退出意图编译为 MKT/LMT 执行计划。
- 维护每个 position 的退出执行状态机。
- 按 order spec 触发提前退出、限价重试、取消、放宽和人工批准后的市价升级。
- 生成 execution trace、audit event 和 runtime event。

Order Runner 必须是通用模块，可被本地 spec runtime、Risk service 退出链路和未来云端 runtime 复用。

### 3.3 Risk Service

Risk Service 负责：

- 持仓与风险上下文聚合。
- 调用 EE 得到退出意图。
- 将退出意图交给 Order Runner。
- 对未保护持仓、执行失败、超出允许滑点等状态执行 freeze / halt / audit。

Risk Service 不应把 `EXIT_POSITION` 直接固定为 `OrderType.MARKET`。它应委托 Order Runner 根据 order spec 生成具体订单。

### 3.4 Orders Service

Orders Service 负责：

- 提交 `MKT` / `LMT` 到 IB。
- 取消活动订单。
- 查询订单状态。
- 回写成交、commission、PnL、订单归因和执行事实。

Orders Service 不负责：

- 根据止损语义提前触发。
- 计算 retry widening。
- 决定是否允许最终市价单 fallback。

### 3.5 Cloud Studio Backtest / Simulation Runtime

云端 Studio 的 backtest / simulation runtime 负责：

- 加载 workflow package 中的 `runtimeSpecs.orderSpec`。
- 调用 `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner` 中的通用 planner 和价格计算逻辑。
- 用模拟成交适配器替代真实 Orders service。
- 在回测 / 仿真事件中记录与 live runtime 相同的 `exec_plan_id`、`order_spec_id`、attempt、limit price、allowed slippage、fallback 等字段。

云端 Studio 不负责：

- 复制一份独立的 order spec 解释器。
- 在 simulation runner 中用临时代码重新实现 pre-exit / retry / fallback 规则。
- 使用与 live runtime 不一致的默认 fallback。

因此，`order.v2.exitProtection` 是跨 runtime 的执行合同：

- live runtime：planner 输出真实 `MKT` / `LMT` submit/cancel actions。
- backtest runtime：planner 输出模拟 order actions，由 bar/tick fill model 撮合。
- simulation runtime：planner 输出 scenario execution actions，由 simulation execution model 注入延迟、滑点、拒单和未成交结果。

## 4. Order Spec 扩展

新增 `order.v2.exitProtection`，用于配置退出执行策略。示例：

```json
{
  "schemaVersion": "order.v2",
  "enabled": true,
  "mode": "live_guarded",
  "defaults": {
    "orderType": "limit",
    "timeInForce": "DAY",
    "allowLiveOrders": true,
    "requiresHumanReview": false
  },
  "capabilities": {
    "allowedOrderTypes": ["MKT", "LMT"],
    "brokerStopSupported": false,
    "brokerTakeProfitSupported": false
  },
  "exitProtection": {
    "enabled": true,
    "scope": "strategy_symbol_position",
    "trigger": {
      "mode": "pre_cross",
      "priceSource": "bid_ask",
      "preExitTicks": 4,
      "staleQuoteRejectMs": 1000
    },
    "execution": {
      "primaryOrderType": "LMT",
      "limitPolicy": "marketable_limit",
      "maxInitialSlippageTicks": 8,
      "retry": {
        "enabled": true,
        "timeoutMs": 400,
        "maxAttempts": 3,
        "widenTicksPerAttempt": 4,
        "cancelBeforeReplace": true
      },
      "marketFallback": {
        "enabled": false,
        "requiresHumanReview": true,
        "afterAttempts": 3,
        "afterElapsedMs": 1500
      }
    },
    "fastMarketGuard": {
      "enabled": true,
      "lookbackMs": 1000,
      "maxAdverseTicks": 12,
      "action": "wide_limit",
      "wideLimitSlippageTicks": 20
    },
    "failurePolicy": {
      "freezeNewEntriesUntilFlat": true,
      "emitAuditEvent": true,
      "blockOnMissingQuote": true,
      "blockOnUnsupportedOrderType": true
    },
    "telemetry": {
      "emitExecutionTrace": true,
      "emitAttemptEvents": true
    }
  }
}
```

### 4.1 字段语义

`capabilities.allowedOrderTypes`

- Runtime 支持的订单类型集合。
- 本约束下只能包含 `MKT` / `LMT`。
- 如果 EE 规则里仍声明 `stop_market`，Order Runner 必须将其解释为退出保护语义，而不是提交 `STP`。

`trigger.mode = pre_cross`

- LONG：当 `marketPrice <= targetStopPrice + preExitTicks * tickSize` 时进入退出执行。
- SHORT：当 `marketPrice >= targetStopPrice - preExitTicks * tickSize` 时进入退出执行。
- 目标是在真正穿越 SL 前启动平仓，抵消服务端触发和提交延迟。

`execution.limitPolicy = marketable_limit`

- LONG 平仓 SELL：优先参考 bid，生成可成交或接近可成交的 SELL LMT。
- SHORT 平仓 BUY：优先参考 ask，生成可成交或接近可成交的 BUY LMT。
- 限价不得差于 `targetStopPrice +/- maxSlippageTicks * tickSize`，除非进入 spec 显式配置的 fast market 或 retry widening。

`marketFallback`

- 默认 `enabled=false`。
- 只有经过人工审核并在 spec 中显式开启，Order Runner 才能在限价多次失败后提交 MKT。
- 每次触发必须带 `forced_market_exit=true`、`reason`、`attempts`、`elapsedMs`、`lastLimitPrice` 审计字段。

## 5. Order Runner 状态机

Order Runner 对每个 `(account, symbol, metrics_owner_id, position_group_id)` 维护一个退出执行实例。

```mermaid
stateDiagram-v2
    [*] --> Armed
    Armed --> PreExitTriggered: price reaches preExitPrice
    Armed --> StopCrossed: price crosses targetStopPrice
    PreExitTriggered --> LimitSubmitted
    StopCrossed --> LimitSubmitted
    LimitSubmitted --> Filled: order filled
    LimitSubmitted --> RetryPending: timeout and remaining qty > 0
    RetryPending --> LimitSubmitted: cancel and submit widened LMT
    RetryPending --> ManualReviewRequired: fallback requires review
    RetryPending --> MarketSubmitted: explicit marketFallback enabled
    MarketSubmitted --> Filled
    LimitSubmitted --> Failed: submit/cancel/query failure
    Failed --> Frozen: failurePolicy.freezeNewEntriesUntilFlat
    Filled --> [*]
```

状态机要求：

1. 同一 position 同一时间只能有一个 active exit execution。
2. `LimitSubmitted` 状态必须记录 order id、limit price、attempt number、submitted_at。
3. retry 必须先 cancel 活动订单，再提交下一笔 LMT，避免重复平仓。
4. 部分成交后只对 remaining quantity 继续执行。
5. position 已归零时必须停止后续 retry，并取消残留订单。

## 6. 价格计算规则

假设：

- MNQ tick size = `0.25`
- LONG 目标 SL = `30931.5`
- `preExitTicks = 4`
- `maxInitialSlippageTicks = 8`

则：

- `preExitPrice = 30931.5 + 4 * 0.25 = 30932.5`
- 初始最差 SELL LMT 不应低于 `30931.5 - 8 * 0.25 = 30929.5`

LONG 平仓 SELL 的 limit 计算：

```text
reference = bid if bid available else last
floor = targetStopPrice - maxInitialSlippageTicks * tickSize
limitPrice = max(reference - passiveOffsetTicks * tickSize, floor)
```

SHORT 平仓 BUY 的 limit 计算：

```text
reference = ask if ask available else last
ceiling = targetStopPrice + maxInitialSlippageTicks * tickSize
limitPrice = min(reference + passiveOffsetTicks * tickSize, ceiling)
```

retry widening：

- LONG SELL 每次降低 limit：`limitPrice -= widenTicksPerAttempt * tickSize`
- SHORT BUY 每次提高 limit：`limitPrice += widenTicksPerAttempt * tickSize`
- widening 后仍必须记录 `allowedSlippageTicks` 和 `attemptSlippageTicks`。

## 7. Runtime 输入输出契约

### 7.1 输入：Exit Intent

Order Runner 接收统一退出意图，而不是接收策略私有对象：

```json
{
  "schemaVersion": "order-runner.exit-intent.v1",
  "intentId": "exit-...",
  "source": "risk_ee",
  "symbol": "MNQ",
  "side": "SELL",
  "quantity": 4,
  "positionSide": "LONG",
  "targetStopPrice": 30931.5,
  "triggerPrice": 30929.25,
  "reason": "current_stop_crossed",
  "decisionTraceId": "...",
  "metricsOwnerId": "spec-deployment:123",
  "positionGroupId": 456,
  "contract": {
    "secType": "FUT",
    "localSymbol": "MNQM6",
    "exchange": "CME",
    "currency": "USD"
  }
}
```

### 7.2 输出：Execution Plan

```json
{
  "schemaVersion": "order-runner.execution-plan.v1",
  "planId": "exec-plan-...",
  "intentId": "exit-...",
  "orderSpecId": "order.live_guarded.mnq.v1",
  "actions": [
    {
      "type": "SUBMIT_ORDER",
      "orderType": "LMT",
      "side": "SELL",
      "quantity": 4,
      "limitPrice": 30929.5,
      "timeInForce": "DAY",
      "metadata": {
        "close_position": true,
        "reduce_only": true,
        "target_stop_price": 30931.5,
        "max_initial_slippage_ticks": 8,
        "attempt": 1
      }
    }
  ]
}
```

### 7.3 输出：Execution Result

```json
{
  "schemaVersion": "order-runner.execution-result.v1",
  "planId": "exec-plan-...",
  "status": "filled",
  "filledQuantity": 4,
  "avgFillPrice": 30929.75,
  "targetStopPrice": 30931.5,
  "realizedSlippageTicks": 7,
  "attempts": 1,
  "fallbackUsed": false
}
```

## 8. 与现有代码的集成点

### 8.1 `packages/ati-shared-sdk/src/ati_shared_sdk/common`

新增通用 order runner 模块，建议路径：

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner/spec.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner/planner.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner/state_machine.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner/types.py`

职责：

- Pydantic schema 定义。
- order spec 校验。
- 退出执行计划生成。
- 纯函数价格计算。
- 状态机事件定义。

这些模块必须不依赖 Risk service、Orders service、IB client、数据库或 HTTP client。云端 Studio backtest / simulation 和本地 live runtime 都只能依赖这里的 schema、validation、planner 和价格计算纯函数。

### 8.2 `src/risk_service`

改造点：

1. `RiskService` 收到 EE `EXIT_POSITION` 后，不直接构造 market close order。
2. 将 EE decision、position、latest quote 和 order spec 传给 Order Runner。
3. 根据 Order Runner 输出调用 Orders client submit/cancel/list。
4. 将 execution trace 写入现有 exit log / audit log。

需要重点替换的行为：

- 当前 `spec-ee:*` close / reduce 事件默认会生成 `OrderType.MARKET`。
- 新行为应由 order spec 决定 `LMT` / `MKT`，且默认优先 `LMT`。

### 8.3 `src/orders`

Orders 服务保持薄执行层：

- 确认 `LMT` submit、cancel、query、partial fill 状态满足 runner 需要。
- 保证 `raw_payload.metadata` 持久化执行字段。
- 支持按 `exec_plan_id`、`decision_trace_id`、`position_group_id` 查询活动订单。

### 8.4 `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/runtime_objects.py`

当前 `OrderIntent.order_type` 允许 `stop` / `stop_limit`。在本设计下：

- Runtime 输出到 Orders 的 intent 只能是 `market` / `limit`。
- 如果上游 EE 规则使用 `stop_market`，必须在 Order Runner 内转换为 exit protection 语义。
- 可新增 `ExitExecutionIntent`，避免复用 `OrderIntent` 造成 stop/limit 概念混淆。

### 8.5 Cloud Studio Backtest / Simulation

建议集成点：

- `cloud/backend/src/strategy_studio_service/backtest_runner.py`
- `cloud/backend/src/strategy_studio_service/simulation_runner.py`
- `cloud/backend/src/strategy_studio_service/monte_carlo_runner.py`
- `packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py`

集成原则：

1. Backtest / simulation 从 workflow 的 `runtimeSpecs.orderSpec` 获取 `exitProtection`。
2. Backtest / simulation 调用 `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner.planner` 生成 execution plan。
3. Backtest / simulation 不调用 Orders service，不提交真实订单。
4. Backtest fill model 使用 planner 输出的 limit price、attempt timeout、widen ticks 和 fallback policy 来模拟成交。
5. Simulation model 使用同一 execution plan 注入延迟、滑点、拒单、未成交和 fast market 场景。
6. Monte Carlo execution stress 使用 `maxInitialSlippageTicks`、`widenTicksPerAttempt`、`marketFallback` 等字段做扰动，而不是使用固定滑点假设。

这样可以保证：

- Studio 生成的 backtest / simulation 结果与 live runtime 的执行约束一致。
- 一个 workflow package 在云端 Studio 和本地 runtime 看到的是同一个 order spec 行为。
- live 上线前能在云端 simulation 中提前暴露限价不成交、fallback 被禁用、fast market 放宽过大等风险。

## 9. 校验规则

Order spec validation 必须新增以下规则：

1. `capabilities.allowedOrderTypes` 不得包含 runtime 不支持的类型。
2. `exitProtection.enabled=true` 时必须配置 `trigger` 和 `execution`。
3. `primaryOrderType=LMT` 时必须配置 `maxInitialSlippageTicks`。
4. `marketFallback.enabled=true` 时必须配置 `requiresHumanReview` 或显式 live approval 标记。
5. `retry.enabled=true` 时必须配置 `timeoutMs`、`maxAttempts`、`widenTicksPerAttempt`。
6. `preExitTicks` 必须大于等于 0。
7. 所有 tick 字段必须按 symbol tick size 对齐。
8. 如果 `brokerStopSupported=false`，EE 的 `stop_market` 不得直接传到 Orders。

## 10. 审计与观测

每次退出执行必须记录：

- `decision_trace_id`
- `exec_plan_id`
- `order_spec_id`
- `target_stop_price`
- `pre_exit_price`
- `trigger_price`
- `price_source`
- `bid` / `ask` / `last`
- `attempt`
- `order_type`
- `limit_price`
- `allowed_slippage_ticks`
- `elapsed_ms`
- `fallback_used`
- `fallback_reason`
- `avg_fill_price`
- `realized_slippage_ticks`

建议事件名：

- `order_runner.exit.armed`
- `order_runner.exit.pre_triggered`
- `order_runner.exit.limit_submitted`
- `order_runner.exit.retry_scheduled`
- `order_runner.exit.limit_replaced`
- `order_runner.exit.market_fallback_requested`
- `order_runner.exit.market_submitted`
- `order_runner.exit.filled`
- `order_runner.exit.failed`
- `order_runner.exit.frozen`

## 11. 开发计划

### Phase 1：规格与纯函数 Runner

目标：不接真实订单，只完成 spec、planner、状态机纯逻辑。

任务：

1. 新增 `packages/ati-shared-sdk/src/ati_shared_sdk/common/order_runner` 包。
2. 定义 `OrderRunnerSpec`、`ExitExecutionIntent`、`ExecutionPlan`、`ExecutionAttempt`、`ExecutionResult`。
3. 实现 order spec validation。
4. 实现 LONG/SHORT 的 pre-exit price、initial limit、retry widening 计算。
5. 新增单元测试覆盖：
   - LONG SELL marketable limit。
   - SHORT BUY marketable limit。
   - stale quote reject。
   - fallback disabled 时不得输出 MKT。
   - fallback enabled 但未审核时不得输出 MKT。
6. 增加云端 runtime 兼容性测试：同一个 `orderSpec` 在 live adapter、backtest adapter、simulation adapter 下生成相同 execution plan。

验收：

- `pytest tests/common/test_order_runner_exit_protection.py`
- 不改动 live runtime 行为。

### Phase 2：Risk Service 集成

目标：Risk EE 退出链路改为调用通用 Order Runner。

任务：

1. 在 Risk service 加载 deployment 的 `orderSpec`。
2. EE `EXIT_POSITION` / `PARTIAL_EXIT` 进入 Order Runner。
3. Runner 输出 LMT plan 后，Risk service 调 Orders submit。
4. Runner 维护 active execution map。
5. 支持 timeout 后 cancel + replace。
6. 部分成交后按 remaining quantity 继续 retry。
7. position flat 后停止 runner 并取消残留订单。

验收：

- 新增 `tests/risk_service/test_order_runner_exit_protection_integration.py`。
- 覆盖 `current_stop_crossed` 不再直接生成默认 MKT。
- 覆盖 LMT 未成交后的 cancel + widened LMT。

### Phase 3：Orders 查询与归因补齐

目标：Orders 服务支持 runner 所需活动订单查询和追踪字段。

任务：

1. 确认 submit payload 持久化 `exec_plan_id`、`order_spec_id`、`position_group_id`。
2. 增加按 `exec_plan_id` 查询订单能力，如已有则补测试。
3. 确认 cancel API 可由 runner 稳定调用。
4. 确认 partial fill / remaining quantity 可被 runner 读取。

验收：

- `tests/orders/test_order_runner_tracking.py`
- `tests/orders/test_cancel_order_no_identifier.py` 仍通过。

### Phase 4：Runtime 配置与 UI 只读/编辑入口

目标：Strategy Studio / Spec Runtime 可编辑 order spec，但业务逻辑仍在后端。

任务：

1. Workbench Order Spec 编辑器增加 `exitProtection` 字段。
2. 字段说明解释 `preExitTicks`、`maxInitialSlippageTicks`、`marketFallback` 风险。
3. 前端只做 JSON 编辑和表单输入，不计算执行价格。
4. 保存后调用后端 spec validation。

验收：

- 前端保存非法 fallback 配置时后端拒绝。
- 页面提示使用右上角 toast。

### Phase 4.5：Cloud Studio Backtest / Simulation 复用

目标：云端 Studio 的 backtest、simulation、Monte Carlo execution stress 共用同一份 order spec 和 planner。

任务：

1. Backtest runner 加载 `runtimeSpecs.orderSpec.exitProtection`。
2. Backtest runner 在 EE 退出事件处调用 common Order Runner planner。
3. Backtest fill model 支持 limit attempt、timeout、retry widening、fallback disabled / enabled。
4. Simulation runner 使用同一 execution plan 生成模拟执行事件。
5. Monte Carlo runner 将 `maxInitialSlippageTicks`、`retry.maxAttempts`、`widenTicksPerAttempt`、`marketFallback.enabled` 纳入 execution stress。
6. Backtest / simulation 输出报告增加 planned vs filled：
   - `targetStopPrice`
   - `preExitPrice`
   - `plannedLimitPrice`
   - `attempts`
   - `fallbackUsed`
   - `realizedSlippageTicks`

验收：

- `tests/strategy_studio_service/test_simulation_runner.py` 增加 order runner 退出保护用例。
- `tests/strategy_studio_service/test_backtest_runner.py` 增加同 spec 同 planner 用例。
- 同一个 fixture order spec 在 live planner 和 cloud simulation planner 下输出一致的 execution plan。

### Phase 5：Spec 驱动启用与真实验证

目标：Order Runner Exit Protection 作为策略 `orderSpec` 的一部分生效，不再依赖本地环境变量灰度开关。

任务：

1. 当策略 deployment 的 `orderSpec.exitProtection.enabled=true` 时，Risk service 直接使用 common Order Runner planner。
2. 当 `orderSpec` 缺失或 `exitProtection.enabled=false` 时，Risk service 保持旧的退出下单路径。
3. 对比 runner plan 与真实成交滑点。
4. `marketFallback.enabled` 默认 false；若启用，必须在 spec 中显式表达部署前预授权，例如 `liveApproval=true`，止损触发后不得等待人工审批。

验收：

- Runtime event 能看到 target stop、planned limit、实际成交、滑点 ticks。
- 发生 fallback 时必须有审计事件；是否允许最终 MKT 由 spec 的部署前预授权字段决定。

## 12. 当前开发进度（2026-06-16）

已完成并通过目标测试：

- Phase 1：通用 `ati_shared_sdk.common.order_runner` spec 校验、execution planner、state-machine 基础模型。
- Phase 2：Risk service 在有 `order.v2.exitProtection` 时通过 common runner 生成退出执行计划；无 order spec 时保持旧行为。
- Phase 3：Orders 服务支持 `exec_plan_id`、`order_spec_id` 等追踪字段查询。
- Phase 4：Studio Workbench Order Spec 编辑器支持 `exitProtection` 配置，前端只编辑配置，不计算执行价格。
- Phase 4.5：Cloud Studio simulation/backtest 共用 common runner planner；backtest 支持 LMT attempt、retry widening、fallback disabled、显式 live approval 后 MKT fallback；simulation/backtest 输出 `orderRunnerPlan`，并把 planned/filled、attempts、fallback、realized slippage ticks 纳入报告或 Monte Carlo metadata/stress。

Phase 5 当前完成：

- Risk service 已改为 spec 驱动：`orderSpec.exitProtection.enabled=true` 即启用 runner，不再需要本地 env 开关、symbol allowlist 或 deployment allowlist。
- 默认 `build_default_order_spec()` 已包含 `order.v2.exitProtection`，云端 Studio preset/workflow migration 会补齐同一 spec 约定。
- LLM preset/workflow 生成与修改模板已要求 `order.v2`、`MKT/LMT`、`exitProtection.trigger/execution`，并禁止生成 broker stop/take-profit/bracket 真实订单。
- Risk summary 已输出 `orderRunnerExitProtection` 聚合，用于查看 planned/submitted/filled/shadow/review/fallback/realized slippage ticks。
- Risk service 已订阅 `orders.fill`，只对带 runner metadata / pricing trace 的成交记录做 plan-vs-fill 审计。
- `marketFallback` 不再支持触发后逐 intent 人工审批；若启用最终 MKT fallback，必须在 order spec 中显式配置部署前预授权。

使用说明：

- `docs/strategy_studio/order_runner_exit_protection_usage.md`

## 13. 对订单 7750 的预期改善

按示例配置：

- `targetStopPrice = 30931.5`
- `preExitTicks = 4`
- `preExitPrice = 30932.5`
- `maxInitialSlippageTicks = 8`
- 初始 SELL LMT floor = `30929.5`

当行情接近 `30932.5` 时，Order Runner 已开始提交 SELL LMT，而不是等到 `30929.25 <= 30931.5` 后才开始市价退出。若初始限价未成交，Runner 按 spec 进行毫秒级 cancel + replace，并记录每次放宽后的允许滑点。

这不能保证一定在 SL 附近成交，因为只使用 `MKT` / `LMT` 时无法获得 broker stop 的触发保证；但它能把“可接受的价格损失”和“最终是否允许市价兜底”变成可配置、可审计、可测试的 runtime 行为。
