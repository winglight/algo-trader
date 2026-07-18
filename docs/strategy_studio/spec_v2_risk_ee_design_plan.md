# Strategy Studio SPEC V2 Risk / Exit Engine 设计与开发计划

## 1. 背景与目标

云端 Strategy Studio 独立部署，不能依赖本地 `risk`、`simulation` 或 `exit engine` 服务接口读取风控和退出规则。风控与 EE 规则必须作为 Strategy SPEC V2 的一部分，由云端 Studio 负责编辑、校验、打包和发布，由本地 Strategy Spec runtime / Risk 服务 / Exit Engine 按同一份 SPEC 执行。

本设计目标：

- 定义 `RiskManagementSpecV2`、`ExitEngineSpecV2` 与兼容旧资产级 EE 的 `LegacyAssetEESpec`。
- 支持策略级风控与策略级 EE，作为 SPEC V2 主线。
- 保留旧资产级 EE，包装为兼容 SPEC，仅作为旧策略与缺省兜底。
- 明确策略级规则与资产级规则冲突时的优先级：策略级优先，资产级自动停用或 shadow。
- 明确云端 Studio、本地 SPEC 策略服务、本地 Risk 服务、本地 Exit Engine 的职责边界。
- 补齐云端 workflow designer、本地 spec 策略页面、preset/workflow agent prompt、历史 preset/workflow 升级、未来 simulation spec 扩展的开发计划。

## 2. 当前实现基线

当前已有能力：

- Studio workflow 已有 `runtimeSpecs.riskSpec`、`runtimeSpecs.eeSpec`、`runtimeSpecs.orderSpec` 字段。
- `StrategySpecDocument` 当前包含 `riskManagementSpec`，但没有正式的 `exitEngineSpec`。
- workflow 导出 StrategySpec 时，只把 `runtimeSpecs.riskSpec` 映射到 `riskManagementSpec`。
- Studio 前端已有简化默认值 `DEFAULT_RISK_SPEC` / `DEFAULT_EE_SPEC`，但只是 JSON 编辑思路，不适合用户按规则模板操作。
- Risk 服务已有资产级/全局风险规则、`strategy_exit`、exit template、exit intent、`/risk/spec-summary` 等接口。
- 旧 EE 当前主要支持 Fixed RR、ATR、Trail ATR，且语义上偏资产级。

关键代码位置：

- `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/strategy_spec.py`
- `cloud/backend/src/strategy_studio_service/schemas.py`
- `cloud/backend/src/strategy_studio_service/service.py`
- `cloud/backend/src/strategy_studio_service/workflow_engine.py`
- `src/risk_service/routes/spec.py`
- `src/risk_service/routes/exit_engine.py`
- `src/risk_service/service.py`
- `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx`

## 3. 核心设计原则

### 3.1 SPEC 先行

所有风控、EE、未来 simulation 配置必须先定义 SPEC，再由云端 Studio 和本地 runtime 围绕 SPEC 实现。云端 Studio 不直接读取本地运行态配置作为设计时依赖。

允许云端 Studio 内置模板库、preset、agent prompt 生成 SPEC；不允许通过调用本地 Risk/Simulation 接口来补全 SPEC。

### 3.2 策略级优先

规则选择顺序：

```text
Strategy-level Risk/EE
> Legacy Asset-level Risk/EE
> Global Risk
> Reject / No action according to explicit policy
```

当同一 `workflowId + strategyId + symbol` 同时存在策略级和资产级定义：

- 策略级定义生效。
- 资产级定义不删除，但运行态标记为 `shadowed_by_strategy_spec`。
- 审计事件必须记录 `strategy_rule_overrode_asset_rule` 或 `strategy_ee_overrode_asset_ee`。

### 3.3 兜底必须显式

项目默认禁止隐式 fallback。这里的旧资产级兜底是业务明确要求，因此必须通过 SPEC 中的 `fallbackPolicy` 显式声明。

如果 `fallbackPolicy.whenStrategyRiskMissing` 或 `fallbackPolicy.whenStrategyEEMissing` 未声明，本地 runtime 必须拒绝执行缺少关键配置的 SPEC V2 策略，而不是静默使用旧规则。

### 3.4 风控与 EE 职责拆分

```text
Risk Management
  - 开仓前 / 订单前风控
  - 账户、策略、订单、仓位限制
  - 是否允许下单、是否降级、是否阻断

Exit Engine
  - 已有仓位后的退出、减仓、移动止损、保本、止盈
  - 策略持仓级 state machine

Orders
  - 实际下单、撤单、改单、成交确认
```

EE 中的 Risk Layer 是 position-level exit risk，不等同于 Risk 服务的 pre-entry/order risk。

## 4. SPEC V2 总体结构

`StrategySpecDocument` 需要扩展为：

```json
{
  "apiVersion": "winglight.trade/v0",
  "kind": "StrategySpec",
  "metadata": {},
  "dataSubscriptionSpec": {},
  "stageGraphSpec": {},
  "riskManagementSpec": {},
  "exitEngineSpec": {},
  "orderSpec": {},
  "simulationSpec": {},
  "executionWiringSpec": {}
}
```

其中：

- `riskManagementSpec`：策略级、资产级、全局风控规则声明。
- `exitEngineSpec`：策略级 EE 与旧资产级 EE 兼容声明。
- `orderSpec`：订单执行模式、限价/市价策略、滑点保护。
- `simulationSpec`：本阶段预留，未来纳入 workflow 配置与本地运行。

## 5. RiskManagementSpecV2

### 5.1 顶层结构

```json
{
  "schemaVersion": "risk.v2",
  "riskSpecId": "risk.mnq_trend_v2",
  "enabled": true,
  "mode": "strategy_first",
  "scope": "strategy",
  "target": {
    "workflowId": "workflow_mnq_trend",
    "strategyId": "mnq_trend_tracker",
    "symbols": ["MNQ"],
    "assetClass": "future"
  },
  "fallbackPolicy": {
    "whenStrategyRiskMissing": "use_legacy_asset_risk",
    "whenSameSymbolConflicts": "strategy_overrides_asset",
    "whenRuleUnsupported": "reject_spec",
    "emitAuditEvent": true
  },
  "rules": {
    "preEntry": [],
    "order": [],
    "position": [],
    "account": []
  },
  "arbitration": {
    "decisionPolicy": "most_restrictive",
    "allowDegrade": true,
    "blockOnCritical": true
  },
  "telemetry": {
    "emitDecisionTrace": true,
    "emitRuleBreakdown": true
  }
}
```

### 5.2 风控规则类别

#### Pre-entry rules

用于策略产生信号后、订单创建前。

预定义规则：

- `time_window_gate`：交易时间窗口。
- `daily_trade_limit`：策略每日最大交易次数。
- `loss_streak_gate`：连续亏损后暂停。
- `market_data_freshness_gate`：行情过期阻断。
- `trend_alignment_gate`：多周期趋势一致性。
- `regime_filter_gate`：震荡/趋势环境过滤。
- `entry_location_gate`：入场位置过差时阻断或降级。
- `event_blackout_gate`：CPI/FOMC 等事件窗口禁入。

#### Order rules

用于订单参数与下单前保护。

预定义规则：

- `max_order_quantity`：单笔最大数量。
- `max_notional`：单笔最大名义金额。
- `max_risk_per_trade`：单笔最大风险金额或 R。
- `slippage_guard`：最大滑点 ticks / pct。
- `stale_quote_reject`：报价过期拒绝。
- `limit_price_band`：限价偏离 last/bid/ask 上限。
- `duplicate_order_guard`：重复订单保护。
- `cooldown_after_order`：下单冷却。

#### Position rules

用于持仓层面的风控，和 EE Risk Layer 不冲突。Position rules 更偏 Risk 服务统一风控，EE Risk Layer 偏退出动作。

预定义规则：

- `max_open_positions`：策略最大持仓数。
- `max_symbol_position`：单资产最大持仓。
- `max_strategy_exposure`：策略总敞口。
- `max_unrealized_loss`：浮亏保护。
- `max_position_age`：最大持仓时间。
- `reduce_on_risk_score`：风险分数升高时减仓。

#### Account rules

用于账户级保护。

预定义规则：

- `daily_max_loss`：日内最大亏损。
- `max_drawdown`：最大回撤。
- `max_margin_usage`：保证金使用率。
- `global_halt`：全局停机。
- `loss_streak_days`：连续亏损日暂停。

### 5.3 风控决策输出

Risk 服务针对订单输出统一决策：

```json
{
  "decisionId": "risk-decision-20260529-001",
  "workflowId": "workflow_mnq_trend",
  "strategyId": "mnq_trend_tracker",
  "specHash": "sha256...",
  "symbol": "MNQ",
  "decision": "degrade",
  "actions": [
    {
      "type": "reduce_quantity",
      "from": 3,
      "to": 1,
      "reason": "max_risk_per_trade"
    }
  ],
  "matchedRules": [
    {
      "ruleId": "max_risk_per_trade.default",
      "severity": "warning",
      "result": "degrade"
    }
  ],
  "audit": {
    "fallbackUsed": false,
    "shadowedAssetRules": ["MNQ:asset_risk.default"]
  }
}
```

允许的 decision：

- `allow`
- `degrade`
- `block`
- `halt_strategy`
- `halt_account`

## 6. ExitEngineSpecV2

### 6.1 顶层结构

```json
{
  "schemaVersion": "ee.v2",
  "eeSpecId": "ee.mnq_trend_layered_v2",
  "enabled": true,
  "mode": "strategy_first",
  "strategyEESpec": {},
  "legacyAssetEESpec": {},
  "fallbackPolicy": {
    "whenStrategyEEMissing": "use_legacy_asset_ee",
    "whenSameSymbolConflicts": "strategy_overrides_asset",
    "whenRuleUnsupported": "reject_spec",
    "emitAuditEvent": true
  }
}
```

### 6.2 StrategyEESpec

```json
{
  "scope": "strategy_position",
  "target": {
    "workflowId": "workflow_mnq_trend",
    "strategyId": "mnq_trend_tracker",
    "symbols": ["MNQ"],
    "positionScope": "strategy_symbol_position"
  },
  "runtime": {
    "evaluationFrequency": "on_bar_close",
    "timeframe": "5m",
    "priceSource": "last",
    "allowIntrabarRiskExit": true,
    "allowIntrabarProfitUpdate": false
  },
  "layers": {
    "risk": {},
    "profit": {},
    "state": {}
  },
  "arbitration": {
    "decisionPolicy": "highest_priority",
    "profitLayerMayOnlyTightenRisk": true,
    "oneCloseActionPerEvaluation": true
  },
  "telemetry": {
    "emitDecisionTrace": true,
    "emitStateSnapshot": true
  }
}
```

### 6.3 LegacyAssetEESpec

旧资产级 EE 暂时继续在本地 simulation/exit service 中设置和实现，但必须包装为 SPEC：

```json
{
  "schemaVersion": "legacy_asset_ee.v1",
  "scope": "asset",
  "compatibilityMode": true,
  "source": "local_simulation_service",
  "supportedModes": ["fixed_rr", "atr", "trail_atr"],
  "activation": {
    "onlyWhenStrategyEEMissing": true
  }
}
```

Legacy 规则只服务：

- 旧策略服务。
- SPEC V2 未定义策略级 EE 且 `fallbackPolicy` 明确允许的情况。

## 7. EE 规则模板预定义

### 7.1 Layer-level 原子规则模板

#### `hard_stop.fixed_points`

用途：固定点数止损。

```json
{
  "ruleId": "hard_stop.fixed_points",
  "layer": "risk",
  "type": "hardStop",
  "enabled": true,
  "params": {
    "mode": "fixed_points",
    "value": 20,
    "unit": "points",
    "orderType": "stop_market"
  }
}
```

运行实现：

- Long：`stopPrice = entryPrice - value`
- Short：`stopPrice = entryPrice + value`
- 若 current price 穿越 stop，生成 `CLOSE_POSITION`。

#### `hard_stop.atr_multiple`

用途：ATR 倍数止损。

```json
{
  "ruleId": "hard_stop.atr_multiple",
  "layer": "risk",
  "type": "hardStop",
  "enabled": true,
  "params": {
    "mode": "atr_multiple",
    "atrPeriod": 14,
    "atrMultiplier": 2.0,
    "timeframe": "5m",
    "orderType": "stop_market"
  }
}
```

运行实现：

- 从策略实际订阅的 timeframe 获取 ATR，不允许自动降级到 `1m` 聚合。
- 缺少 ATR 数据时，根据 `fallbackPolicy.whenRuleUnsupported` 拒绝 SPEC 或冻结 EE，不静默改用固定止损。

#### `max_unrealized_loss.points`

用途：实时浮亏保护。

```json
{
  "ruleId": "max_unrealized_loss.points",
  "layer": "risk",
  "type": "maxUnrealizedLoss",
  "enabled": true,
  "params": {
    "value": 30,
    "unit": "points",
    "action": "exit_position"
  }
}
```

运行实现：

- Risk 服务根据 `position.avgCost`、`market.last`、方向、合约 multiplier 计算浮亏。
- 命中后优先级高于 profit layer。

#### `time_stop.not_profitable`

用途：超过指定 bars 且未盈利时退出。

```json
{
  "ruleId": "time_stop.not_profitable",
  "layer": "risk",
  "type": "timeStop",
  "enabled": true,
  "params": {
    "maxHoldingBars": 12,
    "onlyIfNotProfitable": true,
    "action": "exit_position"
  }
}
```

运行实现：

- EE state 记录 `entryTime`、`entryBarIndex`。
- `holdingBars >= maxHoldingBars` 且 `unrealizedPnl <= 0` 时 close。

#### `stale_data.freeze_or_exit`

用途：行情过期保护。

```json
{
  "ruleId": "stale_data.freeze_or_exit",
  "layer": "risk",
  "type": "staleDataExit",
  "enabled": true,
  "params": {
    "maxDataAgeSeconds": 10,
    "action": "freeze_or_exit",
    "exitIfPositionOpen": false
  }
}
```

运行实现：

- paper/backtest 默认 freeze + audit。
- live 如未来启用，必须由 SPEC 显式声明是否 exit。

#### `take_profit.rr`

用途：固定 RR 止盈。

```json
{
  "ruleId": "take_profit.rr",
  "layer": "profit",
  "type": "takeProfit",
  "enabled": true,
  "params": {
    "mode": "risk_reward",
    "rr": 2.0,
    "action": "exit_position",
    "orderType": "limit"
  }
}
```

运行实现：

- 需要 initial risk。initial risk 来自 hard stop 或显式 `initialRiskPoints`。
- 若无法计算 initial risk，SPEC validation 报错。

#### `partial_take_profit.rr_ladder`

用途：分批止盈。

```json
{
  "ruleId": "partial_take_profit.rr_ladder",
  "layer": "profit",
  "type": "partialTakeProfit",
  "enabled": true,
  "params": {
    "levels": [
      { "atRR": 1.5, "closePercent": 0.5 },
      { "atRR": 2.5, "closePercent": 0.25 }
    ]
  }
}
```

运行实现：

- EE state 记录每个 level 是否已触发，保证 once-only。
- closePercent 基于当前剩余仓位计算。
- 与 close_position 冲突时，close_position 优先。

#### `break_even.after_rr`

用途：达到指定 R 后移动止损到保本或带 offset。

```json
{
  "ruleId": "break_even.after_rr",
  "layer": "profit",
  "type": "breakEven",
  "enabled": true,
  "params": {
    "activateAtRR": 1.0,
    "offset": 1,
    "unit": "points",
    "onceOnly": true
  }
}
```

运行实现：

- Long 新 stop 不得低于已有 stop。
- Short 新 stop 不得高于已有 stop。
- Profit layer 只能收紧风险，不能放宽风险。

#### `trailing_stop.atr`

用途：ATR trailing。

```json
{
  "ruleId": "trailing_stop.atr",
  "layer": "profit",
  "type": "trailingStop",
  "enabled": true,
  "params": {
    "activateAtRR": 1.5,
    "mode": "atr",
    "atrPeriod": 14,
    "atrMultiplier": 2.0,
    "timeframe": "5m",
    "monotonic": true
  }
}
```

运行实现：

- Long 维护 MFE high watermark，候选 stop = high watermark - ATR * multiplier。
- Short 维护 MFE low watermark，候选 stop = low watermark + ATR * multiplier。
- monotonic 为 true 时只能收紧。

#### `profit_giveback.percent`

用途：利润回撤退出。

```json
{
  "ruleId": "profit_giveback.percent",
  "layer": "profit",
  "type": "profitGiveback",
  "enabled": true,
  "params": {
    "activateAtRR": 1.5,
    "maxGivebackPercent": 40,
    "action": "exit_position"
  }
}
```

运行实现：

- state 记录 MFE。
- 当前利润从 MFE 回撤超过比例后 exit。

#### `reverse_signal.reduce_then_close`

用途：反向信号退出。

```json
{
  "ruleId": "reverse_signal.reduce_then_close",
  "layer": "state",
  "type": "reverseSignal",
  "enabled": true,
  "params": {
    "policy": "reduce_then_close",
    "minHoldSeconds": 60,
    "cooldownSeconds": 120,
    "confirmTicks": 2,
    "maxTriggersPerWindow": 2,
    "windowSeconds": 600,
    "minFavorablePnl": 0
  }
}
```

运行实现：

- 由策略信号或 EE signal node 输入反向信号。
- state layer 负责确认、冷却、触发次数限制。
- policy 为 `reduce_only`、`close_only`、`reduce_then_close`、`ignore`。

### 7.2 策略类型模板

#### `ee_template.scalping_fixed_rr`

适用：短线 scalping，快速止损止盈。

默认规则：

- `hard_stop.fixed_points`
- `take_profit.rr`
- `time_stop.not_profitable`
- `stale_data.freeze_or_exit`

推荐默认参数：

```json
{
  "templateId": "ee_template.scalping_fixed_rr",
  "params": {
    "timeframe": "1m",
    "hardStopPoints": 8,
    "takeProfitRR": 1.5,
    "maxHoldingBars": 8
  }
}
```

#### `ee_template.intraday_trend_atr_trailing`

适用：日内趋势跟踪。

默认规则：

- `hard_stop.atr_multiple`
- `break_even.after_rr`
- `trailing_stop.atr`
- `profit_giveback.percent`
- `stale_data.freeze_or_exit`

推荐默认参数：

```json
{
  "templateId": "ee_template.intraday_trend_atr_trailing",
  "params": {
    "timeframe": "5m",
    "atrPeriod": 14,
    "hardStopAtr": 2.0,
    "breakEvenAtRR": 1.0,
    "trailActivateAtRR": 1.5,
    "trailAtr": 2.0,
    "maxGivebackPercent": 45
  }
}
```

#### `ee_template.breakout_partial_profit`

适用：突破策略，先锁定部分利润，再跟踪剩余仓位。

默认规则：

- `hard_stop.atr_multiple`
- `partial_take_profit.rr_ladder`
- `break_even.after_rr`
- `trailing_stop.atr`

推荐默认参数：

```json
{
  "templateId": "ee_template.breakout_partial_profit",
  "params": {
    "hardStopAtr": 1.8,
    "partialLevels": [
      { "atRR": 1.25, "closePercent": 0.33 },
      { "atRR": 2.0, "closePercent": 0.33 }
    ],
    "breakEvenAtRR": 1.0,
    "trailActivateAtRR": 2.0,
    "trailAtr": 2.5
  }
}
```

#### `ee_template.mean_reversion_time_stop`

适用：均值回归，强调时间止损和固定目标。

默认规则：

- `hard_stop.fixed_points`
- `take_profit.rr`
- `time_stop.not_profitable`
- `profit_giveback.percent`

推荐默认参数：

```json
{
  "templateId": "ee_template.mean_reversion_time_stop",
  "params": {
    "hardStopPoints": 15,
    "takeProfitRR": 1.2,
    "maxHoldingBars": 10,
    "maxGivebackPercent": 35
  }
}
```

#### `ee_template.news_event_emergency`

适用：新闻或事件驱动，强调异常保护。

默认规则：

- `hard_stop.fixed_points`
- `max_unrealized_loss.points`
- `stale_data.freeze_or_exit`
- `emergency_exit.engine_or_order_error`
- 可选 `take_profit.rr`

#### `ee_template.legacy_asset_compatibility`

适用：兼容旧资产级 EE。

默认规则：

- 映射现有 Fixed RR、ATR、Trail ATR。
- 不生成 strategy-level state machine。
- 仅在 `fallbackPolicy.whenStrategyEEMissing = use_legacy_asset_ee` 时使用。

## 8. Risk 服务运行实现设计

### 8.1 新增运行时 Registry

Risk 服务新增 `SpecRiskRuntimeRegistry`：

```text
key: risk:spec_runtime:{workflow_id}:{strategy_id}:{spec_hash}
value:
  - riskManagementSpec
  - exitEngineSpec
  - activatedAt
  - sourcePackageKey
  - status
```

本地 Strategy Spec Service 消费 `studio.spec.deploy` 后，向 Risk 服务注册或通过 Redis 发布注册事件。

### 8.2 Effective Config Resolver

新增 resolver：

```text
resolve_effective_risk(context):
  if context.workflow_id/strategy_id/spec_hash has StrategyRiskSpec:
    return strategy spec rules + shadow matching asset rules
  if fallbackPolicy allows legacy asset risk:
    return legacy asset risk
  return reject_missing_strategy_risk

resolve_effective_ee(context):
  if context.workflow_id/strategy_id/spec_hash has StrategyEESpec:
    return strategy ee + shadow matching asset ee
  if fallbackPolicy allows legacy asset ee:
    return LegacyAssetEESpec
  return reject_missing_strategy_ee
```

### 8.3 Order 风控链路

```text
Strategy Spec Runtime
  -> produce OrderIntent
  -> Risk Service evaluate_order_v2(context + orderIntent + strategy spec identity)
  -> allow/degrade/block
  -> Orders Service
```

`OrderEvaluationContextV2` 必须包含：

- `workflowId`
- `strategyId`
- `specHash`
- `symbol`
- `side`
- `quantity`
- `orderType`
- `limitPrice`
- `marketSnapshot`
- `accountSnapshot`
- `positionSnapshot`
- `signalContext`
- `decisionTraceId`

### 8.4 Position / EE 运行链路

```text
Market/Account/Order updates
  -> Risk Service position snapshot
  -> Exit Engine evaluate(strategyEESpec or LegacyAssetEESpec)
  -> ExitDecision
  -> Risk close/reduce order guard
  -> Orders Service
```

`ExitContextV2` 必须包含：

- `workflowId`
- `strategyId`
- `specHash`
- `symbol`
- `positionSide`
- `quantity`
- `avgCost`
- `entryTime`
- `marketSnapshot`
- `bar`
- `indicators`
- `latestStrategySignal`
- `eeState`
- `decisionTraceId`

### 8.5 EE State Store

新增 state key：

```text
risk:ee_state:{workflow_id}:{strategy_id}:{symbol}:{position_id}
```

状态字段：

- `phase`: `ARMED` / `BREAKEVEN` / `TRAILING` / `PARTIAL_TAKEN` / `EXITED`
- `entryPrice`
- `initialRiskPoints`
- `currentStopPrice`
- `currentTakeProfitPrice`
- `mfe`
- `mae`
- `highWatermark`
- `lowWatermark`
- `triggeredRuleIds`
- `lastDecisionAt`

### 8.6 Arbitration

同一轮评估可能多个规则命中。统一优先级：

```text
emergency_exit
> stale_data_exit configured as exit
> hard_stop
> max_unrealized_loss
> time_stop
> reverse_signal close
> profit_giveback
> take_profit
> partial_take_profit
> break_even
> trailing_stop
> no_action
```

限制：

- 每轮最多一个 `CLOSE_POSITION`。
- `CLOSE_POSITION` 优先于 `REDUCE_POSITION` 和 `MOVE_STOP`。
- Profit layer 的 `MOVE_STOP` 必须满足 monotonic 收紧。
- 同一 rule 的 once-only 触发由 state 保证。

## 9. 后端 API 设计

### 9.1 Studio 服务

新增/调整：

- `GET /strategy-studio/spec-templates/risk`
- `GET /strategy-studio/spec-templates/ee`
- `POST /strategy-studio/specs/validate-risk-ee`
- `POST /strategy-studio/workflows/{workflow_id}/migrate-spec-v2`
- `POST /strategy-studio/presets/{preset_id}/migrate-spec-v2`
- `POST /strategy-studio/specs/preview-effective-runtime`

`preview-effective-runtime` 只基于 SPEC 计算，不调用本地 Risk/Simulation。

### 9.2 本地 Risk 服务

新增/调整：

- `POST /risk/spec-runtime/register`
- `DELETE /risk/spec-runtime/{workflow_id}/{strategy_id}/{spec_hash}`
- `POST /risk/evaluate-order-v2`
- `POST /risk/evaluate-exit-v2`
- `GET /risk/spec-runtime/effective`
- `GET /risk/spec-runtime/conflicts`

现有 `/risk/spec-summary` 保留，但应扩展返回：

- `strategySpecs`
- `legacyAssetSpecs`
- `shadowedAssetRules`
- `effectivePolicy`

### 9.3 Strategy Spec Service

新增：

- SPEC 部署后注册 Risk/EE runtime。
- SPEC 停止或版本切换时撤销旧 runtime。
- Symbol override 时生成新的 runtime overlay，不直接修改云端原始 preset。

## 10. 云端 Studio 前端设计

### 10.1 Workflow Designer 新增区域

在 workflow editor 中新增 `Runtime Rules` 面板，拆成：

- `Risk`
- `Exit Engine`
- `Order`
- `Simulation (Reserved)`
- `Raw SPEC`

### 10.2 Risk 表单设计

#### 风控模式选择

用户先选择模式：

- `Minimal Guardrails`：基础订单保护。
- `Intraday Strategy Risk`：日内策略风控。
- `Trend Strategy Risk`：趋势策略风控。
- `Scalping Risk`：短线高频/剥头皮风控。
- `News/Event Risk`：事件驱动风控。
- `Custom`：高级 JSON/YAML。

#### 表单字段

基础区：

- Enabled
- Scope: strategy / asset compatibility / global
- Symbols
- Asset class
- Timeframe
- Fallback policy

Pre-entry：

- Allowed sessions
- Max trades per day
- Cooldown after loss
- Trend alignment required
- Market regime filter
- Entry location max extension
- Event blackout windows

Order：

- Max order quantity
- Max notional
- Max risk per trade
- Slippage ticks
- Quote staleness seconds
- Limit price band

Position：

- Max open positions
- Max symbol position
- Max strategy exposure
- Max unrealized loss
- Max holding time

Account：

- Daily max loss
- Max drawdown
- Margin usage limit
- Global halt behavior

### 10.3 EE 表单设计

#### EE 模板选择

用户先选择：

- Fixed RR Scalping
- Intraday ATR Trailing
- Breakout Partial Profit
- Mean Reversion Time Stop
- News/Event Emergency
- Legacy Asset Compatibility
- Custom Layered EE

#### Layered 编辑器

Risk Layer：

- Hard stop mode: fixed points / percent / ATR / structure
- Max unrealized loss
- Time stop
- Stale data action
- Emergency exit

Profit Layer：

- Take profit: RR / fixed points / ATR / partial ladder
- Break-even trigger
- Trailing stop: ATR / fixed trail / percent
- Profit giveback
- Near target adaptive exit

State Layer：

- Phase activation rules
- Reverse signal policy
- Min hold seconds
- Cooldown
- Once-only triggers
- Max triggers per window

Arbitration：

- Decision priority preview
- Profit layer may only tighten risk
- One close action per evaluation

### 10.4 表单与 Raw SPEC 双向同步

要求：

- 表单生成 SPEC。
- Raw SPEC 修改后反向解析表单。
- 解析失败时保留 Raw SPEC，并显示错误，不丢用户输入。
- 保存 workflow 前必须跑 `validate-risk-ee`。

### 10.5 本地 `/spec-runtime` 页面修改功能

本地 workflow / SPEC 的风控和 EE 修改入口统一放在 `/spec-runtime` 页面实现。主页面上的 spec 策略详情弹窗只负责展示和快速跳转，不作为主要编辑入口。

当前 `/spec-runtime` 的 `SPEC Detail` 只展示基础信息和两个 JSON：

- `Version Registry`
- `Import Diagnostics`

这两个 JSON 对用户判断和操作本地策略意义较低，后续可以隐藏或折叠到高级诊断里，不再占用默认详情区域。

#### 页面信息架构

`/spec-runtime` 的选中 package 详情区调整为：

- `Overview`：package key、schema、source、latest version、updated、lifecycle。
- `Runtime Rules`：展示当前版本的 Risk / EE / Order / Simulation Reserved 摘要。
- `Deployments`：展示每个 deployment 的运行状态、版本、symbol override、runtime override 摘要。
- `Diagnostics`：折叠展示 Version Registry、Import Diagnostics、Compatibility Snapshot、Deployment Validation。

#### Risk / EE 默认只读展示

默认展示卡片，不直接进入编辑态：

Risk 卡片：

- `schemaVersion`
- `mode`
- `scope`
- `target symbols`
- `fallbackPolicy`
- `preEntry/order/position/account` 规则数量
- 关键规则摘要，例如 max risk per trade、max trades per day、max open positions、daily max loss
- 当前 deployment 是否存在本地 overlay

EE 卡片：

- `schemaVersion`
- `mode`
- `strategyEESpec` 是否启用
- `legacyAssetEESpec` 是否启用
- `fallbackPolicy`
- EE template 名称
- Risk / Profit / State layer 规则数量
- 关键规则摘要，例如 hard stop、take profit、break-even、trailing stop、time stop

#### 编辑入口

每张卡片提供 `Edit Risk` / `Edit EE` 按钮。点击后弹窗编辑，不能直接在详情区 inline 修改，避免误操作。

编辑弹窗要求：

- 默认进入结构化表单。
- 支持切换到 Raw JSON/YAML。
- 编辑前展示当前生效来源：`base spec` / `deployment overlay` / `legacy fallback`。
- 修改后先保存为 draft，不立即影响运行。
- 保存时调用后端 validator。
- validator 通过后，用户必须选择：
  - `Create new deployment`
  - `Update selected deployment`
  - `Save package version only`

#### 生效模型

Risk / EE 修改不能直接改变正在运行的 deployment。必须通过新建或更新 deployment 生效。

推荐后端语义：

```text
Edit Risk/EE
  -> validate local spec patch
  -> create new package version or deployment overlay
  -> create/update deployment
  -> restart or hot-reload runtime according to runtime capability
```

运行中的 deployment：

- 如果 runtime 支持热更新，可以 `update deployment + runtime reload`。
- 如果不支持热更新，UI 必须提示需要 stop/start 或重建 deployment。
- 所有修改生成 `deploymentVersion`，便于回滚。

#### Symbol override 与规则联动

当用户在 `/spec-runtime` 的 deployment 中修改 symbol override，页面必须提示 Risk / EE 可能需要同步调整。

联动流程：

- 读取 base symbol 与 target symbol。
- 展示受影响参数：
  - tick size
  - multiplier
  - max risk per trade
  - order quantity
  - hard stop points / percent / ATR
  - take profit RR / points
  - trailing ATR timeframe / multiplier
  - slippage ticks
- 提供三种选项：
  - `Keep values`
  - `Scale by contract metadata`
  - `Manual edit`
- 生成 `runtimeOverride.riskOverrides` / `runtimeOverride.eeOverrides`，而不是直接改原始 cloud spec。

建议 overlay 结构：

```json
{
  "symbolOverride": "NQ",
  "riskOverrides": {
    "rules.order.max_risk_per_trade.params.value": 200
  },
  "eeOverrides": {
    "layers.risk.hardStop.params.value": 20
  },
  "overrideReason": "symbol_changed_from_MNQ_to_NQ"
}
```

#### 后端配套接口

本地前端需要对应后端能力：

- `GET /specs/versions/{version_id}/risk-ee-summary`
- `POST /specs/versions/{version_id}/risk-ee/validate`
- `POST /specs/versions/{version_id}/risk-ee/patch`
- `POST /specs/deployments/{deployment_id}/risk-ee/overlay`
- `POST /specs/deployments/{deployment_id}/risk-ee/apply`
- `GET /specs/deployments/{deployment_id}/effective-risk-ee`

接口返回必须包含：

- `baseSpecHash`
- `effectiveSpecHash`
- `riskSummary`
- `eeSummary`
- `overlay`
- `validationIssues`
- `requiresDeploymentUpdate`
- `supportsHotReload`

### 10.6 主页面 Spec 策略详情弹窗展示

主页面上的 spec 策略详情弹窗位于 `SpecStrategyDetailModal`。该弹窗需要展示风控、EE 和相关日志，但不承担完整编辑功能。

#### 信息布局重设计

当前基础信息和绩效统计使用长表格，占用空间过大。需要改为更紧凑的 summary layout，为 Risk / EE 展示留出空间。

推荐布局：

```text
Header
  Strategy name / status / symbol / runtime profile / start-stop actions

Metric Strip
  PnL | Trades | Win Rate | Max DD | Open Positions | Last Heartbeat

Compact Runtime Summary
  Deployment | Version | Run ID | Started | Spec Hash

Risk & EE
  Risk Effective Policy | Key Risk Rules | EE Template | Active Exit Layers

Runtime Logs
  Subscription | Signal | Risk | EE | Order

Recent Orders
```

基础信息压缩为 2 行 chip：

- `symbol`
- `deployment #`
- `version`
- `runtime`
- `status`
- `run id`
- `started`
- `last heartbeat`

绩效统计压缩为 metric cards：

- `Net PnL`
- `Realized`
- `Unrealized`
- `Trades`
- `Win Rate`
- `Profit Factor`
- `Max DD`

不再用 label/value 表格逐行铺满。

#### 风控信息展示

新增 `Risk` 卡片：

- effective mode：`strategy-level` / `legacy asset fallback` / `global`
- fallback 是否使用
- shadowed asset rules 数量
- order decision policy
- max risk per trade
- max open positions
- max trades per day
- daily max loss
- latest risk decision

卡片动作：

- `Open in /spec-runtime`
- `View Effective JSON`

不在该弹窗内完整编辑 Risk。

#### EE 信息展示

新增 `Exit Engine` 卡片：

- effective mode：`StrategyEESpec` / `LegacyAssetEESpec`
- EE template
- hard stop
- take profit
- break-even
- trailing stop
- time stop
- current EE phase
- current stop / target
- last exit decision

卡片动作：

- `Open in /spec-runtime`
- `View Effective JSON`

#### 风控日志展示

现有 runtime log group 有 `risk`，需要扩展显示：

- `riskDecision`
- `decisionId`
- `decisionTraceId`
- `matchedRules[]`
- `shadowedAssetRules[]`
- `fallbackUsed`
- `effectiveRiskSpecId`
- `effectiveEESpecId`
- `exitDecision`
- `eeLayer`
- `eeRuleId`
- `eePhase`

日志分组建议从：

```text
subscription | processing | signal | risk | order
```

扩展为：

```text
subscription | signal | risk | exit-engine | order
```

如果后端仍合并发布为 `risk` event，前端可以按 payload 中的 `eventName` / `eeLayer` / `exitDecision` 将 EE 事件归到 `exit-engine` 展示。

日志展示要求：

- 每条日志默认显示一行摘要。
- 展开后展示 rule breakdown。
- Block / Degrade / Exit 使用明显状态 badge。
- fallback 和 shadowed asset rule 必须显示为 warning。

#### 与 `/spec-runtime` 的跳转

详情弹窗中的 Risk / EE 卡片点击 `Open in /spec-runtime` 时：

- 跳转 `/spec-runtime?deploymentId=...&panel=risk-ee`
- 自动选中对应 package 和 deployment。
- 自动滚动到 Runtime Rules 区域。

### 10.7 本地 Spec 策略页面修改功能

本地 spec 策略页面需要支持 runtime overlay，不直接改云端原始 SPEC。

典型场景：用户把 workflow 默认 symbol `MNQ` 改为 `NQ`。

页面行为：

- 提示该变更会影响 risk/EE 参数。
- 展示 symbol-sensitive 参数：
  - tick size
  - multiplier
  - stop points
  - max risk per trade
  - max quantity
  - ATR timeframe
  - slippage ticks
- 支持三种操作：
  - `Keep original risk/EE values`
  - `Scale by contract metadata`
  - `Edit manually`
- 生成 local runtime overlay：

```json
{
  "overlayId": "local_overlay_nq_20260529",
  "baseSpecHash": "sha256...",
  "symbolOverrides": {
    "MNQ": "NQ"
  },
  "riskOverrides": {},
  "eeOverrides": {},
  "createdBy": "local_user"
}
```

限制：

- overlay 只在本地生效。
- overlay 需要重新计算 effective spec hash。
- overlay 修改必须记录审计。

## 11. Preset / Workflow Agent Prompt 修改

### 11.1 Preset schema 修改

`preset.workflow.runtimeSpecs` 必须包含：

- `riskSpec`
- `eeSpec`
- `orderSpec`
- 预留 `simulationSpec`

对于 SPEC V2 preset：

- `riskSpec.schemaVersion = risk.v2`
- `eeSpec.schemaVersion = ee.v2`
- 禁止空 `riskSpec`。
- `eeSpec` 可为空仅当 fallback policy 显式声明 `use_legacy_asset_ee`。

### 11.2 Preset authoring guide 修改

新增要求：

- 每个 preset 必须声明推荐风控模式和 EE 模板。
- 多周期策略的 EE ATR timeframe 必须与实际订阅一致。
- 不允许生成 hidden fallback。
- 若使用 legacy compatibility，必须在 preset 描述中说明。

### 11.3 Agent Prompt 模板修改

Agent 生成 preset/workflow 时必须输出：

1. Strategy intent
2. Data subscriptions
3. Stage graph
4. Risk mode selection
5. Risk SPEC JSON
6. EE template selection
7. EE SPEC JSON
8. Order SPEC JSON
9. Validation notes

Prompt 必须包含约束：

```text
You must generate explicit riskSpec and eeSpec for SPEC V2 workflows.
Do not rely on local Risk, Simulation, or Exit Engine APIs.
If using legacy asset EE compatibility, set fallbackPolicy explicitly and explain why.
Profit-layer exit rules may only tighten risk and must not widen an existing stop.
ATR/timeframe values must match actual workflow subscriptions.
```

### 11.4 Agent 修改能力

`modify-preset` 和 `modify-workflow` agent 需要支持：

- 新增/替换 risk mode。
- 新增/替换 EE template。
- 将 legacy EE 升级为 StrategyEESpec。
- 根据 symbol/timeframe 变化调整 risk/EE 参数。
- 输出 migration diff，而不是只返回整份 YAML。

## 12. SimulationSpec 预留

本阶段不实现 simulation 配置迁移，但 SPEC 需要预留：

```json
{
  "simulationSpec": {
    "schemaVersion": "simulation.v2",
    "enabled": false,
    "profiles": [],
    "fallbackPolicy": {
      "whenMissing": "skip_simulation"
    }
  }
}
```

未来目标：

- 云端 Studio workflow 中配置 simulation。
- 本地 runtime 按 `SimulationSpec` 调用本地 simulation service。
- simulation profile 与 risk/EE 使用同一套 `workflowId/strategyId/specHash`。
- dry-run/counterfactual/audit 输出与 SPEC 绑定。

当前开发需要避免把 `simulationSpec` 写死为前端临时配置，应当作为 StrategySpec 扩展字段保留。

## 13. 现有 Preset / Workflow 升级方案

### 13.1 版本升级策略

新增迁移版本：

```text
strategy_studio_spec_migration: risk_ee_v2
```

迁移对象：

- `data/strategy_studio/presets.json`
- `data/strategy_studio/workflow context.json`
- 数据库中的 `studio_preset`
- 数据库中的 workflow definitions / workflow versions

### 13.2 迁移规则

#### 已有 `runtimeSpecs.riskSpec`

- 如果是旧 `NON_OPTION_RISK_SPEC`：
  - 转为 `RiskManagementSpecV2`。
  - `maxRiskPerTrade` -> `rules.order.max_risk_per_trade`
  - `maxOpenPositions` -> `rules.position.max_open_positions`
  - `maxDailyLoss` -> `rules.account.daily_max_loss`
  - `maxTradesPerDay` -> `rules.preEntry.daily_trade_limit`

#### 已有 `runtimeSpecs.eeSpec`

- 如果是旧 `NON_OPTION_EE_SPEC` 且 `templates[0].templateId = FIXED_STOP_TAKE_PROFIT`：
  - 转为 `StrategyEESpec`，使用 `ee_template.scalping_fixed_rr` 或 `take_profit.rr + hard_stop.fixed_points`。
  - `stopLossPct` 转换为 percent hard stop。
  - `takeProfitPct` 转换为 percent take profit。

#### 缺少 `eeSpec`

- SPEC V2 workflow 默认生成：

```json
{
  "schemaVersion": "ee.v2",
  "mode": "strategy_first",
  "strategyEESpec": null,
  "legacyAssetEESpec": {
    "schemaVersion": "legacy_asset_ee.v1",
    "compatibilityMode": true
  },
  "fallbackPolicy": {
    "whenStrategyEEMissing": "use_legacy_asset_ee",
    "whenSameSymbolConflicts": "strategy_overrides_asset",
    "emitAuditEvent": true
  }
}
```

#### 缺少 `riskSpec`

- 不能静默生成过强规则。
- 对 draft workflow 可生成 `Minimal Guardrails` 并标记 `requiresReview = true`。
- 对 active workflow 必须生成 migration issue，要求人工确认后保存。

### 13.3 迁移输出

每次迁移输出：

- `migrationId`
- `sourceVersion`
- `targetVersion`
- `changedPaths`
- `warnings`
- `requiresReview`
- `beforeSpecHash`
- `afterSpecHash`

### 13.4 回滚

- Preset 通过 revision 回滚。
- Workflow 通过 workflow version 回滚。
- 本地 runtime overlay 不回写云端，删除 overlay 即可恢复 base spec。

## 14. 开发计划

### Phase 1: SPEC 与 Validator

后端：

- 在 `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/strategy_spec.py` 增加 `ExitEngineSpec`、`StrategyEESpec`、`LegacyAssetEESpec`、`SimulationSpec`。
- 扩展 `RiskManagementSpec` 为 V2，保留兼容 parser。
- 增加 risk/EE template registry。
- 增加 validator：
  - schema version
  - fallback policy
  - unsupported rule
  - timeframe subscription match
  - initial risk requirement
  - profit monotonic constraint

测试：

- 单测覆盖所有模板。
- 单测覆盖 legacy 转换。
- 单测覆盖缺失 fallback 拒绝。

### Phase 2: Studio 后端与 Preset/Agent

后端：

- workflow -> StrategySpec 导出包含 `exitEngineSpec` 和预留 `simulationSpec`。
- 新增 spec template API。
- 新增 migrate API。
- 更新 preset validation。
- 更新 preset import/save，保存 V2 runtime specs。

Agent：

- 修改 preset generation prompt。
- 修改 modify-preset / modify-workflow prompt。
- 增加 migration diff 输出。

文档：

- 更新 `preset_schema.md`。
- 更新 `ai_preset_generation_guide.md`。
- 更新 `preset_authoring_guide.md`。

### Phase 3: 云端 Studio 前端

前端：

- 新增 Runtime Rules 面板。
- Risk 表单按模式渲染。
- EE 表单按模板和 layer 渲染。
- Raw SPEC 与表单双向同步。
- 保存/部署前调用 validator。
- Preset editor 中显示 risk/EE completeness status。
- Agent dialog 中把当前 risk/EE spec 放入上下文。

### Phase 4: 本地 `/spec-runtime` 与主页面详情弹窗

本地前端：

- `/spec-runtime` 移除默认展示的 `Version Registry` 和 `Import Diagnostics`，改为折叠到 Diagnostics。
- `/spec-runtime` 新增 `Runtime Rules` 区域，默认展示 Risk / EE 摘要卡片。
- `/spec-runtime` 提供 `Edit Risk` / `Edit EE` 弹窗，支持结构化表单和 Raw JSON/YAML。
- Risk / EE 修改后必须创建或更新 deployment 才能生效。
- deployment symbol override 时，提示并支持 risk/EE 参数 keep / scale / manual edit。
- 新增 `/spec-runtime?deploymentId=...&panel=risk-ee` 定位能力。
- 主页面 `SpecStrategyDetailModal` 将基础信息改为 compact chips，将绩效统计改为 metric strip。
- 主页面 `SpecStrategyDetailModal` 新增 Risk / EE 展示卡片。
- 主页面 `SpecStrategyDetailModal` 风控日志展示 rule breakdown、fallback、shadowed asset rules、EE layer/rule/phase。

本地后端配套：

- 新增 risk/EE summary、validate、patch、overlay、apply、effective-risk-ee 接口。
- deployment 更新时递增 `deploymentVersion` 并返回 `requiresDeploymentUpdate` / `supportsHotReload`。
- runtime event payload 扩展 `effectiveRiskSpecId`、`effectiveEESpecId`、`matchedRules`、`fallbackUsed`、`shadowedAssetRules`、`eeLayer`、`eeRuleId`、`eePhase`。

测试：

- `/spec-runtime` 默认展示摘要而不是无意义 JSON。
- Risk / EE 编辑后不直接影响 running deployment。
- Update Deployment 后 effective risk/EE hash 改变。
- 主页面详情弹窗在较小宽度下仍能显示 Risk / EE 卡片和关键绩效。
- risk log 能展示 block/degrade/fallback/shadowed/exit-engine 事件。

### Phase 5: 本地 Runtime / Risk / EE

Strategy Spec Service：

- 消费部署后注册 spec runtime。
- runtime overlay 支持 symbol 修改。
- 停止策略时注销 runtime。

Risk 服务：

- 新增 SpecRiskRuntimeRegistry。
- 新增 effective resolver。
- 新增 order evaluate v2。
- 新增 exit evaluate v2。
- 新增 EE state store。
- 旧 asset EE 包装为 LegacyAssetEESpec。
- 冲突 shadow 与审计事件。

Orders：

- 接收并保存 `workflowId/strategyId/specHash/decisionTraceId`。
- 风控降级后的订单参数必须落库。

### Phase 6: 迁移与兼容

- 编写 migration script。
- 迁移 `data/strategy_studio/*.json`。
- 迁移数据库 preset/workflow。
- 生成 migration report。
- 对 active workflow 标记 requires review。
- 旧策略继续使用 legacy asset EE。

### Phase 7: 联调与验收

验收场景：

- 云端 Studio 不连接本地 Risk/Simulation，也能创建完整 SPEC V2 workflow。
- 新 preset 安装后包含 risk/EE spec。
- Agent 创建 preset 时包含 risk/EE spec。
- 策略级 risk 覆盖资产级 risk。
- 策略级 EE 覆盖资产级 EE。
- 缺少策略级 EE 且 fallback 允许时走 legacy asset EE。
- 缺少策略级 EE 且 fallback 不允许时拒绝运行。
- `/spec-runtime` 可显示并编辑本地 Risk / EE，且必须通过 deployment 生效。
- 主页面 spec 策略详情弹窗展示 compact 基础信息、绩效、Risk、EE 与相关日志。
- 本地修改 symbol 后可生成 overlay 并调整 risk/EE。
- 旧 preset/workflow 可迁移，且 migration report 可审查。

## 15. 非目标

本阶段不做：

- 云端 Studio 调用本地 Risk/Simulation 服务读取实时配置。
- live trading 放开。
- 完整 simulation spec runtime。
- 删除旧资产级 EE。
- 前端通过轮询刷新运行状态。

## 16. 关键风险

- Risk 与 EE 边界混淆：需要通过 SPEC 字段和 validator 强约束。
- 旧规则隐式 fallback：必须通过 `fallbackPolicy` 显式声明。
- Symbol 切换导致风险参数失真：本地必须提供 overlay 和 scale/edit 流程。
- Agent 生成不完整 SPEC：prompt、validator、repair loop 必须同步升级。
- 迁移 active workflow 可能改变交易语义：active workflow 迁移后必须 requires review。
