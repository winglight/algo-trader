下面是一套按你之前 Strategy Studio 方向设计的 **“PDH/PDL/PMH/PML + EMA Trend + Break & Retest Options Strategy” workflow 模板**。

重点不是只定义 Decision，而是把它拆成完整 workflow：

```text
数据订阅
→ Session Level 计算
→ EMA/趋势状态计算
→ 关键位接近检测
→ 突破/跌破检测
→ 回踩状态机
→ 形态/成交量确认
→ 信号评分
→ 期权合约选择
→ 风控过滤
→ 输出 Strategy Signal
→ Exit Engine 配置
→ Audit / Log / Backtest 配置
```

---

# 1. Strategy Studio Workflow 总体定义

```json
{
  "workflow_id": "wf_index_etf_options_pdh_pdl_pmh_pml_retest_v1",
  "workflow_name": "Index ETF Options - Key Level Break & Retest",
  "workflow_type": "strategy",
  "version": "1.0.0",
  "description": "Day trading workflow for SPY/QQQ/IWM options using previous day high/low, pre-market high/low, EMA trend alignment, break-and-retest, rejection, volume and pattern confirmation.",
  "status": "draft",
  "runtime_mode": "backtest_or_live",
  "owner_service": "strategy-studio-service",
  "target_services": {
    "market_data_service": "market-data-service",
    "strategy_service": "strategy-service",
    "risk_service": "risk-service",
    "order_service": "orders-service",
    "exit_engine_service": "exit-engine-service",
    "audit_service": "audit-service"
  },
  "symbols": ["SPY", "QQQ", "IWM"],
  "asset_class": "equity_etf_options",
  "primary_timeframe": "2m",
  "secondary_timeframes": ["5m", "15m"],
  "session_timezone": "America/New_York",
  "enabled": true
}
```

---

# 2. DataSubscriptionSpec

这部分定义 workflow 需要哪些数据，而不是把逻辑写死在策略代码里。

```json
{
  "data_subscription_spec": {
    "version": "1.0.0",
    "symbols": ["SPY", "QQQ", "IWM"],
    "underlying_data": {
      "required": true,
      "data_types": [
        "historical_bars",
        "realtime_bars",
        "realtime_ticks",
        "volume"
      ],
      "bar_timeframes": ["2m", "5m", "15m"],
      "primary_timeframe": "2m",
      "historical_lookback": {
        "regular_session_days": 5,
        "include_extended_hours": true
      },
      "session_definitions": {
        "regular_trading_hours": {
          "start": "09:30:00",
          "end": "16:00:00",
          "timezone": "America/New_York"
        },
        "pre_market": {
          "start": "04:00:00",
          "end": "09:29:59",
          "timezone": "America/New_York"
        }
      }
    },
    "option_chain_data": {
      "required": true,
      "data_types": [
        "option_chain_snapshot",
        "option_quotes",
        "option_greeks"
      ],
      "contract_selection": {
        "allowed_expirations": ["0DTE", "1DTE", "2DTE"],
        "preferred_expiration": "0DTE",
        "fallback_expiration": "1DTE",
        "strike_selection_mode": "near_atm_or_slight_itm",
        "max_bid_ask_spread_pct": 8.0,
        "min_volume": 500,
        "min_open_interest": 1000,
        "min_delta_call": 0.45,
        "max_delta_call": 0.70,
        "min_delta_put": -0.70,
        "max_delta_put": -0.45
      }
    },
    "market_context_data": {
      "required": false,
      "data_types": [
        "vix",
        "spy_sector_breadth",
        "economic_calendar",
        "news_events"
      ],
      "event_filters": {
        "avoid_major_events": true,
        "blocked_event_types": ["CPI", "PPI", "FOMC", "Powell Speech", "NFP"],
        "block_minutes_before_event": 10,
        "block_minutes_after_event": 10
      }
    }
  }
}
```

---

# 3. Workflow Nodes 模板

下面是更接近 Strategy Studio 里可视化 DAG 的定义。

```json
{
  "nodes": [
    {
      "node_id": "node_market_data_input",
      "node_type": "MarketDataInputNode",
      "name": "Underlying Market Data Input",
      "description": "Subscribe to realtime and historical bars for SPY/QQQ/IWM.",
      "inputs": [],
      "outputs": ["underlying_bars", "ticks", "volume"],
      "config": {
        "symbols": ["SPY", "QQQ", "IWM"],
        "primary_timeframe": "2m",
        "secondary_timeframes": ["5m", "15m"],
        "include_extended_hours": true,
        "lookback_days": 5
      }
    },
    {
      "node_id": "node_option_chain_input",
      "node_type": "OptionChainInputNode",
      "name": "Option Chain Input",
      "description": "Fetch option chain, quotes and greeks for selected ETF.",
      "inputs": ["selected_symbol"],
      "outputs": ["option_chain_snapshot", "option_quotes", "option_greeks"],
      "config": {
        "expiration_filter": ["0DTE", "1DTE"],
        "strike_window_pct": 2.0,
        "include_greeks": true,
        "refresh_interval_seconds": 15
      }
    },
    {
      "node_id": "node_session_level_builder",
      "node_type": "SessionLevelNode",
      "name": "Build PDH / PDL / PMH / PML",
      "description": "Calculate previous day high/low and pre-market high/low.",
      "inputs": ["underlying_bars"],
      "outputs": ["session_levels"],
      "config": {
        "levels": ["PDH", "PDL", "PMH", "PML"],
        "previous_day_session": "regular_trading_hours",
        "pre_market_session": "pre_market",
        "level_buffer_ticks": 2,
        "zone_width_mode": "atr_or_fixed",
        "fixed_zone_width_pct": 0.05,
        "atr_zone_width_multiplier": 0.15
      }
    },
    {
      "node_id": "node_ema_features",
      "node_type": "IndicatorNode",
      "name": "EMA Trend Features",
      "description": "Calculate 13 EMA, 48 EMA and 200 EMA.",
      "inputs": ["underlying_bars"],
      "outputs": ["ema_features"],
      "config": {
        "indicators": [
          {
            "name": "ema_13",
            "type": "EMA",
            "period": 13,
            "timeframe": "2m"
          },
          {
            "name": "ema_48",
            "type": "EMA",
            "period": 48,
            "timeframe": "2m"
          },
          {
            "name": "ema_200",
            "type": "EMA",
            "period": 200,
            "timeframe": "2m"
          }
        ]
      }
    },
    {
      "node_id": "node_trend_classifier",
      "node_type": "TrendClassifierNode",
      "name": "EMA Trend Classifier",
      "description": "Classify bullish, bearish or mixed trend by EMA structure.",
      "inputs": ["underlying_bars", "ema_features"],
      "outputs": ["trend_state"],
      "config": {
        "bullish_condition": "close > ema_13 AND ema_13 > ema_48 AND ema_48 > ema_200",
        "bearish_condition": "close < ema_13 AND ema_13 < ema_48 AND ema_48 < ema_200",
        "mixed_condition": "otherwise",
        "min_ema_separation_pct": 0.03,
        "require_ema_slope_alignment": true,
        "slope_lookback_bars": 5
      }
    },
    {
      "node_id": "node_level_proximity_detector",
      "node_type": "LevelProximityNode",
      "name": "Key Level Proximity Detector",
      "description": "Detect whether price is close to PDH/PDL/PMH/PML zones.",
      "inputs": ["underlying_bars", "session_levels"],
      "outputs": ["level_proximity_events"],
      "config": {
        "max_distance_to_level_pct": 0.08,
        "max_distance_to_level_atr_multiplier": 0.25,
        "levels": ["PDH", "PDL", "PMH", "PML"],
        "emit_event_when_entering_zone": true
      }
    },
    {
      "node_id": "node_breakout_detector",
      "node_type": "BreakoutDetectorNode",
      "name": "Breakout / Breakdown Detector",
      "description": "Detect confirmed break above or below key levels.",
      "inputs": ["underlying_bars", "session_levels", "level_proximity_events"],
      "outputs": ["break_events"],
      "config": {
        "break_confirm_mode": "close_beyond_level",
        "required_close_beyond_level_bars": 1,
        "min_break_distance_pct": 0.03,
        "volume_confirmation_required": false,
        "valid_break_directions": {
          "PDH": ["break_above", "reject_below"],
          "PDL": ["break_below", "reject_above"],
          "PMH": ["break_above", "reject_below"],
          "PML": ["break_below", "reject_above"]
        }
      }
    },
    {
      "node_id": "node_retest_state_machine",
      "node_type": "StateMachineNode",
      "name": "Break & Retest State Machine",
      "description": "Track break, retest, hold/fail, and trigger states.",
      "inputs": ["underlying_bars", "session_levels", "break_events", "ema_features"],
      "outputs": ["retest_events"],
      "config": {
        "states": [
          "WAIT_NEAR_LEVEL",
          "BREAK_CONFIRMED",
          "WAIT_RETEST",
          "RETEST_IN_PROGRESS",
          "RETEST_HOLD",
          "RETEST_FAILED",
          "ENTRY_TRIGGERED",
          "EXPIRED"
        ],
        "max_bars_wait_for_retest": 12,
        "max_retest_depth_pct": 0.12,
        "allow_retest_to_touch_ema13": true,
        "allow_retest_to_touch_level_zone": true,
        "bullish_retest_hold_condition": "low >= level_zone_low OR close > level_value",
        "bearish_retest_hold_condition": "high <= level_zone_high OR close < level_value",
        "bullish_entry_trigger_condition": "close > prior_bar_high AND close > ema_13",
        "bearish_entry_trigger_condition": "close < prior_bar_low AND close < ema_13",
        "expire_if_trend_becomes_mixed": true
      }
    },
    {
      "node_id": "node_rejection_detector",
      "node_type": "RejectionDetectorNode",
      "name": "Failed Break / Rejection Detector",
      "description": "Detect failed breakouts or failed breakdowns around key levels.",
      "inputs": ["underlying_bars", "session_levels", "ema_features"],
      "outputs": ["rejection_events"],
      "config": {
        "enabled": true,
        "wick_rejection_min_pct_of_candle": 45,
        "close_back_inside_level_required": true,
        "max_bars_after_fake_break": 3,
        "bullish_rejection_condition": "price_sweeps_below_support AND close_back_above_level",
        "bearish_rejection_condition": "price_sweeps_above_resistance AND close_back_below_level",
        "allowed_levels": ["PDH", "PDL", "PMH", "PML"]
      }
    },
    {
      "node_id": "node_pattern_confirmation",
      "node_type": "PatternConfirmationNode",
      "name": "Candlestick / Pattern Confirmation",
      "description": "Detect flags, trendline breaks, hammer candles and continuation patterns.",
      "inputs": ["underlying_bars", "ema_features", "retest_events", "rejection_events"],
      "outputs": ["pattern_features"],
      "config": {
        "enabled_patterns": [
          "bull_flag",
          "bear_flag",
          "trendline_break",
          "hammer",
          "shooting_star",
          "higher_low",
          "lower_high"
        ],
        "pattern_lookback_bars": 20,
        "min_pattern_score": 0.5,
        "trendline_detection": {
          "enabled": true,
          "min_touch_points": 2,
          "max_lookback_bars": 30
        }
      }
    },
    {
      "node_id": "node_volume_confirmation",
      "node_type": "VolumeConfirmationNode",
      "name": "Volume Confirmation",
      "description": "Confirm break/retest with relative volume and momentum expansion.",
      "inputs": ["underlying_bars", "break_events", "retest_events"],
      "outputs": ["volume_features"],
      "config": {
        "relative_volume_lookback_bars": 20,
        "breakout_min_relative_volume": 1.2,
        "retest_volume_should_contract": true,
        "continuation_volume_should_expand": true,
        "volume_score_mode": "soft_score"
      }
    },
    {
      "node_id": "node_market_context_filter",
      "node_type": "MarketContextFilterNode",
      "name": "Market Context Filter",
      "description": "Avoid major event windows and optionally use VIX/breadth context.",
      "inputs": ["market_context_data", "underlying_bars"],
      "outputs": ["market_context_state"],
      "config": {
        "avoid_major_event_windows": true,
        "block_minutes_before_event": 10,
        "block_minutes_after_event": 10,
        "max_vix_for_long_bias": null,
        "min_market_breadth_for_calls": null,
        "context_score_mode": "soft_score"
      }
    },
    {
      "node_id": "node_signal_scoring",
      "node_type": "SignalScoringNode",
      "name": "Entry Signal Scoring",
      "description": "Combine level, trend, retest, rejection, pattern and volume into a confidence score.",
      "inputs": [
        "trend_state",
        "session_levels",
        "level_proximity_events",
        "break_events",
        "retest_events",
        "rejection_events",
        "pattern_features",
        "volume_features",
        "market_context_state"
      ],
      "outputs": ["entry_signal_score"],
      "config": {
        "score_weights": {
          "level_quality": 0.20,
          "ema_trend_alignment": 0.20,
          "break_retest_quality": 0.25,
          "rejection_quality": 0.10,
          "pattern_confirmation": 0.10,
          "volume_confirmation": 0.10,
          "market_context": 0.05
        },
        "min_total_score_for_signal": 0.75,
        "min_total_score_for_alert_only": 0.60,
        "direction_rules": {
          "CALL": {
            "required_trend_state": ["bullish", "mixed_with_bullish_slope"],
            "valid_events": ["bullish_break_retest", "bullish_rejection"]
          },
          "PUT": {
            "required_trend_state": ["bearish", "mixed_with_bearish_slope"],
            "valid_events": ["bearish_break_retest", "bearish_rejection"]
          }
        }
      }
    },
    {
      "node_id": "node_option_selector",
      "node_type": "OptionContractSelectorNode",
      "name": "Option Contract Selector",
      "description": "Select liquid ATM or slightly ITM option contract based on signal direction.",
      "inputs": ["entry_signal_score", "option_chain_snapshot", "option_quotes", "option_greeks"],
      "outputs": ["selected_option_contract"],
      "config": {
        "preferred_dte": 0,
        "fallback_dte": 1,
        "strike_mode": "atm_or_slight_itm",
        "call_delta_range": [0.45, 0.70],
        "put_delta_range": [-0.70, -0.45],
        "max_bid_ask_spread_pct": 8.0,
        "min_option_volume": 500,
        "min_open_interest": 1000,
        "reject_if_quote_stale_seconds": 5,
        "reject_if_spread_too_wide": true
      }
    },
    {
      "node_id": "node_risk_gate",
      "node_type": "RiskGateNode",
      "name": "Pre-Trade Risk Gate",
      "description": "Apply account, position, daily loss and symbol risk constraints.",
      "inputs": ["entry_signal_score", "selected_option_contract", "account_state", "position_state"],
      "outputs": ["risk_decision"],
      "config": {
        "risk_mode": "scalar_gate",
        "min_risk_score_to_trade": 0.70,
        "max_account_risk_per_trade_pct": 1.0,
        "max_option_premium_risk_per_trade_pct": 0.5,
        "max_daily_loss_pct": 2.0,
        "max_trades_per_day": 3,
        "max_consecutive_losses": 2,
        "avoid_new_trade_after_time": "15:30:00",
        "avoid_first_minutes_after_open": 5,
        "one_position_per_symbol": true
      }
    },
    {
      "node_id": "node_signal_emitter",
      "node_type": "StrategySignalEmitterNode",
      "name": "Emit Strategy Signal",
      "description": "Emit normalized strategy signal to strategy service or order flow.",
      "inputs": ["entry_signal_score", "selected_option_contract", "risk_decision"],
      "outputs": ["strategy_signal"],
      "config": {
        "emit_when": "risk_decision.allow == true AND entry_signal_score.total_score >= 0.75",
        "signal_schema_version": "1.0.0",
        "default_order_type": "LIMIT",
        "limit_price_mode": "mid_or_mark_plus_slippage",
        "max_entry_slippage_pct": 3.0
      }
    },
    {
      "node_id": "node_exit_engine_config",
      "node_type": "ExitEngineConfigNode",
      "name": "Exit Engine Configuration",
      "description": "Configure stop loss, partial take profit and trailing stop rules.",
      "inputs": ["strategy_signal", "session_levels", "ema_features", "selected_option_contract"],
      "outputs": ["exit_plan_spec"],
      "config": {
        "initial_stop": {
          "mode": "structure_or_premium_pct",
          "premium_stop_loss_pct": 35,
          "structure_stop_reference": "retest_level_or_recent_swing",
          "underlying_close_below_ema13_exit": true
        },
        "partial_take_profit": [
          {
            "trigger": "option_profit_pct >= 30",
            "exit_fraction": 0.33
          },
          {
            "trigger": "option_profit_pct >= 60",
            "exit_fraction": 0.33
          },
          {
            "trigger": "underlying_reaches_next_key_level",
            "exit_fraction": 0.34
          }
        ],
        "trailing_stop": {
          "enabled": true,
          "activation_profit_pct": 50,
          "mode": "ema13_or_option_trailing_pct",
          "option_trailing_drawdown_pct": 25,
          "underlying_trailing_reference": "ema13"
        },
        "time_exit": {
          "enabled": true,
          "exit_before_close_minutes": 10,
          "max_holding_minutes": 90
        }
      }
    },
    {
      "node_id": "node_audit_logger",
      "node_type": "AuditLoggerNode",
      "name": "Audit Logger",
      "description": "Store key levels, detected events, scores, selected options and decisions.",
      "inputs": [
        "session_levels",
        "trend_state",
        "break_events",
        "retest_events",
        "rejection_events",
        "entry_signal_score",
        "selected_option_contract",
        "risk_decision",
        "strategy_signal",
        "exit_plan_spec"
      ],
      "outputs": ["audit_events"],
      "config": {
        "audit_namespace": "strategy.key_level_retest_options",
        "store_raw_features": true,
        "store_decision_trace": true,
        "store_rejected_signals": true
      }
    }
  ]
}
```

---

# 4. Workflow Edges / DAG 定义

```json
{
  "edges": [
    {
      "from": "node_market_data_input",
      "to": "node_session_level_builder"
    },
    {
      "from": "node_market_data_input",
      "to": "node_ema_features"
    },
    {
      "from": "node_ema_features",
      "to": "node_trend_classifier"
    },
    {
      "from": "node_session_level_builder",
      "to": "node_level_proximity_detector"
    },
    {
      "from": "node_market_data_input",
      "to": "node_level_proximity_detector"
    },
    {
      "from": "node_level_proximity_detector",
      "to": "node_breakout_detector"
    },
    {
      "from": "node_breakout_detector",
      "to": "node_retest_state_machine"
    },
    {
      "from": "node_session_level_builder",
      "to": "node_retest_state_machine"
    },
    {
      "from": "node_ema_features",
      "to": "node_retest_state_machine"
    },
    {
      "from": "node_market_data_input",
      "to": "node_rejection_detector"
    },
    {
      "from": "node_session_level_builder",
      "to": "node_rejection_detector"
    },
    {
      "from": "node_retest_state_machine",
      "to": "node_pattern_confirmation"
    },
    {
      "from": "node_rejection_detector",
      "to": "node_pattern_confirmation"
    },
    {
      "from": "node_breakout_detector",
      "to": "node_volume_confirmation"
    },
    {
      "from": "node_retest_state_machine",
      "to": "node_volume_confirmation"
    },
    {
      "from": "node_trend_classifier",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_session_level_builder",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_retest_state_machine",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_rejection_detector",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_pattern_confirmation",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_volume_confirmation",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_market_context_filter",
      "to": "node_signal_scoring"
    },
    {
      "from": "node_signal_scoring",
      "to": "node_option_selector"
    },
    {
      "from": "node_option_chain_input",
      "to": "node_option_selector"
    },
    {
      "from": "node_option_selector",
      "to": "node_risk_gate"
    },
    {
      "from": "node_signal_scoring",
      "to": "node_risk_gate"
    },
    {
      "from": "node_risk_gate",
      "to": "node_signal_emitter"
    },
    {
      "from": "node_signal_scoring",
      "to": "node_signal_emitter"
    },
    {
      "from": "node_option_selector",
      "to": "node_signal_emitter"
    },
    {
      "from": "node_signal_emitter",
      "to": "node_exit_engine_config"
    },
    {
      "from": "node_signal_emitter",
      "to": "node_audit_logger"
    },
    {
      "from": "node_exit_engine_config",
      "to": "node_audit_logger"
    }
  ]
}
```

---

# 5. SignalLogicSpec

这里定义真正的策略逻辑，但它不直接负责订阅数据、下单和退出。

```json
{
  "signal_logic_spec": {
    "version": "1.0.0",
    "logic_type": "hybrid_rule_state_machine",
    "primary_signal_modes": [
      "break_and_retest",
      "failed_break_rejection"
    ],
    "direction_mapping": {
      "bullish_break_retest": "BUY_CALL",
      "bullish_rejection": "BUY_CALL",
      "bearish_break_retest": "BUY_PUT",
      "bearish_rejection": "BUY_PUT"
    },
    "key_levels": {
      "enabled": true,
      "levels": ["PDH", "PDL", "PMH", "PML"],
      "level_priority": {
        "PDH": 1,
        "PDL": 1,
        "PMH": 2,
        "PML": 2
      },
      "level_zone": {
        "mode": "atr_or_fixed",
        "fixed_pct": 0.05,
        "atr_multiplier": 0.15
      }
    },
    "ema_trend_filter": {
      "enabled": true,
      "periods": [13, 48, 200],
      "bullish": "close > ema_13 AND ema_13 > ema_48 AND ema_48 > ema_200",
      "bearish": "close < ema_13 AND ema_13 < ema_48 AND ema_48 < ema_200",
      "mixed_policy": "allow_only_if_score_high_and_slope_aligned",
      "require_price_above_ema13_for_calls": true,
      "require_price_below_ema13_for_puts": true
    },
    "break_and_retest": {
      "enabled": true,
      "break_confirmation": {
        "mode": "bar_close",
        "required_bars": 1,
        "min_distance_pct": 0.03
      },
      "retest_confirmation": {
        "max_wait_bars": 12,
        "valid_retest_zone": "level_zone_or_ema13",
        "max_retest_depth_pct": 0.12,
        "entry_after_reclaim": true
      },
      "bullish_trigger": {
        "conditions": [
          "break_above_key_level == true",
          "retest_hold == true",
          "close > ema_13",
          "trend_state in ['bullish', 'mixed_with_bullish_slope']",
          "entry_score >= 0.75"
        ]
      },
      "bearish_trigger": {
        "conditions": [
          "break_below_key_level == true",
          "retest_hold == true",
          "close < ema_13",
          "trend_state in ['bearish', 'mixed_with_bearish_slope']",
          "entry_score >= 0.75"
        ]
      }
    },
    "failed_break_rejection": {
      "enabled": true,
      "bullish_rejection": {
        "description": "Sweep below support level and close back above it.",
        "conditions": [
          "low < support_level_zone_low",
          "close > support_level_value",
          "lower_wick_pct >= 45",
          "trend_state != 'bearish_strong'"
        ]
      },
      "bearish_rejection": {
        "description": "Sweep above resistance level and close back below it.",
        "conditions": [
          "high > resistance_level_zone_high",
          "close < resistance_level_value",
          "upper_wick_pct >= 45",
          "trend_state != 'bullish_strong'"
        ]
      }
    },
    "pattern_confirmation": {
      "enabled": true,
      "soft_score_only": true,
      "patterns": [
        "bull_flag",
        "bear_flag",
        "trendline_break",
        "hammer",
        "shooting_star",
        "higher_low",
        "lower_high"
      ]
    },
    "volume_confirmation": {
      "enabled": true,
      "soft_score_only": true,
      "relative_volume_lookback": 20,
      "breakout_rvol_threshold": 1.2,
      "retest_volume_contraction_preferred": true
    },
    "signal_output": {
      "schema": "StrategySignalV1",
      "fields": [
        "strategy_id",
        "workflow_id",
        "symbol",
        "underlying_symbol",
        "option_contract",
        "direction",
        "action",
        "entry_reason",
        "confidence",
        "score_breakdown",
        "reference_level",
        "stop_reference",
        "target_reference",
        "timestamp"
      ]
    }
  }
}
```

---

# 6. RiskManagementSpec

这里分为两层：

1. **Pre-trade risk gate**：是否允许开仓；
2. **Exit Engine Spec**：开仓后如何管理。

```json
{
  "risk_management_spec": {
    "version": "1.0.0",
    "pre_trade_risk": {
      "enabled": true,
      "risk_score_mode": "scalar",
      "min_risk_score": 0.70,
      "account_limits": {
        "max_account_risk_per_trade_pct": 1.0,
        "max_option_premium_risk_per_trade_pct": 0.5,
        "max_daily_loss_pct": 2.0,
        "max_daily_loss_amount": null,
        "max_trades_per_day": 3,
        "max_consecutive_losses": 2
      },
      "position_limits": {
        "max_open_positions_total": 2,
        "max_open_positions_per_symbol": 1,
        "max_contracts_per_trade": 10,
        "scale_size_by_confidence": true
      },
      "time_filters": {
        "avoid_first_minutes_after_open": 5,
        "avoid_last_minutes_before_close": 10,
        "avoid_new_trade_after_time": "15:30:00",
        "timezone": "America/New_York"
      },
      "event_filters": {
        "avoid_major_economic_events": true,
        "blocked_event_types": ["CPI", "PPI", "FOMC", "NFP"],
        "block_minutes_before": 10,
        "block_minutes_after": 10
      },
      "liquidity_filters": {
        "max_option_bid_ask_spread_pct": 8.0,
        "min_option_volume": 500,
        "min_option_open_interest": 1000,
        "reject_stale_quote_seconds": 5
      }
    },
    "exit_engine": {
      "enabled": true,
      "exit_plan_type": "hybrid_structure_premium_trailing",
      "initial_stop": {
        "premium_stop_loss_pct": 35,
        "underlying_structure_stop": {
          "enabled": true,
          "for_calls": "close_below_retest_level_or_ema13",
          "for_puts": "close_above_retest_level_or_ema13"
        },
        "stop_reference_priority": [
          "retest_level",
          "recent_swing",
          "ema13",
          "premium_pct"
        ]
      },
      "profit_taking": {
        "scale_out_enabled": true,
        "rules": [
          {
            "name": "first_trim",
            "trigger_type": "option_profit_pct",
            "trigger_value": 30,
            "exit_fraction": 0.33
          },
          {
            "name": "second_trim",
            "trigger_type": "option_profit_pct",
            "trigger_value": 60,
            "exit_fraction": 0.33
          },
          {
            "name": "key_level_target_trim",
            "trigger_type": "underlying_reaches_next_key_level",
            "exit_fraction": 0.34
          }
        ]
      },
      "trailing_stop": {
        "enabled": true,
        "activation_profit_pct": 50,
        "modes": [
          {
            "mode": "option_drawdown_trailing",
            "drawdown_pct": 25
          },
          {
            "mode": "underlying_ema13_trailing",
            "exit_on_close_beyond_ema13": true
          }
        ]
      },
      "time_exit": {
        "enabled": true,
        "max_holding_minutes": 90,
        "force_exit_before_close_minutes": 10,
        "exit_if_no_progress_after_minutes": 20
      },
      "opposite_signal_policy": {
        "enabled": true,
        "opposite_signal_action": "reduce_or_exit_only",
        "do_not_auto_reverse": true
      }
    }
  }
}
```

---

# 7. Strategy Signal 输出 Schema

这是 Strategy Service 应该接收的标准信号。

```json
{
  "strategy_signal_schema": {
    "schema_name": "StrategySignalV1",
    "example": {
      "strategy_id": "strat_key_level_options_retest_v1",
      "workflow_id": "wf_index_etf_options_pdh_pdl_pmh_pml_retest_v1",
      "run_id": "run_2026_04_24_093500",
      "timestamp": "2026-04-24T10:12:00-04:00",
      "symbol": "SPY",
      "underlying_symbol": "SPY",
      "asset_class": "option",
      "action": "BUY_TO_OPEN",
      "direction": "CALL",
      "signal_type": "bullish_break_retest",
      "confidence": 0.82,
      "reference_level": {
        "level_name": "PMH",
        "level_value": 708.79,
        "zone_low": 708.65,
        "zone_high": 708.93
      },
      "entry_context": {
        "price": 709.05,
        "ema_13": 708.88,
        "ema_48": 707.95,
        "ema_200": 706.80,
        "trend_state": "bullish",
        "retest_state": "RETEST_HOLD",
        "volume_score": 0.72,
        "pattern_score": 0.66
      },
      "score_breakdown": {
        "level_quality": 0.18,
        "ema_trend_alignment": 0.19,
        "break_retest_quality": 0.23,
        "rejection_quality": 0.00,
        "pattern_confirmation": 0.07,
        "volume_confirmation": 0.10,
        "market_context": 0.05,
        "total": 0.82
      },
      "option_contract": {
        "underlying": "SPY",
        "right": "CALL",
        "expiration": "2026-04-24",
        "strike": 709,
        "dte": 0,
        "delta": 0.54,
        "bid": 0.58,
        "ask": 0.63,
        "mark": 0.605,
        "selected_entry_price": 0.61
      },
      "risk": {
        "risk_score": 0.78,
        "position_size_mode": "confidence_scaled",
        "max_contracts": 3,
        "premium_stop_loss_pct": 35,
        "structure_stop": 708.55
      },
      "targets": {
        "next_key_level": "PDH",
        "next_key_level_price": 711.34,
        "take_profit_plan_id": "tp_scale_30_60_key_level"
      },
      "reason": "SPY broke above pre-market high, retested PMH zone, held above 13 EMA, EMA trend is bullish and score exceeded threshold."
    }
  }
}
```

---

# 8. Workflow 运行时状态机

这个策略的关键不是一次性判断，而是状态迁移。

```json
{
  "state_machine_spec": {
    "name": "BreakRetestStateMachine",
    "version": "1.0.0",
    "states": {
      "WAIT_NEAR_LEVEL": {
        "description": "Waiting for price to approach PDH/PDL/PMH/PML.",
        "transitions": [
          {
            "to": "BREAK_CONFIRMED",
            "when": "close_beyond_level == true"
          },
          {
            "to": "REJECTION_DETECTED",
            "when": "fake_break_and_close_back == true"
          }
        ]
      },
      "BREAK_CONFIRMED": {
        "description": "Price closed beyond a key level.",
        "transitions": [
          {
            "to": "WAIT_RETEST",
            "when": "break_direction_valid == true"
          },
          {
            "to": "EXPIRED",
            "when": "trend_filter_invalid == true"
          }
        ]
      },
      "WAIT_RETEST": {
        "description": "Waiting for price to revisit the broken level.",
        "transitions": [
          {
            "to": "RETEST_IN_PROGRESS",
            "when": "price_returns_to_level_zone == true"
          },
          {
            "to": "EXPIRED",
            "when": "bars_since_break > max_bars_wait_for_retest"
          }
        ]
      },
      "RETEST_IN_PROGRESS": {
        "description": "Price is testing the broken level.",
        "transitions": [
          {
            "to": "RETEST_HOLD",
            "when": "level_holds == true"
          },
          {
            "to": "RETEST_FAILED",
            "when": "level_fails == true"
          }
        ]
      },
      "RETEST_HOLD": {
        "description": "Level has held and price is reclaiming direction.",
        "transitions": [
          {
            "to": "ENTRY_TRIGGERED",
            "when": "entry_trigger_condition == true AND score >= threshold"
          },
          {
            "to": "EXPIRED",
            "when": "setup_loses_momentum == true"
          }
        ]
      },
      "REJECTION_DETECTED": {
        "description": "Fake break detected around key level.",
        "transitions": [
          {
            "to": "ENTRY_TRIGGERED",
            "when": "rejection_score >= threshold AND trend_filter_not_opposite == true"
          },
          {
            "to": "EXPIRED",
            "when": "rejection_followthrough_failed == true"
          }
        ]
      },
      "ENTRY_TRIGGERED": {
        "description": "Signal is ready to be emitted after option selection and risk gate.",
        "transitions": [
          {
            "to": "MANAGE_POSITION",
            "when": "order_filled == true"
          },
          {
            "to": "EXPIRED",
            "when": "risk_gate_rejected == true OR option_selection_failed == true"
          }
        ]
      },
      "MANAGE_POSITION": {
        "description": "Exit Engine manages the open position.",
        "transitions": [
          {
            "to": "EXITED",
            "when": "exit_engine_closed_position == true"
          }
        ]
      },
      "RETEST_FAILED": {
        "description": "The broken level did not hold.",
        "transitions": [
          {
            "to": "EXPIRED",
            "when": "true"
          }
        ]
      },
      "EXPIRED": {
        "description": "Setup is invalid or expired.",
        "transitions": []
      },
      "EXITED": {
        "description": "Trade lifecycle completed.",
        "transitions": []
      }
    }
  }
}
```

---

# 9. Decision 评分模板

这里是 Decision，但它只是整个 workflow 的一个节点。

```json
{
  "decision_spec": {
    "name": "KeyLevelRetestDecision",
    "version": "1.0.0",
    "score_type": "weighted_sum",
    "thresholds": {
      "alert_only": 0.60,
      "paper_trade": 0.70,
      "live_trade": 0.75,
      "high_confidence": 0.85
    },
    "features": [
      {
        "name": "level_quality",
        "weight": 0.20,
        "description": "Importance and cleanliness of PDH/PDL/PMH/PML level."
      },
      {
        "name": "ema_trend_alignment",
        "weight": 0.20,
        "description": "EMA order, slope and price location."
      },
      {
        "name": "break_retest_quality",
        "weight": 0.25,
        "description": "Break confirmation, retest depth, hold quality and reclaim strength."
      },
      {
        "name": "rejection_quality",
        "weight": 0.10,
        "description": "Fake break and wick rejection quality."
      },
      {
        "name": "pattern_confirmation",
        "weight": 0.10,
        "description": "Flag, trendline break, hammer or continuation pattern."
      },
      {
        "name": "volume_confirmation",
        "weight": 0.10,
        "description": "Relative volume expansion on break and contraction on retest."
      },
      {
        "name": "market_context",
        "weight": 0.05,
        "description": "Event risk, broad market condition and volatility context."
      }
    ],
    "hard_reject_conditions": [
      "option_bid_ask_spread_pct > 8",
      "quote_stale_seconds > 5",
      "daily_trade_count >= 3",
      "daily_loss_pct <= -2",
      "major_event_window == true",
      "time_now < 09:35:00",
      "time_now > 15:30:00",
      "trend_state == 'mixed' AND total_score < 0.85",
      "next_key_level_distance_pct < 0.15"
    ]
  }
}
```

---

# 10. Backtest / Simulation Spec

因为这个策略有非常强的状态机特征，回测不能只测“突破即买”，必须模拟：

* level 生成；
* break；
* retest；
* entry；
* option quote；
* spread；
* partial exit；
* trailing exit；
* 失败信号。

```json
{
  "backtest_spec": {
    "version": "1.0.0",
    "mode": "event_driven",
    "symbols": ["SPY", "QQQ", "IWM"],
    "timeframe": "2m",
    "date_range": {
      "start": "2024-01-01",
      "end": "2026-04-24"
    },
    "include_extended_hours": true,
    "simulate_options": true,
    "option_pricing_mode": "historical_quotes_preferred_fallback_model",
    "slippage_model": {
      "underlying_slippage_ticks": 1,
      "option_slippage_pct": 2.0,
      "spread_fill_mode": "mid_plus_fraction_of_spread",
      "fraction_of_spread": 0.25
    },
    "commission_model": {
      "per_contract": 0.65
    },
    "metrics": [
      "total_trades",
      "win_rate",
      "average_win",
      "average_loss",
      "profit_factor",
      "expectancy",
      "max_drawdown",
      "max_consecutive_losses",
      "average_hold_minutes",
      "best_time_window",
      "best_symbol",
      "setup_type_performance",
      "level_type_performance",
      "ema_trend_state_performance"
    ],
    "segment_analysis": [
      "symbol",
      "weekday",
      "time_of_day",
      "level_type",
      "signal_type",
      "trend_state",
      "dte",
      "volatility_regime"
    ]
  }
}
```

---

# 11. Audit Event 模板

这个策略很适合做 audit，因为每一次没有交易的 rejected setup 也很重要。

```json
{
  "audit_event_examples": [
    {
      "event_type": "KEY_LEVELS_BUILT",
      "payload": {
        "symbol": "SPY",
        "PDH": 711.34,
        "PDL": 703.12,
        "PMH": 708.79,
        "PML": 706.20,
        "session_date": "2026-04-24"
      }
    },
    {
      "event_type": "BREAK_CONFIRMED",
      "payload": {
        "symbol": "SPY",
        "level": "PMH",
        "level_value": 708.79,
        "direction": "break_above",
        "close": 708.95,
        "time": "2026-04-24T10:02:00-04:00"
      }
    },
    {
      "event_type": "RETEST_HOLD",
      "payload": {
        "symbol": "SPY",
        "level": "PMH",
        "retest_low": 708.72,
        "close": 708.98,
        "ema_13": 708.81,
        "state": "RETEST_HOLD"
      }
    },
    {
      "event_type": "SIGNAL_SCORED",
      "payload": {
        "symbol": "SPY",
        "signal_type": "bullish_break_retest",
        "score": 0.82,
        "score_breakdown": {
          "level_quality": 0.18,
          "ema_trend_alignment": 0.19,
          "break_retest_quality": 0.23,
          "pattern_confirmation": 0.07,
          "volume_confirmation": 0.10,
          "market_context": 0.05
        }
      }
    },
    {
      "event_type": "SIGNAL_REJECTED",
      "payload": {
        "symbol": "SPY",
        "reason": "option_spread_too_wide",
        "spread_pct": 12.4,
        "max_allowed_spread_pct": 8.0
      }
    },
    {
      "event_type": "SIGNAL_EMITTED",
      "payload": {
        "symbol": "SPY",
        "direction": "CALL",
        "contract": "SPY 20260424 709C",
        "confidence": 0.82,
        "entry_price": 0.61
      }
    }
  ]
}
```

---

# 12. 最终完整 Workflow Template

如果要在 Strategy Studio 里持久化，我建议主表只保存一个 workflow JSON，里面引用各个 spec：

```json
{
  "workflow_template": {
    "workflow_id": "wf_index_etf_options_pdh_pdl_pmh_pml_retest_v1",
    "workflow_name": "Index ETF Options - PDH/PDL/PMH/PML Break & Retest",
    "workflow_type": "strategy",
    "template_version": "1.0.0",
    "runtime": {
      "mode": "backtest_or_live",
      "primary_timeframe": "2m",
      "timezone": "America/New_York",
      "symbols": ["SPY", "QQQ", "IWM"]
    },
    "spec_refs": {
      "data_subscription_spec": "embedded",
      "signal_logic_spec": "embedded",
      "risk_management_spec": "embedded",
      "decision_spec": "embedded",
      "backtest_spec": "embedded",
      "audit_spec": "embedded"
    },
    "graph": {
      "nodes_ref": "embedded_nodes",
      "edges_ref": "embedded_edges"
    },
    "execution_policy": {
      "run_frequency": "on_new_primary_bar",
      "primary_event": "2m_bar_close",
      "allow_intrabar_monitoring": true,
      "intrabar_use_cases": [
        "option_quote_refresh",
        "exit_engine_stop_monitoring",
        "quote_staleness_check"
      ],
      "signal_deduplication": {
        "enabled": true,
        "dedupe_key": ["symbol", "level_name", "signal_type", "session_date"],
        "cooldown_minutes": 20
      }
    },
    "deployment": {
      "paper_trading_enabled": true,
      "live_trading_enabled": false,
      "requires_manual_approval": true,
      "services": {
        "strategy_service": {
          "runner": "workflow_strategy_runner",
          "input": "workflow_template"
        },
        "risk_service": {
          "runner": "risk_gate_runner",
          "input": "risk_management_spec.pre_trade_risk"
        },
        "exit_engine_service": {
          "runner": "exit_engine_runner",
          "input": "risk_management_spec.exit_engine"
        },
        "audit_service": {
          "runner": "audit_event_writer",
          "input": "audit_event_stream"
        }
      }
    }
  }
}
```

---

# 13. 这个模板在你的系统里应该如何落地

我建议 Strategy Studio 里不要把它当成一段策略代码，而是当成一个完整 workflow：

```text
Workflow 是主实体
Strategy 是 workflow 的一种运行类型
SignalLogicSpec 只是 workflow 中间的一个节点配置
RiskManagementSpec 和 ExitEngineSpec 必须跟随 workflow 一起保存
DataSubscriptionSpec 由 Studio 注入给 market-data-service
最终 Strategy Service 只负责执行 workflow runner
```

也就是：

```text
Strategy Studio
    ↓ 保存 workflow JSON
Strategy Service
    ↓ 执行 signal workflow
Risk Service
    ↓ 做 pre-trade gate
Exit Engine
    ↓ 管理持仓退出
Order Service
    ↓ 只执行订单
Audit Service
    ↓ 记录全链路事件
```

这比单独写一个 `decision.py` 更适合你的系统架构。因为这类策略真正复杂的地方不在入场判断，而在：

```text
关键位生成
状态机追踪
期权合约选择
风险过滤
退出管理
审计和复盘
```

所以它应该被定义成 **workflow template**，而不是单一 Strategy Decision。
