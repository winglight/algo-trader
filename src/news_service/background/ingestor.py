"""Background data ingestion utilities for the news service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Iterable, Mapping, MutableSequence, Sequence
from uuid import uuid4

from src.news_service.config import IngestionSettings


@dataclass(frozen=True)
class RawNewsRecord:
    """Representation of a fetched news record before normalisation."""

    source: str
    title: str
    summary: str
    symbols: Sequence[str]
    sentiment: float
    published_at: datetime


class NewsIngestor:
    """Simple ingestor that normalises fetched records and stores them."""

    def __init__(self, repository: "NewsRepository", settings: IngestionSettings) -> None:
        self._repository = repository
        self._settings = settings

    @property
    def sources(self) -> tuple[str, ...]:
        """Return the names of enabled sources."""

        return tuple(source.name for source in self._settings.enabled_sources())

    def ingest_batch(self, source: str, records: Iterable[Mapping[str, object] | RawNewsRecord]) -> MutableSequence[Mapping[str, object]]:
        """Ingest a batch of records coming from the specified source."""

        if source not in self.sources:
            return []

        normalised: list[Mapping[str, object]] = []
        limit = self._settings.batch_size

        for index, record in enumerate(records):
            if index >= limit:
                break

            payload = self._coerce_record(source, record)
            if payload is None:
                continue
            normalised.append(payload)

        if normalised:
            self._repository.add_news_items(normalised)

        return normalised

    def _coerce_record(
        self,
        source: str,
        record: Mapping[str, object] | RawNewsRecord,
    ) -> Mapping[str, object] | None:
        if isinstance(record, RawNewsRecord):
            data = {
                "title": record.title,
                "summary": record.summary,
                "symbols": list(record.symbols),
                "sentiment": float(record.sentiment),
                "published_at": record.published_at,
            }
        elif isinstance(record, Mapping):
            data = dict(record)
        else:
            return None

        title = str(data.get("title", "")).strip()
        summary = str(data.get("summary", data.get("content", ""))).strip()
        if not title:
            return None

        symbols_raw = data.get("symbols", [])
        if isinstance(symbols_raw, str):
            symbols = [symbols_raw]
        elif isinstance(symbols_raw, Iterable):
            symbols = [str(symbol).upper() for symbol in symbols_raw]
        else:
            symbols = []

        published = data.get("published_at")
        if isinstance(published, datetime):
            published_at = published.astimezone(UTC)
        elif isinstance(published, str) and published:
            try:
                published_at = datetime.fromisoformat(published).astimezone(UTC)
            except ValueError:
                published_at = datetime.now(UTC)
        else:
            published_at = datetime.now(UTC)

        sentiment = float(data.get("sentiment", 0.0))

        return {
            "id": data.get("id", f"{source}:{uuid4()}"),
            "source": source,
            "title": title,
            "summary": summary,
            "symbols": symbols,
            "sentiment": sentiment,
            "published_at": published_at,
        }


class NewsRepository:
    """Protocol-like minimal interface for repositories used by the ingestor."""

    def add_news_items(self, items: Sequence[Mapping[str, object]]) -> None:  # pragma: no cover - interface definition only.
        raise NotImplementedError


__all__ = ["NewsIngestor", "RawNewsRecord", "NewsRepository"]
