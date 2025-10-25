# News Service Integration Guide

## Overview
This guide explains how the news sentiment service distributes signals through Redis, how the AI Model Ops stack consumes activations, and how the gateway proxies external requests into the platform. It also covers operational practices for keeping the activation bridge consistent across deployments.

## Signal and Activation Flow Through Redis
1. **Signal publication** – The inference router warms the requested sentiment model, runs predictions, caches the results, and optionally streams each signal via the configured publisher.【F:src/news_service/inference/router.py†L45-L74】
2. **Redis channel selection** – The publisher writes prediction payloads and activation notices to dedicated Redis channels. The activation channel defaults to `news_service.model.activated` and can be overridden in configuration files such as `config/news_service.yml` or environment variables consumed during app start-up.【F:src/news_service/background/publisher.py†L22-L41】【F:src/news_service/config.py†L149-L151】【F:config/news_service.yml†L1-L20】
3. **Runtime configuration** – During application start-up the service resolves Redis connectivity from `NEWS_SERVICE_REDIS_URL`, builds the channel map exposed in the service registry, and keeps the client pool in application state for request handlers and background workers.【F:src/news_service/application.py†L60-L209】
4. **Activation emission** – Activating a model version clears cached predictions and publishes a `model_activation` payload on the activation channel, enabling downstream consumers to react immediately.【F:src/news_service/inference/router.py†L94-L109】【F:src/news_service/background/publisher.py†L33-L41】

Redis therefore acts as the transport for both live sentiment signals and activation notices, ensuring that other services receive timely updates without polling.

## AI Model Ops Consumption Path
1. **Activation bridge** – The AI Model Ops container initialises a `NewsActivationBridge` that subscribes to the same activation channel as the news service. Incoming events update the in-memory catalog’s active version if that version has already been registered.【F:src/ai_model_ops/dependencies.py†L489-L546】【F:src/ai_model_ops/news_integration.py†L27-L117】
2. **Catalog enforcement** – API endpoints validate requested news model versions against the catalog. If fusion defaults request a version that has not been registered, the handler falls back to the active version set by the activation bridge to keep responses consistent.【F:src/ai_model_ops/api.py†L31-L64】
3. **Activation API** – Operators can promote a registered version through the `/ai-model-ops/news-models/{version}/activate` endpoint, which delegates to the same bridge used for Redis events. This keeps manual activations and automated events aligned.【F:src/ai_model_ops/api.py†L390-L447】

Together these components ensure that Redis activations from the news service are reflected in AI Model Ops’ response payloads and fusion defaults.

## Gateway Proxy Routing
The AI gateway normalises external traffic before it reaches AI Model Ops. It authenticates incoming REST and WebSocket requests, inspects model routing metadata, and proxies each request to the appropriate backend service using registry lookups and resiliency policies. This lets clients access the news inference API and AI Model Ops endpoints through a single ingress while preserving per-service scaling policies.【F:docs/ai_model_ops/ai_model_ops_integration.md†L16-L22】

## Sequence Diagrams

### Ingestion → Prediction → Activation Loop
```mermaid
sequenceDiagram
    participant Source as News Source
    participant Ingestor as NewsIngestor
    participant Repo as Repository
    participant API as Inference API
    participant Predictor
    participant Redis
    participant Ops as AI Model Ops

    Source->>Ingestor: Raw news batch
    Ingestor->>Repo: Normalised items stored【F:src/news_service/background/ingestor.py†L35-L84】
    API->>Repo: Resolve active model version【F:src/news_service/inference/router.py†L55-L61】
    API->>Predictor: Warm & score batch【F:src/news_service/inference/router.py†L62-L64】
    API->>Redis: Publish prediction payloads (type=prediction)【F:src/news_service/background/publisher.py†L30-L38】
    API->>Redis: Publish activation notice on model switch【F:src/news_service/inference/router.py†L107-L109】
    Redis-->>Ops: Deliver model_activation event
    Ops->>Ops: Activation bridge marks catalog active version【F:src/ai_model_ops/news_integration.py†L105-L117】
    Ops->>Clients: Serve updated fusion defaults【F:src/ai_model_ops/api.py†L45-L64】
```

### Registering Models With AI Model Ops
```mermaid
sequenceDiagram
    participant Curator
    participant Gateway
    participant OpsAPI as AI Model Ops API
    participant Catalog

    Curator->>Gateway: POST /ai-model-ops/news-models/register
    Gateway->>OpsAPI: Proxy validated request【F:docs/ai_model_ops/ai_model_ops_integration.md†L16-L22】
    OpsAPI->>Catalog: Register metadata & label template【F:src/ai_model_ops/api.py†L390-L433】
    OpsAPI-->>Gateway: Return registration response
    Gateway-->>Curator: Surface model_id & active flag
    Curator->>Gateway: POST /ai-model-ops/news-models/{version}/activate
    Gateway->>OpsAPI: Forward activation request
    OpsAPI->>Catalog: Mark version active via activation bridge【F:src/ai_model_ops/api.py†L433-L447】
    Catalog->>Curator: Active version exposed in listings【F:src/ai_model_ops/news_integration.py†L27-L92】
```

## Operational Notes for Activation Bridge Consistency
- **Channel parity** – Verify that both services reference the same activation channel string in their configuration. Mismatched channels prevent Redis events from updating the catalog, leaving fusion defaults stale.【F:src/news_service/config.py†L149-L151】【F:src/ai_model_ops/dependencies.py†L489-L514】
- **Registration before activation** – The bridge ignores activation events for unknown versions. Ensure deployment pipelines register the version via `/news-models/register` before allowing the news service to publish an activation for it.【F:src/ai_model_ops/news_integration.py†L106-L114】
- **State resets** – When recycling the AI Model Ops container, clear the in-memory catalog to avoid dangling active versions. The dependency container exposes `clear()`/reset hooks used by tests; mirror this behaviour in lifecycle scripts so the bridge always reflects Redis reality after restarts.【F:src/ai_model_ops/news_integration.py†L27-L78】【F:src/ai_model_ops/dependencies.py†L514-L545】
- **Redis availability** – Monitor the health endpoint (`/healthz`) on the news service. It reports Redis readiness, allowing orchestrators to halt traffic or trigger failovers before activation events are lost.【F:src/news_service/application.py†L218-L233】

Maintaining these practices keeps Redis streams, AI Model Ops catalog state, and gateway responses aligned during deployments and failovers.
