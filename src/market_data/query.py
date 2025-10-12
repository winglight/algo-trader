"""Query helpers for serving historical market data through an API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from .storage import HistoricalDataProvider, LocalDataIndexer

__all__ = ["MarketDataQueryService", "MarketDataQueryError"]


class MarketDataQueryError(RuntimeError):
    """Raised when a market data query cannot be fulfilled."""


class MarketDataQueryService:
    """Facade around :class:`HistoricalDataProvider` for API handlers."""

    def __init__(
        self,
        provider: HistoricalDataProvider,
        *,
        indexer: LocalDataIndexer | None = None,
        default_timeframe: str = "bar_1s",
    ) -> None:
        self._provider = provider
        self._indexer = indexer
        self._default_timeframe = default_timeframe

    @property
    def default_timeframe(self) -> str:
        return self._default_timeframe

    async def fetch_range(
        self,
        symbol: str,
        *,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Return raw cached bars for ``symbol`` within ``start``/``end``."""

        timeframe_value = timeframe or self._default_timeframe
        records = await self._provider.fetch_bars(
            symbol,
            timeframe_value,
            start=start,
            end=end,
        )
        return [self._serialise_record(record) for record in records]

    async def aggregate(
        self,
        symbol: str,
        *,
        interval: timedelta,
        duration: timedelta,
        timeframe: str | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate cached bars into ``interval`` buckets covering ``duration``."""

        if interval.total_seconds() <= 0:
            raise MarketDataQueryError("interval must be greater than zero seconds")
        if duration.total_seconds() <= 0:
            raise MarketDataQueryError("duration must be greater than zero seconds")

        timeframe_value = timeframe or self._default_timeframe
        buckets = await self._provider.aggregate_bars(
            symbol,
            interval,
            duration,
            timeframe=timeframe_value,
            end=end,
        )
        return [self._serialise_record(bucket) for bucket in buckets]

    async def availability(
        self, symbol: str, *, timeframe: str | None = None, refresh: bool = False
    ) -> dict[str, Any] | None:
        """Return availability metadata for ``symbol`` when an indexer is present."""

        if self._indexer is None:
            return None
        timeframe_value = timeframe or self._default_timeframe
        return await self._indexer.query_availability(
            symbol,
            timeframe_value,
            refresh=refresh,
        )

    @staticmethod
    def _serialise_record(record: dict[str, Any]) -> dict[str, Any]:
        result = dict(record)
        timestamp = result.get("timestamp")
        if isinstance(timestamp, datetime):
            result["timestamp"] = timestamp.astimezone(UTC).isoformat()
        return result

