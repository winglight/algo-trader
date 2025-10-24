# AI Model Ops Runbook

## Overview
AI Model Ops coordinates trend probability training, hyper-parameter optimisation, and
model activation. The service exposes FastAPI routes under `/ai-model-ops` and
publishes progress and result events to the configured channels defined in
`config/ai_model_ops.yml`.

## Routine Operations
- **Start locally**
  ```bash
  docker compose -f docker/docker-compose.integration.yml up api worker
  ```
- **Submit a smoke test job**
  ```bash
  http POST http://localhost:8000/ai-model-ops/train_jobs symbol=BTC-USDT timeframe=1h start_at="$(date -Iseconds)" end_at="$(date -Iseconds)" features:='["ohlcv"]'
  ```
- **Inspect metrics**
  ```bash
  curl http://localhost:8000/ai-model-ops/metrics
  ```

## Incident Response
1. **Training queue stalled**
   - Verify Redis connectivity (`docker compose logs redis`).
   - Inspect `artifacts/<job_id>/checkpoint.json` to resume using the
     `ai_model_ops.runtime.training_runner` CLI.
2. **Model activation failures**
   - Confirm MLflow/registry endpoints are reachable.
   - Replay the latest activation via `POST /ai-model-ops/models/{model}/{version}/activate`.

## Load Testing
Run the synthetic load generator before major releases:
```bash
python scripts/loadtest_integration.py --train-jobs 4 --news-batches 6 --batch-size 20
```
Review the summary latencies and ensure success counts remain at 100%.

## Dashboards & Alerts
- Prometheus endpoint: `http://<host>:8000/ai-model-ops/metrics`
- Alert on:
  - Consecutive training failures > 3 within 30 minutes
  - Job acceptance latency > 2 seconds (from load test summary)
