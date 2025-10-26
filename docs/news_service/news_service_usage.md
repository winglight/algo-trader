# News Service Usage Guide

This runbook describes how to configure and operate the news sentiment service locally. It
covers ingestion source configuration, batch ingestion, model training, artefact
registration, batch inference, and activation. Each stage references the modules that
implement the behaviour so you can tailor or automate flows for your trading strategies.

## 1. Configure ingestion sources

1. Edit `config/news_service.yml` (created alongside other service configs) to declare the
   upstream feeds. The schema is validated by
   `src/news_service/config.py::SourceSettings` and
   `src/news_service/config.py::IngestionSettings`.
2. For each source add an entry under `ingestion.sources` with `name`,
   `interval_seconds`, and an optional `enabled` flag.
3. Adjust ingestion limits such as `batch_size` or caching path via the `ingestion`
   section so the background worker created in
   `src/news_service/dependencies.py::get_ingestor` honours them.

Example configuration snippet:

```yaml
ingestion:
  cache_path: data/cache/news
  batch_size: 100
  sources:
    - name: benzinga
      interval_seconds: 120
      enabled: true
    - name: sec-edgar
      interval_seconds: 600
      enabled: false
```

## 2. Ingest batches from configured sources

1. Instantiate `src/news_service/background/ingestor.py::NewsIngestor` with the
   repository returned by `get_repository()` from
   `src/news_service/dependencies.py`.
2. Call `ingest_batch(source_name, records)` with either mappings or
   `RawNewsRecord` instances. Records are normalised and persisted via
   `NewsIngestor.add_news_items`.
3. Schedule ingestion per source interval. For automation, wrap the ingestion call in a
   task queue (for example, an APScheduler job or cron-triggered script) that loads the
   feed, converts items to dictionaries, and passes them to `ingest_batch`.

Python example for a single batch:

```python
from src.news_service.dependencies import get_ingestor
from src.news_service.background.ingestor import RawNewsRecord
from datetime import datetime, timezone

ingestor = get_ingestor()
records = [
    RawNewsRecord(
        source="benzinga",
        title="MegaCap beats earnings",
        summary="Quarterly revenue exceeded expectations",
        symbols=["AAPL"],
        sentiment=0.82,
        published_at=datetime.now(timezone.utc),
    ),
]
ingestor.ingest_batch("benzinga", records)
```

## 3. Submit training jobs

1. Once labelled data exists (for example via backtesting exports), gather records into
   `src/news_service/training/dataset.py::LabeledNewsRecord` objects and supply them to
   `SentimentTrainingPipeline` from `src/news_service/training/trainer.py`.
2. To launch an asynchronous job through the API, POST to `/news-service/news/train_jobs`
   defined in `src/news_service/api.py`.

Sample request:

```http
POST /news-service/news/train_jobs HTTP/1.1
Content-Type: application/json

{
  "dataset": "gs://news-datasets/sentiment/latest.parquet",
  "hyperparameters": {
    "epochs": 30,
    "learning_rate": 0.05,
    "batch_size": 32
  },
  "metadata": {
    "version": "news-20240101",
    "notes": "earnings-season tuning"
  }
}
```

The repository in `dependencies.py` stores the job metadata and the signal publisher in
`src/news_service/background/publisher.py` broadcasts the submission to downstream
workers.

## 4. Train models and register artefacts

1. Use `SentimentTrainingPipeline.run` to orchestrate the end-to-end flow. It uses
   `NewsDatasetBuilder` and `NewsDataset` from
   `src/news_service/training/dataset.py`, the gradient descent loop in
   `SentimentTrainer` (`training/trainer.py`), and the evaluator in
   `src/news_service/training/evaluator.py`.
2. Provide an output directory to `src/news_service/training/registry.py::SentimentModelRegistry`
   (the default path is controlled by `NewsServiceSettings.model_registry_path`).
3. When `run` completes it returns a `SentimentTrainingOutcome` containing the dataset,
   training result, and `RegisteredModel`. Artefacts (`model.json`, `tokenizer.json`,
   `metrics.json`, `metadata.json`) are written by the registry and are ready for
   inference.

Automate retraining by creating a local CLI (e.g. in `scripts/`) that loads the latest
labels, invokes the pipeline, and registers the result on a nightly schedule. Because the
pipeline is pure Python with filesystem storage, it runs offline without external
services.

## 5. Run batch predictions

1. The inference API is defined in `src/news_service/inference/router.py` and uses the
   cached predictor from `src/news_service/inference/predictor.py` plus
   `PredictionCache` in `src/news_service/inference/cache.py`.
2. To score a batch, POST to `/news-service/news/predict`. The endpoint loads either the
   requested version or the active model from the repository and publishes optional
   signals to Redis via `SignalPublisher`.

Sample request:

```http
POST /news-service/news/predict HTTP/1.1
Content-Type: application/json

{
  "model_version": "news-20240101",
  "publish": true,
  "items": [
    {
      "id": "benzinga:12345",
      "text": "MegaCap announces AI partnership to expand cloud services.",
      "symbols": ["AAPL", "MSFT"],
      "published_at": "2024-01-07T09:15:00Z"
    }
  ]
}
```

For automated inference, schedule a worker that periodically queries newly ingested news
via `/news-service/news` and posts batches to `/news-service/news/predict`. Cache limits
and TTLs are configurable under `inference.cache` in `config/news_service.yml` to balance
throughput vs. freshness for local strategy runs.

## 6. Activate a model version

1. Inspect registered models through `GET /news-service/news/models/{version}`.
2. Promote a release by POSTing to `/news-service/news/models/{version}/activate`, as
   implemented in `src/news_service/inference/router.py::activate_model_version`.
3. Activation updates the repository (`dependencies.InMemoryNewsRepository.activate_model`),
   clears cached predictions, and notifies subscribers through the `activation_channel`.

Sample activation request:

```http
POST /news-service/news/models/news-20240101/activate HTTP/1.1
```

Automate governance by combining the training CLI with an integration test that scores a
validation batch and, on success, triggers the activation endpoint. This keeps your local
strategy execution aligned with the most recent high-performing model while ensuring
repeatable promotion criteria.

## 7. Putting it all together for continuous local operation

1. Configure ingestion sources and schedule `NewsIngestor.ingest_batch` calls per source.
2. Run a retraining script nightly that builds labelled datasets, executes
   `SentimentTrainingPipeline.run`, and persists artefacts via `SentimentModelRegistry`.
3. After each training cycle, call the prediction endpoint on a hold-out set; if metrics
   pass, automatically activate the new version.
4. Run a lightweight loop that polls `/news-service/news` for fresh items, sends them to
   `/news-service/news/predict`, and forwards the emitted signals into your strategy
   orchestrator.

The modular design (ingestion, training, inference) allows each component to run on a
single developer workstation with simple cron jobs or task runners, enabling continuous
strategy development without managed infrastructure.
