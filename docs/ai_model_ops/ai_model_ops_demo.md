# AI Model Ops Demo Walkthrough

This guide demonstrates how to exercise the AI Model Ops stack locally, from bootstrapping environment variables to monitoring job progress events. It is optimised for repeatable automation loops so you can keep optimisation pipelines running continuously on a developer workstation.

## 1. Generate the environment configuration

Use the helper generator to materialise a `.env` file that both the API and Celery workers will read:

```bash
poetry run python scripts/env/generate_ai_model_ops_env.py --output config/ai_model_ops_service.env
```

The script mirrors the defaults defined by `AiModelOpsSettings` in [`src/ai_model_ops/dependencies.py`](../../src/ai_model_ops/dependencies.py). Re-run it whenever you tweak Redis, database, or artifact settings so every process consumes the same configuration.

> **Tip:** Source the file inside your terminal session (`set -a && source config/ai_model_ops_service.env && set +a`) to avoid duplicating variables across multiple shells.

## 2. Start the API and background workers

Launch the FastAPI surface and at least two workers — one dedicated to training jobs, one to optimisation jobs. Reuse `tmux` panes or background `&` processes to keep them alive:

```bash
# Terminal 1 – HTTP API
poetry run uvicorn src.ai_model_ops.main:app --port 8106

# Terminal 2 – training queue
poetry run python scripts/ai/ai_model_ops_worker.py --queues ai_model_ops.train --concurrency 2

# Terminal 3 – optimisation queue
poetry run python scripts/ai/ai_model_ops_worker.py --queues ai_model_ops.optimize --concurrency 1
```

Both workers load the same `.env` file so checkpoint directories, Redis channels, and model registry settings stay consistent with the API.

## 3. Submit a sample training job

With the API live, send a training request that exercises data ingestion, Bayesian neural network, reinforcement learning, and evaluation stages:

```bash
curl -X POST http://localhost:8106/ai-model-ops/train_jobs \
  -H 'Content-Type: application/json' \
  -d '{
        "symbol": "MNQ",
        "timeframe": "1h",
        "start_at": "2024-01-01T00:00:00Z",
        "end_at": "2024-02-01T00:00:00Z",
        "features": ["ohlcv", "returns"],
        "synthetic_rows": 2048,
        "fusion": {"enable_news_features": true, "strategy": "late"}
      }'
```

Record the returned `job_id`. The scheduler enqueues `run_training_job`, which persists checkpoints under `artifacts/<job_id>` and publishes structured events via `ai_model_ops.progress`.

## 4. Submit a follow-up optimisation job

Hyper-parameter optimisation builds on the training pipeline. Target the `job_id` you captured above and describe the search space:

```bash
curl -X POST http://localhost:8106/ai-model-ops/optimize_jobs \
  -H 'Content-Type: application/json' \
  -d '{
        "base_job_id": "<TRAIN_JOB_ID>",
        "search_space": {
          "algorithm": "grid",
          "parameters": {
            "learning_rate": [0.0005, 0.001, 0.002],
            "dropout": [0.1, 0.2],
            "use_layer_norm": [true, false]
          }
        },
        "fusion": {"enable_news_features": false}
      }'
```

Replace `<TRAIN_JOB_ID>` with the identifier from the previous step. Optimisation workers emit their own progress events with `job_type="optimize"` so you can distinguish them downstream.

## 5. Inspect progress and result events

Use Redis Streams or pub/sub (depending on your configuration) to watch job execution. The default development profile publishes to Redis channels named in the `.env` file:

```bash
redis-cli SUBSCRIBE ai_model_ops.progress ai_model_ops.result
```

Each message is a JSON document summarising stage transitions, intermediate metrics, and final result payloads. Pipe the output through `jq` for readability:

```bash
redis-cli --raw SUBSCRIBE ai_model_ops.progress | jq -R 'fromjson?'
```

When jobs complete, checkpoints and metrics are also written to `artifacts/<job_id>/checkpoint.json` for offline inspection.

## 6. Validate end-to-end behaviour with automation

The repository ships with [`scripts/debug/loadtest_integration.py`](../../scripts/debug/loadtest_integration.py), which orchestrates batches of training and news-ingestion jobs. Run it after starting the API/workers to simulate continuous traffic:

```bash
poetry run python scripts/debug/loadtest_integration.py --train-jobs 4 --news-batches 6 --batch-size 20
```

The script prints job identifiers and aggregates result events, making it a quick regression check for local changes. Tweak the flags to stress specific queues or to validate bug fixes.

## 7. Keep optimisation loops running continuously

Automate local experimentation by scripting repeated submissions around the Redis event feed. For example, this shell loop fires grid-search batches and waits between iterations:

```bash
while true; do
  curl -s -X POST http://localhost:8106/ai-model-ops/optimize_jobs \
    -H 'Content-Type: application/json' \
    -d '{
          "search_space": {
            "algorithm": "grid",
            "parameters": {
              "learning_rate": [0.0008, 0.0012],
              "dropout": [0.15],
              "use_layer_norm": [true]
            }
          },
          "fusion": {"enable_news_features": false}
        }' \
    | jq -r '.job_id'

  echo "Sleeping before next optimisation cycle..."
  sleep 900

done
```

Pair the loop with `watch -n 10 redis-cli --csv XRANGE ai_model_ops.result - +` to capture completions. Because checkpoints persist to disk, you can interrupt and resume the loop without re-running completed trials.

## 8. Reset the environment between demo runs

To guarantee a clean slate before the next walkthrough:

```bash
rm -rf artifacts/*
poetry run python - <<'PY'
from src.ai_model_ops.dependencies import get_model_registry
get_model_registry().clear()
PY
```

This preserves your generated `.env` file while clearing checkpoints and registry state so subsequent demos behave deterministically.
