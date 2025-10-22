"""Core account service domain logic and subscription management."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

try:  # pragma: no cover - optional redis dependency
    from redis import exceptions as redis_exceptions
except Exception:  # pragma: no cover - executed when redis is unavailable
    redis_exceptions = None  # type: ignore[assignment]

from ..ib.client import AccountSummaryItem, IBAsyncClient, PositionItem
from ..common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ..market_data.pricing import PriceNormalizationContext, PriceNormalizer
from ..queue_manager.queue import QueueMessage, TaskQueue
from ..queue_manager.worker import QueueWorker
from ..redis_client.manager import RedisClientManager
from ..redis_client.pubsub import PubSubChannel
from .config import AccountServiceSettings
from .market_data import AccountMarketDataManager

LOGGER = logging.getLogger(__name__)

_REDIS_PUBLISH_TIMEOUT = 1.0

if redis_exceptions is not None:  # pragma: no branch - small tuple creation
    _REDIS_FAILURE_EXCEPTIONS: tuple[type[BaseException], ...] = (
        ConnectionError,
        redis_exceptions.RedisError,
    )
else:  # pragma: no cover - executed when redis is unavailable
    _REDIS_FAILURE_EXCEPTIONS = (ConnectionError,)

__all__ = [
    "AccountSnapshot",
    "PositionSnapshot",
    "AccountServiceError",
    "AccountDataUnavailable",
    "AccountDataService",
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        text = str(value).replace(",", "").strip()
        if not text:
            return None
        return float(text)
    except (TypeError, ValueError):
        return None


def _coerce_str(value: Any) -> str | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:
        return None
    return text or None


def _coerce_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    return None


@dataclass(slots=True)
class AccountSnapshot:
    """Normalised account summary information."""

    account: str
    currency: str | None
    fields: dict[str, dict[str, str | None]]
    metrics: dict[str, float]
    updated_at: datetime

    @classmethod
    def from_summary(cls, items: Sequence[AccountSummaryItem]) -> "AccountSnapshot":
        account = ""
        currency = None
        fields: dict[str, dict[str, str | None]] = {}
        metrics: dict[str, float] = {}

        for item in items:
            if not account and item.account:
                account = item.account
            if currency is None and item.currency:
                currency = item.currency
            fields[item.tag] = {
                "value": item.value,
                "currency": item.currency,
            }
            numeric = _parse_float(item.value)
            if numeric is not None:
                metrics[item.tag] = numeric

        return cls(
            account=account,
            currency=currency,
            fields=fields,
            metrics=metrics,
            updated_at=_now(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "currency": self.currency,
            "updated_at": self.updated_at.isoformat(),
            "fields": self.fields,
            "metrics": self.metrics,
        }


@dataclass(slots=True)
class PositionSnapshot:
    """Lightweight representation of an IB position."""

    account: str
    contract_id: int | None
    symbol: str | None
    sec_type: str | None
    exchange: str | None
    currency: str | None
    position: float
    avg_cost: float
    price_scale: float
    price_scale_source: str
    market_price: float | None = None
    mark_price: float | None = None
    unrealized_pnl: float | None = None

    @classmethod
    def from_ib(
        cls, item: PositionItem, *, context: PriceNormalizationContext | None = None
    ) -> "PositionSnapshot":
        ctx = context or PriceNormalizationContext(scale=1.0, source="default")
        normalized_cost = ctx.apply(item.avg_cost)
        if normalized_cost is None:
            normalized_cost = float(item.avg_cost)
        return cls(
            account=item.account,
            contract_id=item.contract_id,
            symbol=item.symbol,
            sec_type=item.sec_type,
            exchange=item.exchange,
            currency=item.currency,
            position=float(item.position),
            avg_cost=float(normalized_cost),
            price_scale=float(ctx.scale),
            price_scale_source=str(ctx.source),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "contract_id": self.contract_id,
            "symbol": self.symbol,
            "sec_type": self.sec_type,
            "exchange": self.exchange,
            "currency": self.currency,
            "position": self.position,
            "avg_cost": self.avg_cost,
            "price_scale": self.price_scale,
            "price_scale_source": self.price_scale_source,
            "market_price": self.market_price,
            "marketPrice": self.market_price,
            "mark_price": self.mark_price,
            "markPrice": self.mark_price,
            "unrealized_pnl": self.unrealized_pnl,
            "unrealizedPnl": self.unrealized_pnl,
        }


class AccountServiceError(RuntimeError):
    """Base exception for account service failures."""


class AccountDataUnavailable(AccountServiceError):
    """Raised when account data could not be retrieved."""


class _AccountCache:
    """Thread-safe storage for the latest account snapshot."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._account: AccountSnapshot | None = None
        self._positions: tuple[PositionSnapshot, ...] = tuple()

    async def update(
        self,
        account: AccountSnapshot,
        positions: Iterable[PositionSnapshot],
    ) -> None:
        async with self._lock:
            self._account = account
            self._positions = tuple(positions)

    async def get(
        self,
    ) -> tuple[AccountSnapshot | None, tuple[PositionSnapshot, ...]]:
        async with self._lock:
            return self._account, self._positions


class _SubscriptionScheduler:
    """Coordinate periodic publish tasks using the queue worker abstraction."""

    def __init__(
        self,
        queue: TaskQueue,
        *,
        interval: float,
        publish_callback: Callable[[], Awaitable[None]],
    ) -> None:
        self._queue = queue
        self._interval = max(0.1, interval)
        self._publish = publish_callback
        self._worker = QueueWorker(queue, self._handle_message, poll_interval=0.1)
        self._running = False
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        async with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
            await self._worker.start()
            self._loop_task = asyncio.create_task(self._run_loop())
        await self.enqueue_publish()

    async def stop(self) -> None:
        async with self._lock:
            if not self._running:
                return
            self._stop_event.set()
            loop_task = self._loop_task
            self._loop_task = None
        if loop_task is not None:
            try:
                await loop_task
            except Exception:  # pragma: no cover - defensive logging
                LOGGER.exception("Subscription scheduler loop failed")
        await self._worker.stop()
        async with self._lock:
            self._running = False
            self._stop_event.clear()

    async def enqueue_publish(self) -> None:
        try:
            await self._queue.enqueue({"action": "publish"})
        except Exception:  # pragma: no cover - queue backpressure
            LOGGER.exception("Failed to enqueue publish command")

    async def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
                except asyncio.TimeoutError:
                    await self.enqueue_publish()
        finally:
            self._stop_event.clear()

    async def _handle_message(self, message: QueueMessage) -> None:
        payload = message.payload
        action = payload.get("action")
        if action == "publish":
            await self._publish()
        else:
            LOGGER.debug("Ignoring scheduler message: %s", payload)


class AccountDataService:
    """Coordinates account state retrieval, caching, and publishing."""

    def __init__(
        self,
        settings: AccountServiceSettings,
        *,
        ib_client_factory: Callable[[], IBAsyncClient] | None,
        redis_manager: RedisClientManager | None = None,
        command_queue: TaskQueue | None = None,
        pubsub: PubSubChannel | None = None,
    ) -> None:
        self._settings = settings
        self._ib_factory = ib_client_factory
        self._redis_manager = redis_manager
        if pubsub is not None:
            self._pubsub = pubsub
        elif redis_manager is not None:
            self._pubsub = PubSubChannel(redis_manager)
        else:
            self._pubsub = None
        self._event_queue: TaskQueue | None = command_queue
        self._scheduler: _SubscriptionScheduler | None = None
        if command_queue is not None:
            self._scheduler = _SubscriptionScheduler(
                command_queue,
                interval=float(self._settings.subscription_poll_interval),
                publish_callback=self.publish_once,
            )
        self._cache = _AccountCache()
        self._ib_client: IBAsyncClient | None = None
        self._refresh_lock = asyncio.Lock()
        self._subscription_lock = asyncio.Lock()
        self._subscription_count = 0
        self._publisher_task: asyncio.Task[None] | None = None
        self._publisher_stop = asyncio.Event()
        self._latest_pnl: dict[str, float] = {}
        self._market_data_manager: AccountMarketDataManager | None = None

        prefix = settings.redis_channel_prefix or ""
        self._account_channel = f"{prefix}{settings.redis_account_channel}"
        self._positions_channel = f"{prefix}{settings.redis_positions_channel}"
        self._price_normalizer = PriceNormalizer(
            rules=settings.price_normalization_rules
        )

    @property
    def active_subscriptions(self) -> int:
        return self._subscription_count

    @property
    def is_publishing(self) -> bool:
        if self._scheduler is not None:
            return self._scheduler.is_running
        return self._publisher_task is not None and not self._publisher_task.done()

    @staticmethod
    def _normalise_symbol(symbol: str | None) -> str | None:
        if symbol is None:
            return None
        text = str(symbol).strip()
        return text or None

    def configure_market_data(
        self,
        *,
        bootstrapper: MarketDataSubscriptionBootstrapper | None,
        pubsub: PubSubChannel | None,
        channel_prefix: str | None,
        ticker_channel: str | None,
        subscription_owner: str | None,
        throttles: Mapping[str, float | None] | None,
    ) -> None:
        prefix = (channel_prefix or "").strip()
        channel = (ticker_channel or "").strip()
        pattern: str | None = None
        if channel:
            base = f"{prefix}{channel}"
            if any(token in channel for token in ("*", "?")):
                pattern = base
            else:
                separator = "" if base.endswith("-") else "-"
                pattern = f"{base}{separator}*"
        owner = (subscription_owner or self._settings.market_data_subscription_owner).strip()
        throttle_map: dict[str, float | None] = {}
        for key, value in (throttles or {}).items():
            if value is None:
                throttle_map[str(key)] = None
            else:
                throttle_map[str(key)] = float(value)
        manager_pubsub = pubsub or self._pubsub
        self._market_data_manager = AccountMarketDataManager(
            bootstrapper=bootstrapper,
            pubsub=manager_pubsub,
            ticker_pattern=pattern,
            owner_id=owner or self._settings.market_data_subscription_owner,
            throttles=throttle_map,
            normalizer=self._price_normalizer,
        )

    async def startup(self) -> None:
        manager = self._market_data_manager
        if manager is not None:
            await manager.start()
        if not self._settings.publish_on_startup:
            return

        if self._ib_factory is None:
            LOGGER.warning(
                "Skipping initial account refresh because IB client factory is not configured"
            )
            return

        try:
            account, positions = await self.refresh()
        except AccountServiceError:
            LOGGER.exception("Initial account refresh failed during startup")
        else:
            await self._publish(account, positions)

    async def shutdown(self) -> None:
        manager = self._market_data_manager
        if manager is not None:
            await manager.stop()
        await self._stop_publisher()
        client = self._ib_client
        self._ib_client = None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to disconnect IB client during shutdown")

    async def get_account_snapshot(
        self, *, refresh: bool = False
    ) -> AccountSnapshot:
        if refresh:
            account, _ = await self.refresh()
            return account
        account, positions = await self._cache.get()
        if account is None:
            account, positions = await self.refresh()
        return account

    async def get_positions_snapshot(
        self, *, refresh: bool = False
    ) -> tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]:
        if refresh:
            return await self.refresh()
        account, positions = await self._cache.get()
        if account is None:
            return await self.refresh()
        return account, positions

    async def refresh(
        self,
    ) -> tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]:
        client = await self._ensure_ib_client()
        pnl_snapshot: dict[str, float | None] | None = None
        async with self._refresh_lock:
            try:
                summary = await client.get_account_summary()
                account_id = next(
                    (item.account for item in summary if item.account),
                    None,
                )
                if account_id:
                    try:
                        pnl_snapshot = await client.get_account_pnl(account_id)
                    except Exception:  # pragma: no cover - runtime errors
                        LOGGER.exception("Failed to retrieve live PnL snapshot")
                positions = await client.get_positions()
            except Exception as exc:  # pragma: no cover - network/runtime errors
                raise AccountDataUnavailable("Failed to retrieve account data") from exc

        pnl_metrics: dict[str, float] = {}
        if pnl_snapshot is not None:
            updates: dict[str, float] = {}
            for key in ("RealizedPnL", "UnrealizedPnL"):
                value = pnl_snapshot.get(key) if pnl_snapshot else None
                if value is not None:
                    numeric = float(value)
                    pnl_metrics[key] = numeric
                    updates[key] = numeric
            if updates:
                self._latest_pnl.update(updates)
            elif self._latest_pnl:
                pnl_metrics.update(self._latest_pnl)
        elif self._latest_pnl:
            pnl_metrics.update(self._latest_pnl)

        account_snapshot = AccountSnapshot.from_summary(summary)
        if pnl_metrics:
            account_snapshot.metrics.update(pnl_metrics)
        position_list = [
            PositionSnapshot.from_ib(
                item,
                context=self._price_normalizer.resolve(item.symbol, item.sec_type),
            )
            for item in positions
        ]
        position_snapshots = tuple(position_list)
        manager = self._market_data_manager
        if manager is not None:
            await manager.sync_positions(position_snapshots)
            manager.annotate_positions(position_snapshots)
        await self._cache.update(account_snapshot, position_snapshots)
        return account_snapshot, position_snapshots

    async def subscribe(self) -> dict[str, Any]:
        account, positions = await self.get_positions_snapshot(refresh=False)
        scheduler_to_start: _SubscriptionScheduler | None = None
        async with self._subscription_lock:
            self._subscription_count += 1
            if self._scheduler is not None:
                if not self._scheduler.is_running:
                    scheduler_to_start = self._scheduler
            elif self._publisher_task is None:
                self._publisher_stop.clear()
                self._publisher_task = asyncio.create_task(self._publisher_loop())
        if scheduler_to_start is not None:
            await scheduler_to_start.start()
        await self._queue_event("subscribe")
        await self._publish(account, positions)
        status = "subscribed"
        if self._redis_manager is not None and self._pubsub is None:
            status = "degraded"
        return {
            "status": status,
            "subscriptions": self._subscription_count,
        }

    async def unsubscribe(self) -> dict[str, Any]:
        scheduler_to_stop: _SubscriptionScheduler | None = None
        stop_loop = False
        async with self._subscription_lock:
            if self._subscription_count > 0:
                self._subscription_count -= 1
            remaining = self._subscription_count
            should_stop = remaining == 0
            if should_stop:
                if self._scheduler is not None:
                    scheduler_to_stop = self._scheduler
                else:
                    stop_loop = True
        await self._queue_event("unsubscribe")
        if scheduler_to_stop is not None:
            await scheduler_to_stop.stop()
        elif stop_loop:
            await self._stop_publisher()
        return {
            "status": "unsubscribed",
            "subscriptions": remaining,
        }

    async def publish_once(self) -> None:
        account, positions = await self.refresh()
        await self._publish(account, positions)

    async def _publisher_loop(self) -> None:
        interval = max(0.1, float(self._settings.subscription_poll_interval))
        try:
            while not self._publisher_stop.is_set():
                try:
                    account, positions = await self.refresh()
                    await self._publish(account, positions)
                except AccountServiceError:
                    LOGGER.warning("Account refresh failed during publish loop", exc_info=True)
                except Exception:  # pragma: no cover - defensive logging
                    LOGGER.exception("Unexpected error in account publish loop")
                try:
                    await asyncio.wait_for(
                        self._publisher_stop.wait(), timeout=interval
                    )
                except asyncio.TimeoutError:
                    continue
        finally:
            self._publisher_stop.clear()

    async def _publish(
        self,
        account: AccountSnapshot,
        positions: Sequence[PositionSnapshot],
    ) -> None:
        if self._pubsub is None:
            return
        manager = self._market_data_manager
        if manager is not None:
            manager.annotate_positions(positions)
        payload = account.to_dict()
        if not await self._publish_with_timeout(self._account_channel, payload):
            return
        positions_payload = {
            "account": account.account,
            "updated_at": account.updated_at.isoformat(),
            "positions": [position.to_dict() for position in positions],
        }
        await self._publish_with_timeout(self._positions_channel, positions_payload)

    async def _publish_with_timeout(
        self, channel: str, payload: Mapping[str, Any]
    ) -> bool:
        pubsub = self._pubsub
        if pubsub is None:
            return False
        try:
            await asyncio.wait_for(
                pubsub.publish(channel, payload), timeout=_REDIS_PUBLISH_TIMEOUT
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            LOGGER.warning(
                "Redis publish timed out on channel %s: %s - disabling pubsub",
                channel,
                exc,
            )
            self._pubsub = None
            manager = self._market_data_manager
            if manager is not None:
                manager.mark_pubsub_unavailable()
            return False
        except _REDIS_FAILURE_EXCEPTIONS as exc:
            LOGGER.warning(
                "Redis publish failed on channel %s: %s - disabling pubsub",
                channel,
                exc,
                exc_info=True,
            )
            self._pubsub = None
            manager = self._market_data_manager
            if manager is not None:
                manager.mark_pubsub_unavailable()
            return False
        return True

    async def _stop_publisher(self) -> None:
        scheduler = self._scheduler
        if scheduler is not None and scheduler.is_running:
            await scheduler.stop()

        task = None
        async with self._subscription_lock:
            if self._publisher_task is not None:
                task = self._publisher_task
                self._publisher_task = None
                self._publisher_stop.set()
        if task is not None:
            try:
                await task
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Publisher task failed during shutdown")
        self._publisher_stop.clear()

    async def _queue_event(self, action: str, payload: Mapping[str, Any] | None = None) -> None:
        queue = self._event_queue
        if queue is None:
            return
        data: dict[str, Any] = {
            "action": action,
            "timestamp": _now().isoformat(),
        }
        if payload:
            data.update(payload)
        try:
            await queue.enqueue(data)
        except Exception:  # pragma: no cover - queue backpressure
            LOGGER.exception("Failed to enqueue account command %s", action)

    async def _ensure_ib_client(self) -> IBAsyncClient:
        if self._ib_client is None:
            if self._ib_factory is None:
                raise AccountDataUnavailable("IB client factory is not configured")
            client = self._ib_factory()
            if client is None:
                raise AccountDataUnavailable("IB client factory returned None")
            LOGGER.debug(
                "Created IBAsyncClient using factory: settings_host=%s settings_port=%s",
                getattr(getattr(client, "_settings", None), "host", None),
                getattr(getattr(client, "_settings", None), "port", None),
            )
            self._ib_client = client
        return self._ib_client

