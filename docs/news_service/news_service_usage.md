# News Service Usage Guide

This runbook describes how to configure and operate the news sentiment service locally. It
covers the News Workbench UI, ingestion source configuration, batch ingestion, model
training, artefact registration, batch inference, and activation. Each stage references the
modules that implement the behaviour so you can tailor or automate flows for your trading
strategies.

## 0. Operate the `/news-workbench` experience

The News Workbench gives operators a guided flow that wraps every API discussed later in
this guide. The page is rendered from `frontend/src/pages/NewsWorkbench/index.tsx` and is
composed of the search panel (`NewsSearch.tsx`) and the training dashboard
(`TrainingDashboard.tsx`).

### Search and triage recent articles

1. Navigate to `/news-workbench` after authenticating. The page header renders the
   guidance text defined in `NewsWorkbenchPage` and loads your token from the Redux store
   before issuing requests via `fetchNews` and `fetchRecentSignals`. 【F:frontend/src/pages/NewsWorkbench/index.tsx†L1-L126】
2. Use the “新闻检索” form rendered by `NewsSearch` to filter by trading symbol, keyword,
   and batch size. Submitting the form calls `onSearch`, which updates the parent filters
   state so `fetchNews` retrieves the latest items from the `/news-service/news` API. The
   component also aggregates the current signal summary to highlight how many positive vs
   negative sentiments were produced by the active model. 【F:frontend/src/pages/NewsWorkbench/NewsSearch.tsx†L1-L161】
3. Review the paginated table below the form. Each entry shows publication time, title,
   source, associated symbols, and the sentiment score returned by the inference API. The
   table contents always reflect the most recent call triggered from step 2 and are also
   keyword-filtered client-side for quick triage. 【F:frontend/src/pages/NewsWorkbench/NewsSearch.tsx†L103-L171】

### Inspect recent signals and submit training

1. The training dashboard (`TrainingDashboard.tsx`) receives the same recent signal feed
   returned by `fetchRecentSignals`. It summarises the count per model version so you can
   gauge which candidate has produced the most predictions during your session. 【F:frontend/src/pages/NewsWorkbench/TrainingDashboard.tsx†L1-L83】
2. To launch a new training job, enter a dataset label (for example `baseline` or
   `headline-2024`) and optional notes, then submit the form. This calls
   `submitTrainingJob` with your JWT, mirroring the `POST /news-service/news/train_jobs`
   request described later in section 3. Errors return inline beneath the form for quick
   troubleshooting. 【F:frontend/src/pages/NewsWorkbench/index.tsx†L127-L208】【F:frontend/src/pages/NewsWorkbench/TrainingDashboard.tsx†L84-L126】
3. The “模型候选概览” list fetches lazy metadata for each version via
   `fetchModelMetadata`. Metrics (precision, recall, etc.) display alongside signal counts
   so you can compare candidate quality before activation. 【F:frontend/src/pages/NewsWorkbench/index.tsx†L33-L94】【F:frontend/src/pages/NewsWorkbench/TrainingDashboard.tsx†L96-L142】

### Activate models and monitor events

1. Press “激活该版本” beside a candidate model to call `activateModelVersion` and promote
   it through the `/news-service/news/models/{version}/activate` endpoint. The page
   updates `activeModelVersion` and refreshes the recent signal list so the summary cards
   reflect the newly active release. 【F:frontend/src/pages/NewsWorkbench/index.tsx†L188-L227】【F:frontend/src/pages/NewsWorkbench/TrainingDashboard.tsx†L119-L142】
2. Real-time events stream into the “实时事件” pane by subscribing to the
   `subscribeToNewsEvents` WebSocket helper. Incoming `prediction` or `model_activation`
   events are rendered with timestamps and raw payload JSON for audit. Once the underlying
   subscription bug is fixed, these WebSocket events will also hydrate the dashboard’s
   signal summary without requiring manual refreshes because each event triggers a
   `loadSignals()` call in `NewsWorkbenchPage`. 【F:frontend/src/pages/NewsWorkbench/index.tsx†L95-L187】【F:frontend/src/pages/NewsWorkbench/TrainingDashboard.tsx†L143-L177】

> **Automation note:** The CLI and API flows below remain available for scripted
> pipelines, but the Workbench should be treated as the primary operator surface. Use the
> HTTP examples as secondary references when you need to integrate with schedulers or CI
> jobs.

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
   inference. Dataset identifiers supplied from the Workbench or CLI map directly to
   subdirectories under `model_registry_path` in `config/news_service.yml`. For example,
   submitting dataset `baseline` writes artefacts to
   `data/models/news/baseline/{model.json,tokenizer.json,...}` unless you override the
   base path. 【F:config/news_service.yml†L1-L18】【F:src/news_service/training/registry.py†L24-L53】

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
   signals to Redis via `SignalPublisher`. When WebSocket subscriptions are functioning,
   these prediction events surface in the Workbench stream immediately and update the
   signal summary without an extra poll.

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
   The same activation channel is consumed by AI Model Ops (`NewsActivationBridge`) so
   fusion defaults remain in sync. If the Workbench promotes version `news-20240101`, the
   bridge updates the catalog and the AI Model Ops defaults honour that active version or
   apply the fallback defined in `ai_model_ops` settings when no active model exists.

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
strategy development without managed infrastructure. Coordinate naming conventions with AI
Model Ops by registering models through the Workbench (which reuses the service
endpoints) or via the `/news-models` routes in `src/ai_model_ops/api.py`. Fusion defaults
pull from the shared catalog and apply `news_weight` and `enable_news_features` based on
`ai_model_ops.yml`, aligning automated strategies with the active dataset directories
under `model_registry_path`. 【F:src/ai_model_ops/api.py†L31-L61】【F:src/ai_model_ops/dependencies.py†L262-L521】
