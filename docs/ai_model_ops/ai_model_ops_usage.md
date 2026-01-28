# AI Model Ops Usage Guide

The Trend monitoring workspace lives under the `/trend` route in the dedicated Model Ops frontend package. The router mounts the Trend layout and its nested pages for datasets, jobs, experiments, models, and observability panels, so navigating to `/trend/...` surfaces the full toolchain for the trend probability pipeline.【F:frontend-model-ops/src/app/App.tsx†L1-L34】【F:frontend-model-ops/src/app/components/TrendNav.tsx†L11-L37】

## Prerequisites

- **Configuration:** Review `config/ai_model_ops.yml` for queue names, dataset defaults, and registry settings before launching services. Update the symbol, interval, and cache path to align with the market you want to analyse.【F:config/ai_model_ops.yml†L1-L28】
- **Authentication:** All HTTP calls from the React client include the signed-in bearer token through the shared API client, so run the FastAPI gateway with the same identity provider configuration used by the rest of the app.【F:frontend-model-ops/src/app/routes/trend/DatasetWorkbench.tsx†L67-L110】【F:src/server/routes/ai_model_ops.py†L451-L516】
- **Services:** Start the model-ops API (`src/ai_model_ops/main.py`) and the FastAPI proxy (`src/server/main.py`) so the frontend can hit `/ai-model-ops/...` endpoints. Use the existing project helpers to run the Vite dev server if you need the React UI locally:
  ```bash
  poetry run uvicorn src.ai_model_ops.main:app --port 8106
  poetry run uvicorn src.server.main:app --reload
  scripts/run/frontend_model_ops.sh dev
  ```
  The helper script installs dependencies and forwards commands into `frontend-model-ops/` so the dev server picks up the same routes the production bundle exposes.【F:scripts/run/frontend_model_ops.sh†L6-L86】

## Launching workers

Jobs created from the UI enqueue work onto the queues defined in the scheduler section of `ai_model_ops.yml` (defaults: `ai_model_ops.train` and `ai_model_ops.optimize`). Start at least one worker per queue before launching experiments so submitted jobs have consumers:

```bash
python scripts/ai/ai_model_ops_worker.py --queues ai_model_ops.train --concurrency 2
python scripts/ai/ai_model_ops_worker.py --queues ai_model_ops.optimize --concurrency 1
```

The worker CLI falls back to the queue list declared in the scheduler settings when `--queues` is omitted, so you can omit the arguments once your configuration matches the defaults.【F:scripts/ai/ai_model_ops_worker.py†L1-L35】【F:config/ai_model_ops.yml†L21-L28】 Structured progress emitted by workers is published onto the `ai_model_ops.progress` and `ai_model_ops.result` channels defined in the shared settings, which the API replays to the UI.【F:src/ai_model_ops/dependencies.py†L91-L105】

## Navigating the Trend workspace

The Trend navigation groups the workflow into six panels:

1. **Overview** – Recent jobs and registry snapshots.
2. **Datasets** – The dataset workbench for caching and profiling splits.
3. **Job Wizard** – Training/optimisation job submission.
4. **Experiments** – Stage-level experiment telemetry.
5. **Models** – Version comparison and activation.
6. **Observability** – Metrics stream and exported artefacts.【F:frontend-model-ops/src/app/components/TrendNav.tsx†L11-L37】

The sections below map how these panels collaborate with the API stack from dataset caching through activation, with guidance on preparing datasets, comparing experiments, and promoting models.

## End-to-end workflow

### 1. Dataset caching & preparation

The **Datasets** panel lists cached splits, preview statistics, and generation controls. It pulls cached metadata and synthetic toggles from `/ai-model-ops/datasets/splits`, calls `/datasets/splits/{id}/features` for previews, toggles synthetic gap filling via `/datasets/synthetic`, and can request a new split from cached parquet data with a POST to `/datasets/splits`.【F:frontend-model-ops/src/app/routes/trend/DatasetWorkbench.tsx†L52-L200】

The FastAPI proxy builds the response by inspecting the dataset cache on disk, surfaces defaults from the shared settings, and streams feature statistics compiled from cached rows.【F:src/server/routes/ai_model_ops.py†L780-L904】 When you request a new split the proxy fetches candles from the local historical provider, normalises timestamps, runs feature extraction via `DatasetManager.prepare_split`, writes metadata alongside the cached JSON, and returns the split summary back to the client.【F:src/server/routes/ai_model_ops.py†L1021-L1104】【F:src/ai/trend_probability/data/dataset_manager.py†L70-L180】 The standalone AI Model Ops API mirrors these endpoints when running without the proxy, keeping dataset state in-memory for tests and demos.【F:src/ai_model_ops/api.py†L584-L669】

**Preparation guidance:**
- Keep the cache directory (`data.cache.path`) populated with recent parquet bars so the generator can honour your lookback without hitting upstream services.【F:config/ai_model_ops.yml†L8-L12】【F:src/server/routes/ai_model_ops.py†L1034-L1070】
- Minimal local seed (downloads candles + writes dataset cache/metadata):  
  `python scripts/ai/download_market_data.py --symbol BTC-USDT --interval 1h --start 2024-01-01T00:00:00+00:00 --end 2024-02-01T00:00:00+00:00`  
  This command pulls bars from the Market Data service, persists parquet files under `data/market-data`, and caches a default dataset split under `data/cache/trend` for the workbench to preview.【F:scripts/ai/download_market_data.py†L1-L214】
- Use synthetic gap filling sparingly: the toggle calls through to the model-ops service, which can stitch artificial rows but may mask data quality issues. The workbench exposes the toggle state so you can audit whether synthetic augmentation is active before submitting jobs.【F:frontend-model-ops/src/app/routes/trend/DatasetWorkbench.tsx†L133-L177】【F:src/server/routes/ai_model_ops.py†L760-L799】
- Inspect the feature statistics table to spot skew or missing ratios before training. The proxy computes these metrics for every numeric feature so you can adjust the lookback or interval if anomalies appear.【F:src/server/routes/ai_model_ops.py†L400-L447】

### 2. Job submission

The **Job Wizard** honours the cached dataset list, fusion defaults, synthetic augmentation limits, and resource templates exposed by the API. It loads dataset IDs from the same `/datasets/splits` endpoint, fetches defaults from `/fusion/defaults`, and retrieves resource templates from `/resources/templates`. Submitting the form POSTs either `/train_jobs` or `/optimize_jobs` with the selected dataset, resource template, and synthetic controls.【F:frontend-model-ops/src/app/routes/trend/JobCreationWizard.tsx†L74-L240】

On the server side the FastAPI proxy validates the payload then delegates to the external Model Ops service client, which queues the request and surfaces any service errors back to the UI.【F:src/server/routes/ai_model_ops.py†L451-L516】 The core API resolves fusion settings, backfills market data if configured, enqueues the job with the scheduler, and publishes an acceptance event on the result channel so the UI can refresh immediately.【F:src/ai_model_ops/api.py†L335-L376】 Optimisation sweeps follow the same path with their own endpoint, ensuring payloads always pass through the scheduler abstraction.【F:src/ai_model_ops/api.py†L379-L411】

### 3. Experiment monitoring & comparison

The **Experiments** dashboard polls `/experiments/progress` and keeps an EventSource open on `/experiments/events` to stream stage updates. The UI merges real-time events with periodic snapshots to highlight status, metrics, and timestamps for every stage in the job lifecycle.【F:frontend-model-ops/src/app/routes/trend/ExperimentDashboard.tsx†L46-L176】 The API constructs these snapshots by replaying structured progress from the publisher channels and stitching them to the scheduler's in-flight jobs, exposing both the aggregated view and the SSE stream consumed by the browser.【F:src/ai_model_ops/api.py†L475-L526】 For deeper debugging you can query the proxy's `/ai-model-ops/jobs/{job_id}/events` endpoint to paginate raw events from the persistent store.【F:src/server/routes/ai_model_ops.py†L155-L389】

For model-versus-model analysis, switch to the **Models** tab. The component lists models from `/models`, loads version histories per selection, renders evaluation metrics, and lets you activate a candidate directly from the table.【F:frontend-model-ops/src/app/routes/trend/ModelComparison.tsx†L41-L198】 Those requests traverse the proxy's version listing routes and the core API's registry adapter, so the table always reflects registry metadata rather than hard-coded fixtures.【F:src/server/routes/ai_model_ops.py†L915-L1210】【F:src/ai_model_ops/api.py†L430-L473】

### 4. Deployment & activation

Activating a version triggers `POST /models/{model}/{version}/activate`, which the proxy forwards to the model-ops service. The API records the activation in the registry, emits a result-channel event noting the reason, and lets downstream systems subscribe to the activation broadcast.【F:src/server/routes/ai_model_ops.py†L1189-L1210】【F:src/ai_model_ops/api.py†L431-L457】 Use this after reviewing evaluation metrics or once an optimisation sweep surfaces a champion configuration. For environments that integrate additional fusion providers, the adjacent proxy routes expose registration and activation endpoints so you can coordinate external embeddings with the same activation flow.【F:src/server/routes/ai_model_ops.py†L1125-L1186】

## Optional API access

All UI calls travel through the FastAPI proxy mounted at `/ai-model-ops`, so any automation or integration tests can reuse the same endpoints. Key routes to script against include:

- `GET /ai-model-ops/datasets/splits` – list cached splits with defaults and synthetic toggle.
- `POST /ai-model-ops/datasets/splits` – generate a new split from cached market data.
- `POST /ai-model-ops/train_jobs` / `POST /ai-model-ops/optimize_jobs` – enqueue jobs via the service client.
- `GET /ai-model-ops/experiments/progress` and `GET /ai-model-ops/experiments/events` – monitor job lifecycles.
- `POST /ai-model-ops/models/{model}/{version}/activate` – promote a version into production.【F:src/server/routes/ai_model_ops.py†L451-L1210】

Remember to authenticate each request; unauthenticated calls receive HTTP 401 from the server middleware just as the UI would.
