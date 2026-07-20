"""Query helpers for serving historical market data through an API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any

__all__ = ["MarketDataQueryService", "MarketDataQueryError"]


class MarketDataQueryError(RuntimeError):
    """Raised when a market data query cannot be fulfilled."""

    def __init__(
        self,
        message: str,
        *,
        status_code: HTTPStatus = HTTPStatus.BAD_REQUEST,
        reason: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.reason = reason
        self.hint = hint


class MarketDataQueryService:
    """Serve historical market data exclusively from the Redis history cache."""

    def __init__(
        self,
        history_cache: Any,
        *,
        default_timeframe: str = "bar_1s",
    ) -> None:
        self._history_cache = history_cache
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
        try:
            records = await self._history_cache.read_bars(
                symbol=symbol,
                timeframe=timeframe_value,
                start=start,
                end=end,
            )
        except ValueError as exc:
            raise MarketDataQueryError(
                str(exc),
                status_code=HTTPStatus.BAD_REQUEST,
                reason="invalid_timeframe",
            ) from exc
        except Exception as exc:
            raise MarketDataQueryError(
                f"Redis history cache is unavailable for {symbol} {timeframe_value}",
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                reason="redis_unavailable",
            ) from exc
        if not records:
            raise MarketDataQueryError(
                f"No Redis cached data for {symbol} {timeframe_value}",
                status_code=HTTPStatus.NOT_FOUND,
                reason="cache_miss",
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

        end_point = end or datetime.now(UTC)
        records = await self.fetch_range(
            symbol,
            timeframe=timeframe or self._default_timeframe,
            start=end_point - duration,
            end=end_point,
        )
        # Aggregation is handled by the route's shared aggregation helper.  This
        # method remains for API compatibility with injected test doubles.
        return records

    async def availability(
        self, symbol: str, *, timeframe: str | None = None, refresh: bool = False
    ) -> dict[str, Any] | None:
        """Return Redis cache availability metadata for ``symbol``."""

        timeframe_value = timeframe or self._default_timeframe
        for item in await self._history_cache.status():
            if (
                str(item.get("symbol") or "").upper() == symbol.strip().upper()
                and str(item.get("timeframe") or "").lower() == timeframe_value.lower()
            ):
                return dict(item)
        return None

    @staticmethod
    def _serialise_record(record: dict[str, Any]) -> dict[str, Any]:
        result = dict(record)
        timestamp = result.get("timestamp")
        if isinstance(timestamp, datetime):
            result["timestamp"] = timestamp.astimezone(UTC).isoformat()
        return result
