# Predictive Strategy Runbook

## Overview
The predictive strategy runs inside the strategy service runtime and consumes
AI Model Ops activation events alongside recent news signals. It generates
probability-driven orders on streaming market data using the
`PredictiveStrategy` template.

## Routine Operations
- **Start the live runner**
  ```bash
  docker compose -f docker/docker-compose.integration.yml up strategy-service
  ```
- **Launch a strategy instance**
  ```bash
  http POST http://localhost:8104/strategies/predictive/start symbol=BTCUSDT timeframe=1h
  ```
- **Inspect active models**
  ```bash
  http GET http://localhost:8104/strategies/predictive/models
  ```
- **Inspect runtime monitor snapshot**
  ```python
  python - <<'PY'
  from fastapi.testclient import TestClient
  from src.strategy_service import create_app

  app = create_app()
  with TestClient(app) as client:
      monitor = client.app.state.strategy_monitor
      print(monitor.snapshot())
  PY
  ```
  The snapshot exposes scheduler success counts, IB latency aggregates, and child reclaim durations.

## Incident Response
1. **Orders not emitted**
   - Ensure AI Model Ops has an activated model (`GET /ai-model-ops/overview`).
   - Verify news signals are flowing; the live runner expects fusion payloads for
     the configured symbol.
2. **Model updates ignored**
   - Check result channel subscriptions; the `PredictiveLiveStrategyRunner` must
     receive `status="succeeded"` payloads with `evaluation.model_version` set.
   - Use the repository debug endpoint to list cached versions.
3. **Scanner streaming stalled**
   - Tail `market.subscription.started` / `market.subscription.stopped` logs to confirm subscriptions are rotating as expected; a stop entry with `reason=replaced_subscription` should be followed by a new start entry.
   - Examine `scanner.scheduler.tick` events. A series of warnings with `failure_reason=dispatcher_unconfigured` indicates that the event dispatcher was not attached to the scheduler—restart the strategy service or the runner factory.
   - Review `scanner.child.reclaim` logs when child strategies fail to stop; repeated failures with `reason=runner_stop_error` point to a stuck execution in the live runner.

## Load Testing & Dry Runs
Execute a self-contained dry run using the new integration test:
```bash
pytest tests/integration/test_predictive_strategy_end_to_end.py -q
```
This covers training submission, activation, live runner, and dashboard
verifications. Use it after dependency or configuration upgrades.

## Monitoring & Alerts
- Track order throughput and last update timestamp per strategy.
- Use `StrategyServiceMonitor` metrics to alert when `scanner.scheduler.tick`
  failure rate exceeds 5% in a 5‑minute window, or when `ib.api.call`
  latency jumps above 2 seconds.
- Alert if child reclaim durations logged via `scanner.child.reclaim`
  exceed 30 seconds, which typically indicates that a child strategy is
  stuck during shutdown.
- Monitor `market.subscription.stopped` events published by the market data
  service; a sudden spike in `reason=owner_release` entries suggests the
  upstream scanner is rapidly toggling streaming subscriptions.
