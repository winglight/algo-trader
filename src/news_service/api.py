"""FastAPI router for the news sentiment service."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping, Sequence
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect, status

from .config import SourceSettings, load_settings
from .dependencies import (
    IngestorDependency,
    LlmPromptTemplateStoreDependency,
    NewsLlmPayloadBuilderDependency,
    LlmServiceDependency,
    NewsBusinessConfigStoreDependency,
    RepositoryDependency,
    SignalPublisherDependency,
    SourceRegistryDependency,
)
from .inference.router import router as inference_router
from .news_llm_router import router as news_llm_router
from .news_llm import (
    NEWS_LLM_MODULE,
    NEWS_LLM_SENTIMENT_GROUP,
    NewsLlmDataBlocks,
    NewsLlmPayloadBuilder,
    NewsLlmPromptTemplate,
)
from .news_config import (
    NewsBusinessConfig,
    NewsBusinessConfigResponse,
    NewsBusinessConfigStore,
    NewsBusinessConfigUpdateRequest,
    NewsSubscriptionConfig,
    build_sources_from_business_config,
)
from .llm_logs_router import router as llm_logs_router
from .news_llm_workflow import run_news_llm_request
from .schemas import (
    ModelMetadata,
    ModelRegistrationRequest,
    NewsHeadlineSummary,
    NewsItem,
    NewsOverviewResponse,
    NewsQuery,
    NewsQueryResponse,
    NewsJobListResponse,
    NewsJobStartRequest,
    NewsJobStatusResponse,
    NewsSentimentScoreRequest,
    NewsSentimentScoreResponse,
    NewsSeedRequest,
    NewsSourceConfig,
    NewsSourceRuntimeStatus,
    NewsSourcesResponse,
    NewsSourcesUpdateRequest,
    NewsSourceTestRequest,
    NewsSourceTestResponse,
    NewsSourceTestSample,
    SentimentSignalSummary,
    LabelDistributionEntry,
    SymbolHeatEntry,
    TrainJobRequest,
    TrainJobResponse,
)
from .background.ingestor import RawNewsRecord
from .sources import NewsSourceRegistry
from src.llm import LlmPromptTemplate, LlmPromptTemplateStore, LlmService
from src.redis_client.pubsub import PubSubChannel

_NEWS_SENTIMENT_TEMPLATE_ID = "news-sentiment-default"
_NUMBER_PATTERN = re.compile(r"[-+]?\d*\.?\d+")
_JOB_CHANNEL = "news_service.jobs"
_REFRESH_SOURCE_TIMEOUT_SECONDS = 420.0
_REFRESH_SOURCE_TIMEOUT_MIN_SECONDS = 10.0
_REFRESH_SOURCE_TIMEOUT_MAX_SECONDS = 900.0
_REFRESH_SOURCE_FETCH_OVERFETCH_MULTIPLIER = 5
_REFRESH_SOURCE_FETCH_OVERFETCH_CAP = 100
_REFRESH_SOURCE_MAX_PASSES = 8

_SETTINGS = load_settings()
router = APIRouter(prefix=_SETTINGS.api_prefix, tags=["News Service"])
router.include_router(inference_router)
router.include_router(news_llm_router)
router.include_router(llm_logs_router)


@dataclass
class _NewsJob:
    job_id: str
    job_type: str
    status: str
    symbol: str | None
    limit: int
    progress: float
    processed: int
    total: int
    message: str | None
    result: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    def to_response(self) -> NewsJobStatusResponse:
        return NewsJobStatusResponse(
            job_id=self.job_id,
            job_type=self.job_type,
            status=self.status,
            symbol=self.symbol,
            limit=self.limit,
            progress=self.progress,
            processed=self.processed,
            total=self.total,
            message=self.message,
            result=dict(self.result),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class _NewsJobStore:
    def __init__(self) -> None:
        self._jobs: dict[str, _NewsJob] = {}
        self._recent: list[str] = []

    def create(self, *, job_type: str, symbol: str | None, limit: int, message: str | None) -> _NewsJob:
        now = datetime.now(UTC)
        job = _NewsJob(
            job_id=str(uuid4()),
            job_type=job_type,
            status="running",
            symbol=symbol,
            limit=limit,
            progress=0.0,
            processed=0,
            total=0,
            message=message,
            result={},
            created_at=now,
            updated_at=now,
        )
        self._jobs[job.job_id] = job
        self._recent = [job.job_id, *[entry for entry in self._recent if entry != job.job_id]][:80]
        return job

    def get(self, job_id: str) -> _NewsJob | None:
        return self._jobs.get(job_id)

    def list_recent(self, *, limit: int = 30) -> list[_NewsJob]:
        items: list[_NewsJob] = []
        for job_id in self._recent[: max(1, limit)]:
            job = self._jobs.get(job_id)
            if job is not None:
                items.append(job)
        return items

    def update(
        self,
        job_id: str,
        *,
        status: str | None = None,
        progress: float | None = None,
        processed: int | None = None,
        total: int | None = None,
        message: str | None = None,
        result: Mapping[str, Any] | None = None,
    ) -> _NewsJob | None:
        job = self._jobs.get(job_id)
        if job is None:
            return None
        if status is not None:
            job.status = status
        if progress is not None:
            job.progress = max(0.0, min(1.0, float(progress)))
        if processed is not None:
            job.processed = max(0, int(processed))
        if total is not None:
            job.total = max(0, int(total))
        if message is not None:
            job.message = message
        if result is not None:
            job.result = dict(result)
        job.updated_at = datetime.now(UTC)
        return job


_JOB_STORE = _NewsJobStore()


def _estimate_refresh_eta_seconds(
    *,
    sources: Sequence[SourceSettings],
    next_index: int,
    current_elapsed_seconds: float = 0.0,
) -> int:
    remaining_ms = max(current_elapsed_seconds, 0.0) * 1000.0
    for source in sources[next_index + 1:]:
        runtime = source.runtime_status if isinstance(source.runtime_status, Mapping) else {}
        avg_latency_ms = runtime.get("avg_latency_ms") or runtime.get("avgLatencyMs") or 15000
        try:
            remaining_ms += max(float(avg_latency_ms), 1000.0)
        except (TypeError, ValueError):
            remaining_ms += 15000.0
    return max(0, int(round(remaining_ms / 1000.0)))


def _resolve_refresh_source_timeout_seconds(source: SourceSettings) -> float:
    timeout = float(_REFRESH_SOURCE_TIMEOUT_SECONDS)
    params = source.params if isinstance(source.params, Mapping) else {}
    if params:
        raw_timeout = params.get("refresh_timeout_seconds")
        if raw_timeout is None:
            raw_timeout = params.get("refreshTimeoutSeconds")
        if raw_timeout is not None:
            try:
                timeout = float(raw_timeout)
            except (TypeError, ValueError):
                timeout = float(_REFRESH_SOURCE_TIMEOUT_SECONDS)
    return max(
        _REFRESH_SOURCE_TIMEOUT_MIN_SECONDS,
        min(timeout, _REFRESH_SOURCE_TIMEOUT_MAX_SECONDS),
    )


class _NewsEventsWebSocketHub:
    def __init__(self) -> None:
        self._connections: dict[str, WebSocket] = {}
        self._subscriptions: dict[str, set[str]] = {}
        self._lock = asyncio.Lock()

    async def connect(self, client_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._connections[client_id] = websocket
            self._subscriptions.setdefault(client_id, set())

    async def disconnect(self, client_id: str) -> None:
        async with self._lock:
            self._connections.pop(client_id, None)
            self._subscriptions.pop(client_id, None)

    async def subscribe(self, client_id: str, topics: Sequence[str]) -> list[str]:
        normalized = [str(topic).strip() for topic in topics if str(topic).strip()]
        async with self._lock:
            current = self._subscriptions.setdefault(client_id, set())
            for topic in normalized:
                current.add(topic)
            return sorted(current)

    async def list_topics(self, client_id: str) -> list[str]:
        async with self._lock:
            return sorted(self._subscriptions.get(client_id, set()))

    async def broadcast(self, topic: str, payload: Mapping[str, Any]) -> None:
        topic_name = str(topic).strip()
        if not topic_name:
            return
        message = {
            "type": "event",
            "event": topic_name,
            "payload": dict(payload),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        async with self._lock:
            targets = [
                (client_id, websocket)
                for client_id, websocket in self._connections.items()
                if topic_name in self._subscriptions.get(client_id, set())
            ]
        stale_clients: list[str] = []
        for client_id, websocket in targets:
            try:
                await websocket.send_json(message)
            except Exception:
                stale_clients.append(client_id)
        if stale_clients:
            async with self._lock:
                for client_id in stale_clients:
                    self._connections.pop(client_id, None)
                    self._subscriptions.pop(client_id, None)


_WS_HUB = _NewsEventsWebSocketHub()


@router.post("/news/demo/seed", status_code=status.HTTP_202_ACCEPTED)
def seed_demo_news(
    request: NewsSeedRequest,
    repository=RepositoryDependency,
    ingestor=IngestorDependency,
) -> None:
    """Seed the in-memory repository with demo news items via the running service."""

    if request.clear_existing:
        repository.clear()

    grouped: dict[str, list[RawNewsRecord]] = {}
    for item in request.items:
        grouped.setdefault(item.source, []).append(
            RawNewsRecord(
                source=item.source,
                title=item.title,
                summary=item.summary,
                content=item.summary,
                symbols=item.symbols,
                sentiment=item.sentiment,
                published_at=item.published_at,
            )
        )

    for source, records in grouped.items():
        ingestor.ingest_batch(source, records)


@router.get("/news", response_model=NewsQueryResponse)
def list_news(
    query: NewsQuery = Depends(),
    repository=RepositoryDependency,
) -> NewsQueryResponse:
    """Return recently ingested news items."""

    sort_by = query.sort_by.strip().lower() if isinstance(query.sort_by, str) else "published_at"
    if sort_by not in {"published_at", "title"}:
        sort_by = "published_at"
    sort_order = query.sort_order.strip().lower() if isinstance(query.sort_order, str) else "desc"
    if sort_order not in {"asc", "desc"}:
        sort_order = "desc"
    page_size = query.page_size
    if "page_size" not in query.model_fields_set and "pageSize" not in query.model_fields_set:
        page_size = min(max(query.limit, 1), 200)
    total = repository.count_news(symbol=query.symbol, source=query.source)
    items = repository.list_news(
        symbol=query.symbol,
        source=query.source,
        limit=page_size,
        offset=(query.page - 1) * page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    payload = [NewsItem.model_validate(item.model_dump()) for item in items]
    return NewsQueryResponse(items=payload, total=total)


@router.post("/news/sentiment/score", response_model=NewsSentimentScoreResponse)
async def score_news_sentiment(
    request: NewsSentimentScoreRequest,
    http_request: Request,
    llm_service: LlmService = LlmServiceDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
) -> NewsSentimentScoreResponse:
    _ensure_default_sentiment_template(llm_template_store)
    symbol = request.symbol.strip().upper() if isinstance(request.symbol, str) and request.symbol.strip() else None
    news_items = repository.list_news(symbol=symbol, limit=request.limit)
    scored = await _score_news_items(
        app=http_request.app,
        news_items=news_items,
        llm_service=llm_service,
        llm_template_store=llm_template_store,
        builder=builder,
        repository=repository,
    )
    total = len(news_items)
    return NewsSentimentScoreResponse(total=total, scored=scored, skipped=max(total - scored, 0))


@router.post("/news/jobs/refresh", response_model=NewsJobStatusResponse)
async def start_refresh_job(
    request: NewsJobStartRequest,
    http_request: Request,
    source_registry: NewsSourceRegistry = SourceRegistryDependency,
    repository=RepositoryDependency,
) -> NewsJobStatusResponse:
    symbol = request.symbol.strip().upper() if isinstance(request.symbol, str) and request.symbol.strip() else None
    job = _JOB_STORE.create(
        job_type="refresh",
        symbol=symbol,
        limit=request.limit,
        message="刷新任务已创建",
    )
    asyncio.create_task(
        _run_refresh_job(
            job_id=job.job_id,
            source_registry=source_registry,
            repository=repository,
            symbol=symbol,
            limit=request.limit,
            redis_manager=getattr(http_request.app.state, "redis_manager", None),
            audit_reporter=getattr(http_request.app.state, "audit_reporter", None),
        )
    )
    await _publish_job_event(getattr(http_request.app.state, "redis_manager", None), job)
    return job.to_response()


@router.post("/news/jobs/sentiment", response_model=NewsJobStatusResponse)
async def start_sentiment_job(
    request: NewsJobStartRequest,
    http_request: Request,
    llm_service: LlmService = LlmServiceDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
) -> NewsJobStatusResponse:
    symbol = request.symbol.strip().upper() if isinstance(request.symbol, str) and request.symbol.strip() else None
    job = _JOB_STORE.create(
        job_type="sentiment",
        symbol=symbol,
        limit=request.limit,
        message="AI 评分任务已创建",
    )
    asyncio.create_task(
        _run_sentiment_job(
            app=http_request.app,
            job_id=job.job_id,
            repository=repository,
            llm_service=llm_service,
            llm_template_store=llm_template_store,
            builder=builder,
            symbol=symbol,
            limit=request.limit,
            redis_manager=getattr(http_request.app.state, "redis_manager", None),
        )
    )
    await _publish_job_event(getattr(http_request.app.state, "redis_manager", None), job)
    return job.to_response()


@router.get("/news/jobs/{job_id}", response_model=NewsJobStatusResponse)
def get_news_job(job_id: str) -> NewsJobStatusResponse:
    job = _JOB_STORE.get(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return job.to_response()


@router.get("/news/jobs", response_model=NewsJobListResponse)
def list_news_jobs(limit: int = 20) -> NewsJobListResponse:
    items = [job.to_response() for job in _JOB_STORE.list_recent(limit=limit)]
    return NewsJobListResponse(items=items)


@router.websocket("/ws/events")
async def news_events_websocket(websocket: WebSocket) -> None:
    client_id = websocket.query_params.get("client_id") or str(uuid4())
    await _WS_HUB.connect(client_id, websocket)
    await websocket.send_json(
        {
            "type": "welcome",
            "client_id": client_id,
            "topics": await _WS_HUB.list_topics(client_id),
        }
    )
    try:
        while True:
            payload = await websocket.receive_json()
            if not isinstance(payload, Mapping):
                await websocket.send_json({"type": "error", "message": "Payload must be an object"})
                continue
            action = str(payload.get("action") or "").strip().lower()
            if action == "subscribe":
                raw_topics = payload.get("topics") or payload.get("topic")
                if isinstance(raw_topics, str):
                    topics = [raw_topics]
                elif isinstance(raw_topics, Sequence):
                    topics = [str(item) for item in raw_topics]
                else:
                    topics = []
                subscribed = await _WS_HUB.subscribe(client_id, topics)
                await websocket.send_json(
                    {"type": "ack", "action": "subscribe", "topics": subscribed}
                )
                continue
            if action == "subscriptions":
                await websocket.send_json(
                    {
                        "type": "subscriptions",
                        "topics": await _WS_HUB.list_topics(client_id),
                    }
                )
                continue
            await websocket.send_json({"type": "error", "message": "Unsupported action"})
    except WebSocketDisconnect:
        await _WS_HUB.disconnect(client_id)


@router.post(
    "/news/train_jobs",
    response_model=TrainJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def submit_training_job(
    request: TrainJobRequest,
    repository=RepositoryDependency,
    publisher=SignalPublisherDependency,
) -> TrainJobResponse:
    """Accept a request to train a new sentiment model version."""

    job_id = repository.create_training_job(request.model_dump())
    publisher.publish_training_submission(job_id, request.dataset)
    return TrainJobResponse(job_id=job_id)


@router.post("/news/models/register", response_model=ModelMetadata, status_code=status.HTTP_201_CREATED)
def register_model_version(
    request: ModelRegistrationRequest,
    repository=RepositoryDependency,
) -> ModelMetadata:
    """Register a model version with the repository owned by the running service."""

    repository.register_model_version(
        request.version,
        description=request.description,
        metrics=request.metrics,
    )
    model = repository.get_model(request.version)
    if model is None:  # pragma: no cover - defensive branch
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Failed to register model")
    return ModelMetadata.model_validate(model.model_dump())


@router.get("/news/models/{version}", response_model=ModelMetadata)
def get_model_version(version: str, repository=RepositoryDependency) -> ModelMetadata:
    """Return metadata describing the requested model version."""

    model = repository.get_model(version)
    if model is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model version not found")
    return ModelMetadata.model_validate(model.model_dump())


def _parse_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:  # pragma: no cover - defensive branch
            return None
    return None


def _to_source_config(source: SourceSettings) -> NewsSourceConfig:
    return NewsSourceConfig(
        source_id=source.source_id,
        type=source.type,
        enabled=source.enabled,
        schedule=dict(source.schedule),
        params=dict(source.params),
        runtime_status=NewsSourceRuntimeStatus.model_validate(dict(source.runtime_status)),
        interval_seconds=source.interval_seconds,
        name=source.source_name,
    )


def _to_source_settings(payload: NewsSourceConfig) -> SourceSettings:
    return SourceSettings(
        source_id=payload.source_id,
        type=payload.type,
        enabled=payload.enabled,
        schedule=dict(payload.schedule),
        params=dict(payload.params),
        runtime_status=payload.runtime_status.model_dump(),
        interval_seconds=payload.interval_seconds,
        name=payload.name or payload.source_id,
    )


def _to_business_config_from_sources(
    current: NewsBusinessConfig,
    sources: Sequence[NewsSourceConfig],
) -> NewsBusinessConfig:
    subscriptions: list[NewsSubscriptionConfig] = []
    for source in sources:
        params = source.params if isinstance(source.params, Mapping) else {}
        raw_symbols = params.get("symbols")
        symbol = ""
        if isinstance(raw_symbols, Sequence) and not isinstance(raw_symbols, (str, bytes, bytearray)):
            for item in raw_symbols:
                token = str(item).strip().upper()
                if token:
                    symbol = token
                    break
        if not symbol:
            symbol = str(source.name or source.source_id).strip().upper()
        schedule = source.schedule if isinstance(source.schedule, Mapping) else {}
        subscriptions.append(
            NewsSubscriptionConfig(
                symbol=symbol,
                enabled=source.enabled,
                interval_minutes=max(1, int(round(source.interval_seconds / 60))),
                cron=str(schedule.get("cron") or "").strip() or None,
            )
        )
    return NewsBusinessConfig(
        subscriptions=subscriptions,
        active_prompt_id=current.active_prompt_id,
        market_data=current.market_data,
        position_data=current.position_data,
        strategy_bindings=current.strategy_bindings,
    )


@router.get("/news/overview", response_model=NewsOverviewResponse)
def get_overview(
    repository=RepositoryDependency,
    publisher=SignalPublisherDependency,
) -> NewsOverviewResponse:
    """Return aggregated metrics used by the dashboard."""

    items = list(repository.iter_news())
    symbol_totals: dict[str, tuple[int, float]] = {}
    for item in items:
        for symbol in item.symbols:
            count, sentiment = symbol_totals.get(symbol, (0, 0.0))
            symbol_totals[symbol] = (count + 1, sentiment + float(item.sentiment))

    heat_entries: list[SymbolHeatEntry] = []
    for symbol, (count, sentiment) in symbol_totals.items():
        average = sentiment / count if count else 0.0
        heat_entries.append(
            SymbolHeatEntry(symbol=symbol, articles=count, avg_sentiment=round(average, 4))
        )
    heat_entries.sort(key=lambda entry: entry.articles, reverse=True)
    heat_entries = heat_entries[:5]

    label_counts = {"bullish": 0, "neutral": 0, "bearish": 0}
    for count, sentiment in symbol_totals.values():
        if not count:
            continue
        average = sentiment / count
        if average >= 0.2:
            label_counts["bullish"] += count
        elif average <= -0.2:
            label_counts["bearish"] += count
        else:
            label_counts["neutral"] += count

    total_labelled = sum(label_counts.values())
    label_distribution: list[LabelDistributionEntry] = []
    if total_labelled:
        for label in ("bullish", "neutral", "bearish"):
            count = label_counts[label]
            ratio = count / total_labelled if total_labelled else 0.0
            label_distribution.append(
                LabelDistributionEntry(label=label, count=count, ratio=round(ratio, 4))
            )

    sorted_headlines = sorted(
        items,
        key=lambda item: (item.published_at, abs(item.sentiment)),
        reverse=True,
    )
    headlines: list[NewsHeadlineSummary] = []
    for item in sorted_headlines[:5]:
        headlines.append(
            NewsHeadlineSummary(
                id=item.id,
                title=item.title,
                sentiment=float(item.sentiment),
                published_at=item.published_at,
                source=item.source,
                symbols=list(item.symbols),
            )
        )

    recent_signals: list[SentimentSignalSummary] = []
    for _channel, payload in reversed(tuple(publisher.events)):
        if payload.get("type") != "prediction":
            continue
        created_at = _parse_datetime(payload.get("created_at"))
        if created_at is None:
            continue
        symbols = payload.get("symbols")
        if isinstance(symbols, list):
            symbol_list = [str(symbol) for symbol in symbols]
        else:
            symbol_list = []
        recent_signals.append(
            SentimentSignalSummary(
                id=str(payload.get("id")),
                probability=float(payload.get("probability", 0.0)),
                rating=int(payload.get("rating", 0)),
                symbols=symbol_list,
                model_version=str(payload.get("model_version", "unknown")),
                created_at=created_at,
            )
        )
        if len(recent_signals) >= 5:
            break
    recent_signals.reverse()

    try:
        active_model = repository.get_active_model()
    except LookupError:  # pragma: no cover - defensive branch
        active_model = None

    return NewsOverviewResponse(
        active_model=active_model,
        symbol_heat=heat_entries,
        top_headlines=headlines,
        recent_signals=recent_signals,
        pending_training_jobs=len(repository.iter_training_jobs()),
        label_distribution=label_distribution,
    )


@router.get("/news/config", response_model=NewsBusinessConfigResponse)
def get_news_config(
    store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
) -> NewsBusinessConfigResponse:
    return NewsBusinessConfigResponse(config=store.get_config(), updated_at=store.updated_at)


@router.put("/news/config", response_model=NewsBusinessConfigResponse)
def update_news_config(
    request: NewsBusinessConfigUpdateRequest,
    store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
    source_registry: NewsSourceRegistry = SourceRegistryDependency,
) -> NewsBusinessConfigResponse:
    saved = store.save_config(request.config)
    source_registry.update_sources(build_sources_from_business_config(saved.config))
    return saved


@router.get("/news/sources", response_model=NewsSourcesResponse)
def list_sources(source_registry: NewsSourceRegistry = SourceRegistryDependency) -> NewsSourcesResponse:
    sources = [_to_source_config(source) for source in source_registry.list_sources()]
    return NewsSourcesResponse(sources=sources)


@router.put("/news/sources", response_model=NewsSourcesResponse)
def update_sources(
    request: NewsSourcesUpdateRequest,
    source_registry: NewsSourceRegistry = SourceRegistryDependency,
    store: NewsBusinessConfigStore = NewsBusinessConfigStoreDependency,
) -> NewsSourcesResponse:
    config = _to_business_config_from_sources(store.get_config(), request.sources)
    saved = store.save_config(config)
    updated = source_registry.update_sources(build_sources_from_business_config(saved.config))
    return NewsSourcesResponse(sources=[_to_source_config(source) for source in updated])


@router.post("/news/sources/test", response_model=NewsSourceTestResponse)
async def test_source(
    request: NewsSourceTestRequest,
    http_request: Request,
    source_registry: NewsSourceRegistry = SourceRegistryDependency,
    llm_service: LlmService = LlmServiceDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    builder: NewsLlmPayloadBuilder = NewsLlmPayloadBuilderDependency,
    repository=RepositoryDependency,
) -> NewsSourceTestResponse:
    reporter = getattr(http_request.app.state, "audit_reporter", None)
    try:
        result = await source_registry.test_source(
            source_id=request.source_id,
            overrides=request.params,
            limit=request.limit,
            ingest=request.ingest,
            sample_size=request.sample_size,
            audit_reporter=reporter,
        )
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Source not found: {request.source_id}",
        ) from exc

    await _evaluate_ingested_sentiments(
        ingested_records=result.ingested_records,
        llm_service=llm_service,
        llm_template_store=llm_template_store,
        builder=builder,
        repository=repository,
    )

    return NewsSourceTestResponse(
        source_id=result.source_id,
        source_type=result.source_type,
        status=result.status,
        message=result.message,
        fetched_count=result.fetched_count,
        ingested_count=result.ingested_count,
        latency_ms=result.latency_ms,
        error_class=result.error_class,
        error_message=result.error_message,
        diagnostics=dict(result.diagnostics),
        runtime_status=NewsSourceRuntimeStatus.model_validate(dict(result.runtime_status)),
        samples=[
            NewsSourceTestSample(
                source=item.source,
                title=item.title,
                summary=item.summary,
                content=item.content,
                symbols=list(item.symbols),
                sentiment=item.sentiment,
                published_at=item.published_at,
            )
            for item in result.sample_records
        ],
    )


async def _evaluate_ingested_sentiments(
    *,
    ingested_records: Sequence[Mapping[str, object]],
    llm_service: LlmService,
    llm_template_store: LlmPromptTemplateStore,
    builder: NewsLlmPayloadBuilder,
    repository,
) -> None:
    if not ingested_records:
        return
    _ensure_default_sentiment_template(llm_template_store)
    records = []
    for item in ingested_records[:20]:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        published_at = item.get("published_at")
        if isinstance(published_at, datetime):
            published_value = published_at
        else:
            published_value = datetime.now(UTC)
        records.append(
            NewsItem.model_validate(
                {
                    "id": item.get("id"),
                    "source": item.get("source") or None,
                    "title": title,
                    "summary": str(item.get("summary") or "").strip(),
                    "content": str(item.get("content") or "").strip() or None,
                    "symbols": list(item.get("symbols") or []),
                    "sentiment": float(item.get("sentiment") or 0.0),
                    "published_at": published_value,
                }
            )
        )
    updates = await _build_sentiment_updates(
        news_items=records,
        llm_service=llm_service,
        llm_template_store=llm_template_store,
        builder=builder,
    )
    if updates:
        repository.add_news_items(updates)


async def _score_news_items(
    *,
    app: Any | None,
    news_items: Sequence[NewsItem],
    llm_service: LlmService,
    llm_template_store: LlmPromptTemplateStore,
    builder: NewsLlmPayloadBuilder,
    repository,
) -> int:
    if not news_items:
        return 0
    if llm_template_store.find_template(NEWS_LLM_MODULE, _NEWS_SENTIMENT_TEMPLATE_ID) is None:
        return 0
    updates = await _build_sentiment_updates(
        news_items=list(news_items),
        llm_service=llm_service,
        llm_template_store=llm_template_store,
        builder=builder,
    )
    if not updates:
        return 0
    repository.add_news_items(updates)
    return len(updates)


async def _build_sentiment_updates(
    *,
    app: Any | None,
    news_items: Sequence[NewsItem],
    llm_service: LlmService,
    llm_template_store: LlmPromptTemplateStore,
    builder: NewsLlmPayloadBuilder,
) -> list[dict[str, Any]]:
    if not news_items:
        return []
    if llm_template_store.find_template(NEWS_LLM_MODULE, _NEWS_SENTIMENT_TEMPLATE_ID) is None:
        return []
    grouped: dict[str, list[NewsItem]] = {}
    for item in news_items:
        key = item.symbols[0] if item.symbols else "ALL"
        grouped.setdefault(key, []).append(item)

    updates: list[dict[str, Any]] = []
    sentiment_template = llm_template_store.find_template(NEWS_LLM_MODULE, _NEWS_SENTIMENT_TEMPLATE_ID)
    if sentiment_template is None:
        return updates
    for symbol, group in grouped.items():
        batch = list(group[:20])
        try:
            payload = await builder.build_payload(
                template=NewsLlmPromptTemplate(
                    id=_NEWS_SENTIMENT_TEMPLATE_ID,
                    group=NEWS_LLM_SENTIMENT_GROUP,
                    name="News Sentiment Default",
                    template=sentiment_template.template,
                    data_blocks=NewsLlmDataBlocks(news=True, market_data=False, position_data=False),
                ),
                symbol=symbol,
                news_items=batch,
                market_data_override=None,
                position_data=None,
            )
            result = await run_news_llm_request(
                app=app,
                llm_service=llm_service,
                template_id=_NEWS_SENTIMENT_TEMPLATE_ID,
                variables=payload.context,
                source="news_sentiment.batch_score",
                symbol=symbol,
                metadata={"news_ids": [item.id for item in batch]},
            )
        except Exception:
            continue
        if not result.ok:
            continue
        batch_scores = _extract_batch_sentiment(result.json_payload, result.text)
        by_id = {entry["id"]: entry for entry in batch_scores if isinstance(entry.get("id"), str)}
        for item in batch:
            matched = by_id.get(item.id)
            if matched is None:
                continue
            sentiment = _to_float(matched.get("sentiment"))
            if sentiment is None:
                continue
            tag = str(matched.get("tag") or "").strip() or _tag_from_sentiment(sentiment)
            reason = str(matched.get("reason") or "").strip() or None
            updates.append(
                {
                    "id": item.id,
                    "source": item.source,
                    "title": item.title,
                    "summary": item.summary,
                    "content": item.content,
                    "symbols": list(item.symbols),
                    "sentiment": _clamp_sentiment(sentiment),
                    "sentiment_tag": tag,
                    "sentiment_reason": reason,
                    "published_at": item.published_at,
                }
            )
    return updates


def _extract_batch_sentiment(json_payload: Any, text: str | None) -> list[dict[str, Any]]:
    if isinstance(json_payload, Mapping):
        items = json_payload.get("items")
        if isinstance(items, Sequence):
            return [dict(item) for item in items if isinstance(item, Mapping)]
    if isinstance(text, str) and text.strip():
        try:
            parsed = json.loads(text)
            if isinstance(parsed, Mapping):
                items = parsed.get("items")
                if isinstance(items, Sequence):
                    return [dict(item) for item in items if isinstance(item, Mapping)]
        except Exception:
            return []
    return []


def _ensure_default_sentiment_template(llm_template_store: LlmPromptTemplateStore) -> None:
    now = datetime.now().astimezone().isoformat()
    default_template = (
        "你是金融新闻情绪分析器。请只基于附件 news.csv 逐条评分，不要合并新闻。"
        "news.csv 字段：id,title,published_at,symbol,content。"
        "请返回 JSON：{\"items\":[{\"id\":\"新闻ID\",\"sentiment\":-1到1之间小数,"
        "\"tag\":\"推荐买入|推荐卖出|看涨|看跌|中性\",\"reason\":\"简短依据\"}]}"
        "。必须为每条新闻返回一条 items 记录，id 必须与 news.csv 中原始 id 完全一致。"
        "symbol={{symbol}}。"
    )
    templates = llm_template_store.list_templates()
    replaced = False
    updated_templates: list[LlmPromptTemplate] = []
    for item in templates:
        if item.module == NEWS_LLM_MODULE and item.id == _NEWS_SENTIMENT_TEMPLATE_ID:
            updated_templates.append(
                LlmPromptTemplate(
                    id=item.id,
                    module=item.module,
                    group=NEWS_LLM_SENTIMENT_GROUP,
                    name=item.name,
                    template=default_template,
                    description=item.description,
                    output_schema_hint=item.output_schema_hint,
                    enabled=item.enabled,
                    updated_at=now,
                )
            )
            replaced = True
        else:
            updated_templates.append(item)
    if not replaced:
        updated_templates.append(
            LlmPromptTemplate(
                id=_NEWS_SENTIMENT_TEMPLATE_ID,
                module=NEWS_LLM_MODULE,
                group=NEWS_LLM_SENTIMENT_GROUP,
                name="News Sentiment Default",
                template=default_template,
                description=None,
                output_schema_hint="news sentiment json",
                enabled=True,
                updated_at=now,
            )
        )
    llm_template_store._templates = updated_templates
    llm_template_store._persist_file()


def _extract_sentiment_score(json_payload: Any, text: str | None) -> float | None:
    if isinstance(json_payload, Mapping):
        sentiment = _to_float(json_payload.get("sentiment"))
        if sentiment is not None:
            return _clamp_sentiment(sentiment)
        rating = _to_float(json_payload.get("rating"))
        if rating is not None:
            return _clamp_sentiment(rating)
    if text:
        match = _NUMBER_PATTERN.search(text)
        if match:
            parsed = _to_float(match.group(0))
            if parsed is not None:
                return _clamp_sentiment(parsed)
    return None


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp_sentiment(value: float) -> float:
    return max(-1.0, min(1.0, float(value)))


def _tag_from_sentiment(value: float) -> str:
    score = _clamp_sentiment(value)
    if score >= 0.6:
        return "推荐买入"
    if score >= 0.2:
        return "看涨"
    if score <= -0.6:
        return "推荐卖出"
    if score <= -0.2:
        return "看跌"
    return "中性"


async def _run_refresh_job(
    *,
    job_id: str,
    source_registry: NewsSourceRegistry,
    repository,
    symbol: str | None,
    limit: int,
    redis_manager: Any | None,
    audit_reporter: Any | None,
) -> None:
    try:
        sources = [source for source in source_registry.list_sources() if source.enabled]
        if symbol:
            requested = symbol.strip().upper()
            sources = [
                source
                for source in sources
                if requested in {
                    str(item).strip().upper()
                    for item in (
                        source.params.get("symbols")
                        if isinstance(source.params.get("symbols"), Sequence)
                        else []
                    )
                }
                or requested == str(source.name or source.source_id).strip().upper()
            ]
        if not sources:
            failed = _JOB_STORE.update(
                job_id,
                status="failed",
                processed=0,
                total=0,
                progress=1.0,
                message="未找到有效的新闻订阅配置，请先保存 news 配置。",
            )
            if failed is not None:
                await _publish_job_event(redis_manager, failed)
            return
        total = max(len(sources), 1)
        _JOB_STORE.update(
            job_id,
            total=total,
            processed=0,
            progress=0.0,
            message="开始刷新新闻源",
            result={
                "stage": "starting",
                "source_results": [],
                "eta_seconds": _estimate_refresh_eta_seconds(sources=sources, next_index=-1),
            },
        )
        job = _JOB_STORE.get(job_id)
        if job is not None:
            await _publish_job_event(redis_manager, job)
        processed = 0
        source_results: list[dict[str, Any]] = []
        total_fetched = 0
        total_ingested = 0
        error_count = 0
        for source_index, source in enumerate(sources):
            source_timeout_seconds = _resolve_refresh_source_timeout_seconds(source)
            source_limit = limit
            if isinstance(source.params, Mapping):
                raw_limit = source.params.get("limit_per_symbol") or source.params.get("limitPerSymbol")
                try:
                    source_limit = max(1, min(int(raw_limit), 200))
                except (TypeError, ValueError):
                    source_limit = limit
            source_symbols = (
                source.params.get("symbols")
                if isinstance(source.params, Mapping)
                else []
            )
            current_symbol = None
            if isinstance(source_symbols, Sequence) and not isinstance(source_symbols, (str, bytes, bytearray)):
                for item in source_symbols:
                    token = str(item).strip().upper()
                    if token:
                        current_symbol = token
                        break
            source_started_at = datetime.now(UTC)
            source_total_fetched = 0
            source_total_ingested = 0
            source_passes = 0
            source_cursor_before: datetime | None = None
            source_last_execution = None
            source_error_class: str | None = None
            source_error_message: str | None = None
            source_message = "Source test completed"
            source_diagnostics: dict[str, Any] = {}
            before_source = _JOB_STORE.update(
                job_id,
                processed=processed,
                total=total,
                progress=processed / total if total else 1.0,
                message=f"正在抓取 {source.source_name}",
                result={
                    "stage": "fetching_source",
                    "current_source_id": source.source_id,
                    "current_source_name": source.source_name,
                    "current_symbol": current_symbol,
                    "current_limit": source_limit,
                    "current_fetch_limit": _resolve_refresh_fetch_limit(
                        requested_new_items=source_limit,
                        source_type=source.type,
                    ),
                    "current_source_timeout_seconds": source_timeout_seconds,
                    "source_results": list(source_results),
                    "completed_sources": processed,
                    "total_sources": total,
                    "total_fetched": total_fetched,
                    "total_ingested": total_ingested,
                    "error_count": error_count,
                    "current_source_ingested_count": source_total_ingested,
                    "current_source_passes": source_passes,
                    "eta_seconds": _estimate_refresh_eta_seconds(
                        sources=sources,
                        next_index=source_index,
                    ),
                },
            )
            if before_source is not None:
                await _publish_job_event(redis_manager, before_source)

            while source_total_ingested < source_limit and source_passes < _REFRESH_SOURCE_MAX_PASSES:
                source_passes += 1
                remaining_new_items = max(source_limit - source_total_ingested, 1)
                fetch_limit = _resolve_refresh_fetch_limit(
                    requested_new_items=remaining_new_items,
                    source_type=source.type,
                )
                overrides: dict[str, Any] = {}
                if symbol:
                    overrides["symbols"] = [symbol]
                if source.type == "ib" and source_cursor_before is not None:
                    overrides["published_before"] = source_cursor_before.isoformat()
                in_progress = _JOB_STORE.update(
                    job_id,
                    processed=processed,
                    total=total,
                    progress=processed / total if total else 1.0,
                    message=f"正在抓取 {source.source_name}（第 {source_passes} 轮）",
                    result={
                        "stage": "fetching_source",
                        "current_source_id": source.source_id,
                        "current_source_name": source.source_name,
                        "current_symbol": current_symbol,
                        "current_limit": source_limit,
                        "current_fetch_limit": fetch_limit,
                        "current_source_timeout_seconds": source_timeout_seconds,
                        "current_source_ingested_count": source_total_ingested,
                        "current_source_passes": source_passes,
                        "source_results": list(source_results),
                        "completed_sources": processed,
                        "total_sources": total,
                        "total_fetched": total_fetched,
                        "total_ingested": total_ingested,
                        "error_count": error_count,
                        "eta_seconds": _estimate_refresh_eta_seconds(
                            sources=sources,
                            next_index=source_index,
                        ),
                    },
                )
                if in_progress is not None:
                    await _publish_job_event(redis_manager, in_progress)
                try:
                    source_execution = await asyncio.wait_for(
                        source_registry.test_source(
                            source_id=source.source_id,
                            overrides=overrides or None,
                            limit=fetch_limit,
                            ingest=True,
                            sample_size=1,
                            audit_reporter=audit_reporter,
                        ),
                        timeout=source_timeout_seconds,
                    )
                except asyncio.TimeoutError:
                    source_execution = _build_timed_out_source_execution(
                        source=source,
                        timeout_seconds=source_timeout_seconds,
                    )

                source_last_execution = source_execution
                source_total_fetched += source_execution.fetched_count
                source_total_ingested += source_execution.ingested_count
                source_message = source_execution.message or source_message
                source_error_class = source_execution.error_class
                source_error_message = source_execution.error_message
                source_diagnostics = dict(source_execution.diagnostics or {})
                next_cursor = _resolve_oldest_published_at(source_execution)
                if source_execution.status == "error":
                    break
                if source_execution.fetched_count <= 0:
                    break
                if source.type != "ib":
                    break
                if next_cursor is None:
                    break
                if source_cursor_before is not None and next_cursor >= source_cursor_before:
                    break
                source_cursor_before = next_cursor - timedelta(seconds=1)
                if source_execution.ingested_count <= 0 and source_execution.fetched_count < fetch_limit:
                    break

            source_execution = source_last_execution or _build_exhausted_source_execution(source=source)
            source_elapsed_seconds = max(
                (datetime.now(UTC) - source_started_at).total_seconds(),
                0.0,
            )
            processed += 1
            total_fetched += source_total_fetched
            total_ingested += source_total_ingested
            if source_execution.status == "error":
                error_count += 1
            source_results.append(
                {
                    "source_id": source.source_id,
                    "source_name": source.source_name,
                    "symbol": current_symbol,
                    "status": source_execution.status,
                    "message": source_message,
                    "passes": source_passes,
                    "limit": source_limit,
                    "fetched_count": source_total_fetched,
                    "ingested_count": source_total_ingested,
                    "latency_ms": source_execution.latency_ms,
                    "error_class": source_error_class,
                    "error_message": source_error_message,
                    "diagnostics": source_diagnostics,
                    "published_before": source_cursor_before.isoformat() if isinstance(source_cursor_before, datetime) else None,
                }
            )
            updated = _JOB_STORE.update(
                job_id,
                processed=processed,
                total=total,
                progress=processed / total if total else 1.0,
                message=f"已刷新来源 {source.source_name}",
                result={
                    "stage": "source_completed",
                    "current_source_id": source.source_id,
                    "current_source_name": source.source_name,
                    "current_symbol": current_symbol,
                    "current_fetched_count": source_total_fetched,
                    "current_ingested_count": source_total_ingested,
                    "current_source_passes": source_passes,
                    "completed_sources": processed,
                    "total_sources": total,
                    "total_fetched": total_fetched,
                    "total_ingested": total_ingested,
                    "error_count": error_count,
                    "source_results": list(source_results),
                    "eta_seconds": _estimate_refresh_eta_seconds(
                        sources=sources,
                        next_index=source_index,
                        current_elapsed_seconds=source_elapsed_seconds,
                    ),
                },
            )
            if updated is not None:
                await _publish_job_event(redis_manager, updated)
        latest_count = len(repository.list_news(symbol=symbol, limit=max(limit * max(len(sources), 1), limit)))
        failed_source_names = [
            str(entry.get("source_name") or entry.get("source_id") or "").strip()
            for entry in source_results
            if str(entry.get("status") or "").strip().lower() == "error"
        ]
        completion_message = "刷新完成"
        if failed_source_names:
            completion_message = f"刷新完成，失败来源：{', '.join(name for name in failed_source_names if name)}"
        completed = _JOB_STORE.update(
            job_id,
            status="completed",
            processed=total,
            total=total,
            progress=1.0,
            message=completion_message,
            result={
                "stage": "completed",
                "news_count": latest_count,
                "completed_sources": total,
                "total_sources": total,
                "total_fetched": total_fetched,
                "total_ingested": total_ingested,
                "error_count": error_count,
                "source_results": list(source_results),
                "eta_seconds": 0,
            },
        )
        if completed is not None:
            await _publish_job_event(redis_manager, completed)
    except Exception as exc:
        failed = _JOB_STORE.update(
            job_id,
            status="failed",
            progress=1.0,
            message=str(exc) or "刷新失败",
        )
        if failed is not None:
            await _publish_job_event(redis_manager, failed)
        raise


def _build_timed_out_source_execution(*, source: SourceSettings, timeout_seconds: float):
    from .sources.registry import SourceTestExecution

    timeout = max(float(timeout_seconds), 0.0)
    timeout_label = int(timeout) if timeout.is_integer() else round(timeout, 1)
    return SourceTestExecution(
        source_id=source.source_id,
        source_type=source.type,
        status="error",
        message=f"Source timed out after {timeout_label} seconds",
        fetched_count=0,
        ingested_count=0,
        latency_ms=float(timeout * 1000),
        sample_records=(),
        diagnostics={},
        runtime_status=dict(source.runtime_status if isinstance(source.runtime_status, Mapping) else {}),
        ingested_records=(),
        error_class="timeout",
        error_message=f"Source timed out after {timeout_label} seconds",
    )


def _build_exhausted_source_execution(*, source: SourceSettings):
    from .sources.registry import SourceTestExecution

    return SourceTestExecution(
        source_id=source.source_id,
        source_type=source.type,
        status="empty",
        message="No more recent records returned from source",
        fetched_count=0,
        ingested_count=0,
        latency_ms=0.0,
        sample_records=(),
        diagnostics={},
        runtime_status=dict(source.runtime_status if isinstance(source.runtime_status, Mapping) else {}),
        ingested_records=(),
        error_class=None,
        error_message=None,
    )


def _resolve_oldest_published_at(source_execution) -> datetime | None:
    candidates: list[datetime] = []
    for item in getattr(source_execution, "ingested_records", ()) or ():
        published_at = _coerce_news_timestamp(item.get("published_at") if isinstance(item, Mapping) else None)
        if published_at is not None:
            candidates.append(published_at)
    for item in getattr(source_execution, "sample_records", ()) or ():
        published_at = _coerce_news_timestamp(getattr(item, "published_at", None))
        if published_at is not None:
            candidates.append(published_at)
    if not candidates:
        return None
    return min(candidates)


def _coerce_news_timestamp(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    token = str(value or "").strip()
    if not token:
        return None
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _resolve_refresh_fetch_limit(*, requested_new_items: int, source_type: str | None = None) -> int:
    target = max(1, int(requested_new_items))
    normalized_source_type = str(source_type or "").strip().lower()
    if normalized_source_type != "ib":
        return target
    return min(max(target * _REFRESH_SOURCE_FETCH_OVERFETCH_MULTIPLIER, target), _REFRESH_SOURCE_FETCH_OVERFETCH_CAP)


async def _run_sentiment_job(
    *,
    app: Any | None,
    job_id: str,
    repository,
    llm_service: LlmService,
    llm_template_store: LlmPromptTemplateStore,
    builder: NewsLlmPayloadBuilder,
    symbol: str | None,
    limit: int,
    redis_manager: Any | None,
) -> None:
    _ensure_default_sentiment_template(llm_template_store)
    news_items = repository.list_news(symbol=symbol, limit=limit)
    total = len(news_items)
    _JOB_STORE.update(job_id, total=total, processed=0, progress=0.0, message="开始AI评分")
    job = _JOB_STORE.get(job_id)
    if job is not None:
        await _publish_job_event(redis_manager, job)
    updates = await _build_sentiment_updates(
        app=app,
        news_items=news_items,
        llm_service=llm_service,
        llm_template_store=llm_template_store,
        builder=builder,
    )
    if updates:
        repository.add_news_items(updates)
    completed = _JOB_STORE.update(
        job_id,
        status="completed",
        processed=total,
        total=total,
        progress=1.0,
        message="AI评分完成",
        result={"scored": len(updates), "skipped": max(total - len(updates), 0)},
    )
    if completed is not None:
        await _publish_job_event(redis_manager, completed)


async def _publish_job_event(redis_manager: Any | None, job: _NewsJob) -> None:
    if redis_manager is None:
        return
    payload = {
        "job_id": job.job_id,
        "job_type": job.job_type,
        "status": job.status,
        "symbol": job.symbol,
        "limit": job.limit,
        "progress": job.progress,
        "processed": job.processed,
        "total": job.total,
        "message": job.message,
        "result": dict(job.result),
        "created_at": job.created_at.isoformat(),
        "updated_at": job.updated_at.isoformat(),
    }
    await _WS_HUB.broadcast(_JOB_CHANNEL, payload)
    if redis_manager is None:
        return
    try:
        await PubSubChannel(redis_manager).publish(_JOB_CHANNEL, payload)
    except Exception:
        return


__all__ = ["router"]
