# Strategy Studio Node Semantics Contract

## Goal

Strategy Studio workflows must be fully node-driven and property-driven. A workflow that runs in local Studio, cloud Strategy Spec runtime, backtest, or simulation must interpret the same node graph, node type strings, node config fields, and input/output contracts with the same trading semantics.

This contract applies to trading signals, risk guardrails, exit rules, sizing, cooldowns, time windows, execution rules, order intent generation, and telemetry that explains those decisions.

The legacy strategy service under `src/strategy` is not required to support the full Spec V2 workflow contract. It may keep legacy service-local orchestration, provided Spec V2 runtimes do not depend on its guardrail or order-executor rule implementations.

## Non-Negotiable Rules

1. **Nodes are the source of truth.** If behavior can allow, block, degrade, size, exit, reverse, flatten, or submit a trade, it must be represented by a workflow node or explicit node-backed spec rule.
2. **Runners do not own business rules.** Backtest, simulation, and Strategy Spec runtime may orchestrate data loading, replay clocks, persistence, and external service calls. They must not invent separate thresholds or decision logic.
3. **One semantic implementation per rule.** Shared logic belongs in modules such as `src/risk/pre_entry.py`, `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`, `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_ee_spec.py`, or `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/`. Runtime surfaces call that shared implementation.
4. **One workflow interpreter.** Studio run/debug, Strategy Spec runtime, backtest full-workflow replay, and simulation workflow replay must execute workflow graphs through `StrategyStudioWorkflowEngine.run()`. Optimized runner paths may exist only for explicit allowlists and must call shared semantics.
5. **Cloud/local parity is mandatory.** A node added in cloud Studio must be parseable and runnable locally with the same config and output. A local runner optimization must preserve the same result as canonical node execution.
6. **Multi-inputs are explicit.** Multiple edges to a business input must be preserved as a list-style input such as `trendFeaturesList`, or validation must reject the workflow. Silent overwrite is forbidden.
7. **Edge properties are semantic properties.** A compatible `fromPath` chosen in workflow JSON must survive normalization, Strategy Spec serialization, draft export, and deployment. Normalization may repair legacy aliases such as bar rows to `$.data.bars`, but must not rewrite a compatible path to a different primary path.
8. **StageGraph node output types come from node contracts.** Strategy Spec `stageGraphSpec.nodes[].outputObjectType` must match the registered node output contract for known node types instead of being inferred from broad prefixes such as `risk.*`.
9. **Studio editors must honor contracts.** Cloud Studio and local Studio node palettes, default `fromPath`, and auto-connect behavior must be driven by `/strategy-studio/node-registry`. Inputs marked `allowMultiple` must be repeat-connectable in both editors.
10. **Agent/LLM generation must honor contracts.** Agent-generated presets and workflow revisions must attach `node_registry.json` and instruct generation to use only registered `nodeType` values, contract-compatible `fromPath` values, and `allowMultiple` for repeated input edges.
11. **Backend validation is the final gate.** Workflow save/import/validate paths must reject unsupported `toInputKey`, incompatible source `outputContract.objectType` versus target `inputContracts.expectedObjectTypes`, and duplicate input edges when the target input is not marked `allowMultiple` / `maxConnections > 1`.
12. **No hidden fallbacks.** Missing node config, missing higher-timeframe data, unsupported node types, or unsupported rules must fail clearly or follow an explicitly configured rule. Do not add silent fallback trading behavior.

## Canonical Interpreter

`StrategyStudioWorkflowEngine` is the canonical interpreter for workflow nodes. New node development must start there:

- Node registry and execution: `cloud/backend/src/strategy_studio_service/workflow_engine.py`
- Built-in framework node definitions: `cloud/backend/src/strategy_studio_service/builtin_nodes.py`
- Schema, contracts, and binding metadata: `cloud/backend/src/strategy_studio_service/schemas.py`
- Strategy Spec runtime orchestration: `src/strategy_spec_service/service.py`
- StageGraph runtime validation: `src/strategy_service/stage_graph/runtime.py`
- Generic node-backed runtime risk rules: `risk.runtime_rule` calling `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`
- Generic node-backed Exit Engine rules: `exit.ee_rule` calling `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`
- Volatility/range compression gate: `risk.volatility_range_gate` calling `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/volatility_range_gate.py`
- Machine-checkable node/spec-backed rule coverage: `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`, including `BUSINESS_NODE_SEMANTICS` for signal/risk/exit/execution business nodes.
- `decision.signal_rule_engine` strategy-type semantics: `SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`
- Supported runtime risk rule dispatch: `SUPPORTED_RUNTIME_RISK_RULE_TYPES` and `SUPPORTED_RUNTIME_RISK_RULE_SCOPES` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`. Rules assigned to `risk.runtime_rule` in `RISK_RULE_SEMANTICS` must match this dispatch table exactly.
- StageGraph runtime must reject node types outside `WORKFLOW_NODE_TYPES`; Studio workflow engine node definitions must be covered by the same registry.

The canonical interpreter should consume normalized workflow JSON generated by Studio and Strategy Spec packages. Runners should route through it unless a documented optimization proves semantic equivalence.

## Runtime Responsibilities

Strategy Spec runtime may:

- Trigger workflow execution from market data or manual events.
- Prepare market/account/contract context.
- Persist node events and order intents.
- Call risk/order services after node-level decisions.
- Enforce externally mandated operational constraints when those constraints are represented in node-backed spec config.

Strategy Spec runtime must not:

- Convert a blocked node signal back into a tradable order.
- Apply cooldown, daily trade limit, sizing, or order-type changes unless backed by spec/node config and audit events.
- Interpret UI-only fields differently from node execution.

## Backtest And Simulation Responsibilities

Backtest and simulation may use optimized replay paths only when they satisfy all of these:

- The optimized path reads the same node config fields.
- It calls the same shared semantics as live execution.
- Tests compare representative output against canonical workflow execution.
- Any unsupported node or config field is surfaced as an incompatibility or routed through the canonical workflow engine, not ignored.
- Backtest fast-path allowlists must be explicit for business nodes; nodes outside the allowlist must fall back to `StrategyStudioWorkflowEngine`.

Known files that require extra scrutiny:

- `cloud/backend/src/strategy_studio_service/backtest_runner.py`
- `cloud/backend/src/strategy_studio_service/simulation_runner.py`

## Adding A Node Type

When adding a node type:

1. Define `nodeType`, input keys, optional input keys, config schema, UI schema, output schema, and binding contracts.
2. Implement execution through `StrategyStudioWorkflowEngine` or a framework-backed node.
3. Put reusable trading decisions in shared semantics modules.
4. Update Strategy Spec serialization so the node and config survive import/export/deployment.
5. Update backtest and simulation to use the same semantics or reject unsupported workflows.
6. Register business-decision nodes in `BUSINESS_NODE_SEMANTICS` and supported Risk/EE rules in the rule coverage tables.
7. Register new `decision.signal_rule_engine` strategy types in `SIGNAL_RULE_ENGINE_STRATEGY_SEMANTICS`; do not add one-off `strategyType` branches only in a runner.
8. Add the node type to `WORKFLOW_NODE_TYPES` so StageGraph runtime can validate it and Spec V2 cannot dispatch runner-only nodes.
9. Add tests that Strategy Spec draft/summary/deploy output preserves node type, config, output contract, edges, and compatible `fromPath` values.
10. Add tests for local workflow execution, Strategy Spec runtime, backtest, simulation, and negative drift cases.
11. Update this document and `codex-skills/workflow-node-semantics`.

For `risk.v2` runtime rules, use the first-class `risk.runtime_rule` node and `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`. A rule must not be added to the supported Risk registry until it has shared runtime semantics and a workflow-node backing.
When adding a rule to `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`, update `SUPPORTED_RUNTIME_RISK_RULE_TYPES` / `SUPPORTED_RUNTIME_RISK_RULE_SCOPES` and `RISK_RULE_SEMANTICS` together. `tests/common/test_node_semantics_registry.py` and `tests/common/test_risk_runtime.py` must prove the new rule dispatches through the shared evaluator and is backed by `risk.runtime_rule`.

For Exit Engine rules, prefer the first-class `exit.ee_rule` node. The node config must carry the EE rule identity (`ruleId`, `layer`, `type`) and `params`; execution must delegate to `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`. Runners may replay or batch EE evaluation, but the rule decision itself must remain shared and property-driven.

## Drift Checklist

Before merging workflow/node changes, verify:

- No runner-only threshold or rule was introduced.
- No UI config field is saved but ignored by execution.
- No duplicate input edge is overwritten.
- No compatible edge `fromPath` is silently rewritten.
- No Studio editor blocks a registry input marked `allowMultiple`.
- No Agent/LLM prompt path can generate workflow edges without `node_registry.json` and `inputContracts` / `outputContract` constraints.
- No backend save/import path accepts an edge whose target input or object type violates the node registry contract.
- No Strategy Spec `outputObjectType` is inferred from a prefix when a node contract exists.
- No StageGraph runtime dispatch accepts an unregistered node type.
- No workflow runner defines or calls an alternate workflow interpreter instead of `StrategyStudioWorkflowEngine.run()`.
- No strategy alias falls into a generic rule accidentally.
- No backtest/simulation shortcut changes a live node decision.
- Tests cover the node field that changed, not only the happy path.

## Current Gap Register

The current codebase still has legacy surfaces that are not fully converged:

- Backtest still has optimized signal paths in `backtest_runner.py`; Trend Guardrails filtering now calls shared pre-entry semantics, Volatility Range Gate filtering now calls shared volatility semantics, and `trendtracker_2_pro`, `mnq_trend_tracker_pro`, `combined_rsi_pivot_reversal`, plus basic signal-rule strategies now call shared strategy semantics. Fast-path business node support is allowlisted, and tests require unsupported business nodes to route through canonical workflow rows. Remaining optimized signal paths still need broad parity coverage for every supported signal node and workflow shape.
- Simulation still has replay-specific orchestration in `simulation_runner.py`, but TrendTracker-style signal replay now calls shared strategy semantics, Trend Guardrails evaluation calls shared pre-entry semantics, and supported runtime risk/order-execution guard rules including stale quote rejection now use shared `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py` semantics. When lifecycle/account/event inputs are absent in replay state, the shared evaluator returns `not_evaluated`.
- Strategy Spec runtime still owns cooldown state persistence and attributed-exit lookup in `service.py`, but cooldown hit/miss and daily trade limit decisions now reuse shared `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py` semantics.
- Risk service spec runtime still owns deployed-spec registry lookup and `RiskEvent` translation in `spec_runtime.py`, but supported order-scope risk decisions now delegate to shared `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py`; it must not reimplement thresholds locally.
- Common runtime risk and order-execution guard rules are now first-class workflow semantics through `risk.runtime_rule`, which delegates to `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py` and fails clearly for unsupported shared rules. Supported Exit Engine rules are first-class workflow semantics through `exit.ee_rule`, which delegates to `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`. Every supported Risk/EE rule must be classified as `workflow_node` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py`, and `tests/common/test_node_semantics_registry.py` fails if a supported rule is added without workflow-node backing.
- Legacy live strategy supervision in `src/strategy/guardrails.py` and `src/strategy/orders_client.py` still contains non-workflow configuration/state sources for entry blocking, position exit generation, and exit cooldown behavior. Entry-blocking decisions now delegate to shared `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/live_guardrails.py` semantics, and exit cooldown memory decisions delegate to shared `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_runtime.py` semantics. These rules are tracked in `LEGACY_RUNTIME_RULE_GAPS` in `packages/ati-shared-sdk/src/ati_shared_sdk/common/node_semantics_registry.py` with `spec_v2_blocking=False`: they are legacy drift/watch items, not blockers for the Spec V2 workflow-node contract, unless a Spec V2 runtime starts depending on them.

These remaining gaps are allowed only as optimization/parity work. New work must not add runner-owned trading rules.
