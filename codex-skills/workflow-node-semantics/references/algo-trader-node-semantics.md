# Algo-Trader Node Semantics Reference

## Target Architecture

All trading decisions must be node-driven and config-driven:

- Signal emission is decided by decision/strategy nodes.
- Pre-entry risk is decided by risk nodes.
- Exit behavior is decided by Exit Engine nodes/spec-backed node rules.
- Sizing, cooldown, time windows, order type, and execution constraints are represented as nodes or explicit node-backed rule configs.
- Compatible edge `fromPath` values are part of the workflow semantics and must survive normalization and Strategy Spec serialization.
- Known StageGraph node `outputObjectType` values come from node contracts, not broad runtime prefixes.
- Cloud Studio and local Studio editors must source node palettes and auto-connect behavior from `/strategy-studio/node-registry`; inputs marked `allowMultiple` must be repeat-connectable in both editors.
- Agent/LLM generated presets and workflow revisions must attach `node_registry.json` and explicitly require registered `nodeType`, contract-compatible `fromPath`, and `allowMultiple` for repeated input edges.
- Backend workflow validation is the final gate and must reject unsupported target inputs, incompatible source/target object types, and duplicate input edges that are not explicitly allowed by the target input contract.
- Runners orchestrate data, replay, persistence, telemetry, and order submission only.
- Studio run/debug, Strategy Spec runtime, backtest full-workflow replay, and simulation workflow replay must call `StrategyStudioWorkflowEngine.run()` for full workflow execution. Optimized paths must be explicit allowlists that call shared semantics.

The legacy strategy service under `src/strategy` is outside the full Spec V2 workflow contract. Do not make Spec V2 runtimes depend on legacy guardrail or order-executor rule implementations.

## Canonical Runtime

Use `StrategyStudioWorkflowEngine` as the canonical node interpreter:

- Node registry: `cloud/backend/src/strategy_studio_service/workflow_engine.py`
- Framework-backed definitions: `cloud/backend/src/strategy_studio_service/builtin_nodes.py`
- Contracts and binding metadata: `cloud/backend/src/strategy_studio_service/schemas.py`
- Live Strategy Spec orchestration: `src/strategy_spec_service/service.py`
- StageGraph runtime validation: `src/strategy_service/stage_graph/runtime.py`
- Generic runtime risk workflow node: `risk.runtime_rule`
- Generic Exit Engine workflow node: `exit.ee_rule`

When cloud/local Studio needs a new node type, both must consume the same node type string, config schema, input/output contract, and evaluator. Do not add a cloud-only parser or local-only runner branch.
Every Studio workflow engine node type must be covered by `WORKFLOW_NODE_TYPES`; StageGraph runtime rejects unregistered node types.

## Shared Semantics

Move reusable trading logic into shared modules before wiring it into runners:

- Pre-entry trend/risk: `src/risk/pre_entry.py`
- Runtime risk rules shared by Strategy Spec/backtest/simulation paths: `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`
- Risk/EE spec validation and compatibility: `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_ee_spec.py`
- Exit Engine evaluation: `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`
- Strategy-specific deterministic signal semantics, including TrendTracker, combined RSI pivot reversal, and basic signal-rule strategies: `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/`
- Volatility/range compression gate semantics: `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/volatility_range_gate.py`
- Machine-checkable workflow/spec-backed rule coverage: `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`; business-decision nodes must be listed in `BUSINESS_NODE_SEMANTICS`.
- Signal rule strategy-type coverage: `SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`.
- Runtime risk evaluator coverage: `SUPPORTED_RUNTIME_RISK_RULE_TYPES` and `SUPPORTED_RUNTIME_RISK_RULE_SCOPES` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`; these must match rules backed by `risk.runtime_rule` in `RISK_RULE_SEMANTICS`.

Backtest and simulation may optimize replay, but their business decisions must call the same shared semantics or the same workflow engine node path. Backtest fast-path business node support must be allowlisted; any unallowlisted business node must fall back to the canonical workflow engine instead of being ignored.

For `risk.v2` runtime rules, wire supported rules through `risk.runtime_rule` and `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`. Do not add a supported risk rule until it has shared runtime semantics and workflow-node backing.
When adding a runtime risk rule, update the risk runtime support constants, node semantics registry, workflow node tests, and evaluator dispatch tests together.

For Exit Engine rules, wire supported rules through `exit.ee_rule` and `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`. The node must carry `ruleId`, `layer`, `type`, and `params`; runners should not implement a parallel EE rule decision.

## Current Legacy Gaps To Watch

These areas historically drifted and must be checked when making changes:

- `cloud/backend/src/strategy_studio_service/backtest_runner.py` contains optimized paths and guardrail filters; optimized signal paths and volatility filters must call `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/` and have parity tests against canonical workflow behavior. If a workflow contains a business node outside the explicit fast-path allowlist, tests must prove backtest routes through canonical workflow rows instead of silently ignoring the node.
- `cloud/backend/src/strategy_studio_service/simulation_runner.py` contains replay orchestration and must route TrendTracker-style signal replay through `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/` and runtime risk/order-execution guard rules, including stale quote rejection, through `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`; do not keep runner fallback decisions for rules already implemented by shared runtime semantics.
- `src/strategy_spec_service/service.py` has runtime gates such as cooldown and daily trade limits. These must remain spec/node-backed and should not silently override node decisions.
- `src/risk_service/spec_runtime.py` owns local Risk service orchestration for deployed Strategy Specs. It may adapt context into a signal payload and translate shared decisions into `RiskEvent`s, but it must not reimplement supported order risk rules such as max quantity, max risk, notional, cooldown, slippage, stale quote, or limit price checks.
- `src/strategy/guardrails.py` and `src/strategy/orders_client.py` still contain legacy non-workflow configuration sources for entry blocking, position exit generation, and exit cooldown rules. Entry blocking delegates to `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/live_guardrails.py`; exit cooldown memory decisions delegate to `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`. Check `LEGACY_RUNTIME_RULE_GAPS` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`; entries with `spec_v2_blocking=False` are legacy watch items, not Spec V2 workflow blockers.
- `src/strategy_service/stage_graph/runtime.py` must reject node types outside `WORKFLOW_NODE_TYPES`; do not add a node only to Studio without updating the shared registry.
- Strategy aliases such as `mnq_trend_tracker_pro` and `trendtracker_2_pro` must resolve to the same intended semantics unless explicitly documented as different strategies.
- Multiple edges to the same business input, such as multiple `trendFeatures`, must be preserved as multi-inputs or rejected by validation.
- Compatible non-primary `fromPath` values must not be silently rewritten to the primary path.
- Studio auto-connect must not block duplicate edges for inputs marked `allowMultiple` in the node registry.
- Agent/LLM prompts or variables must not omit `node_registry.json`, `inputContracts`, `outputContract`, or `allowMultiple` constraints for workflow generation.
- Save/import/validate paths must not accept edge contracts that the editor or Agent prompts would reject.
- Strategy Spec draft/summary/deploy paths must preserve node type, node config, output contract, edges, and compatible `fromPath` values.
- Supported Risk/EE rules must be declared in `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py` as `workflow_node`; adding a supported rule without workflow-node backing is a drift bug.
- Business-decision nodes must be declared in `BUSINESS_NODE_SEMANTICS`; adding a signal/risk/exit/execution node without shared semantic backing is a drift bug.
- `decision.signal_rule_engine` strategy types must be declared in `SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS`; adding a runner-only `strategyType` branch is a drift bug.
- Runtime risk rule coverage should point to `risk.runtime_rule` when `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py` implements the rule.
- Exit Engine rule coverage should point to `exit.ee_rule` when `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py` implements the rule.

## Required Tests

For every new node type or rule field, add tests that prove:

- The workflow engine executes the node using its config.
- Strategy Spec runtime records and submits based on the node output, not a separate hard-coded rule.
- Backtest and simulation produce the same allow/block/signal/exit decision for representative fixtures.
- Duplicate/multi-input binding behaves deterministically.
- Strategy Spec draft/summary/deploy serialization preserves node config, output contract, edges, and compatible `fromPath`.
- A negative fixture fails when a runner ignores the new node field.
- `tests/common/test_node_semantics_registry.py` proves every supported Risk/EE rule has explicit node/spec-backed semantic coverage.
- `tests/common/test_stage_graph_runtime.py` proves StageGraph runtime rejects unregistered node types.

Useful test locations:

- `tests/strategy_studio_service/test_workflow_engine.py`
- `tests/strategy_studio_service/test_backtest_runner.py`
- `tests/strategy_studio_service/test_simulation_runner.py`
- `tests/strategy_spec_service/`
- `tests/risk_service/`

For Risk service order checks, add or keep a monkeypatch-style test proving `evaluate_order_v2` delegates supported order rules to `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py` instead of evaluating thresholds locally.

## Implementation Pattern

1. Define or update the node contract in schemas and built-in node definitions.
2. Implement node execution in `StrategyStudioWorkflowEngine` or a shared framework node.
3. Put business logic in a shared semantics module when any replay/runtime path needs it.
4. Register business-decision nodes in `BUSINESS_NODE_SEMANTICS` and supported Risk/EE rules in the rule coverage tables.
5. Register new signal-rule strategy types in `SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS`.
6. Add the node type to `WORKFLOW_NODE_TYPES` so StageGraph runtime can validate it.
7. Make Strategy Spec runtime call the workflow engine output and shared semantics; keep runtime-only code orchestration-only.
8. Update backtest/simulation to call the same shared semantics, or route through the workflow engine when feasible.
9. Add parity tests and docs.

## Red Flags

Stop and refactor if you see:

- A Studio node type missing from `WORKFLOW_NODE_TYPES` or StageGraph accepting an unregistered node type.
- A workflow runner defining or calling a separate workflow interpreter instead of `StrategyStudioWorkflowEngine.run()`.
- A new `if strategyType == ...` branch in a runner without a shared semantic function.
- A risk/exit/signal threshold hard-coded outside node config.
- A UI field saved to workflow JSON but not read by execution code.
- A runtime override that changes behavior without being represented in node/spec config.
- Backtest, simulation, and live runtime each implementing the same rule independently.
