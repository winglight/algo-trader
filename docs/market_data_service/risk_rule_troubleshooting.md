# Risk Rule Troubleshooting Playbook

This playbook documents a complete, end-to-end method for verifying that the risk
rule pipeline reacts to price movements by emitting stop-loss/take-profit orders
when the configured thresholds are reached. Follow every section in order; each
step builds confidence that the next component in the chain is operating
correctly.

## 1. Validate risk service configuration and dependencies
- Check environment variables such as `RISK_MARKET_DATA_BASE_URL`,
  `RISK_MARKET_DATA_SYMBOLS`, and `RISK_ORDERS_BASE_URL`. These determine whether
  the risk service can bootstrap market-data subscriptions, connect to the order
  service, and derive the Redis channel names it must monitor.
- Review the startup logs to confirm that `create_app` builds the
  `RiskService`, `RiskDataMonitor`, optional market data subscription
  bootstrapper, and the orders client. When `settings.market_data_rest_instruments`
  is populated, the service should issue subscription requests to the market data
  REST API during startup.
- If rules are stored in a database, make sure the repository is reachable. The
  `RiskService.startup` hook loads the rules into memory; any failure here leaves
  the engine with no rules to evaluate.

## 2. Verify market data and position subscriptions
- `RiskDataMonitor.start` spawns the background tasks that listen to the
  configured ticker and position channels. With DEBUG logging enabled, confirm
  that both the `risk-price-subscriber` and `risk-positions-subscriber` tasks
  appear in the logs. Missing tasks imply incorrect channel names or Redis
  connectivity issues.
- Inspect the DEBUG logs emitted by `RiskStateStore`. Each payload should update
  the in-memory price or position caches. Invalid records are filtered and logged
  so you can verify whether the incoming data satisfies the engine’s
  requirements.
- Look for the "Position context ready" logs. They record the symbol,
  `market_price`, `avg_cost`, and `price_scale` passed to the engine. A `None`
  value for `market_price` indicates that the payload lacked usable price fields
  (`last`, `mid`, `bid`, `ask`, or `close`), and the evaluation stops until a
  valid value arrives.

## 3. Confirm rule matching and threshold comparisons
- Ensure that each rule’s `symbol` exactly matches the instrument symbols coming
  from the position feed. Partial matches (for example, root symbols without
  contract months) prevent the rule from being considered.
- During evaluation, `RiskService.evaluate_position` now logs the list of
  `checked_rules`. An empty array means no rule matched; fix the symbol or rule
  activation status before proceeding.
- Examine the "Static … check" DEBUG logs emitted by the engine. They display
  the current price, the stop/limit thresholds, the comparison operator, and the
  boolean result. If a price crosses the threshold yet `triggered=False`, audit
  the price scale or tolerance values to eliminate rounding errors.
- The engine prefers the most recent trade (`last`) when computing
  `market_price`. If your feed only supplies a midpoint, verify that the Redis
  message includes a `last` field and that the "Position context ready" log
  reflects it.

## 4. Track event generation and visibility
- Whenever a rule fires, the service logs "Position rule triggered …" and passes
  the resulting events to `_handle_events`. Those events are also published to
  the `risk.alert` channel and aggregated into metrics.
- Use the REST endpoints `GET /risk/events`, `GET /risk/rules/{rule_uid}/events`,
  and `GET /risk/metrics` to confirm whether events exist even when the UI shows
  nothing.
- For deterministic verification, call `POST /risk/evaluate/position` with a
  captured position and market snapshot. The response indicates exactly which
  events would trigger given that data.

## 5. Validate the order dispatch pipeline
- Only actions such as `close_position` or `reduce_position` are translated into
  orders. If the logs warn about missing `side` or `quantity`, adjust the rule’s
  `RiskAction` configuration or inspect the engine output.
- When orders are dispatched, look for "Submitted risk order …" INFO logs. Any
  WARN or ERROR message from the `AsyncOrdersClient` reveals why the downstream
  order service rejected the request.
- Confirm that `RiskServiceResources.orders_client` was instantiated. Without a
  configured orders endpoint, `_orders_client` remains `None`, and events are
  only published to Redis without actually submitting trades.

## 6. Investigate data scale and precision
- The engine computes unrealised PnL using `price_scale`. If rules rely on
  point-value thresholds, ensure that the market data payload and the rule share
  the same scale; otherwise, comparisons may be off by multiples.
- When using integer price feeds with `legacy_price_payload`, verify that the
  payload includes the correct `price_scale`. A missing scale results in prices
  that are orders of magnitude away from the thresholds.

## 7. Observe Redis channels and the frontend
- Subscribe to `risk.alert` and `risk.metric` via `redis-cli SUBSCRIBE` to watch
  real-time risk events and metrics. The channel names are controlled by
  `RiskServiceSettings.alerts_channel` and `.metrics_channel`.
- Ensure the UI displays the same price source that the engine uses (the value
  published in `risk.alert`). Otherwise, visual prices crossing thresholds may
  not reflect the engine inputs.

## 8. Run a controlled regression test
- In a staging environment, create a rule with a simple static take-profit level
  and manually feed a sequence of prices via `/risk/evaluate/position`.
- Observe the logs, REST responses, Redis messages, and order submissions
  generated by the scenario. Once the minimal test behaves correctly, repeat the
  experiment with live feeds to confirm the production setup is healthy.
