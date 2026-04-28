下面是一份基于 **方案 B** 的完整设计方案：

> **Strategy Studio 作为统一控制平面：负责 Workflow / SPEC / Preset / 配置版本 / 仿真编排 / 发布绑定 / 运行状态查看 / 人工审批入口。**
> **Simulation、Risk、Exit Engine、Order、Strategy Runtime 仍然作为独立执行能力存在。**

这不是简单把 `/exit-engine` 页面塞进 Studio，而是把原本分散的：

* 风控配置；
* 概率仿真；
* Exit Engine；
* Order 行为；
* Strategy 绑定；
* 运行时状态；
* 配置变更日志；
* 人工审批；
* 策略启停；
* DOM / Candle 策略运行；

统一到 **Workflow + SPEC + Preset + Runtime Binding** 的体系中。

---

# 1. 总体结论

## 推荐方案

采用：

```text
Strategy Studio Control Plane
+
Independent Runtime Services
```

也就是：

```text
Strategy Studio
  管理 SPEC / Workflow / Preset / 版本 / 仿真任务 / 发布绑定 / 状态观察 / 审批

Simulation Service
  执行概率仿真、回测、Monte Carlo、参数评估

Strategy Runtime Service
  执行已发布 workflow，而不是直接运行硬编码策略

Risk Service
  执行 risk SPEC

Exit Engine Service
  执行 exit SPEC

Order Service
  执行 order SPEC

Audit Service
  收集运行状态、配置变更、策略事件、风控事件、订单事件
```

核心变化是：

> **Strategy Service 未来不再是“运行具体策略代码”的服务，而是“执行 SPEC / Workflow 的容器”。**

---

# 2. 目标架构

## 2.1 服务职责划分

```text
┌──────────────────────────────────────────────┐
│              Strategy Studio                  │
│                                              │
│  - Workflow Designer                          │
│  - Preset Manager                             │
│  - SPEC Editor                                │
│  - Simulation Launcher                        │
│  - Runtime Binding Manager                    │
│  - Config Version Manager                     │
│  - Approval Center                            │
│  - Runtime Status Viewer                      │
│  - Audit Viewer                               │
└──────────────────────────────────────────────┘
                    │
                    │ publish workflow version
                    ▼
┌──────────────────────────────────────────────┐
│           Strategy Runtime Service            │
│                                              │
│  - Load Workflow SPEC                         │
│  - Execute node DAG                           │
│  - Subscribe market data                      │
│  - Run signal logic                           │
│  - Call Risk / Exit / Order services          │
│  - Emit runtime events                        │
└──────────────────────────────────────────────┘
        │              │              │
        ▼              ▼              ▼
┌─────────────┐ ┌─────────────┐ ┌─────────────┐
│ Risk Service│ │ Exit Engine │ │ Order Service│
└─────────────┘ └─────────────┘ └─────────────┘
        │              │              │
        └──────────────┴───────┬──────┘
                               ▼
                      ┌────────────────┐
                      │  Audit Service │
                      └────────────────┘

┌──────────────────────────────────────────────┐
│            Simulation Service                 │
│                                              │
│  - Backtest                                  │
│  - Probability Simulation                     │
│  - Monte Carlo                               │
│  - Config Recommendation                      │
│  - Simulation Result                          │
└──────────────────────────────────────────────┘
```

---

# 3. 为什么采用方案 B，而不是彻底合并？

## 3.1 方案 B 的定义

方案 B 是：

> **页面、配置、SPEC、Preset、发布、绑定、仿真入口合并到 Strategy Studio；但是计算和运行时执行保持独立服务。**

也就是用户体验上是一个统一平台：

```text
Strategy Studio
  → 设计 workflow
  → 配置 risk / simulation / exit / order
  → 运行仿真
  → 查看结果
  → 生成配置变更
  → 人工批准
  → 发布到策略
  → 查看运行状态
  → 查看审计日志
```

但系统实现上仍然保持：

```text
Simulation Service 负责算
Risk Service 负责风控
Exit Engine 负责退出
Order Service 负责下单
Strategy Runtime 负责执行 workflow
Audit Service 负责记录
```

## 3.2 优点

| 维度       | 优点                                |
| -------- | --------------------------------- |
| 用户体验     | 所有策略设计、风控、仿真、发布集中在 Studio         |
| 系统稳定性    | 仿真计算不会拖垮 Studio                   |
| 扩展性      | Simulation 可以独立扩容为 worker         |
| 运行安全     | Studio 不在实时交易关键路径上                |
| 可审计性     | 每次发布、配置变更、审批、启停都有版本记录             |
| 迁移友好     | 现有 DOM / Candle 策略可以逐步转成 workflow |
| Agent 友好 | Agent 可以生成 preset，而不是直接改运行时策略     |

## 3.3 核心原则

```text
Studio 是控制平面，不是交易执行平面。
Simulation 是计算引擎，不是配置主人。
Strategy Runtime 是 workflow 执行容器，不是策略代码集合。
Risk / Exit / Order 是运行时执行服务，不是 Studio 内部函数。
```

---

# 4. 运行时状态与配置变更如何在 Studio 中可见？

你指出的关键问题是：

> Workflow 发布并绑定策略后，如果 Studio 只能看到设计时配置，看不到运行时状态，那么它就不能作为真正的控制平面。

所以需要补充 **Runtime Observability** 设计。

---

## 4.1 需要看到哪些运行时信息？

至少包括五类：

### 第一类：Workflow 绑定状态

```text
workflow_id
workflow_version
binding_id
strategy_instance_id
runtime_service
symbol
account_mode
paper/live
enabled/paused/stopped/error
last_heartbeat_at
last_signal_at
last_order_at
```

### 第二类：配置版本状态

```text
当前运行的 data_spec_version
当前运行的 signal_spec_version
当前运行的 risk_spec_version
当前运行的 exit_spec_version
当前运行的 order_spec_version
当前运行的 deployment_spec_version
```

### 第三类：配置变更日志

例如：

```text
2026-04-27 10:15
Simulation run #238 建议将 max_position 从 2 降为 1
原因：最近 30 天 risk_of_ruin 超过阈值
状态：已自动应用
新版本：risk_spec_v7
```

或者：

```text
2026-04-27 11:03
Simulation run #241 建议将 max_position 从 1 提高到 2
原因：expectancy 恢复，drawdown 降低
状态：等待人工批准
```

### 第四类：运行时事件

包括：

```text
signal.generated
risk.allowed
risk.rejected
risk.position_reduced
exit.intent_created
exit.plan_updated
order.submitted
order.filled
order.rejected
workflow.paused
workflow.resumed
config.changed
simulation.completed
approval.required
```

### 第五类：人工批准事项

例如：

```text
增加最大仓位
放宽最大浮亏
从 paper 切换 live
启用新 order spec
开启自动下单
修改 Exit Engine 高风险参数
```

---

# 5. 运行时状态展示的三个入口设计

你提到三个可能入口：

1. 策略详情弹窗；
2. Audit 页面；
3. 通知 / Agent 聊天框中做人工批准。

这三者不是互斥关系，而应该分工。

---

## 5.1 策略详情弹窗：用于“当前状态总览”

适合展示当前绑定策略的简洁状态。

### 推荐内容

在 Strategy Studio 的 workflow 或 strategy binding 列表中，点击某个策略实例，弹出详情：

```text
Strategy Runtime Detail Modal
```

包含：

```text
基本状态
- 策略名称
- workflow version
- runtime status
- symbol
- account mode
- last heartbeat
- last signal
- last order

当前配置
- Risk SPEC version
- Exit SPEC version
- Order SPEC version
- Simulation baseline result

最近事件
- 最近 20 条关键事件
- 最近风控拒绝原因
- 最近配置变更
- 最近仿真建议

快捷操作
- Pause
- Resume
- Run Simulation
- View Audit
- View Config Diff
- Rollback Version
```

### 优点

* 用户查看某个策略时最快；
* 不需要跳转；
* 适合展示“现在怎么样”；
* 适合手动 pause / resume / rerun simulation。

### 缺点

* 不适合深度排查；
* 不适合展示大量日志；
* 不适合复杂审计。

### 结论

**必须做。**
它是 Studio 成为控制平面的基础入口。

---

## 5.2 Audit 页面：用于“完整追溯与问题分析”

Audit 页面适合做全量事件流和跨服务追踪。

### 推荐内容

Audit 页面按这些维度过滤：

```text
workflow_id
binding_id
strategy_instance_id
symbol
event_type
time_range
spec_version
simulation_run_id
order_id
risk_decision_id
```

展示事件链：

```text
Signal Generated
 → Risk Decision
 → Exit Intent
 → Execution Plan
 → Order Submitted
 → Fill / Reject
 → Position Update
 → Exit Update
```

以及配置链：

```text
Simulation Result
 → Recommendation
 → Config Proposal
 → Approval Decision
 → New SPEC Version
 → Deployment
 → Runtime Reload
```

### 示例事件链

```text
10:00:01 signal.generated
10:00:01 risk.allowed
10:00:02 exit.intent_created
10:00:02 order.plan_created
10:00:03 order.submitted
10:00:04 order.filled
10:05:12 exit.stop_updated
10:11:30 order.closed
```

### 优点

* 适合深度排查；
* 适合复盘；
* 适合查看跨服务链路；
* 适合找 bug；
* 适合研究策略为什么失效。

### 缺点

* 信息量大；
* 对日常用户太重；
* 不适合作为唯一入口。

### 结论

**必须做，但不是主要操作入口。**
它是系统可靠性和复盘的底座。

---

## 5.3 通知 / Agent 聊天框：用于“需要人工批准的操作”

人工批准不适合只藏在 Audit 页面里。
因为用户可能不会主动看 Audit。

更合理的是：

```text
Approval Center + Notification + Agent Chat
```

三层组合。

---

## 5.4 人工批准推荐方案

### 第一层：Approval Center

Studio 中提供一个统一页面：

```text
Approvals
```

展示所有待处理事项：

```text
- Increase max_position from 1 to 2
- Switch workflow from paper to live
- Loosen max_drawdown from 5% to 8%
- Apply new exit engine rule
- Deploy workflow version v12
```

每条 approval 显示：

```text
变更内容
触发来源
风险等级
推荐理由
配置 diff
simulation 结果
影响范围
Approve / Reject / Modify
```

### 第二层：通知

在 Studio 顶部通知中提醒：

```text
3 approvals pending
1 strategy paused automatically
2 simulation runs failed acceptance policy
```

### 第三层：Agent 聊天框

Agent 不是唯一审批入口，但可以作为解释和辅助决策入口。

例如：

```text
Agent: Simulation 建议将 MNQ Momentum 的 max_position 从 1 提高到 2。
原因是最近 180 天仿真 expectancy 提高到 0.22，max_drawdown 低于阈值。
但这是增加风险暴露，需要人工批准。
是否批准？
```

用户可以问：

```text
为什么建议提高仓位？
如果不批准会怎样？
最近 30 天表现如何？
有没有更保守的选择？
```

Agent 给出解释，但最终批准动作仍然写入 Approval Center 的记录。

---

## 5.5 三种入口的取舍建议

| 入口              | 用途             | 是否必须 | 推荐程度 |
| --------------- | -------------- | ---- | ---- |
| 策略详情弹窗          | 当前状态总览、快捷操作    | 必须   | 高    |
| Audit 页面        | 完整追溯、复盘、排障     | 必须   | 高    |
| Notification    | 提醒用户处理关键事项     | 必须   | 高    |
| Approval Center | 集中处理人工批准       | 必须   | 高    |
| Agent 聊天框       | 解释、辅助决策、自然语言批准 | 推荐   | 中高   |

最终建议：

```text
日常状态看策略详情弹窗
深度问题看 Audit 页面
人工批准进 Approval Center
关键事项通过 Notification 提醒
复杂解释交给 Agent Chat
```

---

# 6. SPEC 与 Node 的总体设计

## 6.1 SPEC 分层

不要做一个巨大的 `strategy_spec`。
应该拆成多个 SPEC。

```text
Workflow SPEC
Data SPEC
Feature SPEC
Signal SPEC
Risk SPEC
Simulation SPEC
Exit Engine SPEC
Order SPEC
Deployment SPEC
Audit SPEC
```

每个 SPEC 都可以作为一个或多个 node 的配置来源。

---

## 6.2 Node 的基本结构

统一 node schema：

```json
{
  "node_id": "risk_guardrail_1",
  "node_type": "risk.guardrail",
  "name": "Basic Guardrail",
  "inputs": [
    "signal_1",
    "account_state_1",
    "position_state_1"
  ],
  "output": "risk_decision",
  "spec_ref": {
    "spec_type": "risk_spec",
    "spec_version": "risk_spec_v3"
  },
  "runtime": {
    "service": "risk-service",
    "mode": "remote"
  }
}
```

重要原则：

```text
Node 是 workflow 的结构单元。
SPEC 是 node 的配置内容。
Runtime service 是 node 的执行者。
```

---

# 7. SPEC / Node 的可行组合方式

下面重点遍历合理组合。

---

## 7.1 最小 Candle 策略组合

适合 MNQ 5m / QQQ 5m / SPY 15m 等。

```text
Market Data Node
 → Candle Feature Node
 → Signal Logic Node
 → Risk Guardrail Node
 → Position Sizing Node
 → Exit Engine Node
 → Order Intent Node
 → Order Execution Node
```

### 对应 SPEC

```text
Data SPEC
Feature SPEC
Signal SPEC
Risk SPEC
Exit SPEC
Order SPEC
Deployment SPEC
```

### 用途

* 均线策略；
* ORB 策略；
* ADX 趋势策略；
* HMA slope 策略；
* ATR breakout 策略。

---

## 7.2 Candle + Simulation 验证组合

```text
Market Data Node
 → Feature Node
 → Signal Node
 → Risk Node
 → Exit Node
 → Simulation Node
 → Deployment Gate Node
```

### 用途

在发布前自动判断：

```text
是否通过仿真？
是否允许绑定策略？
是否只能 paper？
是否需要降低仓位？
```

### 示例规则

```text
如果 expectancy < 0，不允许部署
如果 max_drawdown > 8%，只允许 paper
如果 risk_of_ruin > 3%，自动降低 max_position
```

---

## 7.3 Candle + Trend Filter + Risk 组合

```text
Market Data Node
 → Feature Node
 → Trend Filter Node
 → Signal Node
 → Risk Guardrail Node
 → Position Sizing Node
 → Exit Engine Node
 → Order Node
```

### 用途

适合你常讨论的：

```text
ADX > 40 才允许趋势策略入场
HMA slope 向上才允许做多
1h trend 与 5m signal 同向才允许开仓
```

### 说明

Trend Filter 可以作为 Risk 前置节点，也可以作为 Signal 的输入。

推荐定位：

```text
趋势过滤属于 filter，不属于 risk。
但是它的输出可以参与 risk decision。
```

---

## 7.4 Multi-Timeframe 组合

```text
Market Data 5m Node
Market Data 1h Node
        │
        ▼
Feature 5m Node
Feature 1h Node
        │
        ▼
Regime / Trend Context Node
        │
        ▼
Signal Node
 → Risk Node
 → Exit Node
 → Order Node
```

### 用途

例如：

```text
1h 判断大方向
5m 找入场点
ATR 判断止损距离
ADX 判断趋势强度
```

### 合理性

非常适合 Strategy Studio，因为多个数据源和多个 feature 输入用 workflow 表达很自然。

---

## 7.5 DOM 策略组合

DOM 策略不能强行用 Candle 流程表达。
它应该是另一种 data + feature + signal 组合。

```text
DOM Data Node
 → Order Book Feature Node
 → Liquidity Filter Node
 → DOM Signal Node
 → Risk Guardrail Node
 → Micro Exit Engine Node
 → Order Node
```

### DOM 策略典型输入

```text
bid depth
ask depth
imbalance
spread
last trade
microprice
book pressure
pulling/stacking
volume burst
```

### DOM 策略适合的 Exit

```text
tick stop
max hold seconds
spread widening exit
book imbalance reversal exit
instant flatten
```

所以 DOM 策略的 Exit Engine 不应和 Candle 策略完全一样。

---

## 7.6 DOM + Candle Context 组合

这是更合理的高级组合。

```text
Candle Market Data Node
 → Trend Context Node
                      │
DOM Data Node          │
 → DOM Feature Node    │
 → DOM Signal Node <───┘
 → Risk Node
 → DOM Exit Engine Node
 → Order Node
```

### 用途

例如：

```text
只在 5m 趋势向上时接受 DOM 做多信号
只在 ATR 足够大时启用 DOM scalping
只在非震荡状态下启用盘口突破策略
```

这比单纯 DOM 信号更稳。

---

## 7.7 News / LLM + Risk 组合

未来可以支持：

```text
Market Data Node
News Node
Position State Node
Account State Node
        │
        ▼
LLM Context Node
 → LLM Signal Node
 → Confidence Gate Node
 → Risk Node
 → Order Intent Node
```

### 风控重点

LLM 策略必须加更严格的 Risk SPEC：

```text
max_position = 1
manual approval required
paper only by default
max daily loss very low
no auto live
```

---

## 7.8 Options 策略组合

针对 QQQ / SPY options：

```text
Underlying Data Node
 → IV Rank / IV Percentile Node
 → Options Chain Node
 → Greeks Node
 → Strategy Selector Node
 → Risk Node
 → Exit Engine Node
 → Order Node
```

### Options 风控不同点

```text
max premium risk
max theta decay
max vega exposure
min open interest
min volume
max bid-ask spread
avoid earnings / FOMC
```

因此 Options 需要扩展 risk spec，而不是复用 futures 风控。

---

## 7.9 Simulation 驱动自动治理组合

```text
Workflow Runtime Metrics Node
 → Scheduled Simulation Node
 → Simulation Result Node
 → Config Recommendation Node
 → Approval Policy Node
 → Config Proposal Node
 → Deployment Control Node
```

### 用途

每天或每周自动评估策略是否应该继续运行。

例如：

```text
最近 30 天仿真失败
 → 自动暂停策略

最近 7 天连续亏损超过阈值
 → 自动降低仓位

最近 180 天仿真恢复
 → 建议提高仓位，但需要人工批准
```

---

# 8. Preset 设计

## 8.1 Preset 的定位

Preset 不是已发布 workflow。
Preset 是可重复生成 workflow 的模板。

```text
Preset
 → Generate Workflow Draft
 → User Edit
 → Run Simulation
 → Publish Version
 → Bind Strategy Runtime
```

这样 Agent 生成策略时，优先生成 Preset，而不是直接生成可执行 workflow。

原因：

* 防止误删；
* 方便版本化；
* 可以多次生成不同变体；
* 适合做策略研究；
* 适合参数扫描。

---

## 8.2 Preset 基本结构

```json
{
  "preset_id": "mnq_candle_trend_atr_exit_v1",
  "name": "MNQ Candle Trend with ATR Exit",
  "asset_class": "futures",
  "symbols": ["MNQ"],
  "workflow_template": {},
  "spec_templates": {
    "data_spec": {},
    "feature_spec": {},
    "signal_spec": {},
    "risk_spec": {},
    "exit_spec": {},
    "simulation_spec": {},
    "order_spec": {},
    "deployment_spec": {}
  },
  "parameters": [
    {
      "name": "timeframe",
      "default": "5m",
      "allowed_values": ["1m", "5m", "15m"]
    },
    {
      "name": "max_position",
      "default": 1
    }
  ]
}
```

---

## 8.3 推荐内置 Preset 列表

### Preset 1：最小 Candle 策略

```text
Candle Basic Signal Preset
```

组合：

```text
Market Data
 → Feature
 → Signal
 → Risk Guardrail
 → Fixed RR Exit
 → Order
```

适合 demo 和系统验证。

---

### Preset 2：MNQ 5m 趋势策略

```text
MNQ 5m Trend Following Preset
```

组合：

```text
MNQ 5m candles
 → HMA / EMA / ADX
 → Trend Filter
 → Signal
 → ATR Risk
 → ATR Exit
 → Bracket Order
```

默认：

```text
ADX > 25
max_position = 1
ATR stop = 1.2x
TP = 2.4x ATR
```

---

### Preset 3：MNQ 5m ADX 强趋势策略

```text
MNQ ADX40 Strong Trend Preset
```

组合：

```text
5m Candle
 → ADX Node
 → HMA Slope Node
 → Signal Node
 → Risk Node
 → Exit Node
```

默认：

```text
ADX > 40 才允许入场
HMA slope 同向
max trades per day = 3
```

---

### Preset 4：ATR Regime Exit 策略

```text
ATR Regime Exit Preset
```

组合：

```text
Signal
 → Volatility Regime Node
 → Conditional Exit Engine
```

规则：

```text
ATR < 5 使用固定 RR
5 <= ATR < 12 使用 ATR SL/TP
ATR >= 12 降低仓位并使用更紧止损
```

---

### Preset 5：DOM Scalping 策略

```text
DOM Scalping Preset
```

组合：

```text
DOM Data
 → Book Imbalance
 → Liquidity Filter
 → DOM Signal
 → Tick Risk
 → Micro Exit
 → Order
```

默认：

```text
max_position = 1
max_hold_seconds = 90
spread too wide reject
book reversal flatten
```

---

### Preset 6：DOM + Candle Context 策略

```text
DOM with Candle Context Preset
```

组合：

```text
5m Trend Context
DOM Signal
 → Combined Gate
 → Risk
 → Exit
 → Order
```

默认：

```text
只在 candle trend 同向时接受 DOM 信号
```

---

### Preset 7：Simulation-Gated Deployment

```text
Simulation Gated Deployment Preset
```

组合：

```text
Workflow
 → Simulation
 → Acceptance Policy
 → Deployment Gate
```

默认：

```text
expectancy > 0
risk_of_ruin < 3%
max_drawdown < 8%
否则不允许发布 live
```

---

### Preset 8：Auto Risk Reduction

```text
Auto Risk Reduction Preset
```

组合：

```text
Runtime Metrics
 → Scheduled Simulation
 → Recommendation
 → Auto Risk Reduction
```

允许自动执行：

```text
降低仓位
暂停策略
降低最大日亏
```

不允许自动执行：

```text
提高仓位
放宽止损
切换 live
```

---

### Preset 9：QQQ / SPY Options IV Strategy

```text
Options IV Regime Preset
```

组合：

```text
Underlying Data
 → IV Percentile
 → Options Chain
 → Greeks Filter
 → Signal
 → Premium Risk
 → Options Exit
 → Order
```

默认：

```text
IV percentile > 75 偏卖方策略
IV percentile < 30 偏买方策略
max premium risk
min volume / OI
```

---

# 9. Demo 策略设计：MNQ 5m 简单趋势策略

用一个简单策略作为 demo：

```text
MNQ 5m candle trend strategy
```

## 9.1 策略逻辑

```text
当 5m close > EMA20
且 HMA slope > 0
且 ADX > 25
生成 long signal

当 close < EMA20
且 HMA slope < 0
且 ADX > 25
生成 short signal
```

## 9.2 Workflow

```text
MarketDataNode_MNQ_5m
 → FeatureNode_EMA_HMA_ADX_ATR
 → TrendFilterNode
 → SignalNode
 → RiskGuardrailNode
 → PositionSizingNode
 → ExitEngineNode
 → OrderIntentNode
 → OrderExecutionNode
```

## 9.3 Risk SPEC

```json
{
  "risk_spec": {
    "max_position": 1,
    "max_trades_per_day": 3,
    "max_daily_loss_usd": 300,
    "max_loss_per_trade_usd": 120,
    "allow_weekend_hold": false,
    "allow_premarket": false,
    "loss_streak_control": {
      "enabled": true,
      "threshold": 3,
      "action": "reduce_position"
    }
  }
}
```

## 9.4 Exit SPEC

```json
{
  "exit_engine_spec": {
    "mode": "conditional",
    "rules": [
      {
        "name": "low_atr_fixed_rr",
        "condition": {
          "atr_5m": {
            "lt": 5
          }
        },
        "exit": {
          "mode": "fixed_rr",
          "stop_loss_points": 8,
          "take_profit_rr": 2
        }
      },
      {
        "name": "normal_atr_exit",
        "condition": {
          "atr_5m": {
            "gte": 5,
            "lt": 12
          }
        },
        "exit": {
          "mode": "atr",
          "sl_atr_multiplier": 1.2,
          "tp_atr_multiplier": 2.4
        }
      },
      {
        "name": "high_atr_reduced_risk",
        "condition": {
          "atr_5m": {
            "gte": 12
          }
        },
        "exit": {
          "mode": "atr",
          "risk_multiplier": 0.5,
          "sl_atr_multiplier": 1.0,
          "tp_atr_multiplier": 2.0
        }
      }
    ],
    "fallback": {
      "mode": "fixed_rr",
      "stop_loss_points": 10,
      "take_profit_rr": 2
    }
  }
}
```

## 9.5 Simulation SPEC

```json
{
  "simulation_spec": {
    "type": "probability_backtest",
    "data_window": "180d",
    "min_trades": 100,
    "monte_carlo_runs": 1000,
    "metrics": [
      "win_rate",
      "expectancy",
      "max_drawdown",
      "risk_of_ruin",
      "loss_streak_p95"
    ],
    "acceptance_policy": {
      "min_expectancy": 0.1,
      "max_drawdown_pct": 8,
      "max_risk_of_ruin": 0.03
    },
    "recommendation_policy": {
      "allow_auto_pause": true,
      "allow_auto_reduce_position": true,
      "allow_auto_increase_position": false
    }
  }
}
```

## 9.6 Order SPEC

```json
{
  "order_spec": {
    "broker": "IBKR",
    "asset_class": "futures",
    "contract": {
      "symbol": "MNQ",
      "exchange": "CME",
      "currency": "USD"
    },
    "entry_order": {
      "type": "MKT",
      "time_in_force": "DAY"
    },
    "bracket_order": {
      "enabled": true,
      "exit_source": "exit_engine"
    },
    "allowed_position_effects": [
      "open",
      "reduce",
      "close"
    ]
  }
}
```

---

# 10. Config Proposal 与人工批准设计

## 10.1 配置变更来源

配置变更可能来自：

```text
用户手动修改
Agent 生成建议
Simulation 生成建议
Runtime 风控触发
系统升级 migration
Preset 重新生成
```

所有变更都不要直接覆盖当前配置，而是生成：

```text
Config Proposal
```

## 10.2 Config Proposal 结构

```json
{
  "proposal_id": "proposal_001",
  "workflow_id": "mnq_trend",
  "source": "simulation",
  "source_ref": "simulation_run_238",
  "risk_level": "medium",
  "changes": [
    {
      "spec_type": "risk_spec",
      "field": "max_position",
      "from": 2,
      "to": 1
    }
  ],
  "reason": "risk_of_ruin exceeded threshold",
  "approval_policy": "auto_apply_allowed",
  "status": "applied"
}
```

## 10.3 审批策略

| 变更                | 策略   |
| ----------------- | ---- |
| 降低最大仓位            | 可自动  |
| 暂停策略              | 可自动  |
| 降低最大日亏            | 可自动  |
| 增加最大仓位            | 人工批准 |
| 放宽最大亏损            | 人工批准 |
| 切换 live           | 人工批准 |
| 启用新 order spec    | 人工批准 |
| 修改 broker/account | 人工批准 |
| 自动下单开关            | 人工批准 |

## 10.4 审批入口

推荐顺序：

```text
Notification 提醒
 → Approval Center 处理
 → Agent Chat 辅助解释
 → Audit 记录全过程
```

---

# 11. 数据库表设计建议

## 11.1 workflow 表

```text
studio_workflows
- id
- name
- description
- status
- created_at
- updated_at
```

## 11.2 workflow version 表

```text
studio_workflow_versions
- id
- workflow_id
- version
- workflow_spec_json
- created_by
- created_at
- status
```

## 11.3 spec version 表

```text
studio_spec_versions
- id
- workflow_id
- workflow_version_id
- spec_type
- spec_version
- spec_json
- checksum
- created_at
```

## 11.4 preset 表

```text
studio_presets
- id
- name
- category
- asset_class
- preset_json
- created_at
- updated_at
```

## 11.5 runtime binding 表

```text
studio_runtime_bindings
- id
- workflow_id
- workflow_version_id
- strategy_instance_id
- runtime_service
- symbol
- account_mode
- status
- deployed_at
- last_heartbeat_at
```

## 11.6 config proposal 表

```text
studio_config_proposals
- id
- workflow_id
- binding_id
- source_type
- source_ref_id
- change_json
- diff_json
- risk_level
- approval_policy
- status
- created_at
- decided_at
```

## 11.7 approval 表

```text
studio_approvals
- id
- proposal_id
- required_role
- status
- decision
- decided_by
- decided_at
- comment
```

## 11.8 simulation run 表

```text
simulation_runs
- id
- workflow_id
- workflow_version_id
- simulation_spec_version
- status
- started_at
- completed_at
- result_json
- recommendation_json
```

## 11.9 audit event 表

```text
audit_events
- id
- workflow_id
- binding_id
- strategy_instance_id
- event_type
- severity
- event_json
- trace_id
- created_at
```

---

# 12. API 设计建议

## 12.1 Studio API

```text
POST /studio/workflows
GET  /studio/workflows
GET  /studio/workflows/{id}
POST /studio/workflows/{id}/versions
POST /studio/workflows/{id}/publish

POST /studio/presets
GET  /studio/presets
POST /studio/presets/{id}/generate-workflow

POST /studio/workflows/{id}/simulation-runs
GET  /studio/workflows/{id}/simulation-runs

POST /studio/config-proposals
GET  /studio/config-proposals
POST /studio/config-proposals/{id}/approve
POST /studio/config-proposals/{id}/reject

POST /studio/runtime-bindings
GET  /studio/runtime-bindings/{id}
POST /studio/runtime-bindings/{id}/pause
POST /studio/runtime-bindings/{id}/resume
POST /studio/runtime-bindings/{id}/rollback

GET  /studio/runtime-bindings/{id}/events
GET  /studio/runtime-bindings/{id}/status
```

## 12.2 Strategy Runtime API

```text
POST /runtime/workflows/load
POST /runtime/workflows/{binding_id}/start
POST /runtime/workflows/{binding_id}/pause
POST /runtime/workflows/{binding_id}/resume
POST /runtime/workflows/{binding_id}/stop
GET  /runtime/workflows/{binding_id}/status
```

## 12.3 Simulation API

```text
POST /simulation/runs
GET  /simulation/runs/{id}
GET  /simulation/runs/{id}/result
POST /simulation/runs/{id}/recommendation
```

## 12.4 Risk API

```text
POST /risk/evaluate
POST /risk/load-spec
GET  /risk/specs/{version}
```

## 12.5 Exit Engine API

```text
POST /exit/intent
POST /exit/update
POST /exit/load-spec
GET  /exit/positions/{position_id}
```

## 12.6 Order API

```text
POST /orders/intent
POST /orders/execution-plan
POST /orders/submit
POST /orders/cancel
GET  /orders/{id}
```

---

# 13. Strategy Service 迁移为 SPEC 执行容器

这是本方案最重要的部分。

你提出：

> 策略服务以后会成为执行 SPEC 的容器，不再直接运行通过代码实现的策略。

这个方向是正确的。
但不能一步到位把所有现有策略推倒重来，必须做分阶段迁移。

---

## 13.1 当前问题

现有策略大概率是这种结构：

```text
strategy service
  - candle strategy code
  - dom strategy code
  - risk check
  - signal generation
  - maybe partial exit logic
  - maybe order submission
```

问题是：

1. 策略逻辑硬编码；
2. risk 配置分散；
3. exit 逻辑分散；
4. 难以用 Studio 可视化；
5. 难以做 workflow 级别差异化配置；
6. 难以追踪某次交易使用的是哪个配置版本；
7. Agent 难以安全生成策略；
8. backtest / live / paper 配置可能不一致。

---

## 13.2 目标结构

未来 Strategy Runtime 应该变成：

```text
Strategy Runtime
  - Workflow Loader
  - Node Executor
  - Data Subscription Manager
  - Signal Logic Sandbox
  - State Manager
  - Service Connector
  - Event Emitter
```

它不再关心“这是 DOM 策略还是 Candle 策略”，而是关心：

```text
我加载了哪个 workflow？
有哪些 node？
node 之间如何连接？
每个 node 由本地执行还是远程服务执行？
输出如何传给下一个 node？
```

---

# 14. 现有 Candle 策略迁移方案

## 14.1 Candle 策略拆解

现有 Candle 策略通常包括：

```text
数据订阅
K线处理
指标计算
信号判断
风控判断
下单
退出
日志
```

迁移后拆成：

```text
Data Node
Feature Node
Signal Node
Risk Node
Exit Node
Order Node
Audit Node
```

## 14.2 迁移映射

| 现有代码模块                   | 新 workflow node      |
| ------------------------ | -------------------- |
| 订阅 5m bars               | market_data.candle   |
| EMA / HMA / ADX / ATR 计算 | feature.technical    |
| 交易信号判断                   | signal.logic         |
| 最大仓位 / 最大亏损检查            | risk.guardrail       |
| 仓位大小                     | risk.position_sizing |
| 固定止损止盈                   | exit.fixed_rr        |
| ATR 止损止盈                 | exit.atr             |
| 下单                       | order.execution      |
| 日志                       | audit.event          |

## 14.3 第一阶段迁移方式

不要马上把策略代码全部拆成 node。
第一阶段可以做 **Legacy Strategy Wrapper Node**。

```text
Market Data Node
 → Legacy Candle Strategy Node
 → Risk Node
 → Exit Node
 → Order Node
```

Legacy Node 内部仍然调用旧代码，但输出必须标准化：

```json
{
  "signal_type": "entry",
  "side": "long",
  "confidence": 0.72,
  "symbol": "MNQ",
  "reason": {
    "ema": "bullish",
    "adx": 32,
    "hma_slope": 1.4
  }
}
```

这样先让旧策略接入 workflow，不必一次性重写。

## 14.4 第二阶段迁移方式

把旧代码中的指标计算和 signal 逻辑拆出来：

```text
Feature Node
Signal Node
```

从：

```python
if close > ema20 and adx > 25:
    buy()
```

变成：

```json
{
  "signal_logic_spec": {
    "language": "python",
    "inputs": ["features"],
    "code": "..."
  }
}
```

或者：

```json
{
  "signal_logic_spec": {
    "type": "expression",
    "long_condition": "close > ema20 and hma_slope > 0 and adx > 25",
    "short_condition": "close < ema20 and hma_slope < 0 and adx > 25"
  }
}
```

你的系统更偏向代码注入风格，所以建议优先支持：

```text
Python signal logic node
```

而不是做复杂 UI 表达式编辑器。

---

# 15. 现有 DOM 策略迁移方案

DOM 策略更特殊，不要强行用 Candle 模型迁移。

## 15.1 DOM 策略拆解

现有 DOM 策略通常包括：

```text
DOM 订阅
盘口快照处理
买卖盘深度计算
imbalance 计算
spread 判断
短线信号
快速止损
快速平仓
```

迁移后：

```text
DOM Data Node
 → DOM Feature Node
 → Liquidity Filter Node
 → DOM Signal Node
 → Risk Node
 → Micro Exit Node
 → Order Node
```

## 15.2 DOM 节点设计

### DOM Data Node

```json
{
  "node_type": "market_data.dom",
  "data_spec": {
    "symbol": "MNQ",
    "exchange": "CME",
    "depth_levels": 10,
    "snapshot_interval_ms": 250
  }
}
```

### DOM Feature Node

```json
{
  "node_type": "feature.dom",
  "feature_spec": {
    "features": [
      "bid_depth_sum",
      "ask_depth_sum",
      "imbalance_ratio",
      "spread",
      "microprice",
      "pulling_stacking"
    ]
  }
}
```

### DOM Signal Node

```json
{
  "node_type": "signal.dom",
  "signal_spec": {
    "language": "python",
    "inputs": [
      "dom_features",
      "trend_context"
    ],
    "output_schema": "trade_signal_v1"
  }
}
```

### Micro Exit Node

```json
{
  "node_type": "exit.micro",
  "exit_spec": {
    "max_hold_seconds": 90,
    "tick_stop": 8,
    "flatten_on_spread_widening": true,
    "flatten_on_imbalance_reversal": true
  }
}
```

## 15.3 DOM 迁移建议

### 第一阶段

做：

```text
Legacy DOM Strategy Node
```

让旧 DOM 策略输出标准 signal。

### 第二阶段

把 DOM feature 从旧策略里拆出来，变成标准 DOM Feature Node。

### 第三阶段

把 DOM signal 逻辑变成可配置 Signal SPEC。

### 第四阶段

把 DOM exit 逻辑从策略代码里移到 Exit Engine。

---

# 16. Strategy Runtime 的执行模型

## 16.1 Workflow Loader

启动时加载：

```text
workflow_spec
data_spec
feature_spec
signal_spec
risk_spec
exit_spec
order_spec
deployment_spec
```

并建立 DAG。

## 16.2 Node Executor

每个 node 有三种执行模式：

```text
local
remote
legacy_wrapper
```

### local

适合：

```text
简单 feature 计算
简单 signal 表达式
轻量 filter
```

### remote

适合：

```text
risk evaluation
exit engine
order execution
simulation
LLM
```

### legacy_wrapper

适合迁移期：

```text
旧 candle 策略
旧 DOM 策略
```

## 16.3 Runtime State

Runtime 需要维护：

```text
current workflow version
current node states
last node output
position state
risk state
exit state
order state
last error
heartbeat
```

并周期性发送到 Audit / Studio。

---

# 17. Runtime 状态回传设计

## 17.1 Heartbeat

Strategy Runtime 每隔固定时间发送：

```json
{
  "binding_id": "binding_001",
  "status": "running",
  "workflow_version": "v12",
  "last_signal_at": "...",
  "last_order_at": "...",
  "position_state": {
    "symbol": "MNQ",
    "position": 1,
    "avg_price": 18450.25
  },
  "risk_state": {
    "daily_pnl": -80,
    "remaining_daily_loss": 220
  }
}
```

## 17.2 Event Stream

关键事件实时写入 audit：

```json
{
  "event_type": "risk.rejected",
  "workflow_id": "mnq_trend",
  "binding_id": "binding_001",
  "node_id": "risk_guardrail_1",
  "reason": "max_trades_per_day_reached",
  "created_at": "..."
}
```

## 17.3 Studio 展示

策略详情弹窗读取：

```text
runtime status
latest heartbeat
latest events
current spec versions
current position
current risk state
```

Audit 页面读取：

```text
完整 event stream
```

---

# 18. 前端页面设计

## 18.1 Strategy Studio 主页面

页面结构：

```text
Workflow List
Preset Library
Workflow Designer
SPEC Editor
Simulation Panel
Publish / Bind Panel
Runtime Status Panel
```

## 18.2 Workflow Designer

展示 DAG：

```text
Data → Feature → Signal → Risk → Exit → Order
```

每个 node 点击后右侧显示：

```text
Node Config
SPEC JSON
Input / Output Schema
Runtime Service
Latest Output
```

## 18.3 Simulation Panel

展示：

```text
Run Simulation
Simulation History
Metrics
Recommendation
Config Proposal
Compare Versions
```

## 18.4 Runtime Status Panel

展示：

```text
绑定状态
运行状态
当前仓位
最近 signal
最近 risk decision
最近 order
最近 exit update
```

## 18.5 Approval Center

展示待批准事项：

```text
变更摘要
配置 diff
风险等级
simulation 结果
Approve / Reject / Modify
Ask Agent
```

## 18.6 Audit 页面

展示：

```text
Timeline
Event Type Filter
Workflow Filter
Spec Version Filter
Trace Viewer
Order Funnel
Config Change History
```

---

# 19. 配置变更日志设计

配置变更日志应该既出现在：

```text
策略详情弹窗
Audit 页面
Config Version 页面
```

也可以被 Agent 读取并解释。

## 示例

```text
Config Change Timeline

10:15 Simulation run #238 completed
10:16 Recommendation created: reduce max_position 2 → 1
10:16 Auto-apply policy matched: risk reduction allowed
10:17 risk_spec_v8 created
10:17 workflow binding reloaded
10:18 runtime confirmed new risk_spec_v8
```

这里最重要的是最后一步：

> Runtime 必须确认已经加载新配置。

否则 Studio 只知道配置发布了，但不知道运行时是否实际生效。

---

# 20. Deployment 与 Binding 设计

## 20.1 Publish

发布 workflow version：

```text
Draft Workflow
 → Validate SPEC
 → Run optional simulation
 → Create workflow version
 → Publish
```

## 20.2 Bind

绑定到策略运行实例：

```text
workflow_version
symbol
account
runtime_service
mode: paper/live
auto_start: true/false
```

## 20.3 Runtime Reload

配置变更后：

```text
new spec version created
 → binding marked pending_reload
 → runtime receives reload command
 → runtime validates spec
 → runtime confirms active version
```

## 20.4 Rollback

支持回滚：

```text
rollback to previous passing version
rollback risk spec only
rollback exit spec only
rollback entire workflow version
```

---

# 21. 安全策略

## 21.1 自动变更安全边界

允许自动执行：

```text
pause workflow
reduce max_position
tighten max_daily_loss
disable live entry
switch to paper-only
```

必须人工批准：

```text
increase max_position
increase max_daily_loss
loosen stop loss
enable live trading
change account
change broker
enable auto order
change order type to aggressive
```

## 21.2 Studio 不进入实时关键路径

错误设计：

```text
每次 signal 都调用 Studio 读配置
```

正确设计：

```text
Runtime 加载已发布 SPEC
本地缓存 / Redis 缓存
Studio 只负责发布和变更
```

## 21.3 Runtime Spec Validation

每次 runtime 加载 SPEC 前必须检查：

```text
schema valid
symbol supported
order type allowed
risk limit present
exit fallback present
deployment mode allowed
```

---

# 22. 开发路线图

## Phase 1：SPEC 与 Preset 基础

目标：

```text
先统一语言，不急着替换运行时。
```

任务：

1. 定义 Workflow SPEC；
2. 定义 Risk SPEC v1；
3. 定义 Exit SPEC v1；
4. 定义 Simulation SPEC v1；
5. 定义 Minimal Order Intent SPEC v1；
6. 定义 Preset schema；
7. Studio 支持创建 preset；
8. Studio 支持从 preset 生成 workflow draft。

验收：

```text
可以在 Studio 中生成一个 MNQ 5m demo workflow。
```

---

## Phase 2：/exit-engine 页面迁入 Studio

目标：

```text
将原来的概率仿真和 Exit Engine 页面能力纳入 Studio。
```

任务：

1. Studio 增加 Risk tab；
2. Studio 增加 Exit Engine tab；
3. Studio 增加 Simulation tab；
4. 原 `/exit-engine` 页面功能迁移或重定向；
5. Simulation 仍调用独立 service；
6. 仿真结果写入 Studio。

验收：

```text
用户可以在 workflow 内配置 Exit Engine 并运行仿真。
```

---

## Phase 3：Config Proposal 与 Approval Center

目标：

```text
让仿真结果可以变成配置建议。
```

任务：

1. 增加 config proposal 表；
2. 增加 approval 表；
3. 增加配置 diff；
4. 增加自动安全变更策略；
5. 增加通知；
6. 增加 Approval Center；
7. Agent 可以解释 proposal。

验收：

```text
Simulation 建议降低 max_position，系统自动生成 proposal 并应用。
Simulation 建议提高 max_position，进入人工审批。
```

---

## Phase 4：Runtime Binding 与状态回传

目标：

```text
Studio 能看到已发布 workflow 的运行状态。
```

任务：

1. 增加 runtime binding；
2. Strategy Runtime 增加 heartbeat；
3. Audit Service 接收 workflow events；
4. Studio 策略详情弹窗展示状态；
5. Audit 页面展示事件链；
6. Runtime 确认 active spec version。

验收：

```text
workflow 发布后，Studio 能看到 running / paused / error 状态、当前版本、最近 signal、最近 risk decision。
```

---

## Phase 5：Legacy Strategy Wrapper

目标：

```text
现有 DOM / Candle 策略先接入 workflow，而不是重写。
```

任务：

1. 实现 legacy candle strategy node；
2. 实现 legacy DOM strategy node；
3. 旧策略输出标准 signal schema；
4. 后续 risk / exit / order 走新 SPEC；
5. Audit 记录 legacy node 输出。

验收：

```text
旧 candle 策略可以作为 workflow node 运行。
旧 DOM 策略可以作为 workflow node 运行。
```

---

## Phase 6：Candle 策略原生 Workflow 化

目标：

```text
把 candle 策略拆成原生 nodes。
```

任务：

1. Candle Data Node；
2. Technical Feature Node；
3. Python Signal Logic Node；
4. Trend Filter Node；
5. Risk Node；
6. Exit Node；
7. Order Node。

验收：

```text
MNQ 5m demo 不再依赖 legacy 策略代码。
```

---

## Phase 7：DOM 策略原生 Workflow 化

目标：

```text
把 DOM 策略拆成 DOM data / feature / signal / micro exit。
```

任务：

1. DOM Data Node；
2. DOM Feature Node；
3. Liquidity Filter Node；
4. DOM Signal Node；
5. Micro Exit Node；
6. DOM + Candle Context 组合。

验收：

```text
DOM 策略可以通过 workflow 定义并运行。
```

---

## Phase 8：Order SPEC 完整化

目标：

```text
订单行为完全 SPEC 化。
```

任务：

1. Order Intent SPEC；
2. Execution Plan SPEC；
3. Bracket order；
4. Partial exit；
5. Trailing stop；
6. Close / reduce / reverse；
7. IBKR contract mapping；
8. Order audit chain。

验收：

```text
从 Signal → Risk → Exit → Order 的完整链路可被 SPEC 描述、执行、审计。
```

---

# 23. 最关键的设计取舍

## 23.1 Studio 是否承担仿真计算？

不承担。
Studio 只触发和展示仿真。

## 23.2 Studio 是否承担实时风控？

不承担。
Risk Service 执行实时风控。

## 23.3 Studio 是否承担订单执行？

不承担。
Order Service 执行订单。

## 23.4 Studio 是否成为所有配置的主人？

是。
Studio 管理 workflow / spec / version / binding。

## 23.5 Strategy Runtime 是否继续运行硬编码策略？

短期支持 legacy wrapper。
长期转为 SPEC / Workflow 执行容器。

## 23.6 是否需要先做完整 Order SPEC？

不需要。
但需要先做 Minimal Order Intent SPEC，否则 Risk / Exit / Simulation 的输出缺少落点。

---

# 24. 推荐最终形态

最终系统应该变成：

```text
Preset
 → Workflow Draft
 → Simulation
 → Config Proposal
 → Approval
 → Publish Workflow Version
 → Bind Runtime Strategy
 → Runtime Executes SPEC
 → Audit Events
 → Simulation Re-evaluation
 → Config Adjustment
 → Version Update / Pause / Rollback
```

这是一条完整闭环。

它把你的系统从：

```text
代码策略 + 分散配置 + 手动排查
```

升级为：

```text
SPEC 策略 + Workflow 编排 + 仿真治理 + 可审计运行时
```

---

# 25. 一句话总结

**采用方案 B 时，Strategy Studio 应该成为 Risk / Simulation / Exit Engine / Order / Strategy Runtime 的统一控制平面；Simulation 继续作为独立计算服务，Risk / Exit / Order 继续作为独立运行服务，Strategy Service 逐步迁移为 Workflow SPEC 执行容器。**

下一步最值得优先做的是：

```text
1. 定义 SPEC 分层
2. 建立 Preset → Workflow Draft
3. 迁移 /exit-engine 页面到 Studio
4. 实现 Simulation Run + Config Proposal
5. 增加 Runtime Binding + 策略详情状态弹窗
6. 用 Legacy Wrapper 接入现有 DOM / Candle 策略
```

这样既不会打断现有系统，又能逐步把系统核心迁移到 Strategy Studio 的 SPEC 体系。
