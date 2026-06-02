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
- Generated workflows must include explicit `runtimeSpecs.riskSpec`, `runtimeSpecs.eeSpec`, and `runtimeSpecs.orderSpec`.
- `riskSpec.schemaVersion` must be `risk.v2`; `eeSpec.schemaVersion` must be `ee.v2`.
- `riskSpec.fallbackPolicy.whenStrategyRiskMissing` must be present in every generated or revised workflow. Use `use_legacy_asset_risk` only when the model is intentionally selecting legacy asset risk as the reviewed default.
- `eeSpec` must include a full `strategyEESpec`, or include `legacyAssetEESpec` plus `fallbackPolicy.whenStrategyEEMissing: use_legacy_asset_ee`.
- Do not rely on local Risk, Simulation, or Exit Engine APIs to fill design-time SPEC fields.
- Do not rely on the Workflow Designer save dialog to add missing Risk/EE specs after generation.
- Profit-layer exit rules may only tighten risk and must not widen an existing stop.
- If legacy asset EE compatibility is used, `fallbackPolicy.whenStrategyEEMissing` must explicitly be `use_legacy_asset_ee` and the reason must be listed in validation notes.

## Prompting Guidance

- Ask the model for structure first, prose second.
- Require explicit `symbol`, `timeframe`, `duration`, and output contract choices.
- Require explicit edges and `fromPath` values.
- Require an EE template selection and the full EE SPEC JSON.
- Require a risk mode selection and the full Risk SPEC JSON.
- For modify-preset and modify-workflow actions, preserve existing Risk/EE specs unless the user asks to change them; if they are missing, add explicit legacy defaults or minimal V2 defaults and mark `migrationDiff.requiresReview: true`.
- Require an Order SPEC JSON that does not enable live orders by default.
- Require `validationNotes` describing risk/EE/order completeness.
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

## Revision And Migration Output

`modify-preset` and `modify-workflow` agents must include a `migrationDiff` object when changing runtime rules:

```json
{
  "migrationDiff": {
    "changedPaths": ["workflow.runtimeSpecs.eeSpec"],
    "warnings": ["EE template changed; review stop and target distances."],
    "requiresReview": true
  }
}
```

When symbol or timeframe changes, the diff must mention risk/EE parameter impact and whether values were kept, scaled, or manually edited.

## Human Review Focus

- Trading semantics match the request.
- No hidden fallback behaviour was introduced.
- Timeframe and subscription logic are correct.
- Risk controls are explicit and reviewable.
- The installed workflow remains draft-safe.
