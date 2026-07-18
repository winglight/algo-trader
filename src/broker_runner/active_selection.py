"""Read-only active adapter selection stores for Broker Runner startup."""

from __future__ import annotations

from typing import Protocol

from src.broker_runner.profile_models import AdapterProfileError
from ati_shared_sdk.redis_client.manager import RedisClientManager


class ActiveAdapterSelectionStore(Protocol):
    async def read_active_profile_id(self) -> str | None: ...


class RedisActiveAdapterSelectionStore:
    def __init__(self, manager: RedisClientManager, key: str) -> None:
        self._manager = manager
        self._key = key

    async def read_active_profile_id(self) -> str | None:
        try:
            client = await self._manager.get_client()
            value = await client.get(self._key)
        except Exception as exc:
            raise AdapterProfileError(
                "broker_active_selection_unavailable",
                "Active broker adapter selection store is unavailable",
            ) from exc
        if value is None:
            return None
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="strict")
        text = str(value).strip()
        if not text:
            raise AdapterProfileError(
                "broker_active_selection_invalid",
                "Active broker adapter selection is empty",
            )
        return text
