下面我把前面的“期权波动率相对价值策略”，**完全改写为 Strategy Studio 场景下的 SPEC 定义 + workflow 模板设计**。

目标是：

* 不依赖 strategy 服务里手写死的策略类
* 而是通过 **Studio Workflow Preset**

  * 定义数据订阅
  * 定义特征计算
  * 定义裁决逻辑
  * 定义选腿逻辑
  * 定义风险控制
  * 最终输出标准交易信号

也就是说，下面这套设计的核心对象不再是 `strategy.py`，而是：

1. **Workflow Spec**
2. **Node Spec**
3. **Signal Logic Spec**
4. **Risk Management Spec**
5. **Preset Template**

---

# 一、先定义这个策略在 Strategy Studio 里的定位

这套策略不是传统的“价格突破就买卖”，而是一个：

**Options Relative Value / Vol Surface Workflow**

它的本质是：

* 输入：QQQ / SPY 标的行情 + 期权链 + 历史波动数据
* 中间：计算 IV percentile、VRP、期限结构、skew
* 输出：某种期权结构交易方案（优先 defined-risk spread）
* 最终：标准化交易信号

所以在 Studio 中，建议把它定义为一个新的策略模板类别：

```json id="85201"
{
  "template_category": "options_relative_value",
  "template_name": "qqq_spy_iv_vrp_spread",
  "template_version": "1.0.0",
  "description": "Use IV percentile + VRP + term structure + skew to select defined-risk option spread strategies on QQQ/SPY."
}
```

---

# 二、Strategy Studio 中的 SPEC 结构建议

建议沿用你之前偏好的三层核心规格：

1. **DataSubscriptionSpec**
2. **SignalLogicSpec**
3. **RiskManagementSpec**

但对于期权策略，还需要扩展两个领域对象：

4. **OptionSelectionSpec**
5. **ExecutionIntentSpec**

所以完整上建议是五段：

```json id="85202"
{
  "data_subscription_spec": {},
  "signal_logic_spec": {},
  "option_selection_spec": {},
  "risk_management_spec": {},
  "execution_intent_spec": {}
}
```

---

# 三、DataSubscriptionSpec

这部分负责定义 workflow 运行时必须订阅和拉取哪些数据。

---

## 3.1 设计目标

这个期权策略至少需要四类数据：

1. 标的价格数据（QQQ / SPY）
2. 历史 OHLC（用于 RV）
3. 期权链快照
4. 期权隐波曲面/Greeks/流动性信息

---

## 3.2 建议的 DataSubscriptionSpec

```json id="85203"
{
  "data_subscription_spec": {
    "underlyings": [
      {
        "symbol": "QQQ",
        "asset_type": "etf"
      },
      {
        "symbol": "SPY",
        "asset_type": "etf"
      }
    ],
    "market_data": {
      "spot_quote": true,
      "historical_bars": [
        {
          "timeframe": "1d",
          "lookback_bars": 400,
          "fields": ["open", "high", "low", "close", "volume"]
        }
      ],
      "option_chain_snapshot": {
        "enabled": true,
        "target_dte_range": [7, 60],
        "fields": [
          "expiry",
          "strike",
          "right",
          "bid",
          "ask",
          "last",
          "mid",
          "iv",
          "delta",
          "gamma",
          "theta",
          "vega",
          "open_interest",
          "volume"
        ]
      },
      "vol_surface_snapshot": {
        "enabled": true,
        "atm_iv_terms": [14, 30, 45],
        "skew_delta_points": [25, 50]
      }
    },
    "refresh_policy": {
      "mode": "scheduled_snapshot",
      "interval_seconds": 300,
      "run_on_market_open": true
    }
  }
}
```

---

## 3.3 说明

### 为什么只订阅日线历史 bars

因为你这里的 RV 主要用于和 30DTE/14DTE 等期权周期对齐，核心更偏波动率估计，不是高频方向策略。

后面可以扩展为：

* `4h`
* `1h`

用于趋势过滤，但 MVP 建议先用日线。

### 为什么 option chain 只取 7~60 DTE

因为：

* 太近：事件噪声过大
* 太远：theta/vega 结构不利于 MVP 阶段

---

# 四、SignalLogicSpec

这是核心。
它定义：

* 如何从输入数据计算特征
* 如何做裁决
* 如何决定策略方向和结构

---

## 4.1 SignalLogicSpec 的逻辑层分块

建议拆成 5 个 stages：

1. **IV Regime Stage**
2. **VRP Decision Stage**
3. **Term Structure Stage**
4. **Skew Interpretation Stage**
5. **Structure Decision Stage**

---

## 4.2 SignalLogicSpec 示例

```json id="85204"
{
  "signal_logic_spec": {
    "signal_family": "options_relative_value",
    "pipeline_stages": [
      "iv_regime_analysis",
      "realized_vol_analysis",
      "vrp_decision",
      "term_structure_analysis",
      "skew_analysis",
      "direction_filter",
      "structure_selection"
    ],
    "parameters": {
      "iv_percentile": {
        "windows_days": [90, 365],
        "high_threshold": 75,
        "low_threshold": 30,
        "conflict_mode": "reduce_or_skip"
      },
      "realized_vol": {
        "method": "yang_zhang",
        "fallback_method": "parkinson",
        "window_alignment_mode": "match_target_dte"
      },
      "vrp": {
        "sell_threshold": 1.2,
        "buy_threshold": 0.8,
        "neutral_band": [0.8, 1.2],
        "hard_veto": true
      },
      "term_structure": {
        "front_dte": 14,
        "target_dte": 30,
        "back_dte": 45,
        "inversion_action": "forbid_naked_short"
      },
      "skew": {
        "method": "risk_reversal_25d",
        "negative_threshold": -0.02,
        "positive_threshold": 0.02
      },
      "direction_filter": {
        "enabled": true,
        "method": "trend_guard",
        "inputs": {
          "ema_fast": 20,
          "ema_slow": 50,
          "adx_period": 14,
          "adx_threshold": 20
        }
      }
    }
  }
}
```

---

# 五、把每一个判定阶段做成 Studio Node Spec

这是最关键的部分。
你要的不是“写一段逻辑”，而是要能成为 Studio workflow 的节点。

---

# 六、Node 1：IV Regime Analyzer

---

## 6.1 作用

判断当前 IV 相对于历史的位置：

* 高位
* 低位
* 周期切换/冲突

---

## 6.2 输入

* 标的 symbol
* 当前 ATM IV（target DTE）
* 历史 IV 时间序列

---

## 6.3 输出

```json id="85205"
{
  "symbol": "QQQ",
  "iv_regime": {
    "current_atm_iv": 0.228,
    "iv_percentile_90": 79.1,
    "iv_percentile_365": 82.4,
    "iv_level_365": 0.71,
    "regime_label": "high",
    "conflict_flag": false,
    "position_scale_hint": 1.0
  }
}
```

---

## 6.4 Node Spec 示例

```json id="85206"
{
  "node_type": "iv_regime_analyzer",
  "inputs": {
    "symbol": "string",
    "current_atm_iv": "float",
    "historical_iv_series": "array<float>"
  },
  "outputs": {
    "iv_percentile_90": "float",
    "iv_percentile_365": "float",
    "iv_level_365": "float",
    "regime_label": "string",
    "conflict_flag": "bool",
    "position_scale_hint": "float"
  },
  "config": {
    "high_threshold": 75,
    "low_threshold": 30,
    "conflict_mode": "reduce_or_skip"
  }
}
```

---

# 七、Node 2：Realized Vol Analyzer

---

## 7.1 作用

基于标的历史 OHLC 计算 RV，用于后续 VRP。

---

## 7.2 输入

* 日线 OHLC
* 目标 DTE

---

## 7.3 输出

```json id="85207"
{
  "rv_analysis": {
    "method": "yang_zhang",
    "rv_14": 0.173,
    "rv_30": 0.179,
    "rv_45": 0.184
  }
}
```

---

## 7.4 Node Spec

```json id="85208"
{
  "node_type": "realized_vol_analyzer",
  "inputs": {
    "ohlc_bars": "array<object>",
    "target_windows": "array<int>"
  },
  "outputs": {
    "rv_values": "object"
  },
  "config": {
    "method": "yang_zhang",
    "fallback_method": "parkinson"
  }
}
```

---

# 八、Node 3：VRP Judge

---

## 8.1 作用

这是“一票否决节点”。

---

## 8.2 输入

* 当前 target DTE ATM IV
* 对应 window 的 RV
* 前面 IV regime 输出

---

## 8.3 输出

```json id="85209"
{
  "vrp_decision": {
    "target_dte": 30,
    "atm_iv_target": 0.228,
    "rv_target": 0.179,
    "vrp_ratio": 1.274,
    "decision": "sell_vol",
    "veto": false,
    "veto_reason": null
  }
}
```

---

## 8.4 Node Spec

```json id="85210"
{
  "node_type": "vrp_judge",
  "inputs": {
    "iv_regime": "object",
    "atm_iv_target": "float",
    "rv_target": "float"
  },
  "outputs": {
    "vrp_ratio": "float",
    "decision": "string",
    "veto": "bool",
    "veto_reason": "string|null"
  },
  "config": {
    "sell_threshold": 1.2,
    "buy_threshold": 0.8,
    "hard_veto": true
  }
}
```

---

# 九、Node 4：Term Structure Analyzer

---

## 9.1 作用

判断常态结构还是倒挂，用来限制策略结构。

---

## 9.2 输入

* 14DTE、30DTE、45DTE ATM IV

---

## 9.3 输出

```json id="85211"
{
  "term_structure": {
    "iv_14": 0.241,
    "iv_30": 0.228,
    "iv_45": 0.221,
    "shape": "backwardation",
    "front_back_slope": -0.013,
    "calendar_friendly": false,
    "naked_front_short_allowed": false
  }
}
```

---

## 9.4 Node Spec

```json id="85212"
{
  "node_type": "term_structure_analyzer",
  "inputs": {
    "atm_iv_terms": "object"
  },
  "outputs": {
    "shape": "string",
    "front_back_slope": "float",
    "calendar_friendly": "bool",
    "naked_front_short_allowed": "bool"
  },
  "config": {
    "front_dte": 14,
    "target_dte": 30,
    "back_dte": 45,
    "inversion_action": "forbid_naked_short"
  }
}
```

---

# 十、Node 5：Skew Analyzer

---

## 10.1 作用

识别 put rich 还是 call rich，辅助选结构。

---

## 10.2 输入

* 25 delta put IV
* 25 delta call IV

---

## 10.3 输出

```json id="85213"
{
  "skew_analysis": {
    "put_25d_iv": 0.262,
    "call_25d_iv": 0.214,
    "risk_reversal_25d": -0.048,
    "skew_label": "put_rich"
  }
}
```

---

## 10.4 Node Spec

```json id="85214"
{
  "node_type": "skew_analyzer",
  "inputs": {
    "put_25d_iv": "float",
    "call_25d_iv": "float"
  },
  "outputs": {
    "risk_reversal_25d": "float",
    "skew_label": "string"
  },
  "config": {
    "negative_threshold": -0.02,
    "positive_threshold": 0.02
  }
}
```

---

# 十一、Node 6：Direction Filter

这不是你原始描述中的主逻辑，但实盘上强烈建议加。

---

## 11.1 作用

防止在明显下跌趋势里硬做 bull put spread，或者在强拉升趋势里硬做 bear call spread。

---

## 11.2 输出示例

```json id="85215"
{
  "direction_filter": {
    "trend_label": "bullish",
    "adx": 24.3,
    "ema_fast_above_slow": true,
    "trade_bias_allowed": ["bullish", "neutral"]
  }
}
```

---

# 十二、Node 7：Structure Selector

这是整个 workflow 的核心裁决节点。

---

## 12.1 作用

把所有前面节点的输出整合起来，决定：

* no trade
* bull put spread
* bear call spread
* call debit spread
* put debit spread
* calendar spread

---

## 12.2 决策原则

### 情况 A：IV 高 + VRP 高 + negative skew

输出：

* `bull_put_spread`（若方向不看空）

### 情况 B：IV 高 + VRP 高 + positive skew

输出：

* `bear_call_spread`（若方向不看多）

### 情况 C：IV 低 + VRP 低

输出：

* debit spread 系列

### 情况 D：percentile 冲突 or VRP 中性

输出：

* `no_trade` 或 `reduced_size_watch_only`

### 情况 E：常态结构且适合 calendar

输出：

* `calendar_spread`（建议后期版本）

---

## 12.3 Node Spec

```json id="85216"
{
  "node_type": "structure_selector",
  "inputs": {
    "iv_regime": "object",
    "vrp_decision": "object",
    "term_structure": "object",
    "skew_analysis": "object",
    "direction_filter": "object"
  },
  "outputs": {
    "selected_structure": "string",
    "direction_bias": "string",
    "confidence": "float",
    "position_scale": "float",
    "reasons": "array<string>"
  },
  "config": {
    "prefer_defined_risk": true,
    "allow_calendar": false,
    "conflict_default_action": "reduce_or_skip"
  }
}
```

---

# 十三、OptionSelectionSpec

前面的节点只决定“该做什么结构”，这一步才决定“买哪一组腿”。

---

## 13.1 作用

根据选出来的结构，从 option chain 中选具体 legs。

---

## 13.2 选腿规则建议

### Bull Put Spread

* target DTE: 25~35
* short put delta: 0.20~0.30
* long put delta: 0.05~0.12
* same expiry
* max width from config
* min OI
* max bid/ask spread

### Bear Call Spread

* short call delta: 0.20~0.30
* long call delta: 0.05~0.12

### Debit Spread

* 更偏向 delta 稍高的买腿
* 控制总 debit

---

## 13.3 OptionSelectionSpec 示例

```json id="85217"
{
  "option_selection_spec": {
    "target_dte_range": [25, 35],
    "strategy_rules": {
      "bull_put_spread": {
        "short_leg": {
          "right": "P",
          "delta_range": [0.20, 0.30]
        },
        "long_leg": {
          "right": "P",
          "delta_range": [0.05, 0.12]
        },
        "max_width": 10,
        "min_credit_ratio": 0.2
      },
      "bear_call_spread": {
        "short_leg": {
          "right": "C",
          "delta_range": [0.20, 0.30]
        },
        "long_leg": {
          "right": "C",
          "delta_range": [0.05, 0.12]
        },
        "max_width": 10,
        "min_credit_ratio": 0.2
      },
      "call_debit_spread": {
        "long_leg": {
          "right": "C",
          "delta_range": [0.45, 0.65]
        },
        "short_leg": {
          "right": "C",
          "delta_range": [0.20, 0.35]
        },
        "max_debit": 5.0
      },
      "put_debit_spread": {
        "long_leg": {
          "right": "P",
          "delta_range": [0.45, 0.65]
        },
        "short_leg": {
          "right": "P",
          "delta_range": [0.20, 0.35]
        },
        "max_debit": 5.0
      }
    },
    "liquidity_filters": {
      "min_open_interest": 300,
      "min_volume": 50,
      "max_bid_ask_spread_pct": 0.12
    }
  }
}
```

---

# 十四、Node 8：Option Leg Builder

---

## 14.1 作用

根据 `selected_structure` 和 `option_selection_spec`，从链中选最合适的 legs。

---

## 14.2 输出示例

```json id="85218"
{
  "option_trade_plan": {
    "symbol": "QQQ",
    "structure": "bull_put_spread",
    "expiry": "2026-04-17",
    "dte": 27,
    "legs": [
      {
        "action": "SELL",
        "right": "P",
        "strike": 500,
        "delta": -0.24,
        "mid": 3.12
      },
      {
        "action": "BUY",
        "right": "P",
        "strike": 490,
        "delta": -0.08,
        "mid": 0.77
      }
    ],
    "net_credit": 2.35,
    "width": 10,
    "max_profit": 235,
    "max_loss": 765
  }
}
```

---

# 十五、RiskManagementSpec

这一步定义的是 workflow 层面的风险规则，不是单纯一个节点备注。

---

## 15.1 风控核心原则

这个策略必须写死一条大原则：

**初版只允许 defined-risk structure，不允许 naked short options。**

---

## 15.2 RiskManagementSpec 示例

```json id="85219"
{
  "risk_management_spec": {
    "portfolio_constraints": {
      "max_risk_per_trade_pct": 0.5,
      "max_total_options_risk_pct": 3.0,
      "max_symbol_concentration_pct": 1.5
    },
    "structure_constraints": {
      "allow_naked_short": false,
      "allow_undefined_risk": false,
      "force_defined_risk_spreads": true
    },
    "regime_adjustments": {
      "percentile_conflict_scale": 0.5,
      "macro_event_scale": 0.5,
      "term_inversion_scale": 0.5
    },
    "trade_management": {
      "credit_spread_take_profit_pct": 0.5,
      "credit_spread_stop_loss_multiple": 2.0,
      "force_close_dte": 7,
      "debit_spread_take_profit_pct": 0.6,
      "debit_spread_time_stop_dte": 10
    },
    "event_filters": {
      "macro_event_block_hours": 24,
      "restrict_new_entries_near_event": true
    }
  }
}
```

---

# 十六、ExecutionIntentSpec

因为 Studio 最后不是直接执行，而是要输出一个可被 execution service 消化的意图对象。

---

## 16.1 作用

把结果标准化为“交易意图”。

---

## 16.2 示例

```json id="85220"
{
  "execution_intent_spec": {
    "signal_format": "options_multi_leg_v1",
    "order_preferences": {
      "entry_order_type": "NET_CREDIT_LIMIT",
      "price_reference": "mid_with_slippage_buffer",
      "exit_order_type": "LIMIT_OR_MARKET_FAILSAFE"
    },
    "signal_fields": [
      "symbol",
      "structure",
      "expiry",
      "legs",
      "target_credit_or_debit",
      "risk_limits",
      "confidence",
      "diagnostics"
    ]
  }
}
```

---

# 十七、完整 preset 的总 SPEC

下面给你一个更接近“preset 保存对象”的版本。

```json id="85221"
{
  "preset_meta": {
    "name": "QQQ_SPY_IV_VRP_DefinedRisk_Spread",
    "category": "options_relative_value",
    "version": "1.0.0",
    "description": "IV percentile + VRP + term structure + skew workflow for QQQ/SPY defined-risk option spreads."
  },
  "data_subscription_spec": {
    "underlyings": [
      {"symbol": "QQQ", "asset_type": "etf"},
      {"symbol": "SPY", "asset_type": "etf"}
    ],
    "market_data": {
      "spot_quote": true,
      "historical_bars": [
        {
          "timeframe": "1d",
          "lookback_bars": 400,
          "fields": ["open", "high", "low", "close", "volume"]
        }
      ],
      "option_chain_snapshot": {
        "enabled": true,
        "target_dte_range": [7, 60],
        "fields": [
          "expiry", "strike", "right", "bid", "ask", "mid",
          "iv", "delta", "gamma", "theta", "vega",
          "open_interest", "volume"
        ]
      },
      "vol_surface_snapshot": {
        "enabled": true,
        "atm_iv_terms": [14, 30, 45],
        "skew_delta_points": [25, 50]
      }
    },
    "refresh_policy": {
      "mode": "scheduled_snapshot",
      "interval_seconds": 300
    }
  },
  "signal_logic_spec": {
    "signal_family": "options_relative_value",
    "parameters": {
      "iv_percentile": {
        "windows_days": [90, 365],
        "high_threshold": 75,
        "low_threshold": 30,
        "conflict_mode": "reduce_or_skip"
      },
      "realized_vol": {
        "method": "yang_zhang",
        "fallback_method": "parkinson",
        "window_alignment_mode": "match_target_dte"
      },
      "vrp": {
        "sell_threshold": 1.2,
        "buy_threshold": 0.8,
        "neutral_band": [0.8, 1.2],
        "hard_veto": true
      },
      "term_structure": {
        "front_dte": 14,
        "target_dte": 30,
        "back_dte": 45,
        "inversion_action": "forbid_naked_short"
      },
      "skew": {
        "method": "risk_reversal_25d",
        "negative_threshold": -0.02,
        "positive_threshold": 0.02
      },
      "direction_filter": {
        "enabled": true,
        "method": "trend_guard",
        "ema_fast": 20,
        "ema_slow": 50,
        "adx_period": 14,
        "adx_threshold": 20
      }
    }
  },
  "option_selection_spec": {
    "target_dte_range": [25, 35],
    "strategy_rules": {
      "bull_put_spread": {
        "short_leg": {"right": "P", "delta_range": [0.20, 0.30]},
        "long_leg": {"right": "P", "delta_range": [0.05, 0.12]},
        "max_width": 10,
        "min_credit_ratio": 0.2
      },
      "bear_call_spread": {
        "short_leg": {"right": "C", "delta_range": [0.20, 0.30]},
        "long_leg": {"right": "C", "delta_range": [0.05, 0.12]},
        "max_width": 10,
        "min_credit_ratio": 0.2
      },
      "call_debit_spread": {
        "long_leg": {"right": "C", "delta_range": [0.45, 0.65]},
        "short_leg": {"right": "C", "delta_range": [0.20, 0.35]},
        "max_debit": 5.0
      },
      "put_debit_spread": {
        "long_leg": {"right": "P", "delta_range": [0.45, 0.65]},
        "short_leg": {"right": "P", "delta_range": [0.20, 0.35]},
        "max_debit": 5.0
      }
    },
    "liquidity_filters": {
      "min_open_interest": 300,
      "min_volume": 50,
      "max_bid_ask_spread_pct": 0.12
    }
  },
  "risk_management_spec": {
    "portfolio_constraints": {
      "max_risk_per_trade_pct": 0.5,
      "max_total_options_risk_pct": 3.0,
      "max_symbol_concentration_pct": 1.5
    },
    "structure_constraints": {
      "allow_naked_short": false,
      "allow_undefined_risk": false,
      "force_defined_risk_spreads": true
    },
    "regime_adjustments": {
      "percentile_conflict_scale": 0.5,
      "macro_event_scale": 0.5,
      "term_inversion_scale": 0.5
    },
    "trade_management": {
      "credit_spread_take_profit_pct": 0.5,
      "credit_spread_stop_loss_multiple": 2.0,
      "force_close_dte": 7,
      "debit_spread_take_profit_pct": 0.6,
      "debit_spread_time_stop_dte": 10
    }
  },
  "execution_intent_spec": {
    "signal_format": "options_multi_leg_v1",
    "order_preferences": {
      "entry_order_type": "NET_CREDIT_LIMIT",
      "price_reference": "mid_with_slippage_buffer"
    }
  }
}
```

---

# 十八、workflow 模板结构

下面给的是更偏 Strategy Studio 的 workflow 节点图。

---

## 18.1 节点拓扑

```text
MarketDataLoader
  -> VolSurfaceExtractor
  -> IVRegimeAnalyzer
  -> RealizedVolAnalyzer
  -> VRPJudge
  -> TermStructureAnalyzer
  -> SkewAnalyzer
  -> DirectionFilter
  -> StructureSelector
  -> OptionLegBuilder
  -> RiskGate
  -> SignalFormatter
  -> TradeSignalOutput
```

---

## 18.2 节点职责说明

### 1. MarketDataLoader

拉取：

* QQQ/SPY spot
* 历史日线 bars
* option chain
* implied vol surface inputs

### 2. VolSurfaceExtractor

提取：

* 14/30/45 ATM IV
* 25d put/call IV
* 历史 IV 序列

### 3. IVRegimeAnalyzer

输出 regime。

### 4. RealizedVolAnalyzer

输出 RV14 / RV30 / RV45。

### 5. VRPJudge

做 buy/sell vol 裁决与 veto。

### 6. TermStructureAnalyzer

识别 contango/backwardation。

### 7. SkewAnalyzer

识别 put rich / call rich。

### 8. DirectionFilter

做趋势保护。

### 9. StructureSelector

决定具体结构。

### 10. OptionLegBuilder

选腿。

### 11. RiskGate

检查 max loss / liquidity / event / concentration。

### 12. SignalFormatter

转为标准 options signal。

### 13. TradeSignalOutput

发给策略总线 / order service。

---

# 十九、workflow template JSON（简化版）

```json id="85222"
{
  "workflow_template": {
    "name": "qqq_spy_iv_vrp_spread_workflow",
    "nodes": [
      {
        "id": "market_data_loader",
        "type": "market_data_loader"
      },
      {
        "id": "vol_surface_extractor",
        "type": "vol_surface_extractor"
      },
      {
        "id": "iv_regime_analyzer",
        "type": "iv_regime_analyzer"
      },
      {
        "id": "realized_vol_analyzer",
        "type": "realized_vol_analyzer"
      },
      {
        "id": "vrp_judge",
        "type": "vrp_judge"
      },
      {
        "id": "term_structure_analyzer",
        "type": "term_structure_analyzer"
      },
      {
        "id": "skew_analyzer",
        "type": "skew_analyzer"
      },
      {
        "id": "direction_filter",
        "type": "direction_filter"
      },
      {
        "id": "structure_selector",
        "type": "structure_selector"
      },
      {
        "id": "option_leg_builder",
        "type": "option_leg_builder"
      },
      {
        "id": "risk_gate",
        "type": "risk_gate"
      },
      {
        "id": "signal_formatter",
        "type": "signal_formatter"
      },
      {
        "id": "trade_signal_output",
        "type": "trade_signal_output"
      }
    ],
    "edges": [
      {"from": "market_data_loader", "to": "vol_surface_extractor"},
      {"from": "vol_surface_extractor", "to": "iv_regime_analyzer"},
      {"from": "market_data_loader", "to": "realized_vol_analyzer"},
      {"from": "iv_regime_analyzer", "to": "vrp_judge"},
      {"from": "realized_vol_analyzer", "to": "vrp_judge"},
      {"from": "vol_surface_extractor", "to": "term_structure_analyzer"},
      {"from": "vol_surface_extractor", "to": "skew_analyzer"},
      {"from": "market_data_loader", "to": "direction_filter"},
      {"from": "vrp_judge", "to": "structure_selector"},
      {"from": "term_structure_analyzer", "to": "structure_selector"},
      {"from": "skew_analyzer", "to": "structure_selector"},
      {"from": "direction_filter", "to": "structure_selector"},
      {"from": "structure_selector", "to": "option_leg_builder"},
      {"from": "market_data_loader", "to": "option_leg_builder"},
      {"from": "option_leg_builder", "to": "risk_gate"},
      {"from": "risk_gate", "to": "signal_formatter"},
      {"from": "signal_formatter", "to": "trade_signal_output"}
    ]
  }
}
```

---

# 二十、建议直接保存成两个 preset

这点对你很重要。

不要只存一个大而全模板，建议存两个：

---

## Preset A：卖方版本

`QQQ_SPY_IV_VRP_CreditSpread`

特点：

* 只允许：

  * bull put spread
  * bear call spread
* 只在：

  * 高 IV percentile
  * VRP > 1.2
    时触发

这会是 MVP 最稳的版本。

---

## Preset B：全版本

`QQQ_SPY_IV_VRP_FullOptionsRelativeValue`

支持：

* credit spread
* debit spread
* calendar（默认关）

这个用于后续扩展，不建议一开始直接实盘。

---

# 二十一、我建议的首版 preset 再收敛一下

如果你问我从产品设计角度，哪套最适合先做成 Studio preset，我的答案是：

**先做“卖方 defined-risk spread”单独 preset。**

因为它最符合：

* 规则清晰
* 风险边界明确
* 节点逻辑简单
* 便于验证
* 最容易让 AI Agent 根据文字描述生成

所以首版 workflow 可进一步收缩为：

```text
MarketDataLoader
 -> VolSurfaceExtractor
 -> IVRegimeAnalyzer
 -> RealizedVolAnalyzer
 -> VRPJudge
 -> TermStructureAnalyzer
 -> SkewAnalyzer
 -> DirectionFilter
 -> CreditSpreadSelector
 -> OptionLegBuilder
 -> RiskGate
 -> SignalFormatter
 -> TradeSignalOutput
```

其中 `CreditSpreadSelector` 只在：

* negative skew → bull put spread
* positive skew → bear call spread

之间做选择。

---

# 二十二、最后给你的结论

如果要基于 Strategy Studio 的 SPEC 来定义这套策略，那么最合理的落地方式是：

### 1. 不把它定义成单一“策略脚本”

而定义成一个：

**Options Relative Value Workflow Preset**

### 2. 用五段 SPEC 固化

* `data_subscription_spec`
* `signal_logic_spec`
* `option_selection_spec`
* `risk_management_spec`
* `execution_intent_spec`

### 3. 用节点化 workflow 表达

把 IV / RV / VRP / Term / Skew / 结构选择 / 选腿 / 风控拆成独立节点。

### 4. 首版只做 defined-risk credit spreads

先把：

* bull put spread
* bear call spread

跑通，再扩展 debit/calendar。

---

下一步最适合继续做的是二选一：

1. **我直接给你输出一份“可保存为 preset 的完整 workflow JSON”**，更贴近你系统里的实际配置文件；
2. **我继续把每个 node 的输入输出 schema 全部展开**，包括字段名、类型、校验规则、默认值。
