"""Caching utilities for news sentiment inference."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Deque, Iterable, List

from pydantic import BaseModel, Field


class SentimentSignal(BaseModel):
    """Representation of a sentiment prediction exposed by the API."""

    id: str
    text: str
    probability: float = Field(ge=0.0, le=1.0)
    rating: int = Field(ge=1, le=5)
    symbols: list[str] = Field(default_factory=list)
    model_version: str
    created_at: datetime
    published_at: datetime | None = None


@dataclass
class PredictionCache:
    """In-memory cache for storing recent sentiment signals."""

    ttl_seconds: int
    max_items: int

    def __post_init__(self) -> None:
        if self.ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        if self.max_items <= 0:
            raise ValueError("max_items must be positive")
        self._store: Deque[SentimentSignal] = deque()

    def store(self, signal: SentimentSignal) -> None:
        """Store a new signal and enforce cache constraints."""

        self._purge_expired()
        self._store.appendleft(signal)
        while len(self._store) > self.max_items:
            self._store.pop()

    def extend(self, signals: Iterable[SentimentSignal]) -> None:
        """Store multiple signals at once."""

        for signal in signals:
            self.store(signal)

    def recent(self, limit: int) -> List[SentimentSignal]:
        """Return the most recent ``limit`` signals."""

        if limit <= 0:
            return []
        self._purge_expired()
        collected: List[SentimentSignal] = []
        for index, signal in enumerate(self._store):
            if index >= limit:
                break
            collected.append(signal)
        return collected

    def clear(self) -> None:
        """Remove all cached signals."""

        self._store.clear()

    def windowed(self, start: datetime, end: datetime) -> List[SentimentSignal]:
        """Return cached signals that fall within the specified time window."""

        self._purge_expired()
        start_ts = _normalize_datetime(start)
        end_ts = _normalize_datetime(end)
        if end_ts < start_ts:
            return []

        collected: List[SentimentSignal] = []
        for signal in self._store:
            signal_time = _normalize_datetime(signal.published_at or signal.created_at)
            if start_ts <= signal_time <= end_ts:
                collected.append(signal)
        return collected

    def _purge_expired(self) -> None:
        cutoff = datetime.now(UTC) - timedelta(seconds=self.ttl_seconds)
        while self._store and self._store[-1].created_at < cutoff:
            self._store.pop()


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


__all__ = ["PredictionCache", "SentimentSignal"]
