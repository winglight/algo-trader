---
name: workflow-node-semantics
description: Enforce node-driven trading workflow semantics in algo-trader. Use when adding, modifying, reviewing, or debugging Strategy Studio workflow nodes, Strategy Spec runtime execution, backtest/simulation runners, risk rules, signal rules, exit rules, node schemas, workflow imports/exports, or cloud/local runner parity so rules remain fully node-configured and execute with the same parser and semantics across local and cloud Studio.
---

# Workflow Node Semantics

## Core Rule

Treat workflow nodes and their config as the source of truth. Do not add trading signal, risk, exit, sizing, cooldown, time-window, or order-submission business rules only in a runner/runtime path.

If behavior affects whether a signal is emitted, changed, blocked, degraded, sized, exited, or submitted, it must be represented as a node or an explicit node-backed rule config that is parsed and executed through shared semantics.

## Required Workflow

1. Identify the rule surface: signal, risk, exit, sizing, execution, data quality, attribution, or telemetry.
2. Locate the node contract in `cloud/backend/src/strategy_studio_service/schemas.py`, `builtin_nodes.py`, and `workflow_engine.py`.
3. Verify local Studio, cloud/Strategy Spec runtime, backtest, and simulation paths use the same node config fields and shared evaluator.
4. If a runner has a shortcut, move the business decision into shared semantics or make the runner call the same node/evaluator. Keep runner-only code limited to orchestration, I/O, replay, persistence, and telemetry.
5. Add tests that fail if one path ignores a node field or implements a different rule.
6. Update `docs/strategy_studio/node_semantics_contract.md` when introducing a new node type or rule field.

## Hard Constraints

- Do not introduce fallback trading behavior unless explicitly approved by a human.
- Do not duplicate a rule in `backtest_runner.py`, `simulation_runner.py`, and `strategy_spec_service/service.py` with slightly different thresholds.
- Do not let duplicate workflow edges to the same input overwrite business-critical inputs. Preserve all inputs as a list or reject the workflow with a clear validation error.
- Do not add hidden runtime overrides that change rule behavior without a corresponding node/rule config and audit trail.
- Do not treat UI labels such as "4-Star" as documentation only; the backing node config must drive execution.

## Where To Look

Read `references/algo-trader-node-semantics.md` before making non-trivial changes. It lists the current authoritative files, known legacy gaps, and expected test coverage.

Use these repository anchors first:

- `cloud/backend/src/strategy_studio_service/workflow_engine.py` for canonical node execution.
- `cloud/backend/src/strategy_studio_service/builtin_nodes.py` for node definitions exposed by the framework wrapper.
- `cloud/backend/src/strategy_studio_service/schemas.py` for node contracts, binding paths, and spec serialization.
- `src/risk/pre_entry.py`, `packages/ati-shared-sdk/src/ati_shared_sdk/common/ee_engine.py`, and `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_ee_spec.py` for shared rule semantics.
- `src/strategy_spec_service/service.py` for live Strategy Spec orchestration; business rules here should be node-backed.
- `cloud/backend/src/strategy_studio_service/backtest_runner.py` and `cloud/backend/src/strategy_studio_service/simulation_runner.py` for replay paths that must not drift from live node semantics.

## Review Checklist

Before finishing a workflow/node change, answer:

- Which node type and config fields represent the behavior?
- Which shared evaluator executes it?
- Which local Studio, cloud runtime, backtest, and simulation tests prove parity?
- Is any runner/runtime code making a trading decision outside node semantics?
- Are duplicate or multi-input bindings preserved deterministically?
- Are docs and this skill's reference updated for new node types or rule fields?
