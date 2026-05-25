# AI Preset Generation Guide

## Intended Flow

The first-stage agent flow is:

1. Natural language strategy request
2. `StrategyIntent JSON`
3. Preset YAML generation
4. Preset validation/repair
5. Human review
6. Preset install into a draft workflow

## Guardrails

- Generated presets must set `preset.lifecycle.requires_review: true`.
- Generated presets must not default to live execution.
- Generated Python for coded nodes must stay inside the supported sandbox subset.
- Generated workflows must use real node types from the backend node registry.
- Multi-timeframe strategies must subscribe to each requested timeframe directly.

## Prompting Guidance

- Ask the model for structure first, prose second.
- Require explicit `symbol`, `timeframe`, `duration`, and output contract choices.
- Require explicit edges and `fromPath` values.
- Require the model to read `node_registry.json` contract metadata instead of guessing:
  - use source `outputContract.primaryFromPath` as the canonical edge path;
  - only use values in `outputContract.compatibleFromPaths`;
  - cross-check target `inputContracts` before emitting an edge.
- Require the model to explain any non-default risk or guardrail node.

## Repair Loop

If validation fails:

1. Keep the original intent unchanged.
2. Repair only the failing fields.
3. Re-run preset validation.
4. Stop if business meaning would change and hand off for human review.

## Human Review Focus

- Trading semantics match the request.
- No hidden fallback behaviour was introduced.
- Timeframe and subscription logic are correct.
- Risk controls are explicit and reviewable.
- The installed workflow remains draft-safe.
