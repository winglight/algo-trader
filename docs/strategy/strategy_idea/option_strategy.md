下面给你的是一个**可直接落到 algo trade 系统内**的期权策略实现方案。目标不是只把“IV高卖、IV低买”写成几条规则，而是把你描述的**交叉验证流程**变成一套：

1. **可配置**
2. **可回测**
3. **可审计**
4. **可生成标准策略信号**
5. **可映射到 QQQ / SPY 期权执行**

的完整 pipeline。

---

# 一、先定核心：这不是“方向策略”，而是“波动率定价偏差策略”

这套逻辑本质上不是单纯赌涨跌，而是：

* 先判断 **IV 在自己历史中的相对位置**
* 再用 **IV / RV = VRP** 做最终裁决
* 再看 **期限结构 term structure**
* 再看 **skew** 选择具体策略结构
* 最后用 **defined-risk spread** 去执行，而不是裸卖

所以在系统里，建议把它定义成一个独立策略族：

**Strategy Family: `vol_surface_relative_value`**

再细分成几个子策略模板：

* `bull_put_spread_vrp_sell`
* `bear_call_spread_vrp_sell`
* `long_call_debit_spread_vrp_buy`
* `long_put_debit_spread_vrp_buy`
* `calendar_spread_normal_curve`
* `no_trade_regime_shift`
* `no_trade_term_inversion`

这样后面不管是 Strategy Studio 拖节点，还是 AI 自动生成 workflow，底层都可以复用同一套输入输出协议。

---

# 二、在 algo trade 内建议的模块落点

结合你现有系统风格，建议放成下面几层。

## 1. 新增策略目录

例如：

* `strategies/options_vol_arb/`

  * `strategy.py`
  * `rules.py`
  * `metrics.py`
  * `selector.py`
  * `risk.py`
  * `schemas.py`

## 2. 服务职责划分

### `market-data-service`

负责提供：

* QQQ / SPY 标的 OHLCV
* 高频或日线数据
* 期权链 snapshots
* Greeks / IV / bid/ask / open interest / volume
* 不同到期日的隐波曲面基础数据

### `analytics-service` 或新增 `options-analytics-service`

负责计算：

* IV Percentile 365d / 90d
* IV Level
* RV（Parkinson / Yang-Zhang）
* VRP = IV / RV
* Term Structure
* Skew
* Event / regime flags

### `strategy-service`

负责：

* 按配置运行策略
* 调用 analytics 结果
* 生成标准化信号
* 输出候选 legs
* 交给 order-service / execution adapter

### `risk-manager`

负责：

* defined risk 校验
* max loss / max margin / concentration
* event filter
* rolling / stop / take-profit
* expiry close rules

### `audit-service`

记录每一步：

* 原始指标
* 裁决路径
* 被 veto 的原因
* 最终选择的期权 legs
* 下单前后快照

---

# 三、推荐的数据流

## Pipeline

### Step A：基础数据准备

输入：

* underlying = `QQQ` 或 `SPY`
* option chain
* 历史 IV 序列
* 标的历史 OHLC
* 当前市场状态

输出：

* `OptionSurfaceSnapshot`

---

### Step B：特征计算

计算：

* `iv_percentile_365`
* `iv_percentile_90`
* `iv_level`
* `rv_10 / rv_20 / rv_30`
* `vrp_30 = iv30 / rv30`
* `term_structure_slope`
* `skew_25d`
* `atm_iv_front`, `atm_iv_back`
* `regime_shift_flag`
* `earnings_macro_event_flag`（指数 ETF 主要是 CPI/FOMC/NFP 这类）

输出：

* `VolRegimeFeatureSet`

---

### Step C：策略裁决

先定做买方还是卖方，再定结构：

* high IV + VRP > 1.2 → 卖方候选
* low IV + VRP < 0.8 → 买方候选
* percentile 冲突 → 减仓或 no trade
* near-term inversion → 禁止裸近月卖出
* skew 决定是 bull put / bear call / debit spread / calendar

输出：

* `StrategyIntent`

---

### Step D：期权腿选择

根据意图筛选：

* expiration
* strikes
* delta
* spread width
* credit/debit
* max loss
* POP / RR / theta / vega exposure

输出：

* `OptionTradePlan`

---

### Step E：风控与执行

检查：

* 账户风险预算
* 单品种风险上限
* spread defined risk
* liquidity
* bid/ask spread
* slippage
* closing rules

输出：

* 标准交易信号给 execution

---

# 四、建议的标准输入输出对象

## 1. 特征对象

```json
{
  "symbol": "QQQ",
  "timestamp": "2026-03-21T09:35:00-07:00",
  "underlying_price": 512.34,
  "iv": {
    "atm_iv_30": 0.228,
    "iv_percentile_365": 82.4,
    "iv_percentile_90": 79.1,
    "iv_level_365": 0.71
  },
  "rv": {
    "rv_10_yang_zhang": 0.162,
    "rv_20_yang_zhang": 0.171,
    "rv_30_yang_zhang": 0.179,
    "rv_method": "yang_zhang"
  },
  "vrp": {
    "vrp_30": 1.274
  },
  "term_structure": {
    "dte_14_atm_iv": 0.241,
    "dte_30_atm_iv": 0.228,
    "dte_45_atm_iv": 0.221,
    "front_back_slope": -0.013,
    "shape": "backwardation"
  },
  "skew": {
    "put_25d_iv": 0.262,
    "call_25d_iv": 0.214,
    "risk_reversal_25d": -0.048,
    "label": "put_rich"
  },
  "flags": {
    "percentile_conflict": false,
    "macro_event_nearby": true,
    "term_inversion_warning": true
  }
}
```

---

## 2. 策略意图对象

```json
{
  "symbol": "QQQ",
  "intent": "sell_vol",
  "direction_bias": "bullish_to_neutral",
  "preferred_structure": "bull_put_spread",
  "confidence": 0.78,
  "veto": false,
  "reasons": [
    "iv_percentile_high",
    "vrp_above_threshold",
    "negative_skew_puts_rich",
    "defined_risk_required"
  ],
  "position_scale": 0.5
}
```

---

## 3. 订单计划对象

```json
{
  "symbol": "QQQ",
  "strategy_template": "bull_put_spread_vrp_sell",
  "expiry": "2026-04-17",
  "dte": 27,
  "legs": [
    {
      "action": "SELL",
      "right": "P",
      "strike": 500,
      "quantity": 1
    },
    {
      "action": "BUY",
      "right": "P",
      "strike": 490,
      "quantity": 1
    }
  ],
  "entry": {
    "order_type": "LMT",
    "target_credit": 2.35,
    "min_credit": 2.10
  },
  "risk": {
    "max_profit": 235,
    "max_loss": 765,
    "risk_reward": 0.307,
    "profit_take_pct": 0.5,
    "stop_loss_multiple": 2.0,
    "days_to_force_exit": 7
  }
}
```

---

# 五、把你的五步分析法映射成系统规则

---

## 第一步：IV 历史相对位置

这是**定性筛选层**，不能单独下单。

## 实现规则

### Rule 1：IV Percentile 判定

配置项：

```yaml
iv_percentile:
  high_threshold: 75
  low_threshold: 30
  require_dual_window_confirm: true
  conflict_action: reduce_or_skip
  windows: [90, 365]
```

### 判定逻辑

* `p90 >= 75 && p365 >= 75` → `iv_regime = high`
* `p90 <= 30 && p365 <= 30` → `iv_regime = low`
* 否则：

  * 若两者方向明显冲突 → `regime_shift_flag = true`
  * `position_scale = 0.5` 或 `no_trade`

### IV Level

只作为辅助字段：

* 不参与最终 veto
* 用来做 UI 展示与审计备注

## 系统中的输出

```json
{
  "iv_regime": "high",
  "iv_regime_confidence": 0.82,
  "regime_shift_flag": false
}
```

---

## 第二步：VRP 一票否决

这是**最关键的硬裁决层**。

## 为什么要单独做成 veto gate

因为很多时候：

* IV percentile 很高
* 但 realized vol 也很高
* 实际并没有“卖贵”

所以这里必须在代码里用 **hard veto**，而不是加权评分。

## 实现规则

```yaml
vrp:
  enabled: true
  matching_dte: true
  sell_threshold: 1.2
  buy_threshold: 0.8
  neutral_band: [0.8, 1.2]
  rv_method: yang_zhang
  fallback_method: parkinson
```

### 裁决逻辑

* 若 `iv_regime = high` 但 `vrp <= 1.2` → `veto_sell_vol = true`
* 若 `iv_regime = low` 但 `vrp >= 0.8` → `veto_buy_vol = true`

### 更严格版建议

你可以再加一个灰区：

* `1.15 ~ 1.25`：只允许小仓位卖方
* `< 0.75`：强买方
* `> 1.35`：强卖方，但要结合事件过滤

---

## 第三步：期限结构选到期日

这是**选 expiry 的核心**，而不是直接决定方向。

## 实现规则

### 结构分类

配置：

```yaml
term_structure:
  front_dte: 14
  target_dte: 30
  back_dte: 45
  inversion_threshold: 0.0
  calendar_required_normal_curve: true
  naked_short_forbidden_when_inverted: true
```

### 分类逻辑

* `iv45 > iv30 > iv14` → `contango`
* `iv14 > iv30` 或 `iv14 > iv45` → `backwardation / inversion`

### 执行动作

#### 常态结构

适合：

* `calendar_spread`
* 或卖 30DTE defined-risk spread

#### 倒挂结构

动作：

* 禁止裸近月 short premium
* 禁止 short gamma 太重的结构
* 允许：

  * debit spread
  * defined-risk vertical
  * 减仓
  * no trade

## 核心风控点

倒挂通常意味着：

* 事件临近
* 市场期待大波动
* 近月 gamma 风险极高

所以系统里要有：

```json
{
  "term_structure_veto": true,
  "veto_reason": "front_iv_above_back_iv"
}
```

---

## 第四步：Skew 选行权价与组合

这是**从“可以做”到“怎么做”**的那一步。

## 关键思想

不是简单卖贵的那边，而是：

* 找贵的腿卖
* 同时买更远 OTM 保护腿
* 把尾部风险锁死

## 实现规则

### 计算 skew

建议用：

* `25-delta risk reversal`
* 或 `put_25d_iv - call_25d_iv`

配置：

```yaml
skew:
  method: risk_reversal_25d
  negative_threshold: -0.02
  positive_threshold: 0.02
```

### 策略映射

#### 负偏斜（puts richer）

若同时：

* `sell_vol`
* `bullish_to_neutral`
* `skew < 0`

优先：

* `bull_put_spread`

#### 正偏斜（calls richer）

若同时：

* `sell_vol`
* `bearish_to_neutral`
* `skew > 0`

优先：

* `bear_call_spread`

#### IV 低 + 想做买方

可映射：

* `call_debit_spread`
* `put_debit_spread`
* 少做裸 long option，优先 debit spread 控制 theta 损耗

---

# 六、具体的策略决策树

下面是最实用的实现方式：**规则树 + veto gates**。

---

## 决策树概览

### A. 先做 regime classification

1. `iv_percentile_90` 与 `iv_percentile_365`
2. 输出：

   * `high`
   * `low`
   * `mixed`

---

### B. 再做 VRP veto

1. 若 `high` 但 `vrp <= 1.2`

   * 禁止卖方
2. 若 `low` 但 `vrp >= 0.8`

   * 禁止买方

---

### C. 再看 term structure

1. `front > back`

   * 禁止近月裸卖
   * 日历策略禁用
2. `back > front`

   * calendar allowed

---

### D. 再看 skew

1. `negative skew`

   * 卖方优先 bull put spread
2. `positive skew`

   * 卖方优先 bear call spread

---

### E. 再结合方向过滤

你这个体系本身偏“vol-relative-value”，但实际下单时最好加一个**弱方向过滤器**，否则会出现：

* 明明是负 skew，puts 贵
* 但标的正处于趋势破位下跌
* 你硬上 bull put spread，等于逆势接刀

所以建议接入一个轻量方向层：

* 20EMA / 50EMA 趋势
* ADX
* 日线结构高低点
* 或你系统已有的趋势风控模块

### 示例：

* `sell_vol + negative skew + trend not bearish` → bull put spread
* `sell_vol + positive skew + trend not bullish` → bear call spread

---

# 七、期权腿筛选器怎么写

这是最容易“说得对、做不对”的地方。

## Bull Put Spread 推荐筛选逻辑

### 卖腿

* DTE: 25~35
* Delta: `-0.20 ~ -0.30`
* OI > 最低阈值
* Bid/ask spread 合理
* IV 较同 expiry 其他 put 更贵

### 买腿

* 同 expiry
* 更低 strike
* Delta: `-0.05 ~ -0.12`
* spread width 固定或按风险预算决定

### 宽度建议

QQQ / SPY 可做配置：

```yaml
spread_width:
  QQQ: [3, 5, 10]
  SPY: [2, 5, 10]
```

优先选择满足以下条件的组合：

* `credit / width >= min_credit_ratio`
* `max_loss <= risk_budget_per_trade`
* `probability_of_profit >= threshold`
* `liquidity_score >= threshold`

---

## Bear Call Spread 同理

* 卖腿：delta `+0.20 ~ +0.30`
* 买腿：delta `+0.05 ~ +0.12`
* 同 expiry
* 尽量在 call skew 明显偏贵时使用

---

## Calendar Spread 逻辑

仅当：

* `term_structure = contango`
* `front theta decay steep`
* 无重大事件临近

结构：

* 卖近月 ATM/near-ATM
* 买远月同 strike

但对 QQQ/SPY 来说，calendar 对波动率和方向都敏感，系统初版不建议先上，除非你先把：

* vega 风险
* event 风险
* 波动率回落风险

做全。

**更实际的 MVP 路线：先只做 vertical spreads。**

---

# 八、RV 计算的实现建议

你提到 Parkinson / Yang-Zhang，这一点非常对。

## 推荐优先级

### 1. Yang-Zhang

适合：

* 含隔夜跳空
* 含日内波动
* 对 ETF 较实用

### 2. Parkinson

适合：

* 高低点信息充分
* 更偏日内波动估计
* 对 gap 处理不如 Yang-Zhang 全面

## 周期对齐

这个必须写成系统硬规则：

* 交易 30DTE → 参考 RV30
* 交易 14DTE → 参考 RV14 或 RV10/14
* 交易 45DTE → 参考 RV45

不要拿：

* 30DTE 期权
* 去比 RV10

否则容易把短期事件波动错看成长期溢价。

## 建议实现

```python
rv = compute_realized_vol(
    ohlc=bars,
    method="yang_zhang",
    window=target_dte
)
vrp = atm_iv_target_dte / rv
```

---

# 九、风险管理要怎么接入现有系统

这里不是传统股票单腿订单，必须把风险写在结构层。

## 1. 只允许 defined-risk strategy

初版建议：

* 禁止 naked short put
* 禁止 naked short call
* 禁止 short straddle / strangle

只允许：

* bull put spread
* bear call spread
* call debit spread
* put debit spread
* 后续才考虑 calendar

---

## 2. 仓位 sizing

建议采用：

### 以最大亏损为基准

不是按权利金，不是按保证金名义值。

```yaml
position_sizing:
  method: max_loss_fraction
  max_loss_per_trade_pct: 0.5
  max_total_options_risk_pct: 3.0
  regime_shift_scale: 0.5
  event_scale: 0.5
```

例子：

* 账户 100,000
* 单笔最大风险 0.5%
* 即单笔 max loss 不得超过 500

系统自动根据 spread width 与 credit 反推可下多少张。

---

## 3. 平仓规则

建议不要只持有到到期。

### 卖方 spread

* 盈利达到最大信用金的 50%~70% → 止盈
* 亏损达到入场 credit 的 1.5x~2x → 止损
* 离到期 <= 7 天 → 强制平仓，避免 gamma 风险

### 买方 spread

* 盈利达到投入 debit 的 40%~80% → 分批止盈
* 时间止损：持仓若 theta decay 明显且方向未兑现，提前退出
* 重大事件前后根据策略模式决定是否持仓

---

## 4. 流动性过滤

QQQ/SPY 一般够好，但仍建议加：

* `min_open_interest`
* `min_volume`
* `max_bid_ask_spread_pct`
* `max_mid_slippage_pct`

否则回测和实盘会严重偏离。

---

# 十、推荐的 MVP 实现顺序

不要一上来把所有结构都做完。

## 第一阶段：MVP

只支持：

* 标的：`QQQ`, `SPY`
* 策略：`bull_put_spread`, `bear_call_spread`
* DTE：25~35
* RV：Yang-Zhang
* term structure：只做过滤，不交易 calendar
* skew：只用于决定 put spread 还是 call spread

### 这样最稳

因为它满足：

* defined risk
* 逻辑闭环完整
* 回测实现难度适中
* execution 容易映射到 IB 多腿订单

---

## 第二阶段

增加：

* call / put debit spread
* low IV 买方逻辑
* event regime filter
* 自适应 DTE

---

## 第三阶段

增加：

* calendar
* diagonal
* skew z-score
* surface mispricing ranking
* portfolio vega limits

---

# 十一、在 Strategy Studio 里的节点设计

既然你后面很可能会做 Strategy Studio，这套逻辑建议拆成以下节点。

## 节点 1：Underlying Selector

输入：

* watchlist = [QQQ, SPY]

输出：

* 标的列表

---

## 节点 2：Option Surface Snapshot

输出：

* 各 expiry ATM IV
* skew
* chain liquidity

---

## 节点 3：IV Regime Classifier

输出：

* `high/low/mixed`
* conflict flag

---

## 节点 4：Realized Vol Calculator

参数：

* method = `yang_zhang`
* window = `target_dte`

输出：

* RV

---

## 节点 5：VRP Judge

输出：

* `sell_vol / buy_vol / neutral`
* veto flags

---

## 节点 6：Term Structure Filter

输出：

* `contango / inversion`
* calendar allowed?
* front short allowed?

---

## 节点 7：Skew Interpreter

输出：

* `put_rich / call_rich / neutral`

---

## 节点 8：Structure Selector

映射成：

* `bull_put_spread`
* `bear_call_spread`
* `call_debit_spread`
* `put_debit_spread`
* `no_trade`

---

## 节点 9：Leg Builder

输入：

* strategy type
* target DTE
* target delta bands
* width
* min credit/debit

输出：

* 具体 legs

---

## 节点 10：Risk Gate

检查：

* max loss
* account exposure
* liquidity
* event risk
* expiry risk

---

## 节点 11：Signal Publisher

输出统一 JSON 到你的交易信号总线。

---

# 十二、统一信号协议建议

给 algo trade 主系统的信号不要只写 buy/sell，要写成**结构化 options signal**。

```json
{
  "signal_id": "opt_qqq_20260321_093500_001",
  "strategy_family": "vol_surface_relative_value",
  "strategy_template": "bull_put_spread_vrp_sell",
  "symbol": "QQQ",
  "underlying_price": 512.34,
  "action": "OPEN",
  "bias": "bullish_to_neutral",
  "confidence": 0.78,
  "expiry": "2026-04-17",
  "dte": 27,
  "legs": [
    {"action":"SELL","right":"P","strike":500,"qty":1},
    {"action":"BUY","right":"P","strike":490,"qty":1}
  ],
  "entry_rule": {
    "order_type": "NET_CREDIT_LIMIT",
    "target_credit": 2.35,
    "min_credit": 2.10
  },
  "exit_rule": {
    "take_profit_pct_credit": 0.5,
    "stop_loss_multiple_credit": 2.0,
    "force_close_dte": 7
  },
  "risk": {
    "max_loss": 765,
    "max_profit": 235,
    "position_scale": 0.5
  },
  "diagnostics": {
    "iv_percentile_365": 82.4,
    "iv_percentile_90": 79.1,
    "vrp_30": 1.274,
    "term_structure_shape": "backwardation",
    "skew_label": "put_rich",
    "veto_flags": []
  }
}
```

---

# 十三、你系统里最关键的几个实现细节

## 1. ATM IV 不能乱取

建议：

* 取目标 DTE 附近
* 取 delta 接近 50 的 call/put
* 用 mid IV 或 surface interpolation

不要只取某一张合约的单点 IV。

---

## 2. skew 也不要用单点 strike 生搬硬套

优先：

* 25-delta put IV
* 25-delta call IV
* 做 risk reversal

否则同一个 expiry 不同 strike 很容易噪声很大。

---

## 3. 用中间价回测会过于乐观

回测至少要考虑：

* entry 用 `mid - slippage`
* exit 用 `mid + slippage`
* 或按 bid/ask 保守成交

否则 spread 策略会被严重高估。

---

## 4. 指数 ETF 的“事件过滤”要做

虽然 QQQ/SPY 没有单股 earnings，但有宏观事件：

* FOMC
* CPI
* NFP
* PCE
* Powell 讲话
* 巨型科技财报周对 QQQ 也会有间接影响

建议在 risk manager 中做：

```yaml
event_filter:
  macro_event_block_hours: 24
  allow_small_size_only: true
```

---

## 5. percentile 冲突时不要简单 no trade

你原文说减半仓位或观望，这个很合理。

系统上建议：

* `conflict_severity mild` → `position_scale = 0.5`
* `conflict_severity strong` → `veto = true`

这样更灵活。

---

# 十四、一个可直接编码的策略规则模板

下面给你一个接近实盘的模板。

## Bull Put Spread 触发条件

### 前置条件

* `symbol in [QQQ, SPY]`
* `dte_target in [25, 35]`
* `liquidity_ok = true`

### IV 判定

* `iv_percentile_365 >= 75`
* `iv_percentile_90 >= 75`

### VRP 裁决

* `vrp_30 > 1.2`

### 期限结构

* 如果 `front_iv > back_iv`

  * 允许做 spread，但：

    * 不做近月裸卖
    * size × 0.5
    * 或要求更高 credit

### Skew

* `risk_reversal_25d < -0.02`

### 方向过滤

* `trend_filter != bearish_breakdown`

### 选腿

* 卖 put delta: `0.20~0.30`
* 买 put delta: `0.05~0.12`
* same expiry
* width: `5 或 10`

### 风控

* `max_loss <= account_equity * 0.005`
* `bid_ask_spread_pct <= threshold`
* `profit_take = 50% credit`
* `stop = 2x credit`
* `force_close_dte <= 7`

---

# 十五、最容易出错的盲点

这部分最重要。

## 盲点 1：把“高 IV”误当“适合卖”

错。

必须是：

* 高 IV percentile
* 且 VRP 真高
* 且 term structure 没有告诉你“近月极度危险”
* 且 skew 与方向一致

---

## 盲点 2：只按 skew 卖 put

负 skew 往往意味着市场真在怕下跌，不只是 put 贵。

所以必须叠加：

* 趋势过滤
* 支撑位/结构
* event filter

否则 bull put spread 可能变成“有限亏损接飞刀”。

---

## 盲点 3：calendar 过早实盘

calendar 看起来很美，但对：

* IV 变动
* 时间衰减
* 标的偏离中心 strike

都很敏感。
初版先别把它当主策略。

---

## 盲点 4：回测和实盘成交差异

多腿单的成交质量、滑点、流动性，常常是策略从“纸面优秀”到“实盘一般”的核心原因。

---

# 十六、建议的开发优先级

## P0

先做完整闭环：

* QQQ/SPY
* bull put spread / bear call spread
* IV percentile
* Yang-Zhang RV
* VRP veto
* term structure filter
* skew selector
* risk gate
* audit log
* 多腿 limit order

## P1

加：

* debit spreads
* event-aware sizing
* rolling logic
* portfolio exposure limits

## P2

加：

* calendar
* surface interpolation
* skew z-score
* regime clustering
* ML/LLM 辅助解释层

---

# 十七、最终建议

如果你想在 algo trade 系统里把这套东西做成**真正能跑的版本**，最稳的落地方式是：

**先把它定义为“期权波动率相对价值 + defined-risk vertical spread”策略框架，而不是泛化成全部期权策略。**

原因很简单：

* 规则明确
* 风险边界清晰
* 容易接入你现有风控
* 容易审计
* 容易做 Strategy Studio 节点化
* 容易先在 QQQ / SPY 上验证

一句话总结就是：

**IV Percentile 负责“看起来贵不贵”，VRP 负责“数学上值不值得做”，Term Structure 负责“选期限并规避近月爆雷”，Skew 负责“挑哪条腿更值得卖”，最终只用 defined-risk spread 执行。**

