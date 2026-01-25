"""High level orchestration for backtest runs."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from importlib.util import find_spec
from time import perf_counter
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, Iterable, Mapping, Sequence

if find_spec("src.shared.metrics") is not None:
    from src.shared.metrics import ObservabilityMetrics, get_metrics
elif find_spec("shared.metrics") is not None:  # pragma: no cover
    from shared.metrics import ObservabilityMetrics, get_metrics
else:  # pragma: no cover - fallback when executed within the src package
    from src.shared.metrics import ObservabilityMetrics, get_metrics

from .exceptions import RunConflictError, RunNotFoundError
from .metrics import MetricsEngine
from .models import (
    BacktestArtifactsResponse,
    BacktestCreateRequest,
    BacktestRun,
    RunRecord,
)
from .persistence import PersistenceManager
from .publisher import RunStatePublisher
from .repository import RunRepository
from .state import RunStateMachine, RunStatus
from .tasks import BacktestTaskRegistry
from .integration import StrategyControlClient
from .orders import BacktestOrdersRegistry
from src.strategy.repository import StrategyRepository

LOGGER = logging.getLogger(__name__)

__all__ = ["BacktestService"]


async def _default_run_executor(record: RunRecord) -> None:
    """Placeholder executor used when no run callback is provided."""

    return None


class BacktestService:
    """Entry point for the backtest REST and WebSocket APIs."""

    def __init__(
        self,
        repository: RunRepository,
        state_machine: RunStateMachine,
        task_registry: BacktestTaskRegistry,
        state_publisher: RunStatePublisher,
        *,
        metrics_engine: MetricsEngine | None = None,
        persistence_manager: PersistenceManager | None = None,
        strategy_control: StrategyControlClient | None = None,
        run_executor: Callable[[RunRecord], Awaitable[None]] | None = None,
        observability: ObservabilityMetrics | None = None,
        orders_registry: BacktestOrdersRegistry | None = None,
        strategy_repository: "StrategyRepository" | None = None,
    ) -> None:
        self._repository = repository
        self._state_machine = state_machine
        self._task_registry = task_registry
        self._publisher = state_publisher
        self._subscriber_lock = asyncio.Lock()
        self._subscribers: Dict[str, set[asyncio.Queue[dict[str, object]]]] = defaultdict(set)
        self._metrics = metrics_engine
        self._persistence = persistence_manager
        self._strategy_control = strategy_control
        self._run_executor = run_executor or _default_run_executor
        self._observability = observability or get_metrics()
        self._orders_registry = orders_registry
        self._strategy_repository = strategy_repository
        if hasattr(self._task_registry, "attach_observability"):
            self._task_registry.attach_observability(self._observability)

    async def create_run(self, payload: BacktestCreateRequest) -> BacktestRun:
        run_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        record = RunRecord(
            run_id=run_id,
            status=RunStatus.PENDING,
            strategy_id=payload.strategy_id,
            strategy_version=payload.strategy_version,
            created_at=now,
            updated_at=now,
            config=payload.model_dump(mode="json"),
        )

        stored = await self._repository.create(record)
        response = stored.to_response()
        await self._broadcast(response)
        return response

    async def start_run(self, run_id: str) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        target = self._state_machine.transition(record.status, RunStatus.RUNNING)
        if target == record.status:
            return record.to_response()

        if self._observability is not None:
            dispatch_delay = (datetime.now(timezone.utc) - record.created_at).total_seconds()
            self._observability.observe_run_dispatch_delay(dispatch_delay)

        updated = await self._repository.update_status(run_id, target)
        if updated is None:  # pragma: no cover - defensive
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        response = updated.to_response()
        await self._broadcast(response)

        context = None
        parameters: Mapping[str, Any] = {}
        mode = "backtest"
        orders_url: str | None = None
        config = updated.config
        if isinstance(config, Mapping):
            raw_parameters = config.get("parameters")
            if isinstance(raw_parameters, Mapping):
                parameters = dict(raw_parameters)
            raw_mode = config.get("mode")
            if isinstance(raw_mode, str) and raw_mode.strip():
                mode = raw_mode.strip()
            raw_orders_url = config.get("orders_service_base_url")
            if isinstance(raw_orders_url, str) and raw_orders_url.strip():
                orders_url = raw_orders_url.strip()

        try:
            if self._strategy_control is not None:
                context = self._strategy_control.prepare_strategy(
                    run_id,
                    updated.strategy_id,
                    mode=mode,
                    parameters=parameters,
                    orders_url=orders_url,
                )
        except Exception:
            await self.update_run_status(run_id, RunStatus.FAILED)
            raise

        async def _run_wrapper() -> None:
            status_label = "completed"
            started_at = perf_counter()
            try:
                if context is not None:
                    async with context:
                        await self._run_executor(updated)
                else:
                    await self._run_executor(updated)
            except Exception:
                status_label = "failed"
                await self.update_run_status(run_id, RunStatus.FAILED)
                LOGGER.exception("Backtest run %s failed", run_id)
                return
            else:
                await self.update_run_status(run_id, RunStatus.COMPLETED)
            finally:
                if self._observability is not None:
                    self._observability.observe_run_latency(
                        perf_counter() - started_at,
                        status=status_label,
                    )

        await self._task_registry.register(run_id, _run_wrapper)
        return response

    async def list_runs(self, *, limit: int = 50) -> list[BacktestRun]:
        records = await self._repository.list(limit=limit)
        return [record.to_response() for record in records]

    async def get_run(self, run_id: str) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        return record.to_response()

    async def update_run_status(
        self,
        run_id: str,
        status: RunStatus,
    ) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        try:
            target = self._state_machine.transition(record.status, status)
        except RunConflictError:
            raise

        if target == record.status:
            return record.to_response()

        updated = await self._repository.update_status(run_id, target)
        if updated is None:  # pragma: no cover - defensive
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        response = updated.to_response()
        await self._broadcast(response)
        return response

    async def delete_run(self, run_id: str) -> None:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        # Optional: Prevent deletion if running? 
        # For now, we allow it (the run task might fail or continue zombie-like until next check).
        
        if self._persistence:
            await self._persistence.delete_artifacts(run_id)

        await self._repository.delete(run_id)
        # Broadcast deletion event?
        # self._broadcast({"type": "run_deleted", "run_id": run_id}) 
        # But clients usually refresh list or handle 404.
        
    async def cancel_run(self, run_id: str) -> BacktestRun:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        target = self._state_machine.transition(record.status, RunStatus.CANCELLED)

        await self._task_registry.cancel(run_id)

        updated = await self._repository.update_status(run_id, target)
        if updated is None:  # pragma: no cover - defensive
            raise RunNotFoundError(f"Run {run_id!r} was not found")

        response = updated.to_response()
        await self._broadcast(response)
        return response

    async def iter_run_events(self, run_id: str) -> AsyncIterator[dict[str, object]]:
        run = await self.get_run(run_id)
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=10)
        await queue.put(run.model_dump(mode="json"))

        async with self._subscriber_lock:
            self._subscribers[run_id].add(queue)

        try:
            while True:
                payload = await queue.get()
                yield payload
        finally:
            async with self._subscriber_lock:
                subscribers = self._subscribers.get(run_id)
                if subscribers and queue in subscribers:
                    subscribers.remove(queue)
                    if not subscribers:
                        self._subscribers.pop(run_id, None)

    async def _broadcast(self, run: BacktestRun) -> None:
        payload = run.model_dump(mode="json")
        try:
            await self._publisher.publish(run.run_id, payload)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to broadcast run %s to Redis", run.run_id)
        await self._notify_subscribers(run.run_id, payload)

    async def _notify_subscribers(self, run_id: str, payload: dict[str, object]) -> None:
        async with self._subscriber_lock:
            subscribers: Iterable[asyncio.Queue[dict[str, object]]] = list(
                self._subscribers.get(run_id, ())
            )

        for queue in subscribers:
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:  # pragma: no cover - defensive
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    continue
                try:
                    queue.put_nowait(payload)
                except asyncio.QueueFull:
                    LOGGER.debug("Dropping backtest update for %s due to slow subscriber", run_id)

    async def broadcast_market_event(self, run_id: str, payload: Mapping[str, object]) -> None:
        """Forward a market data payload to WebSocket subscribers."""

        message = dict(payload)
        message.setdefault("run_id", run_id)
        await self._notify_subscribers(run_id, message)

    async def broadcast_order_event(self, run_id: str, payload: Mapping[str, object]) -> None:
        """Forward an order-related payload to WebSocket subscribers."""

        message = dict(payload)
        message.setdefault("run_id", run_id)
        message.setdefault("stream", "orders")
        await self._notify_subscribers(run_id, message)

    async def compute_metrics(
        self, run_id: str, *, periods: Sequence[str] | None = None
    ) -> Mapping[str, Mapping[str, object]]:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        
        if self._strategy_repository:
            strategy = await self._strategy_repository.fetch(int(record.strategy_id))
            if strategy and strategy.strategy_type == "screener":
                # Metrics are not supported for screener strategies
                return {}

        if self._metrics is None:
            raise RuntimeError("Metrics engine has not been configured")
        return await self._metrics.compute_periodic(run_id, periods=periods)

    async def metrics_snapshot(
        self, run_id: str, *, period: str | None = None
    ) -> Mapping[str, object]:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        
        if self._strategy_repository:
            strategy = await self._strategy_repository.fetch(int(record.strategy_id))
            if strategy and strategy.strategy_type == "screener":
                # Metrics are not supported for screener strategies
                return {
                    "type": "snapshot",
                    "run_id": run_id,
                    "period": period or "all",
                    "data": {},
                }

        if self._metrics is None:
            raise RuntimeError("Metrics engine has not been configured")
        return await self._metrics.get_snapshot(run_id, period=period)

    async def iter_metrics_updates(
        self, run_id: str
    ) -> AsyncIterator[Mapping[str, object]]:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        
        if self._strategy_repository:
            strategy = await self._strategy_repository.fetch(int(record.strategy_id))
            if strategy and strategy.strategy_type == "screener":
                # Metrics are not supported for screener strategies
                return

        if self._metrics is None:
            raise RuntimeError("Metrics engine has not been configured")
        async for payload in self._metrics.stream_updates(run_id):
            yield payload

    async def list_artifacts(self, run_id: str) -> BacktestArtifactsResponse:
        record = await self._repository.fetch(run_id)
        if record is None:
            raise RunNotFoundError(f"Run {run_id!r} was not found")
        if self._persistence is None:
            raise RuntimeError("Persistence manager has not been configured")
        items = self._persistence.list_artifacts(run_id)
        return BacktestArtifactsResponse(run_id=run_id, artifacts=items)
