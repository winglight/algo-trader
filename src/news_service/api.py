"""FastAPI router for the news sentiment service."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, status

from .config import load_settings
from .dependencies import (
    IngestorDependency,
    RepositoryDependency,
    SignalPublisherDependency,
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
    NewsSeedRequest,
    SentimentSignalSummary,
    LabelDistributionEntry,
    SymbolHeatEntry,
    TrainJobRequest,
    TrainJobResponse,
)
from .background.ingestor import RawNewsRecord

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


__all__ = ["router"]
