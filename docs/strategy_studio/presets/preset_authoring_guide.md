# Strategy Studio Preset Authoring Guide

## Authoring Flow

1. Start from an existing preset in `data/strategy_studio/presets/`.
2. Keep the preset focused on one reusable workflow pattern.
3. Move user-tunable values into `preset.parameters.fields`.
4. Use `{{parameter_name}}` placeholders inside workflow config.
5. Validate with `POST /strategy-studio/presets/validate`.
6. Import with `POST /strategy-studio/presets/import`.

## Authoring Rules

- Do not hardcode live trading intent into presets.
- Do not depend on implicit edge paths or hidden defaults.
- Use node-registry contract metadata as the only authoritative explanation of node IO:
  - source node default path: `outputContract.primaryFromPath`
  - allowed source paths: `outputContract.compatibleFromPaths`
  - target expectations: `inputContracts`
- Do not aggregate lower timeframe candles inside the strategy if the workflow can subscribe to the target timeframe directly.
- Do not add fallback logic that changes business semantics without explicit approval.
- Keep `workflow.metadata` small and operationally meaningful.
- Every preset must declare a recommended risk mode in `workflow.runtimeSpecs.riskSpec`.
- Every preset must declare an EE template or strategy-level EE in `workflow.runtimeSpecs.eeSpec`.
- `riskSpec.schemaVersion` must be `risk.v2`; `eeSpec.schemaVersion` must be `ee.v2`.
- `riskSpec.fallbackPolicy.whenStrategyRiskMissing` must be present. Choose `reject_spec` for explicit V2 guardrails, or `use_legacy_asset_risk` only when legacy asset risk is the reviewed default.
- `eeSpec` must include `strategyEESpec`, or include `legacyAssetEESpec` with `fallbackPolicy.whenStrategyEEMissing: use_legacy_asset_ee`.
- `workflow.runtimeSpecs.orderSpec` must be present and must not enable live orders by default.
- Multi-timeframe EE rules, especially ATR rules, must use a timeframe that is directly subscribed by the workflow.
- Legacy asset EE compatibility is allowed only with explicit fallback policy and a clear description in the preset.

## Review Checklist

- `preset.id` is stable and collision-free.
- `preset.description` explains trading intent clearly.
- `parameters.fields` covers all expected user inputs.
- `executionProfile.symbol`, `timeframe`, and `duration` are either explicit or parameterized.
- `subscriptionTargets` and source nodes stay aligned.
- `runtimeSpecs.riskSpec` is not empty and has explicit fallback behavior.
- `runtimeSpecs.eeSpec` is not empty unless explicit legacy asset EE fallback is declared.
- Agent-created and agent-revised workflows include Risk/EE specs in the JSON itself; reviewers should not rely on save-time repair to create these sections.
- Profit-layer EE rules are monotonic and only tighten risk.
- `runtimeSpecs.orderSpec` disables live orders unless a human-reviewed deployment later overrides it.
- Bars edges use `$.data.bars`; snapshot/content source edges use `$.data`; decision/trade-signal style edges prefer `$`.
- All node configs are JSON-serializable and compatible with the Strategy Studio sandbox.

## Example Validation Request

```json
{
  "contentType": "yaml",
  "content": "preset:\n  id: my_preset\n  version: 1.0.0\n  name: My Preset\n  lifecycle:\n    status: draft\n    requires_review: true\n  workflow:\n    workflowId: my_preset\n    name: My Preset\n    nodes: []\n    edges: []\n    executionProfile: {}\n    outputContract:\n      type: trade_signal_batch\n      publishable: true\n"
}
```
