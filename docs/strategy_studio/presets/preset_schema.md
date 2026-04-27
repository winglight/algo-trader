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
- `workflow.executionProfile.subscriptionTargets` must match the real source nodes.
- Presets must only produce draft or paper workflows; no live deployment defaults.
- Historical query and realtime subscription timeframes must match the preset's actual requested interval.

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
- `POST /strategy-studio/workflows/from-preset`: compatibility alias for workflow creation.
