# News Service Local Demo Walkthrough

This playbook explains how to bring up the News Sentiment Service on a developer workstation, seed it with demo content, run the lightweight training CLI, register resulting models, and exercise the inference endpoints. The steps lean on the in-memory defaults that ship with the service so that everything runs without external infrastructure.

## 1. Generate the `.env` file

The News service derives most runtime settings from `config/news_service.yml`, but expects a rendered `.env` for convenience. Use the helper script to create it:

```bash
python scripts/generate_news_service_env.py --output config/news_service.env
```

The generator resolves the YAML configuration into environment variables including namespaces, cache tuning, registry paths, and Redis hooks, mirroring the values defined in `config/news_service.yml` and the `NewsServiceSettings` dataclass.【F:scripts/generate_news_service_env.py†L26-L103】【F:src/news_service/config.py†L26-L94】【F:config/news_service.yml†L1-L20】

## 2. Launch the News service

For a standalone run you can rely on the backend launcher, which wires the service into Uvicorn with sensible defaults and exposes it on port `8107` under the `/news-service` prefix.【F:scripts/backend.sh†L7-L143】

```bash
scripts/backend.sh news --reload
```

Keep this terminal open; subsequent steps assume the API is reachable at `http://localhost:8107/news-service`.

## 3. Seed demo news articles

The service ships with an in-memory repository and a simple `NewsIngestor` that normalises incoming records.【F:src/news_service/dependencies.py†L23-L156】【F:src/news_service/background/ingestor.py†L25-L113】 Because the repository only lives inside the running Python process, the easiest way to inject demo stories is to run a short script _inside the same environment_ while the server is live. Open a second terminal and execute:

```bash
python - <<'PY'
from datetime import UTC, datetime, timedelta
from src.news_service.background.ingestor import RawNewsRecord
from src.news_service.dependencies import get_ingestor, get_repository

repository = get_repository()
repository.clear()
ingestor = get_ingestor()
now = datetime.now(UTC)
records = [
    RawNewsRecord(
        source="mock-feed",
        title="Central bank hints at policy pivot",
        summary="Markets rally on expectations of easing.",
        symbols=["BTC-USDT", "ETH-USDT"],
        sentiment=0.72,
        published_at=now - timedelta(minutes=10),
    ),
    RawNewsRecord(
        source="macro-news",
        title="Risk appetite declines after geopolitical shock",
        summary="Safe haven flows return as volatility spikes.",
        symbols=["BTC-USDT"],
        sentiment=-0.34,
        published_at=now - timedelta(minutes=3),
    ),
]
ingestor.ingest_batch("mock-feed", records)
print(f"Seeded {len(repository.list_news(symbol=None, limit=10))} demo articles.")
PY
```

`ingest_batch` enforces the ingestion batch size and normalisation rules, while `InMemoryNewsRepository.add_news_items` keeps only unique article IDs and returns them in reverse chronological order for the `/news` endpoint.【F:src/news_service/background/ingestor.py†L38-L59】【F:src/news_service/dependencies.py†L39-L53】

Verify the seed by querying the API:

```bash
curl -s http://localhost:8107/news-service/news | jq
```

The response should list two items with `total: 2` according to `list_news` in `api.py`.【F:src/news_service/api.py†L33-L43】

## 4. Run the demo training pipeline

Create a small labelled dataset for the CLI to ingest:

```bash
cat <<'JSON' > tmp/news_training_demo.json
[
  {"text": "Policy makers turn dovish and markets cheer", "label": 1, "language": "en"},
  {"text": "Energy supply shocks spook investors", "label": -1, "language": "en"},
  {"text": "Tech earnings beat expectations", "label": 1, "language": "en"},
  {"text": "Regulatory crackdown fuels risk-off", "label": -1, "language": "en"}
]
JSON
```

Then launch the trainer, targeting the same model registry directory that the service reads by default (`data/models/news`).【F:scripts/train_news_model.py†L47-L96】【F:config/news_service.yml†L1-L20】

```bash
python scripts/train_news_model.py \
  --input tmp/news_training_demo.json \
  --output-dir data/models/news \
  --epochs 10 \
  --learning-rate 0.2 \
  --batch-size 4
```

The CLI builds a dataset, fits the simple gradient-descent sentiment model, and writes the `model.json`, `tokenizer.json`, `metrics.json`, and `metadata.json` artefacts into a new versioned folder before printing the registered version identifier.【F:scripts/train_news_model.py†L70-L83】【F:src/news_service/training/trainer.py†L61-L118】【F:src/news_service/training/registry.py†L20-L41】

### Optional: register with AI Model Ops

If the AI Model Ops service is also running, append `--submit-to-ai-model-ops` to push the same metadata to its `/news-models/register` endpoint via `httpx`.【F:scripts/train_news_model.py†L84-L94】

## 5. Register the new model inside the News service

With the training artefacts in place, let the running service know about the freshly trained version by injecting its metadata into the in-memory repository:

```bash
python - <<'PY'
import json
from pathlib import Path
from src.news_service.dependencies import get_repository

registry_root = Path("data/models/news")
# Replace with the actual version printed by train_news_model.py
version_dir = max(registry_root.iterdir(), key=lambda p: p.stat().st_mtime)
metadata = json.loads((version_dir / "metrics.json").read_text())
repository = get_repository()
repository.register_model_version(
    version_dir.name,
    description="demo sentiment refresh",
    metrics=metadata,
)
print(f"Registered {version_dir.name} with in-memory repository")
PY
```

`InMemoryNewsRepository.register_model_version` captures the metrics and description while marking the new version available for activation.【F:src/news_service/dependencies.py†L68-L105】 Because the repository is process-local, run this script from the same virtual environment as the service (for example, inside the same virtualenv or Docker container) so it touches the live singleton.

Confirm it is visible:

```bash
curl -s http://localhost:8107/news-service/news/models/<VERSION> | jq
```

The metadata is served via `get_model_version` in `api.py`.【F:src/news_service/api.py†L62-L69】

## 6. Run inference and activation calls

Issue a batch prediction against the current active model (omit `model_version` to use the active one):

```bash
curl -s -X POST http://localhost:8107/news-service/news/predict \
  -H 'Content-Type: application/json' \
  -d @- <<'JSON' | jq
{
  "items": [
    {
      "id": "sig-001",
      "text": "Markets extend rally on dovish commentary",
      "symbols": ["BTC-USDT", "ETH-USDT"],
      "published_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    }
  ],
  "publish": true
}
JSON
```

The handler warms the requested version, predicts signals, writes them to the cache, and optionally publishes them to the signal backend.【F:src/news_service/inference/router.py†L45-L74】 Inspect the cached signals:

```bash
curl -s http://localhost:8107/news-service/news/signals | jq
```

`/news/signals` returns the most recent entries from the shared `PredictionCache`, defaulting to the service-level limit when none is supplied.【F:src/news_service/inference/router.py†L77-L91】 You can also review the richer `/news/overview` payload, which summarises headlines, symbol heat, pending training jobs, and recently published signals sourced from the in-memory publisher.【F:src/news_service/api.py†L83-L160】【F:src/news_service/background/publisher.py†L22-L45】

To promote the freshly registered model, call the activation endpoint:

```bash
curl -s -X POST http://localhost:8107/news-service/news/models/<VERSION>/activate | jq
```

The route validates the requested version, flips the active pointer, clears the prediction cache, and emits an activation signal for downstream listeners.【F:src/news_service/inference/router.py†L94-L110】

## 7. Verification checklist

1. `GET /news` returns the seeded articles with the expected `title`, `symbols`, and `sentiment` fields.【F:src/news_service/api.py†L33-L43】
2. `POST /news/train_jobs` (optional) yields a `202` with a `job_id`, proving the service can enqueue training requests and emit a `training_job` event through the publisher.【F:src/news_service/api.py†L45-L59】【F:src/news_service/background/publisher.py†L22-L39】
3. `GET /news/models/<VERSION>` surfaces the registered metrics and timestamps for your model version.【F:src/news_service/api.py†L62-L69】
4. `POST /news/predict` responds with the signal payload including `probability`, `rating`, and `model_version`, and `GET /news/signals` echoes the cached entries.【F:src/news_service/inference/router.py†L45-L91】
5. `POST /news/models/<VERSION>/activate` returns the metadata for the newly active model and subsequent predictions use that version (check `model_version` in the response).【F:src/news_service/inference/router.py†L94-L110】

## 8. Automating the loop

For continuous sentiment upkeep:

1. Schedule the ingestion script (or a proper connector) to push batches through `NewsIngestor.ingest_batch`, respecting the enabled sources defined in the settings.【F:src/news_service/background/ingestor.py†L25-L59】【F:src/news_service/config.py†L26-L37】
2. Automate the training CLI with cron or your orchestrator, writing artefacts into `data/models/news` and optionally submitting them to AI Model Ops for central tracking.【F:scripts/train_news_model.py†L47-L96】
3. After each successful training run, call `register_model_version` to expose the version to the service, then `POST /news/models/<VERSION>/activate` to rotate traffic. Tie these steps into the same workflow so cache clears and activation signals are emitted immediately.【F:src/news_service/dependencies.py†L68-L105】【F:src/news_service/inference/router.py†L94-L110】
4. Use `/news/signals` and `/news/overview` to monitor live outputs; wire alerts that trigger the training job submission route when coverage or accuracy falls below thresholds.【F:src/news_service/api.py†L83-L160】【F:src/news_service/inference/router.py†L77-L91】

Looping this sequence (ingest → train → register → activate → verify) ensures the News service continually refreshes sentiment while broadcasting both model and prediction updates to the rest of the stack.
