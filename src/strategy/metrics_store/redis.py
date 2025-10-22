"""Redis-backed metrics store for strategy performance data."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Mapping

from ...redis_client.manager import RedisClientManager
from ..metrics import StrategyMetricsStore, _normalise_strategy_key

__all__ = ["RedisMetricsStore"]


def _decode(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return value


class RedisMetricsStore(StrategyMetricsStore):
    """Persist strategy metrics to Redis with a local fallback cache."""

    def __init__(
        self,
        redis_manager: RedisClientManager,
        *,
        prefix: str = "strategy:performance",
    ) -> None:
        self._redis_manager = redis_manager
        self._prefix = prefix.rstrip(":")
        self._realtime: dict[str, dict[str, Any]] = {}
        self._runtime: dict[str, dict[str, Any]] = {}
        self._periods: dict[tuple[str, str], dict[str, Any]] = {}

    async def set_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        key = self._base_key(strategy_id)
        payload = json.dumps(dict(metrics))
        client = await self._redis_manager.get_client()
        await client.hset(key, mapping={"realtime": payload})
        self._realtime[key] = dict(metrics)

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        key = self._base_key(strategy_id)
        client = await self._redis_manager.get_client()
        raw = await client.hget(key, "realtime")
        if raw is not None:
            return json.loads(_decode(raw))
        return self._realtime.get(key)

    async def set_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        key = self._base_key(strategy_id)
        payload = json.dumps(dict(snapshot))
        client = await self._redis_manager.get_client()
        await client.hset(key, mapping={"runtime": payload})
        self._runtime[key] = dict(snapshot)

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        key = self._base_key(strategy_id)
        client = await self._redis_manager.get_client()
        raw = await client.hget(key, "runtime")
        if raw is not None:
            return json.loads(_decode(raw))
        return self._runtime.get(key)

    async def set_period_snapshot(
        self,
        strategy_id: int | str,
        period: str,
        payload: Mapping[str, Any],
    ) -> None:
        key = self._base_key(strategy_id)
        field = self._period_field(period)
        snapshot = deepcopy(dict(payload))
        client = await self._redis_manager.get_client()
        await client.hset(key, mapping={field: json.dumps(snapshot)})
        self._periods[(key, field)] = snapshot

    async def get_period_snapshot(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any] | None:
        key = self._base_key(strategy_id)
        field = self._period_field(period)
        client = await self._redis_manager.get_client()
        raw = await client.hget(key, field)
        if raw is not None:
            snapshot = json.loads(_decode(raw))
            self._periods[(key, field)] = snapshot
            return deepcopy(snapshot)
        cached = self._periods.get((key, field))
        if cached is None:
            return None
        return deepcopy(cached)

    async def set_order_page(
        self,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
        payload: Mapping[str, Any],
    ) -> None:
        snapshot = await self.get_period_snapshot(strategy_id, period)
        if snapshot is None:
            snapshot = {}
        else:
            snapshot = deepcopy(dict(snapshot))
        order_pages = snapshot.setdefault("order_pages", {})
        order_pages[self._order_page_field(page, page_size)] = dict(payload)
        await self.set_period_snapshot(strategy_id, period, snapshot)

    async def get_order_page(
        self,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
    ) -> Mapping[str, Any] | None:
        snapshot = await self.get_period_snapshot(strategy_id, period)
        if not snapshot:
            return None
        order_pages = snapshot.get("order_pages")
        if not isinstance(order_pages, dict):
            return None
        payload = order_pages.get(self._order_page_field(page, page_size))
        if payload is None:
            return None
        return deepcopy(payload)

    async def clear_period_cache(
        self, strategy_id: int | str, period: str
    ) -> None:
        key = self._base_key(strategy_id)
        field = self._period_field(period)
        client = await self._redis_manager.get_client()
        await client.hdel(key, field)
        self._periods.pop((key, field), None)

    def _base_key(self, strategy_id: int | str) -> str:
        return f"{self._prefix}:{_normalise_strategy_key(strategy_id)}"

    @staticmethod
    def _period_field(period: str) -> str:
        return f"period::{period.lower()}"

    @staticmethod
    def _order_page_field(page: int, page_size: int) -> str:
        return f"page={page}:size={page_size}"
