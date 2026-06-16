# Order Runner Exit Protection 使用说明

## 目标

减少止损退出时从触发价到成交价之间的额外损失。由于 IB 当前只允许使用 `MKT` / `LMT`，系统不会提交 broker stop / take-profit / bracket 真实订单；止盈止损仍由 EE 表达为退出意图，再由通用 Order Runner 按 `order.v2.exitProtection` 编译为 `LMT` 或经人工批准后的 `MKT`。

## Spec 配置

Order Spec 必须使用 `order.v2`，并包含以下关键字段：

```json
{
  "schemaVersion": "order.v2",
  "mode": "paper_or_research_only",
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
        "requiresHumanReview": true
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

## 灰度开关

Risk service 使用以下环境变量控制真实运行：

```bash
ORDER_RUNNER_EXIT_PROTECTION_ENABLED=false
ORDER_RUNNER_EXIT_PROTECTION_SHADOW_MODE=true
ORDER_RUNNER_EXIT_PROTECTION_SYMBOL_ALLOWLIST=
ORDER_RUNNER_EXIT_PROTECTION_DEPLOYMENT_ALLOWLIST=
```

推荐启用顺序：

1. 保持默认关闭，先确认 preset/workflow 已保存 `order.v2.exitProtection`。
2. 开启 shadow：
   ```bash
   ORDER_RUNNER_EXIT_PROTECTION_ENABLED=true
   ORDER_RUNNER_EXIT_PROTECTION_SHADOW_MODE=true
   ORDER_RUNNER_EXIT_PROTECTION_SYMBOL_ALLOWLIST=MNQ
   ```
3. 查看 `/risk/exit/summary?symbol=MNQ&include_details=true` 中的 `orderRunnerExitProtection`。
4. 人工确认 planned limit、attempts、realized slippage ticks 合理后，切换 live LMT：
   ```bash
   ORDER_RUNNER_EXIT_PROTECTION_ENABLED=true
   ORDER_RUNNER_EXIT_PROTECTION_SHADOW_MODE=false
   ORDER_RUNNER_EXIT_PROTECTION_SYMBOL_ALLOWLIST=MNQ
   ```
5. 若只允许某个 spec deployment 启用，使用：
   ```bash
   ORDER_RUNNER_EXIT_PROTECTION_DEPLOYMENT_ALLOWLIST=42
   ```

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

## Market Fallback 审批

默认不允许自动从 LMT fallback 到 MKT。若 spec 设置：

```json
"marketFallback": {
  "enabled": true,
  "requiresHumanReview": true
}
```

runner 会先返回 `review_required`，不会提交 MKT。人工审批后才允许该 `intentId` 使用 MKT fallback：

```bash
curl -X POST "http://127.0.0.1:8103/risk/exit/order-runner/fallback-approvals" \
  -H "Content-Type: application/json" \
  -d '{
    "intentId": "dt-1",
    "approvedBy": "operator",
    "reason": "manual emergency approval",
    "symbol": "MNQ",
    "orderSpecId": "order.mnq.exit.v1"
  }'
```

主程序代理路径：

```bash
curl -X POST "http://127.0.0.1:8000/risk/exit/order-runner/fallback-approvals" \
  -H "Content-Type: application/json" \
  -d '{"intentId":"dt-1","approvedBy":"operator","reason":"manual emergency approval","symbol":"MNQ"}'
```

查看审批记录：

```bash
curl "http://127.0.0.1:8103/risk/exit/order-runner/fallback-approvals"
```

## Studio 前端入口

云端 Studio 前端入口：

```text
http://127.0.0.1:5174
```

在 `Workspace` 中打开目标 workflow 后：

1. 打开 `Order Spec` 编辑器。
2. 在 `Exit Protection Runner` 区域配置 `Exit protection`、`Allowed order types`、`Pre-exit ticks`、`Initial slippage ticks`、retry 参数与 `Market fallback`。
3. 在 `Market Fallback Approval` 区域录入 `Intent ID`、`Approved by`、可选 `Symbol / Order spec ID / Reason`，点击 `Approve`。
4. 使用 `Refresh` 查看最近审批记录。
5. 保存 workflow 后，backtest/simulation/live runtime 都读取同一份 `workflow.runtimeSpecs.orderSpec.exitProtection`。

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
