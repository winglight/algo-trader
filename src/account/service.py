"""Core account service domain logic and subscription management."""

from __future__ import annotations

from ati_shared_sdk.common.options.classification import is_contract_position, requires_contract_accounting

import asyncio
from contextlib import suppress
import json
import logging
import math
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

try:  # pragma: no cover - optional redis dependency
    from redis import exceptions as redis_exceptions
except Exception:  # pragma: no cover - executed when redis is unavailable
    redis_exceptions = None  # type: ignore[assignment]

from ati_shared_sdk.common.market_data.bootstrap import MarketDataSubscriptionBootstrapper
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from ati_shared_sdk.common.pricing_defaults import (
    resolve_index_future_point_value,
    resolve_crypto_future_multiplier,
    extract_index_future_root,
)
from ati_shared_sdk.common.broker import (
    AccountSummaryItem,
    BrokerClientSupervisor,
    BrokerRunnerClient,
    PositionItem,
)
from ati_shared_sdk.common.market_data.pricing import PriceNormalizationContext, PriceNormalizer
from ati_shared_sdk.queue_manager.queue import QueueMessage, TaskQueue
from ati_shared_sdk.queue_manager.worker import QueueWorker
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from .config import AccountServiceSettings

LOGGER = logging.getLogger(__name__)

_REDIS_PUBLISH_TIMEOUT = 1.0
_ACCOUNT_UPDATE_PUBLISH_DEBOUNCE_SECONDS = 0.25
_FILL_REFRESH_ATTEMPTS = 3
_FILL_REFRESH_RETRY_DELAY_SECONDS = 0.5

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


def _serialise_metadata(metadata: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not metadata:
        return None
    payload: dict[str, Any] = {}
    for key, value in metadata.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            payload[key] = value
            continue
        try:
            payload[key] = str(value)
        except Exception:
            continue
    return payload or None


def _clone_mapping(value: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if value is None:
        return None
    try:
        return dict(value)
    except Exception:
        return None


def _clone_subscriber_list(
    value: Sequence[Mapping[str, Any]] | None,
) -> tuple[Mapping[str, Any], ...]:
    if not value:
        return tuple()
    cloned: list[Mapping[str, Any]] = []
    for entry in value:
        if isinstance(entry, Mapping):
            try:
                cloned.append(dict(entry))
            except Exception:
                continue
    return tuple(cloned)


@dataclass(slots=True)
class _MarketDataSubscriptionRecord:
    """Lightweight snapshot of the account service market data request state."""

    symbol: str
    subscription_id: str | None
    owner_id: str | None
    streams: tuple[str, ...]
    metadata: Mapping[str, Any] | None
    requested_at: datetime
    symbol_state: Mapping[str, Any] | None = None
    subscribers: tuple[Mapping[str, Any], ...] = tuple()
    dom_subscribers: tuple[Mapping[str, Any], ...] = tuple()
    ticker_subscribers: tuple[Mapping[str, Any], ...] = tuple()
    latest_price_subscribers: tuple[Mapping[str, Any], ...] = tuple()
    bar_subscribers: tuple[Mapping[str, Any], ...] = tuple()

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "symbol": self.symbol,
            "subscription_id": self.subscription_id,
            "owner_id": self.owner_id,
            "streams": list(self.streams),
            "metadata": _serialise_metadata(self.metadata),
            "requested_at": self.requested_at.isoformat(),
            "source": "account-service",
        }
        if self.symbol_state is not None:
            payload["symbol_state"] = dict(self.symbol_state)
        if self.subscribers:
            payload["subscribers"] = [dict(item) for item in self.subscribers]
        if self.dom_subscribers:
            payload["dom_subscribers"] = [dict(item) for item in self.dom_subscribers]
        if self.ticker_subscribers:
            payload["ticker_subscribers"] = [
                dict(item) for item in self.ticker_subscribers
            ]
        if self.latest_price_subscribers:
            payload["latest_price_subscribers"] = [
                dict(item) for item in self.latest_price_subscribers
            ]
        if self.bar_subscribers:
            payload["bar_subscribers"] = [dict(item) for item in self.bar_subscribers]
        return payload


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


def _is_usable_price(value: float | None) -> bool:
    if value is None:
        return False
    return math.isfinite(value) and value > 0.0


def _coerce_str(value: Any) -> str | None:
    if value is None:
        return None
    try:
        text = str(value).strip()
    except Exception:
        return None
    return text or None


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    try:
        text = str(value).strip()
    except Exception:
        return None
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _market_price_source_timestamp(payload: Mapping[str, Any]) -> datetime | None:
    """Return the timestamp that proves when this price existed in the market.

    A latest-price bar can be replayed after a subscription restart.  Its
    ``observed_at`` then describes the replay transport, while ``timestamp``
    still describes the (possibly old) bar.  Preserve the latter so downstream
    risk freshness checks cannot accept a replayed quote as live.
    """

    price_source = str(
        payload.get("price_source")
        or payload.get("priceSource")
        or payload.get("latest_price_source")
        or payload.get("latestPriceSource")
        or ""
    ).strip().lower()
    is_bar_close = (
        _coerce_bool(payload.get("is_bar_close") or payload.get("isBarClose"))
        is True
        or price_source.startswith("bar_close")
    )
    source_timestamp = _coerce_datetime(payload.get("timestamp"))
    if is_bar_close and source_timestamp is not None:
        return source_timestamp
    return _coerce_datetime(
        payload.get("observed_at")
        or payload.get("updated_at")
        or payload.get("timestamp")
    )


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
        account = next((item.account for item in items if item.account), "")
        currency = None
        fields: dict[str, dict[str, str | None]] = {}
        metrics: dict[str, float] = {}

        for item in items:
            # The legacy account API returns one snapshot. A multi-account
            # adapter may return several accounts in one broker response; do
            # not merge identically named balance fields across those accounts.
            if account and item.account and item.account != account:
                continue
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


def _account_snapshots_from_summary(
    items: Sequence[AccountSummaryItem],
) -> list[AccountSnapshot]:
    grouped: dict[str, list[AccountSummaryItem]] = {}
    for item in items:
        account = str(item.account or "").strip()
        if not account:
            continue
        grouped.setdefault(account, []).append(item)
    return [AccountSnapshot.from_summary(group) for group in grouped.values()]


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
    local_symbol: str | None = None
    primary_exchange: str | None = None
    trading_class: str | None = None
    market_price: float | None = None
    mark_price: float | None = None
    market_price_updated_at: datetime | None = None
    unrealized_pnl: float | None = None
    loss_started_at: datetime | None = None
    loss_duration: float = 0.0
    updated_at: datetime | None = None

    @classmethod
    def from_ib(
        cls,
        item: PositionItem,
        *,
        context: PriceNormalizationContext | None = None,
        updated_at: datetime | None = None,
    ) -> "PositionSnapshot":
        ctx = context or PriceNormalizationContext(scale=1.0, source="default")
        if requires_contract_accounting(item.sec_type):
            ctx = PriceNormalizationContext(scale=1.0, source="raw_cost_unit_unknown")
        raw_cost = float(getattr(item, "avg_cost", 0.0) or 0.0)
        normalized_cost = ctx.apply(raw_cost)
        effective_scale = float(ctx.scale)
        effective_source = str(ctx.source)
        if normalized_cost is None:
            normalized_cost = raw_cost
        # Guard against invalid scaling producing zero/negative cost for index futures
        try:
            sec_key = (item.sec_type or "").upper()
        except Exception:
            sec_key = ""
        if (normalized_cost <= 0.0 and raw_cost > 0.0) and sec_key == "FUT":
            point_value = resolve_index_future_point_value(item.symbol)
            if point_value and point_value > 0.0:
                normalized_cost = raw_cost / point_value
                effective_scale = 1.0 / point_value
                effective_source = f"rule.FUT:{extract_index_future_root(item.symbol) or item.symbol}"
        return cls(
            account=item.account,
            contract_id=item.contract_id,
            symbol=item.symbol,
            sec_type=item.sec_type,
            exchange=item.exchange,
            currency=item.currency,
            position=float(item.position),
            avg_cost=float(normalized_cost),
            price_scale=float(effective_scale),
            price_scale_source=str(effective_source),
            local_symbol=item.local_symbol,
            primary_exchange=item.primary_exchange,
            trading_class=item.trading_class,
            updated_at=updated_at,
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
            "local_symbol": self.local_symbol,
            "localSymbol": self.local_symbol,
            "primary_exchange": self.primary_exchange,
            "primaryExchange": self.primary_exchange,
            "trading_class": self.trading_class,
            "tradingClass": self.trading_class,
            "market_price": self.market_price,
            "marketPrice": self.market_price,
            "mark_price": self.mark_price,
            "markPrice": self.mark_price,
            "market_price_updated_at": self.market_price_updated_at.isoformat()
            if self.market_price_updated_at
            else None,
            "marketPriceUpdatedAt": self.market_price_updated_at.isoformat()
            if self.market_price_updated_at
            else None,
            "unrealized_pnl": self.unrealized_pnl,
            "loss_started_at": self.loss_started_at.isoformat()
            if self.loss_started_at
            else None,
            "loss_duration": self.loss_duration,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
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


@dataclass(slots=True)
class _PositionLossState:
    """Track the duration of continuous unrealized losses for a position."""

    negative_since: datetime | None = None


class _SubscriptionScheduler:
    """Coordinate periodic publish tasks using the queue worker abstraction."""

    def __init__(
        self,
        queue: TaskQueue,
        *,
        interval: float,
        publish_callback: Callable[[], Awaitable[None]],
        runtime_changed: Callable[[], None] | None = None,
    ) -> None:
        self._queue = queue
        self._publish = publish_callback
        self._runtime_changed = runtime_changed
        self._worker = QueueWorker(queue, self._handle_message, poll_interval=0.1)
        self._running = False
        self._stop_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_healthy(self) -> bool:
        loop_task = self._loop_task
        return self._running and loop_task is not None and not loop_task.done()

    async def start(self) -> None:
        restart_worker = False
        async with self._lock:
            if self._running:
                loop_task = self._loop_task
                if loop_task is not None and not loop_task.done():
                    return
                restart_worker = True
                self._running = False
                self._loop_task = None
                self._stop_event.clear()
        if restart_worker:
            await self._worker.stop()
        async with self._lock:
            if self._running:
                loop_task = self._loop_task
                if loop_task is not None and not loop_task.done():
                    return
            self._running = True
            self._stop_event.clear()
            await self._worker.start()
            self._loop_task = asyncio.create_task(
                self._run_loop(),
                name="account-subscription-scheduler",
            )
            self._loop_task.add_done_callback(self._on_loop_task_done)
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
        await self._stop_event.wait()

    def _on_loop_task_done(self, task: asyncio.Task[None]) -> None:
        if self._running and not self._stop_event.is_set() and self._runtime_changed is not None:
            self._runtime_changed()
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            LOGGER.warning("Account subscription scheduler loop exited unexpectedly")
            return
        LOGGER.warning(
            "Account subscription scheduler loop crashed: %s",
            exc,
            exc_info=exc,
        )

    async def _handle_message(self, message: QueueMessage) -> None:
        payload = message.payload
        action = payload.get("action")
        if action == "publish":
            try:
                await self._publish()
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.warning('Account capture awaits an actual source, reconnect or explicit request', exc_info=True)
        else:
            LOGGER.debug("Ignoring scheduler message: %s", payload)


class AccountDataService:
    """Coordinates account state retrieval, caching, and publishing."""

    def __init__(
        self,
        settings: AccountServiceSettings,
        *,
        ib_client_factory: Callable[[], BrokerRunnerClient] | None,
        redis_manager: RedisClientManager | None = None,
        command_queue: TaskQueue | None = None,
        ib_client_supervisor: BrokerClientSupervisor | None = None,
    ) -> None:
        self._settings = settings
        self._ib_factory = ib_client_factory
        self._redis_manager = redis_manager
        self._pubsub = PubSubChannel(redis_manager) if redis_manager else None
        self._event_queue: TaskQueue | None = command_queue
        self._scheduler: _SubscriptionScheduler | None = None
        if command_queue is not None:
            self._scheduler = _SubscriptionScheduler(
                command_queue,
                interval=float(self._settings.subscription_poll_interval),
                publish_callback=self.publish_once,
                runtime_changed=self._notify_autonomous_runtime,
            )
        self._cache = _AccountCache()
        self._primary_account_id: str | None = None
        self._account_snapshots_by_id: dict[str, AccountSnapshot] = {}
        self._positions_by_account: dict[str, tuple[PositionSnapshot, ...]] = {}
        self._account_update_pending_accounts: set[str] = set()
        self._ib_client: BrokerRunnerClient | None = None
        self._ib_supervisor = ib_client_supervisor
        self._resubscription_registered = False
        self._refresh_lock = asyncio.Lock()
        self._subscription_lock = asyncio.Lock()
        self._subscription_clients: set[str] = set()
        self._publisher_task: asyncio.Task[None] | None = None
        self._subscribe_refresh_task: asyncio.Task[None] | None = None
        self._ib_startup_task: asyncio.Task[None] | None = None
        self._publisher_stop = asyncio.Event()
        self._orders_fill_listener_task: asyncio.Task[None] | None = None
        self._orders_fill_listener_supported = True
        self._orders_fill_reconnect_timer = None
        self._orders_fill_refresh_task: asyncio.Task[None] | None = None
        self._account_update_publish_task: asyncio.Task[None] | None = None
        self._account_update_publish_event = asyncio.Event()
        self._account_update_publish_pending = False
        self._latest_pnl: dict[str, float] = {}
        self._latest_prices: dict[str, float] = {}
        self._latest_price_updated_at: dict[str, float] = {}
        self._latest_price_wallclock_updated_at: dict[str, datetime] = {}
        self._positions_by_symbol: dict[str, tuple[PositionSnapshot, ...]] = {}
        self._loss_tracker: dict[
            tuple[str, int | None, str | None, str | None], _PositionLossState
        ] = {}
        self._price_state_lock = asyncio.Lock()
        self._price_listener_lock = asyncio.Lock()
        self._price_listener_tasks: dict[str, asyncio.Task[None]] = {}
        self._price_listener_disabled = False
        self._last_refresh_warning: str | None = None
        self._market_data_sync_lock = asyncio.Lock()
        self._market_data_helper: MarketDataSubscriptionBootstrapper | None = None
        self._market_data_owner_id: str | None = None
        self._market_data_subscriptions: dict[str, _MarketDataSubscriptionRecord] = {}
        self._market_data_failure_state: dict[str, tuple[int, float]] = {}
        self._market_data_retry_tasks: dict[str, asyncio.Task[None]] = {}
        self._market_data_stale_recovery_at: dict[str, float] = {}
        self._market_data_resync_task: asyncio.Task[None] | None = None
        self._market_data_resync_stop = asyncio.Event()
        self._autonomous_watchdog_task: asyncio.Task[None] | None = None
        self._autonomous_watchdog_stop = asyncio.Event()
        self._autonomous_runtime_changed = asyncio.Event()
        self._closing = False
        self._last_ticker_publish_at: float = 0.0
        self._ticker_publish_lock = asyncio.Lock()
        self._last_publish_signatures: dict[str, str] = {}

        prefix = settings.redis_channel_prefix or ""
        self._account_channel = f"{prefix}{settings.redis_account_channel}"
        self._positions_channel = f"{prefix}{settings.redis_positions_channel}"
        self._position_prices_channel = (
            f"{prefix}{settings.redis_position_prices_channel}"
        )
        orders_prefix = (
            settings.orders_channel_prefix
            if settings.orders_channel_prefix is not None
            else prefix
        )
        self._orders_fill_channel = f"{orders_prefix or ''}{settings.orders_fill_channel}"
        latest_price_prefix = (
            settings.market_data_channel_prefix
            if settings.market_data_channel_prefix is not None
            else prefix
        )
        latest_price_channel = (
            settings.market_data_latest_price_channel or "market.price.latest"
        )
        self._latest_price_channel_prefix = (
            f"{latest_price_prefix or ''}{latest_price_channel}"
        )
        self._price_normalizer = PriceNormalizer(
            rules=settings.price_normalization_rules
        )

    @property
    def active_subscriptions(self) -> int:
        return len(self._subscription_clients)

    @property
    def is_publishing(self) -> bool:
        if self._scheduler is not None:
            return self._scheduler.is_running
        return self._publisher_task is not None and not self._publisher_task.done()

    def configure_market_data_helper(
        self,
        helper: MarketDataSubscriptionBootstrapper | None,
        *,
        owner_id: str | None = None,
        channel_prefix: str | None = None,
        latest_price_channel: str | None = None,
    ) -> None:
        """Configure the bootstrapper used to ensure market data streams."""

        self._market_data_helper = helper
        self._market_data_owner_id = owner_id.strip() if isinstance(owner_id, str) and owner_id.strip() else "account-service"

        prefix = channel_prefix.strip() if isinstance(channel_prefix, str) else None
        channel_value = (
            latest_price_channel.strip()
            if isinstance(latest_price_channel, str)
            else None
        )
        if channel_value:
            if prefix:
                if channel_value.startswith(prefix):
                    self._latest_price_channel_prefix = channel_value
                else:
                    self._latest_price_channel_prefix = f"{prefix}{channel_value}"
            else:
                self._latest_price_channel_prefix = channel_value
        elif prefix:
            base_channel = (
                self._settings.market_data_latest_price_channel
                or "market.price.latest"
            )
            if base_channel.startswith(prefix):
                self._latest_price_channel_prefix = base_channel
            else:
                self._latest_price_channel_prefix = f"{prefix}{base_channel}"

        if helper is None or self._market_data_owner_id is None:
            self._market_data_subscriptions.clear()
            return

    @staticmethod
    def _normalise_symbol(symbol: str | None) -> str | None:
        if symbol is None:
            return None
        text = str(symbol).strip()
        return text.upper() or None

    @staticmethod
    def _normalise_local_symbol(value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return "".join(text.split()).upper()

    @staticmethod
    def _coerce_contract_id(value: object) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _price_cache_key(
        self,
        symbol: str | None,
        *,
        contract_id: int | None = None,
        local_symbol: str | None = None,
    ) -> str | None:
        if contract_id is not None:
            return f"conid:{int(contract_id)}"
        normalized_local = self._normalise_local_symbol(local_symbol)
        if normalized_local:
            return f"local:{normalized_local}"
        symbol_key = self._normalise_symbol(symbol)
        if symbol_key is None:
            return None
        return f"symbol:{symbol_key}"

    def _price_cache_keys_for_snapshot(self, snapshot: PositionSnapshot) -> tuple[str, ...]:
        if requires_contract_accounting(snapshot.sec_type):
            return ()
        keys: list[str] = []
        exact_key = self._price_cache_key(
            snapshot.symbol,
            contract_id=snapshot.contract_id,
            local_symbol=snapshot.local_symbol,
        )
        if exact_key is not None:
            keys.append(exact_key)
        if snapshot.contract_id is None and not snapshot.local_symbol:
            symbol_key = self._price_cache_key(snapshot.symbol)
            if symbol_key is not None and symbol_key not in keys:
                keys.append(symbol_key)
        return tuple(keys)

    def _price_payload_matches_position(
        self,
        payload: Mapping[str, Any],
        snapshot: PositionSnapshot,
        *,
        allow_symbol_fallback: bool = False,
    ) -> bool:
        if requires_contract_accounting(snapshot.sec_type):
            return False
        payload_contract_id = self._coerce_contract_id(
            payload.get("contract_id")
            or payload.get("contractId")
            or payload.get("con_id")
            or payload.get("conId")
        )
        if payload_contract_id is not None:
            return (
                snapshot.contract_id is not None
                and int(payload_contract_id) == int(snapshot.contract_id)
            )
        payload_local_symbol = self._normalise_local_symbol(
            payload.get("local_symbol")
            or payload.get("localSymbol")
            or payload.get("ib_local_symbol")
            or payload.get("ibLocalSymbol")
        )
        snapshot_local_symbol = self._normalise_local_symbol(snapshot.local_symbol)
        if payload_local_symbol:
            return bool(snapshot_local_symbol and payload_local_symbol == snapshot_local_symbol)
        if (snapshot.contract_id is not None or snapshot_local_symbol) and not allow_symbol_fallback:
            return False
        payload_symbol = self._normalise_symbol(_coerce_str(payload.get("symbol")) or None)
        snapshot_symbol = self._normalise_symbol(snapshot.symbol)
        return bool(payload_symbol and snapshot_symbol and payload_symbol == snapshot_symbol)

    @staticmethod
    def _position_snapshot_identity(
        snapshot: PositionSnapshot,
    ) -> tuple[str, int | None, str | None, str | None, str | None, str | None]:
        return (
            str(snapshot.account or "").strip().upper(),
            snapshot.contract_id,
            str(snapshot.symbol or "").strip().upper() or None,
            str(snapshot.sec_type or "").strip().upper() or None,
            str(snapshot.exchange or "").strip().upper() or None,
            str(snapshot.currency or "").strip().upper() or None,
        )

    @staticmethod
    def _is_flat_position(snapshot: PositionSnapshot) -> bool:
        return math.isfinite(snapshot.position) and abs(float(snapshot.position)) <= 1e-9

    def _should_preserve_flat_position(
        self,
        snapshot: PositionSnapshot,
        *,
        reference_time: datetime,
    ) -> bool:
        if not self._is_flat_position(snapshot):
            return False
        updated_at = snapshot.updated_at
        if updated_at is None:
            return False
        return updated_at.astimezone(timezone.utc).date() == reference_time.astimezone(
            timezone.utc
        ).date()

    async def _merge_preserved_flat_positions(
        self,
        positions: Sequence[PositionSnapshot],
        *,
        reference_time: datetime,
    ) -> list[PositionSnapshot]:
        incoming = list(positions)
        _cached_account, cached_positions = await self._cache.get()
        if not cached_positions:
            return incoming

        incoming_keys = {
            self._position_snapshot_identity(snapshot) for snapshot in incoming
        }
        merged = list(incoming)
        for cached_snapshot in cached_positions:
            if not self._should_preserve_flat_position(
                cached_snapshot, reference_time=reference_time
            ):
                continue
            identity = self._position_snapshot_identity(cached_snapshot)
            if identity in incoming_keys:
                continue
            merged.append(replace(cached_snapshot))
            incoming_keys.add(identity)
        return merged

    def _position_loss_key(
        self, snapshot: PositionSnapshot
    ) -> tuple[str, int | None, str | None, str | None] | None:
        symbol_key = self._normalise_symbol(snapshot.symbol)
        if snapshot.contract_id is None and symbol_key is None:
            return None
        return (
            snapshot.account,
            snapshot.contract_id,
            symbol_key,
            snapshot.sec_type,
        )

    def _update_position_metrics(
        self, snapshot: PositionSnapshot, *, timestamp: datetime | None = None
    ) -> None:
        if requires_contract_accounting(snapshot.sec_type):
            # Legacy avg_cost has no declared option unit. The independent
            # account evidence projection owns contract valuation and PnL.
            snapshot.unrealized_pnl = None
            snapshot.loss_started_at = None
            snapshot.loss_duration = 0.0
            return
        key = self._position_loss_key(snapshot)
        state = self._loss_tracker.get(key) if key is not None else None
        now = timestamp or _now()
        position = float(snapshot.position)
        price = (
            snapshot.mark_price
            if snapshot.mark_price is not None
            else snapshot.market_price
        )

        if abs(position) < 1e-9:
            snapshot.unrealized_pnl = 0.0
            snapshot.loss_duration = 0.0
            snapshot.loss_started_at = None
            if state is not None:
                state.negative_since = None
            return

        if price is None:
            snapshot.unrealized_pnl = None
            negative_since = state.negative_since if state is not None else None
            snapshot.loss_started_at = negative_since
            if negative_since is not None:
                snapshot.loss_duration = max(
                    (now - negative_since).total_seconds(),
                    0.0,
                )
            else:
                snapshot.loss_duration = 0.0
            return

        multiplier = 1.0
        if snapshot.sec_type and snapshot.sec_type.upper() in {"FUT", "FOP"}:
            # Prefer known index future point values, then crypto futures multipliers,
            # finally fall back to the inverse of price_scale.
            multiplier = resolve_index_future_point_value(snapshot.symbol)
            if multiplier is None:
                multiplier = resolve_crypto_future_multiplier(snapshot.symbol)
            if multiplier is None:
                scale = float(snapshot.price_scale)
                multiplier = (1.0 / scale) if scale > 0 else 1.0

        pnl = (price - snapshot.avg_cost) * position * multiplier
        snapshot.unrealized_pnl = pnl
        if key is not None:
            state = self._loss_tracker.setdefault(
                key, state or _PositionLossState()
            )

        if pnl < 0:
            if state is not None and state.negative_since is None:
                state.negative_since = now
            negative_since = state.negative_since if state is not None else now
            snapshot.loss_started_at = negative_since
            if negative_since is not None:
                snapshot.loss_duration = max(
                    (now - negative_since).total_seconds(),
                    0.0,
                )
            else:
                snapshot.loss_duration = 0.0
        else:
            snapshot.loss_started_at = None
            snapshot.loss_duration = 0.0
            if state is not None:
                state.negative_since = None

    def _update_refresh_warning(self, warning: str | None) -> None:
        self._last_refresh_warning = warning

    def pop_refresh_warning(self) -> str | None:
        warning = self._last_refresh_warning
        self._last_refresh_warning = None
        return warning

    async def _refresh_with_timeout(
        self,
    ) -> tuple[AccountSnapshot, tuple[PositionSnapshot, ...]] | None:
        timeout = max(0.1, float(self._settings.snapshot_timeout))
        try:
            result = await asyncio.wait_for(self.refresh(), timeout=timeout)
        except asyncio.TimeoutError:
            warning = f"Timed out refreshing account snapshot after {timeout:.2f}s"
            LOGGER.warning(warning)
            self._update_refresh_warning(warning)
            return None
        except AccountDataUnavailable as exc:
            warning = str(exc) or "Account data unavailable"
            LOGGER.warning("Account refresh failed: %s", warning)
            self._update_refresh_warning(warning)
            raise
        except Exception as exc:  # pragma: no cover - defensive logging
            warning = f"Unexpected error refreshing account snapshot: {exc}"
            LOGGER.exception("Unexpected error during account refresh")
            self._update_refresh_warning(warning)
            return None

        self._update_refresh_warning(None)
        return result

    async def startup(self) -> None:
        self._closing = False
        self._start_autonomous_watchdog()
        await self._ensure_autonomous_runtime(reason="startup")
        # Let the non-blocking broker warmup task enter its first attempt so
        # startup health accurately reflects that recovery has begun.
        await asyncio.sleep(0)
        supervisor = self._ib_supervisor
        if supervisor is not None:
            if not self._resubscription_registered:
                supervisor.add_resub_task(self._republish_after_reconnect)
                self._resubscription_registered = True
            self._ensure_ib_startup_task()
            return

        if self._ib_factory is None:
            if self._settings.publish_on_startup:
                LOGGER.warning(
                    "Skipping initial account refresh because broker runner client factory is not configured"
                )
            return
        self._ensure_ib_startup_task()

    async def shutdown(self) -> None:
        self._closing = True
        await self._stop_autonomous_watchdog()
        await self._stop_market_data_resync_loop()
        await self._sync_market_data_subscriptions({})
        await self._stop_market_subscription_retries()
        await self._stop_price_listeners()
        await self._stop_orders_fill_listener()
        account_update_publish_task = self._account_update_publish_task
        self._account_update_publish_task = None
        if account_update_publish_task is not None:
            account_update_publish_task.cancel()
            with suppress(asyncio.CancelledError):
                await account_update_publish_task
        await self._stop_publisher()
        subscribe_refresh_task = self._subscribe_refresh_task
        self._subscribe_refresh_task = None
        if subscribe_refresh_task is not None and not subscribe_refresh_task.done():
            subscribe_refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await subscribe_refresh_task
        startup_task = self._ib_startup_task
        self._ib_startup_task = None
        if startup_task is not None and not startup_task.done():
            startup_task.cancel()
            with suppress(asyncio.CancelledError):
                await startup_task
        supervisor = self._ib_supervisor
        client = self._ib_client
        self._ib_client = None
        if supervisor is not None:
            try:
                await supervisor.stop()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to stop broker runner client supervisor during shutdown")
        elif client is not None:
            try:
                setter = getattr(client, "set_position_update_handler", None)
                if callable(setter):
                    setter(None)
                await client.disconnect()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to disconnect broker runner client during shutdown")

    def _ensure_ib_startup_task(self) -> None:
        task = self._ib_startup_task
        if task is not None and not task.done():
            return
        self._ib_startup_task = asyncio.create_task(
            self._warmup_ib_startup(),
            name="account.ib_startup",
        )

    async def _warmup_ib_startup(self) -> None:
        try:
            ib_connected = await self._try_connect_ib()
            if not ib_connected:
                if self._settings.ib_connection_required and not self._settings.allow_degraded_mode:
                    LOGGER.error("Failed to connect to broker runner and broker connection is required")
                else:
                    LOGGER.warning("Failed to connect to broker runner but continuing in degraded mode")
                return
            client = self._ib_client
            if client is not None:
                self._configure_ib_streams(client)
            try:
                account, positions = await self.refresh()
            except AccountServiceError:
                LOGGER.exception("Initial account refresh failed during startup")
            else:
                if self._settings.publish_on_startup:
                    await self._publish(account, positions)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Account broker runner startup warmup failed")
        finally:
            current_task = asyncio.current_task()
            if self._ib_startup_task is current_task:
                self._ib_startup_task = None

    async def _republish_after_reconnect(self) -> None:
        """Refresh and publish account data after an IB reconnect."""

        client = self._ib_client
        if client is not None:
            self._configure_ib_streams(client)

        try:
            snapshot = await self._refresh_with_timeout()
        except AccountDataUnavailable:
            LOGGER.warning("Account refresh failed after IB reconnect")
            return

        if snapshot is None:
            return

        account, positions = snapshot
        await self._publish(account, positions)

    async def get_account_snapshot(
        self, *, refresh: bool = False
    ) -> AccountSnapshot:
        refreshed: tuple[AccountSnapshot, tuple[PositionSnapshot, ...]] | None = None
        refresh_error: AccountDataUnavailable | None = None
        if refresh:
            try:
                refreshed = await self._refresh_with_timeout()
            except AccountDataUnavailable as exc:
                refresh_error = exc
            if refreshed is not None:
                account, _ = refreshed
                return account

        account, _ = await self._cache.get()
        if account is not None:
            return account

        try:
            refreshed = await self._refresh_with_timeout()
        except AccountDataUnavailable as exc:
            refresh_error = exc
            refreshed = None

        if refreshed is not None:
            account, _ = refreshed
            return account

        if refresh_error is not None:
            raise refresh_error

        warning = self._last_refresh_warning or "Account snapshot is not available"
        raise AccountDataUnavailable(warning)

    async def get_positions_snapshot(
        self, *, refresh: bool = False
    ) -> tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]:
        refreshed: tuple[AccountSnapshot, tuple[PositionSnapshot, ...]] | None = None
        refresh_error: AccountDataUnavailable | None = None
        if refresh:
            try:
                refreshed = await self._refresh_with_timeout()
            except AccountDataUnavailable as exc:
                refresh_error = exc
            if refreshed is not None:
                await self._refresh_position_latest_prices(refreshed[1])
                return refreshed

        account, positions = await self._cache.get()
        if account is not None:
            if refresh:
                await self._refresh_position_latest_prices(positions)
            return account, positions

        try:
            refreshed = await self._refresh_with_timeout()
        except AccountDataUnavailable as exc:
            refresh_error = exc
            refreshed = None

        if refreshed is not None:
            return refreshed

        if refresh_error is not None:
            raise refresh_error

        warning = self._last_refresh_warning or "Account snapshot is not available"
        raise AccountDataUnavailable(warning)

    def _configure_ib_streams(self, client: BrokerRunnerClient) -> None:
        setter = getattr(client, "set_position_update_handler", None)
        if callable(setter) and self._settings.ib_position_push_enabled:
            setter(self._handle_ib_position_update)
        elif callable(setter):
            setter(None)
        account_setter = getattr(client, "set_account_update_handler", None)
        if callable(account_setter):
            account_setter(self._handle_ib_account_update)

    def _build_position_snapshots(
        self,
        positions: Sequence[PositionItem],
        *,
        updated_at: datetime,
    ) -> list[PositionSnapshot]:
        snapshots: list[PositionSnapshot] = []
        for item in positions:
            symbol_for_rule = item.symbol
            try:
                sec = (item.sec_type or "").upper()
            except Exception:
                sec = ""
            if sec in {"FUT", "FOP"}:
                root = extract_index_future_root(item.symbol)
                if root:
                    symbol_for_rule = root
            context = self._price_normalizer.resolve(symbol_for_rule, item.sec_type)
            snapshots.append(
                PositionSnapshot.from_ib(
                    item,
                    context=context,
                    updated_at=updated_at,
                )
            )
        return snapshots

    async def _apply_position_snapshot(
        self,
        account_snapshot: AccountSnapshot,
        positions: Sequence[PositionSnapshot],
        *,
        refresh_stale_tickers: bool,
        publish: bool,
    ) -> tuple[PositionSnapshot, ...]:
        update_timestamp = _now()
        position_list = await self._merge_preserved_flat_positions(
            positions,
            reference_time=update_timestamp,
        )
        async with self._price_state_lock:
            for snapshot in position_list:
                for price_key in self._price_cache_keys_for_snapshot(snapshot):
                    price = self._latest_prices.get(price_key)
                    if price is not None:
                        snapshot.market_price = price
                        snapshot.mark_price = price
                        snapshot.market_price_updated_at = (
                            self._latest_price_wallclock_updated_at.get(price_key)
                        )
                        break
                self._update_position_metrics(snapshot, timestamp=update_timestamp)
        position_snapshots = tuple(position_list)
        grouped_positions: dict[str, list[PositionSnapshot]] = {}
        for snapshot in position_snapshots:
            account_id = str(snapshot.account or "").strip()
            if account_id:
                grouped_positions.setdefault(account_id, []).append(snapshot)
        known_accounts = set(self._account_snapshots_by_id)
        known_accounts.update(grouped_positions)
        if account_snapshot.account:
            known_accounts.add(account_snapshot.account)
        for account_id in known_accounts:
            self._positions_by_account[account_id] = tuple(
                grouped_positions.get(account_id, ())
            )
        primary_positions = tuple(
            snapshot
            for snapshot in position_snapshots
            if not account_snapshot.account
            or not snapshot.account
            or snapshot.account == account_snapshot.account
        )
        # Position quantity is account-critical state.  Persist and publish the
        # broker snapshot before synchronising the auxiliary market-data
        # subscriptions: that synchronisation performs network I/O and may be
        # slow or unavailable, but it must never delay positions.update.
        await self._cache.update(account_snapshot, primary_positions)
        if publish:
            await self._publish(account_snapshot, primary_positions)
        await self._sync_price_state(position_snapshots)
        if refresh_stale_tickers:
            await self._refresh_position_latest_prices(position_snapshots)
        return primary_positions

    async def _handle_ib_position_update(
        self, positions: Sequence[PositionItem]
    ) -> None:
        cached_account, _cached_positions = await self._cache.get()
        primary_account = (
            self._account_snapshots_by_id.get(self._primary_account_id or "")
            if self._primary_account_id
            else None
        )
        account_snapshot = cached_account or primary_account or AccountSnapshot(
            account="",
            currency=None,
            fields={},
            metrics=dict(self._latest_pnl),
            updated_at=_now(),
        )
        updated_at = _now()
        snapshots = self._build_position_snapshots(positions, updated_at=updated_at)
        await self._apply_position_snapshot(
            account_snapshot,
            snapshots,
            refresh_stale_tickers=False,
            publish=True,
        )
        for account_id, account in self._account_snapshots_by_id.items():
            if account_id == account_snapshot.account:
                continue
            await self._publish(
                account,
                self._positions_by_account.get(account_id, ()),
                force=True,
            )

    async def _handle_ib_account_update(
        self, summary: Sequence[AccountSummaryItem]
    ) -> None:
        if not summary:
            return
        cached_account, cached_positions = await self._cache.get()
        for incoming in _account_snapshots_from_summary(summary):
            account_id = incoming.account
            existing = self._account_snapshots_by_id.get(account_id)
            if existing is None and cached_account is not None and cached_account.account == account_id:
                existing = cached_account
            if existing is not None:
                fields = dict(existing.fields)
                fields.update(incoming.fields)
                metrics = dict(existing.metrics)
                metrics.update(incoming.metrics)
                incoming = AccountSnapshot(
                    account=account_id,
                    currency=incoming.currency or existing.currency,
                    fields=fields,
                    metrics=metrics,
                    updated_at=_now(),
                )
            self._account_snapshots_by_id[account_id] = incoming
            self._account_update_pending_accounts.add(account_id)
            if self._primary_account_id is None:
                self._primary_account_id = account_id
            if account_id == self._primary_account_id:
                await self._cache.update(
                    incoming,
                    self._positions_by_account.get(account_id, cached_positions),
                )
        self._schedule_account_update_publish()

    def _schedule_account_update_publish(self) -> None:
        self._account_update_publish_pending = True
        self._account_update_publish_event.set()
        task = self._account_update_publish_task
        if task is not None and not task.done():
            return
        self._account_update_publish_task = asyncio.create_task(
            self._account_update_publish_loop(),
            name="account-summary-update-publisher",
        )

    async def _account_update_publish_loop(self) -> None:
        try:
            while True:
                await self._account_update_publish_event.wait()
                self._account_update_publish_event.clear()
                while True:
                    try:
                        await asyncio.wait_for(
                            self._account_update_publish_event.wait(),
                            timeout=_ACCOUNT_UPDATE_PUBLISH_DEBOUNCE_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        break
                    self._account_update_publish_event.clear()

                pending_accounts = tuple(sorted(self._account_update_pending_accounts))
                self._account_update_pending_accounts.clear()
                self._account_update_publish_pending = False
                for account_id in pending_accounts:
                    account = self._account_snapshots_by_id.get(account_id)
                    if account is None:
                        continue
                    await self._publish(
                        account,
                        self._positions_by_account.get(account_id, ()),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Account summary update publisher failed")
            raise

    async def refresh(
        self,
    ) -> tuple[AccountSnapshot, tuple[PositionSnapshot, ...]]:
        try:
            client = await self._ensure_ib_client()
        except AccountDataUnavailable:
            if self._settings.allow_degraded_mode:
                # Return cached data if available, or empty data
                cached_account, cached_positions = await self._cache.get()
                if cached_account is not None:
                    LOGGER.info("Returning cached account data in degraded mode")
                    return cached_account, cached_positions
                else:
                    # Create empty account snapshot for degraded mode
                    empty_account = AccountSnapshot(
                        account="",
                        currency=None,
                        fields={},
                        metrics={},
                        updated_at=_now(),
                    )
                    LOGGER.info("Returning empty account data in degraded mode")
                    return empty_account, tuple()
            else:
                raise
        self._configure_ib_streams(client)

        pnl_snapshot: dict[str, float | None] | None = None
        cached_account, cached_positions = await self._cache.get()
        async with self._refresh_lock:
            refresh_started_at = time.monotonic()
            snapshot_budget = max(0.1, float(self._settings.snapshot_timeout))
            summary: list[AccountSummaryItem] | None = None
            positions: list[PositionItem] | None = None
            summary_task: asyncio.Task[list[AccountSummaryItem]] | None = asyncio.create_task(
                client.get_account_summary()
            )
            positions_task: asyncio.Task[list[PositionItem]] | None = asyncio.create_task(
                client.get_positions()
            )
            pnl_task: asyncio.Task[dict[str, float | None] | None] | None = None
            try:
                pending: set[asyncio.Task[Any]] = {summary_task, positions_task}
                while pending:
                    remaining = snapshot_budget - max(
                        0.0, time.monotonic() - refresh_started_at
                    )
                    if remaining <= 0:
                        break
                    done, pending = await asyncio.wait(
                        pending,
                        timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if not done:
                        break
                    for task in done:
                        if task is summary_task:
                            summary = task.result()
                        elif task is positions_task:
                            positions = task.result()

                    if summary is not None and pnl_task is None:
                        account_id = next(
                            (item.account for item in summary if item.account),
                            None,
                        )
                        pnl_timeout = self._compute_pnl_timeout_budget(refresh_started_at)
                        if account_id and pnl_timeout is not None:
                            pnl_task = asyncio.create_task(
                                client.get_account_pnl(account_id, timeout=pnl_timeout)
                            )

                if summary is None and summary_task is not None and summary_task.done():
                    summary = summary_task.result()
                if positions is None and positions_task is not None and positions_task.done():
                    positions = positions_task.result()

                if pnl_task is not None:
                    try:
                        remaining = snapshot_budget - max(
                            0.0, time.monotonic() - refresh_started_at
                        )
                        if remaining > 0:
                            pnl_snapshot = await asyncio.wait_for(
                                pnl_task,
                                timeout=remaining,
                            )
                        else:
                            await self._cancel_pending_task(pnl_task)
                    except Exception:  # pragma: no cover - runtime errors
                        LOGGER.exception("Failed to retrieve live PnL snapshot")
            except Exception as exc:  # pragma: no cover - network/runtime errors
                await self._cancel_pending_task(summary_task)
                await self._cancel_pending_task(positions_task)
                await self._cancel_pending_task(pnl_task)
                if self._settings.allow_degraded_mode:
                    # Return cached data if available
                    if cached_account is not None:
                        LOGGER.warning("IB data unavailable, returning cached data")
                        return cached_account, cached_positions
                raise AccountDataUnavailable("Failed to retrieve account data") from exc
            finally:
                await self._cancel_pending_task(summary_task)
                await self._cancel_pending_task(positions_task)
                await self._cancel_pending_task(pnl_task)

        if summary is None:
            if cached_account is not None:
                LOGGER.warning(
                    "Account summary refresh exceeded %.2fs; reusing cached account summary",
                    snapshot_budget,
                )
            else:
                LOGGER.warning(
                    "Account summary refresh exceeded %.2fs and no cached summary is available",
                    snapshot_budget,
                )
        if positions is None:
            if cached_account is not None:
                LOGGER.warning(
                    "Position refresh exceeded %.2fs; reusing cached positions",
                    snapshot_budget,
                )
            else:
                LOGGER.warning(
                    "Position refresh exceeded %.2fs and no cached positions are available",
                    snapshot_budget,
                )

        if summary is None and positions is None:
            if cached_account is not None:
                LOGGER.warning("IB snapshot refresh timed out, returning cached account snapshot")
                return cached_account, cached_positions
            raise AccountDataUnavailable(
                f"Timed out refreshing account snapshot after {snapshot_budget:.2f}s"
            )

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

        account_snapshots = (
            _account_snapshots_from_summary(summary) if summary is not None else []
        )
        if account_snapshots:
            account_snapshot = account_snapshots[0]
            self._primary_account_id = account_snapshot.account
            for snapshot in account_snapshots:
                self._account_snapshots_by_id[snapshot.account] = snapshot
        elif cached_account is not None:
            account_snapshot = AccountSnapshot(
                account=cached_account.account,
                currency=cached_account.currency,
                fields=dict(cached_account.fields),
                metrics=dict(cached_account.metrics),
                updated_at=_now(),
            )
        else:
            account_snapshot = AccountSnapshot(
                account="",
                currency=None,
                fields={},
                metrics={},
                updated_at=_now(),
            )
        if pnl_metrics:
            account_snapshot.metrics.update(pnl_metrics)
        positions_snapshot_updated_at = _now() if positions is not None else None
        if positions is not None:
            position_list = self._build_position_snapshots(
                positions,
                updated_at=positions_snapshot_updated_at or _now(),
            )
        else:
            position_list = [
                PositionSnapshot(
                    account=snapshot.account,
                    contract_id=snapshot.contract_id,
                    symbol=snapshot.symbol,
                    sec_type=snapshot.sec_type,
                    exchange=snapshot.exchange,
                    currency=snapshot.currency,
                    position=snapshot.position,
                    avg_cost=snapshot.avg_cost,
                    price_scale=snapshot.price_scale,
                    price_scale_source=snapshot.price_scale_source,
                    local_symbol=snapshot.local_symbol,
                    primary_exchange=snapshot.primary_exchange,
                    trading_class=snapshot.trading_class,
                    market_price=snapshot.market_price,
                    mark_price=snapshot.mark_price,
                    unrealized_pnl=snapshot.unrealized_pnl,
                    loss_started_at=snapshot.loss_started_at,
                    loss_duration=snapshot.loss_duration,
                    market_price_updated_at=snapshot.market_price_updated_at,
                    updated_at=snapshot.updated_at or (cached_account.updated_at if cached_account else None),
                )
                for snapshot in cached_positions
            ]
        position_snapshots = await self._apply_position_snapshot(
            account_snapshot,
            position_list,
            refresh_stale_tickers=False,
            publish=False,
        )
        for extra_account in account_snapshots[1:]:
            extra_positions = self._positions_by_account.get(extra_account.account, ())
            await self._publish(extra_account, extra_positions, force=True)
        return account_snapshot, position_snapshots

    def _compute_pnl_timeout_budget(self, refresh_started_at: float) -> float | None:
        """Keep optional PnL reads from consuming the whole refresh budget."""

        snapshot_timeout = max(0.1, float(self._settings.snapshot_timeout))
        elapsed = max(0.0, time.monotonic() - refresh_started_at)
        remaining = snapshot_timeout - elapsed
        if remaining <= 0.25:
            return None
        # Keep enough budget for positions and cache/publish work.
        return max(0.1, min(1.0, remaining - 0.25))

    async def _cancel_pending_task(self, task: asyncio.Task[Any] | None) -> None:
        if task is None:
            return
        if task.done():
            if not task.cancelled():
                with suppress(Exception):
                    task.exception()
            return
        task.cancel()
        try:
            await asyncio.wait_for(task, timeout=0.25)
        except asyncio.CancelledError:
            return
        except asyncio.TimeoutError:
            LOGGER.debug(
                "Timed out waiting for account refresh task cancellation; leaving task to unwind",
            )
        except Exception:
            LOGGER.debug("Suppressed error while cancelling pending account refresh task", exc_info=True)

    def _schedule_subscribe_refresh(self) -> None:
        task = self._subscribe_refresh_task
        if task is not None and not task.done():
            return
        self._subscribe_refresh_task = asyncio.create_task(
            self._refresh_and_publish_for_subscription(),
            name="account.subscribe_refresh",
        )

    async def _refresh_and_publish_for_subscription(self) -> None:
        try:
            snapshot = await self._refresh_with_timeout()
            if snapshot is None:
                return
            account, positions = snapshot
            await self._publish(account, positions, force=True)
        except AccountDataUnavailable:
            LOGGER.warning("Account refresh failed after subscription", exc_info=True)
        except Exception:
            LOGGER.exception("Unexpected error refreshing account snapshot after subscription")

    async def subscribe(self, *, client_id: str) -> dict[str, Any]:
        async with self._subscription_lock:
            normalized_client_id = client_id.strip()
            if not normalized_client_id:
                raise AccountServiceError("client_id is required")
            self._subscription_clients.add(normalized_client_id)
            current_subscriptions = len(self._subscription_clients)
        await self._queue_event("subscribe")
        self._schedule_subscribe_refresh()

        status = "subscribed"
        if self._redis_manager is not None and self._pubsub is None:
            status = "degraded"
        return {
            "status": status,
            "subscriptions": current_subscriptions,
        }

    async def unsubscribe(self, *, client_id: str) -> dict[str, Any]:
        async with self._subscription_lock:
            normalized_client_id = client_id.strip()
            if normalized_client_id:
                self._subscription_clients.discard(normalized_client_id)
            remaining = len(self._subscription_clients)
        await self._queue_event("unsubscribe")
        return {
            "status": "unsubscribed",
            "subscriptions": remaining,
        }

    async def publish_once(self) -> None:
        account, positions = await self.refresh()
        await self._publish(account, positions)

    def get_market_data_subscriptions(self) -> dict[str, Any]:
        owner = self._market_data_owner_id
        records: list[_MarketDataSubscriptionRecord] = []
        for key in sorted(self._market_data_subscriptions.keys()):
            record = self._market_data_subscriptions.get(key)
            if record is None:
                continue
            records.append(record)
        payload_items = [record.to_payload() for record in records]
        now_monotonic = time.monotonic()
        listener_diagnostics: dict[str, dict[str, Any]] = {}
        for symbol in sorted(self._positions_by_symbol):
            task = self._price_listener_tasks.get(symbol)
            marks = [
                self._latest_price_updated_at[price_key]
                for snapshot in self._positions_by_symbol.get(symbol, ())
                for price_key in self._price_cache_keys_for_snapshot(snapshot)
                if price_key in self._latest_price_updated_at
            ]
            listener_diagnostics[symbol] = {
                "active": bool(task is not None and not task.done()),
                "disabled": self._price_listener_disabled,
                "last_price_received_seconds_ago": (
                    round(max(0.0, now_monotonic - max(marks)), 3)
                    if marks
                    else None
                ),
            }
        return {
            "owner_id": owner,
            "count": len(payload_items),
            "updated_at": _now().isoformat(),
            "items": payload_items,
            "price_listeners": listener_diagnostics,
        }

    def _build_subscription_metadata(
        self, symbol_key: str, positions: Sequence[PositionSnapshot]
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "source": "account-service",
            "symbol": symbol_key,
        }
        primary: PositionSnapshot | None = positions[0] if positions else None
        if primary is None:
            return metadata
        if primary.sec_type:
            metadata.setdefault("sec_type", primary.sec_type)
        if primary.exchange:
            metadata.setdefault("exchange", primary.exchange)
        elif primary.sec_type and primary.sec_type.upper() == "FUT":
            metadata.setdefault("exchange", "CME")
        if primary.currency:
            metadata.setdefault("currency", primary.currency)
        elif primary.sec_type and primary.sec_type.upper() in {"FUT", "IND"}:
            metadata.setdefault("currency", "USD")
        if primary.contract_id is not None:
            metadata.setdefault("contract_id", primary.contract_id)
            metadata.setdefault("con_id", primary.contract_id)
        if primary.local_symbol:
            metadata.setdefault("local_symbol", primary.local_symbol)
        if primary.primary_exchange:
            metadata.setdefault("primary_exchange", primary.primary_exchange)
        if primary.trading_class:
            metadata.setdefault("trading_class", primary.trading_class)
        return metadata

    async def _publisher_loop(self) -> None:
        try:
            account, positions = await self._cache.get()
            if account is not None:
                await self._publish(account, positions)
        except AccountServiceError:
            LOGGER.warning('Account initial publish awaits its next source', exc_info=True)
        except Exception:
            LOGGER.exception('Account initial publish awaits its next source')
        await self._publisher_stop.wait()

    async def _publish(
        self,
        account: AccountSnapshot,
        positions: Sequence[PositionSnapshot],
        *,
        force: bool = False,
    ) -> None:
        if self._pubsub is None:
            return
        payload = account.to_dict()
        adapter_field = account.fields.get("BrokerAdapterId")
        adapter_id = (
            str(adapter_field.get("value") or "").strip()
            if isinstance(adapter_field, Mapping)
            else ""
        )
        if adapter_id:
            payload["adapter_id"] = adapter_id
        profile_field = account.fields.get("BrokerProfileId")
        broker_profile_id = (
            str(profile_field.get("value") or "").strip()
            if isinstance(profile_field, Mapping)
            else ""
        )
        account_id_field = account.fields.get("BrokerAccountId")
        broker_account_id = (
            str(account_id_field.get("value") or "").strip()
            if isinstance(account_id_field, Mapping)
            else ""
        )
        if broker_profile_id:
            payload["broker_profile_id"] = broker_profile_id
        if broker_account_id:
            payload["broker_account_id"] = broker_account_id
        account_signature_payload = {key: value for key, value in payload.items() if key != "updated_at"}
        if not self._account_update_publish_pending:
            await self._publish_if_changed(
                self._account_channel,
                payload,
                account_signature_payload,
                force=force,
            )
        positions_updated_at = max(
            (
                position.updated_at
                for position in positions
                if position.updated_at is not None
            ),
            default=account.updated_at,
        )
        positions_payload = {
            "account": account.account,
            "adapter_id": adapter_id or None,
            "broker_profile_id": broker_profile_id or None,
            "broker_account_id": broker_account_id or None,
            "updated_at": positions_updated_at.isoformat(),
            "account_updated_at": account.updated_at.isoformat(),
            "positions": [position.to_dict() for position in positions],
            "count": len(positions),
        }
        await self._publish_if_changed(
            self._positions_channel,
            positions_payload,
            self._strip_position_update_volatility(positions_payload),
            force=force,
        )
        await self._publish_position_prices(account, positions, force=force)

    def _start_publisher_loop(self) -> None:
        task = self._publisher_task
        if task is not None and not task.done():
            return
        self._publisher_stop.clear()
        self._publisher_task = asyncio.create_task(
            self._publisher_loop(),
            name="account-publisher-loop",
        )
        self._publisher_task.add_done_callback(self._on_publisher_task_done)

    def _on_publisher_task_done(self, task: asyncio.Task[None]) -> None:
        if self._publisher_task is task:
            self._publisher_task = None
            if not self._publisher_stop.is_set():
                self._notify_autonomous_runtime()
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            LOGGER.warning("Account publisher loop exited unexpectedly")
            return
        LOGGER.warning("Account publisher loop crashed: %s", exc, exc_info=exc)

    async def _publish_position_prices(
        self,
        account: AccountSnapshot,
        positions: Sequence[PositionSnapshot],
        *,
        force: bool = False,
    ) -> None:
        if self._pubsub is None:
            return
        prices: list[dict[str, Any]] = []
        seen_symbols: set[str] = set()
        for position in positions:
            symbol = (
                position.symbol.strip().upper()
                if isinstance(position.symbol, str)
                else ""
            )
            if not symbol or symbol in seen_symbols:
                continue
            seen_symbols.add(symbol)
            prices.append(
                {
                    "symbol": symbol,
                    "contract_id": position.contract_id,
                    "contractId": position.contract_id,
                    "local_symbol": position.local_symbol,
                    "localSymbol": position.local_symbol,
                    "market_price": position.market_price,
                    "mark_price": position.mark_price,
                    "unrealized_pnl": position.unrealized_pnl,
                }
            )
        payload = {
            "account": account.account,
            "updated_at": _now().isoformat(),
            "prices": prices,
            "count": len(prices),
        }
        await self._publish_if_changed(
            self._position_prices_channel,
            payload,
            self._strip_publish_timestamps(payload),
            force=force,
        )

    async def _publish_if_changed(
        self,
        channel: str,
        payload: Mapping[str, Any],
        signature_payload: Mapping[str, Any],
        *,
        force: bool = False,
    ) -> bool:
        signature = self._publish_signature(signature_payload)
        if not force and self._last_publish_signatures.get(channel) == signature:
            LOGGER.debug("Skipping unchanged account publish payload on channel %s", channel)
            return False
        published = await self._publish_with_timeout(channel, payload)
        if published:
            self._last_publish_signatures[channel] = signature
        return published

    def _publish_signature(self, payload: Mapping[str, Any]) -> str:
        try:
            return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        except Exception:
            return repr(payload)

    def _strip_publish_timestamps(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                key: self._strip_publish_timestamps(item)
                for key, item in value.items()
                if key
                not in {
                    "updated_at",
                    "updatedAt",
                    "account_updated_at",
                    "accountUpdatedAt",
                    "market_price_updated_at",
                    "marketPriceUpdatedAt",
                }
            }
        if isinstance(value, list):
            return [self._strip_publish_timestamps(item) for item in value]
        if isinstance(value, tuple):
            return [self._strip_publish_timestamps(item) for item in value]
        return value

    def _strip_position_update_volatility(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            volatile_keys = {
                "updated_at",
                "updatedAt",
                "account_updated_at",
                "accountUpdatedAt",
                "market_price",
                "marketPrice",
                "mark_price",
                "markPrice",
                "market_price_updated_at",
                "marketPriceUpdatedAt",
                "unrealized_pnl",
                "unrealizedPnl",
                "loss_duration",
                "lossDuration",
                "loss_started_at",
                "lossStartedAt",
            }
            return {
                key: self._strip_position_update_volatility(item)
                for key, item in value.items()
                if key not in volatile_keys
            }
        if isinstance(value, list):
            return [self._strip_position_update_volatility(item) for item in value]
        if isinstance(value, tuple):
            return [self._strip_position_update_volatility(item) for item in value]
        return value

    async def _publish_with_timeout(
        self, channel: str, payload: Mapping[str, Any]
    ) -> bool:
        pubsub = self._pubsub
        if pubsub is None:
            return False
        attempts = 2
        delay = 0.25
        for i in range(attempts + 1):
            try:
                await asyncio.wait_for(
                    pubsub.publish(channel, payload), timeout=_REDIS_PUBLISH_TIMEOUT
                )
                return True
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError as exc:
                LOGGER.warning(
                    "Redis publish timed out on channel %s: %s - retrying",
                    channel,
                    exc,
                )
            except _REDIS_FAILURE_EXCEPTIONS as exc:
                LOGGER.warning(
                    "Redis publish failed on channel %s: %s - retrying",
                    channel,
                    exc,
                    exc_info=True,
                )
            try:
                manager = self._redis_manager
                if manager is not None:
                    await manager.ensure_connected()
            except Exception:
                pass
            if i < attempts:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 1.0)
        return False

    def _start_orders_fill_listener(self) -> None:
        if (
            self._pubsub is None
            or not self._settings.fill_event_refresh_enabled
            or not self._orders_fill_listener_supported
        ):
            return
        task = self._orders_fill_listener_task
        if task is not None and not task.done():
            return
        self._orders_fill_listener_task = asyncio.create_task(
            self._orders_fill_listener(),
            name="account-orders-fill-listener",
        )
        self._orders_fill_listener_task.add_done_callback(self._on_orders_fill_listener_done)

    def _on_orders_fill_listener_done(self, task: asyncio.Task[None]) -> None:
        if self._orders_fill_listener_task is task:
            self._orders_fill_listener_task = None
            if not self._closing and self._orders_fill_listener_supported:
                if self._orders_fill_reconnect_timer is not None:
                    self._orders_fill_reconnect_timer.cancel()
                self._orders_fill_reconnect_timer = asyncio.get_running_loop().call_later(.5, self._notify_autonomous_runtime)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            LOGGER.warning("Account orders fill listener exited unexpectedly")
            return
        LOGGER.warning("Account orders fill listener crashed: %s", exc, exc_info=exc)

    async def _stop_orders_fill_listener(self) -> None:
        if self._orders_fill_reconnect_timer is not None:
            self._orders_fill_reconnect_timer.cancel()
            self._orders_fill_reconnect_timer = None
        listener_task = self._orders_fill_listener_task
        self._orders_fill_listener_task = None
        refresh_task = self._orders_fill_refresh_task
        self._orders_fill_refresh_task = None
        if listener_task is not None:
            listener_task.cancel()
            with suppress(asyncio.CancelledError):
                await listener_task
        if refresh_task is not None:
            refresh_task.cancel()
            with suppress(asyncio.CancelledError):
                await refresh_task

    async def _orders_fill_listener(self) -> None:
        pubsub = self._pubsub
        if pubsub is None:
            return
        try:
            listener = await pubsub.listen(self._orders_fill_channel)
            async for payload in listener:
                if not isinstance(payload, Mapping):
                    continue
                await self._handle_orders_fill_event(payload)
        except asyncio.CancelledError:
            raise
        except AttributeError:
            self._orders_fill_listener_supported = False
            LOGGER.warning(
                "Disabling orders fill listener: Redis client does not support subscriptions",
                exc_info=True,
            )
        except Exception:
            LOGGER.exception(
                "Orders fill listener failed for channel %s", self._orders_fill_channel
            )

    async def _handle_orders_fill_event(self, payload: Mapping[str, Any]) -> None:
        fill_delta = _parse_float(payload.get("fill_delta"))
        if fill_delta is None or fill_delta <= 0:
            fill_delta = _parse_float(payload.get("last_fill_quantity"))
        if fill_delta is None or fill_delta <= 0:
            return
        symbol = _coerce_str(payload.get("symbol"))
        self._schedule_fill_refresh(symbol=symbol)

    def _schedule_fill_refresh(self, *, symbol: str | None) -> None:
        pending = self._orders_fill_refresh_task
        if pending is not None and not pending.done():
            pending.cancel()
        self._orders_fill_refresh_task = asyncio.create_task(
            self._refresh_after_fill_event(symbol=symbol),
            name=f"account-fill-refresh-{symbol or 'all'}",
        )
        self._orders_fill_refresh_task.add_done_callback(
            self._on_orders_fill_refresh_done
        )

    def _on_orders_fill_refresh_done(self, task: asyncio.Task[None]) -> None:
        if self._orders_fill_refresh_task is task:
            self._orders_fill_refresh_task = None
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            LOGGER.error(
                "Orders fill-triggered account refresh crashed",
                exc_info=(type(exc), exc, exc.__traceback__),
                extra={"event": "account.positions.fill_refresh_crashed"},
            )

    async def _refresh_after_fill_event(self, *, symbol: str | None) -> None:
        delay = max(0.0, float(self._settings.fill_event_refresh_debounce_seconds))
        if delay > 0:
            await asyncio.sleep(delay)
        for attempt in range(1, _FILL_REFRESH_ATTEMPTS + 1):
            try:
                snapshot = await self._refresh_with_timeout()
            except asyncio.CancelledError:
                raise
            except Exception:
                snapshot = None
                LOGGER.warning(
                    "Orders fill-triggered account refresh attempt failed for %s",
                    symbol or "*",
                    exc_info=True,
                    extra={
                        "event": "account.positions.fill_refresh_failed",
                        "symbol": symbol or "",
                        "attempt": attempt,
                    },
                )
            if snapshot is not None:
                account, positions = snapshot
                await self._publish(account, positions, force=True)
                return
            if attempt < _FILL_REFRESH_ATTEMPTS:
                await asyncio.sleep(_FILL_REFRESH_RETRY_DELAY_SECONDS * attempt)
        LOGGER.error(
            "Orders fill-triggered account refresh exhausted for %s",
            symbol or "*",
            extra={
                "event": "account.positions.fill_refresh_exhausted",
                "symbol": symbol or "",
                "attempts": _FILL_REFRESH_ATTEMPTS,
            },
        )

    async def _sync_market_data_subscriptions(
        self,
        snapshot_map: Mapping[str, tuple[PositionSnapshot, ...]],
        *,
        recover_stale_symbols: set[str] | None = None,
    ) -> None:
        async with self._market_data_sync_lock:
            if self._market_data_subscriptions:
                updated: dict[str, _MarketDataSubscriptionRecord] = {}
                for key, value in self._market_data_subscriptions.items():
                    if not isinstance(key, str):
                        continue
                    trimmed = key.strip()
                    if not trimmed:
                        continue
                    normalized_key = trimmed.upper()
                    if isinstance(value, _MarketDataSubscriptionRecord):
                        updated[normalized_key] = value
                    elif isinstance(value, str) or value is None:
                        updated[normalized_key] = _MarketDataSubscriptionRecord(
                            symbol=normalized_key,
                            subscription_id=value,
                            owner_id=self._market_data_owner_id,
                            streams=("latest_price",),
                            metadata=None,
                            requested_at=_now(),
                        )
                self._market_data_subscriptions = updated

            normalized_symbols: dict[str, str] = {}
            for symbol, snapshots in snapshot_map.items():
                if not isinstance(symbol, str):
                    continue
                trimmed = symbol.strip()
                if not trimmed:
                    continue
                normalized_symbols[trimmed.upper()] = trimmed

            helper = self._market_data_helper
            owner = self._market_data_owner_id
            if helper is None or not owner:
                snapshot: dict[str, _MarketDataSubscriptionRecord] = {}
                for key in normalized_symbols.keys():
                    record = self._market_data_subscriptions.get(key)
                    if record is not None:
                        updated_record = _MarketDataSubscriptionRecord(
                            symbol=record.symbol,
                            subscription_id=record.subscription_id,
                            owner_id=record.owner_id,
                            streams=record.streams,
                            metadata=record.metadata,
                            requested_at=_now(),
                            symbol_state=record.symbol_state,
                            subscribers=record.subscribers,
                            dom_subscribers=record.dom_subscribers,
                            ticker_subscribers=record.ticker_subscribers,
                            latest_price_subscribers=record.latest_price_subscribers,
                            bar_subscribers=record.bar_subscribers,
                        )
                        snapshot[key] = updated_record
                self._market_data_subscriptions = snapshot
                return

            current = set(self._market_data_subscriptions.keys())
            desired = set(normalized_symbols.keys())
            removed_symbols = current - desired

            stream_keys: tuple[str, ...] = ("latest_price",)

            metadata_by_symbol: dict[str, dict[str, Any]] = {}
            for key in desired:
                source_symbol = normalized_symbols.get(key, key)
                positions = snapshot_map.get(source_symbol, tuple())
                metadata_by_symbol[key] = self._build_subscription_metadata(
                    key, positions
                )

            closed_market_symbols: set[str] = set()

            async def _ensure_latest_price_stream(
                key: str,
                *,
                source_symbol: str,
                metadata: Mapping[str, Any],
            ) -> _MarketDataSubscriptionRecord | None:
                snapshots = snapshot_map.get(source_symbol) or snapshot_map.get(key) or tuple()
                market_open, next_open = self._market_data_subscription_open(
                    key,
                    snapshots,
                )
                if not market_open:
                    closed_market_symbols.add(key)
                    self._cancel_market_subscription_retry_task(key)
                    self._market_data_failure_state.pop(key, None)
                    LOGGER.debug(
                        "Skipping account market data subscription for %s; market is closed",
                        key,
                        extra={
                            "event": "account.market_data.subscription_skipped",
                            "reason": "market_closed",
                            "symbol": key,
                            "next_open_at": (
                                next_open.isoformat() if next_open is not None else ""
                            ),
                        },
                    )
                    return None
                if not self._can_attempt_market_subscription(key):
                    self._schedule_market_subscription_retry(key)
                    return None
                try:
                    result = await helper.ensure_subscription(
                        owner,
                        key,
                        None,
                        source="account-service",
                        streams=stream_keys,
                        metadata=metadata,
                        replay_cached_request=bool(
                            recover_stale_symbols and key in recover_stale_symbols
                        ),
                    )
                except Exception:
                    LOGGER.exception(
                        "Failed to ensure market data subscription for %s", key
                    )
                    self._record_market_subscription_failure(key)
                    self._schedule_market_subscription_retry(key)
                    return None

                if not result.success:
                    LOGGER.warning(
                        "Market data subscription rejected for %s: %s",
                        key,
                        result.error,
                    )
                    self._record_market_subscription_failure(key)
                    self._schedule_market_subscription_retry(key)
                    return None

                enabled_streams = tuple(sorted(result.enabled_streams or frozenset()))
                has_latest_price_stream = "latest_price" in (
                    result.enabled_streams or frozenset()
                )
                if has_latest_price_stream:
                    self._clear_market_subscription_failure(key)
                    self._cancel_market_subscription_retry_task(key)
                else:
                    LOGGER.warning(
                        "Market data subscription for %s did not enable latest_price stream; enabled=%s",
                        key,
                        sorted(result.enabled_streams),
                    )
                    self._record_market_subscription_failure(key)
                    self._schedule_market_subscription_retry(key)
                subscription_id = getattr(result, "subscription_id", None)
                subscription_token = (
                    subscription_id.strip() if isinstance(subscription_id, str) else None
                )
                return _MarketDataSubscriptionRecord(
                    symbol=source_symbol,
                    subscription_id=subscription_token,
                    owner_id=owner,
                    streams=enabled_streams,
                    metadata=dict(metadata),
                    requested_at=_now(),
                    symbol_state=_clone_mapping(getattr(result, "symbol_state", None)),
                    subscribers=_clone_subscriber_list(
                        getattr(result, "subscribers", None)
                    ),
                    dom_subscribers=_clone_subscriber_list(
                        getattr(result, "dom_subscribers", None)
                    ),
                    ticker_subscribers=_clone_subscriber_list(
                        getattr(result, "ticker_subscribers", None)
                    ),
                    latest_price_subscribers=_clone_subscriber_list(
                        getattr(result, "latest_price_subscribers", None)
                    ),
                    bar_subscribers=_clone_subscriber_list(
                        getattr(result, "bar_subscribers", None)
                    ),
                )

            for key in sorted(desired):
                record = self._market_data_subscriptions.get(key)
                metadata = metadata_by_symbol.get(key, {"source": "account-service"})
                source_symbol = normalized_symbols.get(key, key)
                if (
                    recover_stale_symbols is not None
                    and record is not None
                    and key not in recover_stale_symbols
                ):
                    self._market_data_subscriptions[key] = replace(
                        record,
                        symbol=record.symbol or source_symbol,
                        metadata=dict(metadata),
                    )
                    continue
                ensured_record = await _ensure_latest_price_stream(
                    key,
                    source_symbol=source_symbol,
                    metadata=metadata,
                )
                if ensured_record is not None:
                    self._market_data_subscriptions[key] = ensured_record
                elif key in closed_market_symbols:
                    if record is not None:
                        try:
                            await helper.release_subscription(
                                owner,
                                key,
                                None,
                                source="account-service",
                                streams=stream_keys,
                            )
                        except Exception:
                            LOGGER.exception(
                                "Failed to release closed-market market data subscription for %s",
                                key,
                            )
                    self._market_data_subscriptions.pop(key, None)
                elif record is not None:
                    self._market_data_subscriptions[key] = _MarketDataSubscriptionRecord(
                        symbol=record.symbol or source_symbol,
                        subscription_id=record.subscription_id,
                        owner_id=owner,
                        streams=record.streams,
                        metadata=dict(metadata),
                        requested_at=_now(),
                        symbol_state=record.symbol_state,
                        subscribers=record.subscribers,
                        dom_subscribers=record.dom_subscribers,
                        ticker_subscribers=record.ticker_subscribers,
                        latest_price_subscribers=getattr(record, "latest_price_subscribers", tuple()),
                        bar_subscribers=record.bar_subscribers,
                    )

            for key in sorted(removed_symbols):
                self._cancel_market_subscription_retry_task(key)
                try:
                    await helper.release_subscription(
                        owner,
                        key,
                        None,
                        source="account-service",
                        streams=stream_keys,
                    )
                except Exception:
                    LOGGER.exception(
                        "Failed to release market data subscription for %s", key
                    )
                finally:
                    self._market_data_subscriptions.pop(key, None)
                    self._market_data_failure_state.pop(key, None)
                    self._market_data_stale_recovery_at.pop(key, None)

    async def _sync_price_state(
        self, positions: Sequence[PositionSnapshot]
    ) -> None:
        symbol_map: dict[str, list[PositionSnapshot]] = {}
        active_keys: set[tuple[str, int | None, str | None, str | None]] = set()
        for snapshot in positions:
            if requires_contract_accounting(snapshot.sec_type):
                continue
            symbol_key = self._normalise_symbol(snapshot.symbol)
            if symbol_key is None:
                continue
            symbol_map.setdefault(symbol_key, []).append(snapshot)
            key = self._position_loss_key(snapshot)
            if key is not None:
                active_keys.add(key)
        snapshot_map = {
            symbol: tuple(entries) for symbol, entries in symbol_map.items()
        }
        symbol_keys = set(snapshot_map.keys())
        async with self._price_state_lock:
            self._positions_by_symbol = snapshot_map
            if active_keys:
                for key in list(self._loss_tracker.keys()):
                    if key not in active_keys:
                        self._loss_tracker.pop(key, None)
            else:
                self._loss_tracker.clear()
        await self._sync_market_data_subscriptions(snapshot_map)
        if self._pubsub is None:
            return
        await self._ensure_price_listeners(symbol_keys)

    async def _refresh_position_latest_prices(
        self,
        positions: Sequence[PositionSnapshot],
    ) -> None:
        """Actively fetch one fresh price for an explicit account refresh."""

        helper = self._market_data_helper
        if helper is None:
            return
        seen: set[str] = set()
        for snapshot in positions:
            if requires_contract_accounting(snapshot.sec_type):
                continue
            symbol = self._normalise_symbol(snapshot.symbol)
            if symbol is None or symbol in seen:
                continue
            seen.add(symbol)
            record = self._market_data_subscriptions.get(symbol)
            try:
                payload = await asyncio.wait_for(
                    helper.fetch_latest_price(
                        symbol=symbol,
                        subscription_id=record.subscription_id if record else None,
                        force_refresh=True,
                    ),
                    timeout=max(
                        0.25,
                        min(2.0, float(self._settings.market_data_rest_timeout)),
                    ),
                )
            except Exception:
                LOGGER.warning(
                    "Failed to actively refresh latest price for %s",
                    symbol,
                    exc_info=True,
                )
                continue
            enriched_payload = dict(payload)
            enriched_payload.setdefault("symbol", symbol)
            if snapshot.contract_id is not None:
                enriched_payload.setdefault("contract_id", snapshot.contract_id)
            if snapshot.local_symbol:
                enriched_payload.setdefault("local_symbol", snapshot.local_symbol)
            if snapshot.sec_type:
                enriched_payload.setdefault("sec_type", snapshot.sec_type)
            await self._apply_price_update(symbol, enriched_payload)

    async def _ensure_price_listeners(self, symbols: set[str]) -> None:
        if self._pubsub is None or self._price_listener_disabled:
            return
        to_await: list[tuple[str, asyncio.Task[None]]] = []
        async with self._price_listener_lock:
            active_symbols = set(self._price_listener_tasks.keys())
            for symbol in active_symbols - symbols:
                task = self._price_listener_tasks.pop(symbol, None)
                if task is None:
                    continue
                task.cancel()
                to_await.append((symbol, task))
            for symbol in symbols - active_symbols:
                self._start_price_listener(symbol)
        for symbol, task in to_await:
            try:
                await task
            except asyncio.CancelledError:
                continue
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Price listener task failed to stop: %s", symbol)

    def _start_price_listener(self, symbol: str) -> None:
        if self._pubsub is None or self._price_listener_disabled:
            return
        task = asyncio.create_task(
            self._price_listener(symbol),
            name=f"account-price-listener-{symbol}",
        )
        self._price_listener_tasks[symbol] = task
        task.add_done_callback(lambda t, sym=symbol: self._on_price_listener_done(sym, t))

    def _on_price_listener_done(
        self, symbol: str, task: asyncio.Task[None]
    ) -> None:
        if self._price_listener_tasks.get(symbol) is task:
            self._price_listener_tasks.pop(symbol, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            if isinstance(exc, AttributeError):
                self._price_listener_disabled = True
                LOGGER.warning(
                    "Disabling price listeners due to unsupported Redis client", exc_info=True
                )
                return
            LOGGER.warning(
                "Price listener task exited with error for %s: %s", symbol, exc
            )
        if self._price_listener_disabled:
            return
        asyncio.create_task(self._maybe_restart_price_listener(symbol))

    async def _maybe_restart_price_listener(self, symbol: str) -> None:
        if self._pubsub is None or self._price_listener_disabled:
            return
        async with self._price_state_lock:
            should_listen = symbol in self._positions_by_symbol
        if not should_listen:
            return
        async with self._price_listener_lock:
            if symbol in self._price_listener_tasks:
                return
            self._start_price_listener(symbol)

    async def _price_listener(self, symbol: str) -> None:
        pubsub = self._pubsub
        if pubsub is None:
            return
        channel = self._latest_price_channel_for_symbol(symbol)
        try:
            listener = await pubsub.listen(channel)
            async for payload in listener:
                if not isinstance(payload, Mapping):
                    continue
                await self._apply_price_update(symbol, payload)
        except asyncio.CancelledError:
            raise
        except AttributeError:
            self._price_listener_disabled = True
            LOGGER.warning(
                "Disabling price listeners: Redis client does not support subscriptions",
                exc_info=True,
            )
        except Exception:
            LOGGER.exception("Price listener failed for symbol %s", symbol)
            raise

    async def _apply_price_update(
        self, symbol: str, payload: Mapping[str, Any]
    ) -> None:
        if is_contract_position(payload):
            return
        symbol_key = self._normalise_symbol(symbol)
        if symbol_key is None:
            return
        async with self._price_state_lock:
            snapshots = self._positions_by_symbol.get(symbol_key)
            sec_type = None
            if snapshots:
                sec_type = next(
                    (snapshot.sec_type for snapshot in snapshots if snapshot.sec_type),
                    None,
                )
        price = self._extract_tick_price(symbol, sec_type, payload)
        if price is None:
            return
        price_key = self._price_cache_key(
            symbol_key,
            contract_id=self._coerce_contract_id(
                payload.get("contract_id")
                or payload.get("contractId")
                or payload.get("con_id")
                or payload.get("conId")
            ),
            local_symbol=self._normalise_local_symbol(
                payload.get("local_symbol")
                or payload.get("localSymbol")
                or payload.get("ib_local_symbol")
                or payload.get("ibLocalSymbol")
            ),
        )
        if price_key is None:
            return
        async with self._price_state_lock:
            self._latest_prices[price_key] = price
            self._latest_price_updated_at[price_key] = time.monotonic()
            self._market_data_stale_recovery_at.pop(symbol_key, None)
            price_updated_at = _market_price_source_timestamp(payload) or _now()
            self._latest_price_wallclock_updated_at[price_key] = price_updated_at
            snapshots = self._positions_by_symbol.get(symbol_key)
            if not snapshots:
                return
            payload_contract_id = self._coerce_contract_id(
                payload.get("contract_id")
                or payload.get("contractId")
                or payload.get("con_id")
                or payload.get("conId")
            )
            payload_local_symbol = self._normalise_local_symbol(
                payload.get("local_symbol")
                or payload.get("localSymbol")
                or payload.get("ib_local_symbol")
                or payload.get("ibLocalSymbol")
            )
            allow_symbol_fallback = (
                len(snapshots) == 1
                and payload_contract_id is None
                and payload_local_symbol is None
            )
            for snapshot in snapshots:
                if not self._price_payload_matches_position(
                    payload,
                    snapshot,
                    allow_symbol_fallback=allow_symbol_fallback,
                ):
                    continue
                snapshot.market_price = price
                snapshot.mark_price = price
                snapshot.market_price_updated_at = price_updated_at
                self._update_position_metrics(snapshot)
        await self._publish_cached_snapshot_on_ticker_update()

    async def _publish_cached_snapshot_on_ticker_update(self) -> None:
        throttle = self._settings.market_data_ticker_throttle_seconds
        if throttle is not None and throttle > 0:
            now = time.monotonic()
            if now - self._last_ticker_publish_at < throttle:
                return

        async with self._ticker_publish_lock:
            throttle = self._settings.market_data_ticker_throttle_seconds
            if throttle is not None and throttle > 0:
                now = time.monotonic()
                if now - self._last_ticker_publish_at < throttle:
                    return

            account, positions = await self._cache.get()
            if account is None:
                return
            published_accounts: set[str] = set()
            for account_id, snapshot in self._account_snapshots_by_id.items():
                await self._publish_position_prices(
                    snapshot,
                    self._positions_by_account.get(account_id, ()),
                )
                published_accounts.add(account_id)
            if account.account not in published_accounts:
                await self._publish_position_prices(account, positions)
            self._last_ticker_publish_at = time.monotonic()

    def _extract_tick_price(
        self,
        symbol: str,
        sec_type: str | None,
        payload: Mapping[str, Any],
    ) -> float | None:
        context, apply_scale = self._resolve_tick_normalization(symbol, sec_type, payload)
        candidates = (
            "price",
            "price_value",
            "resolved_price",
            "mark",
            "mark_price",
            "markPrice",
            "market_price",
            "marketPrice",
        )
        for key in candidates:
            numeric = _parse_float(payload.get(key))
            if not _is_usable_price(numeric):
                continue
            return context.apply(numeric) if apply_scale else numeric
        return None

    def _resolve_tick_normalization(
        self,
        symbol: str,
        sec_type: str | None,
        payload: Mapping[str, Any],
    ) -> tuple[PriceNormalizationContext, bool]:
        metadata: dict[str, Any] = {}
        raw_metadata = payload.get("metadata")
        if isinstance(raw_metadata, Mapping):
            metadata.update(raw_metadata)
        for key in (
            "price_scale",
            "price_scale_source",
            "price_multiplier",
            "price_factor",
            "price_tick_scale",
            "price_tick_multiplier",
            "price_divisor",
            "price_denominator",
            "legacy_price_payload",
        ):
            if key not in metadata and key in payload:
                metadata[key] = payload[key]
        apply_scale_flag = _coerce_bool(metadata.get("legacy_price_payload"))
        apply_scale = apply_scale_flag is True
        scale = _parse_float(metadata.get("price_scale"))
        source = _coerce_str(metadata.get("price_scale_source"))
        if scale is not None:
            context = PriceNormalizationContext(
                scale=scale,
                source=source or "payload.price_scale",
            )
            return context, apply_scale
        context = self._price_normalizer.resolve(symbol, sec_type, metadata)
        if source and context.source == "default":
            context = PriceNormalizationContext(scale=context.scale, source=source)
        return context, apply_scale

    def _latest_price_channel_for_symbol(self, symbol: str) -> str:
        return f"{self._latest_price_channel_prefix}-{symbol.strip().upper()}"

    def _market_data_subscription_open(
        self,
        symbol: str,
        snapshots: Sequence[PositionSnapshot] | None = None,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, datetime | None]:
        moment = now or datetime.now(timezone.utc)
        exchange = None
        sec_type = None
        if snapshots:
            for snapshot in snapshots:
                if snapshot.exchange and exchange is None:
                    exchange = snapshot.exchange
                if snapshot.sec_type and sec_type is None:
                    sec_type = snapshot.sec_type
                if exchange and sec_type:
                    break
        # Crypto Spot and perpetual markets are 24x7.  The shared legacy
        # market-hours helper otherwise falls back to weekday-only handling
        # for these Phase 5 security types and suppresses weekend subscriptions.
        if str(sec_type or "").strip().upper() in {
            "CRYPTO",
            "CRYPTO_SPOT",
            "CRYPTO_PERPETUAL",
        }:
            return True, None
        if is_market_open(moment, symbol=symbol, exchange=exchange, sec_type=sec_type):
            return True, None
        return (
            False,
            next_market_open(moment, symbol=symbol, exchange=exchange, sec_type=sec_type),
        )

    def _can_attempt_market_subscription(self, key: str) -> bool:
        state = self._market_data_failure_state.get(key)
        if state is None:
            return True
        _, next_ts = state
        try:
            now = asyncio.get_running_loop().time()
        except Exception:
            now = 0.0
        return now >= next_ts

    def _record_market_subscription_failure(self, key: str) -> None:
        try:
            now = asyncio.get_running_loop().time()
        except Exception:
            now = 0.0
        attempts, _ = self._market_data_failure_state.get(key, (0, 0.0))
        attempts = min(attempts + 1, 10)
        delay = min(60.0, 1.0 * (2 ** max(attempts - 1, 0)))
        self._market_data_failure_state[key] = (attempts, now + delay)

    def _clear_market_subscription_failure(self, key: str) -> None:
        self._market_data_failure_state.pop(key, None)
        self._cancel_market_subscription_retry_task(key)

    def _cancel_market_subscription_retry_task(self, key: str) -> None:
        task = self._market_data_retry_tasks.pop(key, None)
        if task is not None:
            task.cancel()

    def _schedule_market_subscription_retry(self, key: str) -> None:
        normalized_key = key.strip().upper()
        if not normalized_key:
            return
        task = self._market_data_retry_tasks.get(normalized_key)
        if task is not None and not task.done():
            return
        retry_task = asyncio.create_task(
            self._retry_market_data_subscription(normalized_key),
            name=f"account-market-subscription-retry-{normalized_key}",
        )
        self._market_data_retry_tasks[normalized_key] = retry_task
        retry_task.add_done_callback(
            lambda t, symbol=normalized_key: self._on_market_subscription_retry_done(symbol, t)
        )

    def _on_market_subscription_retry_done(
        self,
        key: str,
        task: asyncio.Task[None],
    ) -> None:
        if self._market_data_retry_tasks.get(key) is task:
            self._market_data_retry_tasks.pop(key, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            LOGGER.warning(
                "Market data subscription retry task exited with error for %s: %s",
                key,
                exc,
            )

    def _start_market_data_resync_loop(self) -> None:
        if self._market_data_helper is None or not self._market_data_owner_id:
            return
        task = self._market_data_resync_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._market_data_resync_stop.clear()
        self._market_data_resync_task = loop.create_task(
            self._market_data_resync_loop(),
            name="account-market-data-resync",
        )

    async def _market_data_resync_loop(self) -> None:
        stale_after = max(
            0.1,
            float(self._settings.market_data_stale_after_seconds),
        )
        interval = max(0.05, min(1.0, stale_after / 2.0))
        try:
            while not self._market_data_resync_stop.is_set():
                try:
                    await asyncio.wait_for(
                        self._market_data_resync_stop.wait(),
                        timeout=interval,
                    )
                    break
                except asyncio.TimeoutError:
                    pass

                async with self._price_state_lock:
                    snapshot_map = dict(self._positions_by_symbol)
                if not snapshot_map:
                    continue
                now_monotonic = time.monotonic()
                stale_symbols: set[str] = set()
                async with self._price_state_lock:
                    for symbol, snapshots in snapshot_map.items():
                        marks = [
                            self._latest_price_updated_at[price_key]
                            for snapshot in snapshots
                            for price_key in self._price_cache_keys_for_snapshot(snapshot)
                            if price_key in self._latest_price_updated_at
                        ]
                        if marks and now_monotonic - max(marks) <= stale_after:
                            self._market_data_stale_recovery_at.pop(symbol, None)
                            continue
                        record = self._market_data_subscriptions.get(symbol)
                        if not marks and record is not None:
                            requested_age = max(
                                0.0,
                                (_now() - record.requested_at).total_seconds(),
                            )
                            if requested_age <= stale_after:
                                continue
                        last_recovery = self._market_data_stale_recovery_at.get(symbol)
                        if (
                            last_recovery is not None
                            and now_monotonic - last_recovery < stale_after
                        ):
                            continue
                        self._market_data_stale_recovery_at[symbol] = now_monotonic
                        stale_symbols.add(symbol)
                if not stale_symbols:
                    continue
                try:
                    await self._sync_market_data_subscriptions(
                        snapshot_map,
                        recover_stale_symbols=stale_symbols,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception(
                        "Failed to resync account market data subscriptions"
                    )
        finally:
            self._market_data_resync_stop.clear()

    async def _stop_market_data_resync_loop(self) -> None:
        task = self._market_data_resync_task
        self._market_data_resync_task = None
        self._market_data_resync_stop.set()
        if task is None:
            self._market_data_resync_stop.clear()
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self._market_data_resync_stop.clear()

    def _start_autonomous_watchdog(self) -> None:
        task = self._autonomous_watchdog_task
        if task is not None and not task.done():
            return
        self._autonomous_watchdog_stop.clear()
        self._autonomous_watchdog_task = asyncio.create_task(
            self._autonomous_watchdog_loop(),
            name="account-autonomous-watchdog",
        )

    async def _stop_autonomous_watchdog(self) -> None:
        task = self._autonomous_watchdog_task
        self._autonomous_watchdog_task = None
        self._autonomous_watchdog_stop.set()
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._autonomous_watchdog_stop.clear()

    async def _autonomous_watchdog_loop(self) -> None:
        try:
            while not self._autonomous_watchdog_stop.is_set():
                await self._autonomous_runtime_changed.wait()
                self._autonomous_runtime_changed.clear()
                if self._autonomous_watchdog_stop.is_set():
                    break
                try:
                    await self._ensure_autonomous_runtime(reason='task_exit')
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception("Account autonomous watchdog failed to maintain runtime")
        finally:
            self._autonomous_watchdog_stop.clear()

    def _notify_autonomous_runtime(self):
        if not self._closing:
            self._autonomous_runtime_changed.set()

    async def _ensure_autonomous_runtime(self, *, reason: str) -> None:
        scheduler_to_start: _SubscriptionScheduler | None = None
        start_publisher_loop = False
        if self._scheduler is not None:
            if not self._scheduler.is_healthy:
                scheduler_to_start = self._scheduler
        elif self._publisher_task is None or self._publisher_task.done():
            start_publisher_loop = True

        if scheduler_to_start is not None:
            LOGGER.info("Starting account subscription scheduler (%s)", reason)
            await scheduler_to_start.start()
        elif start_publisher_loop:
            LOGGER.info("Starting account publisher loop (%s)", reason)
            self._start_publisher_loop()

        self._start_orders_fill_listener()
        self._start_market_data_resync_loop()

        # Re-register after a real task exit or connection recovery.
        if self._ib_client is not None:
            self._configure_ib_streams(self._ib_client)

        supervisor = self._ib_supervisor
        if supervisor is not None:
            state = supervisor.connection_state()
            if not bool(state.get("started")) and self._ib_startup_task is None:
                LOGGER.info("Scheduling account broker runner startup warmup (%s)", reason)
                self._ensure_ib_startup_task()
            return

        if self._ib_factory is not None and self._ib_client is None and self._ib_startup_task is None:
            LOGGER.info("Scheduling account broker runner startup warmup (%s)", reason)
            self._ensure_ib_startup_task()

    async def _retry_market_data_subscription(self, key: str) -> None:
        state = self._market_data_failure_state.get(key)
        if state is None:
            return
        _, next_ts = state
        try:
            now = asyncio.get_running_loop().time()
        except Exception:
            now = 0.0
        delay = max(0.0, next_ts - now)
        if delay > 0:
            await asyncio.sleep(delay)
        async with self._price_state_lock:
            if key not in self._positions_by_symbol:
                return
            snapshot_map = dict(self._positions_by_symbol)
        await self._sync_market_data_subscriptions(snapshot_map)

    async def _stop_market_subscription_retries(self) -> None:
        tasks = list(self._market_data_retry_tasks.values())
        self._market_data_retry_tasks.clear()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                continue
            except Exception:
                LOGGER.debug(
                    "Suppressed error while stopping market subscription retry task",
                    exc_info=True,
                )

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

    async def _stop_price_listeners(self) -> None:
        tasks: list[tuple[str, asyncio.Task[None]]] = []
        async with self._price_listener_lock:
            for symbol, task in list(self._price_listener_tasks.items()):
                task.cancel()
                tasks.append((symbol, task))
            self._price_listener_tasks.clear()
        for symbol, task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                continue
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Price listener task failed during shutdown: %s", symbol)
        async with self._price_state_lock:
            self._positions_by_symbol = {}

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

    async def _try_connect_ib(self) -> bool:
        """Try to connect to the broker runner with retry logic."""
        supervisor = self._ib_supervisor
        if supervisor is not None:
            try:
                await supervisor.start()
                self._ib_client = await supervisor.ensure_client()
            except Exception as exc:
                LOGGER.warning("Broker runner supervisor connection attempt failed: %s", exc)
                return False
            return True

        if self._ib_factory is None:
            LOGGER.warning("Broker runner client factory is not configured")
            return False

        for attempt in range(self._settings.ib_connection_retry_attempts):
            try:
                LOGGER.info("Attempting broker runner connection (attempt %d/%d)",
                           attempt + 1, self._settings.ib_connection_retry_attempts)
                
                client = self._ib_factory()
                if client is None:
                    LOGGER.warning("Broker runner client factory returned None")
                    continue
                
                # Try to connect with timeout
                connect_timeout = self._settings.ib_connection_timeout
                await asyncio.wait_for(client.connect(), timeout=connect_timeout)
                
                # Test the connection
                await client.get_account_summary()
                
                LOGGER.info("Successfully connected to broker runner")
                self._ib_client = client
                return True
                
            except asyncio.TimeoutError:
                LOGGER.warning("Broker runner connection attempt %d timed out after %.1f seconds",
                             attempt + 1, connect_timeout)
            except Exception as exc:
                LOGGER.warning("Broker runner connection attempt %d failed: %s", attempt + 1, exc)
            
            if attempt < self._settings.ib_connection_retry_attempts - 1:
                delay = self._settings.ib_connection_retry_delay
                LOGGER.info("Waiting %.1f seconds before retry", delay)
                await asyncio.sleep(delay)
        
        LOGGER.error("Failed to connect to broker runner after %d attempts",
                    self._settings.ib_connection_retry_attempts)
        return False

    async def _ensure_ib_client(self) -> BrokerRunnerClient:
        if self._ib_client is None:
            supervisor = self._ib_supervisor
            if supervisor is not None:
                try:
                    if self._settings.allow_degraded_mode and not self._settings.ib_connection_required:
                        timeout = max(0.5, float(self._settings.ib_connection_timeout))
                        self._ib_client = await asyncio.wait_for(
                            supervisor.ensure_client(),
                            timeout=timeout,
                        )
                    else:
                        self._ib_client = await supervisor.ensure_client()
                except Exception as exc:
                    raise AccountDataUnavailable("Broker runner supervisor is not available") from exc
            else:
                if self._ib_factory is None:
                    raise AccountDataUnavailable("Broker runner client factory is not configured")

                # If we're in degraded mode and IB is not required, try to connect but don't fail
                if self._settings.allow_degraded_mode and not self._settings.ib_connection_required:
                    connected = await self._try_connect_ib()
                    if not connected:
                        raise AccountDataUnavailable(
                            "Broker runner connection unavailable in degraded mode"
                        )
                else:
                    # Original behavior for required connections
                    client = self._ib_factory()
                    if client is None:
                        raise AccountDataUnavailable("Broker runner client factory returned None")
                    LOGGER.debug("Created broker client using configured factory")
                    self._ib_client = client

        if self._ib_client is None:
            raise AccountDataUnavailable("Broker runner client is not available")

        self._configure_ib_streams(self._ib_client)
        return self._ib_client
