# AI Model Ops Usage Guide

The Model Ops workbench is exposed through the authenticated web application. The flow below focuses on the `/model-ops` route powered by the React components in [`frontend/src/pages/ModelOpsWorkbench`](../../frontend/src/pages/ModelOpsWorkbench) and the FastAPI surface defined in [`src/ai_model_ops/api.py`](../../src/ai_model_ops/api.py).

## Prerequisites

- **Configuration:** Review [`config/ai_model_ops.yml`](../../config/ai_model_ops.yml). The default dataset focuses on the Micro E-mini Nasdaq futures contract (`MNQ`) with an hourly interval (`1h`). Update these settings if you need to target a different market.
- **Authentication:** Requests issued from the workbench include the signed-in user's bearer token (`Authorization: Bearer …`) as implemented in [`ModelOpsWorkbenchPage`](../../frontend/src/pages/ModelOpsWorkbench/index.tsx). Ensure the FastAPI backend is running with the same identity provider configuration used by the rest of the app so the token is accepted.
- **Services:** Start the AI Model Ops API and websocket bridge:
  ```bash
  poetry run uvicorn src.ai_model_ops.main:app --port 8106
  poetry run uvicorn src.server.main:app --reload  # exposes /model-ops proxy + websocket hub
  ```
  When running locally you can point the frontend dev server at these ports (`VITE_API_BASE_URL=http://localhost:8000`).

## Launching workers

The UI submits jobs to the scheduler queues defined in [`AiModelOpsSettings`](../../src/ai_model_ops/dependencies.py). Launch at least one worker per queue before creating tasks:

```bash
python scripts/ai_model_ops_worker.py --queues ai_model_ops.train --concurrency 2
python scripts/ai_model_ops_worker.py --queues ai_model_ops.optimize --concurrency 1
```

Workers stream structured progress through [`StructuredEventPublisher`](../../src/ai_model_ops/runtime/event_publisher.py). In local development the publisher defaults to the in-memory backend, while production deployments should point it at Redis using the same channel names (`ai_model_ops.progress` / `ai_model_ops.result`).

## Using the Model Ops workbench

1. **Open `/model-ops`.** After signing in, navigate to the Model Ops workbench. The page mounts `JobCreator` and `JobMonitor` panels with real-time subscriptions to model ops events via [`subscribeToModelOpsEvents`](../../frontend/src/services/aiModelOps.ts).

2. **Create a training job.** The Job Creator form mirrors the payload accepted by the API. Defaults include:
   - Symbol input prefilled with `MNQ` (override to your target instrument as needed).
   - Timeframe options (`1d`, `4h`, `1h`, `15m`) mapped to the scheduler's `timeframe` field.
   - Start/end timestamps seeded with the last 30 days.
   - Feature checkboxes covering `price_trend`, `volume_spike`, `volatility`, and `kalman_signal`.
   - Optional resource template and news model selectors when fusion is enabled.

   Submitting the form triggers `createTrainingJob` with the current token, then fetches the initial job status for display.【F:frontend/src/pages/ModelOpsWorkbench/JobCreator.tsx†L40-L132】【F:frontend/src/pages/ModelOpsWorkbench/index.tsx†L23-L129】

3. **Monitor execution.** The Job Monitor lists active and historical jobs, showing stage-level progress, emitted metrics, and registered model versions. It consumes the websocket feed provided by the backend and will automatically select the most recent job if no explicit selection exists.【F:frontend/src/pages/ModelOpsWorkbench/JobMonitor.tsx†L1-L173】【F:frontend/src/pages/ModelOpsWorkbench/index.tsx†L130-L219】

4. **Activate a model.** Once a result event arrives, the monitor enables inline activation by calling the FastAPI proxy. The button triggers `activateModelVersion` with the same bearer token and updates the version table after completion.【F:frontend/src/pages/ModelOpsWorkbench/index.tsx†L219-L239】

## Observability and manual inspection

- **Progress channels:** Subscribe to `ai_model_ops.progress` and `ai_model_ops.result` via Redis or inspect the in-memory history exposed by `StructuredEventPublisher.events` for lightweight debugging.【F:src/ai_model_ops/runtime/event_publisher.py†L24-L94】
- **Job timelines:** The `/ai-model-ops/jobs/{job_id}/events` endpoint paginates structured progress/result events captured by the event store. Combine it with websocket subscriptions to hydrate UI timelines or backfill historical context when reconnecting.【F:src/server/routes/ai_model_ops.py†L155-L238】【F:src/server/ai_model_ops_store/event_store.py†L1-L103】
- **Artifacts and checkpoints:** Workers persist artifacts under `artifacts/<job_id>` through [`CheckpointManager`](../../src/ai_model_ops/runtime/checkpoint.py). Remove the directory to reset state between runs.
- **Dataset management:** Use `/ai-model-ops/datasets/{job_id}` to enumerate materialised splits, `/ai-model-ops/datasets/{job_id}/{split}` to download/delete, and `/ai-model-ops/datasets/{job_id}/materialize` to promote cached splits under a job's artifact directory without shell access.【F:src/server/routes/ai_model_ops.py†L238-L389】 Cached splits remain accessible via `/ai-model-ops/datasets/cache`.
- **News model catalog:** The News fusion dropdown is backed by [`NewsModelCatalog`](../../src/ai_model_ops/news_integration.py) and populated through the `/ai-model-ops/news-models` endpoint.
- **Fusion providers:** External embedding or LLM-based fusion providers can be registered via `/ai-model-ops/fusion-providers/register`, listed under `/ai-model-ops/fusion-providers`, and activated with `/ai-model-ops/fusion-providers/{provider_id}/activate`. Activation webhooks (`/ai-model-ops/news-models/activation-webhook`) keep Model Ops and News services in sync when external services change the active provider or model version.【F:src/server/routes/ai_model_ops.py†L389-L457】【F:src/ai_model_ops/api.py†L320-L415】

## Optional API usage

The REST endpoints remain available for scripting or automation. Refer to [`src/server/routes/ai_model_ops.py`](../../src/server/routes/ai_model_ops.py) for the proxied routes. Remember to include a valid bearer token; unauthenticated requests return HTTP 401 as enforced by the server integration layer.【F:frontend/src/services/aiModelOps.ts†L83-L147】【F:src/server/routes/ai_model_ops.py†L1-L118】

## End-to-end pipeline overview

The following stages highlight how components collaborate from data ingestion to activation:

1. **Data acquisition:** [`HistoricalDataResolver`](../../src/ai_model_ops/data_sources.py) requests historical bars from the market data service during job submission. Successful calls hydrate `train_records`/`validation_records` so [`Trainer._data_stage`](../../src/ai/trend_probability/training/trainer.py) can immediately feed [`DatasetManager`](../../src/ai/trend_probability/data/dataset_manager.py). When the resolver cannot reach the upstream cache it records the failure in `data_fetch` and the trainer falls back to synthetic rows to keep the pipeline running.
2. **Job submission:** The web client calls the FastAPI proxy, which forwards payloads to the Model Ops service client managed by [`AiModelOpsSettings`](../../src/ai_model_ops/dependencies.py) and [`ModelOpsServiceClient`](../../src/server/routes/ai_model_ops.py). Jobs are enqueued on the configured Redis queues and mirrored in the in-memory scheduler for local runs.【F:src/server/routes/ai_model_ops.py†L1-L118】
3. **Worker execution:** Celery workers execute `run_training_job` and related tasks, publishing structured progress via `StructuredEventPublisher`. The FastAPI server consumes these events and forwards them to websocket subscribers through [`WebSocketHub`](../../src/server/websocket.py), which powers the Job Monitor timeline.【F:src/server/websocket.py†L1-L120】【F:src/ai_model_ops/runtime/event_publisher.py†L24-L94】
4. **Activation & news fusion:** Completed jobs register models through [`InMemoryModelRegistry`](../../src/ai_model_ops/dependencies.py), while news sentiment integrations rely on [`NewsActivationBridge`](../../src/ai_model_ops/news_integration.py) to sync active news models. Activations emitted on `news_service.model.activated` inform downstream consumers that the newly trained model and fused signals are ready for live trading.

Cross-references:

- Training orchestration: [`src/ai_model_ops/runtime/training_runner.py`](../../src/ai_model_ops/runtime/training_runner.py)
- Hyper-parameter sweeps: [`src/ai_model_ops/pipelines/hyperparam_pipeline.py`](../../src/ai_model_ops/pipelines/hyperparam_pipeline.py)
- Websocket relay and Redis bridge: [`src/server/websocket.py`](../../src/server/websocket.py)
- News fusion schemas and defaults: [`src/ai_model_ops/schemas.py`](../../src/ai_model_ops/schemas.py)

