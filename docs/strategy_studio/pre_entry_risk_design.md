下面给你一个**面向当前 algo-trader 体系**的具体开发方案。目标不是把这个 TradingView 指标原样搬进系统，而是把其中真正有价值的部分抽象成：

**一个开仓前的趋势风控层（Pre-Entry Trend Risk Gate）**，
放在 **signal -> risk -> order** 之间，
并且与现有 **exit engine 的订单流模拟 / 风控设置** 兼容，形成：

**入场前趋势风控 + 入场后订单流/退出风控** 的双层体系。

---

# 1. 目标定义

你要增加的不是“又一个策略”，而是一个**可插拔的通用风控模块**。

它的职责应该是：

1. 在策略产生开仓信号后，真正下单前，判断当前是否满足“顺大势、避震荡、避高风险结构”的要求
2. 给出明确结论：

   * allow：允许开仓
   * block：禁止开仓
   * degrade：允许但降级，比如减仓、只挂限价、不追单
3. 输出审计信息，说明为什么放行/拦截
4. 能和现有 exit engine 的订单流模拟/风控配置共存，不互相覆盖

所以它更像一个：

**Pre-Trade Risk Plugin / Entry Gate Plugin**

---

# 2. 在现有系统中的推荐位置

建议放在这条链路里：

```text
market data/news/features
    -> strategy service 生成原始信号
    -> pre-entry trend risk gate 评估
    -> unified risk manager 汇总结果
    -> order service 执行
    -> exit engine 管理持仓退出
```

也就是：

* **策略服务负责“想不想做”**
* **趋势风控负责“现在准不准做”**
* **exit engine 负责“做了之后怎么活下来 / 怎么退出”**

这样职责最清晰。

---

# 3. 为什么不要直接塞进 exit engine

虽然你说 exit engine 里已经有类似订单流模拟和风控设置，但**趋势风控不应直接做成 exit engine 的一部分核心逻辑**，原因有三点：

## 3.1 语义不同

* exit engine 处理的是：持仓后如何退出、跟踪、减仓、保本、止盈止损
* trend gate 处理的是：还没开仓时是否允许进入

这是两个生命周期阶段。

## 3.2 依赖不同

* exit engine 更依赖：

  * 持仓状态
  * 成本价
  * 浮盈亏
  * order flow / DOM / 微观结构
* trend gate 更依赖：

  * MTF trend bias
  * VWAP/MA/ORB/ADX/ATR
  * 市场 regime
  * 相对强弱
  * 时间窗口

## 3.3 可复用性更强

如果独立成 pre-entry gate，未来不只是趋势策略能用：

* ORB
* Momentum
* Buy the Dip
* News LLM Trade
* OptionTrend
  都可以复用这一层。

---

# 4. 推荐架构：独立成 Entry Risk Engine，但与 Exit Engine 共享基础设施

最优做法不是“复制一个新引擎”，而是：

## 4.1 新增模块

建议新增：

* `entry-risk-service`
  或者
* 在 `risk-manager` 内增加 `pre_entry_gate` 子模块

如果你当前 risk-manager 已经承担统一风控职责，我更推荐第二种：

**在 risk-manager 中新增一个可插拔子系统**

```text
risk-manager
  ├── account_risk
  ├── position_risk
  ├── pre_entry_trend_risk   <- 新增
  └── policy_aggregator
```

## 4.2 与 exit engine 共享的部分

应复用以下基础能力：

* 通用配置加载
* 通用指标读取 / feature store
* 通用 audit 日志
* 通用 rule engine / evaluator
* 通用 simulation 接口
* 通用 decision schema

这样趋势风控和 exit engine 用的是同一套“规则执行外壳”，只是输入对象不同。

---

# 5. 核心设计：把趋势风控抽象成“规则栈”

不要实现成单个巨大的 indicator 逻辑，而是拆成多个**Entry Risk Rules**。

建议拆成 6 类规则。

---

## 5.1 MTF Trend Alignment Rule

判断多周期是否同向。

### 输入

* 1m / 5m / 15m / 1h K线
* MA slope / Supertrend / price vs VWAP / structure high-low

### 输出

* `aligned_long`
* `aligned_short`
* `misaligned`
* `weak_alignment`

### 示例逻辑

```text
long allowed only if:
- 15m trend = bullish
- 1h trend = bullish or neutral-strong
- current price above session VWAP
```

### 用途

这是最核心的趋势风控规则。

---

## 5.2 Regime Filter Rule

判断当前是趋势市还是震荡市。

### 可用输入

* ADX
* ATR expansion
* opening range breakout state
* intraday range extension
* chop score
* realized volatility percentile

### 输出

* `trend_friendly`
* `neutral`
* `choppy_danger`

### 用途

在震荡 regime 下，很多趋势信号都不该做。

---

## 5.3 Entry Location Rule

判断入场位置是否过差。

### 逻辑示例

做多时：

* 距离 VWAP 太远禁止追
* 距离 opening range high 太远禁止追
* 已经连续扩张 3 根大阳后禁止追
* 距离结构止损太远导致 RR 不足则禁止

### 输出

* `good_location`
* `late_entry`
* `overextended`
* `poor_rr`

### 用途

防止“方向对但位置错”。

---

## 5.4 Relative Strength / Market Context Rule

针对 NQ / MNQ 很重要。

### 示例

* NQ 做多时，要求 ES / SPY / QQQ 不明显背离走弱
* 个股策略时，要求标的相对板块/指数不弱
* news 策略时，要求新闻方向与 broader market regime 不冲突太严重

### 输出

* `context_supportive`
* `context_conflicted`

---

## 5.5 Time Window Rule

很多假信号只在某些时段高发。

### 示例

允许：

* 9:30 - 11:00 ET
* 15:00 - 15:45 ET

限制：

* 中午低波动时段
* 数据公布前后若干分钟
* FOMC / CPI 等事件窗口

### 输出

* `session_ok`
* `dead_zone`
* `event_risk_zone`

---

## 5.6 Microstructure Compatibility Rule

这里就是和你现有 exit engine 的订单流/模拟风控接轨的关键。

趋势风控不需要重复 exit engine 的全部逻辑，但可以在开仓前调用一个**简化版订单流/执行可行性检查**：

### 可检查项

* 当前 spread 是否异常
* top-of-book liquidity 是否过薄
* slippage simulation 是否超限
* order book imbalance 是否极端反向
* 瞬时 sweep / absorption 是否与入场方向冲突

### 输出

* `execution_ok`
* `execution_risky`
* `execution_blocked`

### 作用

这就是“趋势允许，但微观执行不允许”的桥梁层。

---

# 6. 统一决策模型：allow / block / degrade

非常建议你不要只返回布尔值。

统一输出：

```json
{
  "decision": "allow | block | degrade",
  "direction": "long | short | both | none",
  "score": 0.0,
  "confidence": 0.0,
  "reasons": [],
  "actions": {
    "max_position_multiplier": 1.0,
    "require_limit_order": false,
    "cancel_if_slippage_gt_ticks": 0,
    "ttl_seconds": 0
  },
  "diagnostics": {}
}
```

这样就可以兼容更多策略。

## 三种结果建议

### allow

完全放行

### block

直接禁止开仓

### degrade

允许，但降级：

* 仓位减半
* 仅限价单
* 超过 2 ticks 滑点取消
* 只允许首仓，不允许加仓

这个 `degrade` 对兼容你现有系统非常有用。

---

# 7. 与现有 exit engine 的兼容方式

这是重点。

你说 exit engine 中已经有类似的订单流模拟和风控设置，那么建议做成：

## 7.1 不复制规则，抽一个共享库

把 exit engine 里与订单流模拟、滑点评估、盘口状态判断相关的部分抽到共享库：

```text
libs/trade_guard/
  ├── orderflow_simulator.py
  ├── slippage_estimator.py
  ├── liquidity_guard.py
  ├── risk_decision_schema.py
  └── rule_context.py
```

然后：

* `exit engine` 用完整版本
* `pre-entry trend risk` 用轻量调用版本

这样避免重复维护两套订单流逻辑。

---

## 7.2 输入上下文要区分“entry mode”和“exit mode”

共享引擎要支持不同 mode：

```json
{
  "mode": "entry" | "exit",
  "symbol": "MNQ",
  "side": "buy",
  "qty": 1,
  "market_state": {},
  "position_state": {},
  "orderbook_state": {}
}
```

### entry mode

关注：

* 是否适合开仓
* 预计滑点是否可接受
* 盘口是否反向危险

### exit mode

关注：

* 当前退出路径的成交概率
* 分批止盈/止损执行质量
* 退出时机与 order flow 是否冲突

---

## 7.3 让 trend gate 只消费 exit engine 的“执行风控摘要”

不要让 entry gate 直接依赖 exit engine 的内部状态机。

推荐由共享库或独立 service 返回一个简化摘要：

```json
{
  "executionRisk": "low | medium | high",
  "estimatedSlippageTicks": 1.2,
  "spreadTicks": 1,
  "liquidityScore": 0.74,
  "imbalanceConflict": false
}
```

trend gate 只用这个摘要做决策，不直接耦合 exit engine 的复杂实现。

---

# 8. 推荐的数据流设计

## 8.1 请求输入

当策略产生信号后，向 risk-manager 发一个 pre-entry evaluation 请求：

```json
{
  "signalId": "sig_123",
  "strategyId": "news-llm-trade",
  "symbol": "MNQ",
  "side": "buy",
  "intendedQty": 1,
  "entryStyle": "market",
  "timestamp": "2026-03-21T09:35:00-04:00",
  "signalContext": {
    "timeframe": "5m",
    "reason": "orb_breakout_with_news_confirmation"
  }
}
```

## 8.2 risk-manager 内部拉取

* feature service 拉 MTF trend features
* market data service 拉 session / VWAP / OR / ATR
* shared execution risk lib 拉 DOM / slippage / spread
* calendar/event service 拉是否事件窗口
* account risk 拉账户风险

## 8.3 输出

```json
{
  "signalId": "sig_123",
  "decision": "degrade",
  "effectiveQty": 0.5,
  "constraints": {
    "entryOrderType": "limit",
    "maxSlippageTicks": 1,
    "timeToLiveSec": 20
  },
  "reasons": [
    "15m/1h trend aligned bullish",
    "regime neutral not strong trend",
    "entry extended 1.8 ATR above intraday pullback zone",
    "execution risk medium due to thin top-of-book"
  ],
  "scores": {
    "trendAlignment": 0.91,
    "regimeQuality": 0.56,
    "entryLocation": 0.42,
    "executionSafety": 0.48
  }
}
```

---

# 9. 推荐的特征模型

不要去复刻 TradingView 脚本里的所有表格项，只实现真正有用的特征。

建议先做第一版核心特征：

## 9.1 趋势类

* `trend_5m`
* `trend_15m`
* `trend_1h`
* `price_vs_vwap`
* `supertrend_dir`
* `ema_fast_vs_slow`
* `ema_slope`

## 9.2 regime 类

* `adx_14`
* `atr_pct`
* `opening_range_break_state`
* `intraday_range_extension_pct`
* `chop_score`

## 9.3 位置类

* `distance_to_vwap_atr`
* `distance_to_or_high_low_atr`
* `distance_to_last_pullback_atr`
* `rr_to_structural_stop`

## 9.4 执行类

* `spread_ticks`
* `estimated_slippage_ticks`
* `book_liquidity_score`
* `orderflow_conflict_score`

## 9.5 时段类

* `minutes_from_open`
* `is_lunch_session`
* `is_event_window`

---

# 10. 评分框架建议

可做一个综合 Entry Trend Risk Score：

```text
entry_score =
  0.30 * trend_alignment
+ 0.20 * regime_quality
+ 0.20 * entry_location
+ 0.15 * execution_safety
+ 0.10 * time_window_score
+ 0.05 * market_context_score
```

然后映射：

* `>= 0.75` -> allow
* `0.55 ~ 0.75` -> degrade
* `< 0.55` -> block

但注意：
**硬规则优先于评分。**

例如：

* execution slippage > max allowed -> 直接 block
* news blackout/event risk zone -> 直接 block
* 15m 与 1h 严重反向 -> 直接 block

也就是：

```text
hard filters
    -> if pass
soft scoring
    -> allow/degrade/block
```

---

# 11. 配置设计建议

要兼容 strategy studio / 现有规则体系，建议做成策略可配置。

## 11.1 策略层配置

```yaml
pre_entry_trend_risk:
  enabled: true
  profile: mnq_intraday_v1

  hard_filters:
    require_mtf_alignment: true
    block_on_event_window: true
    block_on_high_execution_risk: true
    max_estimated_slippage_ticks: 2
    max_spread_ticks: 2

  scoring:
    allow_threshold: 0.75
    degrade_threshold: 0.55

  actions:
    degrade_position_multiplier: 0.5
    degrade_require_limit_order: true
    degrade_ttl_seconds: 20

  time_windows:
    allowed:
      - "09:30-11:00"
      - "15:00-15:45"
    blocked:
      - "11:30-13:30"

  weights:
    trend_alignment: 0.30
    regime_quality: 0.20
    entry_location: 0.20
    execution_safety: 0.15
    time_window: 0.10
    market_context: 0.05
```

## 11.2 可复用 profile

```text
profiles/
  mnq_intraday_v1.yaml
  mes_orb_v1.yaml
  news_llm_index_v1.yaml
  equity_momentum_v1.yaml
```

这样不同策略共享框架，不同参数。

---

# 12. Strategy Studio 集成建议

你前面一直强调 pipeline 可配置、可插拔、可审计，所以这里非常适合做成节点化。

建议在 Strategy Studio 中新增一个节点：

## 节点名

`Pre-Entry Trend Risk Gate`

## 输入

* signal
* market features
* optional orderbook snapshot
* optional context (news / event / regime)

## 输出

* gated signal
* risk decision
* audit details

## UI 配置项

* MTF 周期选择
* 趋势定义方式
* regime filter 开关
* entry location filter 开关
* execution compatibility 开关
* allow/degrade/block 阈值
* 降级动作设置

## 节点状态展示

* 当前综合评分
* 各子规则评分
* 最终 decision
* block reasons / degrade reasons

这和你想做的“每一步输入输出都可见”完全一致。

---

# 13. Audit / Observability 设计

这个模块一定要强审计，否则后面无法复盘。

每次评估都记录：

```json
{
  "signalId": "sig_123",
  "strategyId": "mnq_orb_v2",
  "symbol": "MNQ",
  "decision": "block",
  "score": 0.49,
  "ruleResults": {
    "mtf_alignment": "pass",
    "regime_filter": "fail",
    "entry_location": "fail",
    "execution_check": "pass"
  },
  "features": {
    "trend_15m": "bullish",
    "trend_1h": "bullish",
    "adx_14": 13.2,
    "distance_to_vwap_atr": 1.9,
    "estimated_slippage_ticks": 0.8
  },
  "reasons": [
    "Market classified as choppy",
    "Entry too extended from VWAP"
  ],
  "latencyMs": 28
}
```

你后面就能直接做：

* block rate
* degrade rate
* 被拦截后本来会不会赚钱
* 被放行后是否改善收益/回撤

---

# 14. 回测与仿真建议

这个模块非常适合先做 **shadow mode**。

## Phase 1: shadow mode

* 只评估
* 不真正拦截信号
* 记录如果拦截/降级，本来会发生什么

输出对比：

* raw strategy PnL
* gated strategy hypothetical PnL
* block false negative
* allow false positive

## Phase 2: soft enforce

* degrade 生效
* block 只对最危险场景生效

## Phase 3: full enforce

* 完整启用 allow/block/degrade

这一步尤其重要，因为你不能假设“趋势风控一定让收益更高”，它很可能：

* 减少交易次数
* 降低回撤
* 但也错过一些大行情

必须用实际样本验证。

---

# 15. 与 exit engine 的具体集成步骤

下面给你一个可执行的实施顺序。

---

## 第一步：抽共享基础库

把 exit engine 中和以下能力相关的代码抽出来：

* slippage estimate
* liquidity check
* orderflow risk summary
* decision schema
* audit payload schema

形成共享库：

```text
common/trade_risk_core/
```

先完成这一步，避免未来双份逻辑。

---

## 第二步：在 risk-manager 中新增 pre_entry_trend_risk 模块

目录建议：

```text
services/risk-manager/
  pre_entry/
    __init__.py
    evaluator.py
    rules/
      mtf_alignment.py
      regime_filter.py
      entry_location.py
      time_window.py
      market_context.py
      execution_compat.py
    scoring.py
    schemas.py
```

---

## 第三步：先实现最小可用版本

先只做 4 条规则：

1. MTF alignment
2. Regime filter
3. Entry location
4. Execution compatibility

不要一开始就把所有 TradingView 面板项搬进去。

---

## 第四步：增加统一 API

例如：

`POST /risk/pre-entry/evaluate`

返回：

```json
{
  "decision": "allow",
  "score": 0.82,
  "effectiveQty": 1,
  "constraints": {},
  "reasons": []
}
```

---

## 第五步：signal -> risk -> order 链路接入

让每个开仓信号在发往 order-service 前都调用一次 pre-entry evaluate。

### 若 `allow`

原样下单

### 若 `degrade`

修改 signal payload：

* 缩小 qty
* 改成 limit
* 附加 slippage constraint

### 若 `block`

记录 audit，不下单

---

## 第六步：Strategy Studio 增加节点与配置页

让这个模块成为可视化 pipeline 的一个标准节点。

---

## 第七步：shadow backtest

在最近 3~6 个月 MNQ/MES 数据上做：

* 原策略
* gated 策略
* gated + execution degrade 策略

比较：

* PnL
* max DD
* average trade
* win rate
* trade count
* exposure time

---

# 16. 你当前场景下最适合的首版方案

考虑你目前重点是：

* intraday futures
* MNQ / MES
* 已有 exit engine 订单流模拟 / 风控
* 需要兼容现有功能

我建议 V1 不要做成“全功能指标克隆”，而是做成：

## V1 范围

### 趋势风控必做

* 15m / 1h trend alignment
* price vs VWAP
* ADX / chop regime
* distance to VWAP / OR
* time window filter

### 与 exit engine 的桥接

* estimated slippage
* spread threshold
* liquidity score
* orderflow conflict summary

### 决策

* allow / degrade / block

### 降级动作

* qty * 0.5
* market -> limit
* max slippage 1-2 ticks
* TTL 20s

这套已经足够实用。

---

# 17. 一个实际决策例子

以 MNQ 开盘 9:42 ET 为例：

策略给出 5m breakout long。

系统评估：

* 15m bullish
* 1h bullish
* above VWAP
* ADX 22 -> trend friendly
* 但价格已离 VWAP 1.7 ATR，位置偏追
* orderbook top liquidity 中等，预计滑点 1.5 ticks

则返回：

```json
{
  "decision": "degrade",
  "score": 0.68,
  "effectiveQty": 0.5,
  "constraints": {
    "entryOrderType": "limit",
    "maxSlippageTicks": 1,
    "timeToLiveSec": 20
  },
  "reasons": [
    "MTF trend aligned bullish",
    "Trend regime acceptable",
    "Entry location extended from VWAP",
    "Execution risk medium"
  ]
}
```

这就比单纯 allow/block 更贴近真实交易。

---

# 18. 风险与注意点

## 18.1 不要把评分当预测概率

这层是风控，不是 alpha 模型。

## 18.2 不要过度参数化

规则太多会过拟合。先少量高价值规则。

## 18.3 不要让 entry gate 直接依赖 exit state machine

只共享基础执行风险摘要，不共享复杂状态逻辑。

## 18.4 必须做 shadow mode

否则你不知道它是在优化，还是只是在减少交易次数。

---

# 19. 最终推荐的技术方案一句话总结

**把“Lucky MTF 这类多周期趋势确认逻辑”抽象成一个独立的 Pre-Entry Trend Risk Gate，挂在 risk-manager 中，复用 exit engine 的订单流/滑点/流动性风控基础库，通过 allow/block/degrade 三态决策来控制真实开仓。**

---

# 20. 我建议你下一步直接做的事

按优先级：

1. 从 exit engine 抽共享执行风控库
2. 在 risk-manager 增加 `pre_entry_trend_risk` 子模块
3. 先实现 4 条规则：MTF / regime / location / execution
4. 统一输出 allow/block/degrade
5. 在 Strategy Studio 增加节点和配置
6. 跑 shadow backtest 验证收益、回撤和交易次数变化

如果你要，我下一步可以直接继续给你一份**面向当前 algo-trader 项目的“技术设计文档草案”**，包括：

* 目录结构
* API schema
* Python dataclass / pydantic schema
* 节点输入输出 JSON
* 配置 YAML 示例
* 与 exit engine 的接口定义
