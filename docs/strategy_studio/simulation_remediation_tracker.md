# Simulation Remediation Tracker

## Scope

This tracker covers follow-up work from simulation run `ssim_ba1e61c93a98` for workflow `wf-179d25a865` / TrendTracker 2.1 Pro.

## Goals

1. Verify whether the suspected local runner issues are real and whether they affect only cloud Studio simulation or also local spec/risk/order runners.
2. Improve the Simulation program so it stops mechanical HMA/ADX sweeps and can request concrete structural workflow candidates from LLM when deterministic evidence shows parameter sweeps are no longer useful.
3. After runner and Simulation defects are separated from strategy evidence, update the Workflow strategy logic as the final step.

## Progress

| Item | Status | Evidence | Next Step |
| --- | --- | --- | --- |
| Confirm 1h/1d data availability | Completed | `historical_data_load` for `ssim_ba1e61c93a98` loaded MNQ 5m/1h/1d: 138803 / 11918 / 587 bars. | Inspect risk event payloads for `trend unavailable` causes. |
| Classify `1h/1d trend unavailable` | Completed | Market data exists. Reason counts show dominant MTF direction mismatches; `trend unavailable` is a small warmup/alignment-label class, not a data-load failure. | Keep separate reason labels in Simulation output. |
| Classify broker-realized PnL warning | Completed | Simulation AI input includes order-level expected PnL, Exit Engine snapshots, and MC stress; no broker-realized closed trades are available by design. | Prompt now classifies this as paper/live validation gap, not missing simulation data. |
| Determine local runner impact | Completed | Local `risk.pre_entry` accepts `trendFeatures`, but treated missing MTF inputs as neutral and did not honor `blockOnMissingHtf`; Simulation blocked missing HTF context. | Fixed local risk semantics and added regression coverage. |
| Stop mechanical HMA/ADX sweep | Completed | Suggested next sweep no longer generates HMA length or ADX threshold candidate series. | Structural candidates are generated instead. |
| LLM-designed workflow candidates | Completed | AI input now contains `candidateDesignRequest`; default prompt requires concrete `workflowCandidates` with patch JSON when needed. | Use AI-generated candidates for the next strategy-logic iteration. |
| Workflow strategy logic changes | Completed | Created workflow V24 for `wf-179d25a865`: restored primary HMA from 89 to 55 and added structural signal persistence settings. | Run a fresh Simulation on V24 to measure effect. |

## Current Findings

- The deterministic report marks `optimizationObjective=workflow_parameter_quality`; daily signal frequency is a diagnostic and pacing reference, not the only simulation objective.
- Current report evidence shows:
  - `signalCount=5588`, `avgSignalsPerDay=7.531`, `targetSignalsPerDay=2.8577`.
  - `riskEvents=5588`, `allowed=1236`, `blocked=4352`, `coverage=1.0`.
  - `exitEvents=87372`.
  - `orderEvents=1236`, `rejectedOrderEvents=0`, `avgExpectedSlippage=1.0`, `avgFillProbability=0.95`, `avgPLoss=0.11`.
  - MC stress exists and should be treated as aggregate execution stress evidence only.
- Risk reason counts show the dominant blocks are MTF direction mismatches, not missing 1h/1d market data. In `ssim_ba1e61c93a98`, `historical_data_load` loaded 1h/1d bars, while the largest block groups are `1h trend is long/short, expected ...` and `1d trend is long/short, expected ...`; `1h trend unavailable` appears only in small counts.
- Program issue confirmed: Simulation reports `trend unavailable` without distinguishing missing market data from HTF feature warmup/alignment gaps, and local runtime risk currently treats missing MTF input as neutral instead of honoring the workflow's `blockOnMissingHtf` semantics.
- Fixed program issues:
  - Local risk runner now honors `blockOnMissingHtf` when MTF inputs are missing.
  - Simulation risk replay now reports `trend data unavailable` versus `trend warming up`, and uses the same close-versus-HMA latest-at-or-before HTF bias semantics as backtest.
  - Simulation suggested next sweep now generates structural candidates such as trend persistence confirmation and stronger slope state, rather than mechanical HMA/ADX series.
  - LLM prompt/input now asks for concrete structural `workflowCandidates` when deterministic evidence shows parameter sweeps are no longer useful.
- Workflow strategy logic changed after program fixes:
  - Version advanced from V23 to V24.
  - Reverted the mechanical primary `trend_features.hmaLen` change from 89 back to 55.
  - Added structural signal persistence controls to `star_filtered_signal`: `minBarsConfirm=2`, `slopeLookback=6`, `trendHystPct=3.0`, `strongSlopePct=15.0`.
  - Change note in `studio_workflow_versions`: `structural signal persistence candidate: restore primary HMA baseline and add minBarsConfirm/slopeLookback/hysteresis/strongSlope confirmation`.
- Verification:
  - Targeted tests passed with Python 3.11: `51 passed`.
  - Backend API on `127.0.0.1:8000` was not listening during final verification, so runtime API visibility of V24 was not checked; MariaDB state was verified directly.
- Local order runner impact: no order-runner defect was confirmed from this investigation. Order execution artifacts are present at order-event/expected-PnL level; broker-realized closed-trade PnL remains a live/paper validation artifact, not an order-runner requirement for deterministic simulation.

## Open Decisions

- Whether local runtime risk runner and Studio simulation risk replay should eventually share a single trend-context payload builder to further reduce drift.
- Fresh V24 simulation result is still needed to decide whether the structural strategy change improves direction stability, risk allowed ratio, and order/Exit Engine diagnostics.

## Shared Library Assessment

Conclusion: a shared library is necessary for deterministic strategy semantics that must be identical across cloud Studio simulation, Studio backtest, workflow runtime, and local risk/spec runners. The investigation already found real drift:

- `simulation_runner` and `backtest_runner` had separate HTF trend-bias implementations. Simulation used a per-signal slope-style helper with dynamic HMA shortening; backtest used full-sequence close-versus-HMA with latest-at-or-before alignment.
- `simulation_runner` and local `risk.pre_entry` interpreted missing HTF context differently. Simulation blocked missing HTF context; local risk treated it as neutral until `blockOnMissingHtf` support was added.
- TrendTracker-specific signal options such as `minBarsConfirm`, `slopeLookback`, `strongSlopePct`, and `trendHystPct` are interpreted in more than one runner path.

Recommended extraction:

1. Create a pure deterministic semantics package under `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/`.
2. Move shared indicator and trend-context logic there:
   - HMA/RSI/ADX/ATR series helpers used by strategy replay.
   - HTF trend-bias series and latest-at-or-before alignment.
   - MTF context diagnostics with explicit states: `ready`, `warmup`, `no_bars`, `no_aligned_bar`, `invalid_timestamp`.
3. Move shared TrendTracker signal emission logic there:
   - signal scoring,
   - direction-change emission policy,
   - persistence controls (`minBarsConfirm`, `slopeLookback`, `trendHystPct`, `strongSlopePct`),
   - comparable diagnostic metrics.
4. Move pre-entry trend-risk semantics into `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_semantics/` or a similar common package, then make risk service, workflow runtime, and simulation import the same evaluator.

Do not extract orchestration concerns:

- Database persistence, repository APIs, stage progress, streaming, LLM evaluation, run scheduling, and UI payload shaping should stay in their owning service modules.
- Simulation-only experiment planning and report construction can stay in `strategy_studio_service`; only the deterministic rule semantics should become shared.

Acceptance criteria for the extraction:

- Given the same bars, workflow node config, timestamp, and signal side, backtest, simulation, and runtime risk must return the same HTF bias and MTF decision.
- A single parameterized test suite should run against all adapter paths and assert identical decisions/reasons for warmup, no bars, mismatch, aligned, low ADX, and missing HTF cases.
- Cloud Studio simulation and local runner must no longer contain independent reimplementations of HMA/HTF bias or TrendTracker signal scoring.

## Shared Library Implementation

Completed extraction:

- Added `packages/ati-shared-sdk/src/ati_shared_sdk/common/strategy_semantics/`.
  - `indicators.py` owns shared `wma_series`, `hma_series`, `rsi_series`, `atr_series`, `adx_series`, interval inference, and percentile calculation.
  - `trend_context.py` owns shared HTF trend-bias series, latest-at-or-before alignment, timestamp parsing, and status classification.
  - `trendtracker.py` owns shared TrendTracker state-machine signal emission, including direction-change emission, slope thresholding, trend persistence, stop/take-profit projection, and diagnostic fields.
- Added `packages/ati-shared-sdk/src/ati_shared_sdk/common/risk_semantics/`.
  - `pre_entry.py` owns shared MTF alignment scoring, reasons, and hard-failure semantics for pre-entry trend risk.
- Updated adapters:
  - `workflow_engine._hma_series` delegates to common `hma_series`.
  - `workflow_engine._rsi_series`, `_atr_series`, `_adx_series`, and `_percentile_linear` delegate to common indicators.
  - `workflow_engine._execute_trend_tracker` delegates signal emission to common TrendTracker semantics while preserving workflow runtime output shape.
  - `StudioBacktestRunner._compute_trend_bias_series` and `_latest_trend_at_or_before` delegate to common trend semantics.
  - `StudioBacktestRunner._compute_trendtracker_2_pro_signals` delegates signal emission to common TrendTracker semantics and maps results back to bar-indexed backtest rows.
  - `StudioSimulationRunner._trend_bias_context_at` delegates to common trend semantics.
  - `StudioSimulationRunner._compute_trendtracker_2_pro_signals` delegates signal emission to common TrendTracker semantics.
  - `src/risk/pre_entry.py` delegates MTF alignment scoring/reasons/hard-failure semantics to common risk semantics.
- Added `tests/common/test_strategy_semantics.py`.
  - Confirms simulation/backtest adapters match common HTF bias results.
  - Confirms warmup is distinct from no bars.
  - Confirms missing HTF is blocked only when `blockOnMissingHtf` is enabled.
  - Confirms common TrendTracker signal emission matches simulation and backtest adapters for the same bars/config.

Verification:

- `pytest tests/common/test_strategy_semantics.py tests/strategy_studio_service/test_simulation_runner.py tests/strategy_studio_service/test_backtest_runner.py::test_signal_rule_engine_applies_higher_timeframe_trend_guardrails tests/strategy_studio_service/test_workflow_engine.py::test_debug_run_trend_guardrails_returns_degraded_decision tests/risk_service/test_order_evaluation_route.py -q`
- Result: `54 passed`.

Remaining non-blocking extraction work:

- Generic/non-TrendTracker signal-rule engines still have runner-specific logic. They are separate strategy semantics and should be extracted only when they become shared across simulation/backtest/runtime in the same way.
- Order/Exit Engine orchestration remains service-owned. Only deterministic strategy/risk semantics were moved to common by design.
