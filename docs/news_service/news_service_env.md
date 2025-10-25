# News Service Environment Configuration

This guide describes how the News Service uses YAML-based environment definitions and generated `.env` files. It outlines the configuration parameters for ingestion, caching, publishing, and registry components, and provides advice for adapting the environment between local development and Docker deployments. The News Service shares several dependencies with the AI Model Ops stack—following the practices documented here ensures seamless integration across both systems.

## Environment Definition Files

Environment variables are primarily maintained in YAML manifests under `config/news_service/environments/`. Each manifest represents a target deployment (for example `local.yml`, `docker.yml`, or `staging.yml`) and is the source of truth for generating runtime `.env` files.

### Ingestion Parameters

| Key | Description |
| --- | ----------- |
| `ingestion.poll_interval_seconds` | Controls how often the ingestion worker polls upstream feeds. Shorter intervals speed up freshness but increase API utilization. |
| `ingestion.batch_size` | Maximum number of items pulled per poll. Tune for upstream rate limits and downstream processing throughput. |
| `ingestion.source_credentials_path` | Path to credentials used by connectors. Keep paths consistent with AI Model Ops credential volumes to enable cross-service secret reuse. |

### Cache Parameters

| Key | Description |
| --- | ----------- |
| `cache.backend` | Currently `redis`. Must match the AI Model Ops cache backend to support shared cache features such as deduplication. |
| `cache.redis_url` | Redis endpoint used for caching enriched articles and metadata. |
| `cache.ttl_seconds` | Default TTL for cached responses. Tune carefully when switching between local and Docker runs (see guidance below). |
| `cache.namespace` | Logical namespace prefix for keys. Align with AI Model Ops namespaces to prevent cross-service key collisions. |

### Publisher Parameters

| Key | Description |
| --- | ----------- |
| `publisher.enabled` | Toggles whether processed news is published to downstream queues. Ensure this mirrors AI Model Ops publishing expectations to keep pipelines synchronized. |
| `publisher.topic` | The queue or topic name for outbound payloads. |
| `publisher.batch_max_bytes` | Upper bound for payload size per publish call. Keep consistent with AI Model Ops batch limits to avoid downstream rejections. |
| `publisher.retry_policy` | Structured object controlling retries (max attempts, backoff). |

### Registry Parameters

| Key | Description |
| --- | ----------- |
| `registry.enabled` | Enables registration of processed articles into the shared Model Ops registry. Disable in isolated local runs if the registry service is unavailable. |
| `registry.endpoint` | Base URL of the registry API. Should point to the shared endpoint managed by AI Model Ops in integrated environments. |
| `registry.api_key` | Credential for authenticated registry writes. Inherit from the shared secrets bundle managed by AI Model Ops. |
| `registry.sync_interval_seconds` | Periodic sync cadence for reconciling registry state. |

## Generating and Updating `.env` Files

1. **Select the manifest**: Choose the YAML file that matches your target environment (`local.yml`, `docker.yml`, etc.).
2. **Run the generator script**: From the repository root execute:
   ```bash
   python scripts/generate_env.py news_service --manifest config/news_service/environments/<manifest>.yml --output .env.news_service
   ```
   The script merges shared variables from `_env_shared.py`, ensuring News Service stays aligned with AI Model Ops dependencies.
3. **Commit or distribute**: Check generated files into the appropriate deployment channel (usually excluded from Git, but distributed via CI/CD secrets). Regenerate whenever YAML manifests change.
4. **Automated refresh**: CI pipelines should invoke the same generator whenever YAML manifests or shared environment definitions are modified. This keeps News Service and AI Model Ops configurations synchronized.

## Local Development vs. Docker Deployments

| Concern | Local Guidance | Docker Guidance |
| ------- | -------------- | --------------- |
| Cache TTL | Use shorter `cache.ttl_seconds` (e.g., 30–60s) to observe rapid iteration without manual cache clears. | Increase TTL to production values to avoid unnecessary cache churn; ensure Redis resources are sized appropriately. |
| Registry Toggles | Set `registry.enabled=false` when the AI Model Ops registry is not running locally, or when working offline. | Enable the registry and point `registry.endpoint` at the shared service. Confirm connectivity before deployment. |
| Redis Endpoints | Point `cache.redis_url` to `redis://localhost:<port>` when running a local Redis instance or using `docker-compose`. | Use service discovery or environment-specific hostnames (e.g., `redis://redis:6379`) that match the Docker network. Ensure credentials align with AI Model Ops expectations. |

When switching between local and Docker contexts, regenerate `.env` files using the manifest that reflects the new context to keep environment variables synchronized.

## Shared Dependencies with AI Model Ops

The News Service shares several foundational components with the AI Model Ops platform:

- **Redis Cache**: Both services rely on the same Redis-compatible features for caching and deduplication. Use consistent `cache.backend` and namespace settings.
- **Registry API**: Processed news entries are stored in the shared registry maintained by AI Model Ops. Align registry endpoints, authentication keys, and sync policies across services.
- **Event Publishing**: Publisher settings (topics, batch sizing, retry policies) mirror the AI Model Ops ingestion expectations to ensure downstream consumers handle news updates seamlessly.
- **Shared Environment Utilities**: `_env_shared.py` provides base environment values (logging, observability, common secrets). The generator script merges these into the News Service `.env`, guaranteeing parity with AI Model Ops deployments.

Following these conventions allows the News Service to operate as a first-class data provider within the broader AI Model Ops ecosystem.
