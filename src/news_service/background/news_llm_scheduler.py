"""Async scheduler for running the news LLM signal generation loop."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Iterable

from ati_shared_sdk.redis_client.manager import RedisClientManager

from ..dependencies import (
    get_llm_provider_config_store,
    get_llm_prompt_template_store,
    get_llm_service,
    get_news_business_config_store,
    get_news_llm_payload_builder,
    get_repository,
)
from ..news_llm import NEWS_LLM_MODULE, NEWS_LLM_TRADE_GROUP
from ..news_llm_runs import NewsLlmRunStore, resolve_news_llm_runs_path
from ..news_config import NewsBusinessConfig
from ..news_config import (
    is_scheduler_weekend,
    next_non_weekend_cron_time,
)
from ati_shared_sdk.llm import LlmPromptTemplate
from ..news_llm_workflow import generate_news_llm_signals, to_news_prompt_template
from ..time_utils import NEWS_STORAGE_TIMEZONE
from ..trade_signal_repository import NewsTradeSignalRepository

LOGGER = logging.getLogger(__name__)

_REFRESH_INTERVAL_SECONDS = 15
_DISABLED_POLL_INTERVAL_SECONDS = 30


class NewsLlmScheduler:
    """Schedules LLM signal generation runs for configured symbols."""

    def __init__(
        self,
        *,
        app: object | None,
        redis_manager: RedisClientManager | None,
        trade_signal_repository: NewsTradeSignalRepository | None,
        trade_signal_channel: str | None,
    ) -> None:
        self._app = app
        self._redis_manager = redis_manager
        self._trade_signal_repository = trade_signal_repository
        self._trade_signal_channel = trade_signal_channel
        self._run_store = NewsLlmRunStore(resolve_news_llm_runs_path())
        self._stop_event = asyncio.Event()
        self._manager_task: asyncio.Task[None] | None = None
        self._symbol_tasks: dict[str, asyncio.Task[None]] = {}

    async def start(self) -> None:
        if self._manager_task is not None:
            return
        self._manager_task = asyncio.create_task(self._run_manager(), name="news-llm-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        tasks = list(self._symbol_tasks.values())
        for task in tasks:
            task.cancel()
        self._symbol_tasks.clear()
        if self._manager_task is not None:
            self._manager_task.cancel()
        await _await_tasks([task for task in tasks if task.done() is False])
        if self._manager_task is not None:
            await _await_tasks([self._manager_task])
        self._manager_task = None

    async def _run_manager(self) -> None:
        while not self._stop_event.is_set():
            try:
                enabled_symbols = _get_enabled_symbols()
                self._refresh_symbol_tasks(enabled_symbols)
            except Exception:
                LOGGER.exception("Failed to refresh news LLM scheduler tasks")
            await _sleep_with_stop(self._stop_event, _REFRESH_INTERVAL_SECONDS)

    def _refresh_symbol_tasks(self, enabled_symbols: Iterable[str]) -> None:
        enabled_set = {symbol.upper() for symbol in enabled_symbols if symbol}
        for symbol in enabled_set:
            if symbol in self._symbol_tasks and not self._symbol_tasks[symbol].done():
                continue
            self._symbol_tasks[symbol] = asyncio.create_task(
                self._run_symbol(symbol),
                name=f"news-llm:{symbol}",
            )
        for symbol, task in list(self._symbol_tasks.items()):
            if symbol in enabled_set:
                continue
            task.cancel()
            self._symbol_tasks.pop(symbol, None)

    async def _run_symbol(self, symbol: str) -> None:
        config_store = get_news_business_config_store()
        builder = get_news_llm_payload_builder()
        repository = get_repository()
        llm_service = get_llm_service()
        llm_template_store = get_llm_prompt_template_store()
        llm_config_store = get_llm_provider_config_store()

        while not self._stop_event.is_set():
            config = config_store.get_config()
            symbol_config = _find_symbol_config(config, symbol)
            if symbol_config is None or not symbol_config.enabled:
                await _sleep_with_stop(self._stop_event, _DISABLED_POLL_INTERVAL_SECONDS)
                continue
            if is_scheduler_weekend(datetime.now(NEWS_STORAGE_TIMEZONE)):
                await _sleep_with_stop(self._stop_event, _DISABLED_POLL_INTERVAL_SECONDS)
                continue

            wait_seconds = _seconds_until_next_run(symbol_config.cron)
            if wait_seconds > 0:
                await _sleep_with_stop(self._stop_event, wait_seconds)
                if self._stop_event.is_set():
                    return
                config = config_store.get_config()
                symbol_config = _find_symbol_config(config, symbol)
                if symbol_config is None or not symbol_config.enabled:
                    continue

            if not llm_config_store.get_config().url:
                LOGGER.warning("LLM URL is not configured; skipping news LLM run for %s", symbol)
                continue

            prompt_id = config.active_prompt_id
            prompt = None
            if prompt_id:
                prompt_template = llm_template_store.find_template(NEWS_LLM_MODULE, prompt_id)
                if prompt_template is not None:
                    prompt = to_news_prompt_template(prompt_template)
                elif config.prompts:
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
                    prompt_template = llm_template_store.find_template(
                        NEWS_LLM_MODULE, prompt_id
                    )
                    if prompt_template is not None:
                        prompt = to_news_prompt_template(prompt_template)
            if prompt is None:
                LOGGER.warning("Prompt template is not configured; skipping news LLM run for %s", symbol)
                continue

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
                        "Generated %s news LLM signals for %s: %s",
                        len(workflow.signals),
                        symbol,
                        workflow.message,
                    )
                else:
                    LOGGER.debug("No news LLM signals generated for %s: %s", symbol, workflow.message)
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
                        "message": str(exc) or "LLM workflow failed during scheduled run.",
                        "error": "scheduler_llm_request_failed",
                    }
                )
                LOGGER.exception("Failed to run news LLM workflow for %s", symbol)


def _get_enabled_symbols() -> list[str]:
    config_store = get_news_business_config_store()
    config = config_store.get_config()
    return [entry.symbol.upper() for entry in config.subscriptions if entry.enabled and entry.symbol]


def _find_symbol_config(config: NewsBusinessConfig, symbol: str):
    for entry in config.subscriptions:
        if entry.symbol and entry.symbol.upper() == symbol:
            return entry
    return None


def _seconds_until_next_run(cron_expression: str | None) -> int:
    now = datetime.now(NEWS_STORAGE_TIMEZONE)
    try:
        next_run = next_non_weekend_cron_time(cron_expression or "", now)
    except Exception:
        return 60
    delta_seconds = int((next_run - now).total_seconds())
    return max(delta_seconds, 0)


async def _sleep_with_stop(stop_event: asyncio.Event, seconds: int) -> None:
    delay = max(1, int(seconds))
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=delay)
    except asyncio.TimeoutError:
        return


async def _await_tasks(tasks: Iterable[asyncio.Task[None]]) -> None:
    if not tasks:
        return
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception) and not isinstance(result, asyncio.CancelledError):
            LOGGER.debug("Scheduler task error: %s", result)


__all__ = ["NewsLlmScheduler"]
