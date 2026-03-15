"""Cron-based scheduler for background news source refreshes."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from ..dependencies import get_news_business_config_store, get_source_registry
from ..news_config import (
    is_weekend_utc,
    is_within_utc_schedule_window,
    next_non_weekend_cron_time,
)
from ..sources import NewsSourceRegistry

LOGGER = logging.getLogger(__name__)

_POLL_SECONDS = 15


class NewsFetchScheduler:
    def __init__(self) -> None:
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._inflight: set[str] = set()
        self._last_started: dict[str, datetime] = {}

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run_loop(), name="news-fetch-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._tick()
            except Exception:
                LOGGER.exception("News fetch scheduler tick failed")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=_POLL_SECONDS)
            except asyncio.TimeoutError:
                continue

    async def _tick(self) -> None:
        config = get_news_business_config_store().get_config()
        source_registry: NewsSourceRegistry = get_source_registry()
        sources = {source.source_id: source for source in source_registry.list_sources() if source.enabled}
        now = datetime.now(UTC)
        if is_weekend_utc(now):
            return
        if not is_within_utc_schedule_window(
            now,
            start_time_utc=config.schedule_start_time_utc,
            end_time_utc=config.schedule_end_time_utc,
        ):
            return
        for source_id, source in sources.items():
            if source_id in self._inflight:
                continue
            schedule = source.schedule if isinstance(source.schedule, dict) else {}
            cron = str(schedule.get("cron") or "").strip()
            if not cron:
                continue
            reference = self._resolve_reference_time(source_id, source, now)
            next_run = next_non_weekend_cron_time(cron, reference)
            if next_run > now:
                continue
            self._inflight.add(source_id)
            self._last_started[source_id] = now
            asyncio.create_task(self._run_source(source_registry, source_id, source), name=f"news-fetch:{source_id}")

    async def _run_source(self, source_registry: NewsSourceRegistry, source_id: str, source: Any) -> None:
        try:
            params = source.params if hasattr(source, "params") and isinstance(source.params, dict) else {}
            raw_limit = params.get("limit_per_symbol") or params.get("limitPerSymbol") or 20
            try:
                limit = max(1, min(int(raw_limit), 200))
            except (TypeError, ValueError):
                limit = 20
            await source_registry.test_source(
                source_id=source_id,
                overrides=None,
                limit=limit,
                ingest=True,
                sample_size=1,
                audit_reporter=None,
            )
        except Exception:
            LOGGER.exception("Scheduled news fetch failed for %s", source_id)
        finally:
            self._inflight.discard(source_id)

    def _resolve_reference_time(self, source_id: str, source: Any, now: datetime) -> datetime:
        runtime = source.runtime_status if hasattr(source, "runtime_status") else {}
        last_run_at = None
        if isinstance(runtime, dict):
            raw = runtime.get("last_run_at") or runtime.get("lastRunAt")
            if isinstance(raw, str) and raw.strip():
                try:
                    last_run_at = datetime.fromisoformat(raw).astimezone(UTC)
                except ValueError:
                    last_run_at = None
        started = self._last_started.get(source_id)
        if started is not None and (last_run_at is None or started > last_run_at):
            return started
        if last_run_at is not None:
            return last_run_at
        return now.replace(second=0, microsecond=0)


__all__ = ["NewsFetchScheduler"]
