"""FastAPI router for the news sentiment service."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Mapping, Sequence

from fastapi import APIRouter, Depends, HTTPException, Request, status

from .config import SourceSettings, load_settings
from .dependencies import (
    IngestorDependency,
    LlmPromptTemplateStoreDependency,
    LlmServiceDependency,
    RepositoryDependency,
    SignalPublisherDependency,
    SourceRegistryDependency,
)
from .inference.router import router as inference_router
from .news_llm_router import router as news_llm_router
from .llm_logs_router import router as llm_logs_router
from .schemas import (
    ModelMetadata,
    ModelRegistrationRequest,
    NewsHeadlineSummary,
    NewsItem,
    NewsOverviewResponse,
    NewsQuery,
    NewsQueryResponse,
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

_NEWS_SENTIMENT_MODULE = "news_sentiment"
_NEWS_SENTIMENT_TEMPLATE_ID = "news-sentiment-default"
_NUMBER_PATTERN = re.compile(r"[-+]?\d*\.?\d+")

_SETTINGS = load_settings()
router = APIRouter(prefix=_SETTINGS.api_prefix, tags=["News Service"])
router.include_router(inference_router)
router.include_router(news_llm_router)
router.include_router(llm_logs_router)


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

    items = repository.list_news(symbol=query.symbol, limit=query.limit)
    payload = [NewsItem.model_validate(item.model_dump()) for item in items]
    return NewsQueryResponse(items=payload, total=len(payload))


@router.post("/news/sentiment/score", response_model=NewsSentimentScoreResponse)
async def score_news_sentiment(
    request: NewsSentimentScoreRequest,
    llm_service: LlmService = LlmServiceDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
    repository=RepositoryDependency,
) -> NewsSentimentScoreResponse:
    _ensure_default_sentiment_template(llm_template_store)
    symbol = request.symbol.strip().upper() if isinstance(request.symbol, str) and request.symbol.strip() else None
    news_items = repository.list_news(symbol=symbol, limit=request.limit)
    scored = await _score_news_items(
        news_items=news_items,
        llm_service=llm_service,
        llm_template_store=llm_template_store,
        repository=repository,
    )
    total = len(news_items)
    return NewsSentimentScoreResponse(total=total, scored=scored, skipped=max(total - scored, 0))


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


@router.get("/news/sources", response_model=NewsSourcesResponse)
def list_sources(source_registry: NewsSourceRegistry = SourceRegistryDependency) -> NewsSourcesResponse:
    sources = [_to_source_config(source) for source in source_registry.list_sources()]
    return NewsSourcesResponse(sources=sources)


@router.put("/news/sources", response_model=NewsSourcesResponse)
def update_sources(
    request: NewsSourcesUpdateRequest,
    source_registry: NewsSourceRegistry = SourceRegistryDependency,
) -> NewsSourcesResponse:
    settings = tuple(_to_source_settings(source) for source in request.sources)
    updated = source_registry.update_sources(settings)
    return NewsSourcesResponse(sources=[_to_source_config(source) for source in updated])


@router.post("/news/sources/test", response_model=NewsSourceTestResponse)
async def test_source(
    request: NewsSourceTestRequest,
    http_request: Request,
    source_registry: NewsSourceRegistry = SourceRegistryDependency,
    llm_service: LlmService = LlmServiceDependency,
    llm_template_store: LlmPromptTemplateStore = LlmPromptTemplateStoreDependency,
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
    repository,
) -> None:
    if not ingested_records:
        return
    _ensure_default_sentiment_template(llm_template_store)
    if llm_template_store.find_template(_NEWS_SENTIMENT_MODULE, _NEWS_SENTIMENT_TEMPLATE_ID) is None:
        return
    updates: list[dict[str, Any]] = []
    for item in ingested_records[:20]:
        title = str(item.get("title") or "").strip()
        summary = str(item.get("summary") or "").strip()
        source = str(item.get("source") or "").strip()
        published_at = item.get("published_at")
        if isinstance(published_at, datetime):
            published_token = published_at.isoformat()
        elif published_at is None:
            published_token = None
        else:
            published_token = str(published_at)
        if not title:
            continue
        try:
            result = await llm_service.run(
                module=_NEWS_SENTIMENT_MODULE,
                template_id=_NEWS_SENTIMENT_TEMPLATE_ID,
                variables={
                    "title": title,
                    "summary": summary,
                    "source": source,
                    "symbols": list(item.get("symbols") or []),
                    "published_at": published_token,
                },
            )
        except Exception:
            continue
        if not result.ok:
            continue
        sentiment = _extract_sentiment_score(result.json_payload, result.text)
        if sentiment is None:
            continue
        updates.append(
            {
                "id": item.get("id"),
                "source": source,
                "title": title,
                "summary": summary,
                "symbols": list(item.get("symbols") or []),
                "sentiment": sentiment,
                "published_at": published_at,
            }
        )
    if updates:
        repository.add_news_items(updates)


async def _score_news_items(
    *,
    news_items: Sequence[NewsItem],
    llm_service: LlmService,
    llm_template_store: LlmPromptTemplateStore,
    repository,
) -> int:
    if not news_items:
        return 0
    if llm_template_store.find_template(_NEWS_SENTIMENT_MODULE, _NEWS_SENTIMENT_TEMPLATE_ID) is None:
        return 0
    updates: list[dict[str, Any]] = []
    for item in news_items:
        try:
            result = await llm_service.run(
                module=_NEWS_SENTIMENT_MODULE,
                template_id=_NEWS_SENTIMENT_TEMPLATE_ID,
                variables={
                    "title": item.title,
                    "summary": item.summary,
                    "source": item.source,
                    "symbols": list(item.symbols),
                    "published_at": item.published_at.isoformat(),
                },
            )
        except Exception:
            continue
        if not result.ok:
            continue
        sentiment = _extract_sentiment_score(result.json_payload, result.text)
        if sentiment is None:
            continue
        updates.append(
            {
                "id": item.id,
                "source": item.source,
                "title": item.title,
                "summary": item.summary,
                "symbols": list(item.symbols),
                "sentiment": sentiment,
                "published_at": item.published_at,
            }
        )
    if not updates:
        return 0
    repository.add_news_items(updates)
    return len(updates)


def _ensure_default_sentiment_template(llm_template_store: LlmPromptTemplateStore) -> None:
    if llm_template_store.find_template(_NEWS_SENTIMENT_MODULE, _NEWS_SENTIMENT_TEMPLATE_ID) is not None:
        return
    now = datetime.now().astimezone().isoformat()
    llm_template_store._templates = [
        *llm_template_store.list_templates(),
        LlmPromptTemplate(
            id=_NEWS_SENTIMENT_TEMPLATE_ID,
            module=_NEWS_SENTIMENT_MODULE,
            name="News Sentiment Default",
            template=(
                "你是金融新闻情绪分析器。请仅返回 JSON，格式："
                "{\"sentiment\":-1到1之间的小数,\"reason\":\"简短依据\"}。"
                "标题：{{title}}。摘要：{{summary}}。来源：{{source}}。标的：{{symbols}}。"
            ),
            description=None,
            output_schema_hint="news sentiment json",
            enabled=True,
            updated_at=now,
        ),
    ]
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


__all__ = ["router"]
