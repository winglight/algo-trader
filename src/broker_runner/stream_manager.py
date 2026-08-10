"""Broker runner stream task management."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import uuid4

from ati_shared_sdk.common.broker.dto import dataclass_to_payload
from ati_shared_sdk.redis_client.pubsub import PubSubChannel


LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class BrokerStreamHandle:
    stream_id: str
    stream_type: str
    channel: str
    req_id: int | None = None


class BrokerStreamManager:
    def __init__(
        self,
        *,
        adapter_id: str,
        channel_prefix: str,
        publisher: PubSubChannel | None,
        execution_target_id: str | None = None,
        market_data_target_id: str | None = None,
    ) -> None:
        self._adapter_id = adapter_id
        self._channel_prefix = channel_prefix.strip() or "broker_runner"
        self._publisher = publisher
        self._execution_target_id = str(execution_target_id or "").strip() or None
        self._market_data_target_id = str(market_data_target_id or "").strip() or None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._sequence: dict[str, int] = {}

    async def start_stream(
        self,
        stream_type: str,
        iterator: AsyncIterator[Any],
        *,
        req_id: int | None = None,
        retry_factory: Callable[[], Awaitable[AsyncIterator[Any]]] | None = None,
        retry_initial_delay: float = 1.0,
        retry_max_delay: float = 30.0,
    ) -> BrokerStreamHandle:
        stream_id = uuid4().hex
        channel = f"{self._channel_prefix}.stream.{stream_id}"
        task = asyncio.create_task(
            self._publish_iterator(
                stream_id,
                stream_type,
                channel,
                iterator,
                retry_factory=retry_factory,
                retry_initial_delay=retry_initial_delay,
                retry_max_delay=retry_max_delay,
            ),
            name=f"broker_runner.stream.{stream_id}",
        )
        self._tasks[stream_id] = task
        self._sequence[stream_id] = 0
        return BrokerStreamHandle(
            stream_id=stream_id,
            stream_type=stream_type,
            channel=channel,
            req_id=req_id,
        )

    async def stop_stream(self, stream_id: str) -> bool:
        task = self._tasks.pop(stream_id, None)
        self._sequence.pop(stream_id, None)
        if task is None:
            return False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            LOGGER.debug("Broker stream task ended with error during stop", exc_info=True)
        return True

    async def stop_all(self) -> None:
        for stream_id in list(self._tasks):
            await self.stop_stream(stream_id)

    async def _publish_iterator(
        self,
        stream_id: str,
        stream_type: str,
        channel: str,
        iterator: AsyncIterator[Any],
        *,
        retry_factory: Callable[[], Awaitable[AsyncIterator[Any]]] | None = None,
        retry_initial_delay: float = 1.0,
        retry_max_delay: float = 30.0,
    ) -> None:
        current_iterator: AsyncIterator[Any] | None = iterator
        retry_delay = max(0.1, retry_initial_delay)
        try:
            while True:
                try:
                    if current_iterator is None:
                        if retry_factory is None:
                            return
                        current_iterator = await retry_factory()
                    async for item in current_iterator:
                        retry_delay = max(0.1, retry_initial_delay)
                        self._sequence[stream_id] = self._sequence.get(stream_id, 0) + 1
                        envelope = {
                            "stream_id": stream_id,
                            "stream_type": stream_type,
                            "sequence": self._sequence[stream_id],
                            "adapter_id": self._adapter_id,
                            "event_time": datetime.now(timezone.utc).isoformat(),
                            "payload": dataclass_to_payload(item),
                        }
                        if self._execution_target_id is not None:
                            envelope["executionTargetId"] = self._execution_target_id
                        if self._market_data_target_id is not None:
                            envelope["marketDataTargetId"] = self._market_data_target_id
                        if self._publisher is not None:
                            await self._publisher.publish(channel, envelope)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    if retry_factory is None:
                        LOGGER.warning(
                            "Broker stream task stopped after iterator error",
                            extra={"stream_id": stream_id, "stream_type": stream_type},
                            exc_info=True,
                        )
                        return
                    LOGGER.warning(
                        "Broker stream iterator failed; retrying stream",
                        extra={
                            "stream_id": stream_id,
                            "stream_type": stream_type,
                            "retry_delay_seconds": retry_delay,
                        },
                        exc_info=True,
                    )
                    close = getattr(current_iterator, "aclose", None)
                    if callable(close):
                        result = close()
                        if asyncio.iscoroutine(result):
                            await result
                    current_iterator = None
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(max(retry_delay * 2.0, retry_delay), retry_max_delay)
        except asyncio.CancelledError:
            raise
        finally:
            task = asyncio.current_task()
            if task is not None and self._tasks.get(stream_id) is task:
                self._tasks.pop(stream_id, None)
                self._sequence.pop(stream_id, None)
            if current_iterator is not None:
                close = getattr(current_iterator, "aclose", None)
                if callable(close):
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result
