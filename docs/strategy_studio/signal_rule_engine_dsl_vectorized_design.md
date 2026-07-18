# Strategy Studio Signal Rule Engine DSL Vectorized Execution Design

## 背景

当前 Strategy Studio 的 publishable workflow 已经要求使用以下信号链路：

```text
source.market_bars / input.market_bars
  -> feature.indicator_pack
  -> decision.signal_rule_engine
  -> execution.trade_signal_batch
```

但是回测执行仍然残留 `strategyType` 驱动的语义分支。典型问题是：

- workflow 图上已经存在 `execution.trade_signal_batch`，但历史回测没有拿到 vectorized signal rows。
- `decision.signal_rule_engine.config.entryRules` 已经描述了信号条件，但后端没有统一把这些规则编译成历史序列上的信号。
- `backtest_runner.py` 为避免错误套用 generic 逻辑，会按 `strategyType` 判断是否允许优化。
- 对未知 `strategyType`，大样本回测会退到 full workflow per-bar replay，并被 `STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS` 拦截。

本设计的目标是废弃 `strategyType` 的执行语义，让 `decision.signal_rule_engine` 的结构化规则 DSL 成为唯一信号语义来源。

## 目标

1. `strategyType` 不再参与回测、模拟、实时执行的信号语义判断。
2. `decision.signal_rule_engine` 通过机器可执行 DSL 描述 entry / exit signal rules。
3. 后端提供统一 vectorized evaluator，把 DSL 应用到完整历史 feature series 上。
4. `execution.trade_signal_batch` 标准化输出历史 signal rows。
5. backtest / simulation / workflow debug 使用同一套 shared semantics，不再维护 runner-only signal rule 分支。
6. Agent / LLM 生成的 workflow 必须生成可编译 DSL，不能只生成自然语言 `logic`。
7. 不增加 fallback。规则缺失、feature 缺失、operator 不支持时直接失败，并返回精确 JSON path / node id / rule id。

## 非目标

- 不兼容旧的 workflow-specific `strategyType` 执行语义。
- 不保留基于 `strategyType` 的 fast-path allowlist。
- 不通过提高 `STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS` 解决大数据回测。
- 不在前端实现任何信号业务逻辑。
- 不让 `logic`、`description`、`notes` 等自然语言字段参与执行。

## 术语

- Signal Rule DSL：`decision.signal_rule_engine.config` 中的结构化规则配置。
- Vectorized evaluation：一次性对完整 bars / feature rows 序列计算规则结果，而不是逐 bar 调用整个 workflow。
- Signal row：回测和模拟可消费的标准信号行。
- Runtime signal：实时或单 bar 执行时当前 bar 产生的信号。
- Historical signal rows：backtest 模式下覆盖完整历史窗口的 signal rows。

## 总体架构

```text
Workflow JSON
  -> backend validation
      -> signal_rule_engine DSL schema validation
      -> feature reference validation
      -> edge contract validation
  -> StrategyStudioWorkflowEngine.run(runtimeMode=backtest)
      -> source/input bars
      -> feature.indicator_pack emits feature_set with rows/latest/config
      -> decision.signal_rule_engine compiles DSL
      -> shared vectorized evaluator emits signals/runtimeSignals/latestSignal
      -> execution.trade_signal_batch normalizes signal batch
  -> StudioBacktestRunner consumes trade_signal_batch rows
      -> order/fill/EE/report pipeline
```

核心原则：

- `StrategyStudioWorkflowEngine` 仍是 canonical interpreter。
- `backtest_runner.py` 可以做编排和性能优化，但不能拥有独立交易规则。
- `signal_rule_engine` 的 shared evaluator 应放在可被 workflow / backtest / simulation / Strategy Spec runtime 复用的模块。

## Signal Rule DSL

### Node Config Contract

`decision.signal_rule_engine.config` 建议统一为：

```json
{
  "version": "signal_rule_engine.dsl.v1",
  "strategyType": "generic",
  "direction": "long_only",
  "entryRules": [],
  "exitRules": [],
  "combine": "all",
  "cooldown": null,
  "metadata": {}
}
```

字段说明：

- `version`：DSL 版本。必填，首版为 `signal_rule_engine.dsl.v1`。
- `strategyType`：可选 metadata。允许保留用于展示、模板来源、迁移排查，但执行层不得读取它决定规则。
- `direction`：信号方向约束。可选值：`long_only`、`short_only`、`long_short`。
- `entryRules`：入场规则数组。必填，publishable signal workflow 至少一个 enabled entry rule。
- `exitRules`：策略显式退出规则数组。可选；若缺失，则退出由 runtimeSpecs / EE spec / flattenAtEnd 决定。
- `combine`：默认组合方式。可选值：`all`、`any`。
- `cooldown`：可选，仅表达 signal-level cooldown；如果涉及风险控制，应使用 risk node 或 runtimeSpecs。
- `metadata`：展示和审计信息，不参与执行。

### Rule Contract

每条规则使用机器可执行结构：

```json
{
  "id": "green_filter_cross_above_zero",
  "enabled": true,
  "required": true,
  "side": "long",
  "left": { "type": "feature", "ref": "rmo_green_filter_line" },
  "operator": "crosses_above",
  "right": { "type": "constant", "value": 0 },
  "lookback": 1,
  "weight": 1,
  "reason": "RMO green filter crossed above zero"
}
```

字段说明：

- `id`：必填，稳定 rule id，用于 trace、error、matchedRuleIds。
- `enabled`：默认 `true`。
- `required`：默认 `true`。`combine=all` 时 required rule 必须通过。
- `side`：可选，`long`、`short`、`both`。缺省由 node `direction` 推导。
- `left`：必填 operand。
- `operator`：必填 operator。
- `right`：部分 operator 必填。
- `lookback`：可选，默认 1。cross / rising / falling 类 operator 使用。
- `window`：可选，聚合类 operator 使用。
- `weight`：可选，后续可用于 confidence 评分。
- `reason`：可选展示文本，不参与规则判断。

### Operand Contract

支持 operand 类型：

```json
{ "type": "feature", "ref": "rmo_green_filter_line" }
{ "type": "bar", "field": "close" }
{ "type": "constant", "value": 0 }
{ "type": "parameter", "ref": "thresholds.minAdx" }
{ "type": "expression", "op": "subtract", "args": [...] }
```

首版必须支持：

- `feature`
- `bar`
- `constant`
- `parameter`

`expression` 可以作为第二阶段扩展；如果首版不实现，validator 必须拒绝。

### Operator Contract

首版支持 operator：

- `gt`
- `gte`
- `lt`
- `lte`
- `eq`
- `neq`
- `crosses_above`
- `crosses_below`
- `rising`
- `falling`
- `is_true`
- `is_false`

第二阶段支持：

- `between`
- `outside`
- `slope_gt`
- `slope_lt`
- `rolling_max_gt`
- `rolling_min_lt`
- `count_true_gte`

任何未注册 operator 必须失败，不能降级为 HOLD。

### Example: RMO Zero-Cross Confirmation

```json
{
  "version": "signal_rule_engine.dsl.v1",
  "strategyType": "generic",
  "direction": "long_only",
  "combine": "all",
  "entryRules": [
    {
      "id": "green_filter_cross_above_zero",
      "enabled": true,
      "required": true,
      "side": "long",
      "left": { "type": "feature", "ref": "rmo_green_filter_line" },
      "operator": "crosses_above",
      "right": { "type": "constant", "value": 0 },
      "lookback": 1
    },
    {
      "id": "histogram_positive",
      "enabled": true,
      "required": true,
      "side": "long",
      "left": { "type": "feature", "ref": "rmo_histogram" },
      "operator": "gt",
      "right": { "type": "constant", "value": 0 }
    },
    {
      "id": "close_above_atr_reference",
      "enabled": true,
      "required": false,
      "side": "long",
      "left": { "type": "bar", "field": "close" },
      "operator": "gt",
      "right": { "type": "feature", "ref": "atr_reference_price" }
    }
  ],
  "exitRules": []
}
```

## Signal Row Contract

`decision.signal_rule_engine` 在 `runtimeMode=backtest` 下输出：

```json
{
  "type": "decision_result",
  "data": {
    "action": "HOLD",
    "confidence": 0,
    "reason": "signal_rule_engine_vectorized",
    "symbol": "MNQ",
    "timeframe": "5m"
  },
  "meta": {
    "engine": "signal_rule_engine_dsl_v1",
    "rules": 3,
    "signals": 42
  },
  "trace": {
    "dslVersion": "signal_rule_engine.dsl.v1",
    "ruleResults": {}
  },
  "signals": [
    {
      "timestamp": "2026-07-08T14:35:00+00:00",
      "barIndex": 123,
      "symbol": "MNQ",
      "timeframe": "5m",
      "action": "BUY",
      "side": "long",
      "price": 23123.5,
      "entryPrice": 23123.5,
      "confidence": 1,
      "reason": "green_filter_cross_above_zero,histogram_positive",
      "matchedRuleIds": ["green_filter_cross_above_zero", "histogram_positive"],
      "failedOptionalRuleIds": ["close_above_atr_reference"],
      "replaySource": "signal_rule_engine_dsl_v1"
    }
  ],
  "runtimeSignals": [],
  "latestSignal": null,
  "artifacts": {
    "featureRows": []
  },
  "stats": {
    "bars": 141026,
    "signals": 42
  }
}
```

规则：

- `signals` 只包含非 HOLD 的 tradable signal rows。
- `runtimeSignals` 在 backtest 模式下可以等于 `signals` 或为空；`execution.trade_signal_batch` 应优先读取 `signals`。
- `latestSignal` 在实时模式必须是当前 bar 信号或 `null`。
- 每个 signal row 必须有 `timestamp` 或 `barIndex`，最好二者都有。
- `side` 使用 `long` / `short`，`action` 使用 `BUY` / `SELL` / `EXIT_LONG` / `EXIT_SHORT` / `HOLD`。

## 模块修改清单

### 1. 新增 shared evaluator 模块

新增：

```text
packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/signal_rule_engine_dsl.py
```

职责：

- 定义 DSL dataclass / TypedDict。
- 编译 `decision.signal_rule_engine.config`。
- 校验 operator / operand / feature ref。
- 对 bars + feature rows 做 vectorized evaluation。
- 输出标准 signal rows 和 trace。

建议公开接口：

```python
def compile_signal_rule_engine_config(
    config: Mapping[str, Any],
    *,
    available_features: Collection[str],
    available_bar_fields: Collection[str] = DEFAULT_BAR_FIELDS,
) -> CompiledSignalRuleEngine:
    ...

def evaluate_signal_rule_engine_vectorized(
    bars: Sequence[Mapping[str, Any]],
    feature_rows: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    symbol: str | None,
    timeframe: str | None,
    parameters: Mapping[str, Any] | None = None,
    runtime_mode: str = "backtest",
) -> SignalRuleEngineEvaluation:
    ...
```

建议返回类型：

```python
@dataclass(frozen=True)
class SignalRuleEngineEvaluation:
    signals: list[dict[str, Any]]
    runtime_signals: list[dict[str, Any]]
    latest_signal: dict[str, Any] | None
    feature_rows: list[dict[str, Any]]
    rule_traces: dict[str, Any]
    stats: dict[str, Any]
```

错误类型：

```python
class SignalRuleEngineDslError(ValueError):
    code: str
    node_id: str | None
    rule_id: str | None
    path: str
```

错误 code 建议：

- `signal_rule_dsl_missing_version`
- `signal_rule_dsl_missing_entry_rules`
- `signal_rule_dsl_invalid_operator`
- `signal_rule_dsl_invalid_operand`
- `signal_rule_dsl_unknown_feature`
- `signal_rule_dsl_unknown_parameter`
- `signal_rule_dsl_series_length_mismatch`

### 2. `cloud/backend/src/strategy_studio_service/workflow_engine.py`

修改 `_execute_signal_rule_engine`：

- 删除基于 `strategyType` 的执行分支作为默认路径。
- 不再调用 `evaluate_basic_signal_rule`、TrendTracker 这类 strategyType 分支来解释 generic signal rules。
- 从 `features` 输入中提取：
  - bars
  - feature rows
  - latest feature
  - indicator config
- 调用 `evaluate_signal_rule_engine_vectorized(...)`。
- 根据 `runtimeMode` 选择完整 `signals` 或当前 bar `latestSignal`。
- 返回统一 `decision_result` envelope。

现有 specialized shared semantics 如 AE/SMF、quadratic projection、tension flow、TrendTracker 的处理方式：

- 若它们仍要存在，应改造成显式 DSL operator / feature pack / node config 组合。
- 不应继续通过 `strategyType` 隐式触发。
- 迁移完成前可以作为旧测试删除或标记为待迁移，但不能作为新 workflow 的执行路径。

修改 `_execute_trade_signal_batch`：

- 保留 `_extract_runtime_signal_rows(decision)` passthrough。
- 明确优先级：`decision.signals` -> `decision.data.signals` -> `decision.runtimeSignals` -> single `decision.data`。
- 若 `runtimeMode=backtest` 且上游是 `decision.signal_rule_engine` 但没有任何 `signals` 字段，应抛出明确错误：

```text
execution.trade_signal_batch expected vectorized signal rows from decision.signal_rule_engine in backtest mode.
```

- 标准化 signal row 字段：
  - `timestamp`
  - `barIndex`
  - `symbol`
  - `timeframe`
  - `action`
  - `side`
  - `price`
  - `entryPrice`
  - `reason`
  - `confidence`
  - `matchedRuleIds`

### 3. `cloud/backend/src/strategy_studio_service/backtest_runner.py`

修改 `_try_compute_fast_signals`：

- 删除基于 `strategyType` 的判断：
  - `COMBINED_RSI_PIVOT_STRATEGY_TYPE`
  - `TRENDTRACKER_SIGNAL_STRATEGY_TYPES`
  - `_BASIC_SIGNAL_RULE_FAST_STRATEGY_TYPES`
  - `supports_*_semantics(...)` 对 `signal_rule_engine` 的策略类型分支
- 对含 `decision.signal_rule_engine` 的 workflow，优先调用 `_try_compute_full_workflow_signal_rows(...)`。
- 如果 workflow engine 返回 signal rows，按 timestamp/barIndex 对齐 bars。
- 如果 workflow engine 因 DSL 编译失败抛出 `SignalRuleEngineDslError`，直接把错误写入 backtest failure，不进入 per-bar replay。

修改 `_try_compute_exact_signal_rule_engine_signals`：

- 不再要求 `strategyType`。
- 不再出现错误文案：

```text
cannot use optimized generic signal_rule_engine semantics for strategyType=...
```

- 新错误文案应围绕 DSL：

```text
Backtest signal computation cannot compile decision.signal_rule_engine DSL at node <node_id>, rule <rule_id>, path <path>: <reason>.
```

修改 `_compute_signal_rule_engine_signals`：

- 删除或改名为 `_compute_signal_rule_engine_dsl_signals`。
- 内部只调用 shared evaluator，不再本地计算 HMA/RSI/ADX/ATR 规则。
- 如果需要 feature values，应来自 `feature.indicator_pack` 的输出，而不是在 backtest runner 中重新计算一套指标。

保留 `_configured_full_workflow_signal_max_bars`：

- 仅用于没有 vectorized DSL 能力的小型 debug replay。
- publishable generated workflow 不应依赖它。

### 4. `cloud/backend/src/strategy_studio_service/simulation_runner.py`

搜索并移除基于 `strategyType` 的 signal replay 分支：

- `strategy_type = str(config.get("strategyType")...)`
- `supports_*_semantics(...)`
- TrendTracker / basic signal rule replay 分支

模拟应使用：

```text
backtest/generated signal rows
或
StrategyStudioWorkflowEngine.run(runtimeMode=simulation/backtest)
  -> decision.signal_rule_engine DSL evaluator
```

如果 simulation 需要逐事件 replay，也必须调用同一个 shared evaluator 的 current-bar 模式，而不是复制 operator 逻辑。

### 5. `cloud/backend/src/strategy_studio_service/schemas.py`

修改节点定义和 validator：

- `decision.signal_rule_engine` 不再要求 `config.strategyType` 非空。
- 新增 `config.version`、`entryRules`、`exitRules` 的 schema 约束。
- `execution.trade_signal_batch` 输入 contract 保持 `decision_result`，但补充说明 backtest mode 需要 signal rows。
- 增加 workflow validation：
  - publishable workflow 必须有 `decision.signal_rule_engine` 或可证明 emits signal rows 的 `decision.coded_signal`。
  - 如果使用 `decision.signal_rule_engine`，必须有可编译 DSL。
  - `entryRules[].id` 必须唯一。
  - `entryRules[].operator` 必须在 registry 中。
  - `feature` operand 的 `ref` 必须能从上游 feature node output schema 或 declared feature catalog 中解析。

### 6. `cloud/backend/src/strategy_studio_service/builtin_nodes.py`

修改 `decision.signal_rule_engine` 默认 config：

```json
{
  "version": "signal_rule_engine.dsl.v1",
  "direction": "long_short",
  "combine": "all",
  "entryRules": [],
  "exitRules": [],
  "metadata": {}
}
```

移除默认 `strategyType` 必填提示。可以保留 `metadata.strategyType` 或 `strategyType` 作为非执行字段，但 UI 文案必须说明它不影响执行。

### 7. `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`

修改：

- 删除或废弃 `SignalStrategySemanticCoverage` / `SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS` 对新 workflow 的强制要求。
- `BUSINESS_NODE_SEMANTICS["decision.signal_rule_engine"].shared_semantics` 指向：

```text
packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/signal_rule_engine_dsl.py
```

新增 DSL operator coverage：

```python
SIGNAL_RULE_ENGINE_DSL_OPERATORS = {
    "gt": "...",
    "gte": "...",
    "lt": "...",
    "lte": "...",
    "eq": "...",
    "neq": "...",
    "crosses_above": "...",
    "crosses_below": "...",
    "rising": "...",
    "falling": "...",
    "is_true": "...",
    "is_false": "...",
}
```

对应测试必须保证 workflow engine 支持的 operator 与 registry 一致。

### 8. `cloud/backend/src/agents_service/service.py`

修改 Agent workflow generation prompt context：

当前代码中存在类似约束：

```text
decision.signal_rule_engine 必须设置非空 config.strategyType。
```

需要替换为：

```text
decision.signal_rule_engine must use config.version=signal_rule_engine.dsl.v1 and machine-readable entryRules/exitRules.
strategyType is metadata only and must not be used to encode execution semantics.
```

修改 `_STRATEGY_STUDIO_V2_WORKFLOW_GENERATION_MODULE`、`_STRATEGY_STUDIO_V2_WORKFLOW_REVISION_MODULE`、`_STRATEGY_STUDIO_V2_WORKFLOW_EVALUATION_MODULE` 相关模板上下文：

- 给出 DSL JSON examples。
- 要求 operator 只能来自 node registry / DSL operator registry。
- 要求 feature refs 必须来自 upstream `feature.indicator_pack` outputs 或 workflow-declared feature catalog。
- 禁止输出自然语言-only rule。

修改 normalization：

- `_normalize_signal_rule_engine_feature_edges(...)` 继续处理 edge，但不得补充 inert `strategyType`。
- workflow draft validation 如果没有 DSL，返回 `requiresReview` 或 blocking error。

### 9. `packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py`

修改内置默认 prompt：

当前存在：

```text
decision.signal_rule_engine 必须 ... config 必须包含 strategyType、rules、thresholds、notes
```

改为：

```text
decision.signal_rule_engine.config 必须包含 version=signal_rule_engine.dsl.v1、direction、entryRules、exitRules。
entryRules/exitRules 必须是机器可执行 DSL；logic/notes 只能作为说明，不能作为执行依据。
```

同时更新 output schema hint，强调：

- `outputNodeId` 指向 `execution.trade_signal_batch`
- `outputContract.type=trade_signal_batch`
- `entryRules` 使用支持的 operator
- 不生成 workflow-specific strategyType 语义

### 10. `cloud/backend/src/strategy_studio_service/research_service.py`

修改 research workflow guard：

- 保留必须包含 `decision.signal_rule_engine -> execution.trade_signal_batch` 的结构要求。
- 增加 DSL validation。
- 如果 agent 生成的 workflow 缺少 DSL，阻止安装/发布/回测。
- 迁移 `strategyType` 相关提示到 metadata-only 文案。

### 11. Frontend Studio

代码位置：

```text
cloud/frontend-studio/
```

前端职责仅限展示和编辑，不做业务执行。

需要修改：

- Node detail editor 对 `decision.signal_rule_engine.config.entryRules` 提供结构化编辑。
- operator 使用后端 `/strategy-studio/node-registry` 或新 DSL registry 返回值。
- feature ref 使用后端返回的 feature catalog / upstream output schema。
- 当规则不可编译时，展示后端 validation error。
- 不在前端推断 signal，不在前端补齐业务 fallback。

建议新增后端接口后，前端通过接口读取：

```http
GET /strategy-studio/signal-rule-engine/schema
GET /strategy-studio/signal-rule-engine/operators
POST /strategy-studio/signal-rule-engine/validate
```

## 后端接口设计

### 获取 DSL schema

```http
GET /strategy-studio/signal-rule-engine/schema
```

响应：

```json
{
  "version": "signal_rule_engine.dsl.v1",
  "configSchema": {},
  "ruleSchema": {},
  "operandTypes": ["feature", "bar", "constant", "parameter"],
  "operators": ["gt", "gte", "lt", "lte", "eq", "neq", "crosses_above", "crosses_below", "rising", "falling", "is_true", "is_false"]
}
```

实现位置：

```text
cloud/backend/src/strategy_studio_service/api.py
或 cloud/backend/src/strategy_studio_service/research_api.py
```

建议新建：

```text
cloud/backend/src/strategy_studio_service/signal_rule_api.py
```

并在 `application.py` 注册 router。

### 校验 DSL

```http
POST /strategy-studio/signal-rule-engine/validate
```

请求：

```json
{
  "workflowId": "wf_xxx",
  "nodeId": "decision_rmo_signal_rule_engine",
  "config": {},
  "availableFeatures": ["rmo_green_filter_line", "rmo_histogram", "atr_reference_price"],
  "availableBarFields": ["open", "high", "low", "close", "volume", "timestamp"]
}
```

响应：

```json
{
  "valid": true,
  "errors": [],
  "warnings": [],
  "compiled": {
    "entryRules": 3,
    "exitRules": 0,
    "operators": ["crosses_above", "gt"]
  }
}
```

错误响应：

```json
{
  "valid": false,
  "errors": [
    {
      "code": "signal_rule_dsl_unknown_feature",
      "nodeId": "decision_rmo_signal_rule_engine",
      "ruleId": "histogram_positive",
      "path": "config.entryRules[1].left.ref",
      "message": "Unknown feature ref `rmo_histogram`."
    }
  ],
  "warnings": []
}
```

### Workflow validate 集成

现有 workflow validate / save / import 路径必须调用同一个 DSL validator。

建议响应中新增错误类型：

```json
{
  "code": "workflow_signal_rule_dsl_invalid",
  "severity": "error",
  "nodeId": "decision_rmo_signal_rule_engine",
  "path": "nodes[1].config.entryRules[0].operator",
  "message": "Unsupported signal rule operator `cross above`."
}
```

## 执行流程设计

### Backtest

```text
POST /strategy-studio/backtests/runs
  -> StudioBacktestRunner.create_run
  -> load workflow snapshot
  -> load historical bars
  -> _try_compute_fast_signals
      -> _try_compute_full_workflow_signal_rows
          -> StrategyStudioWorkflowEngine.run(runtimeMode=backtest)
              -> feature.indicator_pack
              -> decision.signal_rule_engine
                  -> evaluate_signal_rule_engine_vectorized
              -> execution.trade_signal_batch
          -> _engine_extract_signal_rows
      -> order/fill/EE loop
  -> persist report
```

失败条件：

- DSL 编译失败：run status `failed`，error code `signal_rule_dsl_invalid`。
- feature rows 为空：run status `failed`，error code `signal_rule_dsl_missing_features`。
- `execution.trade_signal_batch` 没有 signal rows：run status `failed`，error code `trade_signal_batch_missing_vectorized_rows`。
- bars 与 feature rows 长度不一致：run status `failed`，error code `signal_rule_dsl_series_length_mismatch`。

### Sample / Debug Run

```text
POST /strategy-studio/workflows/{id}/runs
  -> StrategyStudioWorkflowEngine.run(runtimeMode=sample)
  -> decision.signal_rule_engine evaluator runs over sample bars
  -> returns latestSignal + optional signal preview rows
```

sample 可以只展示最近窗口，但仍使用同一 DSL evaluator。

### Simulation

```text
Simulation request
  -> resolve workflow/spec snapshot
  -> obtain signal rows by running workflow DSL evaluator
  -> simulation replay consumes signal rows and EE/risk/order specs
```

simulation 不应再解析 `strategyType`。

### Strategy Spec Runtime

实时运行时：

```text
market event
  -> build recent bars/features
  -> StrategyStudioWorkflowEngine.run(runtimeMode=live)
  -> decision.signal_rule_engine evaluator current-bar mode
  -> execution.trade_signal_batch latestSignal
  -> risk/order pipeline
```

实时执行可以只对最新窗口计算，但 operator 语义必须与 vectorized evaluator 一致。

## 数据与兼容策略

本次目标明确不兼容旧 `strategyType` 执行语义，但仍需要处理已有数据：

1. 已保存 workflow 如果只有 `strategyType`，没有 DSL：
   - validation 失败。
   - UI 显示需要迁移。
   - 不允许发布/回测。
2. 已保存 workflow 如果同时有 `strategyType` 和 DSL：
   - 执行只读取 DSL。
   - `strategyType` 保留在 metadata 或原字段，仅用于展示。
3. Agent 新生成 workflow：
   - 必须生成 DSL。
   - 不允许把策略含义编码进 `strategyType`。
4. 迁移工具：
   - 可以提供只读诊断脚本，列出缺少 DSL 的 workflow。
   - 自动迁移旧策略到 DSL 风险较高，应单独人工审核。

建议新增诊断脚本：

```text
scripts/strategy_studio/audit_signal_rule_engine_dsl.py
```

输出：

- workflow id / version
- signal_rule_engine node id
- has DSL
- strategyType value
- blocking errors

## 测试计划

### Unit Tests

新增：

```text
tests/common/test_signal_rule_engine_dsl.py
```

覆盖：

- `gt/gte/lt/lte/eq/neq`
- `crosses_above/crosses_below`
- `rising/falling`
- required + optional rules
- `combine=all`
- `combine=any`
- `long_only` / `short_only` / `long_short`
- unknown feature
- unsupported operator
- parameter operand
- bar operand
- series length mismatch

### Workflow Engine Tests

修改 / 新增：

```text
tests/strategy_studio_service/test_workflow_engine.py
```

覆盖：

- `decision.signal_rule_engine` 不再要求 `strategyType`。
- DSL evaluator emits `signals` in `runtimeMode=backtest`。
- DSL evaluator emits `latestSignal` in live/sample mode。
- `execution.trade_signal_batch` preserves `signals` rows。
- missing vectorized rows fails clearly in backtest mode。

### Backtest Runner Tests

修改：

```text
tests/strategy_studio_service/test_backtest_runner.py
```

删除或改写：

- `test_unknown_signal_rule_engine_strategy_uses_exact_workflow_rows`
- `test_unknown_signal_rule_engine_strategy_does_not_use_generic_large_replay`
- `test_missing_signal_rule_engine_strategy_type_fails_with_explicit_message`

新增：

- unknown / arbitrary `strategyType` does not affect DSL execution。
- missing DSL fails with `signal_rule_dsl_missing_entry_rules`。
- RMO DSL workflow emits vectorized rows for large bar count without hitting `STUDIO_BACKTEST_FULL_WORKFLOW_SIGNAL_MAX_BARS`。
- unsupported operator does not fall back to per-bar replay。

### Agent Tests

修改：

```text
tests/agents_service/test_algorithm_attachments.py
```

删除或改写：

- `test_prompt_node_registry_requires_signal_rule_engine_strategy_type`

新增：

- prompt context requires `signal_rule_engine.dsl.v1`。
- generated workflow schema rejects natural-language-only rules。
- generated workflow contains `entryRules[].left/operator/right`。

### Node Semantics Registry Tests

修改：

```text
tests/common/test_node_semantics_registry.py
```

覆盖：

- `decision.signal_rule_engine` shared semantics 指向 DSL evaluator。
- operator registry 与 evaluator 支持列表一致。
- 不再要求 signal strategy type coverage。

## 实施阶段

### Phase 1: DSL evaluator 和 schema

- 新增 `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/signal_rule_engine_dsl.py`。
- 新增 unit tests。
- 更新 `node_semantics_registry.py`。
- 更新 `schemas.py` 中 signal_rule_engine schema 和 validation。

完成标准：

- DSL 能在纯 Python 单元测试中对 bars + feature rows 产出 signal rows。
- 缺失 feature / operator 能返回结构化错误。

### Phase 2: Workflow engine 集成

- 修改 `_execute_signal_rule_engine`。
- 修改 `_execute_trade_signal_batch`。
- 增加 workflow engine tests。

完成标准：

- `StrategyStudioWorkflowEngine.run(runtimeMode=backtest)` 可从完整 workflow 输出 `trade_signal_batch.signals`。
- 不设置 `strategyType` 也能执行 DSL workflow。

### Phase 3: Backtest runner 改造

- 修改 `_try_compute_fast_signals`。
- 删除 strategyType fast path。
- 失败路径改为 DSL error。
- 增加 large bars regression test。

完成标准：

- 141026 bars 类回测不触发 full workflow per-bar cap。
- RMO zero-cross DSL workflow 能正常进入 order conversion。

### Phase 4: Simulation / runtime parity

- 修改 `simulation_runner.py` 中 signal replay。
- 检查 Strategy Spec runtime 对 `signal_rule_engine` 的调用路径。
- 补齐 simulation tests。

完成标准：

- simulation 不读取 `strategyType` 决定信号语义。
- backtest / simulation 对相同 bars 和 DSL 产出相同 signal timestamps。

### Phase 5: Agent / prompt / UI

- 修改 `cloud/backend/src/agents_service/service.py`。
- 修改 `packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py`。
- 修改 `research_service.py` guard。
- 前端增加 DSL 结构化编辑和 validation 展示。

完成标准：

- 新生成 workflow 均包含 DSL。
- 后端 validate 能阻止 natural-language-only signal rules。
- UI 不再提示必须配置 strategyType。

## 风险与控制

- 风险：已有 workflow 无法回测。
  - 控制：目标已明确不兼容旧 `strategyType`；提供 audit 文档和诊断脚本，不自动迁移。
- 风险：DSL feature ref 与 feature.indicator_pack 输出不一致。
  - 控制：后端 validation 必须校验 available feature catalog。
- 风险：Agent 生成自然语言规则。
  - 控制：prompt + schema + backend validation 三层阻止。
- 风险：backtest 和 live runtime 输出不一致。
  - 控制：同一个 shared evaluator 支持 vectorized 和 current-bar 模式。
- 风险：旧 fast path 测试大量失败。
  - 控制：按阶段重写测试，保留语义等价测试，不保留 strategyType 分支测试。

## 验收标准

1. `decision.signal_rule_engine` 不再要求 `config.strategyType`。
2. 任意 `strategyType` 值都不影响 DSL 执行结果。
3. publishable workflow 缺少可编译 DSL 时无法保存/发布/回测。
4. `StrategyStudioWorkflowEngine.run(runtimeMode=backtest)` 能输出完整 historical signal rows。
5. `execution.trade_signal_batch` 保留并标准化 rows。
6. 大样本回测不依赖 per-bar full workflow replay。
7. Agent 新生成 workflow 使用 `signal_rule_engine.dsl.v1`。
8. 所有 signal rule operator 都有 registry、validator、evaluator、测试覆盖。

