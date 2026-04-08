"""Cron-based scheduler for background news source refreshes."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from ..dependencies import (
    get_llm_provider_config_store,
    get_llm_prompt_template_store,
    get_llm_service,
    get_news_business_config_store,
    get_news_llm_payload_builder,
    get_repository,
    get_source_registry,
)
from ..news_llm import NEWS_LLM_MODULE, NEWS_LLM_TRADE_GROUP
from ..news_llm_runs import NewsLlmRunStore, resolve_news_llm_runs_path
from ..news_config import (
    is_weekend_utc,
    is_within_utc_schedule_window,
    next_non_weekend_schedule_time,
)
from ..news_llm_workflow import generate_news_llm_signals, to_news_prompt_template
from ..sources import NewsSourceRegistry
from src.llm import LlmPromptTemplate

LOGGER = logging.getLogger(__name__)

_POLL_SECONDS = 15


class NewsFetchScheduler:
    def __init__(
        self,
        *,
        app: object | None,
        redis_manager: Any | None,
        trade_signal_repository: Any | None,
        trade_signal_channel: str | None,
    ) -> None:
        self._app = app
        self._redis_manager = redis_manager
        self._trade_signal_repository = trade_signal_repository
        self._trade_signal_channel = trade_signal_channel
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._inflight_sources: set[str] = set()
        self._inflight_symbols: set[str] = set()
        self._last_started: dict[str, datetime] = {}
        self._run_store = NewsLlmRunStore(resolve_news_llm_runs_path())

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
        due_by_symbol: dict[str, list[tuple[str, Any]]] = {}
        for source_id, source in sources.items():
            symbol = _extract_source_symbol(source)
            if not symbol:
                continue
            if source_id in self._inflight_sources or symbol in self._inflight_symbols:
                continue
            schedule = source.schedule if isinstance(source.schedule, dict) else {}
            reference = self._resolve_reference_time(source_id, source, now)
            next_run = _resolve_source_next_run(schedule, reference)
            if next_run > now:
                continue
            due_by_symbol.setdefault(symbol, []).append((source_id, source))
        for symbol, due_sources in due_by_symbol.items():
            self._inflight_symbols.add(symbol)
            for source_id, _ in due_sources:
                self._inflight_sources.add(source_id)
                self._last_started[source_id] = now
            asyncio.create_task(
                self._run_symbol_cycle(source_registry, symbol, due_sources),
                name=f"news-fetch:{symbol}",
            )

    async def _run_symbol_cycle(
        self,
        source_registry: NewsSourceRegistry,
        symbol: str,
        due_sources: list[tuple[str, Any]],
    ) -> None:
        try:
            for source_id, source in due_sources:
                await self._run_source(source_registry, source_id, source)
            await self._run_symbol_llm(symbol)
        except Exception:
            LOGGER.exception("Scheduled news fetch/llm cycle failed for %s", symbol)
        finally:
            for source_id, _ in due_sources:
                self._inflight_sources.discard(source_id)
            self._inflight_symbols.discard(symbol)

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

    async def _run_symbol_llm(self, symbol: str) -> None:
        config_store = get_news_business_config_store()
        builder = get_news_llm_payload_builder()
        repository = get_repository()
        llm_service = get_llm_service()
        llm_template_store = get_llm_prompt_template_store()
        llm_config_store = get_llm_provider_config_store()
        config = config_store.get_config()
        symbol_config = _find_symbol_config(config, symbol)
        if symbol_config is None or not symbol_config.enabled:
            return
        if not llm_config_store.get_config().url:
            LOGGER.warning("LLM URL is not configured; skipping news LLM run for %s", symbol)
            return
        prompt_id = config.active_prompt_id
        prompt = _resolve_prompt_template(config=config, prompt_id=prompt_id, llm_template_store=llm_template_store)
        if prompt is None:
            LOGGER.warning("Prompt template is not configured; skipping news LLM run for %s", symbol)
            return
        try:
            workflow = await generate_news_llm_signals(
                app=self._app,
                config=config,
                prompt=prompt,
                prompt_id=prompt_id,
                symbol=symbol,
                builder=builder,
                repository=repository,
                llm_service=llm_service,
                trade_signal_repository=self._trade_signal_repository,
                redis_manager=self._redis_manager,
                redis_channel=self._trade_signal_channel,
                max_news_items=10,
            )
            self._run_store.save_run(
                {
                    "run_id": f"scheduler-{symbol.lower()}-{asyncio.get_running_loop().time()}",
                    "trigger": "scheduler",
                    "status": "success",
                    "symbol": symbol,
                    "prompt_id": prompt_id,
                    "llm_log_id": workflow.llm_log_id,
                    "request_payload": {
                        "symbol": symbol,
                        "max_news_items": 10,
                        "strategy_dispatch_payloads": workflow.strategy_dispatch_payloads,
                    },
                    "response_payload": workflow.llm_response,
                    "signals": [signal.model_dump(mode="json", by_alias=True) for signal in workflow.signals],
                    "signal_ids": [signal.signal_id for signal in workflow.signals],
                    "message": workflow.message,
                }
            )
            if workflow.signals:
                LOGGER.info(
                    "Generated %s news LLM signals for %s after scheduled fetch: %s",
                    len(workflow.signals),
                    symbol,
                    workflow.message,
                )
            else:
                LOGGER.debug(
                    "No news LLM signals generated for %s after scheduled fetch: %s",
                    symbol,
                    workflow.message,
                )
        except Exception as exc:
            self._run_store.save_run(
                {
                    "run_id": f"scheduler-{symbol.lower()}-{asyncio.get_running_loop().time()}",
                    "trigger": "scheduler",
                    "status": "failed",
                    "symbol": symbol,
                    "prompt_id": prompt_id,
                    "llm_log_id": None,
                    "request_payload": {
                        "symbol": symbol,
                        "max_news_items": 10,
                        "strategy_dispatch_payloads": [],
                    },
                    "response_payload": {},
                    "signals": [],
                    "signal_ids": [],
                    "message": str(exc) or "LLM workflow failed after scheduled fetch.",
                    "error": "scheduler_llm_request_failed",
                }
            )
            LOGGER.exception("Failed to run news LLM workflow for %s after fetch", symbol)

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


def _resolve_source_next_run(schedule: dict[str, Any], reference: datetime) -> datetime:
    raw_interval = schedule.get("interval_minutes")
    try:
        interval_minutes = max(1, int(raw_interval))
    except (TypeError, ValueError):
        interval_minutes = 30
    cron = str(schedule.get("cron") or "").strip() or None
    return next_non_weekend_schedule_time(
        after=reference,
        interval_minutes=interval_minutes,
        cron=cron,
    )


def _extract_source_symbol(source: Any) -> str | None:
    params = source.params if hasattr(source, "params") and isinstance(source.params, dict) else {}
    symbols = params.get("symbols")
    if isinstance(symbols, list) and symbols:
        first = str(symbols[0]).strip().upper()
        return first or None
    return None


def _find_symbol_config(config: Any, symbol: str) -> Any | None:
    for entry in getattr(config, "subscriptions", []):
        raw_symbol = getattr(entry, "symbol", None)
        if isinstance(raw_symbol, str) and raw_symbol.strip().upper() == symbol:
            return entry
    return None


def _resolve_prompt_template(*, config: Any, prompt_id: str | None, llm_template_store: Any) -> Any | None:
    prompt = None
    if prompt_id:
        prompt_template = llm_template_store.find_template(NEWS_LLM_MODULE, prompt_id)
        if prompt_template is not None:
            prompt = to_news_prompt_template(prompt_template)
        elif getattr(config, "prompts", None):
            llm_template_store._templates = [
                *llm_template_store.list_templates(),
                *[
                    LlmPromptTemplate(
                        id=entry.id,
                        module=NEWS_LLM_MODULE,
                        group=getattr(entry, "group", NEWS_LLM_TRADE_GROUP),
                        name=entry.name,
                        template=entry.template,
                        description=None,
                        output_schema_hint=None,
                        enabled=True,
                        updated_at=entry.updated_at,
                    )
                    for entry in config.prompts
                ],
            ]
            llm_template_store._persist_file()
            prompt_template = llm_template_store.find_template(NEWS_LLM_MODULE, prompt_id)
            if prompt_template is not None:
                prompt = to_news_prompt_template(prompt_template)
    return prompt


__all__ = ["NewsFetchScheduler"]
