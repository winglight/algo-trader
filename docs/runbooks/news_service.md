# News Service Runbook

## Overview
The news sentiment service ingests external headlines, trains lightweight
sentiment models, and exposes inference plus signal history via
`/news-service`. It publishes predictions to the `news_service.signals`
channel and activation notices to `news_service.model.activated`.

## Routine Operations
- **Start locally**
  ```bash
  docker compose -f docker/docker-compose.integration.yml up news-service
  ```
- **List recent news**
  ```bash
  http GET http://localhost:8102/news-service/news
  ```
- **Trigger a training job**
  ```bash
  http POST http://localhost:8102/news-service/news/train_jobs dataset=crypto-daily window=30
  ```

## Incident Response
1. **Missing signals on dashboard**
   - Check the inference cache via `GET /news-service/news/signals`.
   - Inspect publisher events from the run logs; predictions should include
     `{ "type": "prediction" }` payloads.
2. **Activation bridge desynchronised**
   - Re-run `POST /news-service/news/models/{version}/activate` for the desired version.
   - Confirm AI Model Ops catalog reflects the version through `GET /ai-model-ops/news-models`.

## Load Testing
Use the integration load script to apply sustained inference pressure:
```bash
python scripts/loadtest_integration.py --news-batches 10 --batch-size 25 --train-jobs 0
```
Monitor average latency and ensure HTTP success ratios remain > 99%.

## Monitoring & Alerts
- Key metrics:
  - Cache hit rate (inspect `PredictionCache` logs)
  - Signal publish rate per minute
- Alert on absence of activation events for > 2 hours when training jobs have completed.
