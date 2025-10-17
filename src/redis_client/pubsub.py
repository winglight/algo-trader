"""High-level Redis publish/subscribe helpers."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, AsyncIterator, Callable, Mapping

try:  # pragma: no cover - optional redis dependency
    from redis import exceptions as redis_exceptions
except Exception:  # pragma: no cover - executed when redis is unavailable
    redis_exceptions = None  # type: ignore[assignment]

from .manager import RedisClientManager
from .serialization import deserialize_message, serialize_message

LOGGER = logging.getLogger(__name__)


def _truncate_payload(payload: str, *, max_length: int = 100) -> str:
    """Truncate payloads longer than ``max_length`` characters."""

    if len(payload) <= max_length:
        return payload
    if max_length <= 3:
        return payload[:max_length]
    return payload[: max_length - 3] + "..."


class PubSubChannel:
    """Redis publish/subscribe utilities built on top of ``redis.asyncio``."""

    def __init__(
        self,
        manager: RedisClientManager,
        *,
        encoder: Callable[[Mapping[str, Any]], str] = serialize_message,
        decoder: Callable[[Any], Any] = deserialize_message,
    ) -> None:
        self._manager = manager
        self._encoder = encoder
        self._decoder = decoder

    async def publish(self, channel: str, message: Mapping[str, Any]) -> int:
        """Publish a message to the given channel."""

        client = await self._manager.get_client()
        payload = self._encoder(message)
        truncated_payload = _truncate_payload(payload)
        LOGGER.debug(
            "Publishing to channel %s payload: %s",
            channel,
            truncated_payload,
            extra={"payload": payload},
        )

        if redis_exceptions is not None:  # pragma: no branch - small tuple creation
            timeout_errors: tuple[type[BaseException], ...] = (
                asyncio.TimeoutError,
                redis_exceptions.TimeoutError,
            )
        else:
            timeout_errors = (asyncio.TimeoutError,)

        try:
            return await client.publish(channel, payload)
        except timeout_errors as exc:
            LOGGER.warning(
                "Redis publish timeout on channel %s: %s - reconnecting",
                channel,
                exc,
            )
            await self._manager.close()
            client = await self._manager.get_client()
            try:
                return await client.publish(channel, payload)
            except timeout_errors:
                raise

    async def subscribe(self, channel: str):
        """Subscribe to a channel and return the Redis PubSub object."""

        client = await self._manager.get_client()
        pubsub = client.pubsub()
        await pubsub.subscribe(channel)
        LOGGER.debug("Subscribed to channel %s", channel)
        return pubsub

    async def listen(self, channel: str) -> AsyncIterator[Any]:
        """Yield decoded messages received from the channel."""

        pubsub = await self.subscribe(channel)

        async def _generator() -> AsyncIterator[Any]:
            listener = pubsub.listen()
            if redis_exceptions is not None:  # pragma: no branch - small tuple creation
                timeout_errors = (
                    asyncio.TimeoutError,
                    redis_exceptions.TimeoutError,
                )
            else:
                timeout_errors = (asyncio.TimeoutError,)

            try:
                while True:
                    try:
                        async for message in listener:
                            if message.get("type") != "message":
                                continue
                            data = self._decoder(message.get("data"))
                            LOGGER.debug(
                                "Received message on %s: %s", channel, data
                            )
                            yield data
                        break
                    except asyncio.CancelledError:  # pragma: no cover - cooperative cancel
                        raise
                    except timeout_errors as exc:
                        LOGGER.debug(
                            "Redis pubsub listen timeout on %s: %s - retrying",
                            channel,
                            exc,
                        )
                        listener = pubsub.listen()
                        await asyncio.sleep(0)
                        continue
            finally:
                await self._safe_unsubscribe(pubsub, channel)
        return _generator()

    async def _safe_unsubscribe(self, pubsub: Any, channel: str) -> None:
        try:
            await pubsub.unsubscribe(channel)
        except Exception:  # pragma: no cover - defensive cleanup
            LOGGER.exception("Failed to unsubscribe from channel %s", channel)
        try:
            close = getattr(pubsub, "close", None)
            if close is None:
                return
            result = close()
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # pragma: no cover - defensive cleanup
            LOGGER.exception("Failed to close pubsub for channel %s", channel)
