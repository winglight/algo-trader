# Strategy Studio Simulation Runner Design

## Status

This document defines the target design and current implementation status for the cloud Studio strategy-level Simulation Runner.

Important correction: the runner must not generate synthetic metrics to make a run look realistic. It must also not execute a Backtest task as a child task. Backtest and Simulation may share reusable code patterns, but a Simulation run has its own input loading, workflow replay, Risk/Exit Engine/Order processing, persistence, and report semantics.

This document has been updated with the confirmed execution model: the user creates one Simulation task, and that task internally executes the baseline, all enabled templates, and parameter candidates needed to produce one consolidated report.

Current status as of 2026-06-13: the end-to-end workflow is implemented for the current TrendTracker-focused path, including MariaDB persistence, one consolidated Simulation task, historical replay, Phase 1/2/3 stage execution, Risk replay for the common StrategySpec rule families available from replay inputs, broker/order validation and lifecycle diagnostics, Risk/EE/Order runtimeSpec candidate sweeps, guided no-code candidate builder UI, asset-level execution estimates through the shared deterministic model, automatic empirical calibration profile extraction from MariaDB orders/fills with order-type filtering, optional manual LLM analysis, recommendation-to-workflow draft application, local strategy-level runtime simulation records, and runtime gray rollout UI controls. It is not yet a complete general-purpose simulator for every possible StrategySpec: remaining work is higher-fidelity market microstructure such as full order-book queue priority and exchange-specific partial-fill modeling.

## Product Goal

The Strategy Studio Simulation Runner answers two related questions:

1. Historical strategy validation:
   Given a workflow/StrategySpec, symbol, timeframes, and historical window, replay real historical bars through the strategy and simulate how Risk, Exit Engine, and Order Spec would behave. The output is used to tune strategy, risk, EE, and order parameters.

2. Runtime decision support:
   During live or paper strategy execution, use the same simulation contracts to forecast risk, estimate execution outcomes, and recommend executable prices/plans before changing real order flow.

The current local `sim_service` is asset-level. It accepts a `trade_candidate` and returns expected loss/slippage/fill probability and a suggested execution plan. That service is useful for per-signal/per-position execution estimation and runtime decision support. It is not a strategy-level historical replay engine. The cloud Studio Simulation Runner must orchestrate many strategy events over a historical window and may call or embed the asset-level simulation model for each candidate event.

## Non-Goals

- Do not store simulation run state in filesystem JSON.
- Do not create a Backtest task and copy its result.
- Do not fabricate Risk pass rates, fill rates, slippage, confidence, or recommendations.
- Do not mark a stage completed unless the corresponding real processing ran.
- Do not hide missing requirements behind `skipped` unless the user explicitly configures the stage out of scope. Missing required engines should make the run fail or return a blocking validation error.

## Relationship To Backtest

Backtest and Simulation have different purposes.

Backtest:

- Evaluates trading performance and equity/trade metrics.
- Produces PnL, trades, drawdown, Sharpe-like metrics, and backtest reports.
- Can use execution simplifications appropriate for performance testing.

Simulation Runner:

- Evaluates behavior of StrategySpec layers: signal, Risk, Exit Engine, Order Spec, and simulation profile.
- Produces event-level diagnostics and recommended parameter changes.
- Must explain which layer changed an outcome and why.
- Must support runtime decision support using the same simulation contracts.

Allowed reuse:

- Historical market data provider APIs.
- Workflow lookup/version resolution.
- Workflow engine invocation.
- Shared pure utility functions when extracted into common modules.
- Existing Risk/EE/Order domain models and evaluators.
- Local `sim_service` asset-level model or API for candidate-level outcome estimation.

Forbidden reuse:

- Running a backtest job as the simulation execution path.
- Reading backtest artifacts as the primary simulation result.
- Treating backtest metrics as Risk/EE/Order simulation metrics.

## Data Flow

```text
create simulation request
validate workflow, version, symbol, timeframe, stages, simulation profile
persist queued run in MariaDB
build baseline scenario from the current workflow/StrategySpec/simulationSpec
expand requested template coverage into internal experiments
expand parameter sweep candidates into internal experiments
load historical bars for all workflow-required subscriptions
build replay clock from primary symbol/timeframe bars
for each internal experiment:
  for each replay bar:
    run workflow signal path using bars available at that timestamp
    normalize signal candidate events
    apply StrategySpec Risk policy
    apply Exit Engine arbitration for open positions and exits
    apply Order Spec to produce intended order plan
    call/apply asset-level simulation model for fill/slippage/loss/exec-plan estimates
    update simulated position/order state
    persist signal/risk/exit/order events
  aggregate experiment diagnostics
compare all experiments against the baseline scenario
build one consolidated report and recommendations
persist final report in MariaDB
publish progress/log updates
```

The replay clock must be deterministic. Every stage that needs historical data must consume the same loaded bars and timestamp sequence.

## Baseline And Comparison Model

Every Simulation run has exactly one baseline scenario:

```text
current workflow version
+ current StrategySpec
+ current simulationSpec when enabled
+ current Risk/EE/Order settings
+ selected symbol/timeframes/window
+ selected execution assumptions
```

The baseline is not a Backtest result and is not the historical average shown in previous reports. Backtest metrics such as "4 signals per day" can be used as target constraints, but the simulation baseline is the observed result of replaying the current strategy configuration through the Simulation Runner.

All final conclusions must be comparison-based:

- baseline vs each template experiment;
- baseline vs each parameter candidate;
- baseline vs configured target constraints;
- baseline Risk/EE/Order behavior vs changed Risk/EE/Order behavior;
- baseline execution estimate vs candidate execution estimate.

If a parameter has not been included in a sweep, the report must not claim that changing it has been verified. It can only recommend that the parameter be tested in the next experiment.

## Single Task, Multiple Internal Experiments

From the user's perspective, Simulation is one task:

- User clicks `Run Simulation` once.
- The create dialog configures strategy, window, target constraints, template coverage, and parameter sweep settings.
- Backend creates one `studio_simulation_runs` record.
- The runner internally expands the task into all required experiments.
- The user receives one final consolidated report.

The three template concepts are not separate user-facing tasks for the final design. They are internal coverage profiles:

- `signal_diagnostics`: signal stability, frequency, spacing, and multi-timeframe alignment.
- `execution_readiness`: EE, Order Spec, slippage, commission, and execution planning.
- `deployment_readiness`: combined readiness using signal + Risk + EE + Order results.

The consolidated report should include per-template sections, but the final verdict is batch-level and must be computed after comparing all enabled template experiments and parameter candidates.

Implementation implication:

- Existing multi-template UI behavior that creates several independent runs must be replaced.
- `templateIds` should be part of one create request.
- The run list should show one run with template coverage such as `all_templates` or `deployment_readiness, signal_diagnostics, execution_readiness`.
- Stage records may include `templateId`, `experimentId`, and `baseline/candidate` fields in their summaries/diagnostics.

## Data Inputs

Required inputs:

- `workflowId`
- `workflowVersion`
- `symbols`
- primary `timeframe`
- secondary `timeframes`
- `startTime` and `endTime`
- simulation template/profile
- initial cash
- quantity model
- commission model
- slippage/fill model
- whether to use workflow current `simulationSpec`
- parameter sweep candidates

Historical data requirements:

- Load bars using the strategy's actual requested timeframes, for example `5m`, `1h`, `1d`.
- Do not remap `5m` to `1m` and aggregate inside the strategy runner.
- Validate coverage before running:
  - primary timeframe has bars for the requested window;
  - every workflow-required subscription has sufficient bars;
  - secondary timeframe coverage spans the primary replay window within timeframe tolerance;
  - lookback requirements are satisfied or the run fails with a clear message.

## Stage Model

A simulation task executes all configured stages in order. Templates choose stage sets, but the runner must implement the real stage behavior rather than stage labels.

### Phase 1: Historical Signal Replay Foundation

Stages:

- `historical_data_load`
- `signal_replay`
- `signal_spacing_audit`
- `multi_timeframe_alignment`

Purpose:

- Load real bars.
- Replay workflow signal logic over historical bars.
- Produce actual signal events.
- Measure signal frequency, flip rate, repeat rate, spacing, and timeframe alignment.

Outputs:

- loaded bar counts and coverage per symbol/timeframe;
- workflow engine status per replay segment;
- actual signal events stored in MariaDB;
- signal metrics computed only from replayed events.

### Phase 2: StrategySpec Risk/EE/Order Simulation

Stages:

- `risk_policy_replay`
- `exit_engine_replay`
- `order_spec_replay`
- `asset_execution_simulation`
- `position_state_replay`

Purpose:

- For every signal candidate from Phase 1, apply the configured StrategySpec runtime layers:
  - Risk policy decides allow/degrade/block and records reasons.
  - Exit Engine evaluates open-position exit intents and arbitration.
  - Order Spec converts allowed intents into an order plan.
  - Asset-level simulation estimates loss/slippage/fill probability/recommended execution plan for each trade candidate.
  - Position/order state is updated in simulation only.

Required behavior:

- If Risk/EE/Order specs are missing but the selected template requires them, the run must fail validation before execution or mark the specific required config error in the run. It must not silently produce fake diagnostics.
- If a stage is intentionally disabled by template/profile, it can be `not_configured`.
- If an evaluator is not yet implemented, development is incomplete; do not release the stage as `completed`.

Outputs:

- risk events with decision, reasons, input signal, effective quantity/limits;
- exit events with EE layer decisions, selected exit intent, stop/take-profit updates;
- order events with order type, limit/stop price, quantity, time-in-force, routing/channel, commission estimate;
- asset simulation results with `p_loss`, `expected_slippage`, `fill_prob_30s`, `ev_pnl`, `exec_plan_id`, and suggested execution plan;
- position state timeline and rejected/degraded/filled/expired counts.

### Phase 3: Parameter Sweep And Optimization

Stages:

- `parameter_sweep`
- `counterfactual_replay`
- `candidate_ranking`
- `recommendation_generation`

Purpose:

- Test explicit candidate parameter patches against the same replay window.
- Compare baseline vs candidates across signal stability, Risk rejection, EE exit quality, order/execution cost, and target signal frequency.
- Produce recommended parameter changes.

Parameter sweep inputs:

- Candidates should be explicit when the user wants verified parameter comparisons.
- Each candidate contains an id, description, patch target, and patch payload.
- Supported patch targets:
  - workflow node config;
  - StrategySpec `riskSpec`;
  - StrategySpec `eeSpec`;
  - StrategySpec `orderSpec`;
  - simulation profile parameters.

Candidate ranking dimensions:

- signal count per trading day vs target;
- trend flip rate and repeat rate;
- Risk block/degrade ratio;
- EE exit quality and stop/take-profit behavior;
- expected slippage and fill probability;
- commission and total execution drag;
- regression constraints, for example no increase in max daily order count beyond configured threshold.

For known strategies such as TrendTracker 2.1 Pro, the runner may also generate a conservative default candidate set, but those generated candidates must be recorded in the request/report and clearly labeled as `system_generated`. Any recommendation based on those candidates is valid only for the tested candidate set.

## AI In Final Conclusions

The Simulation Runner must produce the factual report without AI:

- loaded data coverage;
- replayed signal events;
- Risk decisions;
- EE decisions;
- order plans;
- asset-level simulation estimates;
- baseline/candidate comparisons;
- deterministic pass/fail/watch verdict inputs.

AI may optionally be used after the structured report exists, but only as a narrative/reporting layer:

- summarize the structured findings in natural language;
- explain tradeoffs between candidate results;
- propose next experiment candidates for parameters that were not selected;
- make the report easier to read.

AI must not invent untested parameter performance. If AI suggests a parameter outside the selected sweep, that output must be labeled as `next_experiment_recommendation`, not as a verified optimization result.

## Local Asset-Level Simulation Usage

The existing `src/sim_service` provides an asset-level estimate from a `trade_candidate`:

- input: `correlation_id`, optional `decision_trace_id`, timeout/budget/model versions, `trade_candidate`, and `payoff_spec`;
- output: `ev_pnl`, `p_loss`, `var_95`, `es_95`, `expected_slippage`, `fill_prob_30s`, and suggested execution plan;
- persistence: `sim_runs`, detailed run records, and `exec_plans`;
- runtime purpose: estimate a specific candidate order/exit before real execution.

Strategy Studio Simulation Runner should use this model in two ways:

1. Historical replay:
   Convert every allowed/degraded signal or exit intent into a `trade_candidate`, invoke the asset-level simulation model, and attach the result to the simulated order event.

2. Runtime strategy execution:
   When a live/paper signal is about to pass through Risk/EE/Order, call asset-level simulation with current market/position context. Use its `p_loss`, `fill_prob_30s`, `expected_slippage`, and suggested execution plan to:
   - recommend limit/stop/marketable prices;
   - choose urgency and slice count;
   - add audit fields `decision_trace_id`, `sim_run_id`, and `exec_plan_id`;
   - optionally degrade or block an order if configured Risk policy requires simulation thresholds.

Near-term limitation:

- The current asset-level model is deterministic and simple. It is acceptable as an initial candidate-level execution estimator only if the report labels the model version and diagnostics honestly.

Future improvements:

- Replace static formulas with empirical fill/slippage distributions from actual orders.
- Include market regime, spread, volatility, order book depth, time of day, and latency.
- Calibrate `p_loss`, VaR/ES, and fill probability per symbol/session.
- Cache repeated candidate estimates by model version and market state hash.
- Add async batch simulation for historical replay so thousands of candidate events do not block the runner.

## Persistence

All Strategy Studio Simulation data must be stored in MariaDB.

Tables:

- `studio_simulation_runs`: run metadata, workflow, version, status, requested window.
- `studio_simulation_logs`: progress and execution logs.
- `studio_simulation_stages`: stage summary and diagnostics.
- `studio_simulation_reports`: final report.
- `studio_simulation_signal_events`: actual replayed signal events.
- `studio_simulation_risk_events`: Risk policy decisions.
- `studio_simulation_exit_events`: EE decisions and selected exits.
- `studio_simulation_order_events`: order plan and asset simulation results.
- `studio_simulation_ai_evaluations`: optional manual LLM evaluation outputs for completed simulation reports.
- `sim_runs`, `sim_results`, `exec_plans`: asset-level execution estimates produced by the shared local simulation model for each simulated order candidate.
- `strategy_runtime_simulation_runs`: local runtime strategy-level pre-order simulation decisions, including blocked decisions that never create Orders rows.
- Optional future table: `studio_simulation_position_snapshots`.

MariaDB init SQL boundaries must be maintained:

- `data/algo_trader.sql`: local Runtime schema.
- `cloud/data/cloud_platform.sql`: cloud platform schema.

Complex diagnostics may be stored as JSON text columns inside MariaDB, but there must be no filesystem JSON persistence for simulation runs.

## API

Required endpoints:

```text
GET    /strategy-studio/simulations/runs
POST   /strategy-studio/simulations/runs
POST   /strategy-studio/simulations/runs/delete
GET    /strategy-studio/simulations/runs/{run_id}
DELETE /strategy-studio/simulations/runs/{run_id}
POST   /strategy-studio/simulations/runs/{run_id}/cancel
POST   /strategy-studio/simulations/runs/{run_id}/rerun
GET    /strategy-studio/simulations/runs/{run_id}/stream
GET    /strategy-studio/simulations/runs/{run_id}/logs
GET    /strategy-studio/simulations/runs/{run_id}/stages
GET    /strategy-studio/simulations/runs/{run_id}/signals
GET    /strategy-studio/simulations/runs/{run_id}/risk-events
GET    /strategy-studio/simulations/runs/{run_id}/exit-events
GET    /strategy-studio/simulations/runs/{run_id}/order-events
GET    /strategy-studio/simulations/runs/{run_id}/report
GET    /strategy-studio/simulations/runs/{run_id}/report/summary
GET    /strategy-studio/simulations/runs/{run_id}/recommendation-patch
GET    /strategy-studio/simulations/runs/{run_id}/ai-evaluation
POST   /strategy-studio/simulations/runs/{run_id}/ai-evaluation
GET    /strategies/runtime-simulations
GET    /sim/strategy-runtime/runs
```

Create run response should return a queued run immediately. Progress must be pushed from backend by SSE/WebSocket-style update, not frontend polling.

Runtime API boundary:

- `/strategy-studio/simulations/*` is the cloud Studio historical StrategySpec Simulation Runner.
- `/sim/*` without `/strategy-runtime` remains the local asset-level simulation workflow context backed by `sim_service`.
- `/sim/strategy-runtime/runs` is local strategy-level runtime simulation records. It reads `strategy_runtime_simulation_runs` through Strategy service and does not silently substitute Orders traces.

## Studio UI

Workflow Designer:

- Replace separate `Run workflow`, `Backtest`, and `Run simulation` buttons with one `RUN` dropdown.
- `Run Simulation` opens the simulation create dialog for the selected workflow.

Create Simulation dialog:

- Show workflow name and version.
- Use IBKR commission as the default model when matching Backtest defaults.
- Template coverage selector supports multiple templates, but selected templates create one consolidated Simulation run.
- The dialog must explain exactly what will run:
  - data window and symbols;
  - selected stages;
  - whether current `simulationSpec` will be used;
  - Risk/EE/Order specs that will be simulated;
  - parameter sweep candidates;
  - report conclusions that will be generated;
  - whether final narrative is deterministic only or includes optional AI-generated interpretation.
- Template tooltips must explain purpose, required specs, and report focus.

Simulations page:

- Compact list layout aligned with Backtests page.
- Multi-select and delete.
- No horizontal scroll in normal desktop layout.
- Details show stages, signal/risk/exit/order events, logs, and report.
- Reports must distinguish:
  - observed historical replay metrics;
  - Risk/EE/Order simulated decisions;
  - asset-level simulation estimates;
  - unsupported/missing configuration errors.

## Report Requirements

Final report:

- verdict: `ready`, `watch`, or `not_ready`;
- confidence score based on actual completed diagnostics, not synthetic jitter;
- workflow name and version;
- symbol/timeframe/window and data coverage;
- stage summaries;
- signal diagnostics;
- Risk diagnostics;
- Exit Engine diagnostics;
- Order diagnostics;
- parameter sweep comparison;
- recommendations with scope, priority, reason, and proposed config patch.

The final report must have two levels:

- `experimentResults`: baseline, each template experiment, and each parameter candidate result.
- `consolidatedConclusion`: one verdict and recommendation set for the user-facing Simulation task.

The consolidated conclusion should be stricter than any individual template. For example, if execution readiness is acceptable but signal diagnostics show unstable trend classification and excessive signal frequency, the final verdict should not be `ready`.

TrendTracker 2.1 Pro diagnostics:

- actual signal count;
- average signals per trading day;
- target signals per trading day;
- excess signal ratio;
- BUY/SELL flip rate;
- same-direction repeat rate;
- signal spacing distribution;
- ADX bucket distribution;
- slope-threshold boundary events;
- multi-timeframe alignment rate;
- repeated same-direction entry pressure;
- comparison against current Risk/EE/Order parameter constraints.

Risk diagnostics:

- allowed/degraded/blocked counts;
- block/degrade reasons;
- effective quantity changes;
- position/risk cap hits;
- simulation threshold hits such as `p_loss` or expected slippage limits.

Exit Engine diagnostics:

- exit intents generated;
- selected exit layer;
- stop-loss/take-profit updates;
- time-in-position behavior;
- simulated exit outcome by market regime.

Order diagnostics:

- order type distribution;
- limit/stop/market offset recommendations;
- estimated fill probability;
- expected slippage;
- commission;
- rejected/expired/degraded order counts;
- suggested execution plan quality.

## Implementation Plan After Approval

### Step 1: Replace Prototype Runner Contract

- Remove synthetic metric generation.
- Rename misleading stages such as `baseline_backtest_import` to simulation-native stages.
- Add validation that blocks required Risk/EE/Order stages if required specs or evaluators are missing.
- Add repository methods and API endpoints for signal/risk/exit/order event reads.
- Change create-run semantics from one run per template to one consolidated run with `templateIds`.
- Persist baseline/candidate/template identifiers in stage summaries and event payloads.

### Step 2: Historical Replay Engine

- Load bars for all required workflow subscriptions.
- Validate coverage and lookback.
- Build replay clock from primary bars.
- Run workflow engine in simulation replay mode.
- Persist actual signal events.
- Compute signal diagnostics from stored events.

### Step 3: Risk/EE/Order Replay

- Convert signal events into runtime candidate intents.
- Apply Risk policy using existing Risk/StrategySpec evaluators.
- Apply Exit Engine using existing EE evaluator and simulated position state.
- Apply Order Spec to produce order plans and recommended prices.
- Persist risk, exit, and order events.

### Step 4: Asset-Level Simulation Integration

- Convert each allowed/degraded order candidate into `SimEstimateRequest`.
- Invoke the local asset-level simulation model or service.
- Attach returned `sim_run_id`, `exec_plan_id`, summary, diagnostics, and suggested execution plan to order events.
- Add runtime support path for live/paper strategy decisions.

### Step 5: Parameter Sweep

- Add explicit parameter candidate UI/API model.
- Replay baseline and candidates through the same pipeline.
- Rank candidates by configured objectives.
- Generate recommended patches.
- Mark recommendations for untested parameters as next-experiment suggestions, not verified conclusions.

### Step 6: UI And Validation

- Update create dialog to expose required simulation settings and candidate patches.
- Update report UI for real event-backed diagnostics.
- Add backend tests for validation, replay, event persistence, and report generation.
- Add frontend build and focused interaction verification.
- Run an end-to-end simulation on `TrendTracker 2.1 Pro` with `MNQ`, `5m/1h/1d`, and verify that output values differ because they came from actual replay events and configured template goals, not generated jitter.

## Confirmed Decisions

- Baseline is the current selected workflow/StrategySpec/simulationSpec/Risk/EE/Order configuration over the selected symbol/timeframe/window.
- User creates one Simulation task; backend runs all enabled template coverage and parameter candidates internally.
- Final output is one consolidated report, with per-template and per-candidate sections underneath.
- Deterministic runner output is authoritative. AI may only summarize and propose next experiments.
- Untested parameter suggestions must not be represented as verified conclusions.

## Confirmed Runtime Decisions

1. The local Simulation calculation/model layer should be extracted into a shared library and reused by both local runtime services and cloud Studio. The cloud Studio runner should not depend on HTTP/service-discovery calls for every historical replay event when the same deterministic model can be invoked in-process from the shared library.

2. Runtime strategy execution should support configurable enforcement. The initial mode can run in advisory/shadow mode, but after validation the same simulation policy must be configurable to block or degrade orders. This requires rollout/gray-control settings such as mode, allowlists, rollout percentage, and decision thresholds, not a hard-coded advisory-only behavior.

## Requirement Verification Matrix

| Requirement | Current status | Code evidence | Notes / remaining gap |
| --- | --- | --- | --- |
| Merge Workflow Designer `Run workflow`, `Backtest`, and `Run simulation` into one `RUN` dropdown | Implemented | `cloud/frontend-studio/src/pages/StudioWorkbenchPage.tsx` renders one `RUN` details menu with `Run Workflow`, `Run Backtest`, and `Run Simulation` actions | UI is a native details dropdown, not separate top-level buttons. |
| Create a dedicated Studio Simulations page with create dialog, task list, status, stages, logs, report | Implemented | `cloud/frontend-studio/src/pages/StudioSimulationsPage.tsx`; `cloud/backend/src/strategy_studio_service/simulation_api.py` | Page supports compact list, details, stage table, report, logs, rerun/cancel. |
| Store Simulation data in MariaDB, not filesystem JSON | Implemented for simulation runs | `cloud/backend/src/strategy_studio_service/simulation_repository.py`; `data/algo_trader.sql`; `cloud/data/cloud_platform.sql` | JSON is only used as JSON text inside MariaDB columns. |
| Show workflow name and version in create dialog, list, and report | Implemented | `StudioSimulationsPage.tsx`; `StudioSimulationRunSummary.workflowVersion`; report `workflow.workflowVersion` | Create dialog disables the workflow field when opened from Designer and displays `name · Vn`. |
| Commission should default to IBKR model, not `None` | Implemented | `StudioSimulationsPage.tsx` default `IBKR_DEFAULT`; `StudioSimulationExecutionConfig.commission_model` default `IBKR_DEFAULT` | Backend default was corrected to match UI and Backtest expectation. |
| Create dialog must explain simulation settings, phases, source of `simulationSpec`, objective, and report output | Implemented | `StudioSimulationsPage.tsx` `simulationPlanDescription`, template/phase tooltips | Dialog states one run, selected templates/phases, parameter mode, `simulationSpec` source, execution assumptions, objective, and conclusion type. |
| Template selector must be multi-select and create one task, not multiple independent tasks | Implemented | `templateIds` in `StudioSimulationTemplateConfig`; `StudioSimulationRunner.create_run`; `StudioSimulationsPage.submit` | Backend normalizes selected templates into one run with `templateId=all_templates` when multiple are selected. |
| Task must run all phases, including Phase 2 and Phase 3, when configured | Implemented for selected stages | `StudioSimulationRunner._run_locked`, `_save_template_stages`, `_save_parameter_stage` | Phase 3 is `completed` when candidates exist and `not_configured` when no candidates are configured. |
| Do not fabricate metrics or use Backtest child tasks | Implemented for current path | `StudioSimulationRunner` loads bars and replays workflow itself; `simulation_model.py` is deterministic and labeled | Current TrendTracker direct replay is implemented as a first pass and still needs calibration against full runtime semantics. |
| Historical replay should use real bars and strategy-requested timeframes | Implemented | `_stage_load_market_data`, `_derive_bar_subscriptions`, `HistoricalDataProvider` | Missing data fails the run; there is no timeframe remap fallback. |
| Phase 1 signal replay should produce actual signal diagnostics | Implemented for current TrendTracker path | `_run_workflow_replay`, `_compute_strategy_replay_signals`, `_signal_metrics` | Generic workflow outputs that only expose latest signal wrappers use direct replay for TrendTracker-style rules. |
| Phase 2 should simulate Risk / EE / Order / asset execution rather than mark fake completed stages | Implemented for current replay inputs | `_build_risk_events`, `_evaluate_risk_spec_for_signal`, `_build_exit_events`, `_build_order_events`, `_asset_level_estimate` | EE uses shared evaluator when `eeSpec` exists. OrderSpec entry pricing and asset estimates are implemented. Risk replay evaluates common pre-entry/order/position/account families when the required replay inputs exist; missing account/history inputs are explicitly reported as rule-level `not_evaluated`. Remaining gap is full broker reject/venue simulation. |
| Phase 3 should run parameter sweeps and compare against baseline | Implemented for explicit candidates and generated TrendTracker/Risk/EE/Order candidates | `_parameter_candidates`, `_system_generated_candidates`, `_system_generated_runtime_spec_candidates`, `_compare_experiment` | Remaining improvements are richer UI builders and per-parameter visualization, not the backend replay capability. |
| Final report conclusions and recommendations must be comparison-based | Implemented for baseline/candidate comparisons | `_build_report`, `_executive_summary`, `_recommendations` | Untested parameter suggestions are labeled as next experiments, not verified conclusions. |
| Manual LLM analysis after run completion | Implemented | `simulation_evaluation_service.py`; `simulation_api.py` `GET/POST ai-evaluation`; `StudioSimulationsPage` `Analyze with LLM` | Requires a configured/reachable LLM provider. Provider failures are persisted as failed evaluations. |
| Apply simulation recommendation to workflow draft, jump to Designer, require manual Save Workflow | Implemented | `StudioSimulationRunner.build_recommendation_patch`; `StudioWorkbenchPage.handleApplySimulationRecommendationPatch` | Only verified improving candidates produce `applicable=true`; otherwise Apply is disabled. |
| Local runtime strategy simulation should use workflow `simulationSpec` for pre-order prediction and price guidance | Implemented for current threshold model | `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_runtime_simulation.py`; `src/strategy/orders_client.py`; `src/strategy/resources.py` | Supports `shadow`, `advisory`, `block`, `degrade`, and thresholds `maxPLoss`, `minFillProbability`, `maxExpectedSlippage`. |
| Local runtime strategy simulation records/logs must be visible and clearly separate from asset-level simulation | Implemented | `strategy_runtime_simulation_runs`; `GET /strategies/runtime-simulations`; `GET /sim/strategy-runtime/runs`; main app `/exit-engine?tab=sim-runs` | Strategy-level records are durable even for blocked decisions with no order row. |
| Shared simulation model should be common code used by Studio and local `sim_service` | Implemented | `packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py`; `src/sim_service/service.py`; `cloud/backend/src/strategy_studio_service/simulation_runner.py` | The model is deterministic/simple and explicitly documented as an initial estimator. |
| Multi-select and delete in Simulations list | Implemented | `StudioSimulationsPage.deleteSelected`; `POST /strategy-studio/simulations/runs/delete` | Uses backend bulk delete endpoint. |
| Delete endpoint must not return Method Not Allowed | Implemented | `DELETE /strategy-studio/simulations/runs/{run_id}` and `POST /strategy-studio/simulations/runs/delete` | Previous 405 issue addressed by adding the correct endpoints. |

## Current Progress

- Replaced the prior multi-run template behavior with one consolidated Simulation run model.
- Added `templateIds` to the create request so selected template coverage is part of one run.
- Updated Studio UI submit behavior: selecting multiple templates now creates one run instead of multiple independent runs.
- Removed synthetic/hash/jitter metric generation from the Strategy Studio Simulation Runner.
- Added MariaDB event write/read methods for signal, risk, exit, and order events.
- Added API endpoints for `/signals`, `/risk-events`, `/exit-events`, and `/order-events`.
- Runner now loads real historical bars from `HistoricalDataProvider`.
- Runner now executes workflow replay and has direct historical replay support for TrendTracker-style `decision.signal_rule_engine` workflows when workflow output only exposes latest signal wrappers.
- TrendTracker 2.1 Pro direct replay currently evaluates HMA/price/ADX/RSI/volume rule conditions from real bars and attaches a simulated trend-guardrail `preEntryRisk` decision.
- Downstream EE/Order/asset simulation now consumes only Risk-allowed signals; blocked signals remain in signal/risk diagnostics but no longer create order candidates.
- Exit Engine replay now calls the shared `evaluate_ee` evaluator when an `eeSpec` is available and records per-bar EE decisions for simulated open positions.
- Runner now builds one consolidated report with baseline metrics, candidate comparison slots, Risk coverage, order asset simulation diagnostics, and recommendation types.
- Asset-level order estimates are now produced through the database-backed local `SimulationService.estimate` path. Order events include `simRunId` and `execPlanId`, and the service persists corresponding rows in `sim_runs`, `sim_results`, and `exec_plans`.
- Order Spec replay now fails explicitly when `runtimeSpecs.orderSpec.enabled=false`; when enabled it applies `defaults.orderType`, `defaults.timeInForce`, `defaults.allowLiveOrders`, `defaults.requiresHumanReview`, `mode/orderMode/orderModes`, `channel`, `riskGuards.maxSlippageTicks`, and `riskGuards.rejectIfStaleQuoteSeconds` into order events and the asset-level simulation request payload.
- Order Spec replay now emits `orderPricing` for entry order pricing decisions:
  - no explicit `entry` section with market order -> `entryMode=MARKET`, no `limitPrice`, effective entry is the historical signal price;
  - `entry.limitFormula=last` -> limit price uses the historical signal price proxy;
  - `entry.limitFormula=bid_ask_mid` or `best_bid_or_offer` requires bid/ask fields on the signal;
  - when bid/ask fields are unavailable, `entry.fallback=REPRICE_ONCE` falls back to the historical signal price and marks `fallbackApplied=true`;
  - when bid/ask fields are unavailable and fallback rejects, the order event is stored as `rejected_by_order_spec` and asset-level simulation is not called.
- The create dialog now exposes parameter candidate mode: auto-generated candidates, custom JSON candidates, or disabled sweep.
- The backend request schema now validates custom `parameterSweep.candidates` structure. Candidates must be an array of objects; `id` cannot be blank; `nodeOverrides` must be an object keyed by nonblank workflow node id; each override patch must be an object.

Current remaining gaps:

- Risk evaluator integration now covers the common replay-evaluable `runtimeSpecs.riskSpec` families in the Studio runner: `daily_trade_limit`, `time_window_gate`, `market_data_freshness_gate`, `regime_filter_gate`, `entry_location_gate`, `max_order_quantity`, `max_notional`, `max_risk_per_trade`, `duplicate_order_guard`, `cooldown_after_order`, `max_open_positions`, `max_symbol_position`, `max_strategy_exposure`, `reduce_on_risk_score`, `daily_max_loss`, and strict unsupported-rule rejection. Degraded decisions propagate effective quantity into downstream Order/asset simulation. Rules whose required inputs are not present in historical replay, such as account drawdown or event blackout context, are reported as rule-level `not_evaluated` rather than fabricated.
- Broker/order replay now applies entry pricing decisions, core order fields, quote freshness validation when quote timestamps exist, live-order permission checks, TIF/order-type/quantity validation, route/venue allowlist checks, attached stop-loss/take-profit bracket planning, lifecycle diagnostics (`created`, `submitted`, `rejected`), and quote-driven fillability status when bid/ask/limit inputs exist. Remaining broker work is higher-fidelity venue microstructure such as partial fills, queue priority, and exchange-specific rejects from full order-book replay.
- The shared asset-level simulation model is deterministic by default and now accepts empirical calibration profiles built from real order/fill samples. Profiles below the configured minimum sample count are ignored and reported as uncalibrated. `sim_service` automatically attempts to extract a profile from MariaDB `orders`/`order_fills`; if there are not enough real samples, diagnostics remain uncalibrated instead of fabricating empirical confidence.
- Parameter sweep execution supports explicit candidates, system-generated TrendTracker node candidates, system-generated runtimeSpec candidates for Risk, EE, and Order, custom JSON candidates, and a guided no-code candidate builder in the create dialog. Remaining UX enhancement is richer grouped result visualization, not candidate generation.
- AI evaluation can be manually triggered from the simulation report and is persisted in MariaDB, but a final `evaluated` state depends on a reachable/configured LLM provider. Provider failures are recorded as failed evaluations with `llmLogId` and error text.
- Recommendation-to-workflow application exists for verified parameter candidates and can now return both `nodeOverrides` and `runtimeSpecOverrides`. If no candidate improves the baseline, the patch API returns `applicable=false` and the UI disables Apply.
- Runtime strategy-level simulation is wired into the local strategy order executor and persisted in `strategy_runtime_simulation_runs`. The local Simulation workflow context Feature Flags tab now exposes symbol/strategy/template allowlists, rollout percentage, runtime enforcement mode, thresholds, degrade action settings, and shadow-to-advisory-to-degrade/block promotion guidance.

Remaining work modules, grouped for implementation:

1. Risk replay coverage module: completed for current replay inputs.
   Studio runner Risk replay now covers common pre-entry, order, position, and account rule families available from historical signal/replay state. Unsupported or input-missing rules are explicitly surfaced as unsupported or rule-level `not_evaluated`; they are not converted into synthetic pass/fail metrics.

2. Order/broker simulation module: completed for current replay inputs.
   Order replay now includes broker validation, live permission checks, quote freshness checks, route/venue constraints, attached stop-loss/take-profit plans, lifecycle diagnostics, and quote-driven fillability status when bid/ask/limit inputs exist. Remaining future work is full order-book queue and exchange-specific partial-fill modeling.

3. Parameter candidate builder module: completed.
   Backend candidates support explicit and system-generated patches for workflow node config plus `runtimeSpecs.riskSpec`, `runtimeSpecs.eeSpec`, and `runtimeSpecs.orderSpec`. Studio create dialog now includes a Guided builder that generates Risk daily-limit, Risk entry-location, Order slippage, and EE hard-stop candidates without requiring JSON editing.

4. Asset model calibration module: completed for current order/fill data.
   Shared model supports empirical calibration profiles generated from real order/fill samples, refuses insufficient sample profiles, and `sim_service` automatically attempts MariaDB `orders`/`order_fills` extraction scoped by symbol, strategy, and order type. Remaining enhancements are richer regime/session/order-book calibration dimensions.

5. Runtime gray rollout UI module: completed.
   The local Simulation workflow context Feature Flags tab exposes allowlists, rollout percentage, runtime simulation enforcement mode, thresholds, degrade settings, and promotion path controls.
- When `parameterSweep.enabled` is true and no explicit candidates are supplied, TrendTracker-style workflows now receive system-generated conservative candidates:
  - stricter TrendTracker signal score;
  - stricter trend guardrail ADX;
  - combined stricter signal score plus guardrail ADX.
- Candidate patches are deep-merged into node config so partial overrides do not erase unrelated node settings.
- TrendTracker direct replay is implemented as a first pass and needs calibration against the strategy node's full runtime semantics before relying on it for final production conclusions.
- Event persistence now batches signal/risk/exit/order event writes per experiment into one repository transaction per event type. This reduces the previous row-by-row commit overhead before larger windows or candidate sweeps.

## Verification Results

- `python3 -m py_compile cloud/backend/src/strategy_studio_service/simulation_schemas.py cloud/backend/src/strategy_studio_service/simulation_repository.py cloud/backend/src/strategy_studio_service/simulation_runner.py cloud/backend/src/strategy_studio_service/simulation_api.py`: passed.
- `npm run build` in `frontend-studio`: passed; Vite still reports the existing large chunk warning.
- Restarted `algo-trader-strategy-studio`.
- Created consolidated run `ssim_24e07ca81565` for `TrendTracker 2.1 Pro` / `MNQ` / `5m, 1h, 1d`. It loaded real bars (`5m=12181`, `1h=1010`, `1d=52`) and completed in about 84 seconds. This run exposed a bug: order/asset simulation was being generated for blocked signals.
- Fixed the blocked-signal bug and re-ran consolidated run `ssim_f15bfeb77228`.
- `ssim_f15bfeb77228` completed with verdict `not_ready`, confidence `0.55`, using real replay data:
  - signal replay: `444` signals, `7.2787` per day versus target `4.0`;
  - trend flip rate: `1.0`;
  - Risk replay: `444` evaluated, `81` allowed, `363` blocked, coverage `1.0`;
  - Order/asset simulation: `81` order candidates, matching the Risk-allowed count;
  - `parameter_sweep` is now reported as `not_configured` when no explicit candidates are supplied.
- Sample event endpoint checks passed:
  - `/signals` contains historical bar timestamps, including blocked early signals;
  - `/risk-events` contains block/allow reasons from replayed trend guardrails;
  - `/order-events` begins at Risk-allowed signals and contains `preEntryRisk.decision=allow`;
  - `/exit-events` contains shared `evaluate_ee` decisions for simulated open positions.
- Delete endpoint check passed: `DELETE /strategy-studio/simulations/runs/ssim_24e07ca81565` returned 204, and subsequent read returned 404.
- Added in-process local `SimulationService.estimate` integration and verified run `ssim_d323ddea542b`:
  - run completed with verdict `not_ready`, confidence `0.55`;
  - signal replay: `446` signals, `7.3115` per day versus target `4.0`;
  - Risk replay: `446` evaluated, `81` allowed, `365` blocked;
  - order/asset simulation: `81` order candidates, matching the Risk-allowed count;
  - sample order events include `assetSimulation.simRunId` and `assetSimulation.execPlanId`;
  - MariaDB verification confirmed `81` rows in `sim_runs` and `81` rows in `exec_plans` for the simulation run correlation id.
- Added Order Spec field propagation into asset simulation payloads and verified run `ssim_e60a518291aa`:
  - first attempt `ssim_22dc69ac20d9` failed because `execution.slippageTicks` is a list and the new guard default incorrectly treated it as a scalar;
  - fixed list handling by deriving the default guard from the maximum configured slippage tick value;
  - `ssim_e60a518291aa` completed with verdict `not_ready`, confidence `0.55`;
  - report metrics: `446` replayed signals, `81` Risk-allowed order candidates, `365` Risk-blocked signals, `4630` EE events;
  - sample order event includes `orderMode=PAPER_OR_RESEARCH_ONLY`, `channel=paper`, `orderGuard.maxSlippageTicks=2.0`, `commissionModel=IBKR_DEFAULT`, `assetSimulation.simRunId`, and `assetSimulation.execPlanId`;
  - current saved workflow `orderSpec` did not include `riskGuards`, so the guard default came from the execution slippage sweep. A saved workflow-level `riskGuards.maxSlippageTicks` will override this default.
- Added unit tests for the newly hardened backend paths:
  - OrderSpec guard fields are passed into order events and asset-level `SimEstimateRequest`;
  - list-valued `execution.slippageTicks` defaults to the maximum configured tick value;
  - disabled OrderSpec fails instead of silently simulating orders;
  - valid custom parameter candidates are accepted;
  - invalid candidate shapes are rejected by backend schema validation.
- `conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py`: passed, `11` tests.
- Restarted `algo-trader-strategy-studio` after schema changes and verified the HTTP API rejects invalid custom candidates:
  - `POST /strategy-studio/simulations/runs` with `parameterSweep.candidates[0].nodeOverrides.star_filtered_signal="not-object"` returned `422 Unprocessable Entity`;
  - error message identifies `parameterSweep.candidates[0].nodeOverrides.star_filtered_signal must be an object`;
  - no simulation task is created for the invalid request.
- Added OrderSpec entry pricing decisions and expanded runner tests:
  - direct-limit `last` pricing produces `orderPricing.limitPrice` and passes `limit_price` / `pricing_policy` into `SimEstimateRequest`;
  - unpriced bid/ask formulas with rejecting fallback create `rejected_by_order_spec` events and do not call asset-level simulation;
  - `REPRICE_ONCE` falls back to the historical signal price and still calls asset-level simulation;
  - no explicit `entry` section with a market order is reported as `entryMode=MARKET`, not as an implicit direct limit.
- `conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py`: passed, `13` tests.
- Verified real run `ssim_ac4add6bc40b` after restarting `algo-trader-strategy-studio`:
  - completed with verdict `not_ready`, confidence `0.55`;
  - report metrics: `446` signals, `81` Risk-allowed order candidates, `365` Risk-blocked signals;
  - order diagnostics include `orderEvents=81`, `simulatedOrderEvents=81`, `rejectedOrderEvents=0`;
  - sample order event includes `orderPricing.entryMode=MARKET`, `limitPrice=null`, `effectiveEntryPrice=27536.75`, and `pricingSource=historical_signal_price`.
- Added system-generated parameter candidates and verified run `ssim_a7110c647a91`:
  - run completed with verdict `not_ready`, confidence `0.55`;
  - baseline replay: `446` signals, `7.3115` per day versus target `4.0`;
  - generated candidates: `system_stricter_signal_score`, `system_stricter_trend_guardrail_adx`, `system_strict_signal_and_guardrail`;
  - `parameter_sweep` status is `completed` with `candidateCount=3`;
  - report now includes candidate-level `signalCount`, `avgSignalsPerDay`, `trendFlipRate`, `riskAllowed`, `riskBlocked`, and `orderEvents`;
  - report correctly states that no configured candidate improved the signal-frequency target versus baseline;
  - MariaDB verification confirmed `studio_simulation_signal_events=894`, `studio_simulation_order_events=133`, `sim_runs=133`, and `exec_plans=133` for the single Strategy Studio simulation run.
- Updated Studio Simulations UI:
  - create dialog now describes automatic system-generated candidates when Phase 3 / parameter sweep is enabled;
  - create dialog now supports parameter candidate mode selection: auto-generated, custom JSON, or disabled;
  - custom JSON mode exposes a candidates array editor that sends explicit `nodeOverrides` candidates to the backend;
  - phase/stage labels now use simulation-native stage names such as `historical_data_load`, `signal_replay`, `risk_policy_replay`, and `parameter_sweep`;
  - report detail now renders a Candidate Comparison table with candidate signal frequency, risk allow/block counts, order counts, and deltas.
- Browser QA on `http://127.0.0.1:5174/simulations` passed for the target flow:
  - page loaded and selected completed run `ssim_a7110c647a91`;
  - Candidate Comparison heading, strict-score candidate label, and no-improvement conclusion were present in the rendered DOM;
  - New Simulation modal opened and included the automatic candidate explanation;
  - switching Parameter candidates from auto-generated to custom JSON showed the candidate editor, nodeOverrides hint, and custom run-plan text;
  - existing unrelated React Flow container-size warnings were still present in console logs.
- Validation still confirms that workflow final output can surface only latest signal wrappers. The runner avoids treating those as historical replay when they do not align to bar timestamps, but direct replay calibration remains necessary.
- Added simulation AI evaluation persistence and API:
  - `studio_simulation_ai_evaluations` is created by the Strategy Studio service and included in `cloud/data/cloud_platform.sql`;
  - `GET /strategy-studio/simulations/runs/{run_id}/ai-evaluation` returns the latest stored evaluation;
  - `POST /strategy-studio/simulations/runs/{run_id}/ai-evaluation` builds a deterministic input summary from the completed simulation report plus sampled signal/risk/exit/order events, then calls the shared LLM service.
- Added default LLM template `strategy-simulation-evaluation-default` for module `strategy_simulation_evaluation`. The prompt requires strict JSON and forbids inventing untested parameter performance.
- Updated Studio Simulations UI:
  - report detail now loads the latest AI evaluation;
  - completed runs expose an `Analyze with LLM` button;
  - the AI evaluation section renders recommendation, confidence, LLM log id, update time, summary, strengths, weaknesses, risk warnings, and next actions.
- Verification for AI evaluation:
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile packages/ati-shared-sdk/src/ati_shared_sdk/llm/service.py cloud/backend/src/strategy_studio_service/simulation_evaluation_schemas.py cloud/backend/src/strategy_studio_service/simulation_evaluation_repository.py cloud/backend/src/strategy_studio_service/simulation_evaluation_service.py cloud/backend/src/strategy_studio_service/application.py cloud/backend/src/strategy_studio_service/simulation_api.py`: passed;
  - `npm run build` in `frontend-studio`: passed; Vite still reports the existing large chunk warning;
  - after restarting `algo-trader-strategy-studio`, `/healthz` returned `{"status":"ok"}`;
  - container route inspection confirmed both simulation AI evaluation routes exist;
  - `GET /strategy-studio/simulations/runs/ssim_ac4add6bc40b/ai-evaluation` returned a persisted evaluation payload;
  - the first POST before adding the template failed with `No enabled template configured for module 'strategy_simulation_evaluation'`, which exposed the missing default template;
  - after adding and restarting with `strategy-simulation-evaluation-default`, the POST reached the LLM service and persisted a new failed evaluation with `llmLogId=d659674d-e44e-4670-8986-cad89ae3cc1b` and `error="LLM request failed"`. This confirms the simulation side of the chain is implemented; the remaining failure is upstream LLM provider availability/configuration.
- Added recommendation-to-workflow draft application:
  - `GET /strategy-studio/simulations/runs/{run_id}/recommendation-patch` returns a structured patch with `applicable`, `reason`, `candidate`, `patch.nodeOverrides`, and `operations`;
  - the backend only returns `applicable=true` when a verified candidate improves the signal-frequency target versus baseline and the candidate still maps to current workflow node ids;
  - Studio Simulations now shows a `Workflow Draft Patch` section and `Apply to Workflow Draft` button;
  - embedded Workbench handling applies patch operations to `workflowDraft`, validates the patched workflow, jumps to Designer, marks the designer dirty, and does not call `saveWorkflow`. The user must manually click `Save Workflow`.
- Verification for recommendation patch:
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_schemas.py cloud/backend/src/strategy_studio_service/simulation_runner.py cloud/backend/src/strategy_studio_service/simulation_api.py`: passed;
  - `npm run build` in `frontend-studio`: passed; Vite still reports the existing large chunk warning;
  - after restarting `algo-trader-strategy-studio`, `/healthz` returned `{"status":"ok"}`;
  - `GET /strategy-studio/simulations/runs/ssim_ac4add6bc40b/recommendation-patch` returned `applicable=false` because the run had no verified parameter comparisons;
  - `GET /strategy-studio/simulations/runs/ssim_a7110c647a91/recommendation-patch` returned `applicable=false` because the best verified candidate did not improve the baseline signal-frequency target;
  - Browser QA on `http://127.0.0.1:5174/workflow context` -> `Simulations` confirmed the `Workflow Draft Patch` section renders, the Apply button is disabled for non-applicable recommendations, and only existing unrelated React Flow container-size warnings are present.
- Extracted shared asset-level simulation model:
  - moved deterministic EV/P(loss)/slippage/fill-probability/exec-plan calculation into `packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py`;
  - `src/sim_service/service.py` now delegates calculation to `estimate_asset_execution` and keeps only id generation plus MariaDB persistence orchestration;
  - Strategy Studio simulation continues to call the database-backed local `SimulationService.estimate`, so cloud runner and local simulation service now share the same calculation implementation.
- Verification for shared simulation model:
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py src/sim_service/service.py cloud/backend/src/strategy_studio_service/simulation_runner.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/test_common_simulation_model.py tests/strategy_studio_service/test_simulation_runner.py`: passed, `15` tests;
  - restarted `algo-trader-sim` and `algo-trader-strategy-studio`;
  - `GET http://127.0.0.1:8111/healthz` and `GET http://127.0.0.1:8112/healthz` both returned `{"status":"ok"}`.
- Added runtime strategy-level simulation gate:
  - `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_runtime_simulation.py` evaluates a strategy order candidate with the shared asset-level model and workflow/order `simulationSpec`;
  - supported runtime modes are `shadow`, `advisory`, `block`, and `degrade`;
  - threshold checks currently support `maxPLoss`, `minFillProbability`, and `maxExpectedSlippage`;
  - `degrade` can reduce quantity, switch order type, and compute a limit price offset from configured tick size/offset;
  - missing price input is explicitly reported as `not_evaluated` and does not invent a market price;
  - `src/strategy/orders_client.py` runs this gate after existing risk checks and before submitting/delegating the order. Blocked decisions reject the order; degraded decisions modify the outgoing submission; advisory/shadow decisions attach the trace without changing the order;
  - `src/strategy/resources.py` now includes `workflow_id`, `spec_hash`, and `simulationSpec` from strategy parameters in runtime metadata so saved workflow simulation settings can reach the local executor.
- Verification for runtime strategy-level simulation:
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_runtime_simulation.py src/strategy/orders_client.py src/strategy/resources.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/test_strategy_runtime_simulation.py tests/test_common_simulation_model.py tests/strategy_studio_service/test_simulation_runner.py`: passed, `19` tests.
- Added local strategy-level simulation records/logs surface:
  - API Gateway exposes `GET /sim/strategy-runtime/runs`, backed by Strategy service records in MariaDB table `strategy_runtime_simulation_runs`;
  - the response marks `scope=strategy_runtime` and returns order status, workflow/spec ids, enforcement mode, action, reason, summary metrics, breaches, recommendations, trace JSON, and runtime log rows;
  - the main app `/exit-engine?tab=sim-runs` now renders `策略级 Runtime Simulation` separately from `资产级 Sim Runs`, so asset-level service runs and strategy-level pre-order decisions are visibly distinct;
  - the strategy-level detail panel shows runtime logs and full trace JSON, while the asset-level detail panel continues to show `sim_service` summary/recommendation payloads.
- Verification for local strategy-level simulation records/logs:
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile src/server/routes/simulation.py src/server/orders.py packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_runtime_simulation.py`: passed;
  - `./scripts/run/frontend.sh build`: passed; Vite still reports the existing large chunk warning;
  - restarted `algo-trader-backend` and `algo-trader-frontend`;
  - `GET /healthz` on API Gateway returned OK;
  - unauthenticated `GET /sim/strategy-runtime/runs?limit=5` returned `Not authenticated`, confirming the route is loaded and protected rather than 404;
  - Browser QA on `http://127.0.0.1:5173/exit-engine?tab=sim-runs` confirmed the page renders, `策略级 Runtime Simulation` and `资产级 Sim Runs` sections are both visible, no framework overlay is present, console error/warn logs are empty, and the Symbol filter interaction keeps both sections visible.
- Added durable local strategy runtime simulation persistence:
  - `strategy_runtime_simulation_runs` stores pre-order strategy runtime simulation decisions, including blocked decisions that never create an Orders row;
  - `StrategyOrderExecutor` records enabled strategy runtime simulation decisions immediately after the pre-submit simulation gate;
  - Strategy service exposes `GET /strategies/runtime-simulations`;
  - API Gateway `GET /sim/strategy-runtime/runs` reads the strategy runtime simulation table through Strategy service and returns an error if those strategy-level records are unavailable, instead of silently substituting Orders traces.
- Verification for durable runtime simulation persistence:
  - `python -m py_compile src/strategy/runtime_simulation_repository.py src/strategy/orders_client.py src/strategy/resources.py src/strategy/routes.py src/strategy_service/application.py src/server/strategy.py src/server/routes/simulation.py`: passed;
  - `pytest tests/test_strategy_runtime_simulation_repository.py tests/test_strategy_runtime_simulation.py tests/test_common_simulation_model.py`: passed, `8` tests;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/test_strategy_runtime_simulation_repository.py tests/test_strategy_runtime_simulation.py tests/test_common_simulation_model.py`: passed, `8` tests;
  - direct Strategy service check `GET /strategies/runtime-simulations?limit=5` returned `{"scope":"strategy_runtime","items":[],"total":0,"source":"strategy_runtime_simulation_runs"}`;
  - unauthenticated API Gateway check `GET /sim/strategy-runtime/runs?limit=5` returned `Not authenticated`, confirming the protected route is loaded rather than 404;
  - `./scripts/run/frontend.sh build`: passed; Vite still reports the existing large chunk warning.
- Added batched Strategy Studio simulation event persistence:
  - `StudioSimulationRepository` now exposes `append_signal_events`, `append_risk_events`, `append_exit_events`, and `append_order_events`;
  - `_run_experiment` now builds event batches and writes each event type in one session/transaction instead of awaiting one committed insert per event row;
  - existing single-event append APIs remain for compatibility.
- Verification for batched event persistence:
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/__init__.py cloud/backend/src/strategy_studio_service/simulation_repository.py cloud/backend/src/strategy_studio_service/simulation_runner.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py`: passed, `7` tests;
  - latest verification on 2026-06-13:
    - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_schemas.py cloud/backend/src/strategy_studio_service/simulation_repository.py cloud/backend/src/strategy_studio_service/simulation_runner.py cloud/backend/src/strategy_studio_service/simulation_api.py cloud/backend/src/strategy_studio_service/simulation_evaluation_repository.py cloud/backend/src/strategy_studio_service/simulation_evaluation_service.py packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_runtime_simulation.py src/sim_service/service.py src/strategy/runtime_simulation_repository.py src/strategy/orders_client.py src/strategy/resources.py src/strategy/routes.py src/server/routes/simulation.py`: passed;
    - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `22` tests;
    - `./cloud/scripts/run/frontend_studio.sh build`: passed; Vite still reports the existing large chunk warning.
- Risk replay coverage tranche 1 verification on 2026-06-13:
  - Studio runner now evaluates `runtimeSpecs.riskSpec` during Phase 2 for `daily_trade_limit`, `max_order_quantity`, `max_risk_per_trade`, `max_notional`, and strict unsupported-rule rejection;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_runner.py cloud/backend/src/strategy_studio_service/simulation_schemas.py tests/strategy_studio_service/test_simulation_runner.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py`: passed, `16` tests;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `25` tests.
- Risk replay coverage module completion verification on 2026-06-13:
  - Studio runner now evaluates additional replay-evaluable risk rules: `time_window_gate`, `market_data_freshness_gate`, `regime_filter_gate`, `entry_location_gate`, `duplicate_order_guard`, `cooldown_after_order`, `max_open_positions`, `max_symbol_position`, `max_strategy_exposure`, `reduce_on_risk_score`, and `daily_max_loss`;
  - degraded risk decisions now continue to downstream EE/Order simulation with `riskAdjustedQuantity`, so asset-level `SimEstimateRequest.trade_candidate.quantity` reflects the risk decision;
  - account/history-dependent rules with missing inputs produce rule-level `not_evaluated` diagnostics instead of synthetic conclusions;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_runner.py tests/strategy_studio_service/test_simulation_runner.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py`: passed, `20` tests;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `29` tests.
- Order/broker simulation module completion verification on 2026-06-13:
  - order events now include `brokerValidation`, `attachedOrders`, and `orderLifecycle`;
  - stale quote checks reject only when quote timestamps are available and exceed the configured threshold, or when `requireFreshQuote=true`; missing quote timestamps are marked `not_evaluated`;
  - live channel requests are rejected when `allowLiveOrders=false`;
  - bracket config or signal targets generate planned stop-loss and take-profit attached orders without claiming unobserved fills;
  - rejected broker validation paths do not call asset-level simulation;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_runner.py tests/strategy_studio_service/test_simulation_runner.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py`: passed, `23` tests;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `32` tests.
- Parameter candidate builder backend verification on 2026-06-13:
  - `parameterSweep.candidates` now accepts and validates `runtimeSpecOverrides` for `riskSpec`, `eeSpec`, and `orderSpec`;
  - `_apply_candidate_patch` can merge runtimeSpec candidate patches into the workflow draft used by the replay experiment;
  - system-generated candidates now include Risk daily-trade-limit, Risk entry-location, Order slippage-guard, and EE hard-stop candidates when the current workflow contains those parameters;
  - recommendation patch responses can return `runtimeSpecOverrides` and `merge_runtime_spec` operations in addition to node config operations;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_schemas.py cloud/backend/src/strategy_studio_service/simulation_runner.py tests/strategy_studio_service/test_simulation_runner.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py`: passed, `26` tests;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `35` tests.
- Asset model calibration support verification on 2026-06-13:
  - `packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py` now exposes `build_asset_execution_calibration` for real order/fill samples and accepts `payoffSpec.calibrationProfile`;
  - sufficient empirical profiles override `expected_slippage`, `fill_prob_30s`, and `p_loss`;
  - insufficient profiles are ignored and diagnostics include `calibrated=false` plus a warning, so the model does not fabricate empirical confidence;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py tests/test_common_simulation_model.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/test_common_simulation_model.py`: passed, `4` tests;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_common_simulation_model.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `37` tests.
- Remaining module completion verification on 2026-06-13:
  - `src/sim_service/repository.py` now builds empirical calibration profiles from MariaDB `orders` joined to `order_fills`, scoped by symbol and strategy when available;
  - `src/sim_service/service.py` injects the repository profile into `payoffSpec.calibrationProfile` when the caller did not explicitly provide one;
  - explicit caller-provided calibration profiles take precedence over repository extraction;
  - local `/exit-engine` Feature Flags UI now exposes runtime simulation allowlists, rollout percent, enforcement mode, thresholds, degrade quantity/order/limit offset, and promotion path;
  - order-flow default config now includes the runtime simulation gray rollout fields;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile packages/ati-shared-sdk/src/ati_shared_sdk/common/simulation_model.py src/sim_service/repository.py src/sim_service/service.py src/server/routes/config_center.py tests/test_common_simulation_model.py tests/test_sim_service_calibration.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/test_common_simulation_model.py tests/test_sim_service_calibration.py tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `39` tests;
  - `./scripts/run/frontend.sh build`: passed; Vite still reports the existing large chunk warning.
- Final remaining checklist verification on 2026-06-13:
  - Studio Simulation create dialog now includes `Guided builder` parameter mode that generates explicit `runtimeSpecOverrides` candidates for Risk daily trade limit, Risk entry location, Order slippage guard, and EE hard stop;
  - custom candidates help text now documents both `nodeOverrides` and `runtimeSpecOverrides`;
  - asset calibration extraction now additionally scopes empirical samples by order type when available;
  - Strategy Studio order lifecycle now includes `fillability` based on replay bid/ask plus limit/order type inputs, with `not_evaluated` when quotes are missing rather than fabricated fills;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && python -m py_compile cloud/backend/src/strategy_studio_service/simulation_runner.py src/sim_service/repository.py tests/strategy_studio_service/test_simulation_runner.py tests/test_sim_service_calibration.py`: passed;
  - `source /Users/chenyu/opt/miniconda3/etc/profile.d/conda.sh && conda activate py311 && pytest tests/strategy_studio_service/test_simulation_runner.py tests/test_common_simulation_model.py tests/test_sim_service_calibration.py tests/strategy_studio_service/test_simulation_repository_batch_events.py tests/test_strategy_runtime_simulation.py tests/test_strategy_runtime_simulation_repository.py`: passed, `40` tests;
  - `./cloud/scripts/run/frontend_studio.sh build`: passed; Vite still reports the existing large chunk warning.
