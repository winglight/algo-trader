"""Lightweight store for AI Model Ops job events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Iterable, Mapping, MutableMapping, Sequence


@dataclass(frozen=True)
class JobEvent:
    """Normalized representation of a published job event."""

    sequence: int
    job_id: str
    channel: str
    event_type: str
    payload: Mapping[str, object]
    created_at: datetime


class JobEventStore:
    """In-memory event store retaining recent job events for pagination."""

    def __init__(self, *, max_events_per_job: int = 500) -> None:
        if max_events_per_job <= 0:
            raise ValueError("max_events_per_job must be positive")
        self._max_events_per_job = max_events_per_job
        self._events: MutableMapping[str, list[JobEvent]] = {}
        self._lock = Lock()
        self._sequence = 0

    @property
    def max_events_per_job(self) -> int:
        return self._max_events_per_job

    def append_event(self, channel: str, payload: Mapping[str, object]) -> None:
        """Persist a structured event emitted by the publisher."""

        job_id = str(payload.get("job_id") or "").strip()
        if not job_id:
            return
        event_type = _infer_event_type(channel)
        record = JobEvent(
            sequence=self._next_sequence(),
            job_id=job_id,
            channel=channel,
            event_type=event_type,
            payload=dict(payload),
            created_at=datetime.now(timezone.utc),
        )
        with self._lock:
            events = self._events.setdefault(job_id, [])
            events.append(record)
            overflow = len(events) - self._max_events_per_job
            if overflow > 0:
                del events[:overflow]

    def list_events(
        self,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = 50,
        event_type: str | None = None,
    ) -> Sequence[JobEvent]:
        """Return a slice of events for ``job_id`` respecting pagination."""

        if limit <= 0:
            return ()
        if offset < 0:
            offset = 0
        with self._lock:
            events = tuple(self._events.get(job_id, ()))
        if event_type:
            events = tuple(event for event in events if event.event_type == event_type)
        return events[offset : offset + limit]

    def count_events(self, job_id: str, *, event_type: str | None = None) -> int:
        with self._lock:
            events = self._events.get(job_id, ())
            if not event_type:
                return len(events)
            return sum(1 for event in events if event.event_type == event_type)

    def iter_job_ids(self) -> Iterable[str]:
        with self._lock:
            return tuple(self._events.keys())

    def clear(self) -> None:
        with self._lock:
            self._events.clear()
            self._sequence = 0

    def _next_sequence(self) -> int:
        with self._lock:
            self._sequence += 1
            return self._sequence


def _infer_event_type(channel: str) -> str:
    channel = channel or ""
    if channel.endswith("result"):
        return "result"
    if channel.endswith("progress"):
        return "progress"
    return "unknown"


__all__ = ["JobEvent", "JobEventStore"]
