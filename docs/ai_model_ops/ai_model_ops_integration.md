# AI Model Ops Integration Guide

## Overview

This guide describes how the current AI Model Ops implementation wires together the FastAPI proxy, scheduler, workers, and news fusion components. The system favours in-memory defaults for development while exposing hooks for Redis-backed production deployments.

## Event publishing architecture

- **Publisher:** [`StructuredEventPublisher`](../../src/ai_model_ops/runtime/event_publisher.py) wraps a pluggable backend. By default it uses [`InMemoryEventPublisher`](../../src/ai_model_ops/runtime/event_publisher.py) so local workers can emit progress without Redis.
- **Channels:** Progress and result payloads flow through the channels configured in [`config/ai_model_ops.yml`](../../config/ai_model_ops.yml) (`ai_model_ops.progress` / `ai_model_ops.result`). When a Redis URL is supplied via [`AiModelOpsSettings`](../../src/ai_model_ops/dependencies.py), the same channel names are expected to exist in the external broker.
- **Consumption:** The FastAPI server converts the published events into websocket notifications using [`WebSocketHub`](../../src/server/websocket.py). Frontend clients subscribe through `subscribeToModelOpsEvents`, which bridges the websocket feed into the workbench UI.【F:frontend/src/services/aiModelOps.ts†L1-L174】【F:src/server/websocket.py†L1-L120】

## Server proxy surface

[`src/server/routes/ai_model_ops.py`](../../src/server/routes/ai_model_ops.py) exposes authenticated endpoints under `/ai-model-ops`. Each handler retrieves a `ModelOpsServiceClient` instance from `request.app.state` and forwards the payload to the scheduler service. Errors from the downstream service propagate as HTTP exceptions so the frontend can surface actionable messages. The same router also publishes model version and news model listings used by the workbench selectors.【F:src/server/routes/ai_model_ops.py†L1-L188】

## Scheduler and workers

- **Queues:** Training and optimisation jobs are routed to the `ai_model_ops.train` and `ai_model_ops.optimize` queues respectively. These names originate from [`config/ai_model_ops.yml`](../../config/ai_model_ops.yml) and are shared with the worker CLI (`scripts/ai/ai_model_ops_worker.py`).
- **Execution:** Workers execute the orchestration defined in [`TrainingRunner`](../../src/ai_model_ops/runtime/training_runner.py) and [`HyperparameterPipeline`](../../src/ai_model_ops/pipelines/hyperparam_pipeline.py). During execution, workers persist checkpoints and publish structured progress records that the proxy fans out over websockets.
- **Result handling:** Completion events include metrics and artifact references that are ingested by the frontend monitor and persisted inside [`InMemoryModelRegistry`](../../src/ai_model_ops/dependencies.py) for immediate activation.

## News fusion integration

The news dropdown and automatic fusion defaults are powered by [`NewsModelCatalog`](../../src/ai_model_ops/news_integration.py) and [`NewsActivationBridge`](../../src/ai_model_ops/news_integration.py). External news services register versions via `/ai-model-ops/news-models/register`; activations arriving on the configured channel (`news_service.model.activated`) update the catalog so subsequent training jobs inherit the active news model version. These settings live under the `news_integration` section of [`config/ai_model_ops.yml`](../../config/ai_model_ops.yml).

## Sequence diagrams

### Job submission lifecycle

```mermaid
sequenceDiagram
    participant UI
    participant FastAPI
    participant Scheduler
    participant Redis
    participant Worker

    UI->>FastAPI: POST /ai-model-ops/train_jobs (Bearer token)
    FastAPI->>Scheduler: Forward payload via ModelOpsServiceClient
    Scheduler->>Redis: Enqueue task on ai_model_ops.train
    Worker-->>Redis: Poll for tasks
    Worker->>Worker: Run TrainingRunner stages
    Worker->>Redis: Publish ai_model_ops.progress event
    Worker->>Redis: Publish ai_model_ops.result event
    Redis->>FastAPI: Stream forwarded to WebSocketHub
    FastAPI-->>UI: Websocket progress + result updates
```

### Activation feedback loop

```mermaid
sequenceDiagram
    participant NewsSvc
    participant Redis
    participant ModelOps
    participant Frontend

    NewsSvc->>Redis: Publish news_service.model.activated
    Redis->>ModelOps: NewsActivationBridge updates catalog
    ModelOps->>Frontend: GET /ai-model-ops/news-models
    Frontend->>Frontend: Refresh JobCreator dropdown
```

## Operational dependencies

- **Redis (optional in dev):** Required for distributed workers and websocket fan-out in production. Ensure channels `ai_model_ops.progress`, `ai_model_ops.result`, and `news_service.model.activated` exist and that the configured `broker_url`/`result_backend` are reachable.【F:config/ai_model_ops.yml†L1-L23】
- **Authentication:** All HTTP routes require a valid bearer token provided by the main application auth pipeline. Websocket connections inherit the same token for subscription filtering.
- **Artifact storage:** Model checkpoints and metrics are written beneath the `artifact_base_path` directory defined in [`config/ai_model_ops.yml`](../../config/ai_model_ops.yml). Persistent volumes should back this path in production to retain training history.

By aligning these integration touchpoints you can run the Model Ops workbench locally with in-memory services, or swap in Redis and external news publishers for a production-like topology.

