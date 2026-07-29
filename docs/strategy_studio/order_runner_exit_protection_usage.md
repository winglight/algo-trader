# Order Runner Exit Protection 使用说明

## 目标

减少止损退出时从触发价到成交价之间的额外损失。由于 IB 当前只允许使用 `MKT` / `LMT`，系统不会提交 broker stop / take-profit / bracket 真实订单；止盈止损仍由 EE 表达为退出意图，再由通用 Order Runner 按 `order.v2.exitProtection` 编译为 `LMT` 或经人工批准后的 `MKT`。

Order Spec 只适用于真实交易。Run Workflow、Backtest 与 Simulation 不读取它；历史成交模型、手续费与模拟滑点由各任务请求独立配置。Studio 仅提供三种业务模式：默认市价单、限制最大追价的可成交限价单、以及允许等待或不成交的被动挂单。

## Spec 配置

Order Spec 必须使用 `order.v2`，并包含以下关键字段：

```json
{
  "schemaVersion": "order.v2",
  "mode": "live_only",
  "defaults": {
    "orderType": "limit",
    "timeInForce": "DAY",
    "allowLiveOrders": false,
    "requiresHumanReview": true
  },
  "capabilities": {
    "allowedOrderTypes": ["MKT", "LMT"],
    "brokerSupportsStopOrders": false,
    "brokerSupportsTakeProfitOrders": false
  },
  "exitProtection": {
    "enabled": true,
    "tickSize": 0.25,
    "trigger": {
      "mode": "pre_cross",
      "priceSource": "bid_ask",
      "preExitTicks": 4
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
        "requiresHumanReview": false
      }
    }
  }
}
```

订单 7750 示例中：

- `targetStopPrice = 30931.5`
- `preExitTicks = 4`
- `tickSize = 0.25`
- `preExitPrice = 30932.5`
- `maxInitialSlippageTicks = 8`
- 初始 LONG 退出 SELL LMT floor = `30929.5`

这表示行情接近 `30932.5` 时已经允许 runner 准备退出，而不是等实际穿过 `30931.5` 后才提交市价单。

## 启用方式

Order Runner Exit Protection 是策略 spec 的一部分，不再由本地 env 灰度开关控制。

启用条件只有一个：当前策略 deployment 的 `orderSpec.exitProtection.enabled=true`。

若 `orderSpec` 缺失，或 `exitProtection.enabled=false`，Risk service 保持旧的退出下单路径。若 `exitProtection.enabled=true`，Risk service 会直接使用 common Order Runner planner 生成 LMT/MKT 订单计划。

上线前检查顺序：

1. 在云端 Studio 的 workflow 中保存完整 `runtimeSpecs.orderSpec.exitProtection`。
2. 在本地主程序 `/spec-runtime` 查看 deployment effective `Order Spec` 摘要。
3. 查看 `/risk/exit/summary?symbol=MNQ&include_details=true` 中的 `orderRunnerExitProtection` 审计与滑点。

## 查看审计与滑点

通过 Risk summary 查看：

```bash
curl "http://127.0.0.1:8103/risk/exit/summary?symbol=MNQ&include_details=true"
```

主程序代理路径：

```bash
curl "http://127.0.0.1:8000/risk/exit/summary?symbol=MNQ&include_details=true"
```

关注字段：

- `orderRunnerExitProtection.planned`
- `orderRunnerExitProtection.submitted`
- `orderRunnerExitProtection.filled`
- `orderRunnerExitProtection.shadowPlanned`
- `orderRunnerExitProtection.reviewRequired`
- `orderRunnerExitProtection.fallbackUsed`
- `orderRunnerExitProtection.avgAttempts`
- `orderRunnerExitProtection.avgRealizedSlippageTicks`
- `orderRunnerExitProtection.latest[]`

每条 latest 记录包含：

- `planId`
- `intentId`
- `orderSpecId`
- `targetStopPrice`
- `plannedLimitPrice`
- `filledPrice`
- `realizedSlippageTicks`
- `attempt`
- `fallbackUsed`
- `shadow`
- `reviewRequired`

## Market Fallback 审核策略

默认不允许自动从 LMT fallback 到 MKT。止损触发后的退出路径必须尽快提交订单，不应该等待人工逐 intent 审批。

因此 live/paper 运行时只有两种推荐配置：

1. `marketFallback.enabled=false`：limit retry 耗尽后进入 rejected / 审计状态，不自动提交 MKT。
2. `marketFallback.enabled=true` 且已在部署前完成人工审核：runner 可以在 retry 耗尽后直接提交最终 MKT，不再等待触发后的人工审批。

不建议在真实止损路径中使用触发后的人工批准流程。若 spec 设置：

```json
"marketFallback": {
  "enabled": true,
  "requiresHumanReview": true
}
```

runner 会返回 `review_required` 并停止提交最终 MKT；这只适合 shadow/research 或人工复盘，不适合已经触发止损的 live 紧急退出。

## 前端入口

云端 Studio 只负责 workflow spec 编辑：

```text
http://127.0.0.1:5174
```

在 `Workflows` 中打开目标 workflow 后：

1. 打开 `Order Spec` 编辑器。
2. 在 `Exit Protection Runner` 区域配置 `Exit protection`、`Allowed order types`、`Pre-exit ticks`、`Initial slippage ticks`、retry 参数与 `Market fallback`。
3. 保存 workflow 后，backtest/simulation/live runtime 都读取同一份 `workflow.runtimeSpecs.orderSpec.exitProtection`。

本地主程序 `/spec-runtime` 负责 deployment effective spec 查看与运行态核对：

```text
http://127.0.0.1:5173/spec-runtime
```

在 deployment detail 中查看 `Risk / Exit Engine / Order Spec / Simulation Spec` 四组摘要，确认当前 deployment 生效的 Order Runner 和 simulation 配置。

## EE 退出触发时机

`workflow.runtimeSpecs.eeSpec` 通过每条 EE rule 的 `params.triggerMode` 控制触发时机。缺省仍是 `realtime_price`，以兼容旧策略。

- Protective Exit：`hard_stop.*`、`take_profit.*` 默认 `realtime_price`，可声明 `orderLink=broker_side_oco_preferred`，但 IB 实盘仍由 Order Runner 转成 MKT/LMT。
- Managed Exit：`break_even.after_rr` 激活、`trailing_stop.atr` 更新 stop level 默认 `bar_close_confirmed`；`monitorTimeframe` 默认 workflow primary timeframe。stop level 一旦更新，穿越执行仍实时触发。
- Strategy Exit：反向信号和趋势失效使用 `bar_close_confirmed`；time exit 使用 `bar_count` 或 `fixed_time`。

Cloud Studio backtest/simulation 与本地 live runner 读取同一份 `runtimeSpecs.eeSpec`。云端回放按 primary bar close confirmed 评估非实时规则；本地 live runtime 只有收到明确 confirmed timeframe 上下文时才评估非实时规则。

## Cloud Studio 共用说明

Cloud Studio 的 backtest 和 simulation 会从 `workflow.runtimeSpecs.orderSpec.exitProtection` 读取同一份配置，并调用同一个 common Order Runner planner：

- live runtime adapter: `live`
- backtest runtime adapter: `backtest`
- simulation runtime adapter: `simulation`

Preset/workflow migration 的默认 `build_default_order_spec()` 已包含 `exitProtection`。LLM 新增/修改 preset/workflow 的模板也已要求生成 `order.v2`、`MKT/LMT`、`exitProtection.trigger/execution`，并禁止生成 broker stop/take-profit/bracket 真实订单。

## 验证命令

后端目标测试：

```bash
source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh
conda activate py311
pytest \
  tests/risk_service/test_order_runner_exit_protection_integration.py \
  tests/common/test_order_spec_defaults.py \
  tests/llm/test_prompt_templates.py \
  tests/common/test_order_runner_exit_protection.py \
  tests/orders/test_list_orders_command_id_filter.py \
  tests/strategy_studio_service/test_backtest_runner.py::test_order_spec_exit_protection_uses_common_runner_plan_in_backtest \
  tests/strategy_studio_service/test_backtest_runner.py::test_order_spec_exit_protection_backtest_retry_without_fallback_keeps_position_open \
  tests/strategy_studio_service/test_backtest_runner.py::test_order_spec_exit_protection_backtest_market_fallback_can_fill_after_retries \
  tests/strategy_studio_service/test_simulation_runner.py::test_order_spec_exit_protection_uses_common_runner_plan_in_simulation \
  tests/strategy_studio_service/test_simulation_runner.py::test_order_spec_exit_protection_augments_monte_carlo_stress
```

Cloud Studio 前端 build：

```bash
docker exec -w /app/frontend-studio algo-trader-frontend-studio npm run build
```
