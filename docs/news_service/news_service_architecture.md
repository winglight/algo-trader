# News Service Architecture Overview

This document outlines the architecture of the news service, focusing on ingestion, in-memory storage, inference, and API exposure. It also highlights lifecycle considerations for Redis-backed caches and service registry integration.

## Ingestion Flow

1. **Publisher onboarding** – External news publishers deliver payloads via REST webhooks or managed event channels (e.g., Kafka topics).
2. **Payload normalization** – A normalizer converts heterogeneous publisher payloads into a canonical `NormalizedArticle` model, handling deduplication keys and publisher metadata.
3. **Enrichment pipeline** – Enriched with language detection, relevance scoring, and ticker extraction; optional async lookups augment context.
4. **Routing to storage** – Normalized articles are pushed to the in-memory repository through the dependency container and mirrored to Redis for durability.
5. **Event notifications** – After persistence, change events are published to subscribers (strategy engine, alerting service) through dedicated channels.

```mermaid
digraph ingestion_flow {
  rankdir=LR;
  Publishers -> Normalizer -> "Enrichment Workers" -> "In-memory Repository";
  "In-memory Repository" -> "Redis Cache";
  "In-memory Repository" -> "Downstream Subscribers";
}
```

### Publisher Interfaces

| Interface | Protocol | Auth | Payload Format | Notes |
|-----------|----------|------|----------------|-------|
| REST Webhook | HTTPS POST | HMAC signature | JSON | Synchronous acknowledgement, retries on 5xx |
| Event Channel | Kafka topic | SASL/OAuth | Avro/JSON | Long-lived channel, deduplicated via message keys |
| Batch Drop | S3 + manifest | IAM role | NDJSON | Triggered by scheduler, ingested in bulk |

## In-Memory Repository

The repository is a transient layer for low-latency reads and rapid writes:

- Implemented as a thread-safe store keyed by article ID with TTL eviction hooks.
- Wraps Redis cache to persist hot items and support horizontal scaling.
- Exposes stream cursors for downstream consumers to process incremental updates.

### Cache Topology

| Component | Responsibility | Data Retention | Replication |
|-----------|----------------|----------------|-------------|
| Redis Primary | Authoritative cache for recent articles | 24 hours | Master |
| Redis Replica | Read-heavy consumers | 24 hours | Async replica |
| Local LRU Cache | Ultra-low latency fallback | 2 hours | None |

## Inference Stack

1. **Feature extraction** – Pulls text, metadata, and historical sentiment from the in-memory repository.
2. **Model serving** – Routes requests to a Triton or custom FastAPI inference microservice hosting the NLP models.
3. **Scoring and tagging** – Applies sentiment, topic, and impact scores; stores derived features back into the repository.
4. **Feedback loop** – Collects performance metrics via Prometheus, used to retrain or fine-tune models.

```mermaid
digraph inference {
  rankdir=LR;
  "In-memory Repository" -> "Feature Builder" -> "Model Serving" -> "Scoring" -> "Repository Updates";
  "Scoring" -> "Metrics Collector";
}
```

## API Routers

- `news.router` – Read APIs for paginated article feeds, filtering by ticker, sector, or sentiment.
- `publish.router` – Authenticated endpoints allowing internal systems to push articles or corrections.
- `health.router` – Exposes liveness and readiness, verifying Redis connectivity and registry presence.

Routers depend on the shared dependency container, which injects repositories, cache clients, and model adapters.

### Dependency Container Layout

| Provider | Description | Bound Interfaces |
|----------|-------------|------------------|
| `NewsRepositoryProvider` | Initializes in-memory repository and Redis client pool | `NewsRepository`, `CacheClient` |
| `InferenceProvider` | Wraps gRPC/HTTP clients to model serving stack | `InferenceService` |
| `PublisherRegistryProvider` | Manages publisher metadata and credentials | `PublisherRegistry` |
| `MetricsProvider` | Configures Prometheus client and tracing hooks | `MetricsCollector` |

## FastAPI Lifecycle Hooks

### Startup

1. Connect to Redis and warm up key caches (publisher metadata, hot tickers).
2. Register service instance with the registry (Consul/etcd) including heartbeat interval.
3. Preload ML model metadata and test inference health checks.

### Shutdown

1. Flush in-memory buffer to Redis to prevent data loss.
2. Deregister instance from the registry and stop heartbeat emitters.
3. Close async tasks (ingestion workers, event channels) gracefully.

## Assumptions for Long-lived Operations

- **Event Channels** – Kafka topics are retained for 7 days with idempotent producers; consumers must commit offsets after processing.
- **Registry Heartbeat** – Service emits heartbeats every 15 seconds with a 45-second TTL; missed heartbeats trigger automated failover.
- **Cache Durability** – Redis snapshotting occurs every 5 minutes with AOF for crash recovery; short outages rely on local cache until Redis returns.
- **Ingress Throughput** – System sized for peak bursts of 2,000 msgs/sec; ingestion workers scale horizontally via autoscaling rules.

These assumptions should be validated in staging environments and revisited before production deployment.
