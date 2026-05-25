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

## Review Checklist

- `preset.id` is stable and collision-free.
- `preset.description` explains trading intent clearly.
- `parameters.fields` covers all expected user inputs.
- `executionProfile.symbol`, `timeframe`, and `duration` are either explicit or parameterized.
- `subscriptionTargets` and source nodes stay aligned.
- Bars edges use `$.data.bars`; snapshot/content source edges use `$.data`; decision/trade-signal style edges prefer `$`.
- All node configs are JSON-serializable and compatible with the Strategy Studio sandbox.

## Example Validation Request

```json
{
  "contentType": "yaml",
  "content": "preset:\n  id: my_preset\n  version: 1.0.0\n  name: My Preset\n  lifecycle:\n    status: draft\n    requires_review: true\n  workflow:\n    workflowId: my_preset\n    name: My Preset\n    nodes: []\n    edges: []\n    executionProfile: {}\n    outputContract:\n      type: trade_signal_batch\n      publishable: true\n"
}
```
