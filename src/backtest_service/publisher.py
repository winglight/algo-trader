"""State broadcasting helpers for backtest runs."""

from __future__ import annotations

import logging
from typing import Mapping, Protocol

from ..redis_client.pubsub import PubSubChannel

LOGGER = logging.getLogger(__name__)

__all__ = ["RunStatePublisher", "RedisRunStatePublisher"]


class RunStatePublisher(Protocol):
    """Abstract publisher used by :class:`BacktestService`."""

    async def publish(self, run_id: str, payload: Mapping[str, object]) -> None:  # pragma: no cover - interface definition
        """Publish *payload* for *run_id*."""


class RedisRunStatePublisher:
    """Publish run updates to Redis channels."""

    def __init__(self, channel: PubSubChannel, *, prefix: str) -> None:
        self._channel = channel
        self._prefix = prefix.rstrip(":")

    async def publish(self, run_id: str, payload: Mapping[str, object]) -> None:
        channel_name = f"{self._prefix}:{run_id}"
        try:
            await self._channel.publish(channel_name, payload)
        except Exception:  # noqa: BLE001
            LOGGER.exception("Failed to publish run update to Redis channel %s", channel_name)
