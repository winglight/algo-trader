# AI Model Ops Integration Guide

## Overview
This document outlines how the AI model operations stack coordinates news-driven model activation, request brokering, and queued job execution in the production environment. It also highlights the runtime dependencies required for stable online execution.

## News Model Activation and Fusion Defaults
When breaking-news signals are ingested, the news activation service evaluates the relevance scores against existing market contexts. Activations that exceed the configured thresholds are published as `news.activation` events. The fusion engine consumes these events to recalibrate the default signal blend, temporarily boosting weights for responsive strategies while damping long-horizon models. This feedback loop ensures that the fusion defaults reflect the most recent market regime without requiring manual intervention.

Key steps:
- News ingestion pipelines emit enriched activation payloads with topic, urgency, and impact attributes.
- The activation handler pushes the payloads onto the `redis://events:6379/news.activation` channel.
- Fusion defaults are recomputed by applying weight multipliers declared in the service registry profile for each model.
- Updated defaults are persisted back into the configuration store and broadcast to downstream consumers via the `fusion.defaults.updated` stream.

## Gateway Proxy Routing
The AI gateway provides a single entry point for synchronous prediction and asynchronous job submissions. It terminates client authentication, enriches requests with tenant metadata, and routes them to the appropriate backend.

Routing workflow:
1. Incoming REST or WebSocket requests hit the gateway, which validates tokens using the service registry's identity provider URL.
2. The gateway inspects the `model_group` field. Low-latency predictions are proxied to the dedicated inference pods, while batch jobs are enqueued for the scheduler cluster.
3. For proxying, the gateway resolves service endpoints from the registry (`consul://registry:8500/services/ai-*`). Circuit breaker and retry policies are applied before forwarding.
4. Response payloads are normalized into the platform-wide schema and returned to the client.

## Scheduler Queue Consumption
Batch executions rely on Celery workers backed by Redis queues. The scheduler component accepts job submissions, serializes task metadata, and enqueues them for workers.

Processing steps:
- Scheduler receives job requests (either directly or via the gateway) and stores state in the `model_jobs` table.
- Tasks are published to the `celery` Redis queue with routing keys derived from the model family.
- Celery workers start with the `scripts/celery_worker.py` entry point, loading configuration from environment secrets and the service registry.
- Workers acknowledge jobs, stream progress events, and persist results before emitting completion signals.

## Sequence Diagrams

### Job Submission Lifecycle
```mermaid
sequenceDiagram
    participant Client
    participant Gateway
    participant Scheduler
    participant Redis
    participant Worker

    Client->>Gateway: Submit batch job request
    Gateway->>Scheduler: Forward validated job payload
    Scheduler->>Redis: Enqueue task on Celery queue
    Worker-->>Redis: Poll for tasks
    Worker->>Scheduler: Acknowledge task receipt
    Worker->>Worker: Execute model batch inference
    Worker->>Scheduler: Persist results metadata
    Scheduler-->>Gateway: Notify completion
    Gateway-->>Client: Send job completion response
```

### Progress and Result Events
```mermaid
sequenceDiagram
    participant Worker
    participant Redis
    participant EventBus
    participant Client

    loop Task execution
        Worker->>Redis: Publish progress update (news.activation.job:progress)
        Redis->>EventBus: Stream progress event to WebSocket topic
        EventBus-->>Client: Push incremental progress payload
    end
    Worker->>Redis: Publish final result event
    Redis->>EventBus: Broadcast completion message
    EventBus-->>Client: Deliver result notification
```

### Activation Feedback Loop
```mermaid
sequenceDiagram
    participant NewsIngest
    participant ActivationSvc
    participant Redis
    participant FusionEngine
    participant Registry

    NewsIngest->>ActivationSvc: Enriched news signal
    ActivationSvc->>Redis: Publish news.activation event
    Redis->>FusionEngine: Deliver activation payload
    FusionEngine->>FusionEngine: Recompute model weights
    FusionEngine->>Registry: Update fusion defaults profile
    Registry->>Redis: Emit fusion.defaults.updated notification
    Redis-->>ActivationSvc: Confirm update propagation
```

## Operational Dependencies
To maintain stable online execution, ensure the following dependencies are satisfied:

- **Redis Channels:** Redis must expose both the Celery task queues and pub/sub channels (`news.activation`, `fusion.defaults.updated`, and progress topics). Connection settings are sourced from `REDIS_URL` environment variables shared across services.
- **Service Registry:** The registry (Consul or equivalent) must register gateway, scheduler, worker, and fusion services with up-to-date health checks. Endpoint resolution and configuration overlays rely on these entries.
- **Celery Worker Startup:** Celery workers should be orchestrated with readiness probes that wait for registry connectivity and configuration hydration before subscribing to queues. Use the provided startup script to load credentials, apply feature flags, and start the worker pool with autoscaling enabled.

## Additional Notes
- Coordinate maintenance windows to avoid simultaneous downtime of Redis and the registry, which would stall both activation feedback and queue consumption.
- Monitor activation throughput metrics to tune fusion default decay rates and prevent runaway weight amplification.

