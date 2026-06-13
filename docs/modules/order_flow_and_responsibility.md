# 订单流与职责划分（Strategy / Risk / Orders）

更新时间：2026-02-23

## 1. 目标与结论

本文基于当前代码对订单流做对照与修正，结论如下：

1. 策略服务负责运行策略、订阅/分发市场数据、生成交易信号，这一点与现状一致。
2. 策略侧保留“信号冷却/去抖”等策略行为，不应成为最终风控裁决方。
3. Risk 服务负责风控裁决（开仓/减仓/平仓）与退出引擎（Exit Engine）执行。
4. Orders 服务负责下单到 IB、接收订单状态/成交回报、维护 commission/PnL 等订单指标。

本轮已修正：当 Strategy 已接入 Risk 评估器时，风控裁决改为 **Risk 服务单点主责（fail-closed）**，Strategy 本地风控仅作为降级路径。

补充硬约定：Spec deployment 的交易身份统一使用 `spec-deployment:<deploymentId>`。`workflowId` 只用于链路追踪和版本定位，不能作为订单 `strategy`、Risk/EE owner、绩效 owner 或持仓归因 owner。

## 2. 与你给出的职责清单逐条对照

### 2.1 Strategy 服务
- 现状：运行策略生命周期、订阅市场数据、触发 `generate_orders`，并将信号交给执行器。
- Spec 策略下单时，如存在 `metrics_owner_id`，Strategy 必须把订单 `strategy` 设置为相同值；`workflow_id` 单独保留为追踪字段。
- 代码锚点：
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy/runner.py`
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy/orders_client.py`

### 2.2 Strategy 只做信号，不做最终风控
- 现状：已对齐为“Risk 优先”。
- 本轮修正：
  - 当存在 Risk evaluator 时，不再使用本地 `risk_manager` 做最终拦截。
  - Risk evaluator 调用失败时改为 fail-closed（拒单），避免绕过风险裁决继续下单。
- 代码锚点：
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy/orders_client.py`

### 2.3 Risk 服务负责风控验证与退出处理
- 现状：
  - 开仓/加仓等信号：通过 `/risk/evaluate/order` 给出 `permitted/reason`。
  - 退出信号（reverse / close intent）与 Exit Engine：由 Risk 服务处理并可直接向 Orders 下发平仓/减仓单。
- Spec Risk/EE 的 canonical owner 必须从 runtime `deploymentId` 派生为 `spec-deployment:<deploymentId>`。缺少 `deploymentId` 时不得生成保护止损、止盈、平仓或减仓订单，也不得回退到 `workflowId` 或旧 `strategyId`。
- Risk/EE 下发的退出订单必须携带 `close_position=true`、`reduce_only=true`、`metrics_owner_id`、`strategy_id` metadata，便于 Orders 归因与 Risk active exit order 检测。
- 代码锚点：
  - `/Users/chenyu/work/opensource/algo-trader/src/risk_service/routes/evaluation.py`
  - `/Users/chenyu/work/opensource/algo-trader/src/risk_service/service.py`

### 2.4 Orders 服务职责
- 现状：负责合约组装与 IB 提交、接收 IB 更新、维护成交与费用/盈亏字段。
- Orders 落库时以 `metrics_owner_id` 作为最终 `strategy` 身份；如果上游提交的 `strategy` 与 `metrics_owner_id` 不一致，持久化结果必须使用 `metrics_owner_id`，并保留 `workflow_id` 等追踪字段。
- Orders 不在 live runtime 中兼容或修复历史身份漂移；历史数据如需修复必须走独立数据修复任务。
- 代码锚点：
  - `/Users/chenyu/work/opensource/algo-trader/src/orders/service.py`
  - `/Users/chenyu/work/opensource/algo-trader/src/orders/repository.py`
  - `/Users/chenyu/work/opensource/algo-trader/src/server/orders.py`

## 3. 本轮修正项（代码已落地）

### 3.1 风控主责收敛到 Risk（当 evaluator 可用）
- 文件：`/Users/chenyu/work/opensource/algo-trader/src/strategy/orders_client.py`
- 变更：
  - `self._risk_evaluator` 可用时，不再使用本地 `risk_manager.assess_order` 作为主裁决。
  - “仓位不可用”本地硬拦截只在无 evaluator 的降级模式下启用。

### 3.2 Risk 评估调用改为 fail-closed
- 文件：`/Users/chenyu/work/opensource/algo-trader/src/strategy/orders_client.py`
- 变更：
  - Risk 评估异常不再放行订单，改为拒单并返回 `Risk service unavailable during order evaluation`。

### 3.3 `current_position` 允许空值，交由 Risk 侧回填
- 文件：
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy_service/application.py`
  - `/Users/chenyu/work/opensource/algo-trader/src/server/risk.py`
- 变更：
  - Strategy -> Risk 请求中的 `current_position` 改为可空。
  - Strategy 无法可靠取仓位时传 `None`，Risk 服务使用自身状态回填（fallback position）进行评估。

## 4. 当前端到端订单流（详细）

```mermaid
flowchart TD
    A["Market Data"] --> B["Strategy Runner: on_market_event / generate_orders"]
    B --> C["Guardrail (Global Entry Gate)"]
    C --> D["StrategyOrderExecutor"]

    D --> E["Risk Evaluate API: /risk/evaluate/order"]
    E -->|"permitted=false"| F["Reject + Risk Log"]
    E -->|"permitted=true"| G["Submit to Orders Service"]

    G --> H["Orders Service: build contract + submit to IB"]
    H --> I["IB order/execution updates"]
    I --> J["Orders persist status/fills/commission/pnl"]

    B --> K["Exit Intent (close/reverse signal)"]
    K --> L["Risk Exit Engine: intent/rule processing"]
    L --> M["Risk submits reduce/close order to Orders"]
    M --> H
```

## 5. 职责边界（执行口径）

1. Guardrail（全局）
- 主责：开仓前置拦截与全局行为约束（时段、DQ、流动性等）。
- 不主责：资产级止盈止损/退出参数管理。

2. Exit Engine（资产级）
- 主责：单资产退出、止损止盈、反向信号退出参数。
- 与 Guardrail 协同：避免重复门槛；退出参数优先放在 Exit Engine。

3. Strategy
- 主责：策略计算与信号生成、信号冷却、发送风控评估请求。
- 非主责：最终风控裁决。

4. Risk
- 主责：风控裁决与退出执行；对退出信号可直接下发 Orders。
- Spec Risk/EE owner：只接受 `spec-deployment:<deploymentId>`。
- 非主责：在 deployment 身份缺失时猜测或兜底生成交易身份。

5. Orders
- 主责：交易执行与执行后状态/费用/盈亏事实维护。
- 主责：强制 `strategy == metrics_owner_id` 的订单归因一致性。
- 非主责：把 `workflow_id` 当作策略归因 owner。

## 6. 仍需注意的实现细节

1. 开仓信号链路当前是“Strategy 调 Risk 评估后由 Strategy 调 Orders 下单”；
并非“Risk 统一代发所有订单”。这不影响 Risk 作为裁决方，但下单入口仍分为两条：
- 开仓/加仓：Strategy -> Orders（前置有 Risk Evaluate）
- 退出引擎触发：Risk -> Orders

2. 若后续希望严格收敛为“所有订单都由 Risk 代发”，建议二期新增统一 `risk/submit` 编排接口，再让 Strategy 改为只投递信号，不直接触达 Orders。

## 7. 关键代码索引

- Strategy 主循环与信号生成：
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy/runner.py`
- Strategy 订单执行与风险校验：
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy/orders_client.py`
- Strategy -> Risk 评估注入：
  - `/Users/chenyu/work/opensource/algo-trader/src/strategy_service/application.py`
- API 网关 Risk 客户端模型：
  - `/Users/chenyu/work/opensource/algo-trader/src/server/risk.py`
- Risk 评估路由：
  - `/Users/chenyu/work/opensource/algo-trader/src/risk_service/routes/evaluation.py`
- Risk 退出执行与下单队列：
  - `/Users/chenyu/work/opensource/algo-trader/src/risk_service/service.py`
- Orders 执行与订单指标回写：
  - `/Users/chenyu/work/opensource/algo-trader/src/orders/service.py`
  - `/Users/chenyu/work/opensource/algo-trader/src/orders/repository.py`
