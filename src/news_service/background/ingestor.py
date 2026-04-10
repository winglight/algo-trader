"""Background data ingestion utilities for the news service."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Iterable, Mapping, MutableMapping, MutableSequence, Sequence
from uuid import uuid4

from src.news_service.config import IngestionSettings, SourceSettings
from src.news_service.time_utils import (
    NEWS_PUBLISHED_AT_FALLBACK_TIMEZONE,
    parse_timestamp,
    to_utc,
    utc_now,
)


@dataclass(frozen=True)
class RawNewsRecord:
    """Representation of a fetched news record before normalisation."""

    source: str | None
    title: str
    summary: str
    content: str | None
    symbols: Sequence[str]
    sentiment: float
    published_at: datetime


class NewsIngestor:
    """Simple ingestor that normalises fetched records and stores them."""

    def __init__(self, repository: "NewsRepository", settings: IngestionSettings) -> None:
        self._repository = repository
        self._settings = settings
        self._source_settings: tuple[SourceSettings, ...] = tuple(settings.sources)
        self._source_runtime: dict[str, MutableMapping[str, Any]] = {
            source.source_id: dict(source.runtime_status) for source in self._source_settings
        }
        self._source_by_id: dict[str, SourceSettings] = {}
        self._source_aliases: dict[str, str] = {}
        self._enabled_source_ids: set[str] = set()
        self._refresh_source_index()

    @property
    def sources(self) -> tuple[str, ...]:
        """Return source identifiers that are currently enabled."""

        return tuple(source.source_id for source in self._source_settings if source.enabled)

    @property
    def source_settings(self) -> tuple[SourceSettings, ...]:
        return self._source_settings

    def set_sources(self, sources: Sequence[SourceSettings]) -> None:
        """Replace source definitions at runtime."""

        merged_runtime: dict[str, MutableMapping[str, Any]] = {}
        for source in sources:
            runtime = dict(source.runtime_status)
            existing = self._source_runtime.get(source.source_id)
            if existing:
                runtime = {**runtime, **existing}
            merged_runtime[source.source_id] = runtime

        self._source_settings = tuple(sources)
        self._source_runtime = merged_runtime
        self._refresh_source_index()

    def resolve_source_id(self, source: str) -> str | None:
        token = str(source or "").strip()
        if not token:
            return None
        if token in self._source_by_id:
            return token
        return self._source_aliases.get(token.lower())

    def get_source_runtime(self, source_id: str) -> Mapping[str, Any]:
        resolved = self.resolve_source_id(source_id) or source_id
        return dict(self._source_runtime.get(resolved, {}))

    def list_source_runtime(self) -> Mapping[str, Mapping[str, Any]]:
        return {key: dict(value) for key, value in self._source_runtime.items()}

    def report_source_runtime(
        self,
        source_id: str,
        *,
        run_at: datetime,
        success: bool,
        fetched_count: int,
        ingested_count: int,
        latency_ms: float,
        error_class: str | None = None,
        error_message: str | None = None,
    ) -> Mapping[str, Any]:
        resolved = self.resolve_source_id(source_id) or source_id
        runtime = self._source_runtime.setdefault(resolved, {})

        total_runs = _coerce_int(runtime.get("total_runs"), 0) + 1
        total_errors = _coerce_int(runtime.get("total_errors"), 0)
        empty_runs = _coerce_int(runtime.get("empty_runs"), 0)

        if not success:
            total_errors += 1
        if fetched_count <= 0:
            empty_runs += 1

        previous_avg = _coerce_float(runtime.get("avg_latency_ms"), 0.0)
        avg_latency = ((previous_avg * (total_runs - 1)) + float(latency_ms)) / total_runs

        runtime.update(
            {
                "last_run_at": run_at.astimezone(UTC).isoformat(),
                "last_items_count": int(fetched_count),
                "last_ingested_count": int(ingested_count),
                "last_latency_ms": round(float(latency_ms), 3),
                "avg_latency_ms": round(avg_latency, 3),
                "total_runs": total_runs,
                "total_errors": total_errors,
                "empty_runs": empty_runs,
                "healthy": bool(success),
                "last_error_class": error_class,
                "last_error": error_message,
            }
        )
        if success:
            runtime["last_success_at"] = run_at.astimezone(UTC).isoformat()
        return dict(runtime)

    def ingest_batch(self, source: str, records: Iterable[Mapping[str, object] | RawNewsRecord]) -> MutableSequence[Mapping[str, object]]:
        """Ingest a batch of records coming from the specified source."""

        resolved_source = self.resolve_source_id(source)
        if resolved_source is None:
            return []
        if resolved_source not in self._enabled_source_ids:
            return []

        normalised: list[Mapping[str, object]] = []
        limit = self._settings.batch_size

        for index, record in enumerate(records):
            if index >= limit:
                break

            payload = self._coerce_record(resolved_source, record)
            if payload is None:
                continue
            normalised.append(payload)

        if not normalised:
            return []

        inserted = self._repository.add_news_items(normalised)
        return list(inserted)

    def _refresh_source_index(self) -> None:
        self._source_by_id = {source.source_id: source for source in self._source_settings}
        self._source_aliases = {}
        self._enabled_source_ids = {
            source.source_id for source in self._source_settings if source.enabled
        }
        for source in self._source_settings:
            aliases = {source.source_id, source.source_name}
            for alias in aliases:
                token = str(alias or "").strip()
                if token:
                    self._source_aliases[token.lower()] = source.source_id

    def _coerce_record(
        self,
        source: str,
        record: Mapping[str, object] | RawNewsRecord,
    ) -> Mapping[str, object] | None:
        source_settings = self._source_by_id.get(source)
        if isinstance(record, RawNewsRecord):
            data = {
                "source": record.source,
                "title": record.title,
                "summary": record.summary,
                "content": record.content,
                "symbols": list(record.symbols),
                "sentiment": float(record.sentiment),
                "sentiment_tag": None,
                "sentiment_reason": None,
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
        if not summary:
            summary = title
        content = str(data.get("content") or data.get("detail") or "").strip()
        if not content or content == title:
            content = ""

        symbols_raw = data.get("symbols", [])
        if isinstance(symbols_raw, str):
            symbols = [symbols_raw]
        elif isinstance(symbols_raw, Iterable):
            symbols = [str(symbol).upper() for symbol in symbols_raw]
        else:
            symbols = []

        published = data.get("published_at")
        if isinstance(published, datetime):
            published_at = to_utc(
                published,
                assume_tz=NEWS_PUBLISHED_AT_FALLBACK_TIMEZONE,
            )
        elif isinstance(published, str) and published:
            published_at = (
                parse_timestamp(
                    published,
                    assume_tz=NEWS_PUBLISHED_AT_FALLBACK_TIMEZONE,
                )
                or utc_now()
            )
        else:
            published_at = utc_now()

        sentiment = float(data.get("sentiment", 0.0))

        source_value = _resolve_source_value(
            data,
            fallback_source=source,
            configured_source_name=source_settings.source_name if source_settings is not None else None,
        )
        return {
            "id": data.get("id", f"{source}:{uuid4()}"),
            "source": source_value,
            "title": title,
            "summary": summary,
            "content": content or None,
            "symbols": symbols,
            "sentiment": sentiment,
            "sentiment_tag": data.get("sentiment_tag"),
            "sentiment_reason": data.get("sentiment_reason"),
            "published_at": published_at,
        }


class NewsRepository:
    """Protocol-like minimal interface for repositories used by the ingestor."""

    def add_news_items(self, items: Sequence[Mapping[str, object]]) -> Sequence[Mapping[str, object]]:  # pragma: no cover - interface definition only.
        raise NotImplementedError


def _coerce_int(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _coerce_float(value: object, default: float) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _resolve_source_value(
    data: Mapping[str, object],
    fallback_source: str,
    configured_source_name: str | None = None,
) -> str | None:
    candidates = [
        data.get("provider_name"),
        data.get("provider"),
        data.get("provider_code"),
        data.get("providerCode"),
        data.get("publisher"),
        data.get("source_name"),
        data.get("sourceName"),
        data.get("source"),
    ]
    for raw in candidates:
        normalized = _normalize_source_text(raw)
        if normalized:
            return _combine_source_names(configured_source_name, normalized)
    title = str(data.get("title") or "").strip()
    from_title = _source_from_title(title)
    if from_title:
        return _combine_source_names(configured_source_name, from_title)
    normalized_fallback = _normalize_source_text(fallback_source)
    return _combine_source_names(configured_source_name, normalized_fallback)


def _combine_source_names(primary: str | None, secondary: str | None) -> str | None:
    normalized_primary = _normalize_source_text(primary)
    normalized_secondary = _normalize_source_text(secondary)
    if normalized_primary and normalized_secondary:
        if normalized_primary.lower() == normalized_secondary.lower():
            return normalized_primary
        if normalized_secondary.lower().startswith(f"{normalized_primary.lower()}-"):
            return normalized_secondary
        return f"{normalized_primary}-{normalized_secondary}"
    return normalized_primary or normalized_secondary


def _normalize_source_text(value: object) -> str | None:
    token = str(value or "").strip()
    if not token:
        return None
    lowered = token.lower()
    meaningless = {
        "unknown",
        "crawler-main",
        "crawler",
        "news",
        "news-source",
        "ib",
        "ib-main",
        "ib-primary",
    }
    if lowered in meaningless:
        return None
    return token


def _source_from_title(title: str) -> str | None:
    token = str(title or "").strip()
    if not token:
        return None
    for separator in (" - ", " — ", " | "):
        if separator not in token:
            continue
        candidate = token.rsplit(separator, 1)[-1].strip()
        normalized = _normalize_source_text(candidate)
        if normalized:
            return normalized
    return None


__all__ = ["NewsIngestor", "RawNewsRecord", "NewsRepository"]
