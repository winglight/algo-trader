# Cloud Studio Workflow Run / Backtest Design

## Scope

This design adds a second run mode to Cloud Strategy Studio workflows:

- `sample`: the current short historical data test run.
- `backtest`: a historical range run for a published or draft StrategySpec V2 workflow.

Only StrategySpec V2 workflows are in scope. Legacy strategy classes, non-spec strategy types, live risk checks, and frontend-side business logic are out of scope.

## Existing Constraints

- Studio may be deployed as an independent cloud service, so it cannot assume local main-system service discovery or direct access to live containers.
- Studio workflow runs currently execute the workflow DAG and persist `workflow_run` state, but they do not model historical market replay, orders, fills, EE state, progress logs, reports, or comparisons.
- `backtest-service` already provides useful patterns:
  - `POST /backtest/runs`
  - `GET /backtest/runs`
  - `GET /backtest/runs/{run_id}/stream`
  - `GET /backtest/runs/{run_id}/report`
  - `POST /backtest/compare`
  - progress/log streaming through SSE
  - local historical data availability checks
- StrategySpec V2 already has the required runtime contracts:
  - `dataSubscriptionSpec`
  - `historicalStorageSpec`
  - `stageGraphSpec`
  - `riskManagementSpec`
  - `exitEngineSpec`
  - `orderSpec`
  - `simulationSpec`
  - `executionWiringSpec`
- Offline EE V2 evaluation is available through `src/common/ee_engine.py`.

## Runtime Model

Cloud Studio should treat workflow execution as a mode-specific run envelope around the same StrategySpec V2 document.

```text
Workflow Definition
  -> StrategySpec V2 snapshot
  -> WorkflowRunRequest
      mode = sample | backtest
      data = sample window | explicit historical window
      execution = dry signal run | simulated order/fill run
      ee = disabled | selected EE override matrix
      risk = disabled for backtest
  -> Run / Batch / Report / Compare artifacts
```

### Sample Mode

`sample` remains the fast developer feedback path.

- Uses a small default bar window, for example `barCount=200`.
- Runs the workflow DAG once over recent cached bars.
- Produces node outputs and validation/debug artifacts.
- Does not create a formal backtest report unless explicitly requested later.
- Does not simulate full order lifecycle.

### Backtest Mode

`backtest` is a formal historical execution path.

- Requires explicit `symbol` or `symbols`, `timeframe`, `startTime`, and `endTime`.
- Runs a StrategySpec V2 stage graph over historical bars.
- Converts emitted trade signals into simulated orders and fills.
- Evaluates EE V2 rules on every configured evaluation step while a position is open.
- Does not call the live risk service and does not apply `riskManagementSpec` blocking.
- Persists run progress, logs, trades, equity curve, report JSON, and comparison metrics.

## Service Boundary

Add a Studio Backtest module under `strategy_studio_service` instead of coupling Cloud Studio directly to the existing local `backtest-service`.

Recommended backend layout:

```text
src/strategy_studio_service/
  backtest_schemas.py
  backtest_repository.py
  backtest_runner.py
  backtest_data.py
  backtest_reporting.py
  backtest_api.py
```

The module may reuse common helpers from `src/common`, `src/market_data/storage`, and the existing report shapes, but it must not directly depend on `src/backtest_service` internals. The existing backtest service is an implementation reference, not a shared runtime dependency.

Reason: Cloud Studio is a separately deployable service. Its backtest runtime needs explicit connectors for historical data and object storage rather than assumptions about local account/orders/market-data services.

## Historical Data Access

Backtest data source is selected by request or tenant configuration. There is no silent fallback.

Supported source types:

- `studio_cache`: Studio-owned historical cache or object storage.
- `market_data_service`: explicit upstream market-data API, only when configured.
- `uploaded_dataset`: user-provided dataset artifact, useful for cloud-only tenants.

Data loading contract:

```json
{
  "source": {
    "type": "studio_cache",
    "datasetId": "bars.mnq.1m",
    "requireCompleteCoverage": true
  },
  "symbols": ["MNQ"],
  "timeframe": "1m",
  "startTime": "2026-01-01T00:00:00Z",
  "endTime": "2026-01-31T23:59:59Z",
  "warmup": {
    "bars": 200,
    "duration": "P7D"
  }
}
```

Rules:

- If data coverage is incomplete and `requireCompleteCoverage=true`, the run fails with `data_unavailable`.
- The response must include missing ranges and suggested backfill/upload actions.
- Requested timeframe must match a StrategySpec V2 `dataSubscriptionSpec` bars subscription or an explicit `timeframeOverride`.
- No implicit downsampling/upsampling fallback is allowed without explicit request parameters.

## Backtest Request Contract

Create a Studio-native endpoint:

`POST /strategy-studio/backtests/runs`

Single-run request:

```json
{
  "mode": "backtest",
  "workflowId": "wf_trend_tracker_v2",
  "workflowVersion": 12,
  "specSource": "workflow_snapshot",
  "specHash": "optional-known-hash",
  "name": "MNQ Jan EE fixed stop",
  "symbols": ["MNQ"],
  "timeframe": "1m",
  "startTime": "2026-01-01T00:00:00Z",
  "endTime": "2026-01-31T23:59:59Z",
  "dataSource": {
    "type": "studio_cache",
    "datasetId": "bars.MNQ.1m",
    "requireCompleteCoverage": true
  },
  "execution": {
    "initialCash": 100000,
    "currency": "USD",
    "commissionModel": "none",
    "slippageModel": {
      "type": "fixed_ticks",
      "ticks": 0
    },
    "fillModel": {
      "type": "next_bar_open"
    },
    "allowPyramiding": false,
    "flattenAtEnd": true
  },
  "risk": {
    "enabled": false,
    "reason": "studio_backtest_runs_ee_only"
  },
  "exitEngine": {
    "source": "spec",
    "overrideId": null,
    "overrideSpec": null,
    "evaluationFrequency": "on_bar_close"
  },
  "parameters": {
    "workflowVariables": {},
    "nodeOverrides": {},
    "strategyInputs": {}
  },
  "tags": ["workflow-detail"]
}
```

Required fields:

- `mode`: must be `backtest`.
- `workflowId` or inline `spec`.
- `symbols`: one or more symbols. MVP may limit this to one symbol per run.
- `timeframe`.
- `startTime`, `endTime`.
- `dataSource.type`.
- `execution.initialCash`.
- `exitEngine.source`.

Validation:

- StrategySpec must be V2 and `kind=StrategySpec`.
- Stage graph must emit normalized trade signals.
- `exitEngineSpec.schemaVersion` must be `ee.v2` when `exitEngine.source=spec`.
- If `overrideSpec` is provided, it must also be `ee.v2`.
- `risk.enabled` must be `false` for this feature.
- `endTime` must be greater than `startTime`.
- Backtest request is fingerprinted by spec hash, symbols, timeframe, window, EE spec, execution model, and parameters.

## Batch Contract

Batch generation should be explicit and two-step:

1. Generate candidate parameter matrix.
2. Create backtest tasks from selected candidates.

`POST /strategy-studio/backtests/batches/preview`

```json
{
  "workflowId": "wf_trend_tracker_v2",
  "symbols": ["MNQ", "NQ"],
  "timeframes": ["1m", "5m"],
  "windows": [
    {"startTime": "2026-01-01T00:00:00Z", "endTime": "2026-01-31T23:59:59Z"},
    {"startTime": "2026-02-01T00:00:00Z", "endTime": "2026-02-28T23:59:59Z"}
  ],
  "exitEngineVariants": [
    {"id": "ee_fixed_rr", "source": "template"},
    {"id": "ee_trailing_atr", "source": "template"}
  ],
  "parameterGrid": {
    "workflowVariables.lookback": [20, 50],
    "execution.slippageModel.ticks": [0, 1]
  }
}
```

`POST /strategy-studio/backtests/batches`

```json
{
  "name": "Trend tracker Jan-Feb EE sweep",
  "workflowId": "wf_trend_tracker_v2",
  "items": [
    {
      "candidateId": "cand_001",
      "symbols": ["MNQ"],
      "timeframe": "1m",
      "startTime": "2026-01-01T00:00:00Z",
      "endTime": "2026-01-31T23:59:59Z",
      "exitEngine": {"source": "template", "overrideId": "ee_fixed_rr"},
      "parameters": {"workflowVariables": {"lookback": 20}}
    }
  ],
  "concurrency": 2,
  "startImmediately": true
}
```

Each batch item becomes a normal backtest run with a shared `batchId`. The UI should stream each run independently and aggregate batch progress as completed/failed/queued/running counts.

## Execution Pipeline

Backtest runner steps:

1. Resolve workflow and freeze a StrategySpec V2 snapshot.
2. Validate run request and spec compatibility.
3. Resolve EE spec:
   - `spec`: use `spec.exitEngineSpec`.
   - `template`: load an approved EE template and materialize an `ee.v2` spec.
   - `inline`: validate request-provided `overrideSpec`.
4. Resolve historical bars from configured data source.
5. Build an isolated simulated account:
   - cash
   - positions
   - orders
   - fills
   - equity curve
6. Replay bars in timestamp order.
7. For each bar:
   - Execute the StrategySpec V2 stage graph with current historical context.
   - Normalize signal output.
   - Submit simulated entry/exit orders from strategy signals.
   - Fill orders using the configured fill model.
   - For open positions, evaluate EE V2 with `evaluate_ee`.
   - Convert EE actions into simulated close/stop/take-profit/partial-exit orders.
   - Update equity, MAE/MFE, logs, and progress.
8. At end, optionally flatten open positions.
9. Build report and comparison summary.
10. Persist run artifacts and emit final SSE event.

Risk handling:

- Do not call risk-service.
- Do not use `riskManagementSpec` to block entries.
- Keep `riskManagementSpec` in the frozen spec snapshot for audit only.
- EE risk-layer rules are allowed because they are part of exit management, not pre-entry risk blocking.

## Signal And Order Contract

The stage graph output must normalize to:

```json
{
  "signals": [
    {
      "timestamp": "2026-01-05T14:35:00Z",
      "symbol": "MNQ",
      "side": "BUY",
      "intent": "OPEN",
      "quantity": 1,
      "orderType": "MKT",
      "confidence": 0.72,
      "reason": "breakout"
    }
  ]
}
```

Accepted intents:

- `OPEN`
- `CLOSE`
- `REVERSE`
- `HOLD`

MVP order rules:

- `OPEN` creates a simulated entry when no position exists for the workflow/symbol unless `allowPyramiding=true`.
- `CLOSE` closes the current position.
- `REVERSE` closes current position and opens the opposite side.
- `HOLD` does not create an order.
- EE `EXIT_POSITION` closes the current position.
- EE `PARTIAL_EXIT` reduces position quantity.
- EE `PLACE_STOP`, `MOVE_STOP`, and `PLACE_TAKE_PROFIT` update simulated protective orders.

## API Surface

Studio backend endpoints:

- `GET /strategy-studio/backtests/runs`
- `POST /strategy-studio/backtests/runs`
- `GET /strategy-studio/backtests/runs/{runId}`
- `GET /strategy-studio/backtests/runs/{runId}/stream`
- `POST /strategy-studio/backtests/runs/{runId}/cancel`
- `DELETE /strategy-studio/backtests/runs/{runId}`
- `GET /strategy-studio/backtests/runs/{runId}/logs`
- `GET /strategy-studio/backtests/runs/{runId}/trades`
- `GET /strategy-studio/backtests/runs/{runId}/report`
- `POST /strategy-studio/backtests/compare`
- `POST /strategy-studio/backtests/batches/preview`
- `POST /strategy-studio/backtests/batches`
- `GET /strategy-studio/backtests/batches/{batchId}`
- `GET /strategy-studio/backtests/ee-variants`
- `GET /strategy-studio/backtests/data-coverage`

Workflow detail integration:

- Existing workflow Run button becomes a segmented control:
  - `Sample Run`
  - `Backtest`
- `Sample Run` calls the existing workflow run endpoint.
- `Backtest` opens a run drawer/modal that creates one or more Studio backtest runs.

## Persistence

Use Studio-owned tables or documents. Suggested relational tables:

- `studio_backtest_runs`
- `studio_backtest_run_events`
- `studio_backtest_orders`
- `studio_backtest_fills`
- `studio_backtest_trades`
- `studio_backtest_reports`
- `studio_backtest_batches`
- `studio_backtest_batch_items`

Minimum run fields:

- `run_id`
- `batch_id`
- `workflow_id`
- `workflow_version`
- `spec_hash`
- `strategy_name`
- `symbols_json`
- `timeframe`
- `start_time`
- `end_time`
- `ee_variant_id`
- `status`
- `progress`
- `processed_bars`
- `total_bars`
- `current_bar_time`
- `request_json`
- `spec_snapshot_json`
- `report_json`
- `created_at`
- `started_at`
- `finished_at`
- `updated_at`

## Report Shape

Reports should keep the existing backtest report contract but add Studio metadata.

```json
{
  "runId": "sbt_abc123",
  "batchId": "sbtb_001",
  "workflow": {
    "workflowId": "wf_trend_tracker_v2",
    "workflowVersion": 12,
    "name": "Trend Tracker",
    "specHash": "..."
  },
  "window": {
    "startTime": "2026-01-01T00:00:00Z",
    "endTime": "2026-01-31T23:59:59Z",
    "timezone": "UTC"
  },
  "universe": {
    "symbols": ["MNQ"],
    "timeframe": "1m"
  },
  "execution": {
    "initialCash": 100000,
    "endingEquity": 102350.25,
    "totalReturn": 0.0235,
    "maxDrawdown": 0.0112,
    "commission": 0,
    "slippage": 0
  },
  "orders": {
    "total": 28,
    "filled": 28,
    "rejected": 0
  },
  "trades": {
    "total": 14,
    "winRate": 0.57,
    "avgHoldingSeconds": 1240.4,
    "largestWin": 540.75,
    "largestLoss": -320.5
  },
  "exitEngine": {
    "variantId": "ee_fixed_rr",
    "triggerCounts": {
      "hard_stop.fixed_points": 3,
      "take_profit.rr": 5
    }
  },
  "curves": {
    "equity": [],
    "drawdown": [],
    "dailyPnl": []
  },
  "notes": []
}
```

Comparison output should include:

- return
- max drawdown
- win rate
- profit factor
- total trades
- average holding time
- largest loss
- EE trigger distribution
- request fingerprint

## Frontend Page

Add a dedicated page in `frontend-studio`:

- route: `/backtests`
- shell nav item: `Backtests`
- layout reference: `reports/index.html`

The page must be a functional superset of `reports/index.html`. The existing report viewer is the minimum acceptance baseline, not a loose visual reference. Studio backtests must preserve the same information density and the same analysis surfaces while replacing static manifest files with live Studio APIs.

Page structure:

- Left sidebar:
  - grouped by workflow/strategy
  - filters for symbol, timeframe, EE variant, status, date range
  - selectable runs
  - compare selected
  - delete/cancel selected where allowed
- Main area:
  - selected report detail
  - summary metric grid
  - equity/drawdown chart
  - trade list
  - run logs/progress panel for running runs
  - comparison view for selected runs
- Batch generator:
  - workflow selector
  - symbol list
  - date windows
  - timeframe list
  - EE variant multi-select
  - parameter grid editor
  - preview generated candidates
  - create tasks
  - run tasks

Workflow detail page additions:

- Add `Backtest` action next to current run action.
- Backtest action supports selecting one or more EE variants.
- Submitting multiple EE variants creates a batch with one task per variant.
- The workflow detail should show recently created backtests for that workflow and link to `/backtests?workflowId=...`.

### Report Detail Minimum Feature Set

The report detail must include at least the same analysis content as `reports/index.html`:

- Header metadata:
  - workflow/strategy name
  - symbol
  - timeframe
  - EE variant
  - run id
  - batch id when present
  - generated time
  - request fingerprint/spec hash
- Performance metric grid:
  - total PnL
  - total return
  - ending equity
  - trade count
  - win rate
  - win/loss counts
  - average win
  - average loss
  - average win / absolute average loss ratio
  - average daily trades
  - average holding time
  - average position size
  - median position size
  - average MAE
  - average MFE
  - profit factor
  - max drawdown
  - Sharpe ratio when available
  - commission/slippage when configured
- Equity analysis:
  - cumulative equity or cumulative PnL curve
  - drawdown curve
  - daily PnL bars or line
  - hover/crosshair values
- K-line analysis:
  - candlestick chart for the selected symbol/timeframe
  - entry markers on the exact bar/time
  - exit markers on the exact bar/time
  - marker shape/color distinguishes long/short and entry/exit
  - trade hover/click reveals trade id, entry/exit price, PnL, holding time, exit reason, and EE rule when applicable
  - interval selector when the report contains multiple chart intervals
  - visible overlays for stop/take-profit/trailing-stop updates when stored in report events
- Trade list:
  - sortable columns for index, side, position/quantity, entry time, entry price, exit time, exit price, holding time, PnL, MAE, MFE, exit reason
  - pagination
  - CSV export
  - row click highlights the matching K-line markers
  - side/status tags equivalent to `tag-LONG`, `tag-SHORT`, win/loss coloring, and EE reason badges
- Logs/progress:
  - running runs show progress ratio, processed/total bars, current bar time, current trade count, status message
  - recent logs are visible without navigating away from the report
  - completed reports retain final logs/events for audit

### Comparison Minimum Feature Set

The comparison view must support everything that `reports/index.html` supports for selected reports, plus Studio-specific metadata:

- Select multiple runs from the sidebar and enter comparison mode.
- Summary table:
  - run id
  - workflow/strategy
  - symbol/timeframe
  - EE variant
  - date window
  - total return
  - total PnL
  - max drawdown
  - win rate
  - profit factor
  - total trades
  - average holding time
  - largest win/loss
  - EE trigger counts
- Combined chart:
  - normalized equity curves for all selected runs
  - drawdown comparison
  - clear legend with current hovered value
- Trade distribution:
  - PnL distribution or grouped win/loss summary
  - EE exit reason distribution
- Export:
  - CSV export for comparison table
  - CSV export for selected run trades remains available
- Best-run highlighting:
  - highlight best return
  - highlight lowest drawdown
  - highlight highest profit factor
  - highlight best risk-adjusted result when Sharpe is available

### Batch Generator Minimum Feature Set

The `/backtests` page batch generator must be at least as capable as the generator modal in `reports/index.html`, adapted to StrategySpec V2 workflows:

- workflow selector
- symbol tag editor
- timeframe list
- start/end date windows
- warmup setting
- EE variant cards with editable JSON or form parameters
- execution model settings:
  - initial cash
  - fill model
  - slippage model
  - commission model
  - allow pyramiding
  - flatten at end
- parameter matrix editor:
  - workflow variables
  - node overrides
  - strategy inputs
- generated candidate count
- preview generated candidates before creation
- create batch without running
- create and run immediately
- import/export JSON config

## Progress And Logs

Use SSE, matching the existing backtest-service pattern.

SSE event payload:

```json
{
  "run": {
    "runId": "sbt_abc123",
    "status": "running",
    "progress": 0.42,
    "processedBars": 4200,
    "totalBars": 10000,
    "currentBarTime": "2026-01-13T15:30:00Z",
    "liveTradeCount": 8,
    "statusMessage": "Replaying MNQ 1m bars"
  },
  "messages": [],
  "recentLogs": []
}
```

The frontend must subscribe to SSE for running runs. It must not poll.

## Implementation Phases

Phase 1: backend contract and runner skeleton

- Add Studio backtest schemas, routes, repository, and persistence.
- Implement V2 spec validation and request fingerprinting.
- Implement data coverage check against Studio cache.
- Implement SSE progress/log stream.

Phase 2: V2 execution and EE

- Replay historical bars.
- Execute StrategySpec V2 stage graph.
- Normalize signals.
- Add simulated account/orders/fills.
- Evaluate EE V2 with `evaluate_ee`.
- Build report and compare outputs.

Phase 3: frontend page

- Add `/backtests` route.
- Implement report-list layout based on `reports/index.html`.
- Add running progress/log panels.
- Add report detail and comparison views.

Phase 4: batch generator and workflow-detail integration

- Add batch preview/create endpoints.
- Add workflow detail Backtest action.
- Add EE-variant matrix creation.
- Add batch execution status aggregation.

## Open Decisions

- Whether Cloud Studio historical cache is backed by local parquet, object storage, or database per deployment.
- Whether MVP supports multi-symbol in one run or expands multi-symbol requests into one run per symbol.
- Whether `fillModel=next_bar_open` is the only MVP fill model.
- Which EE templates are tenant-managed versus derived from workflow/spec presets.
