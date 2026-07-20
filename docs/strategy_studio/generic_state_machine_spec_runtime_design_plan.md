# Strategy Studio 通用状态机与 Spec Runtime 一致性设计方案

## 1. 文档状态

- 状态：设计提案，尚未实现
- 适用范围：Strategy Studio Workflow、Cloud Backtest、Cloud Simulation、Strategy Spec Runtime、Risk Runtime、Exit Engine Runtime
- 目标读者：Strategy Studio、Strategy Spec、Risk、Orders、Simulation、前端与测试开发人员
- 核心约束：不增加 SMC 专用节点；策略形态由通用 feature/window/state-machine 配置表达；风险与平仓行为分别由 Risk Spec 和 EE Spec 唯一表达

## 2. 背景与结论

目标策略包含多周期趋势、确认 Pivot、流动性水平、Sweep、Reclaim、MSS、FVG、限价等待、动态风险距离、账户风险预算和持仓退出等行为。其中 Pivot、Sweep、Reclaim、MSS 和 FVG 之间存在严格的跨 K 线时序关系，不能只用若干互不关联的布尔条件拼接。

本方案不定义任何策略专用节点，而是补齐以下通用能力：

1. `feature.state_machine`：对完整 feature rows 做窗口计算和确定性状态扫描，把状态、变量和事件物化为 feature。
2. `feature.asof_join`：以严格向后、只使用已完成 K 线的方式合并多周期 feature rows。
3. `decision.signal_rule_engine.signalTemplate`：把任意 feature 映射为标准 signal 字段和 reference fields。
4. Risk Spec：负责入场许可、风险距离、仓位 sizing、账户预算和待成交订单生命周期。
5. EE Spec：负责成交后的保护止损、止盈、保本、时间退出和交易时段结束强平。
6. 统一订单生命周期：Backtest、Simulation 和实时 Spec Runtime 共享 pending order、fill、cancel、Risk、EE 的语义实现。

实现后，SMC 只是 `feature.state_machine` 的一组配置；同一节点还可表达突破确认、均线交叉后的回踩、开盘区间、波动率状态切换、事件驱动 setup 等其他策略。

## 3. 非目标

- 不新增 `feature.smc_*`、`decision.smc_*` 或其他策略命名节点。
- 不在 Backtest、Simulation 或 Strategy Spec runner 中硬编码策略阈值。
- 不使用 `decision.coded_signal` 作为正式实现。
- 不在浏览器端计算交易 feature、状态转移、风险或退出决策。
- 不通过逐根 K 线重新执行整个 Workflow DAG 实现历史回放。
- 不为缺失 feature、缺失账户数据、缺失合约元数据或不支持的规则提供静默 fallback。
- 不改变 `workflowId` 仅用于链路追踪、deployment 才是交易归因 owner 的既有约束。

## 4. 语义所有权

### 4.1 唯一所有者

| 语义 | 唯一所有者 | 说明 |
|---|---|---|
| 行情与基础指标 | Stage Graph feature nodes | bars、EMA、ATR、Pivot、rolling feature |
| 跨行状态与策略 setup | `feature.state_machine` | 只输出 feature 和 entry candidate references |
| 多周期对齐 | `feature.asof_join` | 只允许 causal backward join |
| 信号候选 | `decision.signal_rule_engine` | 生成 entry candidate，不决定账户风险与退出 |
| 入场许可、仓位、挂单风控 | `riskManagementSpec` | Risk Spec 是唯一风险语义来源 |
| 订单提交机制 | `orderSpec` | 订单类型、TIF、路由、broker 能力 |
| 成交后退出 | `exitEngineSpec` | EE Spec 是唯一平仓语义来源 |
| 调度、数据准备、状态持久化、审计 | Runner/Runtime | 不拥有交易决策阈值 |

### 4.2 禁止双重执行

对于采用本方案的 publishable Strategy Spec：

- Stage Graph 不允许启用 `risk.*` 节点；风险必须放在 `riskManagementSpec`。
- Stage Graph 不允许启用 `exit.*` 节点；退出必须放在 `exitEngineSpec`。
- Stage Graph 可以产生技术参考值，例如 `structureExtreme`、`zoneLower`、`zoneUpper`，但不得直接决定最终止损、仓位数量或退出动作。
- Risk Spec 可以根据 signal reference fields 生成 `effectiveStopPrice`、`riskDistance` 和 `effectiveQuantity`。
- EE Spec 使用 Risk 决策快照初始化并维护仓位保护。

旧 Workflow 可以继续按原有 ownership 运行，但不得自动混用两套语义。迁移必须显式选择 ownership 并通过校验。

## 5. 总体架构

```text
5m bars -> indicator pack ----┐
                              +-> causal ASOF join -> state machine -> signal rule -> trade signal batch
1h bars -> indicator pack ----┘                                         |
                                                                         v
                                                               Risk Spec pre-entry
                                                                         |
                                                                         v
                                                                  Pending Order
                                                                         |
                                                  Risk Spec pending-order evaluation
                                                                         |
                                                                         v
                                                                       Fill
                                                                         |
                                                                         v
                                                                       EE Spec
```

Canonical shared semantics 建议位于：

```text
packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/
  feature_frame.py
  window_dsl.py
  state_machine.py
  asof_join.py
  signal_rule_engine_dsl.py

packages/ati-shared-sdk/src/ati_shared_sdk/common/
  risk_runtime.py
  ee_engine.py
  order_lifecycle.py
  runtime_plan.py
```

Cloud Studio、Backtest、Simulation 和 Strategy Spec Runtime 必须调用上述共享实现，不得复制规则。

## 6. FeatureFrame 通用契约

### 6.1 输入要求

FeatureFrame 是按时间排序的行序列，每行至少包含：

```text
symbol
timestamp
timeframe
open
high
low
close
volume
```

要求：

- 存储和接口时间为 UTC，并保留 `Z` 或 `+00:00`。
- `timestamp` 的含义必须在数据契约中明确为 bar start；如存在 `end`，状态机与 ASOF join 应优先使用 `end`。
- 只有 `is_closed != false` 且 bar end 不晚于 evaluation time 的 K 线才能进入状态机。
- 输入先按 `partitionBy + orderBy + stableSequence` 稳定排序。
- 相同 partition 内出现重复时间戳、逆序或缺口时必须产生结构化错误；是否允许 replay 由运行策略明确配置，不能静默跳过。

### 6.2 输出要求

节点继续输出标准 `feature_set`：

```json
{
  "type": "feature_set",
  "data": {
    "latest": {},
    "featureRows": [],
    "rows": 0,
    "symbol": "MNQ"
  },
  "meta": {
    "featureNames": [],
    "stateMachineVersion": "feature_state_machine.v1"
  },
  "artifacts": {},
  "trace": {},
  "stats": {}
}
```

`featureRows` 行数必须与输入执行周期 rows 完全一致。预热期 feature 使用 `null/false`，不能删除行，否则后续 signal timestamp 对齐会漂移。

## 7. `feature.state_machine` 节点

### 7.1 节点合同

```text
nodeType: feature.state_machine
category: feature
inputKeys: [features]
outputObjectType: feature_set
vectorized: required
statefulRealtime: required
```

节点配置顶层结构：

```json
{
  "version": "feature_state_machine.v1",
  "partitionBy": ["symbol"],
  "orderBy": "timestamp",
  "evaluation": {
    "trigger": "bar_close",
    "transitionPolicy": "first_match",
    "assignments": "simultaneous",
    "nullConditionPolicy": "false"
  },
  "parameters": {},
  "windows": {},
  "stores": {},
  "machines": [],
  "exports": {}
}
```

### 7.2 Window DSL

首版支持：

```text
shift(feature, bars)
rolling_min(feature, window, min_periods)
rolling_max(feature, window, min_periods)
rolling_median(feature, window, min_periods)
rolling_sum(feature, window, min_periods)
rolling_count(condition, window, min_periods)
rolling_any(condition, window, min_periods)
rolling_all(condition, window, min_periods)
bars_since(condition)
value_when(condition, value, occurrence)
cumulative_count(condition)
```

禁止：

- 负 shift；
- centered rolling；
- 引用未来 timestamp；
- 动态执行 Python；
- 未注册函数；
- 在表达式中访问未声明字段。

3左3右 Pivot 的确认语义示例：

```text
candidateIndex = currentIndex - 3
pivotLowConfirmed = low[-3] == rolling_min(low, 7)
```

Pivot 在当前确认行产生 feature，并通过 `pivotSourceBarIndex=currentIndex-3` 保留来源；不得把确认结果回写到历史行。

### 7.3 变量与集合

标量类型：

```text
float, integer, boolean, string, timestamp, bar_index
```

集合类型：

```text
bounded_list, level_set
```

标量操作：

```text
set, clear, increment, min_assign, max_assign
```

集合操作：

```text
insert, remove, remove_where, mark, select_latest,
select_nearest_above, select_nearest_below, count
```

集合必须配置：

```text
maxItems, maxAgeBars, deduplicateBy, overflowPolicy
```

`level_set` 是通用价格水平容器，可被 Pivot、开盘区间、缺口、支撑阻力和目标阶梯复用。

### 7.4 状态转移

每根输入行只允许每个 machine 执行最多一次 transition：

```text
读取上一行 state/variables/stores
-> 计算当前行 windows
-> 按 priority 和声明顺序评估 transition
-> 选择第一条匹配 transition
-> 同时计算 assignments
-> 原子提交 state/variables/stores
-> 生成当前行 exports
```

示例：

```json
{
  "id": "sweep_detected",
  "from": ["LEVEL_SELECTED"],
  "to": "SWEEP_DETECTED",
  "priority": 100,
  "when": "low <= liquidityLevel - minSweep and low >= liquidityLevel - maxSweep",
  "set": {
    "sweepExtreme": "low",
    "sweepBarIndex": "barIndex",
    "reclaimDeadline": "barIndex + reclaimWaitBars"
  }
}
```

Assignments 必须使用 transition 前的同一快照计算，避免字段声明顺序影响结果。

### 7.5 Feature exports

状态机状态和变量必须可输出为标量 feature：

```json
{
  "exports": {
    "setupState": "machine.longSetup.state",
    "setupStateAgeBars": "machine.longSetup.stateAgeBars",
    "setupSequence": "machine.longSetup.sequence",
    "liquidityLevel": "machine.longSetup.variables.liquidityLevel",
    "structureExtreme": "machine.longSetup.variables.sweepExtreme",
    "zoneLower": "machine.longSetup.variables.fvgLower",
    "zoneUpper": "machine.longSetup.variables.fvgUpper",
    "entryCandidatePrice": "(zoneLower + zoneUpper) / 2",
    "entryCandidateReady": "machine.longSetup.state == 'ENTRY_READY'",
    "lastTransitionId": "machine.longSetup.lastTransitionId"
  }
}
```

必须自动输出或允许配置输出：

```text
state, stateAgeBars, transitioned, enteredState, exitedState,
lastTransitionId, sequence
```

`sequence` 使用 partition 内确定性累计整数，不使用随机 UUID。

## 8. `feature.asof_join` 节点

### 8.1 节点合同

```text
nodeType: feature.asof_join
category: feature
inputKeys: [primary, contextFeaturesList]
contextFeaturesList.allowMultiple: true
outputObjectType: feature_set
```

配置示例：

```json
{
  "version": "feature_asof_join.v1",
  "leftTime": "end",
  "rightTime": "end",
  "direction": "backward",
  "allowExactMatches": true,
  "requireClosed": true,
  "partitionBy": ["symbol"],
  "prefixByTimeframe": true,
  "missingMatchPolicy": "null"
}
```

硬约束：

- 只能使用 backward join；
- `requireClosed=true` 对 publishable workflow 强制开启；
- 右侧 `end <= left.end`；
- 缺少高周期数据时产生 `null` feature，由 validator/Risk Spec 明确 block；
- 不能把形成中的1h K线合并到5m行。

## 9. Signal Rule 扩展

当前 Signal Rule 只能以当前 close 作为标准 entry price。需要增加通用 `signalTemplate`：

```json
{
  "version": "signal_rule_engine.dsl.v2",
  "direction": "long_only",
  "combine": "all",
  "entryRules": [],
  "exitRules": [],
  "signalTemplate": {
    "entryPrice": {"type": "feature", "ref": "entryCandidatePrice"},
    "referenceLevels": {
      "structureExtreme": {"type": "feature", "ref": "structureExtreme"},
      "zoneLower": {"type": "feature", "ref": "zoneLower"},
      "zoneUpper": {"type": "feature", "ref": "zoneUpper"}
    },
    "metadata": {
      "setupSequence": {"type": "feature", "ref": "setupSequence"}
    }
  }
}
```

规则：

- Template 只能引用已声明 upstream feature、bar、constant、parameter。
- Signal Rule 不计算最终止损和 quantity。
- `referenceLevels` 作为 Risk/EE 输入，必须随 signal 审计落库。
- Template 中缺失 required feature 时不生成信号，并返回 blocking validation/runtime issue。
- `execution.trade_signal_batch` 必须原样保留已注册 signal extension fields。

## 10. Runtime Semantics Spec

为防止 Workflow 和 Spec 重复执行风险或退出逻辑，新增通用顶层规格：

```json
{
  "runtimeSemanticsSpec": {
    "schemaVersion": "runtime_semantics.v1",
    "featureOwner": "stage_graph",
    "signalOwner": "stage_graph",
    "riskOwner": "risk_management_spec",
    "exitOwner": "exit_engine_spec",
    "orderOwner": "order_spec",
    "statefulFeatureRuntime": {
      "checkpointScope": "deployment_node_partition",
      "outOfOrderPolicy": "fail",
      "gapPolicy": "require_replay",
      "versionMismatchPolicy": "require_replay"
    }
  }
}
```

### 10.1 Schema 修改

在 `packages/ati-shared-sdk/src/ati_shared_sdk/common/schemas/strategy_spec.py` 增加：

```text
RuntimeSemanticsSpec
StatefulFeatureRuntimeSpec
StrategySpecDocument.runtimeSemanticsSpec
```

必须使用 `extra="forbid"` 和枚举字段，不能把 ownership 当作任意 metadata。

### 10.2 校验规则

当 `riskOwner=risk_management_spec`：

- `riskManagementSpec.enabled` 必须为 true；
- Stage Graph 中不得存在 enabled `risk.*` 节点；
- 所有 Risk rule type/scope 必须在共享 registry 注册；
- Risk rule 引用的 signal/feature/account 字段必须在输入合同中可解析。

当 `exitOwner=exit_engine_spec`：

- `exitEngineSpec.enabled` 必须为 true；
- Stage Graph 中不得存在 enabled `exit.*` 节点；
- EE ruleId 必须在共享 EE registry 注册；
- 至少存在一个 required protective stop 或显式的无止损禁止策略；实盘不允许无保护仓位。

当 Stage Graph 包含 `feature.state_machine`：

- `runtimeSemanticsSpec.statefulFeatureRuntime` 必填；
- publishable workflow 必须使用 `feature_state_machine.v1` 的已注册版本；
- Backtest/Simulation/Live capability registry 都必须声明支持该版本；
- 任一 runtime 不支持时阻止发布，不允许只在 Studio 可运行。

## 11. Workflow 到 Strategy Spec 的解析一致性

### 11.1 Studio Workflow 保存与校验

Workflow validator 必须执行：

1. Node registry 校验 node type、input key、fromPath 和 output contract。
2. 编译 Window DSL 和 State Machine DSL。
3. 校验所有变量、store、machine、transition、export 引用。
4. 推导 `feature.state_machine` exports feature catalog。
5. 校验 Signal Rule refs 和 `signalTemplate` refs。
6. 校验多周期 ASOF join 的订阅完整性。
7. 校验 `runtimeSemanticsSpec` ownership。
8. 校验 Risk/EE rule registry、字段引用和 action capability。

错误必须至少包含：

```text
code, severity, path, nodeId, machineId, transitionId, ruleId, message
```

### 11.2 Strategy Spec 导出

`cloud/backend/src/strategy_studio_service/service.py::_build_strategy_spec()` 必须完整保存：

- `feature.state_machine` node type 与全部 config；
- `feature.asof_join` node type 与全部 config；
- `decision.signal_rule_engine` DSL v2 与 `signalTemplate`；
- edges 的 `toInputKey/fromPath`；
- registry 推导的正确 `outputObjectType=feature_set`；
- `runtimeSemanticsSpec`；
- Risk/EE/Order Spec；
- data subscriptions 和所有 timeframe。

禁止在导出时：

- 展开状态机为 runner-specific 代码；
- 丢弃未知但已注册的 config 字段；
- 把多输入边折叠成单一输入；
- 把高周期订阅改写成主周期；
- 把 Risk/EE 规则重新生成为 Stage Graph 节点。

### 11.3 Strategy Spec 导入与运行时重建

`src/strategy_spec_service/service.py::_build_workflow_definition()` 当前负责从 `stageGraphSpec` 重建 `StrategyStudioWorkflowDefinition`。修改后必须：

- 原样重建新增节点及 config；
- 原样重建多输入 edges；
- 将 `runtimeSemanticsSpec` 注入 Workflow execution context 或 compiled runtime plan；
- 不把 Risk/EE Spec 节点化；
- 在执行 Workflow 前完成同一套 registry 和 DSL 编译校验；
- 缺少 node/runtime capability 时阻止 deployment start/resume。

### 11.4 Round-trip 不变量

必须满足：

```text
normalize(workflow)
-> StrategySpec
-> runtime workflow
-> normalize(runtime workflow)
```

以下内容保持一致：

```text
node ids/types/enabled/config
edge endpoints/input keys/from paths
output node and output contract
feature export catalog
subscriptions and timeframes
risk/ee/order/runtime semantics specs
```

比较时允许忽略：

```text
generatedAt, specHash, UI layout, display-only metadata
```

## 12. 统一 Compiled Runtime Plan

新增共享编译入口：

```text
compile_strategy_runtime_plan(spec, capabilities) -> CompiledStrategyRuntimePlan
```

计划对象至少包含：

```text
normalizedSpec
compiledWorkflow
compiledWindowPrograms
compiledStateMachines
compiledSignalRules
compiledRiskRulesByScope
compiledEERules
compiledOrderPolicy
subscriptionPlan
featureCatalog
capabilityRequirements
specHash
```

使用方：

- Strategy Studio validate/publish；
- Backtest run create；
- Simulation run create；
- Strategy Spec deployment create/update/start/resume；
- Runtime health/capability preview。

所有入口必须在排队或启动前完成编译。运行过程中不再临时猜测字段或规则。

## 13. 实时状态与 Checkpoint

### 13.1 主键

Checkpoint key：

```text
deploymentId + workflowVersion/specHash + nodeId + partitionKey
```

存储在 deployment runtime state：

```json
{
  "stateMachineCheckpoints": {
    "<specHash>:<nodeId>:<partitionKey>": {
      "schemaVersion": "state_checkpoint.v1",
      "configHash": "...",
      "lastInputTimestamp": "...Z",
      "lastInputBarIndex": 0,
      "machines": {},
      "stores": {},
      "checksum": "..."
    }
  }
}
```

### 13.2 一致性要求

- Checkpoint 与 `lastProcessedBarTimestamps` 必须在同一原子更新中提交。
- 重复 bar 事件必须幂等，不重复递增 sequence，不重复生成 signal。
- config hash 或 spec hash 不一致时必须要求 replay。
- gap、乱序、时间回退和 partition 改变必须阻止继续推进。
- Replay 从足够覆盖状态机最大窗口和 store 最大年龄的 warmup 范围开始。
- Replay 完成结果必须与从头全量扫描结果一致。
- 停止、删除 deployment 时按 deployment owner 清理 checkpoint。

## 14. Risk Spec 扩展

### 14.1 Scope 扩展

在现有：

```text
preEntry, order, position, account, global
```

基础上增加：

```text
pendingOrder
```

Risk decision action 扩展为：

```text
ALLOW
BLOCK
DEGRADE
CANCEL_PENDING_ORDER
HALT_NEW_ENTRIES
```

### 14.2 通用新增规则

#### `feature_predicate_gate`

对 signal 附带的 feature snapshot 或 runtime latest feature 做通用条件判断，用于趋势、波动率、位置和数据完整性过滤。

#### `reference_stop_distance_band`

根据 signal reference field 加通用 tick/ATR buffer，计算候选止损、risk distance 和每合约风险，并校验最小/最大 ATR 距离。

#### `risk_budget_position_sizing`

按账户净值比例、止损距离、point value、手续费和预期滑点计算 quantity。缺少任一 required input 时 block。

#### `pending_order_max_age`

按 bar 数或秒数取消未成交订单。

#### `pending_order_reference_invalidation`

通过通用 operand/operator 比较 market、latest features 和 signal reference fields，满足条件时取消挂单。

#### `cooldown_after_realized_loss`

只在已实现亏损满足阈值时启动 cooldown，不等价于普通下单后 cooldown。

#### `period_loss_budget`

支持 day/week/month，单位支持 currency、equity_pct、R，达到阈值后停止新开仓。

### 14.3 Risk 字段合同

Risk evaluator 的结构化输入至少包括：

```text
signal
signalFeatureSnapshot
latestFeatureSnapshot
market
account
instrument
order
pendingOrder
lifecycle
clock
```

禁止使用散落的同名字段猜测来源。每个 rule registry 项必须声明 required input paths。

## 15. EE Spec 扩展

通用新增规则：

### `hard_stop.reference_price`

读取 Risk 决策生成的 `effectiveStopPrice`，创建 `STOP_MARKET` 保护。required reference 缺失时不得形成裸仓。

### `time_stop.mfe_below_rr`

持仓达到指定 bars 后，如果累计 MFE/R 小于阈值则退出。

### `time_stop.max_holding`

达到最大 bars 或 seconds 后退出。

### `session_close.flatten`

按配置 timezone 和 session close 时间强制退出。

### 仲裁扩展

```json
{
  "sameBarStopAndTarget": "stop_first",
  "samePriority": "risk_first",
  "oneCloseActionPerEvaluation": true
}
```

现有 `take_profit.rr` 和 `break_even.after_rr` 继续复用共享 EE evaluator；`break_even.after_rr` 增加通用 `offsetTicks` 和 bar-close confirmation 配置。

## 16. 统一订单生命周期

新增共享 `order_lifecycle` 语义层：

```text
ENTRY_CANDIDATE
-> RISK_ALLOWED
-> PENDING_ORDER
-> FILLED | CANCELLED | EXPIRED | REJECTED
-> POSITION_OPEN
-> POSITION_CLOSED
```

每根执行周期 K 线处理顺序：

```text
1. 推进 feature/state machine
2. 生成 entry candidate
3. 对新 candidate 执行 Risk preEntry/order
4. 对已有 pending order 执行 Risk pendingOrder
5. 处理 cancel/expire
6. 对仍有效订单检查成交
7. 成交后立即初始化 EE/保护订单
8. 对已有仓位执行 EE
9. 更新账户、订单、仓位、checkpoint 和审计事件
```

限价成交：

```text
BUY LMT: low <= limitPrice
SELL LMT: high >= limitPrice
```

同一 K 线同时覆盖入场、止损和止盈时：

- 有1m/tick数据时使用低周期路径；
- 无低周期数据时使用 `entry -> stop -> target` 保守顺序；
- 选择结果写入 execution trace。

## 17. Backtest 修改方案

`cloud/backend/src/strategy_studio_service/backtest_runner.py`：

1. 在 run create 前调用 `compile_strategy_runtime_plan`。
2. 将 `feature.state_machine` 注册为 vectorized-capable feature node。
3. 一次性执行 feature/window/state scan，不逐 bar 执行 Workflow。
4. 保持 `featureRows` 与 primary bars 一一对应。
5. Signal Rule 使用 DSL v2 产生 timestamp-matched candidates。
6. 删除“signal 下一根直接按 open/close 成交”的该策略路径，统一进入 `order_lifecycle`。
7. 每根 K 线依次运行 Risk pendingOrder 与 EE。
8. Risk/EE decisions 必须来自 compiled spec，runner 不保存业务阈值。
9. 报告增加 state transition、pending-order、Risk、EE、intrabar arbitration trace。

长区间仍可保留 worker 内存安全限制，但不能把不支持的新节点回退到错误语义。

## 18. Simulation 修改方案

`cloud/backend/src/strategy_studio_service/simulation_runner.py`：

1. 与 Backtest 使用同一 `CompiledStrategyRuntimePlan`。
2. 基线 replay 使用相同 FeatureFrame、ASOF join、状态机、Risk、EE 和订单生命周期。
3. 参数扰动只修改 Spec/Workflow 参数，再重新编译；不得在 runner 内直接改变交易结果。
4. Monte Carlo 基于已生成的 canonical trade ledger，不重新解释状态机。
5. 失败场景通过输入事件或 capability 注入实现，例如 stale quote、broker reject、timeout；不修改策略规则。
6. 输出记录 workflow config hash、risk spec hash、ee spec hash、order spec hash 和 runtime plan hash。

## 19. Strategy Spec Runtime 修改方案

`src/strategy_spec_service/service.py`：

1. 导入/部署时解析 `runtimeSemanticsSpec`。
2. create/update/start/resume 前调用统一编译器和 capability validator。
3. `_build_workflow_definition()` 原样重建新增节点和边。
4. 运行前加载 state-machine checkpoint，并按节点/partition 注入正式 state channel，不复用普通 user variables。
5. Workflow Engine 返回最新 state checkpoint 和 feature snapshot。
6. 在提交 signal 前执行 Risk preEntry/order。
7. 将 allowed entry 交给统一 order lifecycle，而不是直接把每个 signal 当作立即成交订单。
8. 对 pending order 的每个 primary bar close 执行 Risk pendingOrder。
9. Fill 后用 Risk snapshot 初始化 EE；EE 使用 canonical deployment owner。
10. 原子更新 checkpoint、processed timestamp、order lifecycle 和审计事件。
11. 重启恢复时从 deployment runtime state 恢复，不从最近 signal 猜测状态机变量。

新增审计事件建议：

```text
workflow.state_machine.transitioned
workflow.state_machine.checkpoint_saved
workflow.state_machine.replay_required
risk.pending_order.cancelled
order.pending.created
order.pending.expired
order.entry.filled
ee.position.protection_initialized
```

## 20. Node Registry、StageGraph 与 Capability

需要同步更新：

- `packages/.../workflow_runtime/builtin_nodes.py`
- `packages/.../workflow_runtime/schemas.py`
- `packages/.../node_semantics_registry.py`
- Cloud Studio node registry API
- Strategy Spec `WORKFLOW_NODE_TYPES`
- StageGraph output object type 映射
- Agent/LLM `node_registry.json`
- 前端 node palette、配置表单、edge contracts
- Backtest/Simulation/Live capability registry

新增 capability IDs：

```text
feature.state_machine@feature_state_machine.v1
feature.asof_join@feature_asof_join.v1
decision.signal_rule_engine@signal_rule_engine.dsl.v2
risk.pending_order@risk_pending_order.v1
ee.reference_stop@ee_reference_stop.v1
order.lifecycle@order_lifecycle.v1
```

发布校验应取各 runtime capability 的交集。任一目标 runtime 不支持时，不允许发布为可部署版本。

## 21. Workflow 新增、修改与评估的 LLM Prompt 方案

### 21.1 改造目标与边界

LLM 只负责把用户意图转换为结构化候选结果，不负责决定协议是否合法，也不直接写回或运行 Workflow。需要覆盖三类任务：

1. `workflow_generation`：根据策略意图生成完整候选 Workflow。
2. `workflow_revision`：基于明确的当前版本生成结构化 patch。
3. `workflow_change_evaluation`：只读评估当前 Workflow 或候选 patch 的影响、风险和验证要求。

三类任务必须遵循相同的节点注册表、Feature Contract、Runtime Semantics、Risk/EE 与 Runtime Capability 约束。LLM 输出之后必须由后端完成确定性解析、内存态 patch、编译和校验；校验失败时只返回业务校验问题，不允许自动补默认节点、静默降级或带病保存。

Prompt 的实际生效源为数据库 `config` 表中的 `llm.prompt.templates` 配置项。`packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py` 内置模板仅用于初始化或无配置环境的 bootstrap，不能作为生产修改的唯一落点。发布模板时必须：

- 保持现有 module 名兼容调用方：
  - `agents_strategy_studio_v2_workflow_generation`
  - `agents_strategy_studio_v2_workflow_revision`
  - `agents_strategy_studio_v2_workflow_evaluation`
  - `strategy_research_workflow`
- 为模板增加不可变的 `templateVersion` 和 `contractVersion`。
- 通过受控配置迁移更新 `llm.prompt.templates`，并使 LLM 模板缓存失效。
- 在 Agent artifact、审计日志和 validation report 中记录 module、template id/version、contract version、附件 manifest hash 和模型版本。
- 在回滚模板时同时回滚兼容的输出 schema 和附件契约，不能只回滚自然语言正文。

### 21.2 Prompt 的共同硬约束

所有生成、修改和评估 Prompt 都必须包含以下规则：

1. 只能使用 `node_registry.json` 中存在且目标 runtime capability 支持的节点、配置字段、输入契约和输出路径。
2. 状态逻辑使用通用 `feature.state_machine`，多周期对齐使用 `feature.asof_join`；不得生成 SMC、Sweep、MSS、FVG 等策略专用节点类型。
3. `feature.state_machine` 的 state、variables、bounded stores 和 exports 都是通用配置；可供下游使用的值必须显式导出为 Feature Contract 中的 feature。
4. Signal 只读取已声明 feature，使用 `signal_rule_engine.dsl.v2` 和 `signalTemplate`；不得生成 `decision.coded_signal` 或任意 Python。
5. 仓位、入场风险、pending order 风险与账户限制只能写入 `runtimeSpecs.riskSpec`；止损、止盈、保本、时间退出和强平只能写入 `runtimeSpecs.eeSpec`。
6. Workflow 节点不得重复实现 Risk/EE 行为；`runtimeSemanticsSpec` 必须声明唯一 owner。
7. Backtest、Simulation、Paper/Live 的支持情况以 `runtime_capability_matrix.json` 为准，不能根据节点名称猜测。
8. 多周期引用必须采用闭合 K 线与 backward ASOF 语义；任何未来引用、负 shift、未闭合高周期数据或同一时间戳不确定排序都必须报告为阻断问题。
9. 不得声称策略盈利、鲁棒或可上线；性能结论只能引用附件中的真实证据。
10. 附件缺失、版本不兼容、目标版本过期或意图冲突时，返回 `needs_input`/`blocked`，不得自行创造协议或 fallback。

### 21.3 统一附件 Manifest

每次 LLM 调用首先附加 `attachment_manifest.json`。Manifest 示例：

```json
{
  "schemaVersion": "llm_attachment_manifest.v1",
  "taskType": "workflow_revision",
  "targetWorkflowId": "wf-123",
  "baseWorkflowVersion": 17,
  "baseSpecHash": "sha256:...",
  "promptContractVersion": "workflow_llm_contract.v2",
  "attachments": [
    {
      "name": "current_workflow.json",
      "schemaVersion": "strategy_studio_workflow.v2",
      "sha256": "...",
      "authority": "hard_constraint",
      "required": true,
      "purpose": "待修改的精确当前版本"
    }
  ]
}
```

Manifest 中的 hash 由后端对 canonical JSON 计算。LLM 返回值必须回显 `baseWorkflowVersion`、`baseSpecHash`、`promptContractVersion` 和它实际使用的附件 hash；后端不得信任回显值，而是将其与本次请求上下文比较，用于拒绝陈旧结果。

附件按如下优先级解释：

1. `hard_constraint`：schema、registry、当前 Workflow/Spec、Runtime Semantics、capability、Risk/EE/Order registry。
2. `user_intent`：本次新增或修改目标，以及用户明确限制。
3. `validation_evidence`：确定性 validator、compiler、backtest、simulation 结果。
4. `reference`：相关 Workflow、研究 idea、PineScript、字幕和说明文档。

低优先级附件不能覆盖高优先级合同。两个同级权威附件冲突时必须输出 `needs_input`，并列出冲突 path。

### 21.4 必须提供的附件

| 附件 | 生成 | 修改 | 评估 | 内容与用途 |
|---|---:|---:|---:|---|
| `attachment_manifest.json` | 必须 | 必须 | 必须 | 附件版本、hash、authority、目标版本 |
| `strategy_intent.json` | 必须 | 必须 | 可选 | 用户目标、timeframe、数据、执行与风险约束 |
| `current_workflow.json` | 参考时 | 必须 | 必须 | 修改/评估的精确目标；不得只传摘要 |
| `current_strategy_spec.json` | 不适用 | 必须 | 必须 | Workflow 已解析出的完整 Strategy Spec |
| `workflow_schema.llm.json` | 必须 | 必须 | 必须 | 精简输出 schema，字段与完整后端 schema 同源生成 |
| `node_registry.json` | 必须 | 必须 | 必须 | 节点、config、input/output、fromPath、capability id |
| `feature_contract.json` | 必须 | 必须 | 必须 | 上游 feature 名、类型、nullability、timeframe、lineage |
| `runtime_semantics_contract.json` | 必须 | 必须 | 必须 | Signal/Risk/EE/Order owner 与禁止重复执行规则 |
| `risk_rule_registry.json` | 必须 | 必须 | 必须 | 通用 rule、scope、action、required inputs、版本 |
| `ee_rule_registry.json` | 必须 | 必须 | 必须 | 通用退出规则、trigger basis、arbitration、版本 |
| `order_lifecycle_contract.json` | 必须 | 必须 | 必须 | candidate/pending/fill/protection/cancel/expire 状态合同 |
| `runtime_capability_matrix.json` | 必须 | 必须 | 必须 | Debug/Backtest/Simulation/Paper/Live 能力交集 |
| `validation_report.json` | 可选 | 必须 | 必须 | 当前 deterministic issues、warning、compiler 结果 |
| `candidate_patch.json` | 不适用 | 不适用 | 评估修改时必须 | 待评估 patch，不允许先写回再评估 |
| `backtest_summary.json` / `simulation_summary.json` | 可选 | 可选 | 可选 | 仅作为证据，包含数据区间、成本和 runtime version |

附件内容还需要做以下调整：

- `node_registry.json` 增加 `feature.state_machine@feature_state_machine.v1`、`feature.asof_join@feature_asof_join.v1` 和 `decision.signal_rule_engine@signal_rule_engine.dsl.v2`，并携带每个节点的 `supportedRuntimes`、`configSchemaVersion` 和 feature lineage 行为。
- `feature_contract.json` 必须由候选图上游节点和注册表确定性推导，不能由 LLM 自由声明；状态机 export 应包含 `machineId/exportName/dtype/nullability/sourceTimeframe/availableAt`。
- `runtime_semantics_contract.json` 必须列出 `signalOwner/riskOwner/eeOwner/orderLifecycleOwner/checkpointOwner` 和冲突矩阵。
- Risk registry 增加通用 `pendingOrder` scope、reference-price distance、risk-budget sizing、cooldown、period loss budget 等能力；EE registry 增加 reference stop、MFE/R time stop、max holding、session flatten 和 intrabar arbitration。
- Capability matrix 必须明确某能力是 `supported`、`unsupported` 还是 `preview_only`；缺少目标 runtime 的记录视为 unsupported。
- `validation_report.json` 必须使用稳定的 issue code、JSON path、severity、runtime 和 remediation，不以自然语言摘要替代机器字段。
- 用户上传的 PineScript、字幕和说明文档只能作为 `reference`；截断时在附件 metadata 中记录原始 hash、总长度和截断范围，不能让截断文本看起来像完整来源。

Workflow 明文和 Strategy Spec 明文仍受内部/管理员边界约束。普通 UI 不直接下载或预加载上述内部附件；由 Agents/Strategy Studio 后端在管理员校验或可信服务调用之后构造并直传 LLM service，artifact 对普通 UI 只暴露安全摘要。

### 21.5 Workflow 生成 Prompt 与输出合同

现有 `strategy_research_workflow` 中固定要求四节点、`feature.indicator_pack` 和 DSL v1 的规则必须替换。新 Prompt 应要求根据 intent 选择最小通用图，不强制出现无意义的 indicator pack；需要顺序事件时使用通用状态机，需要多周期时使用 ASOF join。

生成输出：

```json
{
  "schemaVersion": "workflow_generation_result.v2",
  "promptContractVersion": "workflow_llm_contract.v2",
  "attachmentHashes": {},
  "workflow": {},
  "assumptions": [],
  "featureLineage": [
    {
      "feature": "setup.ready",
      "sourceNodeId": "setup-machine",
      "sourcePath": "$.features.setup.ready",
      "timeframe": "5m"
    }
  ],
  "capabilityRequirements": [],
  "validationExpectations": []
}
```

Prompt 必须说明 `workflow` 是完整候选图，`runtimeSpecs`、`runtimeSemanticsSpec`、subscription 和 timeframe 不再由后端静默用默认值补齐。如果产品仍需模板初始化，应在调用 LLM 之前由后端建立明确 baseline，并把完整 baseline 作为 hard-constraint 附件；LLM 只能在 schema 允许范围内修改。

`strategy_research_workflow` 与 Agent generation 使用同一附件 builder 和输出合同，避免研究导入路径继续生成 DSL v1 图。研究来源 lineage 可保留在 metadata，但不得改变节点和运行时语义。

### 21.6 Workflow 修改 Prompt、Patch DSL 与并发控制

修改任务不得依赖“nodes 按 nodeId 自动合并、`_delete=true`”这类隐式 patch 语义。新增通用版本化 Patch DSL：

```json
{
  "schemaVersion": "workflow_patch.v2",
  "workflowId": "wf-123",
  "baseWorkflowVersion": 17,
  "baseSpecHash": "sha256:...",
  "promptContractVersion": "workflow_llm_contract.v2",
  "attachmentHashes": {},
  "summary": "增加通用状态机并把状态导出为 feature",
  "operations": [
    {
      "op": "add_node",
      "nodeId": "setup-machine",
      "value": {},
      "precondition": {"nodeMustNotExist": true}
    },
    {
      "op": "add_edge",
      "edgeKey": "bars->setup-machine:bars",
      "value": {},
      "precondition": {"edgeMustNotExist": true}
    },
    {
      "op": "replace_runtime_spec",
      "path": "/runtimeSpecs/riskSpec",
      "value": {},
      "precondition": {"expectedValueHash": "sha256:..."}
    }
  ],
  "semanticImpact": {
    "featureContractChanged": true,
    "runtimeSemanticsChanged": false,
    "riskSpecChanged": true,
    "eeSpecChanged": false,
    "checkpointCompatibility": "replay_required"
  },
  "validationPlan": []
}
```

首版允许的操作应显式白名单化：

```text
add_node
remove_node
replace_node_config
merge_node_config
add_edge
remove_edge
replace_runtime_spec
merge_runtime_spec
replace_runtime_semantics_spec
replace_data_subscription_spec
```

每个 operation 必须有目标标识和 precondition。`baseWorkflowVersion`、`baseSpecHash` 或目标字段 hash 不匹配时返回 `stale_revision`，不得尝试三方自动合并。删除节点必须同时显式删除相关 edge；后端在内存中应用 patch 后再做完整图校验。

状态机机器定义、transition、variable/store schema、ASOF key/timeframe 或 feature export 的变化默认 `checkpointCompatibility=replay_required`。只有共享 compiler 的兼容性分析明确判定 `compatible` 时，才允许复用 checkpoint，LLM 自报 compatible 不能改变该结论。

Risk/EE 修改只能通过 `replace_runtime_spec` 或 `merge_runtime_spec` 作用于对应 Spec；Prompt 若收到“加一个止损节点”之类需求，应转换为 EE Spec 候选修改并在 assumptions 中说明，而不是创造退出节点。

### 21.7 Workflow 修改评估 Prompt 与输出合同

修改评估是只读动作。输入为当前 Workflow/Spec、`candidate_patch.json` 和所有合同附件。评估至少覆盖：

- schema、node registry、edge contract 和目标 runtime capability；
- feature ref、type、nullability、lineage 与 required lookback；
- 因果性、未来数据、closed-bar 和多周期 ASOF 对齐；
- 状态机 transition 确定性、assignment snapshot、bounded store、checkpoint/replay；
- Signal/Risk/EE/Order semantic ownership 和重复执行；
- pending order、fill、保护初始化和 intrabar arbitration；
- Workflow -> StrategySpec -> Runtime Plan round-trip；
- Backtest/Simulation/Paper/Live parity、迁移范围和验证计划。

评估输出：

```json
{
  "schemaVersion": "workflow_change_evaluation.v2",
  "workflowId": "wf-123",
  "baseWorkflowVersion": 17,
  "baseSpecHash": "sha256:...",
  "decision": "accept",
  "blockingIssues": [],
  "warnings": [],
  "semanticDiff": {
    "nodes": [],
    "edges": [],
    "features": [],
    "subscriptions": [],
    "runtimeSpecs": [],
    "runtimeOwnership": []
  },
  "causalityReview": {},
  "stateAndReplayReview": {
    "checkpointCompatibility": "replay_required",
    "reasonCodes": []
  },
  "riskReview": {},
  "eeReview": {},
  "runtimeCompatibility": {},
  "requiredValidation": [],
  "evidenceGaps": []
}
```

`decision` 只允许：

- `accept`：LLM 未发现问题，但仍须通过全部确定性校验。
- `revise`：存在可修正的非安全问题。
- `reject`：违反协议、安全边界或用户明确约束。
- `needs_input`：附件缺失、合同冲突或用户意图不足。

LLM 评估不能生成可直接应用的 revision artifact，更不能像当前评估链路一样自动准备“只追加 description”的待写回 Workflow。评估结论可以包含独立的 `suggestedChanges`，但用户选择后必须重新走 revision Prompt、Patch DSL、后端校验和人工 apply。

### 21.8 后端解析、校验与应用顺序

三类 Prompt 输出都必须经过以下流水线：

```text
LLM JSON parse
-> LLM result JSON Schema validation
-> attachment/base version/hash check
-> patch precondition check（revision/evaluation）
-> apply patch to an in-memory copy
-> Workflow schema + node/edge validator
-> feature contract derivation and ref validation
-> causal/lookahead static validation
-> Workflow -> StrategySpec build
-> StrategySpec -> Runtime Workflow round-trip comparison
-> compile_strategy_runtime_plan
-> runtime capability intersection validation
-> Risk/EE/Order ownership validation
-> checkpoint compatibility computed by compiler
-> artifact persistence
-> explicit human apply
```

评估动作在任何失败路径都不得修改 Workflow。Revision artifact 保存 base version/hash；执行 apply 时重新读取当前版本并再次检查 CAS。LLM 输出中的 `validationExpectations`、`decision` 和 `checkpointCompatibility` 都只是建议，后端 validator/compiler 的结果才是正式结论。

建议新增稳定 issue codes：

```text
llm_attachment_missing
llm_attachment_hash_mismatch
llm_contract_version_unsupported
workflow_revision_stale
workflow_patch_operation_unsupported
workflow_feature_ref_unknown
workflow_future_reference_detected
workflow_runtime_capability_missing
workflow_semantic_owner_conflict
workflow_checkpoint_replay_required
```

### 21.9 现有代码的具体修改点

`cloud/backend/src/agents_service/service.py`：

- 把 generation、revision、evaluation 的附件构造收敛到同一 contract builder。
- revision 和 evaluation 无条件附加 `node_registry.json` 与 `workflow_schema.llm.json`，删除按 goal 判断是否需要 registry 的逻辑。
- evaluation 不再只附加 `workflow_spec_summary.json`；增加完整 current Strategy Spec、feature/runtime/risk/ee/order/capability 合同和 validation report。
- 扩展 `_build_workflow_generation_attachment_purpose()`，从固定文件名映射改为读取 manifest 中的 purpose/authority。
- 修改 generation/revision/evaluation normalization，严格解析各自 v2 schema。
- revision 使用 Patch DSL 和 CAS；evaluation 只保存 evaluation artifact，不自动生成可 apply 的 description revision。
- artifact metadata 保存模板和附件版本信息。

`cloud/backend/src/strategy_studio_service/research_service.py`：

- `_workflow_generation_prompt_variables()` 使用统一附件 builder。
- 移除固定 `feature.indicator_pack`、四节点和 DSL v1 要求。
- `baseline_workflow_contract.json` 要么升级为完整 hard-constraint baseline，要么由统一的 Workflow schema、registry 与 runtime contract 替代。
- 研究生成结果进入相同的后端编译校验链，不允许只做结构 normalize 后保存。

`packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py`：

- 更新 bootstrap Prompt，使其与数据库模板的 v2 输出合同一致。
- 为 prompt execution log 增加 template version、contract version 和 attachment manifest hash。
- 附件提取保留 schemaVersion、authority、sha256、truncation metadata，避免只传 name/content/mime type。
- 大附件使用结构化摘要时必须附带完整内容 hash；摘要不能替代后端本地完整校验。

Node Registry、schema 和各 rule registry 应从后端正式注册表生成，不维护第二份仅供 Prompt 使用的手写业务定义。Prompt 可使用精简 schema，但精简过程只能删除描述性字段，不能放宽 enum、required、additionalProperties、版本或 capability 约束。

### 21.10 可落库的 Prompt 模板骨架

模板正文应保持短而稳定，把经常变化的节点、字段和 rule 约束放进版本化附件，不在自然语言 Prompt 中复制一份易漂移的枚举。以下骨架中的变量由后端生成，不能直接接受浏览器传入的同名值。

Generation module 模板：

```text
你是 Strategy Studio Workflow 候选生成器。只返回符合 workflow_generation_result.v2 的一个 JSON object。

任务类型：workflow_generation
目标 workflowId：{{target_workflow_id}}
目标名称：{{target_workflow_name}}
合同版本：{{prompt_contract_version}}

{{request_context_hint}}
{{workflow_generation_attachment_purpose}}

执行规则：
1. attachment_manifest.json 声明附件权限和优先级；hard_constraint 高于 user_intent、validation_evidence 和 reference。
2. strategy_intent.json 是本次用户目标；schema、registry、feature/runtime/risk/ee/order/capability 附件定义可执行边界。
3. 只使用注册节点。顺序状态使用 feature.state_machine，多周期使用 feature.asof_join，Signal 使用 DSL v2。
4. 风险只写 riskSpec，退出只写 eeSpec，并按 runtimeSemanticsSpec 声明唯一 owner。
5. 输出完整 Workflow，不省略 runtimeSpecs、runtimeSemanticsSpec、subscription 或 timeframe，不创造 fallback。
6. 缺少必需附件或存在冲突时返回 needs_input 形式的阻断结果，不猜测协议。
7. 不评价收益，不输出 Markdown 或 JSON 之外文字。

{{workflow_generation_hint}}
```

Revision module 模板：

```text
你是 Strategy Studio Workflow 版本化修改器。只返回符合 workflow_patch.v2 的一个 JSON object。

任务类型：workflow_revision
目标 workflowId：{{target_workflow_id}}
修改目标：{{workflow_revision_goal}}
合同版本：{{prompt_contract_version}}

{{request_context_hint}}

执行规则：
1. current_workflow.json/current_strategy_spec.json 及 manifest 中的 base version/spec hash 是精确修改基线。
2. 只输出白名单 patch operations 和 preconditions，不返回模糊 merge 结果或完整替代 Workflow。
3. 只使用 registry/capability 支持的通用节点和 DSL；feature ref 必须存在于 feature_contract.json。
4. Risk 和 EE 分别只修改对应 runtime Spec；不得新增重复拥有语义的 Workflow 节点。
5. 状态、transition、store、ASOF 或 export 变化标记语义影响；checkpoint 是否兼容最终由 compiler 判断。
6. 不改动用户未要求的字段。信息不足、附件冲突或基线不一致时返回 needs_input，不尝试自动合并。
7. 不输出 Markdown 或 JSON 之外文字。

{{revision_generation_hint}}
```

Evaluation module 模板：

```text
你是 Strategy Studio Workflow 修改评估器。只返回符合 workflow_change_evaluation.v2 的一个 JSON object。

任务类型：workflow_change_evaluation
目标 workflowId：{{target_workflow_id}}
评估目标：{{workflow_evaluation_goal}}
合同版本：{{prompt_contract_version}}

{{request_context_hint}}

执行规则：
1. 评估 current_workflow/current_strategy_spec；存在 candidate_patch 时先按 patch 语义比较，但不得写回。
2. 检查 schema/registry、feature lineage、因果性、状态与 replay、Risk/EE/Order owner、runtime capability 和 round-trip。
3. deterministic validation_report 是事实证据；LLM 不得把 blocking issue 降级为 warning。
4. decision 只能为 accept、revise、reject、needs_input；accept 仍不代表通过后端校验或允许部署。
5. 只输出评估和 requiredValidation，不生成可直接 apply 的 revision artifact。
6. 不推断未提供的回测收益，不输出 Markdown 或 JSON 之外文字。

{{evaluation_generation_hint}}
```

`strategy_research_workflow` 应复用 Generation 模板主体，仅增加研究 lineage 规则，不再维护固定四节点的独立业务 Prompt。`workflow_generation_hint`、`revision_generation_hint`、`evaluation_generation_hint` 只能补充任务上下文，不得再次定义 schema 或节点枚举。

### 21.11 模板配置迁移、灰度和回滚

模板变更按以下顺序发布：

1. 先发布新的 JSON Schema、parser 和附件 builder，但保持旧模板仍可读；在非应用路径做 shadow parse。
2. 将四个 module 的 v2 模板作为新 template id 写入 `config.llm.prompt.templates`，不原地覆盖无法追溯的旧版本。
3. 通过 template selection 配置只对内部测试 tenant/workflow 开启，记录新旧模板的 JSON parse rate、schema pass rate、compiler pass rate 和 issue 分布。
4. 达到验收阈值后把 v2 设为 module 默认，并使各进程模板缓存失效。
5. 保留旧模板只用于读取历史审计，不允许新 revision 与 v2 parser 混用。

建议观测指标：

```text
llm_workflow_json_parse_rate
llm_workflow_output_schema_pass_rate
llm_workflow_attachment_contract_failure_count
llm_workflow_compiler_pass_rate
llm_workflow_unknown_node_count
llm_workflow_unknown_feature_count
llm_workflow_stale_revision_count
llm_workflow_evaluation_write_attempt_count
```

回滚以 `template id + templateVersion + contractVersion + parserVersion` 为一个原子兼容集合。若 v2 结果质量异常，可停止新调用并回到旧调用链；已经生成的 v2 artifact 仍按 v2 schema 展示或废弃，不能交给 v1 parser 猜测转换。由于项目禁止未审核 fallback，版本不匹配时应明确阻断，而不是自动尝试另一套 parser。

## 22. 开发计划与阶段验收

### Phase 0：协议冻结与 Golden Fixtures

#### 开发内容

- 定义 FeatureFrame、Window DSL、State Machine DSL、checkpoint、signalTemplate、RuntimeSemanticsSpec JSON Schema。
- 建立一个通用状态机 fixture 和一个多周期 fixture。
- 建立策略示例 fixture，但测试名称和共享实现不使用 SMC 专用类型。
- 明确 bar start/end、闭合、DST、null、transition priority 和 assignment snapshot 语义。

#### 验证方法

- Pydantic/JSON Schema 正反例测试。
- 同一配置 canonical JSON hash 稳定。
- 未注册 window function、未来引用、重复 machine id、循环 export、非法 store 操作必须失败并返回精确 path。
- 评审通过后冻结 `*.v1` 字段含义。

#### 完成标准

- 所有 runtime 团队对输入、输出、错误和 checkpoint 合同达成一致。
- Golden fixtures 纳入仓库并成为后续所有 runner 的共同测试输入。

### Phase 1：FeatureFrame 与 Window DSL

#### 开发内容

- 新增共享 FeatureFrame normalization。
- 实现 shift、rolling min/max/median/sum/count/any/all、bars_since、value_when。
- 添加表达式编译、feature dependency graph 和 required lookback 推导。

#### 验证方法

- 与 Pandas reference results 对比随机数据和固定 fixture。
- 检查分区隔离、null、minPeriods、重复 timestamp、DST 边界。
- 因果测试：截断未来数据后，历史已输出行不得改变。
- 性能基线：至少测试 100万行、多个 partition，记录耗时与峰值内存。

#### 建议测试

```bash
pytest tests/common/test_feature_frame.py tests/common/test_window_dsl.py
```

#### 完成标准

- Golden fixture 所有 window columns 与 reference 完全一致。
- 不存在未来数据泄漏。

### Phase 2：通用状态机批量扫描

#### 开发内容

- 实现 machine compiler、标量 variables、bounded stores、ordered transition 和 exports。
- 实现 full batch scan 与 incremental scan。
- 输出 transition trace 和 required warmup。

#### 验证方法

- 全量扫描结果与逐行 incremental scan 逐字段一致。
- 把输入随机切成不同 chunk，最终 rows、state、checkpoint 完全一致。
- 同一行最多一次 transition。
- assignment 同时求值测试。
- 多 symbol partition 不串状态。
- bounded store 过期、去重、overflow 行为正确。

#### 建议测试

```bash
pytest tests/common/test_feature_state_machine.py
```

#### 完成标准

- Full batch、chunked batch、realtime incremental 三种模式得到相同 state/features。

### Phase 3：Checkpoint 与实时恢复

#### 开发内容

- 增加正式 state channel 和 deployment checkpoint repository。
- 实现 CAS/事务保存、幂等 bar、gap/out-of-order/version mismatch 检测。
- 实现 replay command/service 内部动作。

#### 验证方法

- 每个状态点重启进程，恢复后信号与不中断执行一致。
- 重复发送同一 bar 不产生重复 transition/signal。
- 注入 gap、乱序和旧 config hash，必须进入 `replay_required`，不得继续交易。
- Checkpoint 与 processed timestamp 故障注入测试，验证不会出现半提交。

#### 建议测试

```bash
pytest tests/strategy_spec_service/test_state_machine_checkpoint.py
```

#### 完成标准

- Crash/restart、重复事件和 replay 后结果与完整历史重算一致。

### Phase 4：多周期 ASOF Join

#### 开发内容

- 实现 `feature.asof_join` 和多输入 edge contract。
- 统一 bar-end 时间语义和 closed-bar 过滤。
- Backtest/Simulation/Live 使用同一实现。

#### 验证方法

- 10:35 ET 的5m行只能读取已经完成的1h行。
- 夏令时切换日、提前收盘日、缺失1h数据、重复1h数据测试。
- 与 Pandas `merge_asof(direction="backward")` reference 对比。
- 删除未来1h数据后，历史5m feature 不改变。

#### 建议测试

```bash
pytest tests/common/test_feature_asof_join.py cloud/tests/strategy_studio_service/test_workflow_timeframe_consistency.py
```

#### 完成标准

- 多周期结果不存在 lookahead，并且三种 runtime 输出一致。

### Phase 5：Signal DSL v2 与 Feature Contract

#### 开发内容

- 增加 `signalTemplate`。
- 扩展 feature catalog，识别 state-machine exports 和 ASOF-prefixed features。
- `trade_signal_batch` 保留 reference fields。

#### 验证方法

- 未声明 feature ref 在保存、发布和运行前被阻止。
- Template 映射的 entryPrice/referenceLevels 与 source feature row 完全一致。
- Backtest historical signals 与 realtime latestSignal 使用同一字段合同。
- Signal audit payload 完整保存 reference fields。

#### 建议测试

```bash
pytest tests/common/test_signal_rule_engine_dsl.py cloud/tests/strategy_studio_service/test_workflow_engine.py
```

#### 完成标准

- Signal 生成层不包含 sizing、最终止损和退出行为。

### Phase 6：Strategy Spec Round-trip 与统一编译器

#### 开发内容

- 增加 `runtimeSemanticsSpec` schema。
- 更新 Workflow -> StrategySpec -> Runtime Workflow 映射。
- 实现 `compile_strategy_runtime_plan` 和 capability validation。
- 更新 node semantics registry、StageGraphRuntime 和 package hash。

#### 验证方法

- Workflow round-trip 深度比较。
- Spec hash 对节点配置、Risk/EE/Order/RuntimeSemantics 的任意变化敏感。
- Risk/EE ownership 冲突必须阻止发布。
- 删除任一 runtime capability 后，publish/start 必须失败。
- Cloud import/export 和 encrypted package storage 保持字段完整。

#### 建议测试

```bash
pytest cloud/tests/strategy_studio_service/test_workflow_engine.py \
  cloud/tests/strategy_studio_service/test_risk_ee_spec_phase1.py \
  tests/common/test_node_semantics_registry.py \
  tests/strategy_spec_service/test_repository_hydration.py \
  tests/strategy_spec_service/test_cloud_import_package_identity.py
```

#### 完成标准

- Studio、导出 Spec、存储、导入和实时重建后的图及 Spec 语义不漂移。

### Phase 6A：LLM Prompt、附件合同与修改评估

#### 开发内容

- 定义 generation result v2、workflow patch v2、change evaluation v2 和 attachment manifest v1 JSON Schema。
- 建立统一 attachment builder，生成 registry、Feature Contract、Runtime Semantics、Risk/EE/Order 和 capability 附件。
- 更新 Agent generation/revision/evaluation 及 research generation 四条调用链。
- 以受控迁移更新数据库 `config.llm.prompt.templates`，同步 bootstrap 模板并增加模板版本审计。
- 实现 patch precondition、base version/spec hash CAS、内存态 apply 和评估只读边界。
- 将 LLM 输出接入统一 compiler/validator，去除后端静默补齐和旧 DSL v1 假设。

#### 验证方法

- Prompt template snapshot 验证 module、template version、contract version 和输出 schema 一致。
- Attachment snapshot 验证三类任务的必需附件、authority、schemaVersion 和 canonical hash。
- 缺少 node registry、capability 或 current spec 时必须返回阻断问题，不能继续生成或评估。
- LLM 生成未注册节点、未来引用、DSL v1、Risk/EE 节点或未知 feature 时，后端必须在精确 path 拒绝。
- revision base version/hash 过期时 apply 返回 `workflow_revision_stale`，现有 Workflow 不变化。
- 修改状态机 schema 后 compiler 必须判定 replay required；LLM 声称 compatible 不得覆盖。
- evaluation 前后数据库 Workflow 深度比较完全一致；只有显式 revision apply 才能写回。
- 研究生成与 Agent 生成对同一 fixture 产生可由同一 schema/compiler 接受的语义等价结果。

#### 建议测试

```bash
pytest cloud/tests/agents_service/test_workflow_prompt_contract.py \
  cloud/tests/agents_service/test_workflow_prompt_attachments.py \
  cloud/tests/agents_service/test_workflow_revision_patch.py \
  cloud/tests/agents_service/test_workflow_change_evaluation.py \
  cloud/tests/strategy_studio_service/test_research_workflow_generation_contract.py
```

并保留/更新现有：

```bash
pytest cloud/tests/agents_service/test_algorithm_attachments.py
```

#### 完成标准

- 四条 LLM 调用链使用相同合同来源和确定性后端校验。
- 生产生效模板、bootstrap 模板、附件 schema 和 parser 版本匹配。
- LLM 不能绕过 registry、Risk/EE ownership、runtime capability、CAS 或人工 apply。

### Phase 7：Risk Spec 扩展

#### 开发内容

- 增加 pendingOrder scope 和新 decision actions。
- 实现 feature predicate、reference stop distance、risk-budget sizing、pending TTL/invalidation、loss cooldown、period loss budget。
- 更新 Risk registry、node semantics coverage 和审计 payload。

#### 验证方法

- 每个 rule 单元测试 allow/block/degrade/cancel/missing-input。
- 相同 Risk fixture 在 Backtest、Simulation、Spec Runtime 返回相同 decision payload。
- 缺少 equity、point value、stop reference 或成本模型时 sizing 必须 block。
- 日/周边界按 `America/New_York`，存储结果保持 UTC。

#### 建议测试

```bash
pytest tests/common/test_risk_runtime.py tests/strategy_spec_service/test_runtime_risk_gate.py
```

#### 完成标准

- Runner 不包含新 Risk 阈值；全部规则由 Risk Spec 和共享 evaluator 驱动。

### Phase 8：EE Spec 扩展

#### 开发内容

- 实现 reference-price hard stop、MFE/R time stop、max holding、session close flatten。
- 扩展 break-even offset ticks 和 intrabar arbitration。
- Fill 后保护初始化必须是事务性动作。

#### 验证方法

- 动态 reference stop long/short 对称测试。
- 1.25R bar-close 后保本测试。
- 12 bars 且 MFE/R 小于阈值退出测试。
- 24 bars 强制退出、15:55 ET 强平、DST 测试。
- 同 bar stop/target 时无低周期数据按 stop-first。
- 缺少 required stop 时立即阻止/紧急退出，不形成裸仓。

#### 建议测试

```bash
pytest tests/common/test_ee_engine.py cloud/tests/strategy_studio_service/test_risk_ee_spec_phase1.py
```

#### 完成标准

- 全部平仓行为由 EE Spec 触发，Runner 只编排和撮合。

### Phase 9：统一订单生命周期与 Runner 集成

#### 开发内容

- 实现共享 pending-order ledger。
- Backtest、Simulation、Spec Runtime 接入相同生命周期。
- 限价触价、expiry、cancel、fill、保护订单、审计事件一致化。

#### 验证方法

- 限价未触及不成交；第6根后过期；失效条件触发立即取消。
- Pending order 期间风险预算或时间窗失效会取消。
- 回测、模拟和 paper replay 对同一 fixture 产生相同订单状态序列和 trade ledger。
- 断点重启后 pending order 不丢失、不重复提交。
- 成交、checkpoint、Risk/EE snapshot 和订单审计关联同一 correlation id。

#### 建议测试

```bash
pytest cloud/tests/strategy_studio_service/test_backtest_runner.py \
  cloud/tests/strategy_studio_service/test_simulation_runner.py \
  tests/strategy_spec_service/test_runtime_evaluation_phase4_integration.py
```

#### 完成标准

- 三种 runtime 的订单事件序列一致；不存在 next-bar 无条件成交路径。

### Phase 10：Studio UI、Agent 与文档

#### 开发内容

- Node palette 增加 state machine 和 ASOF join。
- 状态机配置使用结构化编辑器，不提供任意 Python。
- 展示 feature catalog、transition trace、checkpoint 状态和 capability errors。
- Agent prompt 使用第21章的统一模板和附件 manifest，附带最新 registry/schema、Feature Contract、Runtime Semantics、Risk/EE/Order registry 和 capability matrix。
- 修改评估只展示安全摘要、阻断问题、语义 diff、replay 要求和验证计划；不会产生隐式可应用变更。
- 普通业务校验失败使用 warning/info toast，系统异常使用 error toast。

#### 验证方法

- 创建、编辑、保存、重新打开配置不丢字段。
- 非法 transition 精确定位 node/machine/transition。
- Agent/Research 生成、Agent 修订和修改评估结果通过同一 backend validator/compiler。
- 验证模板数据库版本、附件 manifest hash 和 artifact 审计字段可追溯。
- 前端不执行排序、状态机、风险或退出业务逻辑。

#### 建议检查

```bash
cd cloud && ./scripts/run/frontend_studio.sh check
```

#### 完成标准

- UI、API、Agent 和运行时使用同一 registry/schema。

### Phase 11：端到端与 Shadow 验证

#### 开发内容

- 使用完整多周期策略 fixture 跑历史、simulation、paper shadow。
- 对每次 transition、signal、Risk、order、EE decision 建立 trace correlation。
- 进行至少一个交易周的 shadow replay。

#### 验证方法

- A/B：全量 batch 与 realtime incremental 输出逐行一致。
- A/B：Backtest 与 Simulation canonical trade ledger 一致。
- A/B：Paper shadow 在相同历史事件输入下订单生命周期一致。
- 统计 transition 数、candidate 数、blocked 数、pending 数、fill 数、exit reason 数，逐阶段守恒。
- 随机参数邻域、跨年份、上午/下午、多空和不同波动环境评估。
- 人工检查至少20个完整 setup trace，确认事件关联没有跨 setup 拼接。

#### 完成标准

- 无语义漂移、无未来数据泄漏、无重复信号、无裸仓、无无法解释的订单状态。
- 完成 shadow 审查前不得启用 live orders。

## 23. 全局验收矩阵

| 能力 | Studio Debug | Backtest | Simulation | Spec Live/Paper |
|---|---:|---:|---:|---:|
| Window DSL | 必须一致 | 必须一致 | 必须一致 | 必须一致 |
| State Machine full scan | 支持 | 支持 | 支持 | replay支持 |
| State Machine incremental | 可预览 | chunk等价 | chunk等价 | 必须支持 |
| ASOF join | 必须一致 | 必须一致 | 必须一致 | 必须一致 |
| Signal Template | 必须一致 | 必须一致 | 必须一致 | 必须一致 |
| Risk preEntry/order | preview | 执行 | 执行 | 执行 |
| Risk pendingOrder | preview | 执行 | 执行 | 执行 |
| EE | preview | 执行 | 执行 | 执行 |
| Order lifecycle | 不直接下单 | ledger | ledger | paper/live adapter |
| Checkpoint | 可查看 | chunk fixture | chunk fixture | 持久化 |

任一行不能通过 parity test 时，该 capability 不得标记为 publishable/live-supported。

## 24. 性能与容量要求

首版应记录而不是预设模糊目标，至少建立以下 benchmark：

- 100万行单 symbol FeatureFrame；
- 10个 partition；
- 50个 window outputs；
- 4个 machines；
- 100个标量变量；
- 2个 bounded stores，每个最多64项；
- 5m + 1h ASOF join；
- batch、chunked 和 incremental 三种模式。

输出指标：

```text
elapsed_ms
rows_per_second
peak_memory_bytes
checkpoint_bytes
transition_count
```

如果 Python scan 无法满足 worker 预算，可以在保持同一 DSL 和测试 fixture 的前提下换成 NumPy、Numba、Cython 或 Rust 实现；不得改变可观察语义。

## 25. 安全与审计

- 状态机 DSL 不允许代码注入、任意 import、文件访问或网络访问。
- Workflow 明文定义仍只允许在内部/管理员边界传输。
- LLM 的 Workflow/StrategySpec 附件只能由后端在内部/管理员边界构造；普通 UI 仅接收安全摘要。
- Prompt 执行审计必须记录模板版本、合同版本和附件 hash，不记录凭据或无必要的原始用户隐私内容。
- Signal、Risk、EE、Order trace 不应包含账户凭据和连接信息。
- Checkpoint 必须校验 tenant、user、deployment owner 和 spec hash。
- 所有 Risk/EE action 必须携带 `deploymentId` 并使用 `spec-deployment:<deploymentId>` 作为 canonical metrics owner。
- `workflowId/specHash/nodeId/setupSequence/decisionTraceId` 只用于版本、链路和审计。

## 26. 需要同步更新的文档

实现过程中至少同步：

- `docs/specification.md`
- `docs/strategy_studio/node_semantics_contract.md`
- `docs/strategy_studio/signal_rule_engine_dsl_vectorized_design.md`
- `docs/strategy_studio/risk_ee_rules_new_spec.md`
- `docs/strategy_studio/risk_ee_v2_operation_guide.md`
- `docs/strategy_studio/workflow_backtest_run_design.md`
- `docs/strategy_studio/simulation_runner_design.md`

## 27. 最终验收条件

只有同时满足以下条件，方案才算完成：

1. 不存在任何 SMC 专用节点或 runner 分支。
2. 状态机配置能表达完整事件顺序并输出可复用 feature。
3. 全量、chunked、incremental 执行结果一致。
4. 1h/5m 合并严格因果，无未完成 K 线泄漏。
5. Workflow -> StrategySpec -> Runtime Workflow round-trip 不丢字段、不改边、不改节点语义。
6. Risk 与 EE 分别由对应 Spec 唯一拥有，Stage Graph 不重复执行。
7. Backtest、Simulation 和 Spec Runtime 使用相同共享 evaluator 和订单生命周期。
8. Pending limit order 的成交、过期、取消和恢复语义一致。
9. 所有不支持能力在保存、发布或启动前明确失败，不使用 fallback。
10. Shadow 运行通过后，才允许启用 live orders。
11. Workflow 生成、修改和评估 Prompt 使用同一版本化附件合同，数据库模板与 parser/schema 版本一致。
12. LLM 评估保持只读，revision 使用 CAS 和人工 apply，任何陈旧或非法候选都不能写回。

## 28. 本地实现与验收记录（2026-07-20）

本轮实现坚持通用能力边界，没有新增 SMC 专用节点或 runner 分支。共享运行时能力落在 Cloud 侧单一 `ati-shared-sdk`，根目录的另一份 SDK 未同时修改。

- FeatureFrame、Window DSL、确定性 State Machine、bounded store/checkpoint、严格 backward ASOF、Signal Rule DSL V2 signalTemplate 已接入统一 node registry、validator 和 workflow engine。
- StrategySpec 增加 `runtimeSemanticsSpec`，backtest/simulation 提交前执行 capability/ownership compiler；缺失能力直接失败。
- Risk 新增 feature/reference/risk-budget/pending/cooldown/period-budget evaluator；EE 新增 reference stop、MFE/time/session close；pending limit order 使用显式 candidate -> pending -> filled/cancelled/expired 生命周期。
- Studio indicator FeatureFrame 输出显式 UTC `end` 和 `is_closed`，5m/1h ASOF 只读取已闭合 context bar。
- 动态 Studio worker pool 在本地镜像运行时复用 watchdog 的 Cloud 工作区挂载，避免主服务与 worker 的 schema/runtime 版本漂移。
- 本地 Studio workflow：`wf-3a49aa0608`（版本 2），定义见 `docs/strategy_studio/smc_generic_state_machine_workflow.json`；8 nodes、7 edges，服务端校验 `ok=true`、issues 为空。
- 最终回测：`sbt_05ec9ce946ca`，状态 `passed`，MNQ 5m + 1h，2026-06-01 至 2026-07-17，共 9,529 bars、188 trades、376 filled orders、PnL 9,627.88、profit factor 2.1925。
- 最终模拟：`ssim_6395cb58b883`，状态 `completed`，verdict `ready`，confidence 0.84；299 signals、299 risk events（189 allow / 110 block）、153 order events、153 closed trades。退出原因：take-profit 59、stop-loss 87、max-holding 7；平均持仓 15.0719 bars。
- 自动验证：generic semantics/lifecycle 11 passed；simulation runner 102 passed；backtest runner 89 passed；Cloud Platform 53 passed / 12 skipped；worker-pool 3 passed；Studio frontend lint/build passed。

仍保持安全门禁：该 workflow 为 research/paper-only；尚未完成 Phase 11 要求的至少一个交易周 paper shadow 与 20 条人工 setup trace 审查，因此不得启用 live orders。
