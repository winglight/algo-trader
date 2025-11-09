"""Helpers for managing account ledgers during backtests."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Awaitable, Callable

from ..matching import MatchedFill
from .ledger import AccountLedger, AccountPublisher

LOGGER = logging.getLogger(__name__)

__all__ = ["AccountLedgerRegistry", "AccountEventPublisher"]


class AccountLedgerRegistry:
    """Manage :class:`AccountLedger` instances for active backtests."""

    def __init__(self) -> None:
        self._ledgers: dict[str, AccountLedger] = {}
        self._events: dict[str, list[dict[str, object]]] = {}
        self._lock = asyncio.Lock()

    async def create_ledger(
        self,
        run_id: str,
        publisher: AccountPublisher,
        *,
        initial_cash: float,
        positions: Mapping[str, tuple[float, float]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> AccountLedger:
        """Create and initialise a new ledger for ``run_id``."""

        async with self._lock:
            self._ledgers.pop(run_id, None)
            self._events.pop(run_id, None)

        ledger = AccountLedger(publisher, clock=clock)
        await ledger.initialize(run_id, initial_cash=initial_cash, positions=positions)

        async with self._lock:
            self._ledgers[run_id] = ledger
        return ledger

    async def register_ledger(self, run_id: str, ledger: AccountLedger) -> None:
        async with self._lock:
            self._ledgers[run_id] = ledger

    async def get_ledger(self, run_id: str) -> AccountLedger | None:
        async with self._lock:
            return self._ledgers.get(run_id)

    async def remove_ledger(self, run_id: str) -> None:
        async with self._lock:
            self._ledgers.pop(run_id, None)

    async def record_event(self, run_id: str, payload: Mapping[str, object]) -> None:
        async with self._lock:
            events = self._events.setdefault(run_id, [])
            events.append(dict(payload))

    async def get_events(self, run_id: str) -> list[dict[str, object]]:
        async with self._lock:
            return [dict(item) for item in self._events.get(run_id, [])]

    async def get_latest_event(self, run_id: str) -> dict[str, object] | None:
        async with self._lock:
            events = self._events.get(run_id, [])
            if not events:
                return None
            return dict(events[-1])

    async def apply_fill(self, fill: MatchedFill) -> dict[str, object] | None:
        ledger = await self.get_ledger(fill.run_id)
        if ledger is None:
            LOGGER.debug("No ledger registered for run %s", fill.run_id)
            return None
        snapshot = await ledger.apply_fill(fill)
        return snapshot

    async def mark_to_market(
        self, run_id: str, prices: Mapping[str, float]
    ) -> float | None:
        ledger = await self.get_ledger(run_id)
        if ledger is None:
            LOGGER.debug("No ledger registered for run %s", run_id)
            return None
        return await ledger.mark_to_market(prices)


class AccountEventPublisher:
    """Publish account events to Redis and record them locally."""

    def __init__(
        self,
        registry: AccountLedgerRegistry,
        publish_func: Callable[[str, Mapping[str, object]], Awaitable[object]] | None,
    ) -> None:
        self._registry = registry
        self._publish = publish_func

    async def publish(self, channel: str, payload: Mapping[str, object]) -> None:
        run_id = _extract_run_id(channel) or _extract_run_id_from_payload(payload)
        if run_id is not None and payload and channel.endswith(".account"):
            await self._registry.record_event(run_id, payload)
        if self._publish is not None:
            await self._publish(channel, payload)


def _extract_run_id(channel: str) -> str | None:
    parts = channel.split(".")
    if len(parts) >= 3 and parts[0] == "backtest":
        return parts[1]
    return None


def _extract_run_id_from_payload(payload: Mapping[str, object]) -> str | None:
    run_id = payload.get("run_id")
    if isinstance(run_id, str) and run_id:
        return run_id
    return None

