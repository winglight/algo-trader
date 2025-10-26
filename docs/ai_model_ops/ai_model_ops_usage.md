# AI Model Ops Usage Guide

This runbook summarises how to operate the AI Model Ops workflow end to end. It references the FastAPI surface defined in [`src/ai_model_ops/api.py`](../../src/ai_model_ops/api.py) and the runtime orchestration utilities in [`src/ai_model_ops/runtime`](../../src/ai_model_ops/runtime).

## End-to-end workflow

1. **Tweak service settings and environment**  
   Update configuration in [`config/ai_model_ops.yml`](../../config/ai_model_ops.yml) or generate local overrides with the helper CLI:  
   ```bash
   poetry run python scripts/generate_ai_model_ops_env.py --output config/ai_model_ops_service.env
   ```  
   The generator consumes [`AiModelOpsSettings`](../../src/ai_model_ops/dependencies.py) so any change to data paths, registry URIs, or progress/result channels will propagate to the API and Celery workers. When running the microservice directly, `scripts/backend.sh ai-model-ops` launches [`src.ai_model_ops.main:create_app`](../../src/ai_model_ops/main.py) on the configured port (default `8106`).

2. **Load or synthesise training data**  
   The `data` stage implemented by [`Trainer._data_stage`](../../src/ai/trend_probability/training/trainer.py) pulls cached rows through [`DatasetManager`](../../src/ai/trend_probability/data/dataset_manager.py) or synthesises them via `_generate_synthetic_records`. Submit a job with explicit dataset instructions and timeline bounds:  
   ```bash
   curl -X POST http://localhost:8106/ai-model-ops/train_jobs \
     -H 'Content-Type: application/json' \
     -d '{
           "symbol": "BTC-USDT",
           "timeframe": "1h",
           "start_at": "2024-01-01T00:00:00Z",
           "end_at": "2024-02-01T00:00:00Z",
           "features": ["ohlcv", "returns"],
           "synthetic_rows": 2048,
           "fusion": {"enable_news_features": true, "strategy": "late"}
         }'
   ```  
   If `train_records` or `validation_records` are omitted the stage expands synthetic rows deterministically, ensuring reproducibility when resuming from checkpoints.

3. **Run trainer stages (data → BNN → RL → evaluation)**  
   Stage sequencing is defined in [`Trainer.build_stage_definitions`](../../src/ai/trend_probability/training/trainer.py) and executed by [`TrainingRunner`](../../src/ai_model_ops/runtime/training_runner.py). The runner streams progress via [`StructuredEventPublisher`](../../src/ai_model_ops/runtime/event_publisher.py) so each stage emits metrics (row counts, BNN loss, RL policy reward, evaluation scores). Workers started with `python scripts/ai_model_ops_worker.py --queues ai_model_ops.train --concurrency 2` execute the Celery task [`run_training_job`](../../src/ai_model_ops/scheduler/tasks.py) which wraps `TrainingPipeline.run`.

4. **Capture outputs and checkpoints**  
   Checkpoints are managed by [`CheckpointManager`](../../src/ai_model_ops/runtime/checkpoint.py). Every completed stage writes metadata to `artifacts/<job_id>/checkpoint.json`, and result messages are published on the channels declared in [`AiModelOpsSettings`](../../src/ai_model_ops/dependencies.py). Subscribe locally using Redis Streams or the in-memory publisher to capture artefacts:  
   ```bash
   redis-cli SUBSCRIBE ai_model_ops.progress ai_model_ops.result
   ```  
   Structured events report stage status, metrics, and final `TrainingResult` payloads for downstream automation.

5. **Run hyper-parameter searches**  
   The optimisation flow is encapsulated by [`HyperparameterPipeline`](../../src/ai_model_ops/pipelines/hyperparam_pipeline.py), which evaluates cartesian products of the request `search_space` and records every trial. Trigger a search through the API:  
   ```bash
   curl -X POST http://localhost:8106/ai-model-ops/optimize_jobs \
     -H 'Content-Type: application/json' \
     -d '{
           "base_job_id": "train-job-id",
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
   Optimisation progress is published on the `hyperparam` stage with `job_type="optimize"`. When the search converges, the pipeline can automatically dispatch a follow-up training run through its injected [`TrainingPipeline`](../../src/ai_model_ops/pipelines/training_pipeline.py).

6. **Resume interrupted jobs**  
   `TrainingRunner.resume_from_checkpoint` and `HyperparameterPipeline.resume` consult checkpoint metadata and skip previously completed stages. While the public API exposes re-submission via `base_job_id`, local operators can resume directly against the pipelines:  
   ```bash
   poetry run python - <<'PY'
   from datetime import UTC, datetime, timedelta
   from src.ai_model_ops.scheduler.tasks import _build_training_pipeline
   pipeline = _build_training_pipeline()
   original_request = {
       "symbol": "BTC-USDT",
       "timeframe": "1h",
       "start_at": (datetime.now(UTC) - timedelta(days=7)).isoformat(),
       "end_at": datetime.now(UTC).isoformat(),
       "features": ["ohlcv"],
   }
   pipeline.resume("existing-job-id", original_request)
   PY
   ```  
   For optimisation jobs, replace `_build_training_pipeline()` with `_build_hyperparam_pipeline(_build_training_pipeline())` and call `resume`. Both flows reload progress from `CheckpointManager.get_stage_metadata` so only incomplete work is re-executed.

7. **Activate trained models**  
   Once evaluation metrics satisfy deployment criteria, push the model live through the activation API backed by [`ModelRegistryDependency`](../../src/ai_model_ops/dependencies.py):  
   ```bash
   curl -X POST http://localhost:8106/ai-model-ops/models/trend_probability/v1.2.3/activate \
     -H 'Content-Type: application/json' \
     -d '{"reason": "improved Sharpe ratio"}'
   ```  
   The registry writes metadata to `InMemoryModelRegistry` and emits `ai_model_ops.model.activated` events so dependent services (for example [`src.strategy_service.runtime.live_strategy_runner`](../../src/strategy_service/runtime/live_strategy_runner.py)) can hot-swap strategy versions.

## Automating iterative optimisation locally

1. Start the API and dedicated workers:
   ```bash
   poetry run uvicorn src.ai_model_ops.main:app --port 8106 &
   python scripts/ai_model_ops_worker.py --queues ai_model_ops.train --concurrency 2 &
   python scripts/ai_model_ops_worker.py --queues ai_model_ops.optimize --concurrency 1 &
   ```

2. Loop over candidate configurations to run repeated optimisation/training cycles:
   ```bash
   for lr in 0.0005 0.001 0.002; do
     curl -s -X POST http://localhost:8106/ai-model-ops/optimize_jobs \
       -H 'Content-Type: application/json' \
       -d "{\"search_space\": {\"algorithm\": \"grid\", \"parameters\": {\"learning_rate\": [$lr]}}, \"fusion\": {\"enable_news_features\": false}}" \
       | jq -r '.job_id'
   done
   ```
   Combine with `watch -n 15 redis-cli --csv XRANGE ai_model_ops.result - +` to observe completions. Because each job persists checkpoints, you can cancel and rerun the loop without losing evaluated trials.

3. To cleanly reset between cycles, clear checkpoints and registry state:
   ```bash
   rm -rf artifacts/*
   poetry run python - <<'PY'
   from src.ai_model_ops.dependencies import get_model_registry
   get_model_registry().clear()
   PY
   ```
   This guarantees subsequent runs start from a blank slate while keeping configuration tweaks intact.

