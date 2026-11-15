"""Query helpers for serving historical market data through an API."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any

from ati_shared_sdk.common.market_data.timeframes import coerce_supported_bar_timeframe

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
    ) -> dict[str, Any]:
        """Return Redis cache availability metadata for ``symbol``."""

        timeframe_value = timeframe or self._default_timeframe
        normalised_symbol = symbol.strip().upper()
        timeframe_key = coerce_supported_bar_timeframe(timeframe_value) or timeframe_value.lower()
        item = next((
            row for row in await self._history_cache.status()
            if str(row.get("symbol") or "").upper() == normalised_symbol
            and (
                coerce_supported_bar_timeframe(str(row.get("timeframe") or ""))
                or str(row.get("timeframe") or "").lower()
            ) == timeframe_key
        ), None)
        if item is None:
            # UI backfills can retain bars without a strategy target. Inspect
            # that exact dataset; a missing owner is not missing market data.
            summary_reader = getattr(self._history_cache, "bar_summary", None)
            if callable(summary_reader):
                summary = await summary_reader(symbol=normalised_symbol, timeframe=timeframe_value)
                if int(summary.get("bar_count") or 0) > 0:
                    item = summary
        if item is not None:
            bar_count = max(0, int(item.get("bar_count") or 0))
            raw_status = str(item.get("status") or "").strip().lower()
            if bar_count <= 0:
                availability_status = "missing"
            elif raw_status == "degraded":
                availability_status = "unknown"
            else:
                availability_status = "ready"
            return {
                "symbol": normalised_symbol,
                "data_type": timeframe_value,
                # Redis stores one logical list per symbol/timeframe rather than
                # disk shards. Preserve the public availability contract while
                # reporting whether that logical cache dataset exists.
                "file_count": 1 if bar_count > 0 else 0,
                "total_size": 0,
                "start": item.get("first_bar_at"),
                "end": item.get("last_bar_at"),
                "status": availability_status,
                "suggested_start": None,
                "suggested_end": None,
                "pending_backfill": False,
                "backfill_job_id": None,
            }

        now = datetime.now(UTC)
        return {
            "symbol": normalised_symbol,
            "data_type": timeframe_value,
            "file_count": 0,
            "total_size": 0,
            "start": None,
            "end": None,
            "status": "missing",
            "suggested_start": (
                now - self._suggest_backfill_window(timeframe_value)
            ).isoformat(),
            "suggested_end": now.isoformat(),
            "pending_backfill": False,
            "backfill_job_id": None,
        }

    @staticmethod
    def _suggest_backfill_window(timeframe: str) -> timedelta:
        token = timeframe.strip().lower().removeprefix("bar_")
        if token.endswith("mo"):
            unit = "mo"
        else:
            unit = token[-1:] if token[:-1].isdigit() else ""
        windows = {
            "s": timedelta(hours=6),
            "m": timedelta(days=2),
            "h": timedelta(days=14),
            "d": timedelta(days=90),
            "w": timedelta(days=180),
            "mo": timedelta(days=365 * 2),
            "y": timedelta(days=365 * 10),
        }
        return windows.get(unit, timedelta(days=7))

    @staticmethod
    def _serialise_record(record: dict[str, Any]) -> dict[str, Any]:
        result = dict(record)
        timestamp = result.get("timestamp")
        if isinstance(timestamp, datetime):
            result["timestamp"] = timestamp.astimezone(UTC).isoformat()
        return result
