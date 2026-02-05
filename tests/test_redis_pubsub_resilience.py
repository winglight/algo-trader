from __future__ import annotations

import asyncio

import pytest

from src.redis_client.pubsub import PubSubChannel


class _TimeoutPublishClient:
    async def publish(self, channel: str, payload: str) -> int:
        raise asyncio.TimeoutError("simulated timeout")


class _PublishManager:
    async def get_client(self) -> _TimeoutPublishClient:
        return _TimeoutPublishClient()

    async def ensure_connected(self, **_: object) -> bool:
        return False


class _BrokenPubSub:
    async def subscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def psubscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def unsubscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def punsubscribe(self, channel: str) -> None:  # pragma: no cover - no-op
        return None

    async def close(self) -> None:  # pragma: no cover - no-op
        return None

    def listen(self):
        async def _iterator():
            raise ConnectionResetError("simulated closed connection")
            yield  # pragma: no cover - never reached

        return _iterator()


class _PubSubClient:
    async def ping(self) -> None:  # pragma: no cover - no-op
        return None

    def pubsub(self) -> _BrokenPubSub:
        return _BrokenPubSub()

    async def close(self) -> None:  # pragma: no cover - no-op
        return None


class _ListenManager:
    async def get_pubsub_client(self) -> _PubSubClient:
        return _PubSubClient()

    async def close_pubsub_client(self, **_: object) -> None:  # pragma: no cover
        return None

    async def ensure_connected(self, **_: object) -> bool:
        return False


@pytest.mark.asyncio
async def test_publish_reconnect_failure_does_not_raise_system_exit() -> None:
    channel = PubSubChannel(
        _PublishManager(),  # type: ignore[arg-type]
        restart_on_reconnect_failure=True,
        reconnect_attempts=1,
        reconnect_initial_delay=0.01,
        reconnect_max_delay=0.05,
    )

    with pytest.raises(RuntimeError, match="unrecoverable"):
        await channel.publish("market.dom-MES", {"ok": True})


@pytest.mark.asyncio
async def test_listen_reconnect_failure_stays_in_retry_loop_without_system_exit() -> None:
    channel = PubSubChannel(
        _ListenManager(),  # type: ignore[arg-type]
        restart_on_reconnect_failure=True,
        reconnect_attempts=1,
        reconnect_initial_delay=0.01,
        reconnect_max_delay=0.05,
    )

    listener = await channel.listen("market.dom-*")
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(listener.__anext__(), timeout=0.1)
    await listener.aclose()

