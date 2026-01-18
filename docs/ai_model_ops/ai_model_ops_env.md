# AI Model Ops environment reference

This guide explains how to generate the AI Model Ops service `.env` file, how
its values relate to the YAML configuration that powers workers, and which
settings control Redis/service registry integration, artifact storage, and
long-running optimisation behaviour.

## Inputs: YAML configuration and environment variables

The service keeps its canonical defaults in
[`config/ai_model_ops.yml`](../../config/ai_model_ops.yml). That file defines the
namespace, messaging channels, artifact paths, registry defaults, and the
`scheduler` block that Celery workers read for broker/result backend URLs,
queue names, timeout limits, and `worker_concurrency`.

A Compose-specific override lives in
[`config/ai_model_ops.compose.yml`](../../config/ai_model_ops.compose.yml) and is
selected when `AI_MODEL_OPS_CONFIG` points to it (for example in docker-compose
manifests). Keeping local development aligned with worker nodes is a matter of
pointing both the API process and Celery workers at the same YAML file via the
`AI_MODEL_OPS_CONFIG` environment variable so they load identical scheduler and
queue settings. When the variable is absent, the code falls back to
`config/ai_model_ops.yml`.

Environment values come from three places when generating the `.env` file:

1. The template at `config/ai_model_ops_service.env.example`.
2. The root project `.env` file, whose values override the template.
3. Real-time environment variables exported in the shell. These win over both
   the template and `.env` when present, allowing ad-hoc overrides for CI or
   local experiments.

The generator also pulls shared keys (`LOG_DIR`, `LOG_LEVEL`, `LOG_STREAM`,
`REDIS_URL`) from the global environment helpers so that cross-service logging
and Redis endpoints stay consistent.

## Generated environment keys

Running the generator renders `config/ai_model_ops_service.env` with the
following sections:

* **Messaging channels** – `AI_MODEL_OPS_PROGRESS_CHANNEL` and
  `AI_MODEL_OPS_RESULT_CHANNEL`, drawn from `AiModelOpsSettings` to keep the API
  and workers in sync.
* **Training defaults** – `AI_MODEL_OPS_ARTIFACT_BASE_PATH`,
  `AI_MODEL_OPS_DEFAULT_RESOURCE_TEMPLATE`, and
  `AI_MODEL_OPS_DEFAULT_HYPERPARAM_ALGORITHM`. These control where model
  artifacts land on disk (relative to the repository or mounted volume) and
  which resource profile and hyper-parameter search algorithm the API selects
  when a request omits them.
* **Service registry** – the `AI_MODEL_OPS_SERVICE_REGISTRY_*` block configures
  how the service announces itself (name, scheme, host/port) and interacts with
  the Redis-backed registry (heartbeat cadence, registration attempts, restart
  hints, Docker metadata). Setting `AI_MODEL_OPS_SERVICE_REGISTRY_ENABLED=false`
  turns off registration entirely.
* **Market data integration** – `AI_MODEL_OPS_MARKET_DATA_BASE_URL` points the
  training service at the upstream market data API. When provided the API
  downloads historical bars for each training request and fills
  `train_records`/`validation_records` so workers do not have to fabricate
  synthetic samples. `AI_MODEL_OPS_MARKET_DATA_TIMEOUT` controls the HTTP
  timeout, while `AI_MODEL_OPS_MARKET_BACKFILL_ENABLED` and
  `AI_MODEL_OPS_MARKET_BACKFILL_ENDPOINT` toggle automatic backfill submission
  via the `/data/market/backfill` endpoints. Supply
  `AI_MODEL_OPS_MARKET_BACKFILL_TOKEN` if the endpoint requires bearer
  authentication.
* **Logging** – `LOG_DIR`, `LOG_LEVEL`, and `LOG_STREAM` mirror other services.
* **Redis connectivity** – `REDIS_URL` is the shared default. Two additional
  keys, `AI_MODEL_OPS_REDIS_URL` and `AI_MODEL_OPS_AUTO_CONFIGURE_REDIS`, allow
  the service to connect to an alternate Redis instance or skip automatic
  bootstrap.

The script computes channel names, artifact paths, and service registry values
from `AiModelOpsSettings` so that defaults remain consistent with the Python
configuration used by FastAPI and worker code. Any values already present in the
root `.env` file or exported in the shell will override these computed defaults
before the file is written.

## Historical data bootstrap

Setting `AI_MODEL_OPS_MARKET_DATA_BASE_URL` enables a pre-flight step inside the
`/ai-model-ops/train_jobs` endpoint and worker tasks. The resolver calls
`MarketDataServiceClient.fetch_historical()` to assemble the requested dataset,
splitting it into `train_records` and `validation_records` before the job is
submitted to the scheduler. When the upstream cache is incomplete or
unreachable, the resolver falls back to the legacy synthetic generator so the
pipeline continues to function. The generated metadata is stored in the
`data_fetch` field, making it easier to inspect which source served each job.

When `AI_MODEL_OPS_MARKET_BACKFILL_ENABLED=1` the resolver also monitors the
availability response. Detected gaps trigger a POST to
`AI_MODEL_OPS_MARKET_BACKFILL_ENDPOINT` (defaulting to `/data/market/backfill`)
so the market service can enqueue a refresh job. Provide
`AI_MODEL_OPS_MARKET_BACKFILL_TOKEN` if the endpoint expects a bearer token. The
backfill trigger fires only when the remote dataset cannot satisfy the requested
time window, ensuring synthetic data remains a last resort instead of the
default.

## Redis and service registry expectations

By default the generator assumes a Redis instance is reachable at
`redis://127.0.0.1:6379/0`, which matches both the `.env` template and the
`scheduler.broker_url` in `config/ai_model_ops.yml`. If you rely on the service
registry to share environment overrides across services, ensure
`AI_MODEL_OPS_SERVICE_REGISTRY_ENABLED` remains true and that the key, scheme,
host, and port match the registry deployment. Disabling the registry or pointing
at a different Redis URL is a viable strategy for isolated development runs, but
all workers that should participate in the same job queue must share matching
Redis broker and result backend URLs.

## Running the generator

Generate or refresh the environment file with:

```bash
python scripts/env/generate_ai_model_ops_env.py
```

The command writes `config/ai_model_ops_service.env` next to the template. Use
`--output` to place it elsewhere and `--overwrite` when regenerating an existing
file.

To validate the runtime environment at the same time, append `--check`. This
collects system information (CPU, memory, GPU/CUDA), checks Redis/MariaDB/AI
Model Ops registry endpoints defined in `config/models/dependencies.yaml`,
verifies Python imports for each model family and writes a structured report to
`config/env_check_report.json` (override with `--output-report`):

```bash
python scripts/env/generate_ai_model_ops_env.py --check --overwrite --models tft patchtst
```

The JSON report feeds into `scripts/ai/bootstrap_models.sh`, which highlights
missing drivers or Python packages after installing the per-model requirement
files in `requirements/models/`.

To override values during generation, set them in the project `.env` file or
export them in the shell before running the script:

```bash
export AI_MODEL_OPS_ARTIFACT_BASE_PATH=/mnt/shared/artifacts
python scripts/env/generate_ai_model_ops_env.py --overwrite
```

Alternatively, edit the resulting file manually after generation. Because the
workers also honour the YAML configuration referenced by `AI_MODEL_OPS_CONFIG`,
keep your local `.env` and the workers' environment files in sync so that queue
names, Redis endpoints, and registry settings match on both sides.

## Concurrency and long-running optimisation knobs

Long-running optimisation jobs are orchestrated by the Celery scheduler using
values in the `scheduler` section of the YAML configuration. Important knobs
include:

* `scheduler.worker_concurrency` – number of optimisation tasks that can run in
  parallel on a worker. Increase this when scaling out GPUs/CPUs; decrease it to
  avoid resource contention.
* `scheduler.task_soft_time_limit` and `scheduler.task_time_limit` – per-task
  soft and hard limits (in seconds) that guard against runaway optimisation
  runs.
* `scheduler.broker_url` / `scheduler.result_backend` – point these at the Redis
  cluster that coordinates job dispatch. Using the same values in both the API
  `.env` and worker YAML keeps distributed runs consistent.

Adjust these values in `config/ai_model_ops.yml` (or its Compose variant) and
regenerate the environment file so that everyone adopts the updated Redis and
registry parameters. This ensures local orchestration matches the behaviour in
production or integration environments.
