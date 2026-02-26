"""Registry that manages news sources, runtime state and test execution."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from time import perf_counter
from typing import Any, Mapping, Sequence

from src.news_service.background.ingestor import NewsIngestor, RawNewsRecord
from src.news_service.config import SourceSettings

from .base import NewsSource, SourceExecutionError, SourceFetchResult
from .crawler_source import CrawlerNewsSource
from .fetch_logs import NewsFetchLogStore, resolve_news_fetch_log_path
from .ib_source import IbNewsSource


@dataclass(slots=True, frozen=True)
class SourceTestExecution:
    source_id: str
    source_type: str
    status: str
    message: str
    fetched_count: int
    ingested_count: int
    latency_ms: float
    sample_records: Sequence[RawNewsRecord]
    diagnostics: Mapping[str, Any]
    runtime_status: Mapping[str, Any]
    error_class: str | None = None
    error_message: str | None = None


class NewsSourceRegistry:
    """Coordinates source configuration and on-demand source execution."""

    def __init__(
        self,
        ingestor: NewsIngestor,
        sources: Sequence[SourceSettings],
        *,
        fetch_log_store: NewsFetchLogStore | None = None,
    ) -> None:
        self._ingestor = ingestor
        self._fetch_logs = fetch_log_store or NewsFetchLogStore(resolve_news_fetch_log_path())
        self._source_settings: dict[str, SourceSettings] = {}
        self._source_instances: dict[str, NewsSource] = {}
        self.update_sources(sources)

    def list_sources(self) -> tuple[SourceSettings, ...]:
        items: list[SourceSettings] = []
        for source_id, source in self._source_settings.items():
            runtime = self._ingestor.get_source_runtime(source_id)
            items.append(
                SourceSettings(
                    source_id=source.source_id,
                    type=source.type,
                    enabled=source.enabled,
                    schedule=dict(source.schedule),
                    params=dict(source.params),
                    runtime_status=dict(runtime),
                    interval_seconds=source.interval_seconds,
                    name=source.source_name,
                )
            )
        return tuple(items)

    def update_sources(self, sources: Sequence[SourceSettings]) -> tuple[SourceSettings, ...]:
        normalized = _normalize_sources(sources)
        self._source_settings = {source.source_id: source for source in normalized}
        self._source_instances = {
            source.source_id: _build_source(source) for source in normalized
        }
        self._ingestor.set_sources(normalized)
        return self.list_sources()

    async def test_source(
        self,
        *,
        source_id: str,
        overrides: Mapping[str, Any] | None,
        limit: int,
        ingest: bool,
        sample_size: int,
        audit_reporter: Any | None = None,
    ) -> SourceTestExecution:
        source = self._source_instances.get(source_id)
        if source is None:
            raise KeyError(source_id)

        request_id = str(uuid.uuid4())
        started = datetime.now(UTC)
        started_perf = perf_counter()

        try:
            result = await source.fetch(overrides=overrides, limit=max(1, min(limit, 200)))
        except SourceExecutionError as exc:
            latency_ms = round((perf_counter() - started_perf) * 1000.0, 3)
            runtime = self._ingestor.report_source_runtime(
                source_id,
                run_at=started,
                success=False,
                fetched_count=0,
                ingested_count=0,
                latency_ms=latency_ms,
                error_class=exc.error_class,
                error_message=exc.message,
            )
            self._log_summary(
                request_id=request_id,
                source=source.settings,
                status="error",
                fetched_count=0,
                latency_ms=latency_ms,
                error_class=exc.error_class,
                error_message=exc.message,
                diagnostics={},
            )
            self._emit_audit_event(
                audit_reporter,
                source=source.settings,
                status="error",
                latency_ms=latency_ms,
                fetched_count=0,
                error_class=exc.error_class,
            )
            return SourceTestExecution(
                source_id=source_id,
                source_type=source.settings.type,
                status="error",
                message=exc.message,
                fetched_count=0,
                ingested_count=0,
                latency_ms=latency_ms,
                sample_records=(),
                diagnostics={},
                runtime_status=runtime,
                error_class=exc.error_class,
                error_message=exc.message,
            )

        latency_ms = round((perf_counter() - started_perf) * 1000.0, 3)
        fetched_count = len(result.records)

        ingested_count = 0
        if ingest and result.records:
            ingested_count = len(self._ingestor.ingest_batch(source_id, result.records))

        status = "success"
        if fetched_count == 0:
            status = "empty"
        if result.error_class:
            status = "error"

        runtime = self._ingestor.report_source_runtime(
            source_id,
            run_at=started,
            success=status != "error",
            fetched_count=fetched_count,
            ingested_count=ingested_count,
            latency_ms=latency_ms,
            error_class=result.error_class,
            error_message=result.error_message,
        )

        self._log_summary(
            request_id=request_id,
            source=source.settings,
            status=status,
            fetched_count=fetched_count,
            latency_ms=latency_ms,
            error_class=result.error_class,
            error_message=result.error_message,
            diagnostics=result.diagnostics,
        )
        self._log_request_traces(
            request_id=request_id,
            source=source.settings,
            traces=result.request_traces,
        )
        self._emit_audit_event(
            audit_reporter,
            source=source.settings,
            status=status,
            latency_ms=latency_ms,
            fetched_count=fetched_count,
            error_class=result.error_class,
        )

        samples = tuple(result.records[: max(1, min(sample_size, 20))])
        message = (
            result.error_message
            or ("No records returned" if status == "empty" else "Source test completed")
        )

        return SourceTestExecution(
            source_id=source_id,
            source_type=source.settings.type,
            status=status,
            message=message,
            fetched_count=fetched_count,
            ingested_count=ingested_count,
            latency_ms=latency_ms,
            sample_records=samples,
            diagnostics=dict(result.diagnostics),
            runtime_status=runtime,
            error_class=result.error_class,
            error_message=result.error_message,
        )

    def _log_summary(
        self,
        *,
        request_id: str,
        source: SourceSettings,
        status: str,
        fetched_count: int,
        latency_ms: float,
        error_class: str | None,
        error_message: str | None,
        diagnostics: Mapping[str, Any],
    ) -> None:
        self._fetch_logs.log(
            {
                "request_id": request_id,
                "source_id": source.source_id,
                "source_type": source.type,
                "status": status,
                "latency_ms": latency_ms,
                "count": fetched_count,
                "error_class": error_class,
                "error_message": error_message,
                "diagnostics": dict(diagnostics),
            }
        )

    def _log_request_traces(
        self,
        *,
        request_id: str,
        source: SourceSettings,
        traces: Sequence[Any],
    ) -> None:
        for trace in traces:
            self._fetch_logs.log(
                {
                    "request_id": request_id,
                    "source_id": source.source_id,
                    "source_type": source.type,
                    "target": getattr(trace, "target", None),
                    "symbol": getattr(trace, "symbol", None),
                    "provider": getattr(trace, "provider", None),
                    "con_id": getattr(trace, "con_id", None),
                    "status": getattr(trace, "status", None),
                    "latency_ms": getattr(trace, "latency_ms", None),
                    "count": getattr(trace, "item_count", None),
                    "error_class": getattr(trace, "error_class", None),
                    "details": dict(getattr(trace, "details", {}) or {}),
                }
            )

    def _emit_audit_event(
        self,
        reporter: Any | None,
        *,
        source: SourceSettings,
        status: str,
        latency_ms: float,
        fetched_count: int,
        error_class: str | None,
    ) -> None:
        if reporter is None or not hasattr(reporter, "emit_nowait"):
            return
        reporter.emit_nowait(
            event_name="news.source.fetch",
            stage="error" if status == "error" else "success",
            level="warning" if status == "error" else "info",
            params={
                "source_id": source.source_id,
                "source_type": source.type,
                "status": status,
                "latency_ms": latency_ms,
                "count": fetched_count,
                "error_class": error_class,
            },
        )


class _MockNewsSource(NewsSource):
    async def fetch(
        self,
        *,
        overrides: Mapping[str, Any] | None = None,
        limit: int = 20,
    ) -> SourceFetchResult:
        params = self.resolve_params(overrides)
        now = datetime.now(UTC)
        symbols = [str(item).strip().upper() for item in params.get("symbols", []) if str(item).strip()]
        if not symbols:
            symbols = ["NQ"]
        records = [
            RawNewsRecord(
                source=self.settings.source_id,
                title=f"Mock headline for {symbols[0]}",
                summary="Generated by mock source",
                symbols=symbols,
                sentiment=0.0,
                published_at=now,
            )
        ]
        return SourceFetchResult(
            source_id=self.settings.source_id,
            source_type=self.settings.type,
            records=tuple(records[: max(1, min(limit, 20))]),
            diagnostics={"mode": "mock"},
        )


def _normalize_sources(sources: Sequence[SourceSettings]) -> tuple[SourceSettings, ...]:
    normalized: list[SourceSettings] = []
    seen: set[str] = set()
    for source in sources:
        source_id = source.source_id.strip()
        if not source_id or source_id in seen:
            continue
        seen.add(source_id)
        schedule = dict(source.schedule)
        if "interval_seconds" not in schedule and "intervalSeconds" not in schedule:
            schedule["interval_seconds"] = source.interval_seconds
        normalized.append(
            SourceSettings(
                source_id=source_id,
                type=(source.type or "mock").strip().lower(),
                enabled=bool(source.enabled),
                schedule=schedule,
                params=dict(source.params),
                runtime_status=dict(source.runtime_status),
                interval_seconds=max(1, int(source.interval_seconds)),
                name=source.source_name,
            )
        )
    if normalized:
        return tuple(normalized)
    return (SourceSettings(source_id="mock-feed", type="mock"),)


def _build_source(source: SourceSettings) -> NewsSource:
    source_type = (source.type or "mock").strip().lower()
    if source_type == "ib":
        return IbNewsSource(source)
    if source_type in {"web_crawler", "crawler"}:
        return CrawlerNewsSource(source)
    return _MockNewsSource(source)


__all__ = ["NewsSourceRegistry", "SourceTestExecution"]
