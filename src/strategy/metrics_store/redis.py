"""Redis-backed metrics store for strategy performance data."""

from __future__ import annotations

import json
from copy import deepcopy
from math import ceil
import time
from typing import Any, Mapping

from ati_shared_sdk.redis_client.manager import RedisClientManager
from src.strategy.metrics import StrategyMetricsStore, _normalise_strategy_key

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
        expire_after_seconds: float | None = 10.0,
    ) -> None:
        self._redis_manager = redis_manager
        self._prefix = prefix.rstrip(":")
        self._realtime: dict[str, dict[str, Any]] = {}
        self._runtime: dict[str, dict[str, Any]] = {}
        self._periods: dict[tuple[str, str], dict[str, Any]] = {}
        self._realtime_expiry: dict[str, float] = {}
        self._runtime_expiry: dict[str, float] = {}
        ttl_seconds = None
        expire_seconds = None
        if expire_after_seconds is not None and expire_after_seconds > 0:
            ttl_seconds = float(expire_after_seconds)
            expire_seconds = max(1, int(ceil(expire_after_seconds)))
        self._ttl_seconds = ttl_seconds
        self._expire_seconds = expire_seconds

    async def set_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        key = self._base_key(strategy_id)
        payload = json.dumps(dict(metrics))
        client = await self._redis_manager.get_client()
        await client.hset(key, mapping={"realtime": payload})
        await self._touch_expiry(client, key)
        self._cache_entry(self._realtime, self._realtime_expiry, key, metrics)

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        key = self._base_key(strategy_id)
        client = await self._redis_manager.get_client()
        raw = await client.hget(key, "realtime")
        if raw is not None:
            return json.loads(_decode(raw))
        return self._cached_entry(self._realtime, self._realtime_expiry, key)

    async def set_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        key = self._base_key(strategy_id)
        payload = json.dumps(dict(snapshot))
        client = await self._redis_manager.get_client()
        await client.hset(key, mapping={"runtime": payload})
        await self._touch_expiry(client, key)
        self._cache_entry(self._runtime, self._runtime_expiry, key, snapshot)

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        key = self._base_key(strategy_id)
        client = await self._redis_manager.get_client()
        raw = await client.hget(key, "runtime")
        if raw is not None:
            return json.loads(_decode(raw))
        return self._cached_entry(self._runtime, self._runtime_expiry, key)

    async def clear_runtime_snapshot(
        self, strategy_id: int | str
    ) -> None:
        key = self._base_key(strategy_id)
        client = await self._redis_manager.get_client()
        await client.hdel(key, "runtime")
        self._drop_cached_entry(self._runtime, self._runtime_expiry, key)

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

    async def _touch_expiry(self, client, key: str) -> None:
        if self._expire_seconds is None:
            return
        try:
            await client.expire(key, self._expire_seconds)
        except Exception:
            # Failure to apply TTL should not block metrics writes.
            return

    def _cache_entry(
        self,
        cache: dict[str, dict[str, Any]],
        expiry_map: dict[str, float],
        key: str,
        payload: Mapping[str, Any],
    ) -> None:
        cache[key] = dict(payload)
        if self._ttl_seconds is None:
            expiry_map.pop(key, None)
            return
        expiry_map[key] = time.monotonic() + self._ttl_seconds

    def _cached_entry(
        self,
        cache: dict[str, dict[str, Any]],
        expiry_map: dict[str, float],
        key: str,
    ) -> Mapping[str, Any] | None:
        entry = cache.get(key)
        if entry is None:
            return None
        if self._ttl_seconds is None:
            return dict(entry)
        expires_at = expiry_map.get(key)
        if expires_at is None or expires_at <= time.monotonic():
            cache.pop(key, None)
            expiry_map.pop(key, None)
            return None
        return dict(entry)

    def _drop_cached_entry(
        self,
        cache: dict[str, dict[str, Any]],
        expiry_map: dict[str, float],
        key: str,
    ) -> None:
        cache.pop(key, None)
        expiry_map.pop(key, None)
