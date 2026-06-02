# Strategy Studio Preset Schema

## Top-Level Shape

Preset files must be YAML documents with a top-level `preset` object.

```yaml
preset:
  id: guardrailed_signal
  version: 1.0.0
  name: Guardrailed Signal
  category: signal
  description: Demo preset for coded signal with quote/account guardrails.
  lifecycle:
    status: draft
    requires_review: true
    source: system
  source: system
  tags: [demo, guardrails, risk]
  parameters:
    fields: []
  workflow: {}
```

## Required Fields

- `preset.id`: unique identifier, `snake_case` or `kebab-case`.
- `preset.version`: semantic version string.
- `preset.name`: human-readable name.
- `preset.lifecycle.status`: initial value must be `draft`.
- `preset.lifecycle.requires_review`: agent-generated presets must be `true`.
- `preset.workflow`: valid `StrategyStudioWorkflowDefinition`.

## Workflow Rules

- `workflow.nodes[].type` must exist in `GET /strategy-studio/node-registry`.
- `workflow.edges[].fromPath` must always be explicit.
- When choosing `fromPath`, treat `GET /strategy-studio/node-registry` as source of truth:
  - use each source node's `outputContract.primaryFromPath` as the canonical default;
  - only use paths listed in `outputContract.compatibleFromPaths`;
  - when a target node exposes `inputContracts`, its `preferredFromPaths` must agree with the source path you choose.
- `workflow.executionProfile.subscriptionTargets` must match the real source nodes.
- Presets must only produce draft or paper workflows; no live deployment defaults.
- Historical query and realtime subscription timeframes must match the preset's actual requested interval.
- `workflow.runtimeSpecs` must include `riskSpec`, `eeSpec`, and `orderSpec`.
- SPEC V2 presets must set `workflow.runtimeSpecs.riskSpec.schemaVersion: risk.v2`.
- SPEC V2 presets must set `workflow.runtimeSpecs.eeSpec.schemaVersion: ee.v2`.
- `riskSpec.fallbackPolicy.whenStrategyRiskMissing` must be explicit. Use `reject_spec` for strategy-first risk or `use_legacy_asset_risk` only when the preset intentionally relies on reviewed legacy asset risk defaults.
- `workflow.simulationSpec` is reserved and should be present even when disabled.
- `eeSpec` must include either a full `strategyEESpec` or an explicit legacy fallback. It may omit `strategyEESpec` only when `legacyAssetEESpec` is present and `fallbackPolicy.whenStrategyEEMissing` explicitly equals `use_legacy_asset_ee`.
- Generated or revised presets must not leave Risk/EE fields for the UI, local services, or save-time validation to infer later.

## Canonical Edge Path Defaults

- `input.market_bars` / `source.market_bars`:
  Canonical `fromPath` is `$.data.bars`.
- `source.market_quote` / `source.option_chain` / `source.realtime_subscription` / `source.account_positions` / `content.news_fetch`:
  Canonical `fromPath` is `$.data`.
- `feature.indicator_pack` / `analysis.*` / `selector.*` / `decision.*` / `risk.*` / `execution.trade_signal_batch` / `strategy.trend_tracker` / `signal.trade_plan`:
  Canonical `fromPath` is `$`.
- Legacy `$.data` remains runtime-compatible for `decision_result` and `trade_signal_batch`, but new presets should prefer `$` so downstream nodes preserve envelope metadata such as `latestSignal`, `signals`, `summary`, and artifacts.

## Parameter Fields

`preset.parameters.fields[]` supports these common keys:

- `name`: stable parameter name used by template substitution.
- `label`: UI label.
- `component`: input component type such as `text`, `select`, `duration_input`.
- `default`: default value passed into `from-preset` or `install`.
- `options`: allowed values for select-like inputs.

## API Mapping

- `GET /strategy-studio/presets`: list preset summaries.
- `GET /strategy-studio/presets/{preset_id}`: returns normalized preset plus YAML text.
- `POST /strategy-studio/presets/validate`: validate YAML/JSON payload.
- `POST /strategy-studio/presets/import`: import a new preset payload.
- `PUT /strategy-studio/presets/{preset_id}`: replace an existing preset payload.
- `POST /strategy-studio/presets/{preset_id}/install`: create a workflow from a preset.
- `POST /strategy-studio/presets/{preset_id}/migrate-spec-v2`: preview or apply Risk/EE SPEC V2 migration.
- `POST /strategy-studio/workflows/from-preset`: compatibility alias for workflow creation.
- `GET /strategy-studio/spec-templates/risk`: list built-in Risk SPEC V2 rule templates.
- `GET /strategy-studio/spec-templates/ee`: list built-in Exit Engine SPEC V2 templates.
- `POST /strategy-studio/specs/validate-risk-ee`: validate only Risk/EE portions of a workflow or StrategySpec.
- `POST /strategy-studio/specs/preview-effective-runtime`: compute effective runtime specs from StrategySpec without calling local Risk/Simulation/EE services.
