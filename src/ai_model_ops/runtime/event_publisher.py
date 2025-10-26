"""Event publisher utilities for AI Model Ops runtime components."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Protocol


@dataclass(frozen=True)
class PublishedEvent:
    """Container describing a structured event payload."""

    channel: str
    payload: Mapping[str, Any]


class BaseEventPublisher:
    """Minimal interface for publishing structured events."""

    def publish(self, channel: str, payload: Mapping[str, Any]) -> None:
        raise NotImplementedError


class InMemoryEventPublisher(BaseEventPublisher):
    """Lightweight event publisher used for local development and testing."""

    def __init__(self, *, keep_history: bool = True) -> None:
        self._keep_history = keep_history
        self._events: List[PublishedEvent] = []

    def publish(self, channel: str, payload: Mapping[str, Any]) -> None:  # pragma: no cover - trivial
        record = PublishedEvent(channel=channel, payload=dict(payload))
        if self._keep_history:
            self._events.append(record)

    def iter_events(self, channel: Optional[str] = None) -> Iterable[PublishedEvent]:
        if channel is None:
            return tuple(self._events)
        return tuple(event for event in self._events if event.channel == channel)

    def clear(self) -> None:
        self._events.clear()


class EventHistoryStore(Protocol):
    """Protocol describing history stores used to persist job events."""

    def append_event(self, channel: str, payload: Mapping[str, Any]) -> None:
        ...


class StructuredEventPublisher:
    """High level publisher that emits progress and result events."""

    def __init__(
        self,
        *,
        progress_channel: str,
        result_channel: str,
        backend: Optional[BaseEventPublisher] = None,
        history_store: Optional[EventHistoryStore] = None,
    ) -> None:
        self._progress_channel = progress_channel
        self._result_channel = result_channel
        self._backend = backend or InMemoryEventPublisher()
        self._history_store = history_store

    @property
    def backend(self) -> BaseEventPublisher:
        return self._backend

    @property
    def progress_channel(self) -> str:
        return self._progress_channel

    @property
    def result_channel(self) -> str:
        return self._result_channel

    def publish(self, channel: str, payload: Mapping[str, Any]) -> None:
        """Publish a raw payload to the configured backend."""

        self._backend.publish(channel, payload)
        if self._history_store is not None:
            try:
                self._history_store.append_event(channel, payload)
            except Exception:  # pragma: no cover - defensive persistence guard
                return

    def publish_progress(
        self,
        job_id: str,
        *,
        stage: str,
        status: str,
        extra: Optional[Mapping[str, Any]] = None,
        job_type: str = "training",
    ) -> None:
        payload: Dict[str, Any] = {
            "job_id": job_id,
            "stage": stage,
            "status": status,
            "job_type": job_type,
        }
        if extra:
            payload.update(dict(extra))
        self.publish(self._progress_channel, payload)

    def publish_result(
        self,
        job_id: str,
        *,
        status: str,
        result: Optional[Mapping[str, Any]] = None,
        job_type: str = "training",
    ) -> None:
        payload: MutableMapping[str, Any] = {
            "job_id": job_id,
            "status": status,
            "job_type": job_type,
        }
        if result is not None:
            payload["result"] = dict(result)
        self.publish(self._result_channel, payload)

    def iter_events(self, channel: Optional[str] = None) -> Iterable[PublishedEvent]:
        backend_iter = getattr(self._backend, "iter_events", None)
        if backend_iter is None:
            return tuple()
        return backend_iter(channel)

    @property
    def events(self) -> Iterable[tuple[str, Mapping[str, Any]]]:
        return tuple((event.channel, event.payload) for event in self.iter_events())


__all__ = [
    "BaseEventPublisher",
    "EventHistoryStore",
    "InMemoryEventPublisher",
    "PublishedEvent",
    "StructuredEventPublisher",
]

