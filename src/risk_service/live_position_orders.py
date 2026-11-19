"""Run broker-facing work outside the live SL/TP evaluator."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
import logging


LOGGER = logging.getLogger(__name__)
OrderWork = Callable[[], Awaitable[object]]


@dataclass
class _PositionOrders:
    exits: dict[Hashable, OrderWork] = field(default_factory=dict)
    active_exit: Hashable | None = None
    targets: dict[Hashable, OrderWork] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None


class LivePositionOrders:
    """Serialise handoffs for one lifecycle and retain the first exit crossing."""

    def __init__(self) -> None:
        self._positions: dict[Hashable, _PositionOrders] = {}

    def enqueue(self, position: Hashable, work: OrderWork, *, exit_key: Hashable | None = None,
                target_key: Hashable = "take_profit") -> None:
        state = self._positions.setdefault(position, _PositionOrders())
        if exit_key is not None:
            if state.active_exit == exit_key or exit_key in state.exits:
                return
            state.targets.clear()
            state.exits[exit_key] = work
        elif state.active_exit is None and not state.exits:
            state.targets[target_key] = work
        else:
            return
        if state.task is None:
            state.task = asyncio.create_task(self._run(position, state), name="risk-live-position-orders")

    async def _run(self, position: Hashable, state: _PositionOrders) -> None:
        try:
            while state.exits or state.targets:
                if state.exits:
                    state.active_exit = next(iter(state.exits))
                    work = state.exits.pop(state.active_exit)
                else:
                    work = state.targets.pop(next(iter(state.targets)))
                try:
                    if work is not None:
                        await work()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Live position order handoff failed | position=%s", position)
                finally:
                    state.active_exit = None
        finally:
            self._positions.pop(position, None)

    async def stop(self) -> None:
        tasks = [state.task for state in self._positions.values() if state.task is not None]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self._positions.clear()
