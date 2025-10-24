"""Dependency container for the news sentiment service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Mapping, MutableMapping, MutableSequence, Optional, Sequence
from uuid import uuid4

from fastapi import Depends

from pathlib import Path

from .background.ingestor import NewsIngestor
from .background.publisher import InMemorySignalBackend, SignalPublisher
from .config import NewsServiceSettings, load_settings
from .inference.cache import PredictionCache
from .inference.predictor import SentimentPredictor
from .schemas import ModelMetadata, NewsItem


class InMemoryNewsRepository:
    """In-memory repository used for development and unit tests."""

    def __init__(self, default_model_version: str) -> None:
        self._news: MutableSequence[NewsItem] = []
        self._models: MutableMapping[str, ModelMetadata] = {}
        self._training_jobs: MutableMapping[str, Mapping[str, object]] = {}
        self._default_model_version: str = default_model_version
        self._active_model_version: str = default_model_version

        self.register_model_version(
            default_model_version,
            description="Initial placeholder sentiment model",
            metrics={"accuracy": 0.0},
        )

    def add_news_items(self, items: Sequence[Mapping[str, object]]) -> None:
        existing_ids = {item.id for item in self._news}
        for payload in items:
            item = NewsItem(**payload)
            if item.id in existing_ids:
                continue
            self._news.insert(0, item)
            existing_ids.add(item.id)

    def list_news(self, *, symbol: Optional[str], limit: int) -> Sequence[NewsItem]:
        if symbol:
            filtered = [item for item in self._news if symbol.upper() in item.symbols]
        else:
            filtered = list(self._news)
        return filtered[:limit]

    def iter_news(self) -> Sequence[NewsItem]:
        """Return all stored news items in insertion order."""

        return tuple(self._news)

    def create_training_job(self, payload: Mapping[str, object]) -> str:
        job_id = str(uuid4())
        self._training_jobs[job_id] = dict(payload)
        return job_id

    def get_training_job(self, job_id: str) -> Optional[Mapping[str, object]]:
        return self._training_jobs.get(job_id)

    def register_model_version(
        self,
        version: str,
        *,
        description: Optional[str] = None,
        metrics: Optional[Mapping[str, float]] = None,
    ) -> None:
        metadata = ModelMetadata(
            version=version,
            description=description,
            metrics=metrics or {},
            registered_at=datetime.now(UTC),
        )
        self._models[version] = metadata
        if version == self._default_model_version:
            self._active_model_version = version

    def get_model(self, version: str) -> Optional[ModelMetadata]:
        return self._models.get(version)

    def get_latest_model(self) -> ModelMetadata:
        if not self._models:
            raise LookupError("no models registered")
        last_version = next(reversed(self._models))
        return self._models[last_version]

    def get_active_model(self) -> ModelMetadata:
        model = self._models.get(self._active_model_version)
        if model is None:
            raise LookupError("active model version not available")
        return model

    def activate_model(self, version: str) -> ModelMetadata:
        model = self.get_model(version)
        if model is None:
            raise KeyError(f"model version {version} not found")
        self._active_model_version = version
        return model

    def clear(self) -> None:
        self._news.clear()
        self._training_jobs.clear()
        self._active_model_version = self._default_model_version

    def iter_training_jobs(self) -> Sequence[Mapping[str, object]]:
        """Return a snapshot of pending training jobs."""

        return tuple(self._training_jobs.values())


@dataclass(frozen=True)
class _Container:
    settings: NewsServiceSettings
    repository: InMemoryNewsRepository
    ingestor: NewsIngestor
    publisher: SignalPublisher
    backend: InMemorySignalBackend
    predictor: SentimentPredictor
    cache: PredictionCache


@lru_cache()
def _create_container() -> _Container:
    settings = load_settings()
    backend = InMemorySignalBackend()
    repository = InMemoryNewsRepository(settings.default_model_version)
    ingestor = NewsIngestor(repository, settings.ingestion)
    model_root = Path(settings.model_registry_path)
    model_root.mkdir(parents=True, exist_ok=True)

    publisher = SignalPublisher(
        settings.publisher.signal_channel,
        backend,
        activation_channel=settings.inference.activation_channel,
    )
    predictor = SentimentPredictor(model_root)
    cache = PredictionCache(
        ttl_seconds=settings.inference.cache.ttl_seconds,
        max_items=settings.inference.cache.max_items,
    )
    return _Container(
        settings=settings,
        repository=repository,
        ingestor=ingestor,
        publisher=publisher,
        backend=backend,
        predictor=predictor,
        cache=cache,
    )


def reset_container_for_tests() -> None:
    """Reset the cached container to guarantee test isolation."""

    _create_container.cache_clear()


def get_settings() -> NewsServiceSettings:
    return _create_container().settings


def get_repository() -> InMemoryNewsRepository:
    return _create_container().repository


def get_ingestor() -> NewsIngestor:
    return _create_container().ingestor


def get_signal_publisher() -> SignalPublisher:
    return _create_container().publisher


def get_signal_backend() -> InMemorySignalBackend:
    return _create_container().backend


def get_predictor() -> SentimentPredictor:
    return _create_container().predictor


def get_prediction_cache() -> PredictionCache:
    return _create_container().cache


SettingsDependency = Depends(get_settings)
RepositoryDependency = Depends(get_repository)
IngestorDependency = Depends(get_ingestor)
SignalPublisherDependency = Depends(get_signal_publisher)
PredictorDependency = Depends(get_predictor)
PredictionCacheDependency = Depends(get_prediction_cache)


__all__ = [
    "get_settings",
    "get_repository",
    "get_ingestor",
    "get_signal_publisher",
    "get_signal_backend",
    "get_predictor",
    "get_prediction_cache",
    "reset_container_for_tests",
    "SettingsDependency",
    "RepositoryDependency",
    "IngestorDependency",
    "SignalPublisherDependency",
    "PredictorDependency",
    "PredictionCacheDependency",
    "InMemoryNewsRepository",
]
