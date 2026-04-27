# Exit Engine 架构设计（方案A：净目标持仓聚合）

## 1. 目标
- 统一 DOM/Candle 策略退出逻辑到 Risk Service Exit Engine。
- 策略只产出入场信号与退出意图，不直接发平仓订单。
- 支持资产级退出参数维护（SL/TP），并实时可观测。

## 2. 核心原则
- 单一退出决策入口：`RiskService`。
- 账户净持仓作为执行基准，策略信号作为意图输入。
- 风控优先级：`HardRisk > SL > ReverseIntent > TP/Trailing`。
- 同资产多策略冲突按“净目标”聚合处理（方案A）。

## 3. 逻辑分层
- 策略层：
  - 产出 entry signal。
  - 产出 exit intent（反向信号、平仓意图）。
- 风控层（Exit Engine）：
  - 维护资产级退出设置（SL/TP/offset）。
  - 聚合 signal/intent、持仓、行情，形成退出动作。
  - 维护统计与审计日志。
- 执行层：
  - 通过 Orders Service 发单。
  - 冷却与去重防止重复平仓。

## 4. 数据流
1. Strategy -> `/risk/exit/intents` 上报意图。
2. 运维/前端 -> `/risk/exit/settings` 维护资产退出参数。
3. Exit Engine 读取持仓与行情状态，触发事件与订单。
4. 前端通过 `/risk/exit/summary` 读取运行状态、统计、日志。

## 5. 可观测性要求
- 资产级统计：
  - `strategy_signals_processed`
  - `exit_price_updates`
  - `risk_events`
  - `triggered_orders`
  - `intercepted_orders`
  - `blocked_orders`
- 资产级状态：当前持仓、均价、行情价、SL/TP。
- 资产级日志：意图接收、风控触发、订单触发/拦截。

## 6. 运行与回退
- 第一阶段默认禁用策略侧主动退出：
  - Guardrails 只做入场门槛，不合成退出单。
  - Candle 基类默认关闭本地 base-exit。
- 失败回退：
  - 可按策略/资产恢复旧退出路径（开关化）。
