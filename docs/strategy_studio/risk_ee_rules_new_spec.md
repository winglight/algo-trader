下面给你一个更适合 **现有 EE 优化** 的重新设计方案。核心思想是：

> **新的 EE 不应该只是“多几个退出规则”，而应该变成一个分层的退出决策引擎：Risk Layer 保命，Profit Layer 优化收益，State Layer 管理规则何时启用、如何切换、如何避免规则互相打架。**

推荐结构：

```text
EE
├─ Risk Layer      // 防止亏损扩大，优先级最高
├─ Profit Layer    // 锁定利润、移动止损、分批止盈、追踪利润
└─ State Layer     // 管理持仓状态、规则阶段、MFE/MAE、高低点、触发历史
```

---

# 1. 先重新定义 EE 的职责边界

你现在的系统里容易混淆三类东西：

```text
Entry Risk / Guardrails
Position Exit Engine / EE
Order Execution
```

我建议明确分工：

```text
Risk Service / Guardrails
    负责：是否允许开仓、最大仓位数、账户级风险、日内最大亏损、策略是否暂停

EE / Exit Engine
    负责：已经有仓位之后，如何退出、减仓、移动止损、锁定利润

Orders Service
    负责：实际下单、撤单、改单、成交确认
```

所以新的 EE 里的 **Risk Layer** 不是原来那个全局 Risk Service，而是：

> **Position-level / Strategy-position-level 的退出风控层。**

它处理的是：

```text
已经进场之后，如果行情不对，如何限制损失。
```

不是：

```text
开仓前是否允许交易。
```

---

# 2. 新 EE 的核心设计原则

## 原则一：Risk Layer 永远优先于 Profit Layer

例如同时出现：

```text
1. 已经达到止盈目标
2. 但同时数据异常、浮亏超限、价格剧烈反向
```

应该由 Risk Layer 优先处理。

优先级建议：

```text
Emergency Risk Exit
> Hard Stop Loss
> Max Unrealized Loss
> Time Stop
> Profit Lock / Breakeven
> Take Profit
> Trailing Profit
> No Action
```

---

## 原则二：Profit Layer 只能收紧风险，不能放大风险

比如多头仓位：

```text
entry = 100
current = 108
stop = 96
```

Profit Layer 可以把 stop 提到：

```text
100 / 102 / 105
```

但不应该把 stop 从 96 放宽到 94。

所以需要一个单调规则：

```text
Long position: stop price can only move upward
Short position: stop price can only move downward
```

这是 EE 里非常重要的安全约束。

---

## 原则三：State Layer 不直接“拍脑袋退出”，而是控制规则启用状态

State Layer 的职责不是简单发出 exit signal，而是维护状态，例如：

```text
是否已经达到 1R
是否已经移动到 breakeven
是否已经 partial take profit
是否已经进入 trailing 模式
当前 MFE / MAE 是多少
当前持仓时长是多少
当前处于哪个 exit phase
某个规则是否已经触发过
```

例如：

```text
刚进场：
    只启用 hard stop

达到 1R：
    启用 breakeven

达到 1.5R：
    启用 trailing stop

达到 2R：
    允许 partial take profit

出现反向信号：
    如果已有利润，则收紧 stop；如果未盈利，则交给 Risk Layer 判断
```

这就是 State Layer 的价值。

---

# 3. 推荐的新 EE SPEC 总结构

建议新 SPEC 命名为：

```text
EESpecV2
```

顶层结构：

```json
{
  "schemaVersion": "ee.v2",
  "eeId": "ee-default-v2",
  "name": "Default Layered EE",
  "scope": "asset",
  "enabled": true,

  "target": {
    "symbol": "MNQ",
    "assetClass": "future",
    "positionScope": "single_position"
  },

  "runtime": {
    "mode": "paper",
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

  "arbitration": {},

  "telemetry": {}
}
```

其中：

```text
risk   = 亏损保护层
profit = 利润管理层
state  = 状态机层
```

---

# 4. Risk Layer 设计

Risk Layer 负责：

```text
硬止损
最大浮亏
最大持仓时间
数据异常退出
波动异常退出
连续不利价格退出
```

推荐结构：

```json
{
  "risk": {
    "enabled": true,
    "priority": 100,

    "hardStop": {
      "enabled": true,
      "mode": "fixed_amount",
      "value": 20,
      "unit": "points",
      "orderType": "stop_market"
    },

    "maxUnrealizedLoss": {
      "enabled": true,
      "value": 30,
      "unit": "points",
      "action": "exit_position"
    },

    "timeStop": {
      "enabled": true,
      "maxHoldingBars": 12,
      "action": "exit_position",
      "onlyIfNotProfitable": true
    },

    "adverseMoveStop": {
      "enabled": false,
      "lookbackBars": 3,
      "maxAdverseMove": 18,
      "unit": "points",
      "action": "exit_position"
    },

    "staleDataExit": {
      "enabled": true,
      "maxDataAgeSeconds": 10,
      "action": "freeze_or_exit",
      "exitIfPositionOpen": false
    },

    "emergencyExit": {
      "enabled": true,
      "onEngineError": true,
      "onOrderReject": false,
      "onMarketDataLost": false,
      "action": "notify_and_freeze"
    }
  }
}
```

---

## Risk Layer 规则解释

### 1. hardStop

这是最基础的止损。

支持几种模式：

```text
fixed_amount      固定点数 / 固定金额止损
percent           百分比止损
atr_multiple      ATR 倍数止损
structure_level   结构位止损
custom            策略自定义止损
```

例如：

```json
{
  "enabled": true,
  "mode": "fixed_amount",
  "value": 20,
  "unit": "points"
}
```

对应你之前的：

```text
$20 stop
RR = 2
```

---

### 2. maxUnrealizedLoss

这是比 hardStop 更高层的保护。

区别是：

```text
hardStop 是预设价格规则
maxUnrealizedLoss 是实时 PnL 规则
```

有时候因为滑点、跳空、行情变化，价格止损不一定等于真实亏损。所以需要 PnL 层面的保护。

例如：

```json
{
  "enabled": true,
  "value": 30,
  "unit": "points",
  "action": "exit_position"
}
```

含义：

```text
只要当前浮亏超过 30 点，立即退出。
```

---

### 3. timeStop

用于处理“进场后没有按预期发展”的情况。

例如：

```json
{
  "enabled": true,
  "maxHoldingBars": 12,
  "onlyIfNotProfitable": true,
  "action": "exit_position"
}
```

含义：

```text
如果持仓超过 12 根 5m K 线，且仍然没有盈利，则退出。
```

这对短线策略很有用，因为很多策略的逻辑是：

```text
如果对，应该很快对。
如果长时间不动，说明入场质量可能有问题。
```

---

### 4. staleDataExit

这个非常重要。

如果市场数据停止更新，EE 不应该继续根据旧价格判断。

建议分两种行为：

```text
freeze          冻结 EE，不再更新订单
notify          只提醒
exit_position   直接退出
freeze_or_exit  根据 live/paper/backtest 模式决定
```

例如：

```json
{
  "enabled": true,
  "maxDataAgeSeconds": 10,
  "action": "freeze_or_exit",
  "exitIfPositionOpen": false
}
```

live 环境可以更保守，paper/backtest 可以只记录异常。

---

# 5. Profit Layer 设计

Profit Layer 负责：

```text
固定止盈
RR 止盈
分批止盈
移动到保本
ATR trailing
利润回撤退出
趋势反转退出
目标附近自适应退出
```

推荐结构：

```json
{
  "profit": {
    "enabled": true,
    "priority": 50,

    "takeProfit": {
      "enabled": true,
      "mode": "risk_reward",
      "rr": 2.0,
      "action": "exit_position",
      "orderType": "limit"
    },

    "partialTakeProfit": {
      "enabled": false,
      "levels": [
        {
          "atRR": 1.5,
          "closePercent": 0.5
        },
        {
          "atRR": 2.5,
          "closePercent": 0.25
        }
      ]
    },

    "breakEven": {
      "enabled": true,
      "activateAtRR": 1.0,
      "offset": 1,
      "unit": "points",
      "onceOnly": true
    },

    "trailingStop": {
      "enabled": true,
      "activateAtRR": 1.5,
      "mode": "atr",
      "atrPeriod": 14,
      "atrMultiplier": 2.0,
      "timeframe": "5m",
      "monotonic": true
    },

    "profitGiveback": {
      "enabled": true,
      "activateAtRR": 1.5,
      "maxGivebackPercent": 40,
      "action": "exit_position"
    },

    "nearTargetAdaptiveExit": {
      "enabled": false,
      "activateAtTargetProgress": 0.85,
      "ifMomentumWeakens": true,
      "action": "tighten_stop"
    }
  }
}
```

---

## Profit Layer 规则解释

### 1. takeProfit

最简单的是固定 RR：

```json
{
  "enabled": true,
  "mode": "risk_reward",
  "rr": 2.0,
  "action": "exit_position"
}
```

含义：

```text
初始风险为 20 点
RR = 2
目标盈利 = 40 点
```

---

### 2. partialTakeProfit

用于分批止盈。

例如：

```json
{
  "enabled": true,
  "levels": [
    {
      "atRR": 1.5,
      "closePercent": 0.5
    },
    {
      "atRR": 2.5,
      "closePercent": 0.25
    }
  ]
}
```

含义：

```text
达到 1.5R 平掉 50%
达到 2.5R 再平掉 25%
剩余仓位交给 trailing stop
```

这对 MNQ / MES 这类 futures 策略很有用，尤其可以减少“浮盈变浮亏”的心理和系统风险。

---

### 3. breakEven

这个应该从 Profit Layer 管，而不是 Risk Layer 管。

因为它本质上不是亏损保护，而是：

```text
当市场已经证明方向可能正确后，减少回撤风险。
```

例如：

```json
{
  "enabled": true,
  "activateAtRR": 1.0,
  "offset": 1,
  "unit": "points",
  "onceOnly": true
}
```

含义：

```text
达到 1R 后，把止损移动到 entry + 1 点。
```

---

### 4. trailingStop

建议作为 Profit Layer 的核心规则。

支持几种模式：

```text
fixed_distance
atr
ema
swing_high_low
chandelier
custom
```

例如 ATR trailing：

```json
{
  "enabled": true,
  "activateAtRR": 1.5,
  "mode": "atr",
  "atrPeriod": 14,
  "atrMultiplier": 2.0,
  "timeframe": "5m",
  "monotonic": true
}
```

含义：

```text
达到 1.5R 后，启用 ATR trailing stop。
```

---

### 5. profitGiveback

这是对现有 EE 的一个重要优化。

它处理的问题是：

```text
已经赚了不少，但没有到最终 TP，然后利润快速回吐。
```

例如：

```json
{
  "enabled": true,
  "activateAtRR": 1.5,
  "maxGivebackPercent": 40,
  "action": "exit_position"
}
```

含义：

```text
当最大浮盈达到 1.5R 后，如果从最高浮盈回撤超过 40%，退出。
```

例如：

```text
最大浮盈 = 40 点
当前浮盈 = 22 点
利润回吐 = 18 点
回吐比例 = 45%
触发退出
```

这个规则可以很好地补充 ATR trailing，因为 ATR trailing 有时太慢。

---

# 6. State Layer 设计

State Layer 是这次重构的关键。

没有 State Layer，EE 会变成一堆规则互相抢控制权：

```text
Fixed TP 想退出
Trailing Stop 想继续持有
BreakEven 想移动止损
Risk Stop 想强平
Time Stop 想退出
```

所以需要状态机。

推荐状态：

```text
NEW
ARMED
PROTECTED
PROFITING
TRAILING
EXIT_PENDING
EXITED
ERROR
```

含义：

```text
NEW          刚创建 EE context，还没有完整初始化
ARMED        已经有仓位，基础止损已建立
PROTECTED    已移动到保本或接近保本
PROFITING    已达到利润阶段，但未进入 trailing
TRAILING     已进入追踪止盈阶段
EXIT_PENDING 已经发出退出订单，等待成交
EXITED       已退出
ERROR        EE 状态异常
```

State Layer SPEC：

```json
{
  "state": {
    "enabled": true,

    "initialState": "NEW",

    "positionState": {
      "trackMFE": true,
      "trackMAE": true,
      "trackHighWatermark": true,
      "trackLowWatermark": true,
      "trackHoldingBars": true,
      "trackHoldingSeconds": true
    },

    "transitions": [
      {
        "from": "NEW",
        "to": "ARMED",
        "when": {
          "event": "position_opened"
        }
      },
      {
        "from": "ARMED",
        "to": "PROTECTED",
        "when": {
          "metric": "currentRR",
          "operator": ">=",
          "value": 1.0
        },
        "effects": [
          {
            "type": "enable_rule",
            "ruleId": "breakEven"
          }
        ]
      },
      {
        "from": "PROTECTED",
        "to": "TRAILING",
        "when": {
          "metric": "currentRR",
          "operator": ">=",
          "value": 1.5
        },
        "effects": [
          {
            "type": "enable_rule",
            "ruleId": "trailingStop"
          },
          {
            "type": "enable_rule",
            "ruleId": "profitGiveback"
          }
        ]
      },
      {
        "from": "*",
        "to": "EXIT_PENDING",
        "when": {
          "event": "exit_order_submitted"
        }
      },
      {
        "from": "EXIT_PENDING",
        "to": "EXITED",
        "when": {
          "event": "position_closed"
        }
      }
    ],

    "ruleMemory": {
      "preventDuplicatePartialTP": true,
      "preventStopLoosening": true,
      "rememberTriggeredRules": true
    }
  }
}
```

---

# 7. EE 运行时 Context 设计

EE 每次评估时，不应该只看当前价格，而应该看完整上下文。

建议内部有一个 `EEContext`：

```json
{
  "contextId": "ee-pos-20260529-001",
  "eeId": "ee-default-v2",
  "state": "TRAILING",

  "position": {
    "symbol": "MNQ",
    "side": "long",
    "quantity": 1,
    "entryPrice": 21000,
    "currentPrice": 21038,
    "entryTime": "2026-05-29T09:30:00+08:00"
  },

  "risk": {
    "initialStopPrice": 20980,
    "initialRiskPoints": 20,
    "currentStopPrice": 21020,
    "currentRR": 1.9,
    "unrealizedPnLPoints": 38
  },

  "stateMetrics": {
    "holdingBars": 7,
    "holdingSeconds": 2100,
    "mfePoints": 42,
    "maePoints": 6,
    "highWatermark": 21042,
    "lowWatermark": 20994
  },

  "triggeredRules": {
    "breakEven": {
      "triggered": true,
      "triggeredAt": "2026-05-29T09:45:00+08:00"
    },
    "trailingStop": {
      "triggered": true,
      "triggeredAt": "2026-05-29T09:55:00+08:00"
    },
    "partialTakeProfit:1.5R": {
      "triggered": false
    }
  },

  "orders": {
    "activeStopOrderId": "ord-001",
    "activeTakeProfitOrderId": "ord-002",
    "lastActionId": "ee-action-008"
  }
}
```

这个 Context 应该持久化，不能只放内存。

建议存储：

```text
Redis：实时状态，低延迟
MariaDB：关键状态变更、规则触发、订单动作
Parquet：回测 / simulation 结果和事件流
```

---

# 8. EE 输出动作设计

EE 不应该直接下单，而应该输出标准化动作，由 orders service 执行。

建议动作类型：

```text
NO_ACTION
PLACE_STOP
MOVE_STOP
PLACE_TAKE_PROFIT
CANCEL_ORDER
REPLACE_ORDER
PARTIAL_EXIT
EXIT_POSITION
FREEZE_EE
NOTIFY
```

输出格式：

```json
{
  "decisionId": "ee-decision-009",
  "timestamp": "2026-05-29T10:05:00+08:00",
  "eeId": "ee-default-v2",
  "contextId": "ee-pos-20260529-001",

  "action": {
    "type": "MOVE_STOP",
    "reason": "trailing_stop_update",
    "targetPrice": 21024,
    "orderType": "stop_market",
    "quantity": 1
  },

  "source": {
    "layer": "profit",
    "ruleId": "trailingStop",
    "priority": 50
  },

  "explanation": {
    "currentPrice": 21038,
    "entryPrice": 21000,
    "currentRR": 1.9,
    "mfePoints": 42,
    "atr": 7,
    "atrMultiplier": 2,
    "candidateStopPrice": 21024,
    "previousStopPrice": 21020
  },

  "safety": {
    "monotonicStopValidated": true,
    "riskLayerOverridden": false,
    "duplicateAction": false
  }
}
```

---

# 9. Layer Arbitration：规则冲突解决机制

这是实现中最重要的部分之一。

每一层可以产生一个或多个 candidate action：

```text
Risk Layer:
    EXIT_POSITION @ market
    MOVE_STOP @ hard stop

Profit Layer:
    MOVE_STOP @ trailing
    PARTIAL_EXIT @ 1.5R
    EXIT_POSITION @ 2R

State Layer:
    enable trailing
    mark partial TP triggered
```

然后由 arbitration 统一决策。

推荐规则：

```json
{
  "arbitration": {
    "priorityOrder": [
      "risk",
      "profit",
      "state"
    ],

    "actionPriority": [
      "EXIT_POSITION",
      "PARTIAL_EXIT",
      "MOVE_STOP",
      "PLACE_TAKE_PROFIT",
      "PLACE_STOP",
      "NOTIFY",
      "NO_ACTION"
    ],

    "conflictPolicy": {
      "riskOverridesProfit": true,
      "neverLoosenStop": true,
      "preferEarlierExitWhenRiskTriggered": true,
      "allowProfitToTightenRiskStop": true,
      "deduplicateSameAction": true
    },

    "stopPolicy": {
      "long": {
        "newStopMustBeGreaterOrEqual": "currentStopPrice"
      },
      "short": {
        "newStopMustBeLessOrEqual": "currentStopPrice"
      }
    }
  }
}
```

例子：

```text
当前 long 仓位：
current stop = 21010

Risk Layer 建议 stop = 20980
Profit Layer 建议 stop = 21024

最终采用：
stop = 21024

因为 Profit Layer 收紧了风险。
```

另一个例子：

```text
Risk Layer 触发 maxUnrealizedLoss，要求 EXIT_POSITION
Profit Layer 触发 takeProfit，要求 LIMIT_EXIT

最终采用：
EXIT_POSITION

因为 Risk Layer 优先。
```

---

# 10. 建议的完整 EESpecV2 示例

下面是一个适合你当前现有 EE 优化的默认配置：

```json
{
  "schemaVersion": "ee.v2",
  "eeId": "ee-layered-default-v1",
  "name": "Layered Default EE",
  "scope": "asset",
  "enabled": true,

  "target": {
    "assetClass": "future",
    "symbol": "MNQ",
    "positionScope": "single_position"
  },

  "runtime": {
    "mode": "paper",
    "evaluationFrequency": "on_bar_close",
    "timeframe": "5m",
    "priceSource": "last",
    "allowIntrabarRiskExit": true,
    "allowIntrabarProfitUpdate": false
  },

  "layers": {
    "risk": {
      "enabled": true,
      "priority": 100,

      "hardStop": {
        "enabled": true,
        "mode": "fixed_amount",
        "value": 20,
        "unit": "points",
        "orderType": "stop_market"
      },

      "maxUnrealizedLoss": {
        "enabled": true,
        "value": 30,
        "unit": "points",
        "action": "exit_position"
      },

      "timeStop": {
        "enabled": true,
        "maxHoldingBars": 12,
        "onlyIfNotProfitable": true,
        "action": "exit_position"
      },

      "staleDataExit": {
        "enabled": true,
        "maxDataAgeSeconds": 10,
        "action": "freeze_or_exit",
        "exitIfPositionOpen": false
      }
    },

    "profit": {
      "enabled": true,
      "priority": 50,

      "takeProfit": {
        "enabled": true,
        "mode": "risk_reward",
        "rr": 2.0,
        "action": "exit_position",
        "orderType": "limit"
      },

      "partialTakeProfit": {
        "enabled": false,
        "levels": [
          {
            "id": "tp1",
            "atRR": 1.5,
            "closePercent": 0.5
          }
        ]
      },

      "breakEven": {
        "enabled": true,
        "activateAtRR": 1.0,
        "offset": 1,
        "unit": "points",
        "onceOnly": true
      },

      "trailingStop": {
        "enabled": true,
        "activateAtRR": 1.5,
        "mode": "atr",
        "atrPeriod": 14,
        "atrMultiplier": 2.0,
        "timeframe": "5m",
        "monotonic": true
      },

      "profitGiveback": {
        "enabled": true,
        "activateAtRR": 1.5,
        "maxGivebackPercent": 40,
        "action": "exit_position"
      }
    },

    "state": {
      "enabled": true,
      "initialState": "NEW",

      "positionState": {
        "trackMFE": true,
        "trackMAE": true,
        "trackHighWatermark": true,
        "trackLowWatermark": true,
        "trackHoldingBars": true,
        "trackHoldingSeconds": true
      },

      "transitions": [
        {
          "from": "NEW",
          "to": "ARMED",
          "when": {
            "event": "position_opened"
          }
        },
        {
          "from": "ARMED",
          "to": "PROTECTED",
          "when": {
            "metric": "currentRR",
            "operator": ">=",
            "value": 1.0
          },
          "effects": [
            {
              "type": "enable_rule",
              "ruleId": "breakEven"
            }
          ]
        },
        {
          "from": "PROTECTED",
          "to": "TRAILING",
          "when": {
            "metric": "currentRR",
            "operator": ">=",
            "value": 1.5
          },
          "effects": [
            {
              "type": "enable_rule",
              "ruleId": "trailingStop"
            },
            {
              "type": "enable_rule",
              "ruleId": "profitGiveback"
            }
          ]
        },
        {
          "from": "*",
          "to": "EXIT_PENDING",
          "when": {
            "event": "exit_order_submitted"
          }
        },
        {
          "from": "EXIT_PENDING",
          "to": "EXITED",
          "when": {
            "event": "position_closed"
          }
        }
      ],

      "ruleMemory": {
        "preventDuplicatePartialTP": true,
        "preventStopLoosening": true,
        "rememberTriggeredRules": true
      }
    }
  },

  "arbitration": {
    "priorityOrder": [
      "risk",
      "profit",
      "state"
    ],
    "riskOverridesProfit": true,
    "neverLoosenStop": true,
    "allowProfitToTightenRiskStop": true,
    "deduplicateSameAction": true
  },

  "telemetry": {
    "emitDecisionEvent": true,
    "emitRuleEvaluationEvent": true,
    "emitStateTransitionEvent": true,
    "persistContextSnapshot": true
  }
}
```

---

# 11. 具体执行流程

每次 market data 更新或者 bar close 时，EE 执行：

```text
1. Load EEContext
2. Update State Metrics
3. Run State Pre-Update
4. Evaluate Risk Layer
5. Evaluate Profit Layer
6. Generate Candidate Actions
7. Run Arbitration
8. Validate Safety Rules
9. Emit EEDecision
10. Send Action to Orders Service
11. Persist EEContext
12. Emit Audit Event
```

伪代码：

```python
def evaluate_ee(spec: EESpecV2, context: EEContext, market: MarketSnapshot) -> EEDecision:
    context = update_context_metrics(context, market)

    state_effects = state_layer.pre_update(spec.layers.state, context)
    context = apply_state_effects(context, state_effects)

    risk_candidates = risk_layer.evaluate(spec.layers.risk, context, market)
    profit_candidates = profit_layer.evaluate(spec.layers.profit, context, market)

    candidates = risk_candidates + profit_candidates

    decision = arbitration.resolve(
        candidates=candidates,
        context=context,
        policy=spec.arbitration
    )

    decision = safety.validate_decision(
        decision=decision,
        context=context,
        spec=spec
    )

    context = state_layer.post_update(context, decision)

    persist_context(context)
    emit_audit_event(context, decision)

    return decision
```

---

# 12. 服务实现建议

你现有服务大致可以这样调整：

```text
strategy service / spec strategy service
    负责策略信号、持仓绑定、调用 EE

risk service
    保留账户级 / 策略级 guardrails
    不直接做 position exit

ee engine
    可以先作为 risk service 内部模块
    后续独立为 ee_service

orders service
    执行 EE 输出的标准动作

audit service
    记录 EE 每次判断、规则触发、状态切换、订单结果
```

短期最实用的实现方式：

```text
先不要新增独立 ee_service
先在 risk service 或 spec strategy service 里实现 ee_engine 模块
```

目录建议：

```text
src/
  ee_engine/
    __init__.py
    models.py
    spec.py
    context.py
    evaluator.py
    arbitration.py
    safety.py

    layers/
      risk_layer.py
      profit_layer.py
      state_layer.py

    rules/
      hard_stop.py
      max_unrealized_loss.py
      time_stop.py
      take_profit.py
      partial_take_profit.py
      break_even.py
      trailing_stop.py
      profit_giveback.py

    storage/
      redis_store.py
      mariadb_store.py

    telemetry/
      events.py
      audit.py
```

---

# 13. API 设计

建议提供几个核心 API。

## 1. 创建 EE Context

```http
POST /ee/contexts
```

请求：

```json
{
  "eeSpecId": "ee-layered-default-v1",
  "position": {
    "symbol": "MNQ",
    "side": "long",
    "quantity": 1,
    "entryPrice": 21000,
    "entryTime": "2026-05-29T09:30:00+08:00"
  }
}
```

返回：

```json
{
  "contextId": "ee-pos-20260529-001",
  "state": "ARMED",
  "initialStopPrice": 20980,
  "initialTakeProfitPrice": 21040
}
```

---

## 2. 评估 EE

```http
POST /ee/evaluate
```

请求：

```json
{
  "contextId": "ee-pos-20260529-001",
  "market": {
    "symbol": "MNQ",
    "last": 21038,
    "bid": 21037.75,
    "ask": 21038.25,
    "timestamp": "2026-05-29T10:05:00+08:00",
    "bar": {
      "timeframe": "5m",
      "open": 21030,
      "high": 21042,
      "low": 21028,
      "close": 21038
    }
  }
}
```

返回：

```json
{
  "decisionId": "ee-decision-009",
  "contextId": "ee-pos-20260529-001",
  "state": "TRAILING",
  "action": {
    "type": "MOVE_STOP",
    "targetPrice": 21024,
    "quantity": 1,
    "orderType": "stop_market"
  },
  "source": {
    "layer": "profit",
    "ruleId": "trailingStop"
  },
  "reason": "ATR trailing stop moved upward",
  "explanation": {
    "currentRR": 1.9,
    "mfePoints": 42,
    "previousStopPrice": 21020,
    "newStopPrice": 21024
  }
}
```

---

## 3. 查询 EE Context

```http
GET /ee/contexts/{contextId}
```

返回当前状态、MFE、MAE、规则触发记录、当前 stop / TP 等。

---

## 4. 校验 EE SPEC

```http
POST /ee/specs/validate
```

用于 Studio 保存前校验。

校验规则包括：

```text
hardStop 必须存在，除非明确 allowNoHardStop = true
trailingStop.activateAtRR 不能小于 breakEven.activateAtRR
partialTakeProfit.closePercent 总和不能超过 1
profitGiveback 不能在 MFE tracking 关闭时启用
monotonic stop 必须默认开启
Risk Layer priority 必须高于 Profit Layer
```

---

# 14. 和旧 EE 的兼容方式

现有 EE 大概率是类似：

```text
Fixed RR
ATR Stop
Trailing ATR
```

不要直接废弃。建议做一个 adapter：

```text
Legacy EE Config
    ↓
LegacyAssetEESpec Adapter
    ↓
EESpecV2
```

例如旧配置：

```json
{
  "exitMode": "fixed_rr",
  "stopLoss": 20,
  "rr": 2
}
```

转换成：

```json
{
  "layers": {
    "risk": {
      "hardStop": {
        "enabled": true,
        "mode": "fixed_amount",
        "value": 20,
        "unit": "points"
      }
    },
    "profit": {
      "takeProfit": {
        "enabled": true,
        "mode": "risk_reward",
        "rr": 2.0
      }
    },
    "state": {
      "enabled": true,
      "initialState": "NEW"
    }
  }
}
```

旧的 Trailing ATR：

```json
{
  "exitMode": "trailing_atr",
  "atrPeriod": 14,
  "atrMultiplier": 2
}
```

转换成：

```json
{
  "layers": {
    "risk": {
      "hardStop": {
        "enabled": true,
        "mode": "atr_multiple",
        "atrPeriod": 14,
        "atrMultiplier": 2
      }
    },
    "profit": {
      "trailingStop": {
        "enabled": true,
        "activateAtRR": 1.0,
        "mode": "atr",
        "atrPeriod": 14,
        "atrMultiplier": 2,
        "monotonic": true
      }
    }
  }
}
```

---

# 15. Studio 前端配置方式

Studio 里不要直接暴露一大坨 JSON。建议 UI 按三层展示：

```text
EE Settings
├─ Risk Protection
│  ├─ Hard Stop
│  ├─ Max Floating Loss
│  ├─ Time Stop
│  └─ Data Failure Behavior
│
├─ Profit Management
│  ├─ Take Profit
│  ├─ Partial Take Profit
│  ├─ Break Even
│  ├─ Trailing Stop
│  └─ Profit Giveback
│
└─ State Machine
   ├─ Phase Rules
   ├─ Activation Thresholds
   ├─ Rule Memory
   └─ Conflict Policy
```

默认可以提供几个模板：

```text
Conservative EE
    更早 break even，更小 giveback，更短 time stop

Balanced EE
    1R breakeven，1.5R trailing，2R TP

Trend Following EE
    弱化固定 TP，强化 trailing 和 profit giveback

Scalping EE
    固定 TP + 短 time stop + 快速 breakeven
```

---

# 16. 最推荐的默认模板

对于你现在的 futures / index 短线系统，我建议默认用：

```text
Balanced Layered EE
```

参数：

```text
Initial Stop:
    fixed 20 points

Take Profit:
    RR = 2

Break Even:
    activate at 1R
    move stop to entry + 1 point

Trailing:
    activate at 1.5R
    ATR(14) * 2.0

Profit Giveback:
    activate at 1.5R
    max giveback = 40%

Time Stop:
    12 bars on 5m
    only exit if not profitable

Max Unrealized Loss:
    30 points
```

这个配置的逻辑是：

```text
0R ~ 1R:
    主要靠 hard stop 管风险

1R ~ 1.5R:
    进入 protected 状态，至少不让盈利交易变成大亏

1.5R 以后:
    进入 trailing 状态，允许利润奔跑，但用 giveback 防止大幅回吐

2R:
    可以固定止盈，也可以只 partial take profit，剩余交给 trailing
```

---

# 17. 最终推荐实现路线

## Phase 1：先实现 EESpecV2 和 Context

优先实现：

```text
EESpecV2
EEContext
EEDecision
Risk Layer
Profit Layer
State Layer
Arbitration
```

先不要急着接 live order。

先做到：

```text
给定历史 bar + position
能够输出每一步 EE decision
```

---

## Phase 2：迁移现有 EE 规则

把现有：

```text
Fixed RR
ATR Stop
Trailing ATR
```

迁移为：

```text
Risk Layer: hardStop
Profit Layer: takeProfit / trailingStop
State Layer: activation rules
```

---

## Phase 3：接入 simulation

让 simulation 服务不再直接写死 EE，而是：

```text
simulation service
    ↓
load EESpecV2
    ↓
run ee_engine.evaluate()
    ↓
record EEDecision stream
```

这样你可以对比：

```text
旧 Fixed RR
新 Fixed RR + BreakEven
新 Fixed RR + ATR Trailing
新 Fixed RR + Profit Giveback
```

---

## Phase 4：接入 paper/live

paper/live 时流程变成：

```text
strategy generates entry
    ↓
position opened
    ↓
create EEContext
    ↓
market data update / bar close
    ↓
EE evaluate
    ↓
orders service executes EE action
    ↓
audit service records decision
```

---

# 18. 最终结论

新的 EE 规则不应该围绕“期权支持”来设计，而应该围绕 **现有 EE 的层级化、状态化、可解释化和可审计化** 来设计。

我建议最终模型是：

```text
EE
├─ Risk Layer
│  ├─ Hard Stop
│  ├─ Max Unrealized Loss
│  ├─ Time Stop
│  ├─ Adverse Move Stop
│  └─ Data Failure / Emergency Handling
│
├─ Profit Layer
│  ├─ Take Profit
│  ├─ Partial Take Profit
│  ├─ Break Even
│  ├─ Trailing Stop
│  ├─ Profit Giveback
│  └─ Near Target Adaptive Exit
│
└─ State Layer
   ├─ Position Phase
   ├─ MFE / MAE
   ├─ High / Low Watermark
   ├─ Rule Activation
   ├─ Rule Memory
   └─ Conflict Control
```

最关键的设计点是：

> **Risk Layer 决定不能亏太多，Profit Layer 决定如何赚得更好，State Layer 决定什么时候启用什么规则，以及如何避免规则互相冲突。**

这比单纯增加一个新的 EE rule 更重要。
它会让你的 EE 从“止损止盈参数集合”升级成真正的 **Exit Decision Engine**。
