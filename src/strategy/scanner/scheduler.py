"""Async scheduler responsible for triggering scanner executions."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, Mapping

from .models import ScannerScheduleConfig

__all__ = ["ScannerScheduler"]


class ScannerScheduler:
    """Maintain asyncio tasks for scanner strategies and emit tick events."""

    def __init__(
        self,
        *,
        event_dispatcher: Callable[..., Awaitable[Any] | Any] | Any | None = None,
        logger: logging.Logger | None = None,
        defaults: Mapping[str, Any] | None = None,
        monitor: Any | None = None,
    ) -> None:
        self._logger = logger or logging.getLogger(__name__)
        self._event_dispatcher = event_dispatcher
        self._defaults = dict(defaults or {})
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._schedules: Dict[str, ScannerScheduleConfig] = {}
        self._metadata: Dict[str, Mapping[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._stopped = asyncio.Event()
        self._stopped.set()
        self._monitor = monitor

    # ------------------------------------------------------------------
    def set_event_dispatcher(self, dispatcher: Any) -> None:
        """Assign an event dispatcher used to notify strategies."""

        self._event_dispatcher = dispatcher

    # ------------------------------------------------------------------
    @property
    def event_dispatcher(self) -> Any | None:
        return self._event_dispatcher

    @event_dispatcher.setter
    def event_dispatcher(self, dispatcher: Any) -> None:
        self._event_dispatcher = dispatcher

    # ------------------------------------------------------------------
    async def register(
        self,
        strategy_id: str,
        schedule: ScannerScheduleConfig,
        *,
        metadata: Mapping[str, Any] | None = None,
        run_immediately: bool = False,
    ) -> None:
        """Register a scanner task for ``strategy_id`` with the given schedule."""

        async with self._lock:
            await self._cancel_locked(strategy_id)
            self._schedules[strategy_id] = schedule
            if metadata is not None:
                self._metadata[strategy_id] = dict(metadata)
            elif strategy_id in self._metadata:
                # keep previous metadata
                pass
            else:
                self._metadata[strategy_id] = dict(self._defaults)
            task = asyncio.create_task(self._run_loop(strategy_id))
            self._tasks[strategy_id] = task
            self._stopped.clear()
        if run_immediately:
            await self.run_now(strategy_id, reason="manual")

    # ------------------------------------------------------------------
    async def unregister(self, strategy_id: str) -> None:
        """Remove an existing scanner task."""

        async with self._lock:
            await self._cancel_locked(strategy_id)
            self._schedules.pop(strategy_id, None)
            self._metadata.pop(strategy_id, None)
            if not self._tasks:
                self._stopped.set()

    # ------------------------------------------------------------------
    async def run_now(self, strategy_id: str, *, reason: str = "manual") -> None:
        """Immediately trigger a scanner tick event for ``strategy_id``."""

        schedule = self._schedules.get(strategy_id)
        if schedule is None:
            raise KeyError(f"strategy {strategy_id!r} is not registered")
        await self._emit_event(strategy_id, schedule, datetime.now(schedule.tzinfo), reason=reason)

    # ------------------------------------------------------------------
    async def stop_all(self) -> None:
        """Stop every registered scanner task."""

        async with self._lock:
            tasks = list(self._tasks.values())
            self._tasks.clear()
            self._schedules.clear()
            self._metadata.clear()
            self._stopped.set()
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ------------------------------------------------------------------
    async def _cancel_locked(self, strategy_id: str) -> None:
        task = self._tasks.pop(strategy_id, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ------------------------------------------------------------------
    async def _run_loop(self, strategy_id: str) -> None:
        schedule = self._schedules[strategy_id]
        while True:
            try:
                now = datetime.now(schedule.tzinfo)
                next_run = schedule.next_run(after=now)
                wait_seconds = (next_run - now).total_seconds()
                if wait_seconds > 0:
                    await asyncio.sleep(wait_seconds)
                await self._emit_event(
                    strategy_id,
                    schedule,
                    next_run,
                    reason="schedule",
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                self._logger.exception("Scanner task %s crashed: %s", strategy_id, exc)
                await asyncio.sleep(5)

    # ------------------------------------------------------------------
    async def _emit_event(
        self,
        strategy_id: str,
        schedule: ScannerScheduleConfig,
        triggered_at: datetime,
        *,
        reason: str,
    ) -> None:
        monitor = self._monitor
        metadata = self._metadata.get(strategy_id, {})
        payload: Dict[str, Any] = {
            "type": "scanner.tick",
            "triggered_at": triggered_at.isoformat(),
            "reason": reason,
            "schedule": schedule.describe(),
            "metadata": dict(metadata),
        }
        dispatcher = self._event_dispatcher
        if dispatcher is None:
            if monitor is not None:
                try:
                    monitor.record_scheduler_tick(
                        strategy_id,
                        reason=reason,
                        duration=0.0,
                        success=False,
                        failure_reason="dispatcher_unconfigured",
                    )
                except Exception:  # pragma: no cover - defensive metrics path
                    self._logger.debug("Failed to record scheduler metrics", exc_info=True)
            self._logger.debug("No event dispatcher configured; skipping tick for %s", strategy_id)
            return

        start = time.perf_counter()
        success = False
        failure_reason: str | None = None
        try:
            send = getattr(dispatcher, "send", None)
            if callable(send):
                result = send("scanner.tick", strategy_id=strategy_id, payload=payload)
                if inspect.isawaitable(result):
                    await result
            elif callable(dispatcher):
                try:
                    result = dispatcher(strategy_id, payload)
                except TypeError:
                    result = dispatcher("scanner.tick", payload)
                if inspect.isawaitable(result):
                    await result
            else:
                self._logger.warning("Unsupported dispatcher type for scanner scheduler: %r", dispatcher)
                failure_reason = "unsupported_dispatcher"
                return
            success = True
        except Exception as exc:
            failure_reason = exc.__class__.__name__
            raise
        finally:
            if monitor is not None:
                duration = time.perf_counter() - start
                try:
                    monitor.record_scheduler_tick(
                        strategy_id,
                        reason=reason,
                        duration=duration,
                        success=success,
                        failure_reason=failure_reason,
                    )
                except Exception:  # pragma: no cover - defensive metrics path
                    self._logger.debug("Failed to record scheduler metrics", exc_info=True)
