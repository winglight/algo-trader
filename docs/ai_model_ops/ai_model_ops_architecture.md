# AI Model Ops Architecture Overview

This document summarises the structure of the AI Model Ops service and how its components collaborate to provide persistent optimisation workflows for trend probability models.

## Layered API Surface

| Layer | Module(s) | Responsibilities |
| --- | --- | --- |
| HTTP ingress | `src/ai_model_ops/api.py` | Defines the FastAPI router, validates requests, normalises fusion defaults, and emits job acceptance/activation events via the scheduler and event publisher.【F:src/ai_model_ops/api.py†L9-L112】【F:src/ai_model_ops/api.py†L140-L202】 |
| Application bootstrap | `src/ai_model_ops/application.py` | Creates the FastAPI app, wires Redis integration, publishes health, and registers the service with the local registry for discovery by other processes.【F:src/ai_model_ops/application.py†L1-L184】【F:src/ai_model_ops/application.py†L184-L279】 |
| Dependency container | `src/ai_model_ops/dependencies.py` | Centralises settings, in-memory scheduler, model registry, news catalog, and structured event publisher for reuse across API endpoints and workers.【F:src/ai_model_ops/dependencies.py†L1-L209】【F:src/ai_model_ops/dependencies.py†L240-L517】 |

The API layer remains thin: requests are validated and forwarded to scheduler abstractions, while lifecycle tasks (service registration, Redis pools) are isolated in the application bootstrap.

## Scheduler and Worker Responsibilities

```
[FastAPI Router]
      │ submit jobs
      ▼
[InMemoryScheduler]──progress──▶[StructuredEventPublisher]
      │
      │ pulls job payloads
      ▼
[Celery/Worker Entry Points]
```

| Component | Module | Role in persistent optimisation |
| --- | --- | --- |
| `InMemoryScheduler` | `dependencies.py` | Accepts jobs from the API, records status, and emits submission progress updates so clients can resume interrupted workflows.【F:src/ai_model_ops/dependencies.py†L118-L214】 |
| Worker task shims | `scheduler/tasks.py` | Build pipelines with shared settings, checkpoint managers, and registries before executing training or optimisation jobs.【F:src/ai_model_ops/scheduler/tasks.py†L1-L63】 |
| Event publisher | `dependencies.py` | Streams progress/result payloads to Redis-backed channels, enabling eventual consistency between API, workers, and consumers.【F:src/ai_model_ops/dependencies.py†L86-L104】【F:src/ai_model_ops/dependencies.py†L480-L517】 |

Workers reconstruct the same dependency graph as the API, ensuring resumed jobs reuse identical settings, artifact paths, and result channels.

## Dependency Container and Settings

The `_Container` singleton initialises `AiModelOpsSettings`, `InMemoryScheduler`, `StructuredEventPublisher`, and news integration bridges with configuration loaded from YAML/env overrides.【F:src/ai_model_ops/dependencies.py†L118-L517】 Key settings include:

- **Artifact base path** – `settings.artifact_base_path` controls where checkpoints and hyperparameter metadata are stored locally (`artifacts/…`).【F:src/ai_model_ops/dependencies.py†L431-L474】 The `CheckpointManager` reuses this base across all pipelines.【F:src/ai_model_ops/scheduler/tasks.py†L24-L38】
- **Service registry** – `ServiceRegistrySettings` toggles registration, Redis namespace keys, and container metadata so local deployments announce availability without external dependencies.【F:src/ai_model_ops/dependencies.py†L44-L117】【F:src/ai_model_ops/dependencies.py†L403-L474】
- **Redis channels** – `progress_channel` and `result_channel` names are propagated to publishers and service metadata, ensuring consumers subscribe to the correct local streams.【F:src/ai_model_ops/dependencies.py†L86-L117】【F:src/ai_model_ops/application.py†L118-L213】

## Trend Probability Pipelines

```
[TrendModelRegistry]
      ▲        ▲
      │        │
TrainingPipeline ──┐
      │            │ reuse settings & checkpoints
      ▼            │
HyperparameterPipeline ─┘
```

| Pipeline | Module | Highlights |
| --- | --- | --- |
| Training | `pipelines/training_pipeline.py` | Wraps the default trend probability training stages, recording job durations and persisting checkpoints for restarts. Uses `TrendModelRegistry` for activation-ready artefacts.【F:src/ai_model_ops/pipelines/training_pipeline.py†L1-L61】 |
| Hyperparameter search | `pipelines/hyperparam_pipeline.py` | Explores candidate grids, checkpoints intermediate trials, publishes incremental progress, and optionally launches a follow-up training run with the best parameters to keep optimisation continuous.【F:src/ai_model_ops/pipelines/hyperparam_pipeline.py†L1-L211】 |
| Worker integration | `scheduler/tasks.py` | Rehydrates both pipelines inside Celery workers so optimiser and trainer share the same registry, event channels, and checkpoint directories.【F:src/ai_model_ops/scheduler/tasks.py†L24-L63】 |

These pipelines guarantee that trend probability models evolve continuously: hyperparameter sweeps feed directly into retraining, while checkpoints let runs pick up after interruptions.

## Local-First Deployment Considerations

1. **Service discovery via Redis** – The application optionally boots a `RedisClientManager`, registers itself with `ServiceRegistrar`, and publishes metadata (REST base URL, Redis channels, restart hints) suitable for colocated services that rely on Redis as a lightweight registry.【F:src/ai_model_ops/application.py†L1-L279】
2. **In-memory fallbacks** – Development defaults include in-memory scheduler, registry, and event publisher so teams can iterate without external infrastructure while keeping consistent interfaces.【F:src/ai_model_ops/dependencies.py†L86-L214】
3. **Artifact paths and caching** – Local paths (`artifacts/`, `data/cache/trend`) ensure checkpoints, datasets, and signal caches live on shared volumes that both API and workers can mount.【F:src/ai_model_ops/dependencies.py†L44-L117】【F:src/ai_model_ops/dependencies.py†L431-L474】
4. **Trend model coupling** – The pipelines import `src.ai.trend_probability` trainers, dataset managers, and registry helpers so every deployment—local or clustered—produces model artefacts compatible with downstream trend-based strategies.【F:src/ai_model_ops/pipelines/training_pipeline.py†L1-L61】【F:src/ai_model_ops/pipelines/hyperparam_pipeline.py†L1-L211】

By combining Redis-backed service registration, consistent artifact directories, and shared trend model registries, the AI Model Ops service maintains persistent optimisation loops even when running on a single host.
