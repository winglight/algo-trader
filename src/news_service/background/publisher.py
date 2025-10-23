"""Signal publisher utilities for the news sentiment service."""

from __future__ import annotations

from typing import Mapping, MutableSequence, Sequence


class InMemorySignalBackend:
    """Simple backend collecting published events for inspection in tests."""

    def __init__(self) -> None:
        self._events: MutableSequence[tuple[str, Mapping[str, object]]] = []

    def publish(self, channel: str, payload: Mapping[str, object]) -> None:
        self._events.append((channel, dict(payload)))

    @property
    def events(self) -> Sequence[tuple[str, Mapping[str, object]]]:
        return tuple(self._events)


class SignalPublisher:
    """Lightweight publisher that writes sentiment updates to configurable channels."""

    def __init__(self, channel: str, backend: InMemorySignalBackend, *, activation_channel: str | None = None) -> None:
        self._signal_channel = channel
        self._activation_channel = activation_channel or channel
        self._backend = backend

    def publish_signal(self, payload: Mapping[str, object]) -> None:
        self._backend.publish(self._signal_channel, payload)

    def publish_training_submission(self, job_id: str, dataset: str) -> None:
        self.publish_signal({"type": "training_job", "job_id": job_id, "dataset": dataset})

    def publish_prediction(self, payload: Mapping[str, object]) -> None:
        enriched = {"type": "prediction", **payload}
        self.publish_signal(enriched)

    def publish_activation(self, version: str) -> None:
        self._backend.publish(self._activation_channel, {"type": "model_activation", "version": version})

    @property
    def events(self) -> Sequence[tuple[str, Mapping[str, object]]]:
        return self._backend.events


__all__ = ["SignalPublisher", "InMemorySignalBackend"]
