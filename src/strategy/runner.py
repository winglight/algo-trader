"""Strategy runner and supporting orchestration components."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any, Awaitable, Callable, Dict, List, Mapping

from .base import BaseStrategy, StrategyError, StrategyManager

__all__ = ["StrategyRunner", "StrategyEvent"]


LOGGER = logging.getLogger(__name__)


StrategyEvent = Mapping[str, Any]
OrderHandler = Callable[[BaseStrategy, list[Mapping[str, Any]]], Awaitable[None]]


class StrategyRunner:
    """Coordinate strategy execution and market event dispatch."""

    def __init__(
        self,
        manager: StrategyManager,
        *,
        order_handler: OrderHandler | None = None,
    ) -> None:
        self._manager = manager
        self._order_handlers: List[OrderHandler] = []
        if order_handler is not None:
            self._order_handlers.append(order_handler)
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._event_queues: Dict[str, asyncio.Queue[StrategyEvent]] = {}
        self._configs: Dict[str, Mapping[str, Any]] = {}
        self._stop_signals: Dict[str, asyncio.Event] = {}
        self._on_started: List[Callable[[BaseStrategy], Awaitable[None] | None]] = []
        self._on_stopped: List[Callable[[BaseStrategy], Awaitable[None] | None]] = []
        self._starting: set[str] = set()

    # ------------------------------------------------------------------
    def add_order_handler(self, handler: OrderHandler) -> None:
        """Register an additional handler invoked for generated orders."""

        if handler not in self._order_handlers:
            self._order_handlers.append(handler)

    # ------------------------------------------------------------------
    def remove_order_handler(self, handler: OrderHandler) -> None:
        """Remove a previously registered order handler."""

        try:
            self._order_handlers.remove(handler)
        except ValueError:  # pragma: no cover - defensive
            pass

    # ------------------------------------------------------------------
    def add_lifecycle_listener(
        self,
        *,
        on_started: Callable[[BaseStrategy], Awaitable[None] | None] | None = None,
        on_stopped: Callable[[BaseStrategy], Awaitable[None] | None] | None = None,
    ) -> None:
        if on_started is not None:
            self._on_started.append(on_started)
        if on_stopped is not None:
            self._on_stopped.append(on_stopped)

    # ------------------------------------------------------------------
    def register_config(self, strategy_id: str, config: Mapping[str, Any]) -> None:
        self._configs[strategy_id] = dict(config)

    # ------------------------------------------------------------------
    def unregister_config(self, strategy_id: str) -> None:
        self._configs.pop(strategy_id, None)

    # ------------------------------------------------------------------
    async def start_strategy(self, strategy_id: str, *, ignore_schedule: bool = False) -> None:
        if strategy_id in self._tasks:
            return
        if strategy_id in self._starting:
            return
        strategy = self._manager.get(strategy_id)
        started = self._manager.start(strategy_id, ignore_schedule=ignore_schedule)
        if not started and not strategy.active:
            return
        queue: asyncio.Queue[StrategyEvent] = asyncio.Queue()
        self._event_queues[strategy_id] = queue
        stop_event = asyncio.Event()
        self._stop_signals[strategy_id] = stop_event
        self._starting.add(strategy_id)
        try:
            if started:
                await self._dispatch_started(strategy)
            task = asyncio.create_task(self._strategy_loop(strategy, queue, stop_event))
            self._tasks[strategy_id] = task
        finally:
            self._starting.discard(strategy_id)
            if strategy_id not in self._tasks:
                self._event_queues.pop(strategy_id, None)
                self._stop_signals.pop(strategy_id, None)

    # ------------------------------------------------------------------
    async def stop_strategy(self, strategy_id: str) -> None:
        strategy = self._manager.get(strategy_id)
        if strategy_id in self._stop_signals:
            self._stop_signals[strategy_id].set()
        self._manager.stop(strategy_id)
        queue = self._event_queues.get(strategy_id)
        if queue is not None:
            queue.put_nowait({"__stop__": True})
        task = self._tasks.pop(strategy_id, None)
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        self._event_queues.pop(strategy_id, None)
        self._stop_signals.pop(strategy_id, None)

    # ------------------------------------------------------------------
    async def dispatch_market_event(self, strategy_id: str, event: StrategyEvent) -> None:
        strategy = self._manager.get(strategy_id)
        queue = self._event_queues.get(strategy_id)
        task = self._tasks.get(strategy_id)
        loop_running = task is not None and not task.done()
        is_starting = strategy_id in self._starting
        if queue is None or (not loop_running and not is_starting):
            event_type = None
            event_getter = getattr(event, "get", None)
            if callable(event_getter):
                event_type = event_getter("type")
            if not event_type:
                event_type = type(event).__name__
            LOGGER.warning(
                "Dropping market event for strategy %s (event type: %s); no active consumer",
                strategy_id,
                event_type,
            )
            return
        if not strategy.active:
            return
        LOGGER.debug(
            "Queueing market event for strategy %s: %s", strategy_id, event
        )
        await queue.put(event)

    # ------------------------------------------------------------------
    async def shutdown(self) -> None:
        for strategy_id in list(self._tasks):
            await self.stop_strategy(strategy_id)

    # ------------------------------------------------------------------
    async def _strategy_loop(
        self,
        strategy: BaseStrategy,
        queue: asyncio.Queue[StrategyEvent],
        stop_event: asyncio.Event,
    ) -> None:
        try:
            await strategy.on_start()
            while strategy.active and not stop_event.is_set():
                event = await queue.get()
                if event.get("__stop__"):
                    break
                LOGGER.debug(
                    "Strategy %s dequeued market event: %s", strategy.name, event
                )
                await strategy.on_market_event(event)
                orders = await strategy.generate_orders()
                if not orders:
                    LOGGER.debug(
                        "Strategy %s generated no orders for event: %s",
                        strategy.name,
                        event,
                    )
                    continue
                payload = list(orders)
                LOGGER.debug(
                    "Strategy %s generated %d order(s): %s",
                    strategy.name,
                    len(payload),
                    payload,
                )
                if self._order_handlers:
                    for handler in self._order_handlers:
                        LOGGER.debug(
                            "Dispatching %d order(s) from %s to handler %s",
                            len(payload),
                            strategy.name,
                            getattr(handler, "__qualname__", repr(handler)),
                        )
                        await handler(strategy, list(payload))
        except Exception as exc:  # pragma: no cover - defensive logging
            strategy.logger.exception("Strategy loop crashed: %s", exc)
            raise StrategyError(f"Strategy '{strategy.name}' loop failed") from exc
        finally:
            await strategy.on_stop()
            strategy.stop()
            self._tasks.pop(strategy.name, None)
            self._event_queues.pop(strategy.name, None)
            self._stop_signals.pop(strategy.name, None)
            await self._dispatch_stopped(strategy)

    async def _dispatch_started(self, strategy: BaseStrategy) -> None:
        for callback in list(self._on_started):
            result = callback(strategy)
            if asyncio.iscoroutine(result):
                await result

    async def _dispatch_stopped(self, strategy: BaseStrategy) -> None:
        for callback in list(self._on_stopped):
            result = callback(strategy)
            if asyncio.iscoroutine(result):
                await result
