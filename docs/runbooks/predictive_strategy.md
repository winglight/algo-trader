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

## Incident Response
1. **Orders not emitted**
   - Ensure AI Model Ops has an activated model (`GET /ai-model-ops/overview`).
   - Verify news signals are flowing; the live runner expects fusion payloads for
     the configured symbol.
2. **Model updates ignored**
   - Check result channel subscriptions; the `PredictiveLiveStrategyRunner` must
     receive `status="succeeded"` payloads with `evaluation.model_version` set.
   - Use the repository debug endpoint to list cached versions.

## Load Testing & Dry Runs
Execute a self-contained dry run using the new integration test:
```bash
pytest tests/integration/test_predictive_strategy_end_to_end.py -q
```
This covers training submission, activation, live runner, and dashboard
verifications. Use it after dependency or configuration upgrades.

## Monitoring & Alerts
- Track order throughput and last update timestamp per strategy.
- Alert if no activation events are processed for > 60 minutes or if strategy
  order emission drops to zero while the runner is healthy.
