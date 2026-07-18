"""Strategy metrics collection and summarisation utilities."""

from __future__ import annotations

import asyncio
import copy
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
import inspect
import logging
import math
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    MutableMapping,
    Sequence,
    Tuple,
)

from zoneinfo import ZoneInfo

import httpx

from ati_shared_sdk.common.market_data.api import (
    MarketDataAvailability,
    MarketDataKlineResponse,
    MarketDataServiceClient,
)

if TYPE_CHECKING:  # pragma: no cover - typing import only
    from .performance_repository import StrategyPerformanceRepository
    from .repository import StrategyRepository

__all__ = [
    "FillEvent",
    "StrategyMetricsStore",
    "InMemoryMetricsStore",
    "StrategyPerformanceService",
    "StrategyMetricsScheduler",
]


LOGGER = logging.getLogger(__name__)


RuntimeObserver = Callable[[int | str, Mapping[str, Any]], Awaitable[None] | None]


@dataclass(slots=True)
class FillEvent:
    """A trade fill emitted by a running strategy."""

    strategy_id: int | str
    timestamp: datetime
    quantity: float
    price: float
    side: str
    pnl: float
    order_id: str | None = None
    metadata: Mapping[str, Any] | None = None
    strategy_name: str | None = None

    def as_dict(self) -> Dict[str, Any]:
        payload = {
            "strategy_id": self.strategy_id,
            "timestamp": self.timestamp.isoformat(),
            "quantity": self.quantity,
            "price": self.price,
            "side": self.side,
            "pnl": self.pnl,
        }
        if self.order_id is not None:
            payload["order_id"] = self.order_id
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        if self.strategy_name:
            payload["strategy_name"] = self.strategy_name
        return payload


def _normalise_strategy_key(strategy_id: int | str) -> str:
    if isinstance(strategy_id, int):
        return f"id:{strategy_id}"
    text = str(strategy_id).strip()
    if not text:
        raise ValueError("strategy identifier required")
    if text.isdigit():
        return f"id:{int(text)}"
    return f"name:{text}"


class StrategyMetricsStore:
    """Interface for metrics persistence backends."""

    async def set_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def set_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        raise NotImplementedError

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def clear_runtime_snapshot(
        self, strategy_id: int | str
    ) -> None:
        raise NotImplementedError

    async def set_period_snapshot(
        self,
        strategy_id: int | str,
        period: str,
        payload: Mapping[str, Any],
    ) -> None:
        raise NotImplementedError

    async def get_period_snapshot(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def set_order_page(
        self,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
        payload: Mapping[str, Any],
    ) -> None:
        raise NotImplementedError

    async def get_order_page(
        self,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
    ) -> Mapping[str, Any] | None:
        raise NotImplementedError

    async def clear_period_cache(
        self, strategy_id: int | str, period: str
    ) -> None:
        raise NotImplementedError


class InMemoryMetricsStore(StrategyMetricsStore):
    """A metrics store backed by dictionaries, primarily for testing."""

    def __init__(self) -> None:
        self.realtime: Dict[str, Dict[str, Any]] = {}
        self.runtime: Dict[str, Dict[str, Any]] = {}
        self.periods: Dict[str, Dict[str, Any]] = {}

    def _key(self, strategy_id: int | str) -> str:
        return _normalise_strategy_key(strategy_id)

    def _period_key(self, strategy_id: int | str, period: str) -> str:
        return f"{self._key(strategy_id)}::{period.lower()}"

    async def set_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        self.realtime[self._key(strategy_id)] = dict(metrics)

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return self.realtime.get(self._key(strategy_id))

    async def set_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        self.runtime[self._key(strategy_id)] = dict(snapshot)

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return self.runtime.get(self._key(strategy_id))

    async def clear_runtime_snapshot(
        self, strategy_id: int | str
    ) -> None:
        self.runtime.pop(self._key(strategy_id), None)

    async def set_period_snapshot(
        self,
        strategy_id: int | str,
        period: str,
        payload: Mapping[str, Any],
    ) -> None:
        self.periods[self._period_key(strategy_id, period)] = copy.deepcopy(dict(payload))

    async def get_period_snapshot(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any] | None:
        stored = self.periods.get(self._period_key(strategy_id, period))
        if stored is None:
            return None
        return copy.deepcopy(stored)

    async def set_order_page(
        self,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
        payload: Mapping[str, Any],
    ) -> None:
        key = self._period_key(strategy_id, period)
        data = self.periods.setdefault(key, {})
        order_pages: MutableMapping[str, Any] = data.setdefault("order_pages", {})
        order_pages[self._order_page_field(page, page_size)] = copy.deepcopy(dict(payload))

    async def get_order_page(
        self,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
    ) -> Mapping[str, Any] | None:
        key = self._period_key(strategy_id, period)
        data = self.periods.get(key)
        if not data:
            return None
        order_pages = data.get("order_pages") or {}
        page_payload = order_pages.get(self._order_page_field(page, page_size))
        if page_payload is None:
            return None
        return copy.deepcopy(page_payload)

    async def clear_period_cache(
        self, strategy_id: int | str, period: str
    ) -> None:
        self.periods.pop(self._period_key(strategy_id, period), None)

    @staticmethod
    def _order_page_field(page: int, page_size: int) -> str:
        return f"page={page}:size={page_size}"


class StrategyPerformanceService:
    """Aggregate fill events into performance metrics."""

    DEFAULT_PERIODS: Tuple[str, ...] = ("day", "week", "month", "year", "all")
    DEFAULT_MARKET_INTERVAL: str = "5m"
    DEFAULT_MARKET_DURATION_SECONDS: int = 24 * 60 * 60
    MARKET_DATA_TIMEOUT: float = 20.0
    BACKFILL_THROTTLE_SECONDS: int = 900
    KLINE_RETRY_INITIAL_BACKOFF_SECONDS: float = 2.0
    KLINE_RETRY_MAX_BACKOFF_SECONDS: float = 300.0

    def __init__(
        self,
        store: StrategyMetricsStore,
        repository: "StrategyPerformanceRepository",
        *,
        clock: Callable[[], datetime] | None = None,
        market_timezone: str | tzinfo | None = timezone.utc,
        periods: Sequence[str] | None = None,
        runtime_observer: RuntimeObserver | None = None,
        strategy_repository: "StrategyRepository" | None = None,
    ) -> None:
        self._store = store
        self._repository = repository
        self._strategy_repository = strategy_repository
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._periods = tuple(periods or self.DEFAULT_PERIODS)
        self._runtime_observer = runtime_observer
        self._market_timezone = self._resolve_market_timezone(market_timezone)
        self._backfill_triggers: Dict[str, datetime] = {}
        self._kline_retry_backoff: Dict[str, Tuple[int, datetime]] = {}
        self._logger = LOGGER

    async def _is_screener(self, strategy_id: int | str) -> bool:
        """Check if the strategy is a screener."""
        if self._strategy_repository is None:
            return False
        try:
            record = await self._strategy_repository.get_record(strategy_id)
            if record is None:
                return False
            # Check for screener strategy type or presence of screener profile
            is_screener_type = str(record.strategy_type).lower() == "screener"
            has_screener_profile = record.screener_profile is not None
            return is_screener_type or has_screener_profile
        except Exception:
            self._logger.exception("Failed to check strategy type for %s", strategy_id)
            return False

    def _log_repository_error(
        self,
        operation: str,
        strategy_id: int | str,
        period: str | None,
        exc: Exception,
    ) -> None:
        period_suffix = f" period={period}" if period else ""
        self._logger.warning(
            "strategy.performance.repository_failed op=%s strategy=%s%s error=%s",
            operation,
            strategy_id,
            period_suffix,
            exc,
            exc_info=exc,
        )

    def _empty_period_snapshot(self) -> Dict[str, Any]:
        summary = self._compute_summary([])
        charts = self._build_visual_payload([])
        calendar = self._build_calendar_payload([])
        return {
            "summary": summary,
            "charts": charts,
            "calendar": calendar,
            "generated_at": self._serialize_timestamp(self._clock()),
            "last_updated_at": None,
            "order_pages": {},
        }

    async def _snapshot_failure_fallback(
        self,
        *,
        operation: str,
        strategy_id: int | str,
        period: str,
        snapshot: Mapping[str, Any] | None,
        exc: Exception,
    ) -> Mapping[str, Any]:
        self._log_repository_error(operation, strategy_id, period, exc)
        if snapshot is not None:
            return snapshot
        fallback = self._empty_period_snapshot()
        await self._store.set_period_snapshot(strategy_id, period, fallback)
        return fallback

    async def _order_page_failure_fallback(
        self,
        *,
        strategy_id: int | str,
        period: str,
        page: int,
        page_size: int,
        cached: Mapping[str, Any] | None,
        exc: Exception,
    ) -> Mapping[str, Any]:
        self._log_repository_error("fetch_orders_page", strategy_id, period, exc)
        if cached is not None:
            response = dict(cached)
            response.pop("last_updated_at", None)
            return response
        return {
            "items": [],
            "total": 0,
            "page": page,
            "page_size": page_size,
            "has_next": False,
        }

    @staticmethod
    def _resolve_market_timezone(value: str | tzinfo | None) -> tzinfo:
        if value is None:
            return timezone.utc
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return timezone.utc
            try:
                return ZoneInfo(text)
            except Exception as exc:  # pragma: no cover - invalid tz string should surface
                raise ValueError(f"Invalid market timezone: {value!r}") from exc
        if isinstance(value, tzinfo):
            return value
        raise TypeError(f"Unsupported timezone type: {type(value)!r}")

    @staticmethod
    def _ensure_timezone(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    def set_runtime_observer(self, observer: RuntimeObserver | None) -> None:
        """Register a callback invoked whenever a runtime snapshot is published."""

        self._runtime_observer = observer

    def current_time(self) -> datetime:
        """Expose the clock used for metrics calculations."""

        return self._clock()

    def market_timezone(self) -> tzinfo:
        """Return the timezone used to bucket market activity."""

        return self._market_timezone

    def market_timezone_name(self) -> str:
        """Return a human-readable identifier for the market timezone."""

        timezone_key = getattr(self._market_timezone, "key", None)
        if isinstance(timezone_key, str) and timezone_key.strip():
            return timezone_key
        timezone_name = self._market_timezone.tzname(None)
        if isinstance(timezone_name, str) and timezone_name.strip():
            return timezone_name
        return "UTC"

    async def update_on_fill(self, strategy_id: int | str, fill: FillEvent | None) -> None:
        if await self._is_screener(strategy_id):
            return

        try:
            await self.refresh_from_database(strategy_id)
        except Exception:  # pragma: no cover - defensive guard
            self._logger.exception(
                "strategy.performance.fill_refresh_failed strategy=%s",
                strategy_id,
            )
            return
        try:
            summary = await self.summarize(strategy_id, "day")
            await self.publish_realtime_metrics(strategy_id, summary)
            await self.refresh_runtime_snapshot(strategy_id)
        except Exception:  # pragma: no cover - defensive guard
            self._logger.exception(
                "strategy.performance.fill_publish_failed strategy=%s",
                strategy_id,
            )

    async def clear_period_cache(self, strategy_id: int | str, period: str) -> None:
        """Clear cached metrics snapshot for a specific aggregation period.

        This invalidates the stored snapshot so that the next access will recompute
        from the database. It does not modify any underlying trade data.
        """
        await self._store.clear_period_cache(strategy_id, period)

    async def refresh_from_database(
        self,
        strategy_id: int | str,
        periods: Sequence[str] | None = None,
        *,
        include_visual: bool = False,
    ) -> Dict[str, Mapping[str, Any]]:
        refreshed: Dict[str, Mapping[str, Any]] = {}
        for period in periods or self._periods:
            try:
                snapshot = await self._refresh_period(
                    strategy_id,
                    period,
                    include_visual=include_visual,
                )
            except Exception as exc:  # noqa: BLE001
                cached_snapshot = await self._store.get_period_snapshot(strategy_id, period)
                snapshot = await self._snapshot_failure_fallback(
                    operation="refresh_period",
                    strategy_id=strategy_id,
                    period=period,
                    snapshot=cached_snapshot,
                    exc=exc,
                )
            refreshed[period] = dict(snapshot.get("summary", {}))
        return refreshed

    async def summarize(self, strategy_id: int | str, period: str) -> Mapping[str, Any]:
        if await self._is_screener(strategy_id):
            return {}

        try:
            snapshot = await self._ensure_period_snapshot(
                strategy_id,
                period,
                include_visual=False,
            )
        except Exception:
            self._logger.exception(
                "strategy.performance.summary_failed strategy=%s period=%s",
                strategy_id,
                period,
            )
            raise
        return dict(snapshot.get("summary", {}))

    async def metrics_snapshot(
        self,
        strategy_id: int | str,
        period: str,
    ) -> Dict[str, Any]:
        """Retrieve cached metrics summary along with generation metadata."""

        snapshot = await self._ensure_period_snapshot(
            strategy_id,
            period,
            include_visual=False,
        )
        summary = dict(snapshot.get("summary", {}))
        generated_at = snapshot.get("generated_at")
        last_updated_at = snapshot.get("last_updated_at")
        return {
            "metrics": summary,
            "generated_at": generated_at,
            "last_updated_at": last_updated_at,
        }

    async def list_orders(
        self, strategy_id: int | str, period: str, page: int = 1, page_size: int = 50,
        start_date: datetime | None = None, end_date: datetime | None = None, filled_only: bool = True
    ) -> Mapping[str, Any]:
        if await self._is_screener(strategy_id):
            return {
                "items": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "has_next": False,
            }

        # If explicit date range is provided, use it instead of period-based filtering
        if start_date is not None or end_date is not None:
            # For date-based queries, don't use caching as it's more dynamic
            start_dt = self._ensure_timezone(start_date) if start_date else None
            end_dt = self._ensure_timezone(end_date) if end_date else None
            try:
                page_result = await self._repository.fetch_orders_page(
                    strategy_id,
                    start=start_dt,
                    end=end_dt,
                    page=page,
                    page_size=page_size,
                    filled_only=filled_only,
                )
            except Exception as exc:  # noqa: BLE001
                return await self._order_page_failure_fallback(
                    strategy_id=strategy_id,
                    period="custom",
                    page=page,
                    page_size=page_size,
                    cached=None,
                    exc=exc,
                )
            payload = {
                "items": list(page_result.items),
                "total": int(page_result.total),
                "page": page_result.page,
                "page_size": page_result.page_size,
                "has_next": page_result.page * page_result.page_size < page_result.total,
            }
            return payload
        
        # Original period-based logic with caching
        snapshot = await self._ensure_period_snapshot(
            strategy_id,
            period,
            include_visual=False,
        )
        latest_marker = self._parse_cached_timestamp(snapshot.get("last_updated_at"))
        start = self._period_start(period)
        try:
            latest_activity = await self._repository.latest_order_activity(
                strategy_id,
                start=start,
            )
        except Exception:
            latest_activity = None
        if latest_activity is not None:
            activity_marker = self._ensure_timezone(latest_activity)
            if latest_marker is None or (
                activity_marker is not None and activity_marker > latest_marker
            ):
                latest_marker = activity_marker
        cached = await self._store.get_order_page(strategy_id, period, page, page_size)
        if cached is not None:
            cached_marker = self._parse_cached_timestamp(cached.get("last_updated_at"))
            if latest_marker is None or (
                cached_marker is not None and cached_marker >= latest_marker
            ):
                response = dict(cached)
                response.pop("last_updated_at", None)
                return response
        try:
            page_result = await self._repository.fetch_orders_page(
                strategy_id,
                start=start,
                page=page,
                page_size=page_size,
                filled_only=filled_only,
            )
        except Exception as exc:  # noqa: BLE001
            return await self._order_page_failure_fallback(
                strategy_id=strategy_id,
                period=period,
                page=page,
                page_size=page_size,
                cached=cached,
                exc=exc,
            )
        last_updated = page_result.last_fill_at or latest_marker
        payload = {
            "items": list(page_result.items),
            "total": int(page_result.total),
            "page": page_result.page,
            "page_size": page_result.page_size,
            "has_next": page_result.page * page_result.page_size < page_result.total,
            "last_updated_at": self._serialize_timestamp(last_updated),
        }
        cache_payload = dict(payload)
        await self._store.set_order_page(strategy_id, period, page, page_size, cache_payload)
        payload.pop("last_updated_at", None)
        return payload

    async def get_realtime_metrics(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        data = await self._store.get_realtime_metrics(strategy_id)
        if data:
            # Sanitize infinite values to ensure JSON serialization safety
            pf = data.get("profit_factor")
            if isinstance(pf, float) and not math.isfinite(pf):
                data = dict(data)
                data["profit_factor"] = 0.0
        return data

    async def publish_realtime_metrics(
        self, strategy_id: int | str, metrics: Mapping[str, Any]
    ) -> None:
        await self._store.set_realtime_metrics(strategy_id, metrics)

    async def get_runtime_snapshot(
        self, strategy_id: int | str
    ) -> Mapping[str, Any] | None:
        return await self._store.get_runtime_snapshot(strategy_id)

    async def get_cached_period_snapshot(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any] | None:
        """Return the cached snapshot without forcing a database refresh."""

        return await self._store.get_period_snapshot(strategy_id, period)

    async def publish_runtime_snapshot(
        self, strategy_id: int | str, snapshot: Mapping[str, Any]
    ) -> None:
        await self._store.set_runtime_snapshot(strategy_id, snapshot)
        observer = self._runtime_observer
        if observer is None:
            return
        try:
            result = observer(strategy_id, snapshot)
            if inspect.isawaitable(result):
                await result
        except Exception:  # pragma: no cover - observer side effects must not bubble
            LOGGER.exception(
                "Runtime snapshot observer failed for strategy %s", strategy_id
            )

    async def refresh_runtime_snapshot(
        self,
        strategy_id: int | str,
        *,
        preserve_keys: Sequence[str] | None = None,
    ) -> Mapping[str, Any]:
        if await self._is_screener(strategy_id):
            return {}

        previous_snapshot = await self.get_runtime_snapshot(strategy_id)
        preserved_sections: Dict[str, Any] = {}
        if isinstance(previous_snapshot, Mapping):
            preserved_sections = {
                key: copy.deepcopy(value)
                for key, value in previous_snapshot.items()
                if key not in {"summary", "refreshed_at"}
            }
            if preserve_keys:
                for key in preserve_keys:
                    if key in preserved_sections:
                        continue
                    if key in previous_snapshot:
                        preserved_sections[key] = copy.deepcopy(previous_snapshot[key])

        summary = await self.summarize(strategy_id, "day")
        refreshed_at = self.current_time()
        if refreshed_at.tzinfo is None:
            refreshed_at = refreshed_at.replace(tzinfo=timezone.utc)
        else:
            refreshed_at = refreshed_at.astimezone(timezone.utc)
        snapshot = dict(preserved_sections)
        snapshot.update(
            {
                "summary": dict(summary),
                "refreshed_at": refreshed_at.isoformat(),
            }
        )
        await self.publish_runtime_snapshot(strategy_id, snapshot)
        return snapshot

    async def clear_runtime_snapshot(self, strategy_id: int | str) -> None:
        await self._store.clear_runtime_snapshot(strategy_id)

    def _period_start(self, period: str) -> datetime | None:
        period = period.lower()
        if period in {"all", "lifetime"}:
            return None
        now = self._ensure_timezone(self._clock())
        market_now = now.astimezone(self._market_timezone)
        if period == "day":
            start = market_now.replace(hour=0, minute=0, second=0, microsecond=0)
            return start.astimezone(timezone.utc)
        if period == "week":
            start_of_week = market_now - timedelta(days=market_now.weekday())
            start = start_of_week.replace(hour=0, minute=0, second=0, microsecond=0)
            return start.astimezone(timezone.utc)
        if period == "month":
            start = market_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            return start.astimezone(timezone.utc)
        if period in {"year", "ytd"}:
            start = market_now.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0
            )
            return start.astimezone(timezone.utc)
        if period.endswith("d") and period[:-1].isdigit():
            days = int(period[:-1])
            start = market_now - timedelta(days=days)
            return start.astimezone(timezone.utc)
        if period.endswith("w") and period[:-1].isdigit():
            weeks = int(period[:-1])
            start = market_now - timedelta(weeks=weeks)
            return start.astimezone(timezone.utc)
        raise ValueError(f"Unsupported period: {period}")

    async def _ensure_period_snapshot(
        self,
        strategy_id: int | str,
        period: str,
        *,
        include_visual: bool = True,
    ) -> Mapping[str, Any]:
        snapshot = await self._store.get_period_snapshot(strategy_id, period)
        if (
            include_visual
            and snapshot is not None
            and ("charts" not in snapshot or "calendar" not in snapshot)
        ):
            snapshot = None
        start = self._period_start(period)
        cached_marker = (
            self._parse_cached_timestamp(snapshot.get("last_updated_at"))
            if snapshot is not None
            else None
        )
        try:
            latest = await self._repository.latest_fill_timestamp(
                strategy_id, start=start
            )
        except Exception as exc:  # noqa: BLE001
            return await self._snapshot_failure_fallback(
                operation="latest_fill_timestamp",
                strategy_id=strategy_id,
                period=period,
                snapshot=snapshot,
                exc=exc,
            )
        if snapshot is not None and self._is_cache_fresh(cached_marker, latest):
            return snapshot
        try:
            return await self._refresh_period(
                strategy_id,
                period,
                start=start,
                latest=latest,
                include_visual=include_visual,
            )
        except Exception as exc:  # noqa: BLE001
            cached_snapshot = snapshot
            if cached_snapshot is None:
                cached_snapshot = await self._store.get_period_snapshot(strategy_id, period)
            return await self._snapshot_failure_fallback(
                operation="refresh_period",
                strategy_id=strategy_id,
                period=period,
                snapshot=cached_snapshot,
                exc=exc,
            )

    async def _refresh_period(
        self,
        strategy_id: int | str,
        period: str,
        *,
        start: datetime | None = None,
        latest: datetime | None = None,
        include_visual: bool = True,
    ) -> Mapping[str, Any]:
        if start is None:
            start = self._period_start(period)
        fills_result = await self._repository.fetch_fills(
            strategy_id, start=start
        )
        summary = self._compute_summary(fills_result.fills)
        charts = None
        calendar = None
        if include_visual:
            charts = self._build_visual_payload(fills_result.fills)
            calendar = self._build_calendar_payload(fills_result.fills)
        else:
            existing = await self._store.get_period_snapshot(strategy_id, period)
            if existing is not None:
                charts = existing.get("charts")
                calendar = existing.get("calendar")
        last_updated = fills_result.last_fill_at or latest
        payload = {
            "summary": summary,
            "generated_at": self._serialize_timestamp(self._clock()),
            "last_updated_at": self._serialize_timestamp(last_updated),
            "order_pages": {},
        }
        if charts is not None:
            payload["charts"] = charts
        if calendar is not None:
            payload["calendar"] = calendar
        await self._store.set_period_snapshot(strategy_id, period, payload)
        stored = await self._store.get_period_snapshot(strategy_id, period)
        return stored or payload

    @staticmethod
    def _is_cache_fresh(
        cached_marker: datetime | None, latest: datetime | None
    ) -> bool:
        if latest is None:
            return True
        if cached_marker is None:
            return False
        return cached_marker >= latest

    def _build_visual_payload(self, fills: Sequence[FillEvent]) -> Dict[str, Any]:
        ordered = sorted(fills, key=lambda item: item.timestamp)
        cumulative = self._build_cumulative_pnl(ordered)
        drawdown = self._build_drawdown_series(cumulative)
        distribution = self._build_distribution_series(ordered)
        win_loss = [
            {"label": "win", "value": len([fill for fill in ordered if fill.pnl > 0])},
            {"label": "loss", "value": len([fill for fill in ordered if fill.pnl < 0])},
        ]
        return {
            "cumulative_pnl": cumulative,
            "drawdown": drawdown,
            "distribution": distribution,
            "win_loss": win_loss,
        }

    def _build_calendar_payload(self, fills: Sequence[FillEvent]) -> Dict[str, Any]:
        ordered = sorted(fills, key=lambda item: item.timestamp)
        if not ordered:
            return {"months": [], "start": None, "end": None}
        daily_totals: Dict[str, float] = defaultdict(float)
        for fill in ordered:
            date = fill.timestamp.date()
            daily_totals[date.isoformat()] += fill.pnl
        months: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for day in sorted(daily_totals):
            month = day[:7]
            months[month].append({"date": day, "pnl": daily_totals[day]})
        ordered_months = [
            {"month": month, "days": entries}
            for month, entries in sorted(months.items(), key=lambda item: item[0])
        ]
        return {
            "months": ordered_months,
            "start": min(daily_totals),
            "end": max(daily_totals),
        }

    @staticmethod
    def _serialize_timestamp(value: datetime | None) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _parse_cached_timestamp(value: Any) -> datetime | None:
        if value in (None, "", b""):
            return None
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        return None

    @staticmethod
    def _compute_summary(fills: Iterable[FillEvent]) -> Dict[str, Any]:
        fills = sorted(list(fills), key=lambda item: item.timestamp)
        trade_count = len(fills)
        if trade_count == 0:
            return {
                "trade_count": 0,
                "win_trades": 0,
                "loss_trades": 0,
                "total_pnl": 0.0,
                "avg_win": 0.0,
                "avg_loss": 0.0,
                "profit_factor": 0.0,
                "win_rate": 0.0,
                "max_drawdown": 0.0,
                "sharpe_ratio": 0.0,
                "avg_trade_duration_seconds": 0.0,
                "commission_total": 0.0,
                "total_commission": 0.0,
            }

        wins = [fill for fill in fills if fill.pnl > 0]
        losses = [fill for fill in fills if fill.pnl < 0]
        total_pnl = sum(fill.pnl for fill in fills)
        total_profit = sum(fill.pnl for fill in wins)
        total_loss = -sum(fill.pnl for fill in losses)
        win_trades = len(wins)
        loss_trades = len(losses)

        commission_total = 0.0
        for fill in fills:
            metadata = getattr(fill, "metadata", None)
            if not metadata:
                continue
            commission = metadata.get("commission") if isinstance(metadata, Mapping) else None
            if isinstance(commission, (int, float)) and math.isfinite(commission):
                commission_total += float(commission)

        avg_win = total_profit / win_trades if win_trades else 0.0
        avg_loss = total_loss / loss_trades if loss_trades else 0.0
        profit_factor = (total_profit / total_loss) if total_loss else (float("inf") if total_profit else 0.0)
        if not math.isfinite(profit_factor):
            profit_factor = 0.0
        win_rate = win_trades / trade_count if trade_count else 0.0

        cumulative = StrategyPerformanceService._build_cumulative_pnl(fills)
        max_drawdown = StrategyPerformanceService._calculate_max_drawdown(cumulative)
        sharpe_ratio = StrategyPerformanceService._calculate_sharpe_ratio([fill.pnl for fill in fills])
        avg_duration = StrategyPerformanceService._average_trade_duration_seconds(fills)

        return {
            "trade_count": trade_count,
            "win_trades": win_trades,
            "loss_trades": loss_trades,
            "total_pnl": total_pnl,
            "avg_win": avg_win,
            "avg_loss": avg_loss,
            "profit_factor": profit_factor,
            "win_rate": win_rate,
            "max_drawdown": max_drawdown,
            "sharpe_ratio": sharpe_ratio,
            "avg_trade_duration_seconds": avg_duration,
            "commission_total": commission_total,
            "total_commission": commission_total,
        }

    async def get_visual_metrics(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any]:
        snapshot = await self._ensure_period_snapshot(
            strategy_id,
            period,
            include_visual=True,
        )
        charts = snapshot.get("charts")
        return dict(charts or {})

    async def get_pnl_calendar(
        self, strategy_id: int | str, period: str
    ) -> Mapping[str, Any]:
        snapshot = await self._ensure_period_snapshot(
            strategy_id,
            period,
            include_visual=True,
        )
        calendar = snapshot.get("calendar")
        return dict(calendar or {"months": [], "start": None, "end": None})

    async def get_candles(
        self,
        strategy_id: int | str,
        *,
        symbol: str | None = None,
        interval: str = DEFAULT_MARKET_INTERVAL,
        duration_seconds: int | None = None,
        offset: int = 0,
        limit: int = 500,
        market_data_endpoint: Any | None = None,
    ) -> Mapping[str, Any]:
        fills_result = await self._repository.fetch_fills(strategy_id)
        fills = sorted(fills_result.fills, key=lambda item: item.timestamp)
        signals = [
            {
                "timestamp": fill.timestamp.isoformat(),
                "side": fill.side,
                "price": fill.price,
                "pnl": fill.pnl,
            }
            for fill in fills
        ]
        interval_seconds = self._interval_seconds(interval)
        requested_duration = duration_seconds or self.DEFAULT_MARKET_DURATION_SECONDS
        requested_duration = max(requested_duration, interval_seconds)
        market_source: Dict[str, Any] | None = None
        candles: List[Dict[str, Any]] = []
        pending_backfill = False
        backfill_job_id: str | None = None
        availability_status: str | None = None
        market_fallback = False
        if symbol:
            (
                market_response,
                availability,
                triggered_backfill,
                market_fallback,
            ) = await self._load_market_candles_with_backfill(
                strategy_id,
                symbol,
                interval_seconds=interval_seconds,
                duration_seconds=requested_duration,
                endpoint=market_data_endpoint,
            )
            if market_response is not None:
                candles = self._map_market_candles(market_response)
                market_source = {
                    "symbol": market_response.symbol,
                    "timeframe": market_response.timeframe,
                    "interval_seconds": market_response.interval_seconds,
                    "duration_seconds": market_response.duration_seconds,
                    "count": market_response.count,
                }
            if availability is not None:
                pending_backfill = availability.pending_backfill or pending_backfill
                backfill_job_id = availability.backfill_job_id or backfill_job_id
                availability_status = availability.status or availability_status
            if triggered_backfill:
                pending_backfill = True
            if market_response is None:
                candles = self._build_candles(fills, interval)
                market_fallback = True
        total = len(candles)
        start = max(int(offset or 0), 0)
        size = min(max(int(limit or 500), 1), 500)
        selected_candles = candles[start : start + size]
        if selected_candles:
            first_time = selected_candles[0].get("timestamp")
            last_time = selected_candles[-1].get("timestamp")
            first_dt = self._parse_timestamp(first_time)
            last_dt = self._parse_timestamp(last_time)
            if first_dt is not None and last_dt is not None:
                signals = [
                    signal
                    for signal in signals
                    if (signal_time := self._parse_timestamp(signal.get("timestamp"))) is not None
                    and first_dt <= signal_time <= last_dt
                ]
        payload: Dict[str, Any] = {
            "symbol": symbol,
            "interval": interval,
            "interval_seconds": interval_seconds,
            "duration_seconds": requested_duration,
            "offset": start,
            "limit": size,
            "total": total,
            "candles": selected_candles,
            "signals": signals,
        }
        if market_source is not None:
            payload["source"] = market_source
        payload["pending_backfill"] = pending_backfill
        if backfill_job_id:
            payload["backfill_job_id"] = backfill_job_id
        if availability_status:
            payload["availability_status"] = availability_status
        if symbol and market_fallback:
            payload["market_data_unavailable"] = True
        return payload

    @staticmethod
    def _parse_timestamp(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    @staticmethod
    def _build_cumulative_pnl(fills: Sequence[FillEvent]) -> List[Dict[str, Any]]:
        cumulative: List[Dict[str, Any]] = []
        running_total = 0.0
        for fill in fills:
            running_total += fill.pnl
            cumulative.append({
                "timestamp": fill.timestamp.isoformat(),
                "value": running_total,
            })
        return cumulative

    @staticmethod
    def _build_drawdown_series(cumulative: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        drawdown: List[Dict[str, Any]] = []
        peak = 0.0
        for point in cumulative:
            value = float(point.get("value", 0.0))
            peak = max(peak, value)
            drawdown.append({
                "timestamp": str(point.get("timestamp")),
                "value": value - peak,
            })
        return drawdown

    @staticmethod
    def _build_distribution_series(fills: Sequence[FillEvent]) -> List[Dict[str, Any]]:
        if not fills:
            return []
        pnl_values = [fill.pnl for fill in fills]
        min_pnl = min(pnl_values)
        max_pnl = max(pnl_values)
        if math.isclose(min_pnl, max_pnl):
            return [{"bucket": f"{min_pnl:.2f}", "value": len(pnl_values)}]

        bucket_count = 10
        step = (max_pnl - min_pnl) / bucket_count
        buckets = [0 for _ in range(bucket_count)]

        for value in pnl_values:
            index = int((value - min_pnl) / step)
            if index >= bucket_count:
                index = bucket_count - 1
            buckets[index] += 1

        return [
            {
                "bucket": f"{min_pnl + i * step:.2f}",
                "value": buckets[i],
            }
            for i in range(bucket_count)
        ]

    @staticmethod
    def _calculate_max_drawdown(cumulative: Sequence[Mapping[str, Any]]) -> float:
        if not cumulative:
            return 0.0
        peak = cumulative[0]["value"] if cumulative else 0.0
        max_drawdown = 0.0
        for point in cumulative:
            value = float(point.get("value", 0.0))
            peak = max(peak, value)
            drawdown = peak - value
            if drawdown > max_drawdown:
                max_drawdown = drawdown
        return max_drawdown

    @staticmethod
    def _calculate_sharpe_ratio(pnls: Iterable[float]) -> float:
        pnls = list(pnls)
        if len(pnls) < 2:
            return 0.0
        mean = sum(pnls) / len(pnls)
        variance = sum((value - mean) ** 2 for value in pnls) / (len(pnls) - 1)
        std_dev = math.sqrt(variance)
        if math.isclose(std_dev, 0.0):
            return 0.0
        return mean / std_dev

    @staticmethod
    def _average_trade_duration_seconds(fills: Sequence[FillEvent]) -> float:
        if len(fills) < 2:
            return 0.0
        durations = [
            (fills[idx].timestamp - fills[idx - 1].timestamp).total_seconds()
            for idx in range(1, len(fills))
        ]
        return sum(durations) / len(durations)

    @staticmethod
    def _parse_interval(interval: str) -> timedelta:
        interval = interval.lower().strip()
        if interval.endswith("ms") and interval[:-2].isdigit():
            return timedelta(milliseconds=int(interval[:-2]))
        if interval.endswith("s") and interval[:-1].isdigit():
            return timedelta(seconds=int(interval[:-1]))
        if interval.endswith("m") and interval[:-1].isdigit():
            return timedelta(minutes=int(interval[:-1]))
        if interval.endswith("h") and interval[:-1].isdigit():
            return timedelta(hours=int(interval[:-1]))
        if interval.endswith("d") and interval[:-1].isdigit():
            return timedelta(days=int(interval[:-1]))
        raise ValueError(f"Unsupported interval: {interval}")

    def _interval_seconds(self, interval: str) -> int:
        delta = self._parse_interval(interval)
        return max(1, int(delta.total_seconds()))

    async def _load_market_candles_with_backfill(
        self,
        strategy_id: int | str,
        symbol: str,
        *,
        interval_seconds: int,
        duration_seconds: int,
        endpoint: Any | None,
    ) -> Tuple[MarketDataKlineResponse | None, MarketDataAvailability | None, bool, bool]:
        client, should_close = await self._build_market_data_client(endpoint)
        if client is None:
            return None, None, False, False

        availability: MarketDataAvailability | None = None
        response: MarketDataKlineResponse | None = None
        triggered_backfill = False
        market_fallback = False
        try:
            availability = await self._safe_fetch_availability(client, symbol)
            throttle_key = self._backfill_key(strategy_id, symbol, interval_seconds)
            blocked = False
            state = self._kline_retry_backoff.get(throttle_key)
            if state is not None:
                attempt, next_allowed = state
                now = self.current_time()
                blocked = next_allowed is not None and now < next_allowed
            if blocked and (availability is None or availability.status == "missing"):
                availability_after = await self._safe_fetch_availability(
                    client, symbol, refresh=False
                )
                if availability_after is not None:
                    availability = availability_after
                market_fallback = True
                return None, availability, False, market_fallback
            response, availability_probe, market_fallback = await self._load_market_candles(
                symbol,
                interval_seconds=interval_seconds,
                duration_seconds=duration_seconds,
                endpoint=client,
                close_client=False,
            )
            if availability_probe is not None:
                availability = availability_probe

            if self._should_retry_market_candles(response, availability):
                if blocked:
                    self._kline_retry_backoff[throttle_key] = (
                        (state[0] if state is not None else 0) + 1,
                        self.current_time()
                        + timedelta(
                            seconds=min(
                                self.KLINE_RETRY_MAX_BACKOFF_SECONDS,
                                (self.KLINE_RETRY_INITIAL_BACKOFF_SECONDS
                                 * (2 ** (state[0] if state is not None else 0)))
                            )
                        ),
                    )
                    market_fallback = True
                else:
                    triggered_backfill = await self._trigger_market_backfill(
                        client,
                        strategy_id,
                        symbol,
                        interval_seconds=interval_seconds,
                    )
                    retry_response, availability_probe, retry_fallback = await self._load_market_candles(
                        symbol,
                        interval_seconds=interval_seconds,
                        duration_seconds=duration_seconds,
                        endpoint=client,
                        close_client=False,
                    )
                    if availability_probe is not None:
                        availability = availability_probe
                    market_fallback = market_fallback or retry_fallback
                    response = retry_response or response
                    success = response is not None and bool(getattr(response, "items", None)) and getattr(response, "count", 0) > 0
                    if success:
                        self._kline_retry_backoff.pop(throttle_key, None)
                    else:
                        prev_attempt = state[0] if state is not None else 0
                        delay = min(
                            self.KLINE_RETRY_MAX_BACKOFF_SECONDS,
                            self.KLINE_RETRY_INITIAL_BACKOFF_SECONDS * (2 ** prev_attempt),
                        )
                        self._kline_retry_backoff[throttle_key] = (
                            prev_attempt + 1,
                            self.current_time() + timedelta(seconds=delay),
                        )

            availability_after = await self._safe_fetch_availability(
                client, symbol, refresh=triggered_backfill
            )
            if availability_after is not None:
                availability = availability_after
        finally:
            if should_close:
                await client.aclose()

        return response, availability, triggered_backfill, market_fallback

    async def _safe_fetch_availability(
        self,
        client: MarketDataServiceClient,
        symbol: str,
        *,
        refresh: bool = False,
    ) -> MarketDataAvailability | None:
        try:
            return await client.fetch_availability(symbol=symbol, refresh=refresh)
        except Exception:
            LOGGER.debug("Market data availability probe failed for %s", symbol, exc_info=True)
            return None

    async def _safe_fetch_kline(
        self,
        client: MarketDataServiceClient,
        symbol: str,
        *,
        interval_seconds: int,
        duration_seconds: int,
    ) -> MarketDataKlineResponse | None:
        response, _ = await self._fetch_kline_with_timeout(
            client,
            symbol,
            interval_seconds=interval_seconds,
            duration_seconds=duration_seconds,
        )
        return response

    @staticmethod
    def _should_retry_market_candles(
        response: MarketDataKlineResponse | None,
        availability: MarketDataAvailability | None,
    ) -> bool:
        if availability is not None and availability.status == "missing":
            return True
        if response is None:
            return True
        if response.count <= 0 or not response.items:
            return True
        return False

    async def _trigger_market_backfill(
        self,
        client: MarketDataServiceClient,
        strategy_id: int | str,
        symbol: str,
        *,
        interval_seconds: int,
    ) -> bool:
        throttle_key = self._backfill_key(strategy_id, symbol, interval_seconds)
        now = self.current_time()
        last_trigger = self._backfill_triggers.get(throttle_key)
        if last_trigger and (now - last_trigger).total_seconds() < self.BACKFILL_THROTTLE_SECONDS:
            LOGGER.debug("Skipping backfill trigger for %s due to throttle", throttle_key)
            return False

        LOGGER.info(
            "Triggering market data backfill probe for %s (strategy=%s, interval=%ss)",
            symbol,
            strategy_id,
            interval_seconds,
        )
        self._backfill_triggers[throttle_key] = now
        availability = await self._safe_fetch_availability(client, symbol, refresh=True)
        return availability is not None

    @staticmethod
    def _backfill_key(strategy_id: int | str, symbol: str, interval_seconds: int) -> str:
        return f"{_normalise_strategy_key(strategy_id)}::{symbol}::{interval_seconds}"

    async def _load_market_candles(
        self,
        symbol: str,
        *,
        interval_seconds: int,
        duration_seconds: int,
        endpoint: Any | None,
        close_client: bool = True,
    ) -> Tuple[MarketDataKlineResponse | None, MarketDataAvailability | None, bool]:
        client, should_close = await self._build_market_data_client(endpoint)
        if client is None:
            return None, None, False
        fallback_used = False
        try:
            response, fallback_used = await self._fetch_kline_with_timeout(
                client,
                symbol,
                interval_seconds=interval_seconds,
                duration_seconds=duration_seconds,
            )
            availability = None
            if response is None:
                availability = await self._safe_fetch_availability(client, symbol)
            return response, availability, fallback_used
        finally:
            if close_client and should_close:
                await client.aclose()

    async def _build_market_data_client(
        self, endpoint: Any | None
    ) -> Tuple[MarketDataServiceClient | None, bool]:
        if endpoint is None:
            return None, False
        if isinstance(endpoint, MarketDataServiceClient):
            return endpoint, False
        base_url: str | None = None
        resolver = getattr(endpoint, "resolve", None)
        current = getattr(endpoint, "current", None)
        if isinstance(endpoint, str):
            base_url = endpoint.strip() or None
            resolver = None
        elif callable(resolver):
            base_url = await resolver()
        elif callable(current):
            base_url = current()
            resolver = None
        if not base_url:
            return None, False
        client = MarketDataServiceClient(
            base_url,
            timeout=self.MARKET_DATA_TIMEOUT,
            base_url_resolver=resolver if callable(resolver) else None,
        )
        return client, True

    def _resolve_request_timeout(self, client: MarketDataServiceClient) -> float:
        timeout_config = getattr(client, "_timeout", None)
        candidate: float | None = None
        if isinstance(timeout_config, httpx.Timeout):
            numeric = [
                value
                for value in (
                    timeout_config.connect_timeout,
                    timeout_config.read_timeout,
                    timeout_config.write_timeout,
                    timeout_config.pool_timeout,
                )
                if value is not None
            ]
            if numeric:
                candidate = min(numeric)
        else:
            with suppress(TypeError, ValueError):
                candidate = float(timeout_config)

        if candidate is None or candidate <= 0:
            candidate = self.MARKET_DATA_TIMEOUT

        return min(candidate, self.MARKET_DATA_TIMEOUT, 10.0)

    async def _fetch_kline_with_timeout(
        self,
        client: MarketDataServiceClient,
        symbol: str,
        *,
        interval_seconds: int,
        duration_seconds: int,
    ) -> Tuple[MarketDataKlineResponse | None, bool]:
        timeout_seconds = self._resolve_request_timeout(client)
        try:
            response = await asyncio.wait_for(
                client.fetch_kline(
                    symbol=symbol,
                    interval_seconds=interval_seconds,
                    duration_seconds=duration_seconds,
                ),
                timeout=timeout_seconds,
            )
            return response, False
        except asyncio.TimeoutError:
            LOGGER.warning(
                "Market kline fetch timed out for %s (interval=%ss, duration=%ss)",
                symbol,
                interval_seconds,
                duration_seconds,
            )
        except httpx.HTTPError:
            LOGGER.warning(
                "Market kline fetch failed for %s (interval=%ss, duration=%ss)",
                symbol,
                interval_seconds,
                duration_seconds,
                exc_info=True,
            )
        except Exception:
            LOGGER.warning(
                "Market kline fetch failed for %s (interval=%ss, duration=%ss)",
                symbol,
                interval_seconds,
                duration_seconds,
                exc_info=True,
            )
        return None, True

    @staticmethod
    def _map_market_candles(response: MarketDataKlineResponse) -> List[Dict[str, Any]]:
        mapped: List[Dict[str, Any]] = []
        for item in response.items:
            timestamp = item.timestamp
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            else:
                timestamp = timestamp.astimezone(timezone.utc)
            mapped.append(
                {
                    "timestamp": timestamp.isoformat(),
                    "open": item.open,
                    "high": item.high,
                    "low": item.low,
                    "close": item.close,
                    "volume": item.volume or 0.0,
                }
            )
        return mapped

    @classmethod
    def _build_candles(cls, fills: Sequence[FillEvent], interval: str) -> List[Dict[str, Any]]:
        if not fills:
            return []
        delta = cls._parse_interval(interval)
        tzinfo = fills[0].timestamp.tzinfo or timezone.utc
        buckets: Dict[int, List[FillEvent]] = defaultdict(list)
        epoch = datetime(1970, 1, 1, tzinfo=tzinfo)
        for fill in fills:
            timestamp = fill.timestamp
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=tzinfo)
            else:
                timestamp = timestamp.astimezone(tzinfo)
            elapsed = timestamp - epoch
            bucket_index = int(elapsed / delta)
            buckets[bucket_index].append(fill)

        candles: List[Tuple[int, List[FillEvent]]] = sorted(buckets.items(), key=lambda item: item[0])
        result: List[Dict[str, Any]] = []
        for bucket_index, bucket_fills in candles:
            bucket_fills.sort(key=lambda item: item.timestamp)
            open_price = bucket_fills[0].price
            close_price = bucket_fills[-1].price
            high_price = max(fill.price for fill in bucket_fills)
            low_price = min(fill.price for fill in bucket_fills)
            volume = sum(abs(fill.quantity) for fill in bucket_fills)
            timestamp = epoch + delta * bucket_index
            result.append(
                {
                    "timestamp": timestamp.isoformat(),
                    "open": open_price,
                    "high": high_price,
                    "low": low_price,
                    "close": close_price,
                    "volume": volume,
                }
            )
        return result


class StrategyMetricsScheduler:
    """Background scheduler that refreshes strategy metrics periodically."""

    def __init__(
        self,
        performance_service: StrategyPerformanceService,
        *,
        interval_seconds: float = 5.0,
    ) -> None:
        self._performance_service = performance_service
        self._interval = interval_seconds
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._stop_signals: Dict[str, asyncio.Event] = {}
        self._identities: Dict[str, int | str] = {}
        self._id_lookup: Dict[int, str] = {}

    def _task_key(self, strategy_id: int | str) -> str:
        if isinstance(strategy_id, int):
            return _normalise_strategy_key(strategy_id)
        if isinstance(strategy_id, str):
            text = strategy_id.strip()
            if text.isdigit():
                return _normalise_strategy_key(int(text))
            if text:
                return _normalise_strategy_key(text)
        raise ValueError("strategy identifier required")

    def _resolve_key(self, strategy_id: int) -> str | None:
        if isinstance(strategy_id, int) and strategy_id in self._id_lookup:
            return self._id_lookup[strategy_id]
        key = _normalise_strategy_key(strategy_id)
        if key in self._tasks:
            return key
        return None

    async def start_realtime_metrics(
        self, strategy_id: int | str
    ) -> None:
        if self._interval <= 0:
            return
        key = self._task_key(strategy_id)
        if key in self._tasks:
            return
        stop_event = asyncio.Event()
        self._stop_signals[key] = stop_event
        normalised_identifier = strategy_id
        if isinstance(strategy_id, str) and strategy_id.isdigit():
            normalised_identifier = int(strategy_id)
        self._identities[key] = strategy_id
        if isinstance(normalised_identifier, int):
            self._id_lookup[normalised_identifier] = key
        task = asyncio.create_task(
            self._refresh_loop(strategy_id, stop_event)
        )
        self._tasks[key] = task

    async def stop_realtime_metrics(
        self, strategy_id: int | str
    ) -> None:
        key = self._resolve_key(strategy_id)
        if key is None:
            return
        stop_event = self._stop_signals.pop(key, None)
        if stop_event is not None:
            stop_event.set()
        task = self._tasks.pop(key, None)
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        identity = self._identities.pop(key, None)
        if identity is not None:
            if isinstance(identity, int):
                self._id_lookup.pop(identity, None)
            elif isinstance(identity, str) and identity.isdigit():
                self._id_lookup.pop(int(identity), None)

    async def shutdown(self) -> None:
        for key, strategy_identifier in list(self._identities.items()):
            await self.stop_realtime_metrics(strategy_identifier)

    async def _refresh_loop(
        self, strategy_id: int | str, stop_event: asyncio.Event
    ) -> None:
        target = strategy_id
        if isinstance(strategy_id, str) and strategy_id.isdigit():
            target = int(strategy_id)
        while not stop_event.is_set():
            summary = await self._performance_service.summarize(target, "day")
            await self._performance_service.publish_realtime_metrics(target, summary)
            await self._performance_service.refresh_runtime_snapshot(target)
            await asyncio.sleep(self._interval)
