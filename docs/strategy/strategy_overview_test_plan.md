# Strategy Overview Refactor Test Plan

This document enumerates the automated and manual tests required to validate the
Strategy Overview refactor, including the DOM runtime telemetry integration and
the editable strategy parameter panel.

## 1. Automated Tests

### 1.1 Backend

Run the following pytest suites to exercise the runtime telemetry service and
the REST API integrations:

```bash
pytest tests/strategy/test_dom_runtime_telemetry.py \
       tests/strategy/test_dom_strategy_telemetry.py \
       tests/strategy/test_api.py
```

These suites cover:

- DOM telemetry snapshot life-cycle, staleness detection, log retention, and
  stop-level reporting.
- DOM strategy instrumentation hooks that emit telemetry events during listener
  and signal processing flows.
- REST API exposure of telemetry snapshots, parameter definitions, and parameter
  update endpoints for both active and persisted strategies.

### 1.2 Frontend

Install dependencies and execute the targeted Jest suites to verify the runtime
metrics mapper, Redux state management, and the Strategy Detail panel UI:

```bash
npm install
npm run test -- --runTestsByPath \
  src/features/strategies/components/runtimeMetrics.test.ts \
  src/store/slices/strategiesSlice.detail.test.ts \
  src/features/strategies/components/StrategyDetailPanel.integration.test.tsx
```

The above tests assert:

- Telemetry payloads are transformed into the DOM runtime metrics view model,
  including log tones, stop-level display strings, and snapshot hints.
- Parameter update thunks propagate save status, handle errors, and update the
  store with server responses.
- The Strategy Detail panel renders parameter definitions, supports inline
  editing, and triggers save requests on commit.

## 2. Manual Verification

### 2.1 Backend & Telemetry

1. Start the strategy service and the Redis/market data dependencies via
   `docker-compose up strategy-service` (ensure Redis is available).
2. Launch a DOM strategy instance through the API or dashboard.
3. Publish simulated DOM snapshots to the strategy's subscription channel.
4. Call `GET /strategies/{id}/runtime` and confirm the counters increase,
   `is_receiving_data` toggles appropriately, and stale warnings appear only
   once when snapshots stop arriving.
5. Trigger strategy signals (e.g., by sending DOM data above thresholds) and
   verify the buy/sell counters increment.

### 2.2 Frontend UI

1. Start the web client (`npm start`) against the running backend.
2. Open the target strategy in the **Strategy Overview** tab.
3. Confirm the **Runtime Metrics** card displays DOM Messages, Threshold Hits,
   Buy/Sell Signals, and the feed status indicator.
4. Pause DOM data to observe the stale-warning banner in the feed log, then
   resume data and ensure the warning clears on the next snapshot.
5. In the **Strategy Parameters** table, double-click a numeric threshold row to
   enter edit mode, adjust the value, and press <kbd>Enter</kbd>. Validate that:
   - The cell exits edit mode and shows the updated value.
   - A success toast/status message briefly appears.
6. Attempt to enter an out-of-range value to confirm validation prevents the
   update and surfaces an inline error.

### 2.3 Regression Pass

- Navigate other tabs within the Strategy Detail view to ensure legacy
  performance metrics and scheduling information still render correctly.
- Restart the strategy and confirm runtime telemetry resets processed counters
  while retaining only the most recent 20 log entries.

## 3. Reporting

Document the results of the automated and manual testing steps in the release
notes, including any anomalies discovered and their resolution status.
