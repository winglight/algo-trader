"""Broker runner stream task management."""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable
from uuid import uuid4

from ati_shared_sdk.common.broker.dto import dataclass_to_payload
from ati_shared_sdk.common.broker.errors import BrokerError
from algo_trader_broker_sdk.errors import is_transport_failure
from ati_shared_sdk.redis_client.pubsub import PubSubChannel


LOGGER = logging.getLogger(__name__)
LAST_REPLAY_CAPACITY = 2048



@dataclass(slots=True)
class BrokerStreamHandle:
    stream_id: str
    stream_type: str
    channel: str
    req_id: int | None = None
    owner_id: str | None = None
    created_at: datetime | None = None
    heartbeat_timeout_seconds: float | None = None
    activation_required: bool = False
    replayable: bool = False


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
        self._owners: dict[str, str] = {}
        self._heartbeats: dict[str, float] = {}
        self._heartbeat_timeouts: dict[str, float] = {}
        self._watchdogs: dict[str, asyncio.Task[None]] = {}
        self._stream_types: dict[str, str] = {}
        self._activations: dict[str, asyncio.Event] = {}
        self._metadata: dict[str, Any] = {}
        self._replay: dict[str, deque[dict[str, Any]]] = {}

    def stream_metadata(self, stream_id: str):
        return self._metadata.get(stream_id) if stream_id in self._tasks else None

    @property
    def publisher_available(self) -> bool:
        return self._publisher is not None

    @property
    def active_stream_count(self) -> int:
        return len(self._tasks)

    def active_stream_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for stream_id in self._tasks:
            stream_type = self._stream_types.get(stream_id, "unknown")
            counts[stream_type] = counts.get(stream_type, 0) + 1
        return counts

    async def start_stream(
        self,
        stream_type: str,
        iterator: AsyncIterator[Any],
        *,
        req_id: int | None = None,
        retry_factory: Callable[[], Awaitable[AsyncIterator[Any]]] | None = None,
        retry_initial_delay: float = 1.0,
        retry_max_delay: float = 30.0,
        owner_id: str | None = None,
        heartbeat_timeout_seconds: float | None = None,
        require_owner_activation: bool = False,
        metadata: Any = None,
        replayable: bool = False,
    ) -> BrokerStreamHandle:
        stream_id = uuid4().hex
        channel = f"{self._channel_prefix}.stream.{stream_id}"
        activation = asyncio.Event() if require_owner_activation else None
        if activation is not None:
            self._activations[stream_id] = activation
        task = asyncio.create_task(
            self._publish_iterator(
                stream_id,
                stream_type,
                channel,
                iterator,
                retry_factory=retry_factory,
                retry_initial_delay=retry_initial_delay,
                retry_max_delay=retry_max_delay,
                activation=activation,
            ),
            name=f"broker_runner.stream.{stream_id}",
        )
        self._tasks[stream_id] = task
        self._metadata[stream_id] = metadata
        self._stream_types[stream_id] = stream_type
        self._sequence[stream_id] = 0
        if replayable:
            self._replay[stream_id] = deque(maxlen=LAST_REPLAY_CAPACITY)
        normalized_owner = str(owner_id or "").strip() or None
        normalized_timeout = (
            max(0.05, float(heartbeat_timeout_seconds))
            if normalized_owner is not None and heartbeat_timeout_seconds is not None
            else None
        )
        if normalized_owner is not None:
            self._owners[stream_id] = normalized_owner
            self._heartbeats[stream_id] = time.monotonic()
        if normalized_timeout is not None:
            self._heartbeat_timeouts[stream_id] = normalized_timeout
            self._watchdogs[stream_id] = asyncio.create_task(
                self._watch_owner(stream_id),
                name=f"broker_runner.stream_owner.{stream_id}",
            )
        return BrokerStreamHandle(
            stream_id=stream_id,
            stream_type=stream_type,
            channel=channel,
            req_id=req_id,
            owner_id=normalized_owner,
            created_at=datetime.now(timezone.utc),
            heartbeat_timeout_seconds=normalized_timeout,
            activation_required=activation is not None,
            replayable=replayable,
        )

    def replay(self, stream_id: str, owner_id: str, first: int, last: int) -> list[dict[str, Any]] | None:
        events = self._replay.get(stream_id)
        if (self._owners.get(stream_id) != owner_id or not events or first > last
                or first < events[0]["sequence"] or last > events[-1]["sequence"]):
            return None
        return [event for event in events if first <= event["sequence"] <= last]

    def heartbeat(self, stream_id: str, owner_id: str) -> bool:
        expected = self._owners.get(stream_id)
        if expected is None or expected != str(owner_id or "").strip() or stream_id not in self._tasks:
            return False
        self._heartbeats[stream_id] = time.monotonic()
        activation = self._activations.get(stream_id)
        if activation is not None:
            activation.set()
        return True

    async def stop_stream(self, stream_id: str) -> bool:
        task = self._tasks.get(stream_id)
        watchdog = self._watchdogs.pop(stream_id, None)
        current = asyncio.current_task()
        if watchdog is not None and watchdog is not current:
            watchdog.cancel()
            try:
                await watchdog
            except asyncio.CancelledError:
                pass
        if task is None:
            return False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            LOGGER.debug("Broker stream task ended with error during stop", exc_info=True)
        self._tasks.pop(stream_id, None)
        self._sequence.pop(stream_id, None)
        self._owners.pop(stream_id, None)
        self._heartbeats.pop(stream_id, None)
        self._heartbeat_timeouts.pop(stream_id, None)
        self._stream_types.pop(stream_id, None)
        self._activations.pop(stream_id, None)
        self._metadata.pop(stream_id, None)
        self._replay.pop(stream_id, None)
        return True

    async def stop_all(self) -> None:
        for stream_id in list(self._tasks):
            await self.stop_stream(stream_id)

    async def _watch_owner(self, stream_id: str) -> None:
        try:
            while stream_id in self._tasks:
                timeout = self._heartbeat_timeouts.get(stream_id)
                last_seen = self._heartbeats.get(stream_id)
                if timeout is None or last_seen is None:
                    return
                remaining = timeout - (time.monotonic() - last_seen)
                if remaining <= 0:
                    LOGGER.info(
                        "Stopping orphaned broker stream after owner heartbeat timeout",
                        extra={"stream_id": stream_id, "owner_id": self._owners.get(stream_id)},
                    )
                    await self.stop_stream(stream_id)
                    return
                await asyncio.sleep(remaining)
        except asyncio.CancelledError:
            raise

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
        activation: asyncio.Event | None = None,
    ) -> None:
        current_iterator: AsyncIterator[Any] | None = iterator
        retry_delay = max(0.1, retry_initial_delay)
        try:
            if activation is not None:
                await activation.wait()
            while True:
                try:
                    if current_iterator is None:
                        if retry_factory is None:
                            return
                        current_iterator = await retry_factory()
                    async for item in current_iterator:
                        retry_delay = max(0.1, retry_initial_delay)
                        await self._publish_envelope(
                            stream_id,
                            stream_type,
                            channel,
                            event_kind="data",
                            payload=dataclass_to_payload(item),
                        )
                    return
                except asyncio.CancelledError:
                    await self._publish_envelope(
                        stream_id,
                        stream_type,
                        channel,
                        event_kind="status",
                        payload={"status": "CANCELLED"},
                    )
                    raise
                except Exception as exc:
                    code = exc.code if isinstance(exc, BrokerError) else "broker_stream_error"
                    permanent = not is_transport_failure(exc)
                    await self._publish_envelope(
                        stream_id,
                        stream_type,
                        channel,
                        event_kind="status",
                        payload={
                            "status": "ERROR" if permanent or retry_factory is None else "RETRYING",
                            "error": (
                                exc.to_payload()
                                if isinstance(exc, BrokerError)
                                else {"code": code, "message": str(exc), "details": {}}
                            ),
                            "retryInSeconds": None if permanent or retry_factory is None else retry_delay,
                        },
                    )
                    if retry_factory is None or permanent:
                        if permanent and isinstance(exc, BrokerError):
                            log = LOGGER.warning if stream_id in self._replay else LOGGER.info
                            log(
                                "Broker stream stopped after permanent broker rejection",
                                extra={
                                    "stream_id": stream_id,
                                    "stream_type": stream_type,
                                    "error_code": code,
                                    "error_details": dict(exc.details),
                                },
                            )
                        else:
                            LOGGER.warning(
                                "Broker stream task stopped after iterator error",
                                extra={
                                    "stream_id": stream_id,
                                    "stream_type": stream_type,
                                },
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
                self._owners.pop(stream_id, None)
                self._heartbeats.pop(stream_id, None)
                self._heartbeat_timeouts.pop(stream_id, None)
                self._stream_types.pop(stream_id, None)
                self._activations.pop(stream_id, None)
                self._metadata.pop(stream_id, None)
                self._replay.pop(stream_id, None)
                watchdog = self._watchdogs.pop(stream_id, None)
                if watchdog is not None and watchdog is not asyncio.current_task():
                    watchdog.cancel()
            if current_iterator is not None:
                close = getattr(current_iterator, "aclose", None)
                if callable(close):
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result

    async def _publish_envelope(
        self,
        stream_id: str,
        stream_type: str,
        channel: str,
        *,
        event_kind: str,
        payload: Any,
    ) -> None:
        self._sequence[stream_id] = self._sequence.get(stream_id, 0) + 1
        envelope = {
            "stream_id": stream_id,
            "stream_type": stream_type,
            "sequence": self._sequence[stream_id],
            "adapter_id": self._adapter_id,
            "event_time": datetime.now(timezone.utc).isoformat(),
            "event_kind": event_kind,
            "payload": payload,
        }
        if self._execution_target_id is not None:
            envelope["executionTargetId"] = self._execution_target_id
        if self._market_data_target_id is not None:
            envelope["marketDataTargetId"] = self._market_data_target_id
        if (retained := self._replay.get(stream_id)) is not None:
            retained.append(envelope)
        if self._publisher is not None:
            await self._publisher.publish(channel, envelope)
