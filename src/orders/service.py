"""Order submission and execution coordination for the Orders service."""

from src.native_strategy_owners import standalone_spec_owner, standalone_strategy_matches

import asyncio
import contextlib
import logging
import math
from decimal import Decimal, ROUND_HALF_UP
import re
from sqlalchemy.exc import IntegrityError
from collections import OrderedDict
from dataclasses import dataclass, fields, replace
import hashlib
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import uuid4

import httpx

from algo_trader_broker_sdk.metadata import (
    empty_adapter_metadata,
    validate_adapter_metadata,
)

from ati_shared_sdk.common.runtime_control import invoke_runtime_action
from ati_shared_sdk.common.broker import (
    BrokerClientSupervisor,
    BrokerOrderError as IBOrderError,
    BrokerRunnerClient,
    FutureOrderRequest,
    OptionOrderRequest,
    OrderResult,
    StockOrderRequest,
)
from ati_shared_sdk.common.broker.contracts import normalize_index_future_exchange
from ati_shared_sdk.common.broker.errors import BrokerConnectionError, BrokerError
from ati_shared_sdk.redis_client.pubsub import PubSubChannel
from ati_shared_sdk.common.market_data.pricing import PriceNormalizer
from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.options.classification import is_contract_position
from ati_shared_sdk.common.options.errors import OptionDomainError, require
from ati_shared_sdk.common.options.guarded_dispatch import StockDispatchCommand, StockDispatchPayload
from ati_shared_sdk.common.order_submission_validation import normalize_order_submission_payload
from ati_shared_sdk.common.schemas import (
    BrokerOrderUpdateV2,
)
from ati_shared_sdk.common.schemas import ExitSignal as RuntimeExitSignal
from ati_shared_sdk.common.schemas import OrderIntent as RuntimeOrderIntent
from ati_shared_sdk.common.schemas import canonical_decimal_string
from ati_shared_sdk.common.trade_attribution import (
    CloseOrderAttribution,
    FilledOrderSnapshot,
    build_close_order_attributions,
)
from src.copilot_notifications import CopilotNotifications
from .config import OrdersServiceSettings
from .display_semantics import (
    resolve_executed_position_effect,
    resolve_exit_reason_semantic,
)
from .models import (
    OrderFillRecord,
    OrderRecord,
    OrderSource,
    OrderStatus,
    OrderType,
    PositionEffect,
    is_option_journal_order,
)
from .repository import OrderRepository
from .managed_stop import confirms_ibkr_future_stop_identity, is_managed_stop
from ati_shared_sdk.common.performance_attribution import entry_links
from ati_shared_sdk.common.trade_update import TradeUpdate

LOGGER = logging.getLogger(__name__)
_NOTIFICATIONS_CHANNEL = "notifications"
_RISK_ALERT_CHANNEL = "risk.alert"
_ACCOUNT_PAYLOAD_KEYS = {"account", "account_id", "accountid", "acct_number", "acctnumber"}


def _option_trade_update(update: TradeUpdate) -> bool:
    message = update.message if isinstance(update.message, Mapping) else {}
    fill = message.get("fill")
    contracts = (message.get("contract"), fill.get("contract") if isinstance(fill, Mapping) else None)
    return any(isinstance(contract, Mapping) and is_contract_position(contract) for contract in contracts)

# These Runner guards reject before the request reaches the native order writer.
_RUNNER_PRE_SEND_CLOSE_REJECTIONS = {
    "FUT": frozenset({"FUTURE_REDUCTION_UNCONFIRMED", "future_order_pre_send_timeout"}),
    "STK": frozenset({"MAX_SYMBOL_POSITION", "POSITION_REDUCTION_UNCONFIRMED", "STOCK_CLOSE_ORDER_WORKING"}),
}

_INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(
    {
        "ES",
        "MES",
        "NQ",
        "MNQ",
        "YM",
        "MYM",
        "RTY",
        "M2K",
        # 将 MET 视为期货根符号以触发期货归一化逻辑
        "MET",
    }
)

_IB_DEFAULT_TIMEZONE = ZoneInfo("America/New_York")

_INDEX_FUTURE_CANONICAL: dict[str, str] = {
    "ES": "ES",
    "MES": "MES",
    "MET": "MET",
    "NQ": "NQ",
    "MNQ": "MNQ",
    "YM": "YM",
    "MYM": "MYM",
    "RTY": "RTY",
    "M2K": "M2K",
    "MK": "M2K",
    "MKH": "M2K",
}

_INDEX_FUTURE_ALIASES: tuple[str, ...] = tuple(
    sorted(_INDEX_FUTURE_CANONICAL.keys(), key=len, reverse=True)
)
_INDEX_FUTURE_CANONICAL_TO_ALIASES: dict[str, tuple[str, ...]] = {}
for _alias, _canonical in _INDEX_FUTURE_CANONICAL.items():
    bucket = _INDEX_FUTURE_CANONICAL_TO_ALIASES.setdefault(_canonical, set())
    bucket.add(_alias)
_INDEX_FUTURE_CANONICAL_TO_ALIASES = {
    canonical: tuple(sorted(values, key=len, reverse=True))
    for canonical, values in _INDEX_FUTURE_CANONICAL_TO_ALIASES.items()
}


def _strip_account_fields(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: _strip_account_fields(item)
            for key, item in value.items()
            if str(key).replace("-", "_").lower() not in _ACCOUNT_PAYLOAD_KEYS
        }
    if isinstance(value, list):
        return [_strip_account_fields(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_account_fields(item) for item in value]
    return value

_TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELLED,
        OrderStatus.API_CANCELLED,
        OrderStatus.REJECTED,
        OrderStatus.INACTIVE,
    }
)

_FUTURE_MONTH_CODES = frozenset("FGHJKMNQUVXZ")

_SIGNAL_ID_KEYS: tuple[str, ...] = ("signal_id", "signalId")
_MYSQL_VARCHAR_191 = 191


def _extract_signal_id(payload: Mapping[str, Any]) -> str | None:
    for key in _SIGNAL_ID_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            text = value.strip()
            if text:
                return text
            continue
        return str(value)
    return None


def _matches_index_future(symbol: str | None) -> bool:
    symbol_key = (symbol or "").strip().upper()
    if not symbol_key:
        return False
    return any(
        symbol_key == root or symbol_key.startswith(root)
        for root in _INDEX_FUTURE_SYMBOLS
    )


def _truncate_varchar(value: str | None, limit: int = _MYSQL_VARCHAR_191) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) <= limit:
        return text
    return text[:limit]


__all__ = [
    "OrderExecutionError",
    "OrderNotFoundError",
    "OrderIdentifierUnavailableError",
    "OrderSubmission",
    "TradeUpdate",
    "BulkCancelResult",
    "BrokerExitCleanupResult",
    "OrderExecutionService",
]

_TRANSIENT_TERMINAL_STATUS_GRACE_SECONDS = 1.0
_TRANSIENT_MARKET_TERMINAL_STATUS_GRACE_SECONDS = 3.0
_TRANSIENT_TERMINAL_STATUS_SOURCES: frozenset[str] = frozenset(
    {"orderStatusEvent", "poll.open_orders", "errorEvent"}
)
_IBKR_ADAPTER_IDS = frozenset({"ibkr_paper", "ibkr_live", "ibkr"})
_IB_EARLY_FIELDS = ("includeEarly", "conditionsIncludeEarly")
_AUTO_INACTIVE_ZOMBIE_REASON = "Auto-inactive: zombie order"


class OrderExecutionError(RuntimeError):
    """Base exception raised when submitting or updating orders fails."""


class BrokerPreflightUnavailable(OrderExecutionError):
    """Broker Runner was unavailable before the order could be sent."""

    code = "broker_preflight_unavailable"


class OrderNotFoundError(OrderExecutionError):
    """Raised when an update event cannot be matched to a persisted order."""


class OrderIdentifierUnavailableError(OrderExecutionError):
    """Raised when a broker-side identifier is unavailable for cancellation."""


def _require_legacy_order(order):
    if is_option_journal_order(order):
        raise OrderExecutionError("Independent option order group legs require the group journal and exact event pipeline")


def _is_auto_inactive_zombie_reason(reason: str | None) -> bool:
    text = str(reason or "").strip().lower()
    if not text:
        return False
    return _AUTO_INACTIVE_ZOMBIE_REASON.lower() in text


@dataclass(slots=True)
class OrderSubmission:
    """Normalized order submission payload accepted by the service."""

    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str | None = None
    last_trade_date: str | None = None
    strike: float | None = None
    right: str | None = None
    underlying_symbol: str | None = None
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_fingerprint: str | None = None
    command_id: str | None = None
    client_order_id: str | None = None
    order_source: OrderSource | None = None
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    parent_order_id: str | None = None
    notes: str | None = None
    raw_payload: Mapping[str, Any] | None = None
    workflow_id: str | None = None
    spec_hash: str | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    position_effect: PositionEffect | str | None = None
    package_id: int | None = None
    package_version_id: int | None = None
    deployment_id: int | None = None
    position_group_id: int | None = None
    order_spec_id: str | None = None
    signal_node_id: str | None = None
    ee_rule_id: str | None = None
    intent_type: str | None = None
    intent_id: str | None = None
    correlation_id: str | None = None
    pricing_policy: str | None = None
    pricing_trace_json: Mapping[str, Any] | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_price: float | None = None
    metrics_owner_id: str | None = None
    outside_rth: bool | None = None
    execution_policy_id: str | None = None
    reduce_only: bool = False
    margin_mode: str | None = None
    leverage_decimal: str | None = None
    quantity_decimal: str | None = None
    limit_price_decimal: str | None = None


@dataclass(slots=True, frozen=True)
class BulkCancelResult:
    """Aggregate outcome from cancelling multiple orders."""

    cancelled: int
    failed: list[tuple[int, str]]


@dataclass(slots=True, frozen=True)
class BrokerExitCleanupResult:
    """Outcome from cancelling matching broker-side exit orders."""

    cancelled: int
    failed: list[tuple[str, str]]


@dataclass(slots=True)
class _BufferedOrderUpdate:
    """Represent a pending order update awaiting background flush."""

    order: OrderRecord | None
    updates: dict[str, Any]
    event_time: datetime
    trade_update: TradeUpdate


@dataclass(slots=True)
class _DeferredTerminalUpdate:
    order: OrderRecord
    buffered: list[_BufferedOrderUpdate]
    ready_at: datetime


@dataclass(slots=True)
class _TradeMatchContext:
    """Fingerprint extracted from an IB update used for fallback matching."""

    symbol: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    side: OrderSide | None = None
    total_quantity: float | None = None
    filled_quantity: float | None = None
    last_fill_quantity: float | None = None
    remaining_quantity: float | None = None
    avg_price: float | None = None
    last_price: float | None = None
    event_time: datetime | None = None
    event_time_is_precise: bool = False
    account: str | None = None


@dataclass(slots=True)
class _ExecutionFill:
    adapter_id: str
    adapter_execution_id: str
    adapter_metadata: Mapping[str, Any]
    fill_time: datetime
    quantity: float | None = None
    price: float | None = None
    commission: float | None = None
    realized_pnl: float | None = None
    currency: str | None = None
    symbol: str | None = None


class OrderExecutionService:
    """Coordinate order submissions, persistence, and event notifications."""

    def __init__(
        self,
        repository: OrderRepository,
        settings: OrdersServiceSettings,
        *,
        ib_client_factory: Callable[[], BrokerRunnerClient] | None = None,
        publisher: PubSubChannel | None = None,
        flush_interval: float = 2.5,
        ib_client_supervisor: BrokerClientSupervisor | None = None,
        redis_manager: object | None = None,
        market_auto_cancel_delay: float = 1.0,
        exposure_admission=None,
        guarded_runner_client=None,
        change_signals=None,
        assessment_gate=None,
    ) -> None:
        self._repository = repository
        self._exposure_admission = exposure_admission
        self._guarded_runner_client = guarded_runner_client
        self._change_signals = change_signals
        self._assessment_gate = assessment_gate
        from .lifecycle_events import OrderLifecycleEvents
        self._lifecycle_events = OrderLifecycleEvents(self)
        register_changes = getattr(repository, 'add_change_listener', None)
        if callable(register_changes):
            register_changes(self._lifecycle_events.notify)
        self._settings = settings
        self._ib_client_factory = ib_client_factory
        self._publisher = publisher
        self._copilot_notifications = CopilotNotifications(publisher)
        self._ib_client: BrokerRunnerClient | None = None
        self._broker_manifest_cache: Mapping[str, Any] | None = None
        self._ib_lock = asyncio.Lock()
        self._close_submission_lock = asyncio.Lock()
        self._ib_supervisor = ib_client_supervisor
        self._resubscription_registered = False
        self._pending_updates: dict[str, list[TradeUpdate]] = {}
        self._pending_updates_lock = asyncio.Lock()
        self._native_future_protection_lock = asyncio.Lock()
        self._pending_order_updates: dict[int, list[_BufferedOrderUpdate]] = {}
        self._pending_order_updates_lock = asyncio.Lock()
        self._deferred_terminal_updates: dict[int, _DeferredTerminalUpdate] = {}
        self._deferred_terminal_flush_tasks: dict[int, asyncio.Task[None]] = {}
        self._buffered_order_state: dict[int, OrderRecord] = {}
        self._flush_interval = max(float(flush_interval), 0.05)
        self._flush_event = asyncio.Event()
        self._flush_task: asyncio.Task[None] | None = None
        self._last_trade_event: dict[int, datetime] = {}
        self._fill_marker_cache: dict[int, OrderedDict[str, None]] = {}
        self._fill_marker_capacity = 32
        self._exec_match_cache: OrderedDict[tuple[str, str], int] = OrderedDict()
        self._exec_match_capacity = 512
        self._contextual_match_window = timedelta(minutes=20)
        self._contextual_match_window_cap = timedelta(hours=2)
        self._redis_manager = redis_manager  # type: ignore[assignment]
        self._unmatched_retry_tasks: dict[str, asyncio.Task] = {}
        self._unmatched_retry_delay = 5.0
        self._unmatched_retry_attempts = 10
        self._unmatched_warned: OrderedDict[str, float] = OrderedDict()
        self._unmatched_warned_capacity = 2048
        self._unmatched_retry_exhausted: set[str] = set()
        self._market_cancel_tasks: dict[int, asyncio.Task[None]] = {}
        configured_market_auto_cancel_delay = getattr(
            settings,
            "market_auto_cancel_delay_seconds",
            market_auto_cancel_delay,
        )
        self._market_auto_cancel_delay = max(
            float(configured_market_auto_cancel_delay), 0.0
        )
        self._market_cancel_identifier_timeout = max(
            self._market_auto_cancel_delay, 0.5
        )
        self._ib_time_zone = _IB_DEFAULT_TIMEZONE
        self._market_cancel_exhausted: set[int] = set()
        self._market_cancel_sync_attempted: set[int] = set()
        self._inflight_submission_ids: set[int] = set()
        self.active_submissions = 0
        self._zombie_monitor_task: asyncio.Task[None] | None = None
        self._ib_warmup_task: asyncio.Task[None] | None = None
        self._startup_reconcile_task: asyncio.Task[None] | None = None
        self._manual_sync_task: asyncio.Task[None] | None = None
        self._manual_sync_job_id: str | None = None
        self._manual_sync_lock = asyncio.Lock()
        self._ib_connection_listener_client: Any | None = None
        configured_zombie_age_threshold = getattr(
            settings,
            "zombie_order_age_threshold_seconds",
            max(self._market_auto_cancel_delay * 5.0, 15.0),
        )
        self._zombie_age_threshold = max(
            float(configured_zombie_age_threshold), self._market_auto_cancel_delay
        )
        self._ib_gateway_auto_restart_enabled = bool(
            getattr(settings, "ib_gateway_auto_restart_enabled", False)
        )
        self._ib_gateway_auto_restart_min_failures = max(
            1,
            int(getattr(settings, "ib_gateway_auto_restart_min_failures", 6) or 6),
        )
        self._ib_gateway_auto_restart_cooldown_seconds = max(
            0.0,
            float(
                getattr(settings, "ib_gateway_auto_restart_cooldown_seconds", 300.0)
                or 300.0
            ),
        )
        self._ib_gateway_auto_restart_pending_order_threshold = max(
            0,
            int(
                getattr(settings, "ib_gateway_auto_restart_pending_order_threshold", 0)
                or 0
            ),
        )
        restart_base_url = (
            str(getattr(settings, "ib_gateway_restart_base_url", "") or "")
            .strip()
            .rstrip("/")
        )
        self._ib_gateway_restart_base_url = restart_base_url or None
        self._ib_gateway_failure_streak = 0
        self._ib_gateway_last_restart_monotonic = 0.0
        self._ib_gateway_restart_lock = asyncio.Lock()
        max_age_seconds = max(
            float(getattr(settings, "max_unmatched_update_age_seconds", 0.0) or 0.0),
            0.0,
        )
        self._max_unmatched_update_window = (
            timedelta(seconds=max_age_seconds) if max_age_seconds > 0 else None
        )
        self._last_broker_sync_started_at: datetime | None = None
        self._transient_terminal_status_grace = timedelta(
            seconds=_TRANSIENT_TERMINAL_STATUS_GRACE_SECONDS
        )
        self._transient_market_terminal_status_grace = timedelta(
            seconds=_TRANSIENT_MARKET_TERMINAL_STATUS_GRACE_SECONDS
        )

    @staticmethod
    def _is_terminal_order_status(status: OrderStatus | None) -> bool:
        return status in {
            OrderStatus.REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.FILLED,
            OrderStatus.INACTIVE,
        }

    @staticmethod
    def _looks_like_ib_gateway_failure(exc: Exception) -> bool:
        text = str(exc or "").strip().lower()
        if not text:
            return False
        return any(
            token in text
            for token in (
                "unable to connect to ib gateway",
                "connection refused",
                "timeout",
                "timed out",
                "not connected",
                "gateway",
            )
        )

    async def _count_stuck_risk_orders(self) -> int:
        try:
            open_orders = await self._repository.list_open_orders()
        except Exception:
            return 0
        active_statuses = {
            OrderStatus.PENDING_SUBMIT,
            OrderStatus.SUBMITTED,
            OrderStatus.PRESUBMITTED,
        }
        count = 0
        for order in open_orders:
            if order.order_source is not OrderSource.RISK:
                continue
            if not self._is_market_order_type(order.order_type):
                continue
            if order.status not in active_statuses:
                continue
            if (order.filled_quantity or 0.0) > 0:
                continue
            count += 1
        return count

    async def _handle_ib_gateway_failure(self, exc: Exception, *, context: str) -> None:
        if not self._looks_like_ib_gateway_failure(exc):
            self._ib_gateway_failure_streak = 0
            return
        self._ib_gateway_failure_streak += 1
        stuck_orders = await self._count_stuck_risk_orders()
        LOGGER.error(
            "Broker runner reported a broker connectivity failure during %s; streak=%s stuck_risk_orders=%s auto_restart=%s",
            context,
            self._ib_gateway_failure_streak,
            stuck_orders,
            self._ib_gateway_auto_restart_enabled,
            extra={
                "event": "orders.broker_runner.connection_failure",
                "context": context,
                "failure_streak": self._ib_gateway_failure_streak,
                "stuck_risk_orders": stuck_orders,
                "auto_restart_enabled": self._ib_gateway_auto_restart_enabled,
            },
        )
        await self._maybe_restart_ib_gateway(context=context, stuck_orders=stuck_orders)

    async def _maybe_restart_ib_gateway(
        self, *, context: str, stuck_orders: int
    ) -> None:
        if not self._ib_gateway_auto_restart_enabled:
            return
        if not self._ib_gateway_restart_base_url:
            return
        if self._ib_gateway_failure_streak < self._ib_gateway_auto_restart_min_failures:
            return
        if stuck_orders < self._ib_gateway_auto_restart_pending_order_threshold:
            return
        async with self._ib_gateway_restart_lock:
            now_monotonic = time.monotonic()
            if (
                self._ib_gateway_last_restart_monotonic > 0
                and now_monotonic - self._ib_gateway_last_restart_monotonic
                < self._ib_gateway_auto_restart_cooldown_seconds
            ):
                return
            url = (
                f"{self._ib_gateway_restart_base_url}/system/runtime/ib-gateway/restart"
            )
            try:
                result = await invoke_runtime_action(
                    url,
                    timeout=360.0,
                    payload={
                        "reason": f"orders_ib_gateway_failure:{context}",
                        "source": "orders:auto-recovery",
                    },
                )
                if not result["succeeded"]:
                    LOGGER.error(
                        "IB gateway auto-restart request failed with status %s",
                        result["status_code"],
                        extra={
                            "event": "orders.ib_gateway.restart_failed",
                            "context": context,
                            "status_code": result["status_code"],
                        },
                    )
                    return
            except Exception:
                LOGGER.exception(
                    "IB gateway auto-restart request failed",
                    extra={
                        "event": "orders.ib_gateway.restart_failed",
                        "context": context,
                    },
                )
                return
            self._ib_gateway_last_restart_monotonic = now_monotonic
            LOGGER.error(
                "Triggered IB gateway auto-restart after repeated connectivity failures",
                extra={
                    "event": "orders.ib_gateway.restart_triggered",
                    "context": context,
                    "failure_streak": self._ib_gateway_failure_streak,
                    "stuck_risk_orders": stuck_orders,
                },
            )

    def _reset_ib_gateway_failure_streak(self) -> None:
        self._ib_gateway_failure_streak = 0

    def _order_has_trade_activity(self, order: OrderRecord) -> bool:
        if self._order_has_execution_history(order):
            return True
        if self._is_terminal_order_status(order.status):
            return True
        remaining_quantity = self._safe_float(
            getattr(order, "remaining_quantity", None)
        )
        if remaining_quantity is not None and abs(remaining_quantity) > 1e-9:
            return True
        return False

    def _order_has_execution_history(self, order: OrderRecord) -> bool:
        if order.status is OrderStatus.FILLED:
            return True
        if order.executed_at is not None:
            return True
        for field_name in (
            "filled_quantity",
            "fill_price",
            "avg_fill_price",
            "commission",
            "pnl",
            "realized_pnl",
            "unrealized_pnl",
        ):
            value = self._safe_float(getattr(order, field_name, None))
            if value is not None and abs(value) > 1e-9:
                return True
        return False

    def _is_empty_terminal_order(self, order: OrderRecord) -> bool:
        if not self._is_terminal_order_status(order.status):
            return False
        if self._order_has_execution_history(order):
            return False
        remaining_quantity = self._safe_float(
            getattr(order, "remaining_quantity", None)
        )
        if remaining_quantity is not None and remaining_quantity > 1e-9:
            return False
        return True

    async def _can_reassign_adapter_order_id(
        self,
        *,
        existing: OrderRecord,
        target: OrderRecord,
        identifier: str,
    ) -> bool:
        if existing.id is None or target.id is None:
            return False

        existing_identifier = self._normalise_identifier(existing.adapter_order_id)
        if existing_identifier is None or existing_identifier != identifier:
            return False

        existing_symbol = self._normalize_symbol_for_match(existing.symbol)
        target_symbol = self._normalize_symbol_for_match(target.symbol)
        if existing_symbol and target_symbol and existing_symbol != target_symbol:
            return False

        existing_account = self._normalize_account(existing.account)
        target_account = self._normalize_account(target.account)
        if existing_account and target_account and existing_account != target_account:
            return False

        existing_time = self._ensure_aware_datetime(
            existing.executed_at or existing.order_timestamp or existing.created_at
        )
        target_time = self._ensure_aware_datetime(
            target.executed_at or target.order_timestamp or target.created_at
        )
        if (
            self._is_terminal_order_status(existing.status)
            and target.status
            in {
                OrderStatus.SUBMITTED,
                OrderStatus.PENDING_SUBMIT,
                OrderStatus.PRESUBMITTED,
                OrderStatus.UNKNOWN,
                OrderStatus.FILLED,
            }
            and self._normalise_identifier(target.adapter_order_ref) is None
            and existing_time is not None
            and target_time is not None
            and (target_time - existing_time).total_seconds() >= 1800
        ):
            return True

        if (
            existing.side is not None
            and target.side is not None
            and existing.side != target.side
        ):
            return False

        if self._order_has_trade_activity(existing):
            return False

        try:
            fills = await self._repository.list_fills_for_order(existing.id)
        except Exception:
            fills = []
        if fills:
            return False

        existing_time = self._ensure_aware_datetime(
            existing.order_timestamp or existing.created_at
        )
        target_time = self._ensure_aware_datetime(
            target.order_timestamp or target.created_at
        )
        if existing_time is not None and target_time is not None:
            delta_seconds = abs((existing_time - target_time).total_seconds())
            if delta_seconds > 300:
                return False

        return True

    def _reuse_reassignment_reason(
        self,
        *,
        existing: OrderRecord,
        target: OrderRecord,
        identifier: str,
        target_perm_id: str | None = None,
    ) -> str | None:
        """Return a reason when a conflicting adapter order id can be safely reused."""

        if existing.id is None or target.id is None or existing.id == target.id:
            return None

        existing_identifier = self._normalise_identifier(existing.adapter_order_id)
        if existing_identifier is None or existing_identifier != identifier:
            return None

        existing_account = self._normalize_account(existing.account)
        target_account = self._normalize_account(target.account)
        if existing_account and target_account and existing_account != target_account:
            return None

        existing_perm = self._normalise_identifier(existing.adapter_order_ref)
        target_perm = self._normalise_identifier(target_perm_id or target.adapter_order_ref)
        target_client = self._normalise_identifier(target.client_order_id)
        active_target_statuses = {
            OrderStatus.SUBMITTED,
            OrderStatus.PENDING_SUBMIT,
            OrderStatus.PRESUBMITTED,
            OrderStatus.UNKNOWN,
        }
        terminal_statuses = {
            OrderStatus.REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.FILLED,
            OrderStatus.INACTIVE,
        }
        if target.status not in active_target_statuses:
            # Filled updates can arrive before adapter_order_id has been rebound to
            # the new order; allow reassignment when permId confirms identity.
            if not (target_perm is not None and target.status in terminal_statuses):
                return None

        existing_has_execution_history = self._order_has_execution_history(existing)
        existing_empty_terminal = self._is_empty_terminal_order(existing)

        existing_time = self._ensure_aware_datetime(
            existing.order_timestamp or existing.created_at
        )
        target_time = self._ensure_aware_datetime(
            target.order_timestamp or target.created_at
        )
        if (
            existing_time is not None
            and target_time is not None
            and target_time + timedelta(seconds=5) < existing_time
        ):
            return None
        if existing_time is None or target_time is None:
            return None
        delta_seconds = (target_time - existing_time).total_seconds()
        existing_terminal = self._is_terminal_order_status(existing.status) or (
            existing.executed_at is not None
        )

        # Standard near-simultaneous handoff path.
        if abs(delta_seconds) <= 30:
            if not existing_terminal:
                return None
            if existing_perm and target_perm and existing_perm != target_perm:
                return "perm_mismatch_reuse"
            return None

        # Broker can recycle orderId for a new order before permId is observed
        # on the incoming target. Allow rebinding when the old owner is terminal
        # and temporally older than the target.
        if delta_seconds > 30 and existing_terminal:
            existing_symbol = self._normalize_symbol_for_match(existing.symbol)
            target_symbol = self._normalize_symbol_for_match(target.symbol)
            cross_symbol_recycle = bool(
                existing_symbol and target_symbol and existing_symbol != target_symbol
            )
            if target.status in active_target_statuses:
                if existing_empty_terminal and delta_seconds >= 30:
                    return "empty_terminal_order_id_recycled_active_target"
                if cross_symbol_recycle and delta_seconds >= 900:
                    return "cross_symbol_terminal_order_id_recycled_active_target"
                if cross_symbol_recycle and existing_has_execution_history:
                    return None
                if not existing_has_execution_history and delta_seconds <= 300:
                    return "stale_unfilled_reuse"
                if existing_has_execution_history:
                    if (
                        target_perm is not None
                        and existing_perm is not None
                        and existing_perm != target_perm
                        and delta_seconds >= 1800
                    ):
                        return "terminal_order_id_recycled_active_target_perm_mismatch"
                    if target_client is not None and delta_seconds >= 1800:
                        return "terminal_order_id_recycled_active_target_client_ref"
                    return None
                # Broker order ids can be recycled quickly after reconnect.
                # For older terminal orders, allow rebinding to the newer
                # active target so fills are not attached to stale rows.
                if delta_seconds >= 900 and (
                    target_perm is None
                    or existing_perm is None
                    or existing_perm != target_perm
                ):
                    return "terminal_order_id_recycled_active_target"
                # A new submission can stay in Submitted briefly while IB has
                # already recycled the numeric orderId from an older filled
                # order. If the prior owner is materially older, release the
                # stale binding before the first execution/fill event is
                # matched, otherwise the new fill can be attached to the old
                # record and leave the fresh order without commission/fill data.
                if target_perm is None and delta_seconds >= 1800:
                    return "terminal_order_id_recycled_active_target"
                return None
            if existing_perm and target_perm and existing_perm == target_perm:
                return None
            if cross_symbol_recycle and delta_seconds >= 900:
                return "cross_symbol_terminal_order_id_recycled"
            if (
                existing_empty_terminal
                and target.status in terminal_statuses
                and delta_seconds >= 30
            ):
                return "empty_terminal_order_id_recycled_terminal_target"
            return "terminal_order_id_recycled"

        return None

    def _fill_reassignment_reason(
        self,
        *,
        existing_order: OrderRecord,
        target_order: OrderRecord,
        fill_time: datetime | None,
    ) -> str | None:
        """Return a reason when an exec fill can be reassigned to another order."""

        if existing_order.id is None or target_order.id is None:
            return None
        if existing_order.id == target_order.id:
            return "same_order"

        existing_symbol = self._normalize_symbol_for_match(existing_order.symbol)
        target_symbol = self._normalize_symbol_for_match(target_order.symbol)
        if existing_symbol and target_symbol and existing_symbol != target_symbol:
            return None

        side_mismatch = (
            existing_order.side is not None
            and target_order.side is not None
            and existing_order.side != target_order.side
        )

        existing_account = self._normalize_account(existing_order.account)
        target_account = self._normalize_account(target_order.account)
        if existing_account and target_account and existing_account != target_account:
            return None

        if side_mismatch:
            return None

        if fill_time is None:
            return None
        fill_ts = self._ensure_aware_datetime(fill_time)
        existing_time = self._ensure_aware_datetime(
            existing_order.executed_at
            or existing_order.order_timestamp
            or existing_order.created_at
        )
        target_time = self._ensure_aware_datetime(
            target_order.executed_at
            or target_order.order_timestamp
            or target_order.created_at
        )
        if fill_ts is None or existing_time is None or target_time is None:
            return None

        existing_delta = abs((fill_ts - existing_time).total_seconds())
        target_delta = abs((fill_ts - target_time).total_seconds())
        # Reassign only when the incoming order is materially closer in time.
        if target_delta + 30.0 < existing_delta:
            return "target_closer_to_fill_time"

        return None

    async def _monitor_zombie_orders(self) -> None:
        await self._lifecycle_events.run()

    @staticmethod
    def _merge_notes(existing: str | None, addition: str | None) -> str | None:
        """Combine an existing note with an additional message."""

        existing_text = (existing or "").strip()
        addition_text = (addition or "").strip()

        if not addition_text:
            return existing_text or None

        if not existing_text:
            return addition_text

        existing_lower = existing_text.lower()
        addition_lower = addition_text.lower()
        if addition_lower in existing_lower:
            return existing_text

        return f"{existing_text} | {addition_text}"

    def _register_fill_marker(self, order_id: int, marker: str) -> bool:
        """Record a fill marker and indicate whether it represents a new fill."""

        cache = self._fill_marker_cache.setdefault(order_id, OrderedDict())
        if marker in cache:
            cache.move_to_end(marker)
            return False
        cache[marker] = None
        while len(cache) > self._fill_marker_capacity:
            cache.popitem(last=False)
        return True

    def _clear_fill_markers(self, order_id: int) -> None:
        """Discard cached fill markers for an order once it reaches a terminal state."""

        self._fill_marker_cache.pop(order_id, None)

    def _register_unmatched_warning(self, key: str) -> bool:
        cache = self._unmatched_warned
        if key in cache:
            cache.move_to_end(key)
            return False
        cache[key] = time.monotonic()
        while len(cache) > self._unmatched_warned_capacity:
            cache.popitem(last=False)
        return True

    def _build_unmatched_signature(
        self,
        update: TradeUpdate,
        context: "_TradeMatchContext",
        symbols: Sequence[str] | None,
        account: str | None,
    ) -> str | None:
        parts: list[str] = []
        if context.event_time is not None:
            parts.append(f"t={context.event_time.isoformat()}")
        if account:
            parts.append(f"a={account}")
        if symbols:
            symbol_token = ",".join(sorted(str(sym) for sym in symbols if sym))
            if symbol_token:
                parts.append(f"s={symbol_token}")
        qty = self._safe_float(getattr(update, "last_fill_quantity", None))
        if qty is not None and abs(qty) > 1e-9:
            parts.append(f"q={qty:.6f}")
        price = self._safe_float(getattr(update, "last_fill_price", None))
        if price is None:
            price = self._safe_float(getattr(update, "avg_fill_price", None))
        if price is not None and abs(price) > 1e-9:
            parts.append(f"p={price:.6f}")
        if not parts:
            return None
        return "|".join(parts)

    def _trade_update_cutoff_timestamp(self) -> datetime | None:
        window = getattr(self, "_max_unmatched_update_window", None)
        if window is None or window <= timedelta(0):
            return None
        return datetime.now(timezone.utc) - window

    def _is_trade_update_stale(
        self,
        update: TradeUpdate,
        context: _TradeMatchContext | None = None,
    ) -> tuple[bool, datetime | None, datetime | None]:
        window = getattr(self, "_max_unmatched_update_window", None)
        if window is None or window <= timedelta(0):
            return False, None, None
        event_time: datetime | None = None
        if context is not None and context.event_time is not None:
            event_time = self._ensure_aware_datetime(context.event_time)
        if event_time is None:
            event_time = self._ensure_aware_datetime(update.event_time)
        if event_time is None:
            return False, None, None
        cutoff = datetime.now(timezone.utc) - window
        return event_time < cutoff, event_time, cutoff

    def _release_exec_match(
        self,
        adapter_id: str,
        adapter_execution_id: str | None,
        *,
        expected_order_id: int | None = None,
    ) -> None:
        if not adapter_execution_id:
            return
        cache_key = (adapter_id, adapter_execution_id)
        current = self._exec_match_cache.get(cache_key)
        if (
            expected_order_id is not None
            and current is not None
            and current != expected_order_id
        ):
            return
        self._exec_match_cache.pop(cache_key, None)

    @staticmethod
    def _boolish(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if value is None:
            return None
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
        return None

    def _is_reduce_only_submission(self, submission: OrderSubmission | None) -> bool:
        if submission is None:
            return False
        if self._boolish(submission.reduce_only) is True:
            return True
        effect = self._normalise_position_effect(submission.position_effect)
        raw_payload = submission.raw_payload
        containers = [raw_payload] if isinstance(raw_payload, Mapping) else []
        if containers and isinstance(raw_payload.get("metadata"), Mapping):
            containers.append(raw_payload["metadata"])
        # A partial close explicitly has close_position=false and reduce_only=true.
        # False flags must not hide an independently declared close-only constraint.
        for container in containers:
            if any(self._boolish(container.get(key)) is True for key in (
                "close_position", "closePosition", "reduce_only", "reduceOnly"
            )):
                return True
            effect = effect or self._normalise_position_effect(
                container.get("position_effect") or container.get("positionEffect")
            )
        return effect in {PositionEffect.CLOSE, PositionEffect.REDUCE}

    async def _enforce_global_risk_gate(self, submission: OrderSubmission | None = None) -> None:
        if self._is_reduce_only_submission(submission):
            return
        try:
            client = await self._ensure_ib_client()
            await client.check_trading_gate()
        except (httpx.TransportError, BrokerConnectionError) as exc:
            LOGGER.warning("Broker execution preflight unavailable (%s)", type(exc).__name__)
            raise BrokerPreflightUnavailable(
                "Broker execution service is unavailable. The order was not sent."
            ) from exc

    @staticmethod
    def _decode_redis_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="ignore").strip()
        return str(value).strip()

    @staticmethod
    def _extract_fill_marker(message: Mapping[str, Any] | None) -> str | None:
        """Derive a stable identifier for a fill event to prevent double counting."""

        if not isinstance(message, Mapping):
            return None

        def _stringify(value: Any) -> str | None:
            if value in (None, ""):
                return None
            text = str(value).strip()
            return text or None

        def _marker_from_payload(
            execution: Mapping[str, Any] | None,
            commission_report: Mapping[str, Any] | None,
        ) -> str | None:
            if isinstance(commission_report, Mapping):
                adapter_execution_id = _stringify(commission_report.get("execId"))
                if adapter_execution_id:
                    return f"commission:{adapter_execution_id}"

            if isinstance(execution, Mapping):
                adapter_execution_id = _stringify(execution.get("execId"))
                if adapter_execution_id:
                    return f"execution:{adapter_execution_id}"

                perm_id = _stringify(execution.get("permId"))
                if perm_id:
                    return f"perm:{perm_id}"

                order_id = _stringify(execution.get("orderId"))
                cumulative = _stringify(execution.get("cumQty"))
                if order_id and cumulative:
                    avg_price = _stringify(execution.get("avgPrice"))
                    marker = f"order:{order_id}|cum:{cumulative}"
                    if avg_price:
                        marker += f"|avg:{avg_price}"
                    return marker

            if isinstance(commission_report, Mapping):
                perm_id = _stringify(commission_report.get("permId"))
                if perm_id:
                    return f"commissionPerm:{perm_id}"
            return None

        fill_section = message.get("fill")
        if isinstance(fill_section, Mapping):
            marker = _marker_from_payload(
                fill_section.get("execution")
                if isinstance(fill_section.get("execution"), Mapping)
                else None,
                fill_section.get("commissionReport")
                if isinstance(fill_section.get("commissionReport"), Mapping)
                else None,
            )
            if marker:
                return marker

        return _marker_from_payload(
            message.get("execution")
            if isinstance(message.get("execution"), Mapping)
            else None,
            message.get("commissionReport")
            if isinstance(message.get("commissionReport"), Mapping)
            else None,
        )

    def _normalise_side(self, side: OrderSide | str) -> OrderSide:
        if isinstance(side, OrderSide):
            return side
        try:
            return OrderSide(str(side).strip().upper())
        except ValueError as exc:
            raise OrderExecutionError(f"unsupported order side: {side}") from exc

    def _normalise_order_type(self, order_type: OrderType | str) -> OrderType:
        if isinstance(order_type, OrderType):
            return order_type
        text = str(order_type).strip().upper()
        try:
            return OrderType(text)
        except ValueError as exc:
            raise OrderExecutionError(f"unsupported order type: {order_type}") from exc

    @staticmethod
    def _is_market_order_type(order_type: OrderType | str | None) -> bool:
        if isinstance(order_type, OrderType):
            return order_type is OrderType.MARKET
        if order_type is None:
            return False
        return str(order_type).strip().upper() == OrderType.MARKET.value

    def _normalise_order_source(
        self, source: OrderSource | str | None
    ) -> OrderSource | None:
        if source is None or isinstance(source, OrderSource):
            return source
        text = str(source).strip().lower()
        try:
            return OrderSource(text)
        except ValueError:
            LOGGER.debug("Unknown order source received: %s", source)
            return None

    def _normalise_position_effect(
        self, value: PositionEffect | str | None
    ) -> PositionEffect | None:
        if value is None or isinstance(value, PositionEffect):
            return value
        text = str(value).strip().upper()
        if not text:
            return None
        aliases = {
            "O": PositionEffect.OPEN,
            "OPEN": PositionEffect.OPEN,
            "ENTRY": PositionEffect.OPEN,
            "C": PositionEffect.CLOSE,
            "CLOSE": PositionEffect.CLOSE,
            "CLOSED": PositionEffect.CLOSE,
            "EXIT": PositionEffect.CLOSE,
            "REDUCE": PositionEffect.REDUCE,
            "REDUCE_ONLY": PositionEffect.REDUCE,
            "REDUCEONLY": PositionEffect.REDUCE,
            "REVERSE": PositionEffect.REVERSE,
            "UNKNOWN": PositionEffect.UNKNOWN,
        }
        return aliases.get(text)

    def _declared_position_effect_from_order_payload(
        self, order: OrderRecord
    ) -> PositionEffect | None:
        """Resolve intent with filled account-position evidence when available."""
        return resolve_executed_position_effect(order)

    def _infer_position_effect_from_order_payload(
        self,
        order: OrderRecord,
        *,
        prefer_unknown: bool = False,
    ) -> PositionEffect | None:
        declared = self._declared_position_effect_from_order_payload(order)
        if declared is not None:
            return declared
        explicit = self._normalise_position_effect(order.position_effect)
        if explicit is not None:
            return explicit
        for container in self._iter_order_payload_mappings(order):
            execution_kind = self._metadata_text(
                container, "execution_kind", "executionKind"
            )
            if execution_kind and execution_kind.strip().lower() == "exit":
                return PositionEffect.CLOSE
            if self._metadata_text(container, "exit_id", "exitId"):
                return PositionEffect.CLOSE
            if self._boolish(container.get("close_position")) is True:
                return PositionEffect.CLOSE
            reduce_value = (
                container.get("reduce_only")
                if "reduce_only" in container
                else container.get("reduceOnly")
            )
            if self._boolish(reduce_value) is True:
                return PositionEffect.REDUCE
        return PositionEffect.UNKNOWN if prefer_unknown else None

    def _normalise_runtime_order_source(self, source: str | None) -> OrderSource | None:
        text = str(source or "").strip().lower()
        if text == "studio":
            return OrderSource.STRATEGY
        return self._normalise_order_source(text or None)

    @staticmethod
    def _metadata_text(metadata: Mapping[str, Any], *keys: str) -> str | None:
        for key in keys:
            value = metadata.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if text:
                return text
        return None

    def _iter_order_payload_mappings(
        self, order: OrderRecord
    ) -> list[Mapping[str, Any]]:
        raw_payload = order.raw_payload
        if not isinstance(raw_payload, Mapping):
            return []
        containers: list[Mapping[str, Any]] = [raw_payload]
        metadata = raw_payload.get("metadata")
        if isinstance(metadata, Mapping):
            containers.append(metadata)
        return containers

    def _order_is_exit_submission(self, order: OrderRecord | None) -> bool:
        if order is None:
            return False
        effect = self._infer_position_effect_from_order_payload(order)
        if effect in {
            PositionEffect.CLOSE,
            PositionEffect.REDUCE,
            PositionEffect.REVERSE,
        }:
            return True
        if effect is PositionEffect.OPEN:
            return False
        raw_payload = order.raw_payload
        if not isinstance(raw_payload, Mapping):
            return False
        containers: list[Mapping[str, Any]] = [raw_payload]
        metadata = raw_payload.get("metadata")
        if isinstance(metadata, Mapping):
            containers.append(metadata)
        for container in containers:
            execution_kind = self._metadata_text(
                container,
                "execution_kind",
                "executionKind",
            )
            if execution_kind and execution_kind.strip().lower() == "exit":
                return True
            if self._metadata_text(container, "exit_id", "exitId"):
                return True
            close_flag = self._boolish(container.get("close_position"))
            if close_flag is True:
                return True
            reduce_flag = self._boolish(
                container.get("reduce_only")
                if "reduce_only" in container
                else container.get("reduceOnly")
            )
            if reduce_flag is True:
                return True
        notes = str(order.notes or "").strip().lower()
        if "strategy_exit" in notes or "exit_signal" in notes or "exit rule:" in notes:
            return True
        return False

    async def _find_pending_exit_order(
        self,
        *,
        symbol: str,
        account: str | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
        exclude_command_id: str | None = None,
    ) -> OrderRecord | None:
        normalized_symbol = (symbol or "").strip().upper()
        normalized_account = self._normalize_account(account)
        normalized_local_symbol = str(local_symbol or "").strip().upper()
        excluded = self._normalise_identifier(exclude_command_id)
        for order in await self._repository.list_open_orders():
            order_symbol = (order.symbol or "").strip().upper()
            if normalized_symbol and order_symbol != normalized_symbol:
                continue
            if normalized_account:
                order_account = self._normalize_account(order.account)
                if order_account and order_account != normalized_account:
                    continue
            if excluded:
                command_id = self._normalise_identifier(order.command_id)
                if command_id == excluded:
                    continue
            if contract_id is not None or normalized_local_symbol:
                order_contract_id: int | None = None
                order_local_symbol: str | None = None
                for payload in self._iter_order_payload_mappings(order):
                    if order_contract_id is None:
                        order_contract_id = self._safe_int(
                            self._metadata_text(
                                payload,
                                "contract_id",
                                "contractId",
                                "ib_contract_id",
                                "ibContractId",
                            )
                        )
                    if order_local_symbol is None:
                        order_local_symbol = self._metadata_text(
                            payload,
                            "local_symbol",
                            "localSymbol",
                            "ib_local_symbol",
                            "ibLocalSymbol",
                        )
                if contract_id is not None and order_contract_id != contract_id:
                    continue
                if normalized_local_symbol and (
                    str(order_local_symbol or "").strip().upper() != normalized_local_symbol
                ):
                    continue
            if self._order_is_exit_submission(order):
                return order
        return None

    async def _load_open_position(
        self,
        *,
        symbol: str,
        account: str | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
    ) -> Any:
        client = await self._ensure_ib_client()
        try:
            positions = await client.get_positions()
        except Exception as exc:
            raise OrderExecutionError(
                "Failed to load current positions for exit signal"
            ) from exc
        normalized_symbol = (symbol or "").strip().upper()
        normalized_account = self._normalize_account(account)
        normalized_local_symbol = str(local_symbol or "").strip().upper()
        matches: list[Any] = []
        for position in positions:
            if normalized_account:
                position_account = self._normalize_account(
                    getattr(position, "account", None)
                )
                if position_account != normalized_account:
                    continue
            if contract_id is not None:
                position_contract_id = self._safe_int(
                    getattr(position, "contract_id", None)
                )
                if position_contract_id != contract_id:
                    continue
            if normalized_local_symbol:
                position_local_symbol = (
                    str(getattr(position, "local_symbol", "") or "").strip().upper()
                )
                if position_local_symbol != normalized_local_symbol:
                    continue
            symbol_candidates = {
                str(getattr(position, "symbol", "") or "").strip().upper(),
                str(getattr(position, "local_symbol", "") or "").strip().upper(),
            }
            symbol_candidates.discard("")
            if normalized_symbol not in symbol_candidates:
                continue
            quantity = self._safe_float(getattr(position, "position", None))
            if quantity is None or abs(quantity) <= 1e-9:
                continue
            matches.append(position)
        if not matches:
            return None
        if len(matches) > 1:
            raise OrderExecutionError(
                f"multiple_open_contracts_match_symbol:{normalized_symbol}"
            )
        return matches[0]

    @staticmethod
    def _intent_order_type(value: str) -> OrderType:
        normalized = str(value or "").strip().lower()
        mapping = {
            "market": OrderType.MARKET,
            "limit": OrderType.LIMIT,
            "stop": OrderType.STOP,
            "stop_limit": OrderType.STOP_LIMIT,
        }
        order_type = mapping.get(normalized)
        if order_type is None:
            raise OrderExecutionError(f"unsupported order intent type: {value}")
        return order_type

    def _normalise_exchange(
        self, symbol: str, sec_type: str, exchange: str | None
    ) -> str:
        normalized_exchange = (exchange or "").strip().upper()
        normalized_sec_type = sec_type.strip().upper()
        if normalized_sec_type == "FUT":
            symbol_key = symbol.strip().upper()
            if _matches_index_future(symbol_key):
                resolved_exchange = normalize_index_future_exchange(
                    symbol_key, normalized_exchange or None
                )
                if resolved_exchange:
                    return resolved_exchange
        return normalized_exchange or (
            self._settings.default_future_exchange
            if normalized_sec_type == "FUT"
            else self._settings.default_stock_exchange
        )

    @property
    def repository(self) -> OrderRepository:
        """Expose the underlying repository for read-only access."""

        return self._repository

    async def startup(self) -> None:
        """Prepare the service for handling requests."""

        supervisor = self._ib_supervisor
        if supervisor is not None and not self._resubscription_registered:
            supervisor.add_resub_task(self._resubscribe_after_reconnect)
            self._resubscription_registered = True
        if self._ib_warmup_task is None:
            self._ib_warmup_task = asyncio.create_task(
                self._warmup_ib_client(), name="orders_ib_warmup"
            )
        self._ensure_flush_task()
        if self._zombie_monitor_task is None:
            self._zombie_monitor_task = asyncio.create_task(
                self._monitor_zombie_orders(), name="zombie_order_monitor"
            )
        if self._startup_reconcile_task is None or self._startup_reconcile_task.done():
            self._startup_reconcile_task = asyncio.create_task(
                self._reconcile_market_timeouts_on_startup(),
                name="orders_startup_reconcile",
            )

    async def backfill_missing_trade_attributions(
        self, *, refresh_all: bool = False
    ) -> int:
        target_records = await self._repository.list_filled_orders_for_attribution(
            only_missing=not refresh_all
        )
        if not target_records:
            return 0
        if refresh_all:
            records = target_records
        else:
            records = await self._repository.list_filled_orders_for_attribution(
                only_missing=False
            )
        records = await self._without_delivery_stock_orders(records)
        eligible = {record.id for record in records}
        target_records = [record for record in target_records if record.id in eligible]
        attributions = build_close_order_attributions(
            [self._to_filled_order_snapshot(record) for record in records]
        )
        updated = 0
        for record in target_records:
            if record.id is None:
                continue
            attribution = attributions.get(str(record.id))
            if await self._persist_trade_attribution(record, attribution):
                updated += 1
        return updated

    async def shutdown(self) -> None:
        """Release resources held by the service."""
        if self._assessment_gate is not None:await self._assessment_gate.close()
        await self._copilot_notifications.close()

        warmup_task = self._ib_warmup_task
        self._ib_warmup_task = None
        if warmup_task is not None:
            warmup_task.cancel()
            try:
                await warmup_task
            except asyncio.CancelledError:
                pass
        reconcile_task = self._startup_reconcile_task
        self._startup_reconcile_task = None
        if reconcile_task is not None:
            reconcile_task.cancel()
            try:
                await reconcile_task
            except asyncio.CancelledError:
                pass
        manual_sync_task = self._manual_sync_task
        self._manual_sync_task = None
        self._manual_sync_job_id = None
        if manual_sync_task is not None:
            manual_sync_task.cancel()
            try:
                await manual_sync_task
            except asyncio.CancelledError:
                pass
        task = self._flush_task
        self._flush_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        zombie_task = self._zombie_monitor_task
        self._zombie_monitor_task = None
        if zombie_task is not None:
            zombie_task.cancel()
            try:
                await zombie_task
            except asyncio.CancelledError:
                pass

        await self._flush_order_updates()

        unmatched_tasks = list(self._unmatched_retry_tasks.values())
        for pending in unmatched_tasks:
            pending.cancel()
        await asyncio.gather(*unmatched_tasks, return_exceptions=True)
        self._unmatched_retry_tasks.clear()

        for timeout in list(self._market_cancel_tasks.values()):
            timeout.cancel()
            try:
                await timeout
            except asyncio.CancelledError:
                pass
        self._market_cancel_tasks.clear()

        supervisor = self._ib_supervisor
        client = self._ib_client
        self._ib_client = None
        if client is not None:
            self._remove_ib_connection_listener(client)
        if supervisor is not None:
            try:
                await supervisor.stop()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to stop IB client supervisor during shutdown")
        elif client is not None:
            try:
                setter = getattr(client, "set_trade_update_handler", None)
                if callable(setter):
                    setter(None)
                await client.disconnect()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to disconnect IB client during shutdown")

    async def submit_order_intent(self, intent: RuntimeOrderIntent) -> OrderRecord:
        """Submit a standardized OrderIntent through the normal order path."""


        metadata = dict(intent.metadata or {})
        metadata_exec_plan_id = self._metadata_text(
            metadata, "exec_plan_id", "execPlanId"
        )
        metadata_sim_run_id = self._metadata_text(metadata, "sim_run_id", "simRunId")
        metadata_position_effect = self._metadata_text(
            metadata, "position_effect", "positionEffect"
        )
        metadata_account = self._metadata_text(metadata, "account")
        metadata_exchange = self._metadata_text(metadata, "exchange")
        metadata_currency = self._metadata_text(metadata, "currency")
        metadata_sec_type = (
            self._metadata_text(metadata, "sec_type", "secType") or "STK"
        )
        metadata_notes = self._metadata_text(metadata, "notes", "note")
        position_qty: float | None = self._safe_float(
            metadata.get("current_position")
            if "current_position" in metadata
            else metadata.get("currentPosition")
        )
        if position_qty is None:
            position_qty = self._safe_float(metadata.get("position"))
        if position_qty is None:
            try:
                local_symbol = self._metadata_text(
                    metadata, "local_symbol", "localSymbol"
                ) or intent.local_symbol
                contract_id = self._safe_int(
                    self._metadata_text(
                        metadata,
                        "contract_id",
                        "contractId",
                        "ib_contract_id",
                        "ibContractId",
                    )
                    or intent.contract_id
                )
                position = await self._load_open_position(
                    symbol=intent.symbol,
                    account=metadata_account,
                    contract_id=contract_id,
                    local_symbol=local_symbol,
                )
            except OrderExecutionError:
                position = None
            position_qty = self._safe_float(getattr(position, "position", None))
        runtime_source = str(intent.source).strip().lower()
        raw_metadata = {
            **metadata,
            "execution_kind": "intent",
            "intent_id": intent.intent_id,
            "runtime_source": runtime_source,
            "reduce_only": bool(intent.reduce_only),
        }
        if position_qty is not None:
            raw_metadata.setdefault("current_position", position_qty)
            raw_metadata.setdefault("position", position_qty)
        package_id = self._metadata_int(metadata, "package_id", "packageId")
        workflow_id = intent.trace.workflow_id or self._metadata_text(
            metadata, "workflow_id", "workflowId"
        )
        spec_hash = self._metadata_text(metadata, "spec_hash", "specHash")
        package_version_id = self._metadata_int(
            metadata,
            "package_version_id",
            "packageVersionId",
            "version_id",
            "versionId",
        )
        deployment_id = self._metadata_int(metadata, "deployment_id", "deploymentId")
        position_group_id = self._metadata_int(
            metadata,
            "position_group_id",
            "positionGroupId",
        )
        local_symbol = (
            self._metadata_text(metadata, "local_symbol", "localSymbol")
            or intent.local_symbol
        )
        contract_id = self._safe_int(
            self._metadata_text(
                metadata,
                "contract_id",
                "contractId",
                "ib_contract_id",
                "ibContractId",
            )
            or intent.contract_id
        )
        last_trade_date = (
            self._metadata_text(metadata, "last_trade_date", "lastTradeDate")
            or intent.last_trade_date
        )
        normalized_intent_sec_type = str(metadata_sec_type or "").strip().upper()
        if normalized_intent_sec_type != "FUT" and _matches_index_future(intent.symbol):
            normalized_intent_sec_type = "FUT"
        if (
            normalized_intent_sec_type == "FUT"
            and not local_symbol
            and not last_trade_date
            and contract_id is None
        ):
            raise OrderExecutionError(
                "FUT order intent must provide local_symbol, last_trade_date, or contract_id"
            )
        raw_metadata.setdefault("contract_id", contract_id)
        raw_metadata.setdefault("contractId", contract_id)
        raw_metadata.setdefault("local_symbol", local_symbol)
        raw_metadata.setdefault("localSymbol", local_symbol)
        raw_metadata.setdefault("last_trade_date", last_trade_date)
        raw_metadata.setdefault("lastTradeDate", last_trade_date)
        submission = OrderSubmission(
            reduce_only=bool(intent.reduce_only),
            symbol=intent.symbol,
            side=OrderSide.BUY if intent.side == "buy" else OrderSide.SELL,
            quantity=float(intent.quantity),
            order_type=self._intent_order_type(intent.order_type),
            limit_price=float(intent.limit_price)
            if intent.limit_price is not None
            else None,
            stop_price=float(intent.stop_price)
            if intent.stop_price is not None
            else None,
            account=metadata_account,
            exchange=metadata_exchange,
            currency=metadata_currency,
            sec_type=metadata_sec_type,
            last_trade_date=last_trade_date,
            local_symbol=local_symbol,
            contract_fingerprint=(
                f"conid:{contract_id}" if contract_id is not None else None
            ),
            command_id=intent.intent_id,
            client_order_id=self._metadata_text(
                metadata, "client_order_id", "clientOrderId"
            ),
            order_source=self._normalise_runtime_order_source(runtime_source),
            strategy=intent.trace.strategy_id,
            strategy_name=self._metadata_text(metadata, "strategy_name", "strategyName")
            or intent.trace.strategy_id,
            rule_id=self._metadata_text(metadata, "rule_id", "ruleId"),
            notes=metadata_notes,
            raw_payload={
                "agent_task_run_id": intent.trace.run_id if runtime_source == "agent" else None,
                "intent_id": intent.intent_id,
                "schema_version": intent.schema_version,
                "ts": intent.ts,
                "workflow_id": workflow_id,
                "workflowId": workflow_id,
                "strategy_id": intent.trace.strategy_id,
                "strategyId": intent.trace.strategy_id,
                "spec_hash": spec_hash,
                "specHash": spec_hash,
                "decision_trace_id": intent.trace.decision_trace_id,
                "sim_run_id": metadata_sim_run_id,
                "exec_plan_id": metadata_exec_plan_id,
                "contract_id": contract_id,
                "local_symbol": local_symbol,
                "last_trade_date": last_trade_date,
                "position_effect": metadata_position_effect,
                "positionEffect": metadata_position_effect,
                "package_id": package_id,
                "package_version_id": package_version_id,
                "deployment_id": deployment_id,
                "position_group_id": position_group_id,
                "signal_node_id": self._metadata_text(
                    metadata, "signal_node_id", "signalNodeId"
                ),
                "ee_rule_id": self._metadata_text(metadata, "ee_rule_id", "eeRuleId"),
                "intent_type": self._metadata_text(
                    metadata, "intent_type", "intentType"
                ),
                "correlation_id": intent.trace.correlation_id,
                "current_position": position_qty,
                "position": position_qty,
                "metadata": raw_metadata,
            },
            workflow_id=workflow_id,
            spec_hash=spec_hash,
            decision_trace_id=intent.trace.decision_trace_id,
            sim_run_id=metadata_sim_run_id,
            exec_plan_id=metadata_exec_plan_id,
            position_effect=metadata_position_effect,
            package_id=package_id,
            package_version_id=package_version_id,
            deployment_id=deployment_id,
            position_group_id=position_group_id,
            order_spec_id=self._metadata_text(metadata, "order_spec_id", "orderSpecId"),
            signal_node_id=self._metadata_text(
                metadata, "signal_node_id", "signalNodeId"
            ),
            ee_rule_id=self._metadata_text(metadata, "ee_rule_id", "eeRuleId"),
            intent_type=self._metadata_text(metadata, "intent_type", "intentType"),
            intent_id=intent.intent_id,
            correlation_id=intent.trace.correlation_id,
            pricing_policy=self._metadata_text(
                metadata, "pricing_policy", "pricingPolicy"
            ),
            pricing_trace_json=self._metadata_mapping(
                metadata, "pricing_trace", "pricingTrace"
            ),
            metrics_owner_id=self._metadata_text(
                metadata, "metrics_owner_id", "metricsOwnerId"
            ),
            outside_rth=self._boolish(metadata.get("outside_rth"))
            if "outside_rth" in metadata
            else self._boolish(metadata.get("outsideRth")),
        )
        return await self.submit_order(submission)

    async def submit_exit_signal(self, signal: RuntimeExitSignal) -> OrderRecord:
        """Submit a standardized ExitSignal using the dedicated close/reduce path."""

        metadata = dict(signal.metadata or {})
        account = self._metadata_text(metadata, "account")
        existing = await self._repository.get_by_command_id(signal.exit_id)
        if existing is not None:
            return existing
        local_symbol = self._metadata_text(metadata, "local_symbol", "localSymbol")
        contract_id = self._safe_int(
            self._metadata_text(
                metadata, "contract_id", "contractId", "ib_contract_id", "ibContractId"
            )
        )
        pending = await self._find_pending_exit_order(
            symbol=signal.symbol,
            account=account,
            contract_id=contract_id,
            local_symbol=local_symbol,
            exclude_command_id=signal.exit_id,
        )
        if pending is not None:
            raise OrderExecutionError(
                f"exit_order_already_pending:{signal.symbol}:{pending.id}"
            )

        position = await self._load_open_position(
            symbol=signal.symbol,
            account=account,
            contract_id=contract_id,
            local_symbol=local_symbol,
        )
        if position is None:
            raise OrderExecutionError("No open position for exit signal")

        position_qty = self._safe_float(getattr(position, "position", None))
        if position_qty is None or abs(position_qty) <= 1e-9:
            raise OrderExecutionError("No open position for exit signal")
        absolute_position = abs(float(position_qty))
        if signal.action == "reduce":
            requested_quantity = (
                float(signal.target_quantity)
                if signal.target_quantity is not None
                else absolute_position
            )
            submit_quantity = min(absolute_position, max(requested_quantity, 0.0))
        else:
            submit_quantity = absolute_position
        if submit_quantity <= 0:
            raise OrderExecutionError("exit quantity must be greater than zero")

        close_side = OrderSide.SELL if position_qty > 0 else OrderSide.BUY
        strategy_id = signal.trace.strategy_id or self._metadata_text(
            metadata, "strategy_id", "strategyId"
        )
        strategy_name = (
            self._metadata_text(metadata, "strategy_name", "strategyName")
            or strategy_id
        )
        is_strategy_intent_exit = (
            str(signal.reason_code or "").strip().lower().startswith("intent_")
            or str(signal.reason or "").strip().lower()
            == "strategy intent requested exit"
        )
        exec_plan_id = self._metadata_text(metadata, "exec_plan_id", "execPlanId")
        sim_run_id = self._metadata_text(metadata, "sim_run_id", "simRunId")
        workflow_id = signal.trace.workflow_id or self._metadata_text(
            metadata, "workflow_id", "workflowId"
        )
        spec_hash = self._metadata_text(metadata, "spec_hash", "specHash")
        sec_type = (
            self._metadata_text(metadata, "sec_type", "secType")
            or getattr(position, "sec_type", None)
            or "STK"
        )
        exchange = self._metadata_text(metadata, "exchange") or getattr(
            position, "exchange", None
        )
        currency = self._metadata_text(metadata, "currency") or getattr(
            position, "currency", None
        )
        position_local_symbol = local_symbol or getattr(position, "local_symbol", None)
        position_trading_class = self._metadata_text(
            metadata, "trading_class", "tradingClass"
        ) or getattr(position, "trading_class", None)
        position_contract_id = contract_id or self._safe_int(
            getattr(position, "contract_id", None)
        )
        contract_fingerprint = self._metadata_text(
            metadata, "contract_fingerprint", "contractFingerprint"
        ) or (
            f"conid:{position_contract_id}"
            if position_contract_id is not None
            else None
        )
        raw_metadata = {
            **metadata,
            "execution_kind": "exit",
            "exit_id": signal.exit_id,
            "exit_action": signal.action,
            "exit_scope": signal.scope,
            "reason_code": signal.reason_code,
            "current_position": position_qty,
            "position": position_qty,
            "contract_id": position_contract_id,
            "local_symbol": position_local_symbol,
            "close_position": signal.action == "close"
            or submit_quantity >= absolute_position,
            "reduce_only": True,
        }
        notes_parts = [f"exit_signal:{signal.reason_code}"]
        if signal.reason:
            notes_parts.append(str(signal.reason).strip())
        submission = OrderSubmission(
            reduce_only=True,
            symbol=signal.symbol,
            side=close_side,
            quantity=submit_quantity,
            order_type=OrderType.MARKET,
            account=account or getattr(position, "account", None),
            exchange=exchange,
            currency=currency,
            sec_type=str(sec_type).strip().upper() or "STK",
            local_symbol=str(position_local_symbol).strip()
            if position_local_symbol
            else None,
            trading_class=str(position_trading_class).strip()
            if position_trading_class
            else None,
            contract_fingerprint=contract_fingerprint,
            command_id=signal.exit_id,
            order_source=OrderSource.RISK,
            strategy=strategy_id if is_strategy_intent_exit else None,
            strategy_name=strategy_name if is_strategy_intent_exit else None,
            rule_id=signal.reason_code,
            notes=" | ".join(part for part in notes_parts if part),
            raw_payload={
                "exit_id": signal.exit_id,
                "schema_version": signal.schema_version,
                "ts": signal.ts,
                "workflow_id": workflow_id,
                "workflowId": workflow_id,
                "strategy_id": signal.trace.strategy_id,
                "strategyId": signal.trace.strategy_id,
                "spec_hash": spec_hash,
                "specHash": spec_hash,
                "decision_trace_id": signal.trace.decision_trace_id,
                "sim_run_id": sim_run_id,
                "exec_plan_id": exec_plan_id,
                "contract_id": position_contract_id,
                "local_symbol": position_local_symbol,
                "metadata": raw_metadata,
            },
            workflow_id=workflow_id,
            spec_hash=spec_hash,
            decision_trace_id=signal.trace.decision_trace_id,
            sim_run_id=sim_run_id,
            exec_plan_id=exec_plan_id,
            metrics_owner_id=self._metadata_text(
                metadata, "metrics_owner_id", "metricsOwnerId"
            ),
        )
        return await self.submit_order(submission)

    def _spec_exit_submission_key(self, submission: OrderSubmission) -> str | None:
        """Activate durable admission only for the internal Risk spec contract."""
        raw = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        key = metadata.get("spec_exit_key")
        marker = metadata.get("spec_exit_admission")
        if key is None and marker is None:
            return None
        if (marker != "v1" or not isinstance(key, str)
                or re.fullmatch(r"[0-9a-f]{64}", key) is None
                or submission.command_id != f"risk-spec-ee:{key}"
                or submission.client_order_id != f"rsee-{key[:32]}"
                or self._normalise_order_source(submission.order_source) is not OrderSource.RISK
                or not submission.reduce_only
                or self._normalise_position_effect(submission.position_effect)
                not in {PositionEffect.CLOSE, PositionEffect.REDUCE}
                or not self._normalize_account(submission.account)
                or not submission.workflow_id or not submission.spec_hash
                or len(submission.workflow_id) > 191 or len(submission.spec_hash) > 191
                or ((not submission.deployment_id or submission.deployment_id <= 0)
                    and not (submission.deployment_id is None
                             and standalone_strategy_matches(submission.metrics_owner_id,submission.strategy)))
                or str(submission.sec_type or "").upper() in {"CRYPTO", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"}
                or (self._contract_id_from_submission(submission) is None
                    and not submission.local_symbol)):
            raise OrderExecutionError("spec_exit_admission_invalid_identity")
        entry_ids = metadata.get("spec_exit_entry_order_ids")
        if (not isinstance(entry_ids, list) or not entry_ids
                or any(not str(value).isdigit() or int(value) <= 0 for value in entry_ids)
                or len(set(map(str, entry_ids))) != len(entry_ids)):
            raise OrderExecutionError("spec_exit_admission_invalid_entry_lifecycle")
        values = [self._safe_float(metadata.get(name)) for name in (
            "spec_exit_initial_quantity", "spec_exit_target_remaining", "spec_exit_max_close_quantity"
        )]
        if any(value is None or not math.isfinite(value) for value in values):
            raise OrderExecutionError("spec_exit_admission_invalid_quantity_bounds")
        initial, target, maximum = values
        if (initial <= 0 or target < 0 or maximum <= 0 or target >= initial
                or maximum > initial - target + 1e-9):
            raise OrderExecutionError("spec_exit_admission_invalid_quantity_bounds")
        if (metadata.get("expected_position_side") not in {"LONG", "SHORT"}
                or self._parse_datetime_hint(metadata.get("expected_position_opened_at")) is None):
            raise OrderExecutionError("spec_exit_admission_invalid_entry_lifecycle")
        return key

    def _spec_exit_request_identity(self, submission: OrderSubmission) -> dict[str, Any]:
        """Immutable request identity, excluding refreshed quantity and trace clocks."""
        metadata = submission.raw_payload["metadata"]
        identity = {}
        for name in (
            "command_id", "client_order_id", "symbol", "side", "order_type", "limit_price",
            "stop_price", "tif", "exchange", "currency", "sec_type", "local_symbol",
            "last_trade_date", "strike", "right", "underlying_symbol", "multiplier",
            "primary_exchange", "trading_class", "contract_fingerprint", "workflow_id",
            "spec_hash", "deployment_id", "position_group_id", "metrics_owner_id",
            "position_effect", "execution_policy_id", "outside_rth", "rule_id",
        ):
            value = getattr(submission, name)
            identity[name] = getattr(value, "value", value)
        identity["account"] = self._normalize_account(submission.account)
        identity["contract_id"] = self._contract_id_from_submission(submission)
        identity["entry_order_ids"] = sorted(map(str, metadata["spec_exit_entry_order_ids"]))
        for name in ("spec_exit_initial_quantity", "spec_exit_target_remaining",
                     "spec_exit_max_close_quantity", "expected_position_opened_at",
                     "expected_position_side", "performanceEntryLinks", "spec_exit_entry_adapter_id"):
            identity[name] = metadata.get(name)
        return identity

    def _resume_spec_exit_record(
        self, submission: OrderSubmission, record: OrderRecord, adapter_id: str
    ) -> bool:
        """Validate a replay, then restore the persisted lot and quantity intent."""
        raw = record.raw_payload if isinstance(record.raw_payload, Mapping) else {}
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        if (record.adapter_id != adapter_id
                or self._normalize_account(record.account) != self._normalize_account(submission.account)
                or any(getattr(record, name) != getattr(submission, name)
                       for name in ("symbol", "side", "workflow_id", "spec_hash", "deployment_id",
                                    "local_symbol", "contract_fingerprint"))
                or record.spec_exit_key != self._spec_exit_submission_key(submission)
                or metadata.get("spec_exit_request") != self._spec_exit_request_identity(submission)):
            raise OrderExecutionError("spec_exit_admission_identity_conflict")
        if (record.spec_exit_dispatch_state != "PREPARED"
                or record.status not in {OrderStatus.PENDING_SUBMIT, OrderStatus.REJECTED}
                or record.adapter_order_id or record.adapter_order_ref
                or record.broker_order_id or record.broker_permanent_id or record.executed_at
                or (record.filled_quantity or 0) > 0
                or record.is_deleted):
            return False
        submission.raw_payload = dict(raw)
        submission.quantity = float(record.quantity)
        submission.quantity_decimal = record.quantity_decimal
        return True

    async def _read_spec_exit_record(self, record: OrderRecord) -> OrderRecord:
        existing = await self._repository.get_by_spec_exit_key(record.spec_exit_key)
        if existing is None:
            raise OrderExecutionError("spec_exit_admission_record_unavailable")
        return existing

    async def submit_order(self, submission: OrderSubmission, *, resume_delivery=None) -> OrderRecord:
        """Serialize close admission through durable reservation and dispatch."""
        raw = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        if "spec_exit_key" in metadata or "spec_exit_admission" in metadata:
            # Recovery restores stored metadata and may clip quantity. Do not
            # mutate the caller's original intent if it retries the same object.
            submission = replace(submission)
        submission.reduce_only = self._is_reduce_only_submission(submission)
        strategy_owned = str(self._resolve_submission_metrics_owner(submission) or "").startswith(("spec-deployment:","screener-binding:"))
        self.active_submissions += 1
        try:
            if submission.reduce_only or strategy_owned:
                if submission.reduce_only and self._normalise_position_effect(submission.position_effect) is PositionEffect.REVERSE:
                    raise OrderExecutionError("reduce_only_conflicts_with_reverse")
                async with self._close_submission_lock:
                    return await self._submit_order(submission, resume_delivery=resume_delivery)
            return await self._submit_order(submission, resume_delivery=resume_delivery)
        finally:
            self.active_submissions -= 1

    async def _submit_order(self, submission: OrderSubmission, *, resume_delivery=None) -> OrderRecord:
        """Submit an order to the active broker and persist the initial record."""



        try:
            normalized_payload = normalize_order_submission_payload(
                {
                    item.name: getattr(submission, item.name)
                    for item in fields(OrderSubmission) if item.init
                }
            )
        except ValueError as exc:
            raise OrderExecutionError(str(exc)) from exc
        submission.symbol = str(normalized_payload["symbol"])
        submission.sec_type = str(normalized_payload["sec_type"])
        submission.local_symbol = normalized_payload.get("local_symbol")
        submission.last_trade_date = normalized_payload.get("last_trade_date")
        submission.strike = normalized_payload.get("strike")
        submission.right = normalized_payload.get("right")
        submission.underlying_symbol = normalized_payload.get("underlying_symbol")
        submission.side = OrderSide(str(normalized_payload["side"]))
        submission.order_type = OrderType(str(normalized_payload["order_type"]))
        submission.quantity = float(normalized_payload["quantity"])
        submission.limit_price = normalized_payload.get("limit_price")
        submission.stop_price = normalized_payload.get("stop_price")
        submission.exchange = normalized_payload.get("exchange")
        submission.currency = normalized_payload.get("currency")
        early_flags = self._ib_early_parameters(submission)
        if early_flags and submission.sec_type != "STK":
            raise OrderExecutionError("IB EARLY flags require a stock order")

        delivery_pending = None
        command_id = _truncate_varchar(
            self._normalise_identifier(submission.command_id)
        )
        spec_exit_key = self._spec_exit_submission_key(submission)
        if spec_exit_key:
            try:
                await self._repository.validate_spec_exit_admission_schema()
            except Exception as exc:
                raise OrderExecutionError("spec_exit_admission_schema_unavailable") from exc
        if command_id is not None and not spec_exit_key:
            submission.command_id = command_id
            existing = await self._repository.get_by_command_id(command_id)
            if existing is not None:
                if resume_delivery is not None:
                    from .delivery_close import DeliveryCloseRepository
                    require(self._exposure_admission is not None, 'EXPOSURE_ADMISSION_UNAVAILABLE', 'Delivery retry requires admission.')
                    deliveries = DeliveryCloseRepository(self._exposure_admission.repository)
                    retained = await deliveries.command(resume_delivery.context, command_id)
                    require(retained == resume_delivery, 'DELIVERY_CLOSE_INVALID', 'Only the retained delivery intent may resume an unsent order.')
                    state = await self._exposure_admission.repository.get(resume_delivery.context, existing.id)
                    if state is None or state['phase'] in {'PREPARED', 'RESERVED'}:
                        delivery_pending = existing
                LOGGER.warning(
                    "Deduplicated repeated order submission by command_id",
                    extra={
                        "orders.command_id": command_id,
                        "orders.order_id": existing.id,
                        "orders.symbol": existing.symbol,
                    },
                )
                if delivery_pending is None:
                    return existing

        # Connection metadata is optional ledger provenance, never admission.
        active_adapter_id, active_environment = await self._active_adapter_identity()

        # Runner resolves the selected connection and applies its trading gate.
        # Orders never discovers an account or constructs execution identity.
        await self._enforce_global_risk_gate(submission)

        try:
            quantity = float(submission.quantity)
        except (TypeError, ValueError) as exc:
            raise OrderExecutionError("quantity must be greater than zero") from exc
        if quantity <= 0:
            raise OrderExecutionError("quantity must be greater than zero")
        submission.quantity = quantity

        side = self._normalise_side(submission.side)
        if submission.side is not side:
            submission.side = side

        order_type = self._normalise_order_type(submission.order_type)
        if submission.order_type is not order_type:
            submission.order_type = order_type

        submission.order_source = self._normalise_order_source(submission.order_source)
        raw_payload_for_effect = (
            submission.raw_payload
            if isinstance(submission.raw_payload, Mapping)
            else {}
        )
        raw_effect = raw_payload_for_effect.get(
            "position_effect"
        ) or raw_payload_for_effect.get("positionEffect")
        submission.position_effect = (
            self._normalise_position_effect(submission.position_effect)
            or self._normalise_position_effect(raw_effect)
            or (PositionEffect.CLOSE if submission.reduce_only else None)
        )

        if submission.reduce_only and submission.position_effect is PositionEffect.REVERSE:
            raise OrderExecutionError("reduce_only_conflicts_with_reverse")

        if order_type not in {
            OrderType.MARKET,
            OrderType.LIMIT,
            OrderType.STOP,
            OrderType.STOP_LIMIT,
        }:
            raise OrderExecutionError(
                f"unsupported order type for submission: {order_type.value}"
            )

        tif = (submission.tif or self._settings.default_time_in_force).strip().upper()
        submission.tif = tif

        normalized_sec_type = (submission.sec_type or "").strip().upper() or "STK"
        is_crypto_spot = normalized_sec_type == "CRYPTO_SPOT"
        is_crypto_perpetual = normalized_sec_type == "CRYPTO_PERPETUAL"
        if normalized_sec_type != "FUT" and _matches_index_future(submission.symbol):
            normalized_sec_type = "FUT"
        submission.sec_type = normalized_sec_type
        exchange = (
            self._crypto_venue()
            if is_crypto_spot or is_crypto_perpetual
            else self._normalise_exchange(
                submission.symbol,
                normalized_sec_type,
                submission.exchange,
            )
        )
        submission.exchange = exchange

        if is_crypto_spot:
            sec_type = "CRYPTO"
            currency = self._crypto_quote_currency(submission.symbol)
        elif is_crypto_perpetual:
            sec_type = "CRYPTO_PERPETUAL"
            currency = "USDT"
        elif normalized_sec_type == "FUT":
            if (
                not submission.local_symbol
                and not submission.last_trade_date
                and self._contract_id_from_submission(submission) is None
                and not _matches_index_future(submission.symbol)
            ):
                raise OrderExecutionError(
                    "FUT order must provide local_symbol, last_trade_date, or contract_id"
                )
            sec_type = "FUT"
            currency = (
                (submission.currency or self._settings.default_future_currency)
                .strip()
                .upper()
            )
        elif normalized_sec_type in {"OPT", "IOPT"}:
            sec_type = "OPT"
            currency = (
                (submission.currency or self._settings.default_stock_currency)
                .strip()
                .upper()
            )
        else:
            sec_type = "STK"
            currency = (
                (submission.currency or self._settings.default_stock_currency)
                .strip()
                .upper()
            )
        submission.currency = currency

        if submission.order_source in {OrderSource.STRATEGY, OrderSource.COPILOT} and order_type in {OrderType.MARKET, OrderType.LIMIT}:
            await self._apply_execution_preferences(submission)
            order_type = submission.order_type
            tif = submission.tif
        if is_crypto_spot:
            self._validate_crypto_spot_submission(submission, order_type=order_type, tif=tif)
        elif is_crypto_perpetual:
            self._validate_crypto_perpetual_submission(submission, order_type=order_type, tif=tif)

        if submission.reduce_only and not (is_crypto_spot or is_crypto_perpetual) and not submission.account:
            # Resolve the account before persisting the reservation. An empty-account
            # row would otherwise be invisible to another worker using the real account.
            position = await self._load_open_position(
                symbol=submission.symbol,
                contract_id=self._contract_id_from_submission(submission),
                local_symbol=submission.local_symbol,
            )
            submission.account = self._normalize_account(getattr(position, "account", None))

        from .stock_position_close import is_position_close, prepare, replace_queued_market_close

        ibkr_position_close = (active_adapter_id == "ibkr_paper" and active_environment == "PAPER"
                               and currency == "USD" and exchange == "SMART" and is_position_close(submission))
        extended_stock_close = False
        if ibkr_position_close and order_type is OrderType.MARKET and delivery_pending is None:
            extended_stock_close = await prepare(self, submission)
            order_type, tif = submission.order_type, submission.tif

        existing_spec_exit = None
        if spec_exit_key:
            # The unique spec key, not the non-unique legacy command_id column,
            # is the durable ownership identity for this path.
            existing_spec_exit = await self._repository.get_by_spec_exit_key(spec_exit_key)
            if existing_spec_exit is not None and not self._resume_spec_exit_record(
                submission, existing_spec_exit, active_adapter_id
            ):
                return existing_spec_exit

        command_id = submission.command_id or str(uuid4())
        from .copilot_assessment import asset_class as asset_class_for_assessment
        assessment_receipt=None;assessment_subject=None
        if not self._normalise_identifier(submission.client_order_id):
            # Persist a stable idempotency key before the adapter call.  UUID
            # length is within Alpaca's client_order_id limit and remains safe
            # for all current adapters.
            submission.client_order_id = str(uuid4())
        now = datetime.now(timezone.utc)
        try:
            pending_record = delivery_pending or existing_spec_exit or await self._create_pending_record(
                submission,
                command_id,
                sec_type,
                exchange,
                tif,
                now,
                active_adapter_id,
            )
        except Exception as exc:
            LOGGER.exception(
                "Failed to persist order prior to IB submission",
                extra={
                    "orders.symbol": submission.symbol,
                    "orders.side": submission.side.value
                    if isinstance(submission.side, OrderSide)
                    else submission.side,
                    "orders.quantity": submission.quantity,
                    "orders.type": submission.order_type.value
                    if isinstance(submission.order_type, OrderType)
                    else submission.order_type,
                },
            )
            raise OrderExecutionError(
                "failed to persist order before submission"
            ) from exc

        if spec_exit_key and existing_spec_exit is None:
            # A concurrent INSERT loser receives the winner's row. Revalidate
            # immutable payload before it can attempt the dispatch CAS.
            if not self._resume_spec_exit_record(submission, pending_record, active_adapter_id):
                return pending_record

        if (is_crypto_spot or is_crypto_perpetual) and pending_record.id is not None:
            prepared = await self._repository.update_fields(
                pending_record.id,
                self._crypto_neutral_fields(
                    submission, perpetual=is_crypto_perpetual
                ),
            )
            if prepared is not None:
                pending_record = prepared

        if pending_record.id is not None:
            self._inflight_submission_ids.add(pending_record.id)
        dispatch_started = False
        spec_claim_attempted = False
        async def send_to_broker(intent=None):
            nonlocal dispatch_started
            if self._assessment_gate is not None and not submission.reduce_only:
                from .copilot_assessment import subject as assessment_projection,asset_class
                from ati_shared_sdk.common.copilot_assessments import AssessmentError
                current_subject=assessment_projection(submission,sec_type)
                current_subject.update(orderId=pending_record.id,orderReference=command_id)
                try:
                    await self._assessment_gate.validate(asset_class(sec_type),command_id,current_subject,assessment_receipt,reducing=bool(submission.reduce_only))
                except AssessmentError as error:
                    self._copilot_notifications.interception(submission.symbol, submission.side.value, error.code)
                    raise OrderExecutionError(error.code) from None
                # The optional opinion never replaces the native final gate.
                await self._enforce_global_risk_gate(submission)
            if intent is not None:
                require(sec_type == "STK", "BROKER_GUARDED_ASSET_UNAVAILABLE", "This asset requires its own guarded native writer.")
                dispatch_started = True
                return await self._submit_to_ib(submission=submission, sec_type=sec_type, exchange=exchange,
                    currency=currency, tif=tif, admission_intent=intent, exact_stock_position=ibkr_position_close)
            dispatch_started = True
            if is_crypto_spot:
                return await self._submit_crypto_spot_order(
                    submission=submission,
                    command_id=command_id,
                    exchange=exchange,
                    tif=tif,
                )
            elif is_crypto_perpetual:
                return await self._submit_crypto_perpetual_order(
                    submission=submission,
                    command_id=command_id,
                    exchange=exchange,
                    tif=tif,
                )
            else:
                return await self._submit_to_ib(
                    submission=submission,
                    sec_type=sec_type,
                    exchange=exchange,
                    currency=currency,
                    tif=tif,
                    exact_stock_position=ibkr_position_close,
                )
        try:
            if self._assessment_gate is not None and not submission.reduce_only and await self._assessment_gate.covers(asset_class_for_assessment(sec_type),required=True):
                from .copilot_assessment import subject as assessment_projection
                from ati_shared_sdk.common.copilot_assessments import AssessmentError
                assessment_subject=assessment_projection(submission,sec_type)
                assessment_subject.update(orderId=pending_record.id,orderReference=command_id)
                try:
                    assessment_receipt=await self._assessment_gate.admit(asset_class_for_assessment(sec_type),command_id,assessment_subject)
                except AssessmentError as error:
                    self._copilot_notifications.interception(submission.symbol, submission.side.value, error.code)
                    raise OrderExecutionError(error.code) from None
            if submission.reduce_only:
                from .managed_stop import handoff
                if extended_stock_close:
                    await replace_queued_market_close(self, pending_record)
                await handoff(self, submission, pending_record, active_adapter_id)
                await self._admit_close_submission(submission, pending_record, active_adapter_id)
            else:
                from .strategy_positions import admit_strategy_entry, StrategyPositionError
                try:
                    await admit_strategy_entry(self, pending_record)
                except StrategyPositionError as exc:
                    raise OrderExecutionError(str(exc)) from exc
            if spec_exit_key:
                spec_claim_attempted = True
                if not await self._repository.claim_spec_exit_dispatch(pending_record):
                    self._inflight_submission_ids.discard(pending_record.id)
                    return await self._read_spec_exit_record(pending_record)
                pending_record.spec_exit_dispatch_state = "DISPATCHING"
                pending_record.status = OrderStatus.PENDING_SUBMIT
                pending_record.rejection_reason = None
            result = (await self._exposure_admission.dispatch(pending_record, submission, send_to_broker)
                      if self._exposure_admission is not None else await send_to_broker())
        except OptionDomainError as exc:
            if resume_delivery is not None:
                raise
            # A failed policy/estimate before any retained admission or broker
            # send is a definite rejection, not an outstanding close reservation.
            # Retained or uncertain sends must keep their durable authority.
            if not dispatch_started and exc.code != "EXPOSURE_DISPATCH_UNRESOLVED":
                retained = (self._exposure_admission is not None
                            and await self._exposure_admission.repository.has_order(pending_record.id))
                if not retained:
                    self._inflight_submission_ids.discard(pending_record.id)
                    await self._mark_submission_failed(pending_record, exc, reason=str(exc))
            raise OrderExecutionError(str(exc)) from exc
        except Exception as exc:
            if spec_exit_key and not dispatch_started:
                if not spec_claim_attempted and isinstance(exc, OrderExecutionError):
                    await self._repository.reject_prepared_spec_exit(pending_record, str(exc))
                self._inflight_submission_ids.discard(pending_record.id)
                return await self._read_spec_exit_record(pending_record)
            if isinstance(exc, IBOrderError) and exc.code == "broker_order_outcome_unknown":
                LOGGER.error(
                    "Broker order submission outcome is unknown; automatic retry is blocked",
                    extra={
                        "event": "orders.submit.outcome_unknown",
                        "orders.adapter_id": active_adapter_id,
                        "orders.order_id": pending_record.id,
                        "orders.client_order_id": pending_record.client_order_id,
                        "orders.transport_error": type(exc.__cause__).__name__ if exc.__cause__ else None,
                    },
                )
                return pending_record
            await self._handle_ib_gateway_failure(exc, context="submit_order")
            definite_rejection = isinstance(exc, IBOrderError) or (
                submission.reduce_only and isinstance(exc, BrokerError)
                and exc.code in _RUNNER_PRE_SEND_CLOSE_REJECTIONS.get(sec_type, ())
            )
            if dispatch_started and submission.reduce_only and not definite_rejection:
                # A transport timeout can occur after broker acceptance. Keep the
                # durable reservation until broker reconciliation proves an outcome;
                # marking it rejected would allow a second close to cross flat.
                LOGGER.error("Close submission outcome unknown; reservation retained", exc_info=True,
                             extra={"orders.order_id": pending_record.id})
                return pending_record
            await self._mark_submission_failed(
                pending_record,
                exc,
                reason=str(exc) or None,
            )
            if pending_record.id is not None:
                updated = await self._repository.get_by_id(pending_record.id)
                if updated is not None:
                    if spec_exit_key and definite_rejection:
                        return await self._repository.mark_spec_exit_order_known(updated)
                    return updated
            return pending_record

        final_order = await self._finalise_submission(
            pending_record,
            submission,
            result,
            sec_type,
            exchange,
            tif,
        )
        if spec_exit_key:
            final_order = await self._repository.mark_spec_exit_order_known(final_order)
        if (is_crypto_spot or is_crypto_perpetual) and final_order.id is not None:
            neutral_fields = self._crypto_neutral_fields(
                submission,
                perpetual=is_crypto_perpetual,
                broker_order_id=final_order.adapter_order_id,
            )
            native_update = result.adapter_metadata['extensions']['brokerOrderUpdateV2']
            neutral_fields['execution_target_id'] = native_update['identity']['executionTargetId']
            refreshed = await self._repository.update_fields(final_order.id, neutral_fields)
            if refreshed is not None:
                final_order = refreshed
        self._reset_ib_gateway_failure_streak()

        self._maybe_schedule_market_timeout(final_order)
        from .copilot_assessment import post_event
        if not submission.reduce_only:await post_event(self._assessment_gate,final_order,'SUBMITTED')

        return final_order

    @staticmethod
    def spec_exit_record_matches_scope(record: OrderRecord, scope: Mapping[str, Any]) -> bool:
        """Verify an existing row against caller-known execution scope, without disclosure.

        This is an identity consistency check, not authentication. Missing qualified
        contract or lifecycle evidence is never interpreted as an affirmative match.
        """
        def timestamp(value: Any) -> datetime | None:
            try:
                parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
            except (TypeError, ValueError):
                return None

        if record.is_deleted:
            return False
        if str(record.account or "").strip().upper() != str(scope["expected_account"]).strip().upper():
            return False
        if scope.get("expected_adapter_id") is not None and record.adapter_id != scope["expected_adapter_id"]:
            return False
        deployment = scope.get("expected_deployment_id")
        owner = f"spec-deployment:{deployment}"
        if deployment is None:
            owner = scope.get('expected_metrics_owner_id')
            if (not standalone_spec_owner(owner)
                    or record.deployment_id is not None or record.metrics_owner_id != owner
                    or record.workflow_id != scope['expected_workflow_id'] or record.spec_hash != scope['expected_spec_hash']):
                return False
        if record.deployment_id is not None and record.deployment_id != deployment:
            return False
        if str(record.metrics_owner_id or "").startswith("spec-deployment:") and record.metrics_owner_id != owner:
            return False
        if record.deployment_id != deployment and record.metrics_owner_id != owner:
            return False
        for field in ("workflow_id", "spec_hash"):
            stored = getattr(record, field, None)
            if stored and stored != scope["expected_" + field]:
                return False
        raw = record.raw_payload if isinstance(record.raw_payload, Mapping) else {}
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        expected_contract = scope.get("expected_contract_id")
        if expected_contract is None and not scope.get("expected_local_symbol"):
            return False
        if expected_contract is not None:
            identities = []
            fingerprint = str(record.contract_fingerprint or "")
            if fingerprint.startswith("conid:"):
                identities.append(fingerprint[6:])
            for container in (raw, metadata):
                for key in ("contract_id", "contractId", "conId"):
                    if container.get(key) is not None:
                        identities.append(container[key])
            try:
                if not identities or any(int(value) != expected_contract for value in identities):
                    return False
            except (TypeError, ValueError):
                return False
        expected_local = scope.get("expected_local_symbol")
        if expected_local is not None and record.local_symbol != expected_local:
            return False
        if scope.get("expected_opened_at") is not None:
            expected_opened = timestamp(scope["expected_opened_at"])
            explicit_opened = record.position_opened_at or metadata.get("expected_position_opened_at")
            actual_opened = timestamp(explicit_opened or record.executed_at or record.order_timestamp)
            if expected_opened is None or actual_opened is None or actual_opened != expected_opened:
                return False
        return True

    def _same_close_contract(self, left: OrderRecord, right: OrderRecord) -> bool:
        if str(left.symbol or "").upper() != str(right.symbol or "").upper():
            return False
        if left.sec_type and right.sec_type and left.sec_type != right.sec_type:
            return False
        if left.contract_fingerprint and right.contract_fingerprint:
            return left.contract_fingerprint == right.contract_fingerprint
        def contract_id(record: OrderRecord) -> int | None:
            fingerprint = str(record.contract_fingerprint or "")
            if fingerprint.startswith("conid:"):
                return self._safe_int(fingerprint[6:])
            for payload in self._iter_order_payload_mappings(record):
                value = self._safe_int(payload.get("contract_id") or payload.get("contractId"))
                if value is not None:
                    return value
            return None
        left_id, right_id = contract_id(left), contract_id(right)
        if left_id is not None and right_id is not None:
            return left_id == right_id
        if left.local_symbol and right.local_symbol:
            return left.local_symbol == right.local_symbol
        # Missing identity is not evidence that a same-symbol order belongs to a
        # different contract. Keep its reservation until identity is reconciled.
        return True

    def _known_protected_lifecycle_remaining(
        self, pending: OrderRecord, records: list[OrderRecord]
    ) -> float | None:
        """Recover a known protected strategy lot after an Orders/Risk restart.

        A missing preview link is not itself evidence of flatness. Require a
        persisted protective close, its actual entry lots, and the same explicit
        deployment owner. A subsequent opening fill starts a new lifecycle.
        External/manual positions without this evidence continue using broker state.
        """
        from .close_admission import linked_entry_remaining, linked_quantities

        owner = pending.metrics_owner_id
        if not owner or pending.deployment_id is None:
            return None
        scoped = [record for record in records
                  if record.metrics_owner_id == owner and record.deployment_id == pending.deployment_id]
        protected = [record for record in scoped if record.id != pending.id
                     and record.side == pending.side and record.filled_quantity
                     and any(self._boolish(payload.get("protective_stop")) is True
                             for payload in self._iter_order_payload_mappings(record))
                     and linked_quantities(record)]
        if not protected:
            return None
        latest = max(protected, key=lambda record: record.id or 0)
        links = linked_quantities(latest)
        entry_ids = {str(record.id) for record in scoped if str(record.id) in links}
        if entry_ids != set(links):
            return None
        # A later opening order is positive new-lifecycle evidence, even when its
        # timestamp is coarser than the prior stop fill's timestamp.
        newest_entry_id = max(int(identifier) for identifier in entry_ids)
        if any((record.id or 0) > newest_entry_id and record.side != pending.side
               and record.filled_quantity and not record.reduce_only
               for record in scoped):
            return None
        target = replace(pending, entry_order_links=latest.entry_order_links,
                         raw_payload=latest.raw_payload)
        return linked_entry_remaining(target, records)

    async def _admit_close_submission(
        self, submission: OrderSubmission, pending: OrderRecord, adapter_id: str,
        *, update_reservation: bool = True,
    ) -> None:
        """Recheck non-native reduce-only orders immediately before dispatch.

        Broker positions bound exposure; scoped entry links and protective fills
        can further restrict it even when the broker's position cache lags.
        Persisted outstanding closes reserve capacity across subsequent requests.
        """
        if str(submission.sec_type or "").upper() in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"}:
            return  # Existing crypto admission/native reduce-only policy applies.
        from .close_admission import linked_entry_remaining, linked_quantities, number
        from .managed_stop import is_managed_stop, terminal as managed_terminal

        account = pending.account or submission.account
        records = await self._repository.list_close_admission_orders(
            symbol=pending.symbol, adapter_id=adapter_id, account=account
        )
        records = [record for record in records if self._same_close_contract(pending, record)]
        raw = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        predecessor_id = self._safe_int(metadata.get("protective_order_id"))
        protective_remaining: float | None = None
        terminal = {OrderStatus.CANCELLED, OrderStatus.API_CANCELLED, OrderStatus.FILLED, OrderStatus.INACTIVE}
        if predecessor_id is not None:
            predecessor = next((record for record in records if record.id == predecessor_id), None)
            if (predecessor is None or predecessor.status not in terminal
                    or _is_auto_inactive_zombie_reason(predecessor.rejection_reason)):
                raise OrderExecutionError("close_protective_handoff_unconfirmed")
            if is_managed_stop(predecessor) and not managed_terminal(predecessor):
                raise OrderExecutionError("close_protective_handoff_unconfirmed")
            protective_remaining = max(number(predecessor.quantity) - number(predecessor.filled_quantity), 0.0)
            if predecessor.status is OrderStatus.FILLED or protective_remaining <= 1e-9:
                raise OrderExecutionError("close_protective_order_already_filled")
            predecessor_target = replace(pending, entry_order_links=predecessor.entry_order_links,
                                         raw_payload=predecessor.raw_payload)
            predecessor_lot_remaining = linked_entry_remaining(predecessor_target, records)
            if predecessor_lot_remaining is not None:
                protective_remaining = min(protective_remaining, predecessor_lot_remaining)

        position = await self._load_open_position(
            symbol=submission.symbol, account=account,
            contract_id=self._contract_id_from_submission(submission),
            local_symbol=submission.local_symbol,
        )
        position_qty = self._safe_float(getattr(position, "position", None))
        if position_qty is None or abs(position_qty) <= 1e-9:
            raise OrderExecutionError("close_no_open_position")
        if (submission.side is OrderSide.BUY) != (position_qty < 0):
            raise OrderExecutionError("close_side_does_not_reduce_position")
        expected_side = str(metadata.get("expected_position_side") or "").strip().upper()
        if expected_side in {"LONG", "SHORT"} and (expected_side == "SHORT") != (position_qty < 0):
            raise OrderExecutionError("close_position_lifecycle_changed")
        available = abs(position_qty)
        if protective_remaining is not None:
            available = min(available, protective_remaining)
        target = pending
        if metadata.get("performanceEntryLinks"):
            # An already evaluated event belongs to its original lot. Never retarget
            # it to a same-side reopened position merely because preview changed.
            target = replace(pending, entry_order_links=metadata["performanceEntryLinks"],
                             raw_payload={"metadata": metadata})
        expected_opened = self._parse_datetime_hint(metadata.get("expected_position_opened_at"))
        owned_scope = metadata.get("strategy_position_scope")
        if owned_scope is not None:
            from .strategy_positions import owned_close_scope, StrategyPositionError
            try:
                owned = await owned_close_scope(self, pending, owned_scope, quantity=position_qty)
            except StrategyPositionError as exc:
                raise OrderExecutionError(str(exc)) from exc
            if self._parse_datetime_hint(owned["openedAt"]) != expected_opened:
                raise OrderExecutionError("strategy_position_lifecycle_changed")
            available = min(available, owned["quantity"])
        if expected_opened is not None and owned_scope is None:
            remaining_opened: list[datetime] = []
            for identifier in linked_quantities(target):
                entry = next((record for record in records if str(record.id) == identifier), None)
                if entry is None:
                    continue
                single_lot = replace(target, entry_order_links=[{"order_id": identifier, "quantity": entry.filled_quantity}])
                remaining = linked_entry_remaining(single_lot, records)
                opened = self._ensure_aware_datetime(
                    (entry.position_opened_at if pending.spec_exit_key else None)
                    or entry.executed_at or entry.order_timestamp
                )
                if remaining is not None and remaining > 1e-9 and opened is not None:
                    remaining_opened.append(opened)
            if remaining_opened and min(remaining_opened) > expected_opened:
                raise OrderExecutionError("close_position_lifecycle_changed")
        linked_remaining = linked_entry_remaining(target, records)
        if linked_remaining is None:
            linked_remaining = self._known_protected_lifecycle_remaining(pending, records)
        if linked_remaining is not None:
            available = min(available, linked_remaining)
        if pending.spec_exit_key:
            # Recheck the original opening lifecycle, never a same-side reopen.
            entry_ids = set(map(str, metadata["spec_exit_entry_order_ids"]))
            originals = [record for record in records if str(record.id) in entry_ids]
            original_scope = {
                "expected_account": account,
                "expected_adapter_id": adapter_id,
                "expected_deployment_id": pending.deployment_id,
                "expected_workflow_id": pending.workflow_id,
                "expected_spec_hash": pending.spec_hash,
                "expected_contract_id": self._contract_id_from_submission(submission),
                "expected_local_symbol": submission.local_symbol,
                "expected_opened_at": metadata["expected_position_opened_at"],
            }
            if pending.deployment_id is None and standalone_spec_owner(pending.metrics_owner_id):
                original_scope['expected_metrics_owner_id'] = pending.metrics_owner_id
            if owned_scope is not None:
                # Native cycle validation above proves scale-ins belong to this
                # lifecycle even though individual fills have different times.
                original_scope.pop("expected_opened_at")
            if len(originals) != len(entry_ids) or any(
                not self.spec_exit_record_matches_scope(record, original_scope)
                or record.side == submission.side or number(record.filled_quantity) <= 0
                or record.reduce_only or self._order_is_exit_submission(record)
                for record in originals
            ):
                raise OrderExecutionError("spec_exit_original_entry_unconfirmed")
            original_target = replace(pending, entry_order_links=[
                {"order_id": str(record.id), "quantity": number(record.filled_quantity)}
                for record in originals
            ])
            original_remaining = linked_entry_remaining(original_target, records)
            if original_remaining is None:
                raise OrderExecutionError("spec_exit_original_entry_unconfirmed")
            available = min(available, float(metadata["spec_exit_max_close_quantity"]),
                            max(min(original_remaining, abs(position_qty))
                                - float(metadata["spec_exit_target_remaining"]), 0.0))
        reserved = 0.0
        owned_reserved = 0.0
        target_ids = set(linked_quantities(target))
        for record in records:
            unresolved_zombie = _is_auto_inactive_zombie_reason(record.rejection_reason)
            settled = (managed_terminal(record) if is_managed_stop(record) else
                       (record.status in terminal and not unresolved_zombie) or record.status is OrderStatus.REJECTED)
            if record.id == pending.id or settled:
                continue
            if record.side != submission.side or not (record.reduce_only or self._order_is_exit_submission(record)):
                continue
            # PENDING_SUBMIT and unknown/cancel-in-flight states still reserve.
            remainder = max(number(record.quantity) - number(record.filled_quantity), 0.0)
            reserved += remainder
            links = linked_quantities(record)
            if not links or target_ids.intersection(links):
                owned_reserved += remainder
        available = (max(min(available - owned_reserved, abs(position_qty) - reserved), 0.0)
                     if owned_scope is not None else max(available - reserved, 0.0))
        if available <= 1e-9:
            raise OrderExecutionError("close_quantity_already_filled_or_reserved")
        if submission.quantity > available + 1e-9:
            # Preserve legitimate partial closes, but never cross through flat.
            submission.quantity = available
            submission.quantity_decimal = canonical_decimal_string(str(available))
            if update_reservation and not pending.spec_exit_key:
                updated = await self._repository.update_fields(pending.id, {
                    "quantity": available,
                    "quantity_decimal": submission.quantity_decimal,
                    "remaining_quantity": available,
                    "reduce_only": True,
                })
                if updated is None:
                    raise OrderExecutionError("close_quantity_reservation_update_failed")
            if update_reservation:
                pending.quantity = available
                pending.quantity_decimal = submission.quantity_decimal
                pending.remaining_quantity = available

    @staticmethod
    def _is_copilot_plan_entry(order: OrderSubmission | OrderRecord) -> bool:
        return (
            order.order_source is OrderSource.COPILOT
            and order.position_effect is PositionEffect.OPEN
            and order.intent_type == "ENTRY"
            and order.metrics_owner_id == order.command_id
            and re.fullmatch(r"copilot-plan:[0-9a-f]{64}", order.command_id or "") is not None
        )

    async def _apply_execution_preferences(self, submission: OrderSubmission) -> None:
        raw = dict(submission.raw_payload or {})
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        contract = {
            "symbol": submission.symbol, "secType": submission.sec_type,
            "exchange": submission.exchange, "currency": submission.currency,
            "localSymbol": submission.local_symbol,
            "lastTradeDateOrContractMonth": submission.last_trade_date,
            "conId": self._contract_id_from_submission(submission),
            "strike": submission.strike, "right": submission.right,
            "multiplier": submission.multiplier, "tradingClass": submission.trading_class,
        }
        contract = {key: value for key, value in contract.items() if value is not None}
        if submission.sec_type == "CRYPTO_SPOT":
            instrument_id = self._crypto_instrument_id(submission.symbol)
        elif submission.sec_type == "CRYPTO_PERPETUAL":
            instrument_id = self._crypto_perpetual_instrument_id(submission.symbol)
        elif contract.get("conId"):
            instrument_id = f"conid:{contract['conId']}"
        else:
            # Fully identify the requested contract, including derivative expiry.
            instrument_id = ":".join(str(contract.get(key) or "") for key in (
                "secType", "exchange", "currency", "localSymbol", "symbol",
                "lastTradeDateOrContractMonth", "strike", "right", "multiplier", "tradingClass",
            )).rstrip(":")
        effect = submission.position_effect.value if isinstance(submission.position_effect, PositionEffect) else submission.position_effect
        explicit_entry = self._is_copilot_plan_entry(submission)
        try:
            plan = await (await self._ensure_ib_client()).prepare_execution(
                contract=contract,
                instrument_id=instrument_id, side=submission.side.value, position_effect=str(effect or ""),
                preferences=metadata.get("executionPreferences"),
                **({"explicit_entry_type": submission.order_type.value,
                    "explicit_limit_price": submission.limit_price} if explicit_entry else {}),
            )
        except Exception as exc:
            self._broker_manifest_cache = None
            raise OrderExecutionError(f"Execution settings could not prepare this order: {exc}") from exc
        submission.order_type = OrderType(plan["orderType"])
        submission.tif = plan["timeInForce"]
        submission.limit_price = float(plan["limitPrice"]) if plan["limitPrice"] is not None else None
        submission.limit_price_decimal = plan["limitPrice"]
        submission.pricing_policy = "copilot_plan_entry" if explicit_entry else "runner_execution_settings"
        submission.pricing_trace_json = {**plan, "instrumentId": instrument_id}
        submission.raw_payload = {**raw, "executionSettings": submission.pricing_trace_json}

    def _native_position_effect(self, submission: OrderSubmission) -> str | None:
        """Preserve explicit close intent when restoring legacy order payloads."""
        effect = self._normalise_position_effect(submission.position_effect)
        raw = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        metadata = raw.get("metadata") if isinstance(raw.get("metadata"), Mapping) else {}
        for container in (raw, metadata):
            effect = effect or self._normalise_position_effect(
                container.get("position_effect") or container.get("positionEffect")
            )
        if self._is_reduce_only_submission(submission):
            if effect in {PositionEffect.OPEN, PositionEffect.REVERSE}:
                raise OrderExecutionError(f"reduce_only_conflicts_with_{effect.value.lower()}")
            # Native OPEN/CLOSE describes the execution direction, including a
            # partial reduction. Runner still checks actual side and capacity.
            return "CLOSE"
        return effect.value if effect is not None else None

    async def _submit_to_ib(
        self,
        *,
        submission: OrderSubmission,
        sec_type: str,
        exchange: str,
        currency: str,
        tif: str,
        adapter_order_id: str | None = None,
        admission_intent=None,
        managed_stop_amendment: str | None = None,
        exact_stock_position: bool = False,
    ) -> OrderResult:
        position_effect = self._native_position_effect(submission)
        client = await self._ensure_ib_client() if admission_intent is None else None
        if admission_intent is not None:
            require(sec_type == "STK" and self._guarded_runner_client is not None and self._exposure_admission is not None,
                    "DISPATCH_AUTHORITY_UNAVAILABLE", "Admitted stock orders require the authenticated guarded Runner client.")
        metadata = (submission.raw_payload or {}).get('metadata') or {}
        purpose = metadata.get('executionPurpose', 'LEDGER_TRADING')
        if admission_intent is not None:
            # Admission already binds this stock order to a Paper or Live
            # ledger account. Validation-only purposes use the ordinary port.
            require(purpose in (None, 'LEDGER_TRADING'), 'execution_purpose_not_authorized',
                    'Guarded stock orders require a ledger trading purpose.')
            purpose = None
        adapter_parameters = {'executionPurpose': purpose} if purpose is not None else {}
        if sec_type == "STK":
            adapter_parameters.update(self._ib_early_parameters(submission))
        if sec_type == "FUT":
            from algo_trader_broker_sdk.submission_gate import FUTURE_PRE_SEND_SECONDS, FUTURE_SEND_DEADLINE_PARAM

            adapter_parameters[FUTURE_SEND_DEADLINE_PARAM] = time.time() + FUTURE_PRE_SEND_SECONDS
            binding = metadata.get("copilotExecutionBinding")
            if binding is not None:
                if submission.order_source != OrderSource.COPILOT or not isinstance(binding, dict):
                    raise OrderExecutionError("COPILOT_TASK_AUTHORIZATION_CHANGED")
                reference = (metadata.get("copilotContext") or {}).get("automation") or {}
                row = await self._repository.fetch_one(
                    "SELECT enabled, revision FROM copilot_trading_tasks WHERE id=?", (reference.get("taskId"),))
                if not row or not row["enabled"] or row["revision"] != reference.get("revision"):
                    raise OrderExecutionError("COPILOT_TASK_AUTHORIZATION_CHANGED")
                adapter_parameters["executionContext"] = {
                    **{key: binding[key] for key in ("profileId", "accountId", "environment")},
                    "copilotTask": {key: reference[key] for key in ("taskId", "revision")},
                }
                adapter_parameters[FUTURE_SEND_DEADLINE_PARAM] = min(
                    adapter_parameters[FUTURE_SEND_DEADLINE_PARAM], float(metadata["copilotExecutionDeadline"]))
            if managed_stop_amendment is not None:
                adapter_parameters["managedStopAmendment"] = managed_stop_amendment
            if metadata.get("managed_broker_stop") is True and submission.outside_rth is True:
                adapter_parameters["outsideRth"] = True
            contract_id = self._contract_id_from_submission(submission)
            request = FutureOrderRequest(
                symbol=submission.symbol,
                side=submission.side.value,
                quantity=submission.quantity,
                order_type=submission.order_type.value,
                limit_price=submission.limit_price,
                stop_price=submission.stop_price,
                last_trade_date=submission.last_trade_date or "",
                exchange=exchange,
                currency=currency,
                multiplier=submission.multiplier,
                local_symbol=submission.local_symbol,
                trading_class=submission.trading_class,
                contract_id=contract_id,
                tif=tif,
                account=submission.account if binding or submission.reduce_only or adapter_order_id is not None else None,
                client_order_id=submission.client_order_id,
                position_effect=position_effect,
                adapter_order_id=adapter_order_id,
                adapter_parameters=adapter_parameters,
            )
            return await client.place_future_order(request)
        if sec_type == "OPT":
            request = OptionOrderRequest(
                symbol=submission.underlying_symbol or submission.symbol,
                side=submission.side.value,
                quantity=submission.quantity,
                order_type=submission.order_type.value,
                limit_price=submission.limit_price,
                stop_price=submission.stop_price,
                last_trade_date=submission.last_trade_date or "",
                strike=submission.strike,
                right=submission.right,
                exchange=exchange,
                currency=currency,
                multiplier=submission.multiplier,
                primary_exchange=submission.primary_exchange,
                local_symbol=submission.local_symbol,
                trading_class=submission.trading_class,
                tif=tif,
                account=None,
                client_order_id=submission.client_order_id,
                outside_rth=submission.outside_rth,
                position_effect=position_effect,
                adapter_order_id=adapter_order_id,
                adapter_parameters=adapter_parameters,
            )
            return await client.place_option_order(request)
        request = StockOrderRequest(
            symbol=submission.symbol,
            side=submission.side.value,
            quantity=submission.quantity,
            order_type=submission.order_type.value,
            limit_price=submission.limit_price,
            stop_price=submission.stop_price,
            exchange=exchange,
            currency=currency,
            primary_exchange=submission.primary_exchange,
            contract_id=self._contract_id_from_submission(submission) if exact_stock_position else None,
            tif=tif,
            account=submission.account if exact_stock_position or adapter_order_id is not None else None,
            client_order_id=submission.client_order_id,
            outside_rth=submission.outside_rth,
            position_effect=position_effect,
            adapter_order_id=adapter_order_id,
            adapter_parameters=adapter_parameters,
        )
        if admission_intent is not None:
            command = StockDispatchCommand(intent=admission_intent,
                stock=StockDispatchPayload.from_broker(request, admission_intent.context))
            await self._exposure_admission.repository.bind_native(command)
            return await self._guarded_runner_client.place_guarded_stock_order(command)
        return await client.place_stock_order(request)

    @staticmethod
    def _ib_early_parameters(submission: OrderSubmission) -> dict[str, bool]:
        metadata = (submission.raw_payload or {}).get("metadata")
        if not isinstance(metadata, Mapping):
            return {}
        result = {}
        for name in _IB_EARLY_FIELDS:
            if name in metadata:
                value = metadata[name]
                if type(value) is not bool:
                    raise OrderExecutionError(f"{name} must be a Boolean")
                result[name] = value
        return result

    @staticmethod
    def _ib_early_readback(metadata: Mapping[str, Any]) -> dict[str, bool]:
        native = metadata.get("native", {})
        return {name: native[name] for name in _IB_EARLY_FIELDS if type(native.get(name)) is bool}

    @staticmethod
    def _crypto_venue() -> str:
        return "OKX"

    _crypto_spot_venue = _crypto_venue

    @staticmethod
    def _crypto_quote_currency(symbol: str) -> str:
        parts = str(symbol or "").strip().upper().split("/")
        if len(parts) != 2 or not all(parts):
            raise OrderExecutionError(
                "CCXT Crypto Spot symbol must use BASE/QUOTE format"
            )
        return parts[1]

    @staticmethod
    def _crypto_instrument_id(symbol: str) -> str:
        normalized = str(symbol or "").strip().upper()
        if normalized not in {"BTC/USDT", "ETH/USDT"}:
            raise OrderExecutionError(
                "CCXT Crypto Spot only supports BTC/USDT and ETH/USDT"
            )
        return f"crypto-spot:{normalized.replace('/', '-')}:OKX"

    @staticmethod
    def _crypto_perpetual_instrument_id(symbol: str) -> str:
        normalized = str(symbol or "").strip().upper()
        if normalized not in {"BTC/USDT:USDT", "ETH/USDT:USDT"}:
            raise OrderExecutionError(
                "CCXT Perpetual only supports BTC/USDT:USDT and ETH/USDT:USDT"
            )
        base = normalized.split("/", 1)[0]
        return f"crypto-perpetual:{base}-USDT:USDT:OKX"

    def _validate_crypto_spot_submission(
        self,
        submission: OrderSubmission,
        *,
        order_type: OrderType,
        tif: str,
    ) -> None:
        self._crypto_instrument_id(submission.symbol)
        if order_type not in {OrderType.LIMIT, OrderType.MARKET}:
            raise OrderExecutionError(
                "CCXT Crypto Spot only supports LIMIT and MARKET orders"
            )
        if tif != "GTC":
            raise OrderExecutionError("CCXT Crypto Spot orders require GTC")
        effect = self._normalise_position_effect(submission.position_effect)
        if effect in {PositionEffect.REDUCE, PositionEffect.REVERSE}:
            raise OrderExecutionError(
                "CCXT Crypto Spot does not support reduce-only or reverse semantics"
            )

    def _validate_crypto_perpetual_submission(
        self,
        submission: OrderSubmission,
        *,
        order_type: OrderType,
        tif: str,
    ) -> None:
        self._crypto_perpetual_instrument_id(submission.symbol)
        if not str(submission.quantity_decimal or "").strip():
            raise OrderExecutionError(
                "CRYPTO_PERPETUAL requires quantityDecimal as a decimal string"
            )
        try:
            normalized_quantity = canonical_decimal_string(submission.quantity_decimal)
        except (TypeError, ValueError) as exc:
            raise OrderExecutionError("quantityDecimal is invalid") from exc
        if Decimal(normalized_quantity) != Decimal(str(submission.quantity)):
            raise OrderExecutionError(
                "quantity and quantityDecimal must represent the same value"
            )
        if order_type is OrderType.LIMIT:
            if not str(submission.limit_price_decimal or "").strip():
                raise OrderExecutionError(
                    "Perpetual LIMIT orders require limitPriceDecimal"
                )
            try:
                normalized_limit = canonical_decimal_string(
                    submission.limit_price_decimal
                )
            except (TypeError, ValueError) as exc:
                raise OrderExecutionError("limitPriceDecimal is invalid") from exc
            if submission.limit_price is None or Decimal(normalized_limit) != Decimal(
                str(submission.limit_price)
            ):
                raise OrderExecutionError(
                    "limit_price and limitPriceDecimal must represent the same value"
                )
        if order_type not in {OrderType.LIMIT, OrderType.MARKET}:
            raise OrderExecutionError(
                "CCXT Perpetual only supports LIMIT and MARKET orders"
            )
        if tif not in {"GTC", "IOC"}:
            raise OrderExecutionError("CCXT Perpetual only supports GTC and IOC")
        if (
            str(submission.execution_policy_id or "").strip()
            != "okx-demo-usdt-perpetual-isolated-2x-v1"
        ):
            raise OrderExecutionError(
                "A reviewed Phase 5 executionPolicyId is required"
            )
        if submission.margin_mode not in (None, "", "ISOLATED"):
            raise OrderExecutionError("marginMode cannot override ISOLATED")
        if submission.leverage_decimal not in (None, "", "2"):
            raise OrderExecutionError("leverageDecimal cannot override fixed 2x")
        raw = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        forbidden_native = {
            "tdMode",
            "td_mode",
            "posSide",
            "pos_side",
            "lever",
            "leverage",
            "ccy",
            "params",
        }
        if forbidden_native.intersection(raw):
            raise OrderExecutionError(
                "Exchange-native perpetual parameters are not accepted"
            )
        effect = self._normalise_position_effect(submission.position_effect)
        if submission.reduce_only != (effect is PositionEffect.CLOSE):
            raise OrderExecutionError(
                "reduceOnly and positionEffect=CLOSE must be declared together"
            )
        if not submission.reduce_only and effect is not PositionEffect.OPEN:
            raise OrderExecutionError(
                "Perpetual risk-increasing orders require positionEffect=OPEN"
            )

    def _crypto_neutral_fields(
        self,
        submission: OrderSubmission,
        *,
        perpetual: bool = False,
        broker_order_id: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "instrument_id": (
                self._crypto_perpetual_instrument_id(submission.symbol)
                if perpetual
                else self._crypto_instrument_id(submission.symbol)
            ),
            "asset_class": "CRYPTO_PERPETUAL" if perpetual else "CRYPTO_SPOT",
            "venue": self._crypto_venue(),

            "quantity_decimal": canonical_decimal_string(str(submission.quantity)),
            "price_decimal": (
                canonical_decimal_string(
                    submission.limit_price_decimal
                    if perpetual and submission.limit_price_decimal is not None
                    else str(submission.limit_price)
                )
                if submission.limit_price is not None
                else None
            ),
        }
        if perpetual:
            result["quantity_decimal"] = canonical_decimal_string(
                submission.quantity_decimal
            )
        if perpetual:
            result.update(
                {
                    "execution_policy_id": submission.execution_policy_id,
                    "reduce_only": submission.reduce_only,
                    "position_effect": PositionEffect.CLOSE
                    if submission.reduce_only
                    else PositionEffect.OPEN,
                    "margin_mode": "ISOLATED",
                    "leverage_decimal": "2",
                }
            )
        if broker_order_id:
            result["broker_order_id"] = broker_order_id
        return result

    def _crypto_spot_neutral_fields(
        self,
        submission: OrderSubmission,
        *,
        broker_order_id: str | None = None,
    ) -> dict[str, Any]:
        return self._crypto_neutral_fields(
            submission, perpetual=False, broker_order_id=broker_order_id
        )

    async def _submit_crypto_spot_order(
        self,
        *,
        submission: OrderSubmission,
        command_id: str,
        exchange: str,
        tif: str,
    ) -> OrderResult:
        adapter_id, _environment = await self._active_adapter_identity()
        client = await self._ensure_ib_client()
        method = getattr(client, "place_order_v2", None)
        if not callable(method):
            raise OrderExecutionError(
                "Broker Runner client does not support V2 Crypto orders"
            )
        order_type = self._normalise_order_type(submission.order_type)
        payload = {
            "schemaVersion": "broker-order-request.v2",
            "commandId": command_id,
            "clientOrderId": str(submission.client_order_id or command_id),
            "assetClass": "CRYPTO_SPOT",
            "instrumentId": self._crypto_instrument_id(submission.symbol),
            "side": self._normalise_side(submission.side).value,
            "orderType": "MARKET" if order_type is OrderType.MARKET else "LIMIT",
            "quantityDecimal": canonical_decimal_string(str(submission.quantity)),
            "limitPriceDecimal": (
                canonical_decimal_string(submission.limit_price_decimal or str(submission.limit_price))
                if submission.limit_price is not None
                else None
            ),
            "stopPriceDecimal": None,
            "timeInForce": tif,
            "reduceOnly": False,
            "positionEffect": "AUTO",
            "positionGroupId": str(
                submission.position_group_id or "crypto-spot-paper"
            ),
            "legId": None,
        }
        purpose = ((submission.raw_payload or {}).get('metadata') or {}).get('executionPurpose', 'LEDGER_TRADING')
        update = BrokerOrderUpdateV2.model_validate(await method(payload, execution_purpose=purpose))
        if (
            update.instrument_id != payload["instrumentId"]
            or update.command_id != command_id
            or update.client_order_id != payload["clientOrderId"]
        ):
            raise OrderExecutionError(
                "Broker V2 submit acknowledgement identity mismatch"
            )
        status_map = {
            "PENDING_SUBMIT": OrderStatus.PENDING_SUBMIT.value,
            "SUBMITTED": OrderStatus.SUBMITTED.value,
            "PARTIALLY_FILLED": OrderStatus.SUBMITTED.value,
            "FILLED": OrderStatus.FILLED.value,
            "CANCELLED": OrderStatus.CANCELLED.value,
            "REJECTED": OrderStatus.REJECTED.value,
            "EXPIRED": OrderStatus.CANCELLED.value,
        }
        quote_currency = (
            submission.symbol.rsplit("/", 1)[-1].strip().upper()
            if "/" in submission.symbol
            else "USDT"
        )
        return OrderResult(
            adapter_id=adapter_id,
            adapter_order_id=update.identity.broker_order_id,
            status=status_map[update.status],
            filled=float(update.cumulative_filled_decimal),
            remaining=float(update.remaining_decimal),
            avg_fill_price=(
                float(update.average_fill_price_decimal)
                if update.average_fill_price_decimal is not None
                else None
            ),
            contract={"symbol": submission.symbol, "exchange": exchange},
            adapter_metadata={
                "schemaVersion": 1,
                "native": {},
                "diagnostics": {},
                "extensions": {
                    "brokerOrderUpdateV2": update.model_dump(
                        by_alias=True, mode="json"
                    ),
                    "accounting": {
                        "commission": {
                            "currency": quote_currency,
                            "source": "broker_fill",
                        },
                        "realizedPnl": {
                            "model": "matched_fill_ledger_v1",
                            "currency": quote_currency,
                            "priceMultiplier": 1.0,
                            "includeCommission": True,
                        },
                    },
                },
            },
        )

    async def _submit_crypto_perpetual_order(
        self,
        *,
        submission: OrderSubmission,
        command_id: str,
        exchange: str,
        tif: str,
    ) -> OrderResult:
        adapter_id, _environment = await self._active_adapter_identity()
        client = await self._ensure_ib_client()
        method = getattr(client, "place_order_v2", None)
        if not callable(method):
            raise OrderExecutionError(
                "Broker Runner client does not support V2 perpetual orders"
            )
        instrument_id = self._crypto_perpetual_instrument_id(submission.symbol)
        quantity_decimal = canonical_decimal_string(submission.quantity_decimal)
        order_type = self._normalise_order_type(submission.order_type)
        payload = {
            "schemaVersion": "broker-order-request.v2",
            "commandId": command_id,
            "clientOrderId": str(submission.client_order_id or command_id),
            "assetClass": "CRYPTO_PERPETUAL",
            "instrumentId": instrument_id,
            "side": self._normalise_side(submission.side).value,
            "orderType": "MARKET" if order_type is OrderType.MARKET else "LIMIT",
            "quantityDecimal": quantity_decimal,
            "limitPriceDecimal": (
                canonical_decimal_string(submission.limit_price_decimal)
                if order_type is OrderType.LIMIT
                else None
            ),
            "stopPriceDecimal": None,
            "timeInForce": tif,
            "reduceOnly": bool(submission.reduce_only),
            "positionEffect": "CLOSE" if submission.reduce_only else "OPEN",
            "positionGroupId": str(
                submission.position_group_id or "phase5-paper"
            ),
            "legId": None,
        }
        # Persist native funding facts without selecting or validating a broker
        # identity here. Runner repeats financial admission at the final writer.
        prepared = await client.prepare_perpetual_order(payload)
        for item in prepared.get('fundingEntries', []):
            await self._repository.upsert_funding_entry(item)
        purpose = ((submission.raw_payload or {}).get('metadata') or {}).get('executionPurpose', 'LEDGER_TRADING')
        update = BrokerOrderUpdateV2.model_validate(await method(payload, execution_purpose=purpose))
        if (
            update.instrument_id != instrument_id
            or update.command_id != command_id
            or update.client_order_id != payload["clientOrderId"]
        ):
            raise OrderExecutionError(
                "Broker V2 perpetual submit acknowledgement identity mismatch"
            )
        status_map = {
            "PENDING_SUBMIT": OrderStatus.PENDING_SUBMIT.value,
            "SUBMITTED": OrderStatus.SUBMITTED.value,
            "PARTIALLY_FILLED": OrderStatus.SUBMITTED.value,
            "FILLED": OrderStatus.FILLED.value,
            "CANCELLED": OrderStatus.CANCELLED.value,
            "REJECTED": OrderStatus.REJECTED.value,
            "EXPIRED": OrderStatus.CANCELLED.value,
        }
        return OrderResult(
            adapter_id=adapter_id,
            adapter_order_id=update.identity.broker_order_id,
            status=status_map[update.status],
            filled=float(update.cumulative_filled_decimal),
            remaining=float(update.remaining_decimal),
            avg_fill_price=(
                float(update.average_fill_price_decimal)
                if update.average_fill_price_decimal is not None
                else None
            ),
            contract={"symbol": submission.symbol, "exchange": exchange},
            adapter_metadata={
                "schemaVersion": 1,
                "native": {},
                "diagnostics": {},
                "extensions": {
                    "brokerOrderUpdateV2": update.model_dump(
                        by_alias=True, mode="json"
                    ),
                    "perpetualExecutionPolicy": {
                        "executionPolicyId": submission.execution_policy_id,
                        "marginMode": "ISOLATED",
                        "leverageDecimal": "2",
                        "reduceOnly": bool(submission.reduce_only),
                    },
                },
            },
        )


    async def modify_copilot_entry_limit(self, order_id: int, limit_price: float) -> OrderRecord:
        """Amend one existing IBKR order, keeping its native identity and quantity."""
        async with self._close_submission_lock:
            order = self._buffered_order_state.get(order_id) or await self._repository.get_by_id(order_id)
            if order is None:
                raise OrderNotFoundError(f"order {order_id} not found")
            if (not self._is_copilot_plan_entry(order) or order.order_type is not OrderType.LIMIT
                    or order.status not in {OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED}):
                raise OrderExecutionError("COPILOT_PLAN_LIMIT_NOT_WORKING")
            adapter, _ = await self._active_adapter_identity()
            if order.adapter_id != adapter or adapter != "ibkr_paper" or order.sec_type not in {"FUT", "STK"}:
                raise OrderExecutionError("COPILOT_PLAN_LIMIT_MODIFICATION_UNAVAILABLE")
            identifier = self._resolve_broker_identifier(order)
            if not identifier or not order.account or not order.client_order_id:
                raise OrderExecutionError("COPILOT_PLAN_LIMIT_NOT_WORKING")
            raw = order.raw_payload or {}
            currency = next((value for payload in self._iter_order_payload_mappings(order)
                             if (value := self._metadata_text(payload, "currency"))), None)
            currency = (currency or (self._settings.default_future_currency if order.sec_type == "FUT"
                                    else self._settings.default_stock_currency)).strip().upper()
            exchange = self._normalise_exchange(order.symbol, order.sec_type, order.exchange)
            tif = (self._metadata_text(order.pricing_trace_json or {}, "timeInForce")
                   or self._settings.default_time_in_force).strip().upper()
            submission = OrderSubmission(
                symbol=order.symbol, side=self._normalise_side(order.side or order.action),
                quantity=order.quantity, order_type=OrderType.LIMIT, limit_price=limit_price,
                sec_type=order.sec_type, last_trade_date=order.last_trade_date, local_symbol=order.local_symbol,
                primary_exchange=order.primary_exchange, trading_class=order.trading_class,
                contract_fingerprint=order.contract_fingerprint, position_effect=order.position_effect,
                client_order_id=order.client_order_id, account=order.account, raw_payload=raw,
                order_source=order.order_source, metrics_owner_id=order.metrics_owner_id,
            )
            await self._enforce_global_risk_gate(submission)

            async def send_modification():
                return await self._submit_to_ib(submission=submission, sec_type=order.sec_type,
                    exchange=exchange, currency=currency, tif=tif, adapter_order_id=identifier)

            try:
                result = (await self._exposure_admission.dispatch(order, submission, send_modification, modification=True)
                          if self._exposure_admission is not None else await send_modification())
                if result.adapter_id != adapter or str(result.adapter_order_id) != identifier:
                    raise OrderExecutionError("COPILOT_PLAN_LIMIT_CHANGE_UNCONFIRMED")
                client = await self._ensure_ib_client()
                orders = await client.request_open_orders()
            except (BrokerError, OptionDomainError) as exc:
                raise OrderExecutionError("COPILOT_PLAN_LIMIT_CHANGE_UNCONFIRMED") from exc
            for update in orders:
                native = (update.message or {}).get("order") or {}
                if (update.adapter_id == adapter and str(update.adapter_order_id) == identifier
                        and native.get("orderRef") == order.client_order_id and native.get("account") == order.account
                        and self._safe_float(native.get("lmtPrice")) == limit_price):
                    updated = await self._repository.update_fields(order_id, {
                        "price": limit_price, "limit_price": limit_price,
                        "price_decimal": canonical_decimal_string(str(limit_price)),
                    })
                    if updated is not None:
                        await self._maybe_publish_status(updated, datetime.now(timezone.utc), False, None,
                                                         previous_record=order)
                        return updated
            raise OrderExecutionError("COPILOT_PLAN_LIMIT_CHANGE_UNCONFIRMED")

    async def modify_stop_order(
        self,
        *,
        id: int | None = None,
        adapter_id: str | None = None,
        adapter_order_id: str | None = None,
        client_order_id: str | None = None,
        stop_price: float,
        reason: str | None = None,
        remaining_quantity: float | None = None,
        position_scope: Mapping[str, Any] | None = None,
        manual_price: bool = False,
    ) -> OrderRecord:
        """Modify the stop price of an active broker stop order."""
        async with self._close_submission_lock:
            return await self._modify_stop_order(
                id=id, adapter_id=adapter_id, adapter_order_id=adapter_order_id,
                client_order_id=client_order_id, stop_price=stop_price, reason=reason,
                remaining_quantity=remaining_quantity, position_scope=position_scope,
                manual_price=manual_price,
            )

    async def _modify_stop_order(
        self, *, id, adapter_id, adapter_order_id, client_order_id, stop_price, reason,
        remaining_quantity, position_scope, manual_price,
    ) -> OrderRecord:
        if stop_price is None or not math.isfinite(float(stop_price)) or float(stop_price) <= 0:
            raise OrderExecutionError("stop_price must be positive and finite")
        adapter_pair = bool(adapter_id and adapter_order_id)
        if bool(adapter_id) != bool(adapter_order_id):
            raise OrderExecutionError("adapter_id and adapter_order_id must be provided together")
        if sum((id is not None, client_order_id is not None, adapter_pair)) != 1:
            raise OrderExecutionError("exactly one order identifier must be provided")
        order = await self._repository.get_by_identifiers(
            id=id,
            adapter_id=adapter_id,
            adapter_order_id=adapter_order_id,
            client_order_id=client_order_id,
        )
        if order is None:
            raise OrderNotFoundError("order not found for stop modification")
        _require_legacy_order(order)
        from .managed_stop import is_managed_stop, native_observation
        managed = is_managed_stop(order)
        if (remaining_quantity is not None or position_scope is not None or manual_price) and not managed:
            raise OrderExecutionError("stop amendments require a managed position stop")
        if order.id is None:
            raise OrderNotFoundError("order is missing a primary key identifier")
        working = {OrderStatus.PRESUBMITTED, OrderStatus.SUBMITTED}
        if managed and order.status not in working:
            fingerprint = str(order.contract_fingerprint or "")
            contract_id = self._safe_int(fingerprint.removeprefix("conid:")) if fingerprint.startswith("conid:") else None
            if order.status != OrderStatus.INACTIVE or not order.adapter_order_id or not contract_id:
                raise OrderExecutionError("managed_stop_modification_requires_working_order")
            native = await native_observation(self, order, contract_id)
            if native.get("confirmed_stop_price") is None:
                raise OrderExecutionError("managed_stop_modification_requires_working_order")
        elif order.status in _TERMINAL_STATUSES:
            raise OrderExecutionError(f"cannot modify terminal order {order.id}")

        order_type = self._normalise_order_type(order.order_type)
        if order_type not in {OrderType.STOP, OrderType.STOP_LIMIT}:
            raise OrderExecutionError(
                f"cannot modify stop price for order type {order_type.value}"
            )

        identifier = self._resolve_broker_identifier(order)
        if identifier is None:
            awaited = await self._await_broker_identifier(
                order,
                timeout=self._market_cancel_identifier_timeout,
            )
            if awaited is None:
                raise OrderIdentifierUnavailableError(
                    f"order {order.id} has no broker identifier for stop modification"
                )
            order = awaited
            identifier = self._resolve_broker_identifier(order)
        if identifier is None:
            raise OrderIdentifierUnavailableError(
                f"order {order.id} has no broker identifier for stop modification"
            )
        broker_order_id = str(identifier)

        side = self._normalise_side(order.side or order.action)
        sec_type = (order.sec_type or "STK").strip().upper() or "STK"
        exchange = self._normalise_exchange(order.symbol, sec_type, order.exchange)
        # Orders retain incoming currency in their payload metadata, not a
        # currency column. Older records without it use the asset default.
        retained_currency = next((value for payload in self._iter_order_payload_mappings(order)
                                  if (value := self._metadata_text(payload, "currency"))), None)
        if sec_type == "FUT":
            currency = (
                (retained_currency or self._settings.default_future_currency)
                .strip()
                .upper()
            )
        else:
            currency = (
                (retained_currency or self._settings.default_stock_currency)
                .strip()
                .upper()
            )
        tif = "GTC" if managed else self._settings.default_time_in_force.strip().upper()

        submission = OrderSubmission(
            symbol=order.symbol,
            side=side,
            quantity=float(order.quantity or 0.0),
            order_type=order_type,
            limit_price=order.limit_price,
            stop_price=float(stop_price),
            tif=tif,
            exchange=exchange,
            currency=currency,
            account=order.account,
            sec_type=sec_type,
            last_trade_date=order.last_trade_date,
            strike=order.strike,
            right=order.right,
            underlying_symbol=order.underlying_symbol,
            multiplier=None,
            primary_exchange=order.primary_exchange,
            local_symbol=order.local_symbol,
            trading_class=order.trading_class,
            contract_fingerprint=order.contract_fingerprint,
            command_id=order.command_id,
            client_order_id=order.client_order_id,
            order_source=order.order_source,
            strategy=order.strategy,
            strategy_name=order.strategy_name,
            rule_id=order.rule_id,
            parent_order_id=order.parent_order_id,
            notes=self._merge_notes(order.notes, reason) if reason else order.notes,
            raw_payload=order.raw_payload,
            workflow_id=order.workflow_id,
            spec_hash=order.spec_hash,
            decision_trace_id=order.decision_trace_id,
            sim_run_id=order.sim_run_id,
            exec_plan_id=order.exec_plan_id,
            position_effect=order.position_effect,
            reduce_only=self._is_reduce_only_submission(OrderSubmission(
                symbol=order.symbol, side=side, quantity=float(order.quantity or 0.0),
                order_type=order_type, position_effect=order.position_effect, raw_payload=order.raw_payload)),
            package_id=order.package_id,
            package_version_id=order.package_version_id,
            deployment_id=order.deployment_id,
            position_group_id=order.position_group_id,
            order_spec_id=order.order_spec_id,
            signal_node_id=order.signal_node_id,
            ee_rule_id=order.ee_rule_id,
            intent_type=order.intent_type,
            intent_id=order.intent_id,
            correlation_id=order.correlation_id,
            pricing_policy=order.pricing_policy,
            pricing_trace_json=order.pricing_trace_json,
            invoker=order.invoker,
            invoker_type=order.invoker_type,
            invoker_price=order.invoker_price,
            metrics_owner_id=order.metrics_owner_id,
        )
        if managed:
            requested = remaining_quantity if remaining_quantity is not None else (
                float(order.quantity or 0) - float(order.filled_quantity or 0)
            )
            if requested is None or not math.isfinite(requested) or requested <= 0:
                raise OrderExecutionError("managed_stop_remaining_quantity_unavailable")
            submission.quantity = requested
            updated_links = None
            if position_scope is not None and not order.filled_quantity:
                raw = dict(order.raw_payload or {})
                metadata = dict(raw.get("metadata") or {})
                existing_scope = metadata.get("strategy_position_scope") or {}
                if any(position_scope.get(key) != existing_scope.get(key) for key in ("positionId", "ownerId")):
                    raise OrderExecutionError("managed_stop_position_scope_changed")
                if position_scope != existing_scope:
                    updated_links = position_scope.get("entryLinks")
                    metadata["strategy_position_scope"] = dict(position_scope)
                    metadata["performanceEntryLinks"] = updated_links
                    raw["metadata"] = metadata
                    submission.raw_payload = raw
                    order = replace(order, raw_payload=raw, entry_order_links=updated_links)
            await self._admit_close_submission(submission, order, order.adapter_id, update_reservation=False)
            # Native order quantity is total quantity, including existing fills.
            submission.quantity += float(order.filled_quantity or 0)
            previous_price = order.stop_price
            reserved = max(float(order.quantity or 0), submission.quantity)
            if reserved > float(order.quantity or 0) or updated_links is not None:
                fields = {"quantity": reserved, "quantity_decimal": canonical_decimal_string(str(reserved)),
                          "remaining_quantity": max(reserved - float(order.filled_quantity or 0), 0)}
                if updated_links is not None:
                    fields.update(raw_payload=order.raw_payload, entry_order_links=updated_links)
                reserve = await self._repository.update_fields(order.id, fields)
                if reserve is None:
                    raise OrderExecutionError("managed_stop_reservation_unavailable")
                order = reserve
        async def send_modification():
            return await self._submit_to_ib(
                submission=submission,
                sec_type=sec_type,
                exchange=exchange,
                currency=currency,
                tif=tif,
                adapter_order_id=broker_order_id,
                **({"managed_stop_amendment": "user" if manual_price else "strategy"} if managed else {}),
            )
        try:
            result = (await self._exposure_admission.dispatch(order, submission, send_modification, modification=True)
                      if self._exposure_admission is not None else await send_modification())
        except OptionDomainError as exc:
            raise OrderExecutionError(str(exc)) from exc
        except IBOrderError as exc:
            await self._handle_ib_gateway_failure(exc, context="modify_stop_order")
            raise OrderExecutionError(str(exc)) from exc
        except Exception as exc:
            await self._handle_ib_gateway_failure(exc, context="modify_stop_order")
            raise OrderExecutionError("failed to modify stop order") from exc

        accepted_quantity = None
        if managed:
            native = await native_observation(self, order, self._contract_id_from_submission(submission))
            if (native.get("confirmed_stop_price") == submission.stop_price
                    and native.get("quantity") == submission.quantity):
                accepted_quantity = submission.quantity
                result = replace(result, status=native["broker_status"],
                                 remaining=accepted_quantity - float(native.get("filled_quantity") or 0))
            else:
                # An amend rejection can leave the original broker stop working.
                # Keep its receipt and reserve until a broker read proves the outcome.
                old_price = native.get("confirmed_stop_price")
                submission.stop_price = old_price if old_price is not None else previous_price
                result = replace(
                    result, status=native["broker_status"] if old_price is not None else order.status.value,
                    remaining=max(reserved - float(order.filled_quantity or 0), float(result.remaining or 0)),
                )
        updated = await self._finalise_submission(
            order,
            submission,
            result,
            sec_type,
            exchange,
            tif,
        )
        if accepted_quantity is not None and updated.status in {OrderStatus.PRESUBMITTED, OrderStatus.SUBMITTED}:
            quantity = float(accepted_quantity)
            if quantity != float(updated.quantity or 0):
                updated = await self._repository.update_fields(updated.id, {
                    "quantity": quantity, "quantity_decimal": canonical_decimal_string(str(quantity)),
                }) or updated
        self._reset_ib_gateway_failure_streak()
        return updated

    async def cancel_order(
        self,
        order_id: int,
        *,
        reason: str | None = None,
        wait_for_identifier: bool = True,
    ) -> OrderRecord:
        """Cancel a persisted order by its identifier."""

        return await self.cancel_order_by_identifier(
            id=order_id,
            reason=reason,
            wait_for_identifier=wait_for_identifier,
        )

    async def cancel_order_by_identifier(
        self,
        *,
        id: int | None = None,
        adapter_id: str | None = None,
        adapter_order_id: str | int | None = None,
        client_order_id: str | None = None,
        reason: str | None = None,
        wait_for_identifier: bool = True,
    ) -> OrderRecord:
        """Cancel an order using any known identifier."""

        if id is not None:
            try:
                normalised_id = int(id)
            except (TypeError, ValueError) as exc:
                raise OrderExecutionError("invalid order identifier: id") from exc
        else:
            normalised_id = None
        normalised_ib = self._normalise_identifier(adapter_order_id)
        normalised_adapter = self._normalise_identifier(adapter_id)
        normalised_client = self._normalise_identifier(client_order_id)
        adapter_pair = bool(normalised_adapter and normalised_ib)
        if bool(normalised_adapter) != bool(normalised_ib):
            raise OrderExecutionError("adapter_id and adapter_order_id must be provided together")
        if sum((normalised_id is not None, normalised_client is not None, adapter_pair)) != 1:
            raise OrderExecutionError("exactly one order identifier must be provided")

        record = await self._repository.get_by_identifiers(
            id=normalised_id,
            adapter_id=normalised_adapter,
            adapter_order_id=normalised_ib,
            client_order_id=normalised_client,
        )
        if record is None or record.is_deleted:
            identifiers = {
                key: value
                for key, value in (
                    ("id", normalised_id),
                    ("adapter_id", normalised_adapter),
                    ("adapter_order_id", normalised_ib),
                    ("client_order_id", normalised_client),
                )
                if value is not None
            }
            joined = ", ".join(f"{key}={value}" for key, value in identifiers.items())
            raise OrderNotFoundError(
                f"order not found for identifiers: {joined or 'none provided'}"
            )
        return await self._cancel_record(
            record, reason, wait_for_identifier=wait_for_identifier
        )

    async def cancel_all_orders(self, *, reason: str | None = None) -> BulkCancelResult:
        """Cancel all active orders and report the outcome."""

        orders = await self._repository.list_open_orders()
        cancelled = 0
        failures: list[tuple[int, str]] = []
        for order in orders:
            try:
                await self._cancel_record(order, reason)
            except OrderExecutionError as exc:
                if order.id is not None:
                    failures.append((order.id, str(exc)))
            except OrderNotFoundError as exc:  # pragma: no cover - defensive guard
                if order.id is not None:
                    failures.append((order.id, str(exc)))
            else:
                cancelled += 1
        return BulkCancelResult(cancelled=cancelled, failed=failures)

    async def cancel_matching_broker_exit_orders(
        self,
        *,
        symbol: str,
        account: str | None = None,
        side: OrderSide | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
        reason: str | None = None,
        position_scope: str | None = None,
    ) -> BrokerExitCleanupResult:
        """Cancel live broker-side exit orders that can conflict with a hard close."""

        normalized_symbol = str(symbol or "").strip().upper()
        if not normalized_symbol:
            raise OrderExecutionError("symbol is required")
        normalized_account = str(account or "").strip().upper()
        normalized_local = str(local_symbol or "").strip().upper()
        expected_side = side.value if isinstance(side, OrderSide) else str(side or "").strip().upper()
        expected_contract_id = self._safe_int(contract_id)

        client = await self._ensure_ib_client()
        poll_open = getattr(client, "request_open_orders", None)
        if not callable(poll_open):
            raise OrderExecutionError("broker open-order polling is unavailable")
        try:
            updates = await poll_open()
        except Exception as exc:
            raise OrderExecutionError("failed to poll broker open orders") from exc

        cancelled = 0
        failures: list[tuple[str, str]] = []
        cancel_reason = reason or "Cancelled before risk hard close"
        for update in updates or []:
            message = update.message if isinstance(update.message, Mapping) else {}
            order_payload = message.get("order")
            order_payload = order_payload if isinstance(order_payload, Mapping) else {}
            contract_payload = message.get("contract")
            contract_payload = contract_payload if isinstance(contract_payload, Mapping) else {}

            order_side = str(order_payload.get("action") or "").strip().upper()
            if expected_side and order_side and order_side != expected_side:
                continue
            order_account = str(order_payload.get("account") or "").strip().upper()
            if normalized_account and order_account and order_account != normalized_account:
                continue

            contract_symbol = str(contract_payload.get("symbol") or "").strip().upper()
            contract_local = str(contract_payload.get("localSymbol") or "").strip().upper()
            contract_trading_class = str(contract_payload.get("tradingClass") or "").strip().upper()
            broker_contract_id = self._safe_int(contract_payload.get("conId"))
            if expected_contract_id is not None and broker_contract_id != expected_contract_id:
                continue
            if normalized_local and contract_local and contract_local != normalized_local:
                continue
            if expected_contract_id is None and not normalized_local:
                symbol_matches = normalized_symbol in {
                    contract_symbol,
                    contract_trading_class,
                    "".join(ch for ch in contract_local if ch.isalpha()),
                }
                if not symbol_matches:
                    continue

            order_ref = str(order_payload.get("orderRef") or "").strip()
            native_identifier = update.adapter_order_id or order_payload.get("orderId")
            persisted = None
            if native_identifier not in (None, ""):
                persisted = await self._repository.get_by_adapter_order_id(
                    update.adapter_id, str(native_identifier)
                )
            from .managed_stop import is_managed_stop, scope_id
            if position_scope is not None and (persisted is None or scope_id(persisted) != position_scope):
                continue
            if persisted is not None and is_managed_stop(persisted):
                try:
                    await self._cancel_record(persisted, cancel_reason)
                except Exception as exc:
                    failures.append((str(native_identifier), str(exc)))
                else:
                    cancelled += 1
                continue
            effect = self._normalise_position_effect(
                persisted.position_effect if persisted is not None else None
            )
            is_exit_order = effect in {
                PositionEffect.CLOSE,
                PositionEffect.REDUCE,
                PositionEffect.REVERSE,
            } or order_ref.startswith(("risk-", "risk:"))
            if not is_exit_order:
                continue

            ib_identifier = update.adapter_order_id or order_payload.get("orderId")
            if ib_identifier in (None, ""):
                continue
            identifier_text = str(ib_identifier)
            try:
                await client.cancel_order(identifier_text)
            except Exception as exc:
                failures.append((identifier_text, str(exc) or exc.__class__.__name__))
                continue
            cancelled += 1
            try:
                await self.handle_trade_update(
                    TradeUpdate(
                        adapter_id=update.adapter_id,
                        adapter_order_id=ib_identifier,
                        status=OrderStatus.CANCELLED.value,
                        filled=update.filled,
                        remaining=update.remaining,
                        event_time=datetime.now(timezone.utc),
                        rejection_reason=cancel_reason,
                        message={
                            "source": "risk.exit_cleanup",
                            "order": dict(order_payload),
                            "contract": dict(contract_payload),
                        },
                        client_order_id=update.client_order_id,
                    )
                )
            except Exception:
                LOGGER.warning(
                    "Cancelled broker exit order but failed to persist cleanup update",
                    extra={"adapter_order_id": identifier_text},
                    exc_info=True,
                )

        return BrokerExitCleanupResult(cancelled=cancelled, failed=failures)

    async def start_manual_sync_with_broker(
        self,
        *,
        lookback: timedelta | None = None,
        match_window: timedelta | None = None,
        include_stale: bool = False,
        trigger: str = "api",
        request_id: str | None = None,
    ) -> tuple[str, bool]:
        """Schedule a broker sync task and return ``(job_id, started)``."""

        async with self._manual_sync_lock:
            existing = self._manual_sync_task
            if existing is not None and not existing.done():
                job_id = self._manual_sync_job_id or existing.get_name()
                return job_id, False

            job_id = uuid4().hex
            task = asyncio.create_task(
                self._run_manual_sync_task(
                    job_id,
                    lookback=lookback,
                    match_window=match_window,
                    include_stale=include_stale,
                    trigger=trigger,
                    request_id=request_id,
                ),
                name=f"orders-manual-sync-{job_id}",
            )
            task.add_done_callback(self._handle_manual_sync_task_done)
            self._manual_sync_task = task
            self._manual_sync_job_id = job_id
            return job_id, True

    def _handle_manual_sync_task_done(self, task: asyncio.Task[None]) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception:
            LOGGER.exception("orders.sync.background_failed")

    async def _run_manual_sync_task(
        self,
        job_id: str,
        *,
        lookback: timedelta | None,
        match_window: timedelta | None,
        include_stale: bool,
        trigger: str,
        request_id: str | None,
    ) -> None:
        started_at = datetime.now(timezone.utc)
        updated: list[OrderRecord] = []
        status = "succeeded"
        error_text: str | None = None

        try:
            updated = await self.sync_with_broker(
                lookback=lookback,
                match_window=match_window,
                include_stale=include_stale,
            )
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception as exc:
            status = "failed"
            error_text = str(exc)
            LOGGER.exception("orders.sync.failed")
        finally:
            completed_at = datetime.now(timezone.utc)
            await self._publish_sync_completion(
                job_id=job_id,
                status=status,
                updated_count=len(updated),
                started_at=started_at,
                completed_at=completed_at,
                trigger=trigger,
                request_id=request_id,
                error=error_text,
            )
            async with self._manual_sync_lock:
                if self._manual_sync_job_id == job_id:
                    self._manual_sync_task = None
                    self._manual_sync_job_id = None

    async def sync_with_broker(
        self,
        *,
        lookback: timedelta | None = None,
        match_window: timedelta | None = None,
        include_stale: bool = False,
    ) -> list[OrderRecord]:
        """Poll IB for order status updates when realtime events are unavailable."""

        # IB may publish reqExecutions results through execDetailsEvent in
        # parallel with the HTTP poll response.  Retain this boundary so the
        # event consumer can distinguish executions that predate the sync
        # (replay) from executions created while/after the sync (live).
        self._last_broker_sync_started_at = datetime.now(timezone.utc)
        updates: list[TradeUpdate] = []

        # Manual sync with include_stale=True is expected to backfill historical
        # fills/metrics; do not truncate candidates to a recent 24h window.
        metrics_lookback_hours = 0.0 if include_stale else 24.0
        missing_metrics = await self._repository.list_orders_missing_trade_metrics(
            lookback_hours=metrics_lookback_hours
        )
        # Broker execution history is bounded. A manual sync must also replay
        # reports already persisted locally, including older cross-strategy closes.
        locally_refreshed: dict[int, OrderRecord] = {}
        if include_stale:
            for record in missing_metrics:
                if record.id is None or record.realized_pnl is not None:
                    continue
                if not self._allow_order_pnl_metric_updates(record):
                    continue
                await self._refresh_order_metrics(record.id)
                refreshed = await self._repository.get_by_id(record.id)
                if refreshed is not None and refreshed.realized_pnl is not None:
                    locally_refreshed[record.id] = refreshed
        client = await self._ensure_ib_client()
        buffer = lookback if lookback is not None else timedelta(minutes=5)
        if buffer <= timedelta(0):
            buffer = timedelta(minutes=5)
        backfill_filters: dict[str | None, datetime] = {}
        stale_cutoff_time = (
            None if include_stale else self._trade_update_cutoff_timestamp()
        )
        filtered_metrics: list[OrderRecord] = []
        stale_skipped = 0
        for record in missing_metrics:
            timestamp = record.executed_at or record.created_at
            if timestamp is None:
                continue
            if timestamp.tzinfo is None:
                normalized = timestamp.replace(tzinfo=timezone.utc)
            else:
                normalized = timestamp.astimezone(timezone.utc)
            candidate = normalized - buffer
            if stale_cutoff_time and normalized < stale_cutoff_time:
                stale_skipped += 1
                continue
            if stale_cutoff_time and candidate < stale_cutoff_time:
                candidate = stale_cutoff_time
            account_key = (record.account or "").strip() or None
            existing = backfill_filters.get(account_key)
            if existing is None or candidate < existing:
                backfill_filters[account_key] = candidate
            filtered_metrics.append(record)
        missing_metrics = filtered_metrics

        original_window = self._contextual_match_window
        original_unmatched_window = self._max_unmatched_update_window
        if match_window is not None and match_window > timedelta(0):
            self._contextual_match_window = match_window
        # Broker sync is an explicit recovery path. Realtime unmatched-update
        # retention must not cause historical execution backfills to be ignored.
        self._max_unmatched_update_window = None
        poll_open = getattr(client, "request_open_orders", None)

        LOGGER.info(
            "Starting manual broker synchronisation (missing_metrics=%s stale_skipped=%s include_stale=%s)",
            len(missing_metrics),
            stale_skipped,
            include_stale,
        )
        poll_attempts = 0
        poll_successes = 0
        execution_poll_attempts = 0
        execution_poll_successes = 0
        poll_failures: list[str] = []
        if callable(poll_open):
            poll_attempts += 1
            try:
                updates.extend(await poll_open())
                poll_successes += 1
            except Exception:  # pragma: no cover - network failure
                poll_failures.append("open_orders")
                LOGGER.warning("Failed to poll open orders from IB")

        poll_completed = getattr(client, "request_completed_orders", None)
        if callable(poll_completed):
            poll_attempts += 1
            try:
                updates.extend(await poll_completed())
                poll_successes += 1
            except Exception:  # pragma: no cover - network failure
                poll_failures.append("completed_orders")
                LOGGER.warning("Failed to poll completed orders from IB")

        poll_exec = getattr(client, "request_executions", None)
        if callable(poll_exec):
            if backfill_filters:
                client_settings = getattr(client, "_settings", None)
                original_account = getattr(client_settings, "account", None)
                for account, since_time in sorted(
                    backfill_filters.items(),
                    key=lambda item: ((item[0] or ""), item[1]),
                ):
                    target_account = account or original_account
                    try:
                        if (
                            client_settings is not None
                            and getattr(client_settings, "account", None)
                            != target_account
                        ):
                            client_settings.account = target_account  # type: ignore[attr-defined]
                        poll_attempts += 1
                        execution_poll_attempts += 1
                        execution_updates = await poll_exec(since=since_time)
                        updates.extend(execution_updates)
                        poll_successes += 1
                        execution_poll_successes += 1
                    except Exception:  # pragma: no cover - network failure
                        poll_failures.append("executions")
                        LOGGER.warning("Failed to poll executions from IB")
                    finally:
                        if (
                            client_settings is not None
                            and getattr(client_settings, "account", None)
                            != original_account
                        ):
                            client_settings.account = original_account  # type: ignore[attr-defined]
                try:
                    poll_attempts += 1
                    execution_poll_attempts += 1
                    execution_updates = await poll_exec()
                    updates.extend(execution_updates)
                    poll_successes += 1
                    execution_poll_successes += 1
                except Exception:  # pragma: no cover - network failure
                    poll_failures.append("executions_unfiltered")
                    LOGGER.warning("Failed to poll unfiltered executions from IB")
            else:
                try:
                    poll_attempts += 1
                    execution_poll_attempts += 1
                    execution_updates = await poll_exec()
                    updates.extend(execution_updates)
                    poll_successes += 1
                    execution_poll_successes += 1
                except Exception:  # pragma: no cover - network failure
                    poll_failures.append("executions")
                    LOGGER.warning("Failed to poll executions from IB")
        if poll_attempts > 0 and poll_successes == 0:
            failure_text = ",".join(poll_failures) or "unknown"
            raise OrderExecutionError(f"broker_sync_poll_failed: {failure_text}")
        if (
            missing_metrics
            and callable(poll_exec)
            and execution_poll_attempts > 0
            and execution_poll_successes == 0
        ):
            failure_text = ",".join(
                failure for failure in poll_failures if failure.startswith("executions")
            ) or "executions"
            raise OrderExecutionError(
                f"broker_sync_execution_poll_failed: {failure_text}"
            )

        processed: dict[int, OrderRecord] = dict(locally_refreshed)
        unmatched_replay_updates = 0
        for update in updates:
            # Broker polls replay snapshots and historical executions.  A
            # missing local order is expected for broker-native orders and
            # for records intentionally removed by a schema reset.  Keep the
            # normal matching path, but do not treat an unmatched replay as a
            # realtime race that needs warning-level logs or retry buffering.
            update.suppress_retry = True
            try:
                record = await self.handle_trade_update(update)
            except OrderExecutionError:
                LOGGER.warning("Failed to process trade update from IB poll")
                continue
            if record is None or record.id is None:
                unmatched_replay_updates += 1
                exec_keys = self._extract_execution_identifiers(update)
                perm_key = self._extract_perm_identifier(update)
                LOGGER.debug(
                    "Broker sync skipped update; no matching order (adapter_order_id=%s client_order_id=%s)",
                    update.adapter_order_id,
                    update.client_order_id,
                    extra={
                        "orders.update.source": (update.message or {}).get("source")
                        if isinstance(update.message, dict)
                        else None,
                        "orders.update.commission": update.commission,
                        "orders.update.realized_pnl": update.realized_pnl,
                        "orders.update.unrealized_pnl": update.unrealized_pnl,
                        "orders.update.exec_keys": ",".join(exec_keys)
                        if exec_keys
                        else None,
                        "orders.update.perm_id": perm_key,
                    },
                )
                continue
            processed[record.id] = record

        if unmatched_replay_updates:
            LOGGER.info(
                "Broker synchronisation skipped %s replay updates without local orders",
                unmatched_replay_updates,
                extra={
                    "orders.sync.unmatched_replay_updates": unmatched_replay_updates,
                },
            )

        try:
            if not processed:
                LOGGER.info("Broker synchronisation completed with no updates")
                return []

            await self._flush_order_updates()
            refreshed_processed: dict[int, OrderRecord] = {}
            for order_id, record in processed.items():
                try:
                    refreshed = await self._repository.get_by_id(order_id)
                except Exception:
                    refreshed = None
                refreshed_processed[order_id] = refreshed or record
            processed = refreshed_processed
            LOGGER.info(
                "Broker synchronisation applied updates to %s orders", len(processed)
            )
            return [processed[order_id] for order_id in sorted(processed)]
        finally:
            self._contextual_match_window = original_window
            self._max_unmatched_update_window = original_unmatched_window

    async def handle_trade_update(
        self, update: TradeUpdate, *, _skip_cache: bool = False
    ) -> OrderRecord | None:
        """Apply trade updates coming from the IB gateway to persisted orders."""

        if _option_trade_update(update):
            return None  # Options executions are reconciled by the Options journal.

        # reqExecutions responses are also emitted by IB through the realtime
        # execDetails callback and cross the Broker Runner Redis event stream.
        # Classify them again at the consumer boundary so replay semantics do
        # not depend on an in-process flag surviving transport.  Some ib_async
        # callback signatures expose req_id and some expose only (trade, fill),
        # so the sync start boundary is the authoritative fallback.
        message = update.message if isinstance(update.message, Mapping) else {}
        if message.get("source") in {"execDetailsEvent", "commissionReportEvent"}:
            try:
                if int(message.get("req_id")) >= 0:
                    update.suppress_retry = True
            except (TypeError, ValueError):
                event_time = self._ensure_aware_datetime(update.event_time)
                sync_started_at = self._last_broker_sync_started_at
                if (
                    event_time is not None
                    and sync_started_at is not None
                    and event_time <= sync_started_at
                ):
                    update.suppress_retry = True

        order = None
        _symbol_hint_cache: dict[str, str | None] = {"value": None}
        _symbol_hint_resolved = False

        def _resolve_symbol_hint() -> str | None:
            nonlocal _symbol_hint_resolved
            if _symbol_hint_resolved:
                return _symbol_hint_cache["value"]
            _symbol_hint_resolved = True
            context = self._extract_trade_match_context(update)
            if context is None:
                _symbol_hint_cache["value"] = None
                return None
            symbols = self._symbol_candidates_for_match(context)
            hint = symbols[0] if symbols else None
            _symbol_hint_cache["value"] = hint
            return hint

        exec_keys = self._extract_execution_identifiers(update)
        for key in exec_keys:
            cached_id = self._exec_match_cache.get((update.adapter_id, key))
            if cached_id is None:
                continue
            candidate = await self._repository.get_by_id(cached_id)
            if candidate is not None and self._matches_managed_stop_update(candidate, update):
                order = candidate
                break

        if order is None:
            order = await self._locate_order(update)
        if order is None:
            if (
                update.commission not in (None, 0)
                or (update.realized_pnl not in (None, 0))
                or (update.unrealized_pnl not in (None, 0))
            ):
                LOGGER.info(
                    "Trade update with metrics queued due to missing order match (adapter_order_id=%s client_order_id=%s commission=%s realized=%s unrealized=%s)",
                    update.adapter_order_id,
                    update.client_order_id,
                    update.commission,
                    update.realized_pnl,
                    update.unrealized_pnl,
                )
            if getattr(update, "suppress_retry", False):
                LOGGER.debug(
                    "Discarding suppressed trade update (adapter_order_id=%s client_order_id=%s)",
                    update.adapter_order_id,
                    update.client_order_id,
                )
                return None
            if _skip_cache:
                LOGGER.debug(
                    "Discarding unmatched trade update during replay: adapter_order_id=%s client_order_id=%s",
                    update.adapter_order_id,
                    update.client_order_id,
                )
                return None

            cached = await self._cache_trade_update(update)
            LOGGER.debug(
                "Buffered trade update awaiting matching order: adapter_order_id=%s client_order_id=%s cached=%s",
                update.adapter_order_id,
                update.client_order_id,
                cached,
            )
            try:
                await self._schedule_unmatched_retry(update)
            except Exception:
                pass
            return None

        perm_identifier = self._extract_perm_identifier(update)
        if perm_identifier:
            normalized_perm = self._normalise_identifier(perm_identifier)
            if normalized_perm:
                assign_to_current = False
                existing = await self._repository.get_by_adapter_order_ref(
                    update.adapter_id, normalized_perm
                )
                if existing is not None and existing.id is not None:
                    if not self._matches_managed_stop_update(existing, update):
                        return None
                    if order is None or existing.id == order.id:
                        LOGGER.debug(
                            "orders.perm_id.match",
                            extra={
                                "orders.perm_id": normalized_perm,
                                "orders.previous_id": existing.id,
                                "orders.new_id": order.id if order else None,
                            },
                        )
                        order = existing
                    else:
                        update_symbol = _resolve_symbol_hint()
                        existing_symbol = self._normalize_symbol_for_match(
                            existing.symbol
                        )
                        if (
                            update_symbol
                            and existing_symbol
                            and update_symbol != existing_symbol
                            and order.id is not None
                        ):
                            LOGGER.info(
                                "Reassigning permId %s from order %s to order %s after symbol mismatch",
                                normalized_perm,
                                existing.id,
                                order.id,
                                extra={
                                    "orders.perm_id": normalized_perm,
                                    "orders.previous_id": existing.id,
                                    "orders.target_id": order.id,
                                    "orders.update_symbol": update_symbol,
                                },
                            )
                            assign_to_current = True
                        else:
                            LOGGER.debug(
                                "orders.perm_id.preferred_existing",
                                extra={
                                    "orders.perm_id": normalized_perm,
                                    "orders.previous_id": existing.id,
                                    "orders.new_id": order.id if order else None,
                                },
                            )
                            order = existing
                elif order is not None and order.id is not None:
                    assign_to_current = True

                if assign_to_current and order is not None and order.id is not None:
                    try:
                        await self._repository.update_fields(
                            order.id,
                            {"adapter_order_ref": normalized_perm},
                        )
                    except IntegrityError:
                        conflict = await self._repository.get_by_adapter_order_ref(
                            update.adapter_id, normalized_perm
                        )
                        if (
                            conflict is not None
                            and conflict.id is not None
                            and conflict.id != order.id
                        ):
                            LOGGER.info(
                                "Clearing conflicting permId %s from order %s before assignment to %s",
                                normalized_perm,
                                conflict.id,
                                order.id,
                                extra={
                                    "orders.perm_id": normalized_perm,
                                    "orders.conflict_id": conflict.id,
                                    "orders.target_id": order.id,
                                },
                            )
                            base_update = getattr(
                                type(self._repository), "update_fields", None
                            )
                            if base_update is None:
                                await self._repository.update_fields(
                                    conflict.id, {"adapter_order_ref": None}
                                )
                                await self._repository.update_fields(
                                    order.id, {"adapter_order_ref": normalized_perm}
                                )
                            else:
                                await base_update(
                                    self._repository, conflict.id, {"adapter_order_ref": None}
                                )
                                await base_update(
                                    self._repository,
                                    order.id,
                                    {"adapter_order_ref": normalized_perm},
                                )
                        else:
                            raise

        if order.id is not None:
            buffered = self._buffered_order_state.get(order.id)
            if buffered is not None:
                order = self._snapshot_order(buffered)

        order = await self._replay_cached_updates(
            order,
            (
                update.adapter_order_id,
                update.client_order_id,
                self._extract_perm_identifier(update),
            ),
        )

        previous_status = order.status
        updated = await self._apply_trade_update(order, update)
        if exec_keys:
            updated = await self._replay_cached_updates(updated, exec_keys)
        await self._maybe_cancel_sibling_exit_orders_after_fill(
            previous=order,
            updated=updated,
            previous_status=previous_status,
        )
        return updated

    async def _maybe_cancel_sibling_exit_orders_after_fill(
        self,
        *,
        previous: OrderRecord,
        updated: OrderRecord | None,
        previous_status: OrderStatus | None,
    ) -> None:
        if updated is None:
            return
        if previous_status is OrderStatus.FILLED or updated.status is not OrderStatus.FILLED:
            return
        if not self._order_is_exit_submission(updated):
            return
        symbol = str(updated.symbol or "").strip().upper()
        if not symbol:
            return
        side_value = getattr(updated.side, "value", updated.side) or updated.action
        try:
            side = OrderSide(str(side_value).strip().upper())
        except ValueError:
            side = None
        contract_id = self._contract_id_from_fingerprint(updated.contract_fingerprint)
        from .managed_stop import scope_id
        reason = f"Cancelled sibling exit after order {updated.id} filled"
        try:
            await self.cancel_matching_broker_exit_orders(
                symbol=symbol,
                account=updated.account,
                side=side,
                contract_id=contract_id,
                local_symbol=updated.local_symbol,
                reason=reason,
                **({"position_scope": scope_id(updated)} if scope_id(updated) else {}),
            )
        except Exception:
            LOGGER.warning(
                "Failed to cancel sibling exit orders after fill",
                extra={
                    "orders.id": updated.id,
                    "symbol": symbol,
                    "local_symbol": updated.local_symbol,
                    "contract_fingerprint": updated.contract_fingerprint,
                },
                exc_info=True,
            )

    def _contract_id_from_fingerprint(self, fingerprint: str | None) -> int | None:
        text = str(fingerprint or "").strip()
        if not text:
            return None
        lower = text.lower()
        if lower.startswith("conid:"):
            text = text.split(":", 1)[1]
        return self._safe_int(text)

    async def _create_pending_record(
        self,
        submission: OrderSubmission,
        command_id: str,
        sec_type: str,
        exchange: str,
        tif: str,
        now: datetime,
        adapter_id: str,
    ) -> OrderRecord:
        metrics_owner_id = self._resolve_submission_metrics_owner(submission)
        submission.metrics_owner_id = metrics_owner_id
        raw_payload: Mapping[str, Any] | None = None
        if isinstance(submission.raw_payload, Mapping):
            raw_payload = dict(submission.raw_payload)
        decision_trace_id = _truncate_varchar(
            getattr(submission, "decision_trace_id", None)
            or (
                raw_payload.get("decision_trace_id")
                if isinstance(raw_payload, Mapping)
                else None
            )
        )
        workflow_id = _truncate_varchar(
            getattr(submission, "workflow_id", None)
            or (
                raw_payload.get("workflow_id") or raw_payload.get("workflowId")
                if isinstance(raw_payload, Mapping)
                else None
            )
        )
        spec_hash = _truncate_varchar(
            getattr(submission, "spec_hash", None)
            or (
                raw_payload.get("spec_hash") or raw_payload.get("specHash")
                if isinstance(raw_payload, Mapping)
                else None
            )
        )
        sim_run_id = _truncate_varchar(
            getattr(submission, "sim_run_id", None)
            or (
                raw_payload.get("sim_run_id")
                if isinstance(raw_payload, Mapping)
                else None
            )
        )
        exec_plan_id = _truncate_varchar(
            getattr(submission, "exec_plan_id", None)
            or (
                raw_payload.get("exec_plan_id")
                if isinstance(raw_payload, Mapping)
                else None
            )
        )

        strategy_value = _truncate_varchar(submission.strategy)
        strategy_name_value = _truncate_varchar(submission.strategy_name)
        rule_id_value = _truncate_varchar(submission.rule_id)
        command_id_value = _truncate_varchar(command_id)
        client_order_id_value = _truncate_varchar(submission.client_order_id)
        account_value = _truncate_varchar(submission.account) if self._is_reduce_only_submission(submission) else None
        parent_order_id_value = _truncate_varchar(submission.parent_order_id)
        invoker_value = _truncate_varchar(submission.invoker)
        invoker_type_value = _truncate_varchar(submission.invoker_type)
        metrics_owner_value = _truncate_varchar(metrics_owner_id)
        if metrics_owner_value:
            strategy_value = metrics_owner_value
        last_trade_date_value = _truncate_varchar(submission.last_trade_date)
        right_value = _truncate_varchar(submission.right)
        underlying_symbol_value = _truncate_varchar(submission.underlying_symbol)
        primary_exchange_value = _truncate_varchar(submission.primary_exchange)
        local_symbol_value = _truncate_varchar(submission.local_symbol)
        trading_class_value = _truncate_varchar(submission.trading_class)
        contract_fingerprint_value = _truncate_varchar(submission.contract_fingerprint)
        position_effect_value = self._normalise_position_effect(
            submission.position_effect
        )
        spec_exit_key = self._spec_exit_submission_key(submission)

        record = OrderRecord(
            command_id=command_id_value,
            client_order_id=client_order_id_value,
            spec_exit_key=spec_exit_key,
            spec_exit_dispatch_state="PREPARED" if spec_exit_key else None,
            adapter_id=adapter_id,
            adapter_metadata=empty_adapter_metadata(),
            symbol=submission.symbol,
            action=submission.side.value,
            side=submission.side,
            quantity=submission.quantity,
            order_type=submission.order_type,
            price=submission.limit_price,
            limit_price=submission.limit_price,
            stop_price=submission.stop_price,
            status=OrderStatus.PENDING_SUBMIT if spec_exit_key else OrderStatus.SUBMITTED,
            order_timestamp=now,
            order_source=submission.order_source,
            strategy=strategy_value,
            strategy_name=strategy_name_value,
            rule_id=rule_id_value,
            position_effect=position_effect_value,
            execution_policy_id=_truncate_varchar(
                submission.execution_policy_id
            ),
            reduce_only=bool(submission.reduce_only),
            margin_mode=(
                "ISOLATED"
                if str(submission.sec_type or "").upper() == "CRYPTO_PERPETUAL"
                else _truncate_varchar(submission.margin_mode)
            ),
            leverage_decimal=(
                "2"
                if str(submission.sec_type or "").upper() == "CRYPTO_PERPETUAL"
                else canonical_decimal_string(submission.leverage_decimal)
                if submission.leverage_decimal not in (None, "")
                else None
            ),
            parent_order_id=parent_order_id_value,
            exchange=exchange,
            sec_type=sec_type,
            last_trade_date=last_trade_date_value,
            strike=submission.strike,
            right=right_value,
            underlying_symbol=underlying_symbol_value,
            primary_exchange=primary_exchange_value,
            local_symbol=local_symbol_value,
            trading_class=trading_class_value,
            contract_fingerprint=contract_fingerprint_value,
            notes=submission.notes,
            account=account_value,
            invoker=invoker_value,
            invoker_type=invoker_type_value,
            invoker_price=submission.invoker_price,
            raw_payload=raw_payload,
            workflow_id=workflow_id,
            spec_hash=spec_hash,
            decision_trace_id=decision_trace_id,
            sim_run_id=sim_run_id,
            exec_plan_id=exec_plan_id,
            package_id=submission.package_id,
            package_version_id=submission.package_version_id,
            deployment_id=submission.deployment_id,
            position_group_id=submission.position_group_id,
            order_spec_id=_truncate_varchar(submission.order_spec_id),
            signal_node_id=_truncate_varchar(submission.signal_node_id),
            ee_rule_id=_truncate_varchar(submission.ee_rule_id),
            intent_type=_truncate_varchar(submission.intent_type),
            intent_id=_truncate_varchar(submission.intent_id),
            correlation_id=_truncate_varchar(submission.correlation_id)
            or decision_trace_id,
            pricing_policy=_truncate_varchar(submission.pricing_policy),
            pricing_trace_json=dict(submission.pricing_trace_json)
            if isinstance(submission.pricing_trace_json, Mapping)
            else None,
            metrics_owner_id=metrics_owner_value,
        )
        owned_scope = (record.raw_payload or {}).get("metadata", {}).get("strategy_position_scope")
        if owned_scope is not None:
            from .strategy_positions import owned_close_scope, StrategyPositionError
            try:
                owned = await owned_close_scope(self, record, owned_scope)
            except StrategyPositionError as exc:
                raise OrderExecutionError(str(exc)) from exc
            record.entry_order_links = owned["entryLinks"]
            record.position_opened_at = self._parse_datetime_hint(owned["openedAt"])
            record.entry_strategy_ids = [record.metrics_owner_id]
            record.entry_strategy_names = [record.strategy_name] if record.strategy_name else []
        preview_attribution = None if owned_scope is not None else await self._preview_exit_trade_attribution(record)
        if preview_attribution is not None:
            self._apply_trade_attribution_owner(record, preview_attribution)
            record.position_side = preview_attribution.position_side
            record.position_opened_at = preview_attribution.opened_at
            record.entry_order_links = [
                link.as_dict() for link in preview_attribution.entry_links
            ]
            record.entry_strategy_ids = list(preview_attribution.strategy_ids)
            record.entry_strategy_names = list(preview_attribution.strategy_names)
        # Keep the intended lot links stable across partial fills and later
        # order annotations. This is captured only for newly submitted orders.
        performance_payload = dict(record.raw_payload or {})
        performance_metadata = dict(performance_payload.get("metadata") or {})
        if record.spec_exit_key:
            performance_metadata["spec_exit_request"] = self._spec_exit_request_identity(submission)
            if "performanceEntryLinks" in performance_metadata:
                record.entry_order_links = performance_metadata["performanceEntryLinks"]
            else:
                performance_metadata["performanceEntryLinks"] = list(record.entry_order_links or [])
        else:
            performance_metadata["performanceEntryLinks"] = list(record.entry_order_links or [])
        performance_payload["metadata"] = performance_metadata
        record.raw_payload = performance_payload
        return await self._repository.create(record)

    def _resolve_submission_metrics_owner(
        self, submission: OrderSubmission
    ) -> str | None:
        owner = self._normalise_identifier(
            getattr(submission, "metrics_owner_id", None)
        )
        if owner:
            return owner
        payload = submission.raw_payload
        if isinstance(payload, Mapping):
            owner = self._normalise_identifier(payload.get("metrics_owner_id"))
            if owner:
                return owner
            metadata = payload.get("metadata")
            if isinstance(metadata, Mapping):
                owner = self._normalise_identifier(metadata.get("metrics_owner_id"))
                if owner:
                    return owner
        return None

    @staticmethod
    def _metadata_int(metadata: Mapping[str, Any], *keys: str) -> int | None:
        for key in keys:
            value = metadata.get(key)
            if value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return None

    @staticmethod
    def _metadata_mapping(
        metadata: Mapping[str, Any],
        *keys: str,
    ) -> Mapping[str, Any] | None:
        for key in keys:
            value = metadata.get(key)
            if isinstance(value, Mapping):
                return dict(value)
        return None

    async def _finalise_submission(self, order, *args, **kwargs):
        try:
            updated = await self._finalise_submission_impl(order, *args, **kwargs)
            result = kwargs.get('result') if 'result' in kwargs else args[1] if len(args) > 1 else None
            if result is not None:
                from .future_protection import register_native_protection
                await register_native_protection(self, updated, result)
            return updated
        finally:
            if order.id is not None:
                self._inflight_submission_ids.discard(order.id)
                self._lifecycle_events.notify(order.id)

    async def _finalise_submission_impl(
        self,
        order: OrderRecord,
        submission: OrderSubmission,
        result: OrderResult,
        sec_type: str,
        exchange: str,
        tif: str,
    ) -> OrderRecord:
        if order.id is None:
            raise OrderExecutionError("order is missing a primary key identifier")

        current = await self._repository.get_by_id(order.id)
        if current is not None:
            order = current

        event_time = datetime.now(timezone.utc)
        if result.adapter_id != order.adapter_id:
            raise OrderExecutionError(
                f"broker result adapter mismatch: expected {order.adapter_id}, got {result.adapter_id}"
            )
        adapter_order_id = self._normalise_identifier(result.adapter_order_id)
        adapter_order_ref = self._normalise_identifier(result.adapter_order_ref)
        adapter_metadata = validate_adapter_metadata(result.adapter_metadata)
        if result.adapter_id in _IBKR_ADAPTER_IDS:
            retained_early = self._ib_early_readback(validate_adapter_metadata(order.adapter_metadata))
            if retained_early:
                adapter_metadata["native"] = {**retained_early, **adapter_metadata.get("native", {})}
                adapter_metadata = validate_adapter_metadata(adapter_metadata)
        original_status = order.status
        result_status = self._coerce_status(result.status)
        status = result_status or OrderStatus.SUBMITTED
        terminal_statuses = {
            OrderStatus.REJECTED,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.FILLED,
        }
        if original_status in terminal_statuses:
            status = original_status
        if status is OrderStatus.PENDING_SUBMIT:
            status = OrderStatus.SUBMITTED

        filled = result.filled if result.filled is not None else None
        remaining = result.remaining if result.remaining is not None else None
        avg_fill_price = result.avg_fill_price

        expected_quantity = submission.quantity or 0.0
        if (
            self._is_market_order_type(submission.order_type)
            and filled is not None
            and expected_quantity
            and filled >= expected_quantity
        ):
            status = OrderStatus.FILLED
            remaining = 0.0

        if (
            status is OrderStatus.SUBMITTED
            and remaining is not None
            and remaining <= 0
            and filled is not None
            and filled > 0
        ):
            status = OrderStatus.FILLED

        if self._is_unconfirmed_empty_inactive_result(
            order_type=submission.order_type,
            status=status,
            filled=filled,
            remaining=remaining,
            avg_fill_price=avg_fill_price,
        ):
            LOGGER.info(
                "Ignoring empty Inactive submission acknowledgement for market order %s",
                order.id,
                extra={
                    "orders.id": order.id,
                    "orders.adapter_order_id": adapter_order_id,
                    "orders.status": status.value
                    if isinstance(status, OrderStatus)
                    else status,
                },
            )
            status = OrderStatus.SUBMITTED
            filled_value = self._safe_float(filled)
            if filled_value is not None and abs(filled_value) <= 1e-9:
                filled = None
            remaining_value = self._safe_float(remaining)
            if remaining_value is not None and abs(remaining_value) <= 1e-9:
                remaining = None

        if (
            order.adapter_id in _IBKR_ADAPTER_IDS and submission.order_type == OrderType.LIMIT
            and status in {OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED}
            and not filled and remaining == 0
        ):
            remaining = None

        updates: dict[str, Any] = {
            "status": status,
            "exchange": exchange,
            "sec_type": sec_type,
            "order_type": submission.order_type,
            "price": submission.limit_price,
            "limit_price": submission.limit_price,
            "stop_price": submission.stop_price,
            "adapter_metadata": adapter_metadata,
        }
        if adapter_order_ref:
            updates["adapter_order_ref"] = adapter_order_ref

        reassigned_snapshot: OrderRecord | None = None
        reassigned_include_metrics = False

        if result.contract and isinstance(result.contract, Mapping):
            exchange_value = result.contract.get("exchange")
            if isinstance(exchange_value, str) and exchange_value.strip():
                updates["exchange"] = exchange_value.strip().upper()
            primary_exchange_value = result.contract.get(
                "primaryExchange"
            ) or result.contract.get("primary_exchange")
            if (
                isinstance(primary_exchange_value, str)
                and primary_exchange_value.strip()
            ):
                updates["primary_exchange"] = primary_exchange_value.strip().upper()
            local_symbol_value = result.contract.get(
                "localSymbol"
            ) or result.contract.get("local_symbol")
            if isinstance(local_symbol_value, str) and local_symbol_value.strip():
                updates["local_symbol"] = local_symbol_value.strip()
            trading_class_value = result.contract.get(
                "tradingClass"
            ) or result.contract.get("trading_class")
            if isinstance(trading_class_value, str) and trading_class_value.strip():
                updates["trading_class"] = trading_class_value.strip()
            last_trade_date_value = (
                result.contract.get("lastTradeDateOrContractMonth")
                or result.contract.get("last_trade_date")
                or result.contract.get("lastTradeDate")
            )
            if isinstance(last_trade_date_value, str) and last_trade_date_value.strip():
                updates["last_trade_date"] = last_trade_date_value.strip()
            con_id_value = self._safe_int(
                result.contract.get("conId") or result.contract.get("con_id")
            )
            if con_id_value is not None:
                updates["contract_fingerprint"] = f"conid:{con_id_value}"
            elif (
                "contract_fingerprint" not in updates
                and isinstance(local_symbol_value, str)
                and local_symbol_value.strip()
            ):
                updates[
                    "contract_fingerprint"
                ] = f"local:{local_symbol_value.strip().upper()}"

        if adapter_order_id:
            # Check if this adapter_order_id already exists for a different order
            existing_order = await self._repository.get_by_adapter_order_id(
                order.adapter_id, adapter_order_id
            )
            if existing_order is None or existing_order.id == order.id:
                # Safe to update: either no existing order or it's the same order
                updates["adapter_order_id"] = adapter_order_id
            else:
                if existing_order.id is None:
                    LOGGER.warning(
                        "Encountered conflict on adapter_order_id %s with order lacking primary key; skipping reassignment",
                        adapter_order_id,
                        extra={
                            "orders.adapter_order_id": adapter_order_id,
                            "orders.existing_order_id": None,
                            "orders.current_order_id": order.id,
                        },
                    )
                else:
                    snapshot = existing_order
                    should_migrate_metrics = False
                    reset_fields: dict[str, Any] = {"adapter_order_id": None}
                    if should_migrate_metrics:
                        reset_fields.update(
                            {
                                # 清空旧记录上的交易指标，确保仅在新的活动记录上展示
                                "commission": None,
                                "pnl": None,
                                "realized_pnl": None,
                                "unrealized_pnl": None,
                            }
                        )
                    can_reassign = await self._can_reassign_adapter_order_id(
                        existing=existing_order,
                        target=order,
                        identifier=adapter_order_id,
                    )
                    reuse_reason: str | None = None
                    if not can_reassign:
                        reuse_reason = self._reuse_reassignment_reason(
                            existing=existing_order,
                            target=order,
                            identifier=adapter_order_id,
                            target_perm_id=adapter_order_ref,
                        )
                        can_reassign = reuse_reason is not None
                    if can_reassign:
                        if reuse_reason:
                            LOGGER.info(
                                "Allowing adapter_order_id reuse during submit reconciliation (adapter_order_id=%s from=%s to=%s reason=%s)",
                                adapter_order_id,
                                existing_order.id,
                                order.id,
                                reuse_reason,
                            )
                        try:
                            await self._repository.update_fields(
                                existing_order.id,
                                reset_fields,
                            )
                        except Exception:  # pragma: no cover - defensive logging
                            LOGGER.exception(
                                "Failed to release adapter_order_id %s from order %s during reassignment",
                                adapter_order_id,
                                existing_order.id,
                                extra={
                                    "orders.adapter_order_id": adapter_order_id,
                                    "orders.existing_order_id": existing_order.id,
                                    "orders.current_order_id": order.id,
                                },
                            )
                        else:
                            LOGGER.info(
                                "Reassigned adapter_order_id %s from order %s to order %s",
                                adapter_order_id,
                                existing_order.id,
                                order.id,
                                extra={
                                    "orders.adapter_order_id": adapter_order_id,
                                    "orders.reassigned_from": existing_order.id,
                                    "orders.reassigned_to": order.id,
                                },
                            )
                            reassigned_include_metrics = False
                            if should_migrate_metrics:
                                for metric in (
                                    "commission",
                                    "pnl",
                                    "realized_pnl",
                                    "unrealized_pnl",
                                ):
                                    updates.pop(metric, None)
                            reassigned_snapshot = snapshot
                            updates["adapter_order_id"] = adapter_order_id
                    else:
                        LOGGER.warning(
                            "Skipped adapter_order_id reassignment during submit reconciliation (adapter_order_id=%s from=%s to=%s)",
                            adapter_order_id,
                            existing_order.id,
                            order.id,
                            extra={
                                "orders.adapter_order_id": adapter_order_id,
                                "orders.reassigned_from": existing_order.id,
                                "orders.reassigned_to": order.id,
                            },
                        )
        if not adapter_order_id and not adapter_order_ref:
            LOGGER.warning(
                "Submission missing broker identifiers (order_id=%s command_id=%s)",
                order.id,
                order.command_id,
            )

        if (
            submission.client_order_id
            and submission.client_order_id != order.client_order_id
        ):
            updates["client_order_id"] = submission.client_order_id
        if filled is not None:
            existing_filled = order.filled_quantity
            try:
                existing_filled_value = (
                    float(existing_filled) if existing_filled is not None else None
                )
            except (TypeError, ValueError):
                existing_filled_value = None

            merged_filled = updates.get("filled_quantity")
            try:
                merged_filled_value = (
                    float(merged_filled) if merged_filled is not None else None
                )
            except (TypeError, ValueError):
                merged_filled_value = None

            candidate_filled = filled
            if existing_filled_value is not None and filled < existing_filled_value:
                candidate_filled = existing_filled_value

            if merged_filled_value is not None and (
                candidate_filled is None
                or merged_filled_value > candidate_filled + 1e-9
            ):
                updates["filled_quantity"] = merged_filled
            else:
                updates["filled_quantity"] = candidate_filled
        elif order.filled_quantity is not None:
            updates["filled_quantity"] = order.filled_quantity

        if remaining is not None:
            existing_remaining = order.remaining_quantity
            try:
                existing_remaining_value = (
                    float(existing_remaining)
                    if existing_remaining is not None
                    else None
                )
            except (TypeError, ValueError):
                existing_remaining_value = None
            merged_remaining = updates.get("remaining_quantity")
            try:
                merged_remaining_value = (
                    float(merged_remaining) if merged_remaining is not None else None
                )
            except (TypeError, ValueError):
                merged_remaining_value = None

            candidate_remaining = remaining
            if (
                existing_remaining_value is not None
                and remaining > existing_remaining_value
            ):
                candidate_remaining = existing_remaining_value

            if merged_remaining_value is not None and (
                candidate_remaining is None
                or merged_remaining_value < candidate_remaining - 1e-9
            ):
                updates["remaining_quantity"] = merged_remaining
            else:
                updates["remaining_quantity"] = candidate_remaining
        elif order.remaining_quantity is not None:
            updates["remaining_quantity"] = order.remaining_quantity
        if avg_fill_price is not None and abs(avg_fill_price) > 1e-9:
            updates["avg_fill_price"] = avg_fill_price
            updates["fill_price"] = avg_fill_price
        if filled and filled > 0 and order.executed_at is None:
            updates["executed_at"] = event_time

        if reassigned_snapshot is not None:
            self._merge_reassigned_trade_metrics(
                updates,
                reassigned_snapshot,
                include_metrics=reassigned_include_metrics,
                target=order,
            )
        self._drop_unconfirmed_empty_inactive_update_fields(
            order,
            updates,
            latest_update=None,
        )

        previous_order = self._snapshot_order(order)
        updated = await self._repository.update_fields(order.id, updates)
        if updated is None:
            raise OrderNotFoundError("failed to update order after IB submission")

        status_changed = updated.status != order.status
        await self._maybe_publish_status(
            updated,
            event_time,
            status_changed,
            None,
            previous_record=previous_order,
        )

        previous_filled = order.filled_quantity or 0.0
        current_filled = updated.filled_quantity or 0.0
        fill_delta = max(current_filled - previous_filled, 0.0)
        if fill_delta > 0:
            await self._maybe_publish_fill(updated, event_time, fill_delta, None)

        if updated.status in {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.INACTIVE,
        }:
            self._clear_fill_markers(order.id)

        identifiers = [
            self._normalise_identifier(updated.adapter_order_id),
            self._normalise_identifier(updated.client_order_id),
            self._normalise_identifier(getattr(updated, "adapter_order_ref", None)),
        ]
        # Always replay cached updates so metrics arriving before finalization
        # still apply even when the order is already terminal.
        updated = await self._replay_cached_updates(updated, identifiers)

        if updated.id is not None:
            buffered = self._buffered_order_state.get(updated.id)
            if buffered is not None:
                updated = self._snapshot_order(buffered)

        return updated

    def _merge_reassigned_trade_metrics(
        self,
        updates: dict[str, Any],
        source: OrderRecord,
        *,
        include_metrics: bool = True,
        target: OrderRecord | None = None,
    ) -> None:
        """Inherit fill tracking details recorded under a stale order.

        Besides fill tracking (quantities, prices, timestamps), migrate trade
        metrics (commission and PnL components) from the stale record into the
        reassigned active record when they are recent, so that the live order
        reflects the latest broker-reported values.
        """

        source_timestamp = getattr(source, "updated_at", None)
        if isinstance(source_timestamp, datetime):
            if source_timestamp.tzinfo is None:
                source_timestamp = source_timestamp.replace(tzinfo=timezone.utc)
            is_recent = datetime.now(timezone.utc) - source_timestamp <= timedelta(
                seconds=30
            )
        else:
            is_recent = True

        if not is_recent:
            return

        def _coerce_float(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        def _prefer_absent(field: str, value: Any) -> None:
            if value is None:
                return
            if field not in updates or updates[field] is None:
                updates[field] = value

        source_filled = source.filled_quantity
        if source_filled is not None:
            current = updates.get("filled_quantity")
            current_float = _coerce_float(current)
            source_float = _coerce_float(source_filled)
            if source_float is not None and (
                current_float is None or source_float > current_float + 1e-9
            ):
                updates["filled_quantity"] = source_filled

        source_remaining = source.remaining_quantity
        if source_remaining is not None:
            current = updates.get("remaining_quantity")
            current_float = _coerce_float(current)
            source_float = _coerce_float(source_remaining)
            # 在重指派场景下，为避免错误地将剩余数量收敛到 0，优先保留来源记录的较大剩余值
            if source_float is not None and (
                current_float is None or source_float > current_float + 1e-9
            ):
                updates["remaining_quantity"] = source_remaining

        _prefer_absent("avg_fill_price", source.avg_fill_price)
        _prefer_absent("fill_price", source.fill_price)
        _prefer_absent("executed_at", source.executed_at)

        if include_metrics:
            if target is not None:
                allow_metrics = self._allow_trade_metric_updates(
                    target,
                    updates.get("status")
                    if isinstance(updates.get("status"), OrderStatus)
                    else None,
                )
                allow_pnl_metrics = self._allow_order_pnl_metric_updates(
                    target,
                    pending_status=updates.get("status")
                    if isinstance(updates.get("status"), OrderStatus)
                    else None,
                )
            else:
                allow_metrics = True
                allow_pnl_metrics = True
            if not allow_metrics:
                include_metrics = False
            if not allow_pnl_metrics:
                updates.pop("realized_pnl", None)
                updates.pop("unrealized_pnl", None)
                updates.pop("pnl", None)

        if include_metrics:
            # --- Migrate commission and PnL metrics ---
            # Prefer explicit components; compute total pnl if needed.
            def _set_if_absent(field: str, value: Any) -> None:
                if value is None:
                    return
                numeric = _coerce_float(value)
                if numeric is not None and abs(numeric) <= 1e-9:
                    return
                if field not in updates or updates[field] is None:
                    updates[field] = value

            _set_if_absent("commission", source.commission)
            if not allow_pnl_metrics:
                return
            realized = source.realized_pnl
            unrealized = source.unrealized_pnl
            _set_if_absent("realized_pnl", realized)
            _set_if_absent("unrealized_pnl", unrealized)

            # Compute pnl if components are present, otherwise use source.pnl
            realized_f = _coerce_float(realized)
            unrealized_f = _coerce_float(unrealized)
            if realized_f is not None or unrealized_f is not None:
                total = (realized_f or 0.0) + (unrealized_f or 0.0)
                _set_if_absent("pnl", total)
            else:
                _set_if_absent("pnl", source.pnl)

    async def _mark_submission_failed(self, order, *args, **kwargs):
        try:
            return await self._mark_submission_failed_impl(order, *args, **kwargs)
        finally:
            if order.id is not None:
                self._inflight_submission_ids.discard(order.id)
                self._lifecycle_events.notify(order.id)

    async def _mark_submission_failed_impl(
        self,
        order: OrderRecord,
        error: Exception,
        *,
        reason: str | None = None,
    ) -> None:
        if order.id is None:
            return

        event_time = datetime.now(timezone.utc)

        reason_text = (reason or str(error) or type(error).__name__).strip()
        updates: dict[str, Any] = {
            "status": OrderStatus.REJECTED,
            "rejection_reason": reason_text or None,
        }
        merged_notes = self._merge_notes(order.notes, reason_text)
        if merged_notes is not None and merged_notes != (order.notes or "").strip():
            updates["notes"] = merged_notes
        elif reason_text:
            updates["notes"] = merged_notes

        try:
            previous_order = self._snapshot_order(order)
            updated = await self._repository.update_fields(
                order.id,
                updates,
            )
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception(
                "Failed to persist rejection state after order submission error",
                extra={"order_id": order.id, "adapter_order_id": order.adapter_order_id},
            )
            return

        if updated is not None:
            status_changed = updated.status != order.status
            await self._maybe_publish_status(
                updated,
                event_time,
                status_changed,
                None,
                previous_record=previous_order,
            )
            if updated.id is not None and updated.status in {
                OrderStatus.REJECTED,
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
                OrderStatus.FILLED,
                OrderStatus.INACTIVE,
            }:
                self._clear_fill_markers(updated.id)
                self._cancel_market_timeout(updated.id)

    def _matches_managed_stop_update(self, order: OrderRecord, update: TradeUpdate) -> bool:
        if not is_managed_stop(order):
            return True
        if update.adapter_id != order.adapter_id:
            return False
        message = update.message if isinstance(update.message, Mapping) else {}
        contract = message.get("contract")
        if isinstance(contract, Mapping):
            con_id = self._safe_int(contract.get("conId"))
            if con_id and order.contract_fingerprint != f"conid:{con_id}":
                return False
        incoming_perm = self._normalise_identifier(self._extract_perm_identifier(update))
        order_perm = self._normalise_identifier(order.adapter_order_ref)
        if incoming_perm and order_perm:
            return incoming_perm == order_perm
        incoming_client = self._normalise_identifier(update.client_order_id)
        if incoming_client:
            return incoming_client == self._normalise_identifier(order.client_order_id)
        incoming_native = self._normalise_identifier(update.adapter_order_id)
        return bool(incoming_native and incoming_native == self._normalise_identifier(order.adapter_order_id))

    async def _locate_order(self, update: TradeUpdate) -> OrderRecord | None:
        if _option_trade_update(update):
            return None
        record = None
        perm_identifier = self._extract_perm_identifier(update)
        perm_record: OrderRecord | None = None
        if perm_identifier:
            perm_record = await self._repository.get_by_adapter_order_ref(
                update.adapter_id, perm_identifier
            )
            if perm_record is not None and not self._matches_managed_stop_update(perm_record, update):
                perm_record = None
            if perm_record is not None:
                if is_managed_stop(perm_record):
                    # A protective stop can remain working for hours. Matching
                    # its permanent ID takes precedence over event-time guesses.
                    return perm_record
                record = perm_record
        ib_identifier: str | None = None
        if update.adapter_order_id is not None:
            identifier = str(update.adapter_order_id)
            ib_identifier = identifier
            record = await self._repository.get_by_adapter_order_id(
                update.adapter_id, identifier
            )
            if record is not None and not self._matches_managed_stop_update(record, update):
                record = None
            if record is not None:
                update_client = self._normalise_identifier(update.client_order_id)
                record_client = self._normalise_identifier(record.client_order_id)
                if update_client and record_client != update_client:
                    candidate = await self._repository.get_by_client_order_id(
                        update_client
                    )
                    if (
                        candidate is not None
                        and candidate.adapter_id == update.adapter_id
                        and candidate.id != record.id
                        and self._matches_managed_stop_update(candidate, update)
                    ):
                        can_reassign = await self._can_reassign_adapter_order_id(
                            existing=record,
                            target=candidate,
                            identifier=identifier,
                        )
                        reuse_reason: str | None = None
                        if not can_reassign:
                            reuse_reason = self._reuse_reassignment_reason(
                                existing=record,
                                target=candidate,
                                identifier=identifier,
                                target_perm_id=perm_identifier,
                            )
                            can_reassign = reuse_reason is not None
                        if not can_reassign:
                            LOGGER.warning(
                                "Skipped adapter_order_id reassignment during locate (adapter_order_id=%s from=%s to=%s)",
                                identifier,
                                record.id,
                                candidate.id,
                                extra={
                                    "orders.adapter_order_id": identifier,
                                    "orders.reassigned_from": record.id,
                                    "orders.reassigned_to": candidate.id,
                                },
                            )
                            record = None
                        else:
                            if reuse_reason:
                                LOGGER.info(
                                    "Allowing adapter_order_id reuse during locate (adapter_order_id=%s from=%s to=%s reason=%s)",
                                    identifier,
                                    record.id,
                                    candidate.id,
                                    reuse_reason,
                                )
                            if record.id is not None:
                                try:
                                    await self._repository.update_fields(
                                        record.id,
                                        {"adapter_order_id": None},
                                    )
                                except (
                                    Exception
                                ):  # pragma: no cover - defensive logging
                                    LOGGER.exception(
                                        "Failed to release conflicting adapter_order_id %s from order %s during locate",
                                        identifier,
                                        record.id,
                                        extra={
                                            "orders.adapter_order_id": identifier,
                                            "orders.existing_order_id": record.id,
                                        },
                                    )
                                else:
                                    LOGGER.info(
                                        "Released conflicting adapter_order_id %s from order %s while locating order update",
                                        identifier,
                                        record.id,
                                        extra={
                                            "orders.adapter_order_id": identifier,
                                            "orders.released_from": record.id,
                                        },
                                    )
                            if (
                                candidate.id is not None
                                and self._normalise_identifier(candidate.adapter_order_id)
                                != identifier
                            ):
                                try:
                                    await self._repository.update_fields(
                                        candidate.id,
                                        {"adapter_order_id": identifier},
                                    )
                                except (
                                    Exception
                                ):  # pragma: no cover - defensive logging
                                    LOGGER.exception(
                                        "Failed assigning adapter_order_id %s to order %s during locate",
                                        identifier,
                                        candidate.id,
                                        extra={
                                            "orders.adapter_order_id": identifier,
                                            "orders.reassigned_to": candidate.id,
                                        },
                                    )
                                else:
                                    candidate = (
                                        await self._repository.get_by_id(candidate.id)
                                        or candidate
                                    )
                            record = candidate
            if record is not None:
                context = self._extract_trade_match_context(update)
                symbol_candidates = (
                    self._symbol_candidates_for_match(context)
                    if context is not None
                    else ()
                )
                record_symbol = self._normalize_symbol_for_match(record.symbol)
                if (
                    record_symbol
                    and symbol_candidates
                    and record_symbol not in symbol_candidates
                ):
                    alternate = await self._match_order_by_context(update)
                    if alternate is not None and alternate.id != record.id:
                        alternate_symbol = self._normalize_symbol_for_match(
                            alternate.symbol
                        )
                        if symbol_candidates and (
                            not alternate_symbol
                            or alternate_symbol not in symbol_candidates
                        ):
                            LOGGER.warning(
                                "Skipped adapter_order_id reassignment due to symbol mismatch (adapter_order_id=%s from=%s to=%s symbols=%s alternate_symbol=%s)",
                                identifier,
                                record.id,
                                alternate.id,
                                ",".join(symbol_candidates)
                                if symbol_candidates
                                else None,
                                alternate_symbol,
                                extra={
                                    "orders.adapter_order_id": identifier,
                                    "orders.reassigned_from": record.id,
                                    "orders.reassigned_to": alternate.id,
                                },
                            )
                            record = None
                        else:
                            can_reassign = await self._can_reassign_adapter_order_id(
                                existing=record,
                                target=alternate,
                                identifier=identifier,
                            )
                            reuse_reason: str | None = None
                            if not can_reassign:
                                reuse_reason = self._reuse_reassignment_reason(
                                    existing=record,
                                    target=alternate,
                                    identifier=identifier,
                                    target_perm_id=perm_identifier,
                                )
                                can_reassign = reuse_reason is not None
                            if (
                                can_reassign
                                and record.id is not None
                                and alternate.id is not None
                            ):
                                if reuse_reason:
                                    LOGGER.info(
                                        "Allowing adapter_order_id reuse after symbol mismatch (adapter_order_id=%s from=%s to=%s reason=%s symbols=%s)",
                                        identifier,
                                        record.id,
                                        alternate.id,
                                        reuse_reason,
                                        ",".join(symbol_candidates)
                                        if symbol_candidates
                                        else None,
                                    )
                                try:
                                    await self._repository.update_fields(
                                        record.id,
                                        {"adapter_order_id": None},
                                    )
                                except (
                                    Exception
                                ):  # pragma: no cover - defensive logging
                                    LOGGER.exception(
                                        "Failed to release conflicting adapter_order_id %s from order %s after symbol mismatch",
                                        identifier,
                                        record.id,
                                        extra={
                                            "orders.adapter_order_id": identifier,
                                            "orders.existing_order_id": record.id,
                                            "orders.target_id": alternate.id,
                                        },
                                    )
                                    record = None
                                else:
                                    try:
                                        await self._repository.update_fields(
                                            alternate.id,
                                            {"adapter_order_id": identifier},
                                        )
                                    except (
                                        Exception
                                    ):  # pragma: no cover - defensive logging
                                        LOGGER.exception(
                                            "Failed assigning adapter_order_id %s to order %s after symbol mismatch",
                                            identifier,
                                            alternate.id,
                                            extra={
                                                "orders.adapter_order_id": identifier,
                                                "orders.reassigned_to": alternate.id,
                                            },
                                        )
                                        record = None
                                    else:
                                        LOGGER.info(
                                            "Reassigned recycled adapter_order_id after symbol mismatch (adapter_order_id=%s from=%s to=%s)",
                                            identifier,
                                            record.id,
                                            alternate.id,
                                            extra={
                                                "orders.adapter_order_id": identifier,
                                                "orders.reassigned_from": record.id,
                                                "orders.reassigned_to": alternate.id,
                                            },
                                        )
                                        alternate = (
                                            await self._repository.get_by_id(
                                                alternate.id
                                            )
                                            or alternate
                                        )
                                        record = alternate
                            else:
                                LOGGER.warning(
                                    "Skipped adapter_order_id reassignment after symbol mismatch to prevent cross-order fill contamination (adapter_order_id=%s from=%s to=%s symbols=%s)",
                                    identifier,
                                    record.id,
                                    alternate.id,
                                    ",".join(symbol_candidates)
                                    if symbol_candidates
                                    else None,
                                    extra={
                                        "orders.adapter_order_id": identifier,
                                        "orders.reassigned_from": record.id,
                                        "orders.reassigned_to": alternate.id,
                                    },
                                )
                                record = None
                    else:
                        record = None
        if record is not None and record.id is not None and ib_identifier and not is_managed_stop(record):
            context = self._extract_trade_match_context(update)
            event_ts = (
                self._ensure_aware_datetime(context.event_time) if context else None
            )
            matched_ts = self._ensure_aware_datetime(
                record.executed_at or record.order_timestamp or record.created_at
            )
            if (
                event_ts is not None
                and matched_ts is not None
                and abs((event_ts - matched_ts).total_seconds()) > 1800
            ):
                alternate = await self._match_order_by_context(update)
                if (
                    alternate is not None
                    and alternate.id is not None
                    and alternate.id != record.id
                ):
                    can_reassign = await self._can_reassign_adapter_order_id(
                        existing=record,
                        target=alternate,
                        identifier=ib_identifier,
                    )
                    reuse_reason: str | None = None
                    if not can_reassign:
                        reuse_reason = self._reuse_reassignment_reason(
                            existing=record,
                            target=alternate,
                            identifier=ib_identifier,
                            target_perm_id=perm_identifier,
                        )
                        can_reassign = reuse_reason is not None
                    if not can_reassign:
                        alternate_ts = self._ensure_aware_datetime(
                            alternate.executed_at
                            or alternate.order_timestamp
                            or alternate.created_at
                        )
                        record_perm = self._normalise_identifier(record.adapter_order_ref)
                        alternate_perm = self._normalise_identifier(
                            alternate.adapter_order_ref
                        )
                        force_reassign = (
                            alternate_ts is not None
                            and abs((event_ts - alternate_ts).total_seconds()) <= 300
                            and record_perm is None
                            and not self._order_has_execution_history(record)
                            and not self._is_terminal_order_status(record.status)
                            and alternate_perm is not None
                            and perm_identifier is not None
                            and alternate_perm == perm_identifier
                        )
                        if force_reassign:
                            can_reassign = True
                            reuse_reason = "stale_adapter_order_id_context_override"
                    if can_reassign:
                        LOGGER.warning(
                            "Reassigned stale adapter_order_id match to contextual order (adapter_order_id=%s from=%s to=%s event_time=%s matched_time=%s)",
                            ib_identifier,
                            record.id,
                            alternate.id,
                            event_ts.isoformat(),
                            matched_ts.isoformat(),
                        )
                        try:
                            await self._repository.update_fields(
                                record.id,
                                {"adapter_order_id": None},
                            )
                        except Exception:  # pragma: no cover - defensive logging
                            LOGGER.exception(
                                "Failed to release stale adapter_order_id %s from order %s",
                                ib_identifier,
                                record.id,
                            )
                        else:
                            try:
                                await self._repository.update_fields(
                                    alternate.id,
                                    {"adapter_order_id": ib_identifier},
                                )
                            except Exception:  # pragma: no cover - defensive logging
                                LOGGER.exception(
                                    "Failed assigning adapter_order_id %s to contextual order %s",
                                    ib_identifier,
                                    alternate.id,
                                )
                            else:
                                alternate = (
                                    await self._repository.get_by_id(alternate.id)
                                    or alternate
                                )
                                record = alternate
                    else:
                        record = alternate
        if (
            perm_record is not None
            and record is not None
            and perm_record.id is not None
            and record.id is not None
            and perm_record.id != record.id
        ):
            LOGGER.warning(
                "Prefer permId match over adapter_order_id match (perm_id=%s adapter_order_id=%s from=%s to=%s)",
                perm_identifier,
                ib_identifier,
                record.id,
                perm_record.id,
                extra={
                    "orders.perm_id": perm_identifier,
                    "orders.adapter_order_id": ib_identifier,
                    "orders.reassigned_from": record.id,
                    "orders.reassigned_to": perm_record.id,
                },
            )
            if ib_identifier:
                can_reassign = await self._can_reassign_adapter_order_id(
                    existing=record,
                    target=perm_record,
                    identifier=ib_identifier,
                )
                reuse_reason: str | None = None
                if not can_reassign:
                    reuse_reason = self._reuse_reassignment_reason(
                        existing=record,
                        target=perm_record,
                        identifier=ib_identifier,
                        target_perm_id=perm_identifier,
                    )
                    can_reassign = reuse_reason is not None
                if can_reassign:
                    try:
                        await self._repository.update_fields(
                            record.id, {"adapter_order_id": None}
                        )
                    except Exception:  # pragma: no cover - defensive logging
                        LOGGER.exception(
                            "Failed releasing conflicting adapter_order_id %s from order %s while preferring permId %s",
                            ib_identifier,
                            record.id,
                            perm_identifier,
                        )
                    else:
                        try:
                            await self._repository.update_fields(
                                perm_record.id, {"adapter_order_id": ib_identifier}
                            )
                        except Exception:  # pragma: no cover - defensive logging
                            LOGGER.exception(
                                "Failed assigning adapter_order_id %s to permId-matched order %s",
                                ib_identifier,
                                perm_record.id,
                            )
            record = perm_record
        elif record is None and perm_record is not None:
            record = perm_record
        if record is None and update.client_order_id:
            record = await self._repository.get_by_client_order_id(
                update.client_order_id
            )
        if record is None:
            exec_candidates = self._extract_execution_identifiers(update)
            if exec_candidates:
                for exec_key in exec_candidates:
                    if not exec_key:
                        continue
                    fill = await self._repository.get_fill_by_adapter_execution_id(
                        update.adapter_id, exec_key
                    )
                    if fill is None or fill.order_id is None:
                        continue
                    record = await self._repository.get_by_id(fill.order_id)
                    if record is not None:
                        LOGGER.debug(
                            "Resolved trade update via existing fill execId=%s order_id=%s",
                            exec_key,
                            record.id,
                        )
                        break
        if record is None:
            from .future_protection import recover_native_protection, native_protection_ref
            record = await recover_native_protection(self, update)
            if record is None and native_protection_ref(update) is not None:
                # A native child must never fall through to fuzzy entry matching.
                return None
        if record is None:
            record = await self._match_order_by_context(update)
        return record if record is None or self._matches_managed_stop_update(record, update) else None

    async def _match_order_by_context(self, update: TradeUpdate) -> OrderRecord | None:
        """Fallback match when identifiers are insufficient."""

        context = self._extract_trade_match_context(update)
        if context is None:
            LOGGER.warning(
                "Contextual match unavailable for trade update (adapter_order_id=%s client_order_id=%s)",
                update.adapter_order_id,
                update.client_order_id,
            )
            return None
        if self._is_unconfirmed_empty_inactive_payload(update):
            LOGGER.info(
                "Skipping contextual match for empty Inactive trade update (adapter_order_id=%s client_order_id=%s)",
                update.adapter_order_id,
                update.client_order_id,
            )
            return None
        symbol_candidates = self._symbol_candidates_for_match(context)
        account = context.account
        metrics_only = bool(getattr(update, "metrics_only", False))
        stale_update, event_timestamp, cutoff_ts = self._is_trade_update_stale(
            update, context
        )
        if stale_update:
            update.suppress_retry = True
            stale_key = self._build_unmatched_signature(
                update, context, symbol_candidates, account
            )
            if stale_key:
                stale_key = f"stale|{stale_key}"
            should_log_stale = True
            if stale_key:
                should_log_stale = self._register_unmatched_warning(stale_key)
            if should_log_stale:
                LOGGER.info(
                    "Ignoring stale trade update outside retention window (adapter_order_id=%s client_order_id=%s event_time=%s cutoff=%s)",
                    update.adapter_order_id,
                    update.client_order_id,
                    event_timestamp.isoformat() if event_timestamp else None,
                    cutoff_ts.isoformat() if cutoff_ts else None,
                    extra={
                        "orders.match.account": account,
                    },
                )
            return None

        window_options = self._contextual_match_windows(context)
        symbol_filters: list[Sequence[str] | None] = []
        if symbol_candidates:
            symbol_filters.append(symbol_candidates)
            symbol_filters.append(None)
        else:
            symbol_filters.append(None)

        include_inactive = False
        if getattr(update, "rejection_reason", None):
            include_inactive = True
        else:
            status_hint = self._coerce_status(update.status)
            if status_hint in {OrderStatus.INACTIVE, OrderStatus.REJECTED} and not (
                status_hint is OrderStatus.INACTIVE
                and self._is_unconfirmed_empty_inactive_payload(update)
            ):
                include_inactive = True
        if not include_inactive:
            has_fill_signal = False
            if self._safe_float(getattr(update, "last_fill_quantity", None)):
                has_fill_signal = True
            elif self._safe_float(getattr(update, "filled", None)):
                has_fill_signal = True
            elif self._extract_execution_identifiers(update):
                has_fill_signal = True
            else:
                message = (
                    update.message if isinstance(update.message, Mapping) else None
                )
                if isinstance(message, Mapping):
                    if isinstance(message.get("fill"), Mapping):
                        has_fill_signal = True
                    elif isinstance(message.get("execution"), Mapping):
                        has_fill_signal = True
                    elif isinstance(message.get("commissionReport"), Mapping):
                        has_fill_signal = True
            if has_fill_signal:
                include_inactive = True

        prefer_non_terminal = bool(
            not metrics_only
            and (
                self._safe_float(getattr(update, "last_fill_quantity", None))
                or self._safe_float(getattr(update, "filled", None))
                or self._extract_execution_identifiers(update)
                or (
                    isinstance(update.message, Mapping)
                    and (
                        isinstance(update.message.get("fill"), Mapping)
                        or isinstance(update.message.get("execution"), Mapping)
                    )
                )
            )
        )

        for window in window_options:
            for symbol_filter in symbol_filters:
                candidates = await self._repository.find_candidates_for_trade_match(
                    symbols=symbol_filter,
                    account=account,
                    side=context.side,
                    event_time=context.event_time,
                    window=window,
                    limit=25,
                    include_inactive=include_inactive,
                )
                best: tuple[OrderRecord, float] | None = None
                for candidate in candidates:
                    if self._should_skip_context_candidate(
                        candidate,
                        update=update,
                        context=context,
                        prefer_non_terminal=prefer_non_terminal,
                    ):
                        continue
                    score = self._score_trade_match_candidate(
                        candidate,
                        context,
                        symbol_filter,
                        account,
                        window,
                    )
                    if score is None:
                        continue
                    if best is None or score < best[1]:
                        best = (candidate, score)
                if best is not None:
                    LOGGER.debug(
                        "Matched trade update to order %s via contextual fingerprint (window=%s symbols=%s)",
                        best[0].id,
                        window,
                        symbol_filter or "ANY",
                        extra={
                            "orders.match.account": account,
                            "orders.match.event_time": (
                                context.event_time.isoformat()
                                if context.event_time
                                else None
                            ),
                        },
                    )
                    return best[0]

        has_metrics = (
            getattr(update, "commission", None) is not None
            or getattr(update, "realized_pnl", None) is not None
            or getattr(update, "pnl", None) is not None
        )
        if (metrics_only or has_metrics) and symbol_filters:
            fallback_window = min(
                max(self._contextual_match_window, timedelta(minutes=30)),
                self._contextual_match_window_cap,
            )
            for symbol_filter in symbol_filters:
                candidates = await self._repository.find_commission_backfill_candidates(
                    symbols=symbol_filter,
                    account=account,
                    event_time=context.event_time,
                    window=fallback_window,
                    limit=50,
                )
                fallback = self._select_commission_backfill_candidate(
                    [candidate for candidate in candidates if not is_managed_stop(candidate)], context
                )
                if fallback is not None:
                    LOGGER.info(
                        "Matched trade update to order %s via commission backfill fallback (metrics_only=%s)",
                        fallback.id,
                        metrics_only,
                        extra={
                            "orders.match.account": account,
                            "orders.match.event_time": (
                                context.event_time.isoformat()
                                if context.event_time
                                else None
                            ),
                            "orders.match.symbols": symbol_filter or "ANY",
                        },
                    )
                    return fallback

        warn_key: str | None = None
        keys: list[str] = []
        for identifier in (
            update.adapter_order_id,
            update.client_order_id,
            self._extract_perm_identifier(update),
        ):
            normalised = self._normalise_identifier(identifier)
            if normalised is not None and normalised not in keys:
                keys.append(normalised)
        for key in self._extract_execution_identifiers(update):
            normalised = self._normalise_identifier(key)
            if normalised is not None and normalised not in keys:
                keys.append(normalised)
        if keys:
            warn_key = keys[0]
        if warn_key is None:
            warn_key = self._build_unmatched_signature(
                update, context, symbol_candidates, account
            )
        should_warn = True
        if warn_key is not None:
            should_warn = self._register_unmatched_warning(warn_key)
        if getattr(update, "suppress_retry", False):
            should_warn = False
        if should_warn:
            LOGGER.warning(
                "Failed contextual match for trade update (adapter_order_id=%s client_order_id=%s event_time=%s symbols=%s account=%s source=%s)",
                update.adapter_order_id,
                update.client_order_id,
                context.event_time.isoformat() if context.event_time else None,
                symbol_candidates or "ANY",
                account,
                (update.message or {}).get("source")
                if isinstance(update.message, Mapping)
                else None,
            )
        else:
            LOGGER.debug(
                "Failed contextual match for trade update (adapter_order_id=%s client_order_id=%s event_time=%s symbols=%s account=%s source=%s)",
                update.adapter_order_id,
                update.client_order_id,
                context.event_time.isoformat() if context.event_time else None,
                symbol_candidates or "ANY",
                account,
                (update.message or {}).get("source")
                if isinstance(update.message, Mapping)
                else None,
            )
        return None

    def _should_skip_context_candidate(
        self,
        candidate: OrderRecord,
        *,
        update: TradeUpdate,
        context: _TradeMatchContext,
        prefer_non_terminal: bool,
    ) -> bool:
        if is_option_journal_order(candidate) or is_managed_stop(candidate):
            return True
        if not prefer_non_terminal:
            return False

        status = candidate.status
        if status not in {
            OrderStatus.FILLED,
            OrderStatus.INACTIVE,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.REJECTED,
        }:
            return False

        candidate_ib = self._normalise_identifier(candidate.adapter_order_id)
        update_ib = self._normalise_identifier(update.adapter_order_id)
        candidate_perm = self._normalise_identifier(candidate.adapter_order_ref)
        update_perm = self._normalise_identifier(self._extract_perm_identifier(update))
        candidate_client = self._normalise_identifier(candidate.client_order_id)
        update_client = self._normalise_identifier(update.client_order_id)
        strong_identifier_match = any(
            (
                candidate_ib is not None
                and update_ib is not None
                and candidate_ib == update_ib,
                candidate_perm is not None
                and update_perm is not None
                and candidate_perm == update_perm,
                candidate_client is not None
                and update_client is not None
                and candidate_client == update_client,
            )
        )
        if strong_identifier_match:
            return False

        if status is OrderStatus.FILLED:
            return True

        if status in {
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.REJECTED,
        }:
            return True

        if status is not OrderStatus.INACTIVE:
            return False

        if self._order_has_execution_history(candidate):
            return True

        candidate_time = self._ensure_aware_datetime(
            candidate.order_timestamp or candidate.updated_at or candidate.created_at
        )
        event_time = self._ensure_aware_datetime(
            context.event_time
        ) or self._ensure_aware_datetime(update.event_time)
        if candidate_time is None or event_time is None:
            return False

        recovery_window = max(
            self._transient_market_terminal_status_grace,
            self._transient_terminal_status_grace,
            timedelta(minutes=5),
        )
        return (
            abs((event_time - candidate_time).total_seconds())
            > recovery_window.total_seconds()
        )

    def _extract_perm_identifier(self, update: TradeUpdate) -> str | None:
        perm_id = self._normalise_identifier(update.adapter_order_ref)
        if perm_id is not None or update.adapter_id not in _IBKR_ADAPTER_IDS:
            return perm_id
        if self._trade_update_source(update) in {"orderStatusEvent", "trade.orderStatusEvent"}:
            # IBKR's status callback can supply permId before openOrder updates the order object.
            native_status = update.message.get("status")
            if isinstance(native_status, Mapping):
                return self._normalise_identifier(native_status.get("permId"))
        return None

    def _extract_execution_fill(self, update: TradeUpdate) -> _ExecutionFill | None:
        message = update.message if isinstance(update.message, Mapping) else None
        authoritative_zero_commission = self._has_authoritative_zero_commission(
            update.adapter_metadata
        )
        execution_sources: list[Mapping[str, Any]] = []
        commission_sources: list[Mapping[str, Any]] = []
        symbol_hint: str | None = None
        if isinstance(message, Mapping):
            contract = message.get("contract")
            if isinstance(contract, Mapping):
                symbol_hint = (
                    contract.get("symbol")
                    or contract.get("tradingClass")
                    or contract.get("localSymbol")
                )
            fill_section = message.get("fill")
            if isinstance(fill_section, Mapping):
                exec_map = fill_section.get("execution")
                if isinstance(exec_map, Mapping):
                    execution_sources.append(exec_map)
                commission = fill_section.get("commissionReport")
                if isinstance(commission, Mapping):
                    commission_sources.append(commission)
            execution_section = message.get("execution")
            if isinstance(execution_section, Mapping):
                execution_sources.append(execution_section)
            commission_section = message.get("commissionReport")
            if isinstance(commission_section, Mapping):
                commission_sources.append(commission_section)
        adapter_execution_id: str | None = self._normalise_identifier(
            update.adapter_execution_id
        )
        fill_time: datetime | None = None
        quantity: float | None = None
        price: float | None = None
        for execution in execution_sources:
            adapter_execution_id = adapter_execution_id or self._normalise_identifier(execution.get("execId"))
            if not fill_time:
                fill_time = self._ensure_aware_datetime(
                    self._parse_datetime_hint(execution.get("time"))
                )
            if quantity is None:
                quantity = self._safe_float(execution.get("shares"))
            if price is None:
                price = self._safe_float(execution.get("price")) or self._safe_float(
                    execution.get("avgPrice")
                )
            if symbol_hint is None:
                symbol_hint = execution.get("symbol") or execution.get("tradingClass")
        if adapter_execution_id is None:
            # Fall back to commission report execId
            for commission in commission_sources:
                adapter_execution_id = self._normalise_identifier(commission.get("execId"))
                if adapter_execution_id:
                    break
        if adapter_execution_id is None:
            return None

        def _commission_report_is_effective(report: Mapping[str, Any]) -> bool:
            if self._boolish(report.get("authoritativeZero")) is True:
                return True
            report_exec_id = self._normalise_identifier(
                report.get("execId") or report.get("adapter_execution_id")
            )
            if report_exec_id:
                return True
            for key in (
                "commission",
                "realizedPNL",
                "realized",
                "realizedPnl",
                "mktRealizedPNL",
                "unrealizedPNL",
                "unrealized",
                "unrealizedPnl",
                "mktUnrealizedPNL",
            ):
                value = self._extract_numeric_value(report.get(key))
                if value is not None and abs(value) > 1e-9:
                    return True
            return False

        commission_sources = [
            commission
            for commission in commission_sources
            if _commission_report_is_effective(commission)
        ]
        commission_value: float | None = None
        realized_value: float | None = None
        currency: str | None = None
        for commission in commission_sources:
            if commission_value is None:
                commission_value = self._extract_numeric_value(
                    commission.get("commission")
                )
                if (
                    commission_value is not None
                    and abs(commission_value) <= 1e-9
                    and not authoritative_zero_commission
                    and self._boolish(commission.get("authoritativeZero")) is not True
                ):
                    commission_value = None
            if realized_value is None:
                for key in ("realizedPNL", "realized", "realizedPnl", "mktRealizedPNL"):
                    if key not in commission:
                        continue
                    candidate_realized = self._extract_numeric_value(
                        commission.get(key)
                    )
                    if (
                        candidate_realized is not None
                        and abs(candidate_realized) > 1e-9
                    ):
                        realized_value = candidate_realized
                        break
            if currency is None:
                raw_currency = commission.get("currency")
                if isinstance(raw_currency, str) and raw_currency.strip():
                    currency = raw_currency.strip().upper()
        if commission_value is None and isinstance(message, Mapping):
            status_map = message.get("status")
            if isinstance(status_map, Mapping) and commission_value is None:
                commission_value = self._extract_numeric_value(
                    status_map.get("commission")
                )
                if (
                    commission_value is not None
                    and abs(commission_value) <= 1e-9
                    and not authoritative_zero_commission
                ):
                    commission_value = None
            exec_map = message.get("execution")
            if isinstance(exec_map, Mapping) and commission_value is None:
                commission_value = self._extract_numeric_value(
                    exec_map.get("commission")
                )
                if (
                    commission_value is not None
                    and abs(commission_value) <= 1e-9
                    and not authoritative_zero_commission
                ):
                    commission_value = None
        if update.last_fill_quantity is not None and quantity is None:
            quantity = self._safe_float(update.last_fill_quantity)
        if update.last_fill_price is not None and price is None:
            price = self._safe_float(update.last_fill_price)
        if update.avg_fill_price is not None and price is None:
            price = self._safe_float(update.avg_fill_price)
        if fill_time is None:
            fill_time = self._ensure_aware_datetime(update.event_time) or datetime.now(
                timezone.utc
            )
        if fill_time.tzinfo is None:
            fill_time = fill_time.replace(tzinfo=timezone.utc)
        # Freeze evidence from this execution callback, not today's selected
        # broker account. Publishers redact account keys from UI payloads.
        metadata = dict(validate_adapter_metadata(update.adapter_metadata))
        evidence = {}
        for execution in execution_sources:
            if execution.get("execId"):
                evidence["sourceExecutionId"] = str(execution["execId"])
            for key in ("acctNumber", "account", "accountId"):
                account = self._normalise_identifier(execution.get(key))
                if account:
                    evidence["account"] = account
                    break
        if isinstance(message, Mapping) and isinstance(message.get("contract"), Mapping):
            contract = message["contract"]
            for source, target in (("conId", "contractId"), ("localSymbol", "localSymbol"),
                                   ("currency", "currency"), ("multiplier", "contractMultiplier")):
                if contract.get(source) not in (None, "", 0):
                    evidence[target] = contract[source]
        extensions = dict(metadata.get("extensions") or {})
        accounting = dict(extensions.get("accounting") or {})
        # New accounting starts with fills captured by this pipeline. Existing
        # stored fills are not retagged or backfilled when fees are updated.
        accounting["performanceVersion"] = "fill-lot-performance.v2"
        if evidence:
            accounting["executionEvidence"] = evidence
        extensions["accounting"] = accounting
        metadata["extensions"] = extensions
        return _ExecutionFill(
            adapter_id=update.adapter_id,
            adapter_execution_id=adapter_execution_id,
            adapter_metadata=validate_adapter_metadata(metadata),
            fill_time=fill_time,
            quantity=quantity,
            price=price,
            commission=commission_value,
            realized_pnl=realized_value,
            currency=currency,
            symbol=symbol_hint,
        )

    def _parse_datetime_hint(self, value: Any) -> datetime | None:
        if isinstance(value, datetime):
            parsed = value
        else:
            if not value:
                return None
            text = str(value).strip()
            if not text:
                return None
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                try:
                    parsed = datetime.strptime(text, "%Y%m%d %H:%M:%S")
                except ValueError:
                    return None
        if parsed.tzinfo is None:
            fallback_zone = getattr(self, "_ib_time_zone", None) or timezone.utc
            parsed = parsed.replace(tzinfo=fallback_zone)
        else:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.astimezone(timezone.utc)

    async def _record_order_fill(
        self,
        order: OrderRecord,
        update: TradeUpdate,
        *,
        parent_had_prior_fill: bool = False,
    ) -> tuple[bool, datetime | None, bool, bool]:
        _require_legacy_order(order)
        if order.id is None:
            return False, None, False, False
        fill = self._extract_execution_fill(update)
        if fill is None:
            return False, None, False, False
        delivery_commission = await self._delivery_commission_decimal(order, fill)
        fill_tracked = True
        existing = await self._repository.get_fill_by_adapter_execution_id(
            fill.adapter_id, fill.adapter_execution_id
        )
        if existing is not None:
            stored_timestamp = self._ensure_aware_datetime(existing.fill_time)
            if (
                order.id is not None
                and existing.order_id is not None
                and existing.order_id != order.id
            ):
                get_by_id = getattr(self._repository, "get_by_id", None)
                existing_owner = (
                    await get_by_id(existing.order_id) if callable(get_by_id) else None
                )
                reassignment_reason = (
                    self._fill_reassignment_reason(
                        existing_order=existing_owner,
                        target_order=order,
                        fill_time=fill.fill_time,
                    )
                    if existing_owner is not None
                    else None
                )
                if reassignment_reason is None:
                    LOGGER.warning(
                        "Skipped cross-order fill reassignment for adapter_execution_id=%s (existing_order=%s incoming_order=%s)",
                        fill.adapter_execution_id,
                        existing.order_id,
                        order.id,
                        extra={
                            "orders.previous_order_id": existing.order_id,
                            "orders.new_order_id": order.id,
                            "orders.adapter_execution_id": fill.adapter_execution_id,
                        },
                    )
                    return False, stored_timestamp, fill_tracked, True

                move_fill = getattr(self._repository, "move_fill_to_order", None)
                if not callable(move_fill):
                    LOGGER.warning(
                        "Repository does not support fill reassignment; keeping existing owner (adapter_execution_id=%s existing_order=%s incoming_order=%s)",
                        fill.adapter_execution_id,
                        existing.order_id,
                        order.id,
                    )
                    return False, stored_timestamp, fill_tracked, True

                previous, moved = await move_fill(
                    fill.adapter_id,
                    fill.adapter_execution_id,
                    order.id,
                )
                LOGGER.warning(
                    "Reassigned existing fill to matched order (adapter_execution_id=%s from=%s to=%s reason=%s)",
                    fill.adapter_execution_id,
                    previous.order_id if previous is not None else existing.order_id,
                    order.id,
                    reassignment_reason,
                    extra={
                        "orders.adapter_execution_id": fill.adapter_execution_id,
                        "orders.previous_order_id": previous.order_id
                        if previous is not None
                        else existing.order_id,
                        "orders.new_order_id": order.id,
                        "orders.reassign_reason": reassignment_reason,
                    },
                )
                if previous is not None and previous.order_id is not None:
                    try:
                        await self._refresh_order_metrics(previous.order_id)
                    except Exception:
                        LOGGER.warning(
                            "Failed refreshing metrics for previous fill owner %s after reassignment",
                            previous.order_id,
                            exc_info=True,
                        )
                if moved is not None:
                    stored_timestamp = (
                        self._ensure_aware_datetime(moved.fill_time) or stored_timestamp
                    )

            updates: dict[str, Any] = {}
            if delivery_commission is not None:
                if delivery_commission != existing.commission_decimal:
                    updates["commission_decimal"] = delivery_commission
                if fill.currency and fill.currency != existing.commission_currency:
                    updates["commission_currency"] = fill.currency
            if fill.quantity is not None and existing.quantity is None:
                updates["quantity"] = fill.quantity
            if fill.price is not None and existing.price is None:
                updates["price"] = fill.price
            if fill.commission is not None and (
                existing.commission is None
                or abs(existing.commission - fill.commission) > 1e-9
            ):
                commission_update = self._normalise_commission_value(
                    fill.commission,
                    preserve_sign=True,
                    allow_zero=self._has_authoritative_zero_commission(
                        fill.adapter_metadata
                    ),
                )
                if commission_update is not None:
                    updates["commission"] = commission_update
            if fill.realized_pnl is not None and (
                existing.realized_pnl is None
                or abs(existing.realized_pnl - fill.realized_pnl) > 1e-9
            ):
                fill_realized = self._safe_float(fill.realized_pnl)
                if fill_realized is not None and abs(fill_realized) > 1e-9:
                    updates["realized_pnl"] = fill.realized_pnl
            if (
                fill.currency
                and (existing.currency or "").strip().upper()
                != (fill.currency or "").strip().upper()
            ):
                updates["currency"] = fill.currency.strip().upper()
                updates["commission_currency"] = fill.currency.strip().upper()
            # Propagate multiplier when absent
            try:
                normalizer = PriceNormalizer()
                ctx = normalizer.resolve(
                    order.symbol,
                    order.sec_type or "",
                    update.message.get("contract")
                    if isinstance(update.message, Mapping)
                    else None,
                )
                if (
                    getattr(existing, "price_multiplier", None) in (None, 0)
                    and ctx.scale
                ):
                    updates["price_multiplier"] = ctx.scale
            except Exception:
                pass
            if fill.fill_time and existing.fill_time is None:
                updates["fill_time"] = fill.fill_time

            if updates:
                refreshed = await self._repository.update_fill_fields(
                    fill.adapter_id, fill.adapter_execution_id, **updates
                )
                if refreshed is not None:
                    stored_timestamp = self._ensure_aware_datetime(refreshed.fill_time)
                    try:
                        await self._refresh_order_metrics(order.id)
                    except Exception:
                        LOGGER.warning(
                            "Failed to refresh order metrics after fill replay",
                            extra={"orders.id": order.id, "adapter_execution_id": fill.adapter_execution_id},
                        )
                    return True, stored_timestamp, fill_tracked, False
            try:
                await self._refresh_order_metrics(order.id)
            except Exception:
                LOGGER.warning(
                    "Failed to refresh order metrics after duplicate fill replay",
                    extra={"orders.id": order.id, "adapter_execution_id": fill.adapter_execution_id},
                )
            return False, stored_timestamp, fill_tracked, False

        # Guard against stale terminal orders absorbing unrelated fills when
        # broker identifiers are reused/recycled later in the session.
        #
        # Exception: if trade metrics are still missing, allow attachment so
        # manual sync/backfill can recover commission/PnL for completed orders.
        terminal_statuses = {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.INACTIVE,
        }
        if order.status in terminal_statuses:
            reference_time = (
                self._ensure_aware_datetime(order.executed_at)
                or self._ensure_aware_datetime(order.updated_at)
                or self._ensure_aware_datetime(order.order_timestamp)
                or self._ensure_aware_datetime(order.created_at)
            )
            order_ib_id = self._normalise_identifier(order.adapter_order_id)
            update_ib_id = self._normalise_identifier(update.adapter_order_id)
            order_perm_id = self._normalise_identifier(order.adapter_order_ref)
            update_perm_id = self._normalise_identifier(
                self._extract_perm_identifier(update)
            )
            order_client_id = self._normalise_identifier(order.client_order_id)
            update_client_id = self._normalise_identifier(update.client_order_id)
            strong_identifier_match = any(
                (
                    order_ib_id is not None
                    and update_ib_id is not None
                    and order_ib_id == update_ib_id,
                    order_perm_id is not None
                    and update_perm_id is not None
                    and order_perm_id == update_perm_id,
                    order_client_id is not None
                    and update_client_id is not None
                    and order_client_id == update_client_id,
                )
            )
            existing_filled = self._safe_float(order.filled_quantity) or 0.0
            existing_qty = self._safe_float(order.quantity)
            age_ok = False
            if reference_time is not None:
                age_ok = (datetime.now(timezone.utc) - reference_time) >= timedelta(
                    minutes=2
                )
            qty_filled = existing_qty is None or existing_filled >= max(
                existing_qty - 1e-9, 0.0
            )
            needs_trade_metric_backfill = any(
                getattr(order, field_name, None) is None
                for field_name in ("commission", "realized_pnl", "pnl")
            )
            if age_ok and qty_filled:
                fill_time = self._ensure_aware_datetime(fill.fill_time)
                near_reference_time = (
                    fill_time is not None
                    and reference_time is not None
                    and abs((fill_time - reference_time).total_seconds()) <= 300
                )
                allow_backfill = bool(near_reference_time or strong_identifier_match)
                if not allow_backfill and needs_trade_metric_backfill:
                    allow_backfill = near_reference_time
                if not allow_backfill:
                    LOGGER.warning(
                        "Skipped fill attachment on stale terminal order (order_id=%s status=%s adapter_execution_id=%s)",
                        order.id,
                        order.status.value
                        if isinstance(order.status, OrderStatus)
                        else order.status,
                        fill.adapter_execution_id,
                        extra={
                            "orders.id": order.id,
                            "orders.adapter_execution_id": fill.adapter_execution_id,
                            "orders.status": order.status.value
                            if isinstance(order.status, OrderStatus)
                            else order.status,
                        },
                    )
                    return (
                        False,
                        self._ensure_aware_datetime(fill.fill_time),
                        False,
                        True,
                    )

        order_symbol = self._normalize_symbol_for_match(order.symbol)
        fill_symbol = self._normalize_symbol_for_match(fill.symbol)
        if order_symbol and fill_symbol and order_symbol != fill_symbol:
            alternate = await self._resolve_symbol_mismatch(order, fill_symbol, update)
            if alternate is None:
                LOGGER.warning(
                    "Skipping fill due to symbol mismatch (order_id=%s order_symbol=%s fill_symbol=%s adapter_execution_id=%s)",
                    order.id,
                    order_symbol,
                    fill_symbol,
                    fill.adapter_execution_id,
                )
                self._release_exec_match(
                    fill.adapter_id,
                    fill.adapter_execution_id,
                    expected_order_id=order.id,
                )
                try:
                    await self._schedule_unmatched_retry(update)
                except Exception:
                    LOGGER.debug(
                        "Failed to schedule retry for symbol mismatch", exc_info=True
                    )
                return False, self._ensure_aware_datetime(fill.fill_time), False, False
            order = alternate
        # Resolve price multiplier from contract metadata when available
        price_multiplier: float | None = None
        metadata = (
            update.message.get("contract")
            if isinstance(update.message, Mapping)
            else None
        )
        try:
            normalizer = PriceNormalizer()
            ctx = normalizer.resolve(
                order.symbol,
                order.sec_type or "",
                metadata if isinstance(metadata, Mapping) else None,
            )
            price_multiplier = ctx.scale
        except Exception:
            price_multiplier = None

        # Compute a deterministic source hash for idempotency
        def _hash_token(value: Any) -> str:
            if value is None:
                return "_"
            return str(value)

        def _format_dt(value: Any) -> str:
            if not isinstance(value, datetime):
                return _hash_token(value)
            dt = value
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M:%S")

        fill_realized_pnl = self._round_currency(fill.realized_pnl)
        if fill_realized_pnl is not None and abs(float(fill_realized_pnl)) <= 1e-9:
            fill_realized_pnl = None

        source_basis = "|".join(
            [
                "exec",
                fill.adapter_execution_id,
                "t",
                _format_dt(fill.fill_time),
                "q",
                _hash_token(fill.quantity),
                "p",
                _hash_token(fill.price),
                "c",
                _hash_token(fill.commission),
                "r",
                _hash_token(fill_realized_pnl),
            ]
        )
        source_hash = hashlib.sha1(source_basis.encode("utf-8")).hexdigest()

        record = OrderFillRecord(
            order_id=order.id,
            adapter_id=fill.adapter_id,
            adapter_execution_id=fill.adapter_execution_id,
            adapter_metadata=self._freeze_fill_ownership(fill.adapter_metadata, order),
            fill_time=fill.fill_time,
            quantity=fill.quantity,
            price=fill.price,
            commission=self._normalise_commission_value(
                fill.commission,
                preserve_sign=True,
                allow_zero=self._has_authoritative_zero_commission(
                    fill.adapter_metadata
                ),
            ),
            commission_decimal=delivery_commission,
            realized_pnl=fill_realized_pnl,
            currency=fill.currency,
            commission_currency=fill.currency,
            pnl_currency=None,
            price_multiplier=price_multiplier,
            source_hash=source_hash,
        )
        try:
            stored, created = await self._repository.insert_fill(record)
        except IntegrityError:
            stored = await self._repository.get_fill_by_adapter_execution_id(
                record.adapter_id, record.adapter_execution_id
            )
            if stored is None:
                raise
            stored_timestamp = self._ensure_aware_datetime(stored.fill_time)
            if (
                order.id is not None
                and stored.order_id is not None
                and stored.order_id != order.id
            ):
                LOGGER.warning(
                    "Skipped cross-order fill reassignment after duplicate insert for adapter_execution_id=%s (existing_order=%s incoming_order=%s)",
                    record.adapter_execution_id,
                    stored.order_id,
                    order.id,
                    extra={
                        "orders.previous_order_id": stored.order_id,
                        "orders.new_order_id": order.id,
                        "orders.adapter_execution_id": record.adapter_execution_id,
                    },
                )
                return False, stored_timestamp, fill_tracked, True
            LOGGER.debug(
                "orders.fill.duplicate",
                extra={
                    "orders.id": order.id,
                    "orders.adapter_execution_id": fill.adapter_execution_id,
                },
            )
            return False, stored_timestamp, fill_tracked, False
        stored_timestamp = self._ensure_aware_datetime(stored.fill_time)
        if not created:
            LOGGER.debug(
                "orders.fill.duplicate",
                extra={
                    "orders.id": order.id,
                    "orders.adapter_execution_id": fill.adapter_execution_id,
                },
            )
            return False, stored_timestamp, fill_tracked, False
        LOGGER.info(
            "orders.fill.persisted",
            extra={
                "orders.id": order.id,
                "orders.adapter_execution_id": fill.adapter_execution_id,
                "orders.fill.qty": fill.quantity,
                "orders.fill.price": fill.price,
                "orders.fill.commission": fill.commission,
                "orders.fill.realized": fill.realized_pnl,
            },
        )
        if created and self._settings.enable_child_fill_orders:
            try:
                await self._spawn_child_order_from_fill(
                    order, stored, had_prior_fill=parent_had_prior_fill
                )
            except Exception:
                LOGGER.warning(
                    "Failed to persist child order for fill",
                    exc_info=True,
                    extra={
                        "orders.id": order.id,
                        "orders.adapter_execution_id": fill.adapter_execution_id,
                    },
                )
        # Immediately refresh aggregated metrics to update commission/PnL promptly
        if order.id is not None:
            try:
                await self._refresh_order_metrics(order.id)
            except Exception:
                LOGGER.warning(
                    "Failed to refresh order metrics after fill",
                    extra={"orders.id": order.id, "adapter_execution_id": fill.adapter_execution_id},
                )
        return True, stored_timestamp, fill_tracked, False

    @staticmethod
    def _freeze_fill_ownership(metadata: Mapping[str, Any], order: OrderRecord) -> dict[str, Any]:
        result = dict(metadata)
        extensions = dict(result.get("extensions") or {})
        accounting = dict(extensions.get("accounting") or {})
        intent = (order.raw_payload or {}).get("metadata") or {}
        accounting["ownership"] = {
            "ownerId": order.metrics_owner_id or (f"spec-deployment:{order.deployment_id}" if order.deployment_id else order.strategy)
                       or ("MANUAL" if order.order_source is OrderSource.MANUAL else "UNATTRIBUTED"),
            "packageId": order.package_id, "versionId": order.package_version_id,
            "deploymentId": order.deployment_id, "positionGroupId": order.position_group_id,
            "workflowId": order.workflow_id, "specHash": order.spec_hash,
            "entryLinks": list(intent.get("performanceEntryLinks", order.entry_order_links or [])),
        }
        extensions["accounting"] = accounting
        result["extensions"] = extensions
        return result

    async def _backfill_existing_fill_metrics_from_update(
        self,
        order: OrderRecord,
        update: TradeUpdate,
    ) -> tuple[bool, datetime | None]:
        _require_legacy_order(order)
        # The boolean means a persisted execution was matched, even if its
        # metrics were already identical. Replays must not be accumulated again.
        if order.id is None:
            return False, None

        fill = self._extract_execution_fill(update)
        if fill is None:
            return False, None
        if fill.commission is None and fill.realized_pnl is None and not fill.currency:
            return False, self._ensure_aware_datetime(fill.fill_time)

        existing = await self._repository.get_fill_by_adapter_execution_id(
            fill.adapter_id, fill.adapter_execution_id
        )
        if existing is None or existing.order_id != order.id:
            return False, self._ensure_aware_datetime(fill.fill_time)

        updates: dict[str, Any] = {}
        delivery_commission = await self._delivery_commission_decimal(order, fill)
        if delivery_commission is not None:
            if delivery_commission != existing.commission_decimal:
                updates["commission_decimal"] = delivery_commission
            if fill.currency and fill.currency != existing.commission_currency:
                updates["commission_currency"] = fill.currency
        if fill.commission is not None and (
            existing.commission is None
            or abs(existing.commission - fill.commission) > 1e-9
        ):
            commission_update = self._normalise_commission_value(
                fill.commission, preserve_sign=True,
                allow_zero=self._has_authoritative_zero_commission(fill.adapter_metadata),
            )
            if commission_update is not None:
                updates["commission"] = commission_update
        if fill.realized_pnl is not None and (
            existing.realized_pnl is None
            or abs(existing.realized_pnl - fill.realized_pnl) > 1e-9
        ):
            fill_realized = self._safe_float(fill.realized_pnl)
            if fill_realized is not None and abs(fill_realized) > 1e-9:
                updates["realized_pnl"] = fill.realized_pnl
        if (
            fill.currency
            and (existing.currency or "").strip().upper()
            != fill.currency.strip().upper()
        ):
            updates["currency"] = fill.currency.strip().upper()
            updates["commission_currency"] = fill.currency.strip().upper()
        if fill.fill_time and existing.fill_time is None:
            updates["fill_time"] = fill.fill_time

        if not updates:
            return True, self._ensure_aware_datetime(existing.fill_time)

        try:
            refreshed = await self._repository.update_fill_fields(
                fill.adapter_id, fill.adapter_execution_id, **updates
            )
        except Exception:
            LOGGER.exception("Failed to persist metrics for an existing execution")
            # Matching the execution remains true even if its correction failed.
            # Reconcile only persisted values and permit the next callback retry.
            return True, self._ensure_aware_datetime(existing.fill_time)
        if refreshed is None:
            return True, self._ensure_aware_datetime(existing.fill_time)
        return True, self._ensure_aware_datetime(refreshed.fill_time)

    async def _spawn_child_order_from_fill(
        self, parent: OrderRecord, fill: OrderFillRecord, *, had_prior_fill: bool
    ) -> None:
        if parent.id is None or not had_prior_fill:
            return
        order_quantity = self._safe_float(parent.quantity)
        if order_quantity is not None and order_quantity <= 1.0 + 1e-9:
            return
        quantity_raw = fill.quantity
        try:
            quantity_value = (
                abs(float(quantity_raw)) if quantity_raw is not None else None
            )
        except (TypeError, ValueError):
            quantity_value = None
        if quantity_value is None or quantity_value <= 0:
            return
        executed_at = self._ensure_aware_datetime(fill.fill_time) or datetime.now(
            timezone.utc
        )
        child = OrderRecord(
            command_id=f"fill:{parent.id}:{fill.adapter_execution_id}",
            adapter_id=parent.adapter_id,
            adapter_order_id=None,
            adapter_order_ref=None,
            adapter_metadata=parent.adapter_metadata,
            instrument_id=parent.instrument_id,
            asset_class=parent.asset_class,
            local_symbol=parent.local_symbol,
            contract_fingerprint=parent.contract_fingerprint,
            position_effect=parent.position_effect,
            reduce_only=parent.reduce_only,
            entry_order_links=parent.entry_order_links,
            package_id=parent.package_id,
            package_version_id=parent.package_version_id,
            deployment_id=parent.deployment_id,
            position_group_id=parent.position_group_id,
            symbol=parent.symbol,
            action=parent.action or (parent.side.value if parent.side else None),
            side=parent.side,
            quantity=quantity_value,
            order_type=parent.order_type,
            price=parent.price,
            limit_price=parent.limit_price,
            stop_price=parent.stop_price,
            status=OrderStatus.FILLED,
            executed_at=executed_at,
            order_timestamp=executed_at,
            fill_price=fill.price,
            filled_quantity=quantity_value,
            remaining_quantity=0.0,
            avg_fill_price=fill.price,
            order_source=parent.order_source,
            strategy=parent.strategy,
            strategy_name=parent.strategy_name,
            rule_id=parent.rule_id,
            parent_order_id=str(parent.id),
            exchange=parent.exchange,
            sec_type=parent.sec_type,
            notes=parent.notes,
            commission=self._normalise_commission_value(fill.commission),
            pnl=self._round_currency(fill.realized_pnl),
            realized_pnl=self._round_currency(fill.realized_pnl),
            unrealized_pnl=None,
            invoker=parent.invoker,
            invoker_type=parent.invoker_type,
            invoker_price=parent.invoker_price,
            account=parent.account,
            source="child_fill",
            raw_payload=parent.raw_payload,
            metrics_owner_id=parent.metrics_owner_id,
        )
        created = await self._repository.create(child)
        moved_to_child = False
        try:
            await self._repository.move_fill_to_order(
                fill.adapter_id, fill.adapter_execution_id, created.id
            )
            moved_to_child = True
        except Exception:
            LOGGER.warning(
                "Failed to reassign fill %s to child order %s",
                fill.adapter_execution_id,
                created.id if created else None,
                exc_info=True,
            )
        if moved_to_child:
            try:
                await self._refresh_order_metrics(created.id, force_trade_metrics=True)
            except Exception:
                LOGGER.warning(
                    "Failed to refresh metrics for child order %s",
                    created.id,
                    exc_info=True,
                    extra={"orders.child_id": created.id},
                )
            if parent.id is not None:
                try:
                    await self._refresh_order_metrics(parent.id)
                except Exception:
                    LOGGER.warning(
                        "Failed to refresh metrics for parent order %s after child reassignment",
                        parent.id,
                        exc_info=True,
                        extra={"orders.parent_id": parent.id},
                    )
        LOGGER.info(
            "orders.child_fill.persisted",
            extra={
                "orders.parent_id": parent.id,
                "orders.child_id": created.id,
                "orders.adapter_execution_id": fill.adapter_execution_id,
            },
        )

    async def _refresh_order_metrics(
        self, order_id: int, *, force_trade_metrics: bool = False
    ) -> None:
        """Recompute aggregated trade metrics for an order after fill migration."""

        try:
            order = await self._repository.get_by_id(order_id)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to fetch order %s for metric refresh", order_id)
            return
        if order is None:
            return

        try:
            aggregated = await self._repository.aggregate_fill_metrics(order_id)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception(
                "Failed to aggregate fill metrics for order %s during refresh",
                order_id,
            )
            return

        updates: dict[str, Any] = {}
        last_fill_time: datetime | None = None
        filled_snapshot: float | None = None
        pending_status_hint: OrderStatus | None = None
        if aggregated:
            pending_status_hint = self._infer_trade_metric_status(
                order, {}, aggregated, None
            )
            allow_trade_metrics = (
                force_trade_metrics
                or self._allow_trade_metric_updates(order, pending_status_hint)
            )
            updates, last_fill_time = self._build_fill_metric_updates(
                order,
                aggregated,
                last_fill_time=None,
                allow_trade_metrics=allow_trade_metrics,
            )
            if "filled_quantity" in updates:
                try:
                    filled_snapshot = float(updates["filled_quantity"])
                except (TypeError, ValueError):
                    filled_snapshot = None
            if (
                pending_status_hint is OrderStatus.FILLED
                and order.status is not OrderStatus.FILLED
            ):
                updates["status"] = OrderStatus.FILLED
        else:
            updates = {}
            if order.filled_quantity is None:
                updates["filled_quantity"] = 0.0
                filled_snapshot = 0.0
            if order.remaining_quantity is None and order.quantity is not None:
                try:
                    qty_value = max(float(order.quantity), 0.0)
                except (TypeError, ValueError):
                    qty_value = None
                updates["remaining_quantity"] = qty_value

        if not updates:
            await self._refresh_trade_attribution_if_needed(order)
            return

        await self._persist_metric_snapshot(order_id, updates)
        refreshed = await self._repository.get_by_id(order_id)
        if refreshed is not None:
            order = refreshed

        tolerance = 1e-9
        if filled_snapshot is None:
            try:
                filled_snapshot = (
                    float(order.filled_quantity)
                    if order.filled_quantity is not None
                    else None
                )
            except (TypeError, ValueError):
                filled_snapshot = None
        if order.status is OrderStatus.FILLED and (
            filled_snapshot is None or filled_snapshot <= tolerance
        ):
            # Avoid downgrading a filled order to inactive during metric refresh.
            await self._refresh_trade_attribution_if_needed(order)
            return
        await self._refresh_trade_attribution_if_needed(order)

    async def _refresh_trade_attribution_if_needed(self, order: OrderRecord) -> None:
        if order.id is None or order.status is not OrderStatus.FILLED:
            return
        await self._refresh_trade_attribution_for_order(order)

    async def _refresh_trade_attribution_for_order(self, order: OrderRecord) -> None:
        if not await self._without_delivery_stock_orders([order]):
            return
        executed_to = self._ensure_aware_datetime(order.executed_at)
        if executed_to is None:
            executed_to = self._ensure_aware_datetime(order.updated_at)
        if executed_to is None:
            executed_to = self._ensure_aware_datetime(order.created_at)
        if executed_to is None:
            return
        records = await self._repository.list_filled_orders_for_attribution(
            symbol=order.symbol,
            account=order.account,
            executed_to=executed_to,
            only_missing=False,
        )
        records = await self._without_delivery_stock_orders(records)
        records = self._current_position_attribution_records(order, records)
        attributions = build_close_order_attributions(
            [self._to_filled_order_snapshot(record) for record in records]
        )
        attribution = attributions.get(str(order.id))
        if attribution is None and self._order_is_exit_submission(order):
            self._log_missing_trade_attribution(order, records, executed_to=executed_to)
        await self._persist_trade_attribution(order, attribution)
        current_order = next(
            (record for record in records if record.id == order.id),
            order,
        )
        await self._persist_declared_realized_pnl(
            current_order,
            attribution,
            records,
        )

    @staticmethod
    def _declared_realized_pnl_policy(
        order: OrderRecord,
    ) -> Mapping[str, Any] | None:
        metadata = order.adapter_metadata
        if not isinstance(metadata, Mapping):
            return None
        extensions = metadata.get("extensions")
        if not isinstance(extensions, Mapping):
            return None
        accounting = extensions.get("accounting")
        if not isinstance(accounting, Mapping):
            return None
        policy = accounting.get("realizedPnl")
        return policy if isinstance(policy, Mapping) else None

    async def _persist_declared_realized_pnl(
        self,
        order: OrderRecord,
        attribution: CloseOrderAttribution | None,
        records: Sequence[OrderRecord],
    ) -> bool:
        """Calculate PnL only when the adapter explicitly selects a ledger model."""

        if (
            order.id is None
            or attribution is None
            or order.realized_pnl is not None
        ):
            return False
        policy = self._declared_realized_pnl_policy(order)
        if policy is None or policy.get("model") != "matched_fill_ledger_v1":
            return False
        multiplier = self._safe_float(policy.get("priceMultiplier"))
        if multiplier is None or multiplier <= 0:
            return False
        close_price = self._safe_float(order.avg_fill_price)
        if close_price is None:
            close_price = self._safe_float(order.fill_price)
        if close_price is None:
            return False

        records_by_id = {
            str(record.id): record for record in records if record.id is not None
        }
        realized = 0.0
        matched_quantity = 0.0
        include_commission = self._boolish(policy.get("includeCommission")) is True
        entry_commission = 0.0
        for link in attribution.entry_links:
            entry_id = self._normalise_identifier(link.order_id)
            entry = records_by_id.get(entry_id or "")
            quantity = self._safe_float(link.quantity)
            if entry is None or quantity is None or quantity <= 0:
                return False
            entry_price = self._safe_float(entry.avg_fill_price)
            if entry_price is None:
                entry_price = self._safe_float(entry.fill_price)
            entry_side = self._normalise_identifier(
                getattr(entry.side, "value", entry.side) or entry.action
            )
            if entry_price is None or entry_side not in {"BUY", "SELL"}:
                return False
            price_delta = (
                close_price - entry_price
                if entry_side == "BUY"
                else entry_price - close_price
            )
            realized += price_delta * quantity * multiplier
            matched_quantity += quantity
            if include_commission:
                entry_fee = self._safe_float(entry.commission)
                entry_filled = self._safe_float(entry.filled_quantity)
                if entry_filled is None:
                    entry_filled = self._safe_float(entry.quantity)
                if (
                    entry_fee is not None
                    and entry_filled is not None
                    and entry_filled > 0
                ):
                    entry_commission += entry_fee * min(quantity / entry_filled, 1.0)

        if matched_quantity <= 1e-9:
            return False
        if include_commission:
            close_fee = self._safe_float(order.commission) or 0.0
            close_filled = self._safe_float(order.filled_quantity)
            if close_filled is None:
                close_filled = self._safe_float(order.quantity)
            close_fee_allocated = close_fee
            if close_filled is not None and close_filled > 0:
                close_fee_allocated *= min(matched_quantity / close_filled, 1.0)
            realized -= entry_commission + close_fee_allocated
        rounded = self._round_currency(realized)
        if rounded is None:
            return False
        updated = await self._repository.update_fields(
            order.id,
            {"realized_pnl": rounded, "pnl": rounded},
        )
        if updated is None:
            return False
        order.realized_pnl = updated.realized_pnl
        order.pnl = updated.pnl
        return True

    def _current_position_attribution_records(
        self, order: OrderRecord, records: Sequence[OrderRecord]
    ) -> list[OrderRecord]:
        """Bind an explicit position episode before replaying historical inventory."""
        raw = order.raw_payload if isinstance(order.raw_payload, Mapping) else {}
        metadata = raw.get("metadata")
        metadata = metadata if isinstance(metadata, Mapping) else {}
        opened_at = self._parse_datetime_hint(metadata.get("expected_position_opened_at"))
        account = self._normalize_account(order.account)
        records = [r for r in records if r.adapter_id == order.adapter_id
                   and (not account or self._normalize_account(r.account) == account)]
        if opened_at is None or not self._order_is_exit_submission(order):
            return list(records)
        # The shared attribution replay still handles fills/partials/owners.
        # Earlier episodes cannot supply lots for this expressly scoped exit.
        return [record for record in records
                if record.adapter_id == order.adapter_id
                and self._same_close_contract(order, record)
                and (at := self._to_filled_order_snapshot(record).executed_at) is not None
                and at >= opened_at]

    async def _preview_exit_trade_attribution(
        self, order: OrderRecord
    ) -> CloseOrderAttribution | None:
        if order.id is not None or not self._order_is_exit_submission(order):
            return None
        if self._repository is None:
            return None
        if not await self._without_delivery_stock_orders([order]):
            return None
        executed_to = self._ensure_aware_datetime(order.order_timestamp)
        if executed_to is None:
            executed_to = datetime.now(timezone.utc)
        records = await self._repository.list_filled_orders_for_attribution(
            symbol=order.symbol,
            account=order.account,
            executed_to=executed_to,
            only_missing=False,
        )
        if not records:
            return None
        records = await self._without_delivery_stock_orders(records)
        records = self._current_position_attribution_records(order, records)
        quantity = self._safe_float(order.quantity)
        side_value = getattr(order.side, "value", order.side) or order.action
        raw_payload = (
            order.raw_payload if isinstance(order.raw_payload, Mapping) else {}
        )
        raw_metadata = raw_payload.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
        preview = FilledOrderSnapshot(
            order_id="preview",
            symbol=order.symbol,
            account=order.account,
            side=side_value,
            quantity=quantity,
            executed_at=executed_to,
            realized_pnl=None,
            strategy_id=self._normalise_identifier(order.metrics_owner_id)
            or self._normalise_identifier(order.strategy),
            strategy_name=self._normalise_identifier(order.strategy_name),
            current_position=self._resolve_trade_attribution_position_hint(
                raw_payload, metadata
            ),
            close_only=self._resolve_trade_attribution_close_only(
                raw_payload, metadata
            ),
            local_symbol=order.local_symbol,
            contract_fingerprint=order.contract_fingerprint,
            last_trade_date=order.last_trade_date,
        )
        attributions = build_close_order_attributions(
            [self._to_filled_order_snapshot(record) for record in records] + [preview]
        )
        return attributions.get("preview")

    async def _delivery_commission_decimal(self, order, fill):
        """Retain the reported fee before legacy rounding, for proven delivery exits."""
        if fill.commission is None or await self._without_delivery_stock_orders([order]):
            return None
        from ati_shared_sdk.common.options.canonical import decimal_value, decimal_string
        amount = decimal_value(str(fill.commission))
        if amount == 0 and not self._has_authoritative_zero_commission(fill.adapter_metadata):
            return None
        return decimal_string(amount)

    async def _without_delivery_stock_orders(self, records):
        """Physical delivery exits must not consume the legacy BUY-fill ledger."""
        from ati_shared_sdk.common.options.delivery_close import DeliveryCloseRequest
        from ati_shared_sdk.common.options.canonical import strict_json_loads
        refs = {record.raw_payload.get('delivery_request_ref') for record in records
                if isinstance(record.raw_payload, Mapping) and isinstance(record.raw_payload.get('delivery_request_ref'), str)}
        if not refs:
            return records
        verified = {}
        ordered = sorted(refs)
        for start in range(0, len(ordered), 500):
            part = ordered[start:start + 500]
            retained = await self._repository.fetch_all('SELECT * FROM order_delivery_close WHERE request_ref IN (' +
                ','.join('?' for _ in part) + ')', part)
            for stored in retained:
                request = DeliveryCloseRequest.model_validate(strict_json_loads(stored['request_payload']))
                require(request.request_ref == stored['request_ref'] and request.command_id == stored['command_id'],
                        'DELIVERY_CLOSE_INVALID', 'Delivery attribution authority changed.')
                verified[request.request_ref] = (request.command_id, stored['order_id'])
        def permitted(record):
            ref = record.raw_payload.get('delivery_request_ref') if isinstance(record.raw_payload, Mapping) else None
            authority = verified.get(ref)
            return authority is None or authority[0] != record.command_id or (record.id is not None and authority[1] != record.id)
        return [record for record in records if permitted(record)]

    def _to_filled_order_snapshot(self, record: OrderRecord) -> FilledOrderSnapshot:
        executed_at = self._ensure_aware_datetime(record.executed_at)
        if executed_at is None:
            executed_at = self._ensure_aware_datetime(record.order_timestamp)
        if executed_at is None:
            executed_at = self._ensure_aware_datetime(record.created_at)
        quantity = self._safe_float(record.filled_quantity)
        if quantity is None:
            quantity = self._safe_float(record.quantity)
        side_value = getattr(record.side, "value", record.side) or record.action
        raw_payload = (
            record.raw_payload if isinstance(record.raw_payload, Mapping) else {}
        )
        raw_metadata = raw_payload.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
        effect = (
            self._declared_position_effect_from_order_payload(record)
            or self._normalise_position_effect(record.position_effect)
        )
        current_position = self._resolve_trade_attribution_position_hint(
            raw_payload, metadata
        )
        close_only = self._resolve_trade_attribution_close_only(
            raw_payload, metadata
        )
        if effect is PositionEffect.OPEN:
            # An explicit entry is authoritative.  Treat its whole quantity as
            # a new lot even if an incomplete historical ledger contains an
            # unmatched order on the opposite side.
            current_position = 0.0
            close_only = False
        elif effect in {PositionEffect.CLOSE, PositionEffect.REDUCE}:
            # A declared close must never become a phantom opposite-side lot
            # merely because its opening fill is absent from cached history.
            close_only = True
        if close_only:
            # This is an executed snapshot, not a submission preview. Its
            # filled quantity is authoritative: pre-trade position hints may
            # be stale, zero, or smaller than the actual fill. Letting a hint
            # cap consumption leaves phantom inventory that a later exit can
            # freeze into performanceEntryLinks (and even inherit its owner).
            current_position = None
        return FilledOrderSnapshot(
            order_id=record.id,
            symbol=record.symbol,
            account=record.account,
            side=side_value,
            quantity=quantity,
            executed_at=executed_at,
            realized_pnl=record.realized_pnl,
            strategy_id=self._normalise_identifier(record.metrics_owner_id)
            or self._normalise_identifier(record.strategy),
            strategy_name=self._normalise_identifier(record.strategy_name),
            current_position=current_position,
            close_only=close_only,
            local_symbol=record.local_symbol,
            contract_fingerprint=record.contract_fingerprint,
            last_trade_date=record.last_trade_date,
        )

    def _resolve_trade_attribution_position_hint(
        self,
        raw_payload: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> float | None:
        for container in (raw_payload, metadata):
            for key in (
                "current_position",
                "currentPosition",
                "position",
                "net_position",
                "netPosition",
            ):
                if key not in container:
                    continue
                value = self._safe_float(container.get(key))
                if value is not None:
                    return value
        return None

    def _resolve_trade_attribution_close_only(
        self,
        raw_payload: Mapping[str, Any],
        metadata: Mapping[str, Any],
    ) -> bool:
        for container in (raw_payload, metadata):
            if self._boolish(container.get("close_position")) is True:
                return True
            if self._boolish(container.get("closePosition")) is True:
                return True
            if self._boolish(container.get("reduce_only")) is True:
                return True
            if self._boolish(container.get("reduceOnly")) is True:
                return True
            execution_kind = self._metadata_text(
                container, "execution_kind", "executionKind"
            )
            if execution_kind and execution_kind.strip().lower() == "exit":
                return True
            if self._metadata_text(container, "exit_id", "exitId"):
                return True
        return False

    async def _persist_trade_attribution(
        self,
        order: OrderRecord,
        attribution,
    ) -> bool:
        if order.id is None:
            return False
        if ((order.raw_payload or {}).get("metadata") or {}).get("strategy_position_scope"):
            return False  # The verified native lot links/owner cannot be replaced by legacy FIFO annotations.
        declared_effect = self._declared_position_effect_from_order_payload(order)
        current_effect = self._normalise_position_effect(order.position_effect)
        authoritative_effect = declared_effect or current_effect
        if authoritative_effect is PositionEffect.OPEN:
            # Close attribution is derived from a best-effort historical lot
            # reconstruction.  It must not override an explicitly declared
            # entry, and any prior false close links should be removed.
            attribution = None
        if attribution is None:
            payload = {
                "position_side": None,
                "position_opened_at": None,
                "entry_order_links": None,
                "entry_strategy_ids": None,
                "entry_strategy_names": None,
            }
            if declared_effect is PositionEffect.OPEN and current_effect is not PositionEffect.OPEN:
                payload["position_effect"] = PositionEffect.OPEN
        else:
            payload = attribution.as_persistence_payload()
            payload.update(
                self._resolve_trade_attribution_owner_payload(order, attribution)
            )
            inferred_effect = self._infer_attributed_position_effect(
                order,
                attribution,
            )
            if inferred_effect is not None:
                payload["position_effect"] = inferred_effect
            if current_effect in {
                None,
                PositionEffect.UNKNOWN,
            } and self._order_is_exit_submission(order) and inferred_effect is None:
                payload["position_effect"] = PositionEffect.CLOSE
        current_links = list(order.entry_order_links or [])
        current_strategy_ids = list(order.entry_strategy_ids or [])
        current_strategy_names = list(order.entry_strategy_names or [])
        current_opened_at = self._ensure_aware_datetime(order.position_opened_at)
        target_opened_at = self._ensure_aware_datetime(
            payload.get("position_opened_at")
        )
        target_links = list(payload.get("entry_order_links") or [])
        target_strategy_ids = list(payload.get("entry_strategy_ids") or [])
        target_strategy_names = list(payload.get("entry_strategy_names") or [])
        if (
            order.position_side == payload.get("position_side")
            and current_opened_at == target_opened_at
            and current_links == target_links
            and current_strategy_ids == target_strategy_ids
            and current_strategy_names == target_strategy_names
            and order.strategy == payload.get("strategy", order.strategy)
            and order.strategy_name == payload.get("strategy_name", order.strategy_name)
            and order.metrics_owner_id
            == payload.get("metrics_owner_id", order.metrics_owner_id)
            and self._normalise_position_effect(order.position_effect)
            == self._normalise_position_effect(
                payload.get("position_effect", order.position_effect)
            )
        ):
            return False
        updated = await self._repository.update_fields(order.id, payload)
        if updated is not None:
            order.position_side = updated.position_side
            order.position_opened_at = updated.position_opened_at
            order.entry_order_links = updated.entry_order_links
            order.entry_strategy_ids = updated.entry_strategy_ids
            order.entry_strategy_names = updated.entry_strategy_names
            order.strategy = updated.strategy
            order.strategy_name = updated.strategy_name
            order.metrics_owner_id = updated.metrics_owner_id
            order.position_effect = updated.position_effect
        return True

    def _infer_attributed_position_effect(
        self,
        order: OrderRecord,
        attribution: CloseOrderAttribution,
    ) -> PositionEffect | None:
        declared_effect = self._declared_position_effect_from_order_payload(order)
        current_effect = declared_effect or self._normalise_position_effect(
            order.position_effect
        )
        if current_effect is PositionEffect.OPEN:
            return PositionEffect.OPEN
        matched_quantity = sum(
            max(self._safe_float(link.quantity) or 0.0, 0.0)
            for link in attribution.entry_links
        )
        if matched_quantity <= 1e-9:
            return None
        filled_quantity = self._safe_float(order.filled_quantity)
        if filled_quantity is None:
            filled_quantity = self._safe_float(order.quantity)
        if (
            filled_quantity is not None
            and filled_quantity > matched_quantity + 1e-9
        ):
            return PositionEffect.REVERSE
        if current_effect is PositionEffect.REDUCE:
            return PositionEffect.REDUCE
        return PositionEffect.CLOSE

    def _apply_trade_attribution_owner(
        self,
        order: OrderRecord,
        attribution: CloseOrderAttribution,
    ) -> None:
        payload = self._resolve_trade_attribution_owner_payload(order, attribution)
        if "strategy" in payload:
            order.strategy = payload["strategy"]
        if "strategy_name" in payload:
            order.strategy_name = payload["strategy_name"]
        if "metrics_owner_id" in payload:
            order.metrics_owner_id = payload["metrics_owner_id"]

    def _resolve_trade_attribution_owner_payload(
        self,
        order: OrderRecord,
        attribution: CloseOrderAttribution,
    ) -> dict[str, str]:
        if not self._order_is_exit_submission(order):
            return {}
        owner, strategy_name = self._primary_attribution_owner(attribution)
        if owner is None:
            return {}
        payload = {
            "strategy": _truncate_varchar(owner),
            "metrics_owner_id": _truncate_varchar(owner),
        }
        if strategy_name is not None:
            payload["strategy_name"] = _truncate_varchar(strategy_name)
        return {key: value for key, value in payload.items() if value is not None}

    def _primary_attribution_owner(
        self,
        attribution: CloseOrderAttribution,
    ) -> tuple[str | None, str | None]:
        ranked: dict[str, dict[str, Any]] = {}
        for link in attribution.entry_links:
            owner = self._normalise_identifier(link.strategy_id)
            if owner is None:
                continue
            item = ranked.setdefault(
                owner,
                {
                    "quantity": 0.0,
                    "opened_at": None,
                    "strategy_name": None,
                },
            )
            item["quantity"] = float(item["quantity"]) + max(float(link.quantity), 0.0)
            opened_at = self._ensure_aware_datetime(link.opened_at)
            current_opened_at = self._ensure_aware_datetime(item.get("opened_at"))
            if opened_at is not None and (
                current_opened_at is None or opened_at > current_opened_at
            ):
                item["opened_at"] = opened_at
                item["strategy_name"] = self._normalise_identifier(link.strategy_name)
            elif item.get("strategy_name") is None:
                item["strategy_name"] = self._normalise_identifier(link.strategy_name)
        if not ranked:
            return None, None
        owner, item = max(
            ranked.items(),
            key=lambda pair: (
                float(pair[1].get("quantity") or 0.0),
                self._ensure_aware_datetime(pair[1].get("opened_at"))
                or datetime.min.replace(tzinfo=timezone.utc),
                pair[0],
            ),
        )
        return owner, self._normalise_identifier(item.get("strategy_name"))

    def _log_missing_trade_attribution(
        self,
        order: OrderRecord,
        records: Sequence[OrderRecord],
        *,
        executed_to: datetime,
    ) -> None:
        reason = "attribution_builder_returned_empty"
        order_account = self._normalise_identifier(order.account)
        order_side = self._normalise_identifier(
            getattr(order.side, "value", order.side) or order.action
        )
        opposite_side = None
        if order_side == "BUY":
            opposite_side = "SELL"
        elif order_side == "SELL":
            opposite_side = "BUY"

        prior_records = [
            record
            for record in records
            if record.id != order.id
            and record.executed_at is not None
            and self._ensure_aware_datetime(record.executed_at) is not None
            and self._ensure_aware_datetime(record.executed_at) <= executed_to
        ]
        if not prior_records:
            reason = "no_prior_filled_orders_before_close"
        elif opposite_side is not None:
            opposite_matches = []
            for record in prior_records:
                candidate_side = self._normalise_identifier(
                    getattr(record.side, "value", record.side) or record.action
                )
                if candidate_side != opposite_side:
                    continue
                candidate_account = self._normalise_identifier(record.account)
                if (
                    order_account is not None
                    and candidate_account is not None
                    and candidate_account != order_account
                ):
                    continue
                opposite_matches.append(record)
            if not opposite_matches:
                reason = "no_opposite_side_entry_candidates"

        LOGGER.warning(
            "Unable to attribute filled exit order to opening order(s)",
            extra={
                "event": "orders.trade_attribution.missing_open_order",
                "order_id": order.id,
                "symbol": order.symbol,
                "account": order.account,
                "command_id": order.command_id,
                "client_order_id": order.client_order_id,
                "adapter_order_id": order.adapter_order_id,
                "strategy": order.strategy,
                "strategy_name": order.strategy_name,
                "decision_trace_id": order.decision_trace_id,
                "sim_run_id": order.sim_run_id,
                "exec_plan_id": order.exec_plan_id,
                "position_side": order.position_side,
                "realized_pnl": order.realized_pnl,
                "pnl": order.pnl,
                "executed_to": executed_to.isoformat(),
                "reason": reason,
                "candidate_order_ids": [
                    record.id for record in records if record.id is not None
                ],
            },
        )

    async def _persist_metric_snapshot(
        self, order_id: int, fields: Mapping[str, Any]
    ) -> None:
        """Persist monetary, fill, and derived terminal status snapshots immediately."""

        if not fields:
            return

        allowed = {
            "status",
            "filled_quantity",
            "remaining_quantity",
            "avg_fill_price",
            "fill_price",
            "commission",
            "pnl",
            "realized_pnl",
            "unrealized_pnl",
            "executed_at",
        }
        payload: dict[str, Any] = {}
        for key, value in fields.items():
            if key not in allowed:
                continue
            if value is None:
                continue
            if key == "commission":
                numeric = self._safe_float(value)
                normalised = (
                    0.0
                    if numeric is not None and abs(numeric) <= 1e-9
                    else self._normalise_commission_value(value)
                )
                if normalised is None:
                    continue
                payload[key] = normalised
                continue
            if key in {"pnl", "realized_pnl", "unrealized_pnl"}:
                numeric = self._safe_float(value)
                if numeric is None:
                    continue
                rounded = self._round_currency(numeric)
                if rounded is None:
                    continue
                payload[key] = rounded
                continue
            payload[key] = value
        if not payload:
            return

        try:
            await self._repository.update_fields(order_id, payload)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception(
                "Failed to persist aggregated trade metrics",
                extra={"orders.id": order_id},
            )

    async def _resolve_symbol_mismatch(
        self,
        order: OrderRecord,
        fill_symbol: str,
        update: TradeUpdate,
    ) -> OrderRecord | None:
        lookup_ids: list[str] = []
        ib_id = self._normalise_identifier(
            order.adapter_order_id
        ) or self._normalise_identifier(update.adapter_order_id)
        if ib_id:
            lookup_ids.append(ib_id)
        perm_id = self._extract_perm_identifier(update)
        if perm_id:
            lookup_ids.append(perm_id)

        for identifier in lookup_ids:
            alternate: OrderRecord | None = None
            if identifier == perm_id:
                alternate = await self._repository.get_by_adapter_order_ref(
                    update.adapter_id, identifier
                )
            else:
                alternate = await self._repository.get_by_adapter_order_id(
                    update.adapter_id, identifier
                )
            if alternate is None or alternate.id == order.id:
                continue
            alt_symbol = self._normalize_symbol_for_match(alternate.symbol)
            if alt_symbol == fill_symbol:
                LOGGER.info(
                    "Resolved fill symbol mismatch by switching to order %s (previous=%s)",
                    alternate.id,
                    order.id,
                    extra={
                        "orders.original_id": order.id,
                        "orders.alternate_id": alternate.id,
                        "orders.fill_symbol": fill_symbol,
                    },
                )
                return alternate
        contextual = await self._match_order_by_context(update)
        if (
            contextual is not None
            and contextual.id is not None
            and contextual.id != order.id
        ):
            context_symbol = self._normalize_symbol_for_match(contextual.symbol)
            if context_symbol == fill_symbol:
                LOGGER.info(
                    "Resolved fill symbol mismatch via contextual match (order=%s new=%s symbol=%s)",
                    order.id,
                    contextual.id,
                    fill_symbol,
                    extra={
                        "orders.original_id": order.id,
                        "orders.alternate_id": contextual.id,
                        "orders.fill_symbol": fill_symbol,
                    },
                )
                return contextual
        return None

    def _build_fill_metric_updates(
        self,
        order: OrderRecord,
        aggregated_metrics: Mapping[str, Any],
        *,
        last_fill_time: datetime | None,
        allow_trade_metrics: bool,
    ) -> tuple[dict[str, Any], datetime | None]:
        updates: dict[str, Any] = {}
        tolerance = 1e-9

        def _should_apply(candidate: Any, existing: Any) -> bool:
            if candidate is None:
                return False
            try:
                candidate_float = float(candidate)
            except (TypeError, ValueError):
                return True
            if abs(candidate_float) > tolerance:
                return True
            try:
                existing_float = float(existing) if existing is not None else None
            except (TypeError, ValueError):
                existing_float = None
            if existing_float is None or abs(existing_float) <= tolerance:
                return False
            return True

        def _should_apply_metric(candidate: Any, existing: Any) -> bool:
            if candidate is None:
                return False
            try:
                candidate_float = float(candidate)
            except (TypeError, ValueError):
                return existing is None
            try:
                existing_float = float(existing) if existing is not None else None
            except (TypeError, ValueError):
                existing_float = None
            if existing_float is None:
                return True
            return abs(candidate_float - existing_float) > tolerance

        filled_total = aggregated_metrics.get("filled_quantity")
        if filled_total is not None:
            updates["filled_quantity"] = filled_total
            order_quantity_value = self._safe_float(order.quantity)
            filled_value = self._safe_float(filled_total)
            if order_quantity_value is not None and filled_value is not None:
                remaining_candidate = max(order_quantity_value - filled_value, 0.0)
                updates["remaining_quantity"] = remaining_candidate

        avg_price = aggregated_metrics.get("avg_price")
        avg_price_updated = False
        if avg_price is not None:
            rounded_price = self._round_price(avg_price)
            rounded_price_value = self._safe_float(rounded_price)
            if rounded_price_value is not None and abs(rounded_price_value) > tolerance:
                if _should_apply_metric(rounded_price, order.avg_fill_price):
                    updates["avg_fill_price"] = rounded_price
                    avg_price_updated = True

        last_fill_price = aggregated_metrics.get("last_fill_price")
        if last_fill_price is not None:
            rounded_last_fill = self._round_price(last_fill_price)
            rounded_last_fill_value = self._safe_float(rounded_last_fill)
            if (
                rounded_last_fill_value is not None
                and abs(rounded_last_fill_value) > tolerance
                and _should_apply_metric(rounded_last_fill, order.fill_price)
            ):
                updates["fill_price"] = rounded_last_fill
        elif avg_price_updated and "avg_fill_price" in updates:
            rounded_avg_fill = updates["avg_fill_price"]
            if _should_apply_metric(rounded_avg_fill, order.fill_price):
                updates["fill_price"] = rounded_avg_fill

        commission_total = aggregated_metrics.get("costs_total")
        if allow_trade_metrics and commission_total is not None:
            rounded_commission = self._normalise_commission_value(
                commission_total,
                allow_zero=bool(
                    aggregated_metrics.get("commission_authoritative_zero")
                ),
            )
            if _should_apply_metric(rounded_commission, order.commission):
                updates["commission"] = rounded_commission

        realized_total = aggregated_metrics.get("realized_pnl")
        allow_pnl_metrics = self._allow_order_pnl_metric_updates(order)
        if allow_trade_metrics and allow_pnl_metrics and realized_total is not None:
            realized_rounded = self._round_currency(realized_total)
            realized_value = self._safe_float(realized_rounded)
            # A persisted aggregate can legitimately net to zero (for example
            # two opposite-profit partial fills). Missing evidence is None.
            if realized_value is not None and (
                abs(realized_value) > tolerance
                or aggregated_metrics.get("realized_authoritative_zero") is True
            ):
                if _should_apply_metric(realized_rounded, order.realized_pnl):
                    updates["realized_pnl"] = realized_rounded
                if _should_apply_metric(realized_rounded, order.pnl):
                    updates["pnl"] = realized_rounded

        agg_fill_time = aggregated_metrics.get("last_fill_time")
        if isinstance(agg_fill_time, datetime):
            agg_fill_time = self._ensure_aware_datetime(agg_fill_time)
        else:
            agg_fill_time = None
        if last_fill_time is None and agg_fill_time is not None:
            last_fill_time = agg_fill_time

        executed_at_snapshot = self._ensure_aware_datetime(order.executed_at)
        if last_fill_time is not None and (
            executed_at_snapshot is None or executed_at_snapshot < last_fill_time
        ):
            updates.setdefault("executed_at", last_fill_time)

        return updates, last_fill_time

    async def _recover_terminal_status_from_persisted_fills(
        self,
        order: OrderRecord,
        updates: dict[str, Any],
        *,
        last_fill_time: datetime | None,
    ) -> datetime | None:
        """Promote terminal non-fill statuses when persisted fills prove execution.

        IB can emit a trailing ``Inactive``/``Cancelled`` status after the fill
        record has already been stored. In that case we should trust persisted
        execution evidence over the late terminal status.
        """

        if order.id is None:
            return last_fill_time

        candidate_status = self._coerce_status(updates.get("status")) or order.status
        if candidate_status not in {
            OrderStatus.INACTIVE,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
        }:
            return last_fill_time

        try:
            aggregated = await self._repository.aggregate_fill_metrics(order.id)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.warning(
                "Failed to aggregate persisted fills while reconciling terminal order status",
                extra={"orders.id": order.id, "adapter_order_id": order.adapter_order_id},
            )
            return last_fill_time

        if not aggregated:
            return last_fill_time

        pending_status_hint = self._infer_trade_metric_status(
            order, {}, aggregated, None
        )
        if pending_status_hint is not OrderStatus.FILLED:
            return last_fill_time

        metric_updates, recovered_fill_time = self._build_fill_metric_updates(
            order,
            aggregated,
            last_fill_time=last_fill_time,
            allow_trade_metrics=True,
        )
        updates.update(metric_updates)
        updates["status"] = OrderStatus.FILLED
        if "remaining_quantity" not in updates:
            updates["remaining_quantity"] = 0.0
        if recovered_fill_time is not None:
            updates.setdefault("executed_at", recovered_fill_time)
        return recovered_fill_time or last_fill_time

    def _extract_trade_match_context(
        self, update: TradeUpdate
    ) -> _TradeMatchContext | None:
        message = update.message if isinstance(update.message, Mapping) else None
        context = _TradeMatchContext()
        context.event_time = self._ensure_aware_datetime(update.event_time)
        context.event_time_is_precise = False
        context.filled_quantity = self._safe_float(update.filled)
        context.last_fill_quantity = self._safe_float(update.last_fill_quantity)
        context.remaining_quantity = self._safe_float(update.remaining)
        context.avg_price = self._safe_float(update.avg_fill_price)
        context.last_price = self._safe_float(update.last_fill_price)

        def _coerce_event_time(value: Any) -> datetime | None:
            if value is None:
                return None
            if isinstance(value, datetime):
                return self._ensure_aware_datetime(value)
            text = str(value).strip()
            if not text:
                return None
            for fmt in ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M:%S.%f"):
                try:
                    parsed = datetime.strptime(text, fmt)
                except ValueError:
                    continue
                return parsed.replace(tzinfo=timezone.utc)
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
            return parsed

        def _apply_precise_event_time(candidate: Any) -> None:
            parsed_time = _coerce_event_time(candidate)
            if parsed_time is None:
                return
            context.event_time = parsed_time
            context.event_time_is_precise = True

        if message:
            contract = message.get("contract")
            if isinstance(contract, Mapping):
                context.symbol = self._normalize_symbol_for_match(
                    contract.get("symbol")
                )
                context.local_symbol = self._normalize_symbol_for_match(
                    contract.get("localSymbol")
                )
                context.trading_class = self._normalize_symbol_for_match(
                    contract.get("tradingClass")
                )
            order_section = message.get("order")
            if isinstance(order_section, Mapping):
                if context.symbol is None:
                    context.symbol = self._normalize_symbol_for_match(
                        order_section.get("symbol")
                    )
                context.total_quantity = self._safe_float(
                    order_section.get("totalQuantity")
                )
                account = self._normalize_account(order_section.get("account"))
                if account:
                    context.account = account
                side_hint = self._coerce_side_hint(order_section.get("action"))
                if side_hint is not None:
                    context.side = side_hint
            status_section = message.get("status")
            if isinstance(status_section, Mapping):
                if context.filled_quantity is None:
                    context.filled_quantity = self._safe_float(
                        status_section.get("filled")
                    )
                if context.remaining_quantity is None:
                    context.remaining_quantity = self._safe_float(
                        status_section.get("remaining")
                    )
                if context.avg_price is None:
                    context.avg_price = self._safe_float(
                        status_section.get("avgFillPrice")
                    )
                if context.last_price is None:
                    context.last_price = self._safe_float(
                        status_section.get("lastFillPrice")
                    )
            fill_section = message.get("fill")
            if isinstance(fill_section, Mapping):
                if not context.event_time_is_precise:
                    _apply_precise_event_time(fill_section.get("time"))
                execution = fill_section.get("execution")
                if isinstance(execution, Mapping):
                    if context.last_fill_quantity is None:
                        context.last_fill_quantity = self._safe_float(
                            execution.get("shares")
                        )
                    if context.avg_price is None:
                        context.avg_price = self._safe_float(execution.get("avgPrice"))
                    if context.last_price is None:
                        context.last_price = self._safe_float(execution.get("price"))
                    if not context.event_time_is_precise:
                        _apply_precise_event_time(execution.get("time"))
                    side_hint = self._coerce_side_hint(execution.get("side"))
                    if side_hint is not None and context.side is None:
                        context.side = side_hint
                    account = self._normalize_account(execution.get("acctNumber"))
                    if account and context.account is None:
                        context.account = account

        if (
            context.symbol is None
            and context.trading_class is None
            and context.local_symbol is None
        ):
            return None

        if context.event_time is None and update.event_time is not None:
            context.event_time = self._ensure_aware_datetime(update.event_time)

        if context.total_quantity is None and (
            context.filled_quantity is not None
            and context.remaining_quantity is not None
        ):
            context.total_quantity = (
                context.filled_quantity + context.remaining_quantity
            )

        return context

    def _contextual_match_windows(
        self, context: _TradeMatchContext
    ) -> tuple[timedelta, ...]:
        base = self._contextual_match_window
        if base <= timedelta(0):
            base = timedelta(minutes=15)
        base = min(base, self._contextual_match_window_cap)
        default_windows: list[timedelta] = [
            base,
            max(base, timedelta(minutes=30)),
            max(base, timedelta(hours=1)),
            max(base, timedelta(hours=2)),
        ]

        if context.event_time is None:
            # Without a precise reference time we still cap the search window.
            default_windows.insert(0, max(base, timedelta(hours=2)))

        windows: list[timedelta] = []
        for candidate in default_windows:
            if candidate <= timedelta(0):
                continue
            candidate = min(candidate, self._contextual_match_window_cap)
            if candidate not in windows:
                windows.append(candidate)
        return tuple(windows)

    def _score_trade_match_candidate(
        self,
        order: OrderRecord,
        context: _TradeMatchContext,
        symbol_candidates: Sequence[str],
        normalized_account: str | None,
        allowed_window: timedelta,
    ) -> float | None:
        if order.is_deleted:
            return None

        order_symbol = self._normalize_symbol_for_match(order.symbol)
        if symbol_candidates and order_symbol not in symbol_candidates:
            LOGGER.debug(
                "Trade match candidate %s filtered out due to symbol mismatch (candidate=%s expected=%s)",
                order.id,
                order_symbol,
                symbol_candidates,
            )
            return None

        if normalized_account and order.account:
            if self._normalize_account(order.account) != normalized_account:
                LOGGER.debug(
                    "Trade match candidate %s filtered out due to account mismatch (candidate=%s expected=%s)",
                    order.id,
                    self._normalize_account(order.account),
                    normalized_account,
                )
                return None

        if context.side and order.side and order.side != context.side:
            LOGGER.debug(
                "Trade match candidate %s filtered out due to side mismatch (candidate=%s expected=%s)",
                order.id,
                order.side,
                context.side,
            )
            return None

        event_time = context.event_time
        order_time = order.executed_at or order.order_timestamp or order.created_at
        if order_time is not None:
            order_time = self._ensure_aware_datetime(order_time)

        target_total = context.total_quantity
        candidate_total = self._safe_float(order.quantity)
        price_hint = (
            context.avg_price if context.avg_price is not None else context.last_price
        )
        candidate_price = (
            self._safe_float(order.avg_fill_price)
            or self._safe_float(order.fill_price)
            or self._safe_float(order.limit_price)
            or self._safe_float(order.price)
        )

        quantity_hint_available = (
            target_total is not None and candidate_total is not None
        )
        price_hint_available = price_hint is not None and candidate_price is not None
        time_hint_available = event_time is not None and order_time is not None

        available_hints = sum(
            hint
            for hint in (
                quantity_hint_available,
                price_hint_available,
                time_hint_available,
            )
        )
        if available_hints == 0:
            return None

        required_matches = 1 if available_hints == 1 else 2
        matched = 0
        score = 0.0

        if time_hint_available and event_time and order_time:
            delta = abs((order_time - event_time).total_seconds())
            window_seconds = allowed_window.total_seconds()
            if delta > window_seconds:
                if context.event_time_is_precise:
                    LOGGER.debug(
                        "Trade match candidate %s rejected: event_time delta %ss > window %ss",
                        order.id,
                        delta,
                        window_seconds,
                    )
                    return None
                # Event time came from a non-authoritative source (e.g. broker snapshot)
                # so we skip the time hint entirely instead of rejecting the candidate.
                time_hint_available = False
            else:
                weight = 10.0 if context.event_time_is_precise else 600.0
                score += delta / weight
                matched += 1

        if (
            quantity_hint_available
            and target_total is not None
            and candidate_total is not None
        ):
            diff = abs(candidate_total - target_total)
            tolerance = max(0.01, abs(target_total) * 0.05, abs(candidate_total) * 0.05)
            if diff <= tolerance:
                score += diff * 100.0
                matched += 1
            else:
                small_fill_threshold = max(1.0, tolerance * 5)
                last_fill_qty = self._safe_float(context.last_fill_quantity)
                filled_total_hint = self._safe_float(context.filled_quantity)
                remaining_hint = self._safe_float(context.remaining_quantity)

                partial_fill_hint = False
                if (
                    last_fill_qty is not None
                    and abs(last_fill_qty) <= small_fill_threshold
                ):
                    partial_fill_hint = True
                elif (
                    filled_total_hint is not None
                    and 0.0 < abs(filled_total_hint) < abs(candidate_total)
                    and abs(filled_total_hint) <= small_fill_threshold
                ):
                    partial_fill_hint = True
                elif (
                    remaining_hint is not None
                    and abs(candidate_total - remaining_hint) <= small_fill_threshold
                    and remaining_hint >= 0.0
                ):
                    partial_fill_hint = True

                if partial_fill_hint:
                    # Treat small fills as partial slices of a larger order.
                    score += diff * 10.0
                    matched += 1
                else:
                    LOGGER.debug(
                        "Trade match candidate %s rejected: quantity delta=%s tolerance=%s",
                        order.id,
                        diff,
                        tolerance,
                    )
                    return None

        if (
            price_hint_available
            and price_hint is not None
            and candidate_price is not None
        ):
            price_tolerance = max(0.5, abs(price_hint) * 0.005)
            if abs(candidate_price - price_hint) > price_tolerance:
                LOGGER.debug(
                    "Trade match candidate %s rejected: price delta=%s tolerance=%s",
                    order.id,
                    abs(candidate_price - price_hint),
                    price_tolerance,
                )
                return None
            score += abs(candidate_price - price_hint)
            matched += 1

        if matched < required_matches:
            return None

        return score - (order.id or 0) * 1e-9

    def _select_commission_backfill_candidate(
        self,
        candidates: Sequence[OrderRecord],
        context: _TradeMatchContext,
    ) -> OrderRecord | None:
        best: tuple[OrderRecord, float] | None = None
        event_time = self._ensure_aware_datetime(context.event_time)
        for candidate in candidates:
            order_time = (
                candidate.executed_at
                or candidate.order_timestamp
                or candidate.created_at
            )
            order_time = self._ensure_aware_datetime(order_time)
            if event_time is not None and order_time is not None:
                delta = abs((order_time - event_time).total_seconds())
            elif order_time is not None:
                delta = abs((datetime.now(timezone.utc) - order_time).total_seconds())
            else:
                delta = float("inf")
            if best is None or delta < best[1]:
                best = (candidate, delta)
        return best[0] if best is not None else None

    @staticmethod
    def _ensure_aware_datetime(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _contract_id_from_submission(self, submission: OrderSubmission) -> int | None:
        fingerprint = str(submission.contract_fingerprint or "").strip().lower()
        if fingerprint.startswith("conid:"):
            parsed = self._safe_int(fingerprint.split(":", 1)[1])
            if parsed is not None:
                return parsed
        raw_payload = (
            submission.raw_payload
            if isinstance(submission.raw_payload, Mapping)
            else {}
        )
        return self._safe_int(
            raw_payload.get("contract_id")
            or raw_payload.get("contractId")
            or raw_payload.get("conId")
            or raw_payload.get("con_id")
        )

    @staticmethod
    def _round_currency(value: float | None) -> float | None:
        if value is None:
            return None
        quantized = Decimal(str(value)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return float(quantized)

    @staticmethod
    def _round_commission(value: float | None) -> float | None:
        if value is None:
            return None
        quantized = Decimal(str(value)).quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP
        )
        return float(quantized)

    @staticmethod
    def _round_price(value: float | None) -> float | None:
        if value is None:
            return None
        quantized = Decimal(str(value)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return float(quantized)

    @staticmethod
    def _safe_float(value: Any) -> float | None:
        try:
            result = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(result):
            return None
        return result

    @staticmethod
    def _safe_int(value: Any) -> int | None:
        try:
            result = int(str(value).strip())
        except (TypeError, ValueError):
            return None
        return result

    @staticmethod
    def _has_authoritative_zero_commission(metadata: Any) -> bool:
        if not isinstance(metadata, Mapping):
            return False
        extensions = metadata.get("extensions")
        if not isinstance(extensions, Mapping):
            return False
        accounting = extensions.get("accounting")
        if not isinstance(accounting, Mapping):
            return False
        commission = accounting.get("commission")
        if not isinstance(commission, Mapping):
            return False
        value = commission.get("authoritativeZero")
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return value == 1

    def _normalise_commission_value(
        self,
        value: Any,
        *,
        allow_zero: bool = False,
        preserve_sign: bool = False,
    ) -> float | None:
        amount = self._safe_float(value)
        if amount is None:
            return None
        rounded = self._round_commission(amount if preserve_sign else abs(amount))
        if rounded is None:
            return None
        if abs(rounded) <= 1e-9:
            return 0.0 if allow_zero else None
        return rounded

    def _allow_trade_metric_updates(
        self,
        order: OrderRecord | None,
        pending_status: OrderStatus | None = None,
    ) -> bool:
        status = pending_status or (order.status if order is not None else None)
        if status is OrderStatus.FILLED:
            return True
        try:
            filled_snapshot = (
                float(getattr(order, "filled_quantity", None))
                if order is not None
                else None
            )
        except (TypeError, ValueError):
            filled_snapshot = None
        if filled_snapshot is not None and filled_snapshot > 0.0:
            return True
        executed_at = getattr(order, "executed_at", None) if order is not None else None
        return isinstance(executed_at, datetime)

    def _allow_order_pnl_metric_updates(
        self,
        order: OrderRecord | None,
        pending_status: OrderStatus | None = None,
    ) -> bool:
        """Return whether broker PnL metrics may be persisted on this order."""

        if not self._allow_trade_metric_updates(order, pending_status):
            return False
        if order is None:
            return True
        effect = self._infer_position_effect_from_order_payload(order)
        if effect is PositionEffect.OPEN:
            return False
        return True

    def _is_unconfirmed_empty_inactive_result(
        self,
        *,
        order_type: OrderType | None,
        status: OrderStatus | None,
        filled: Any,
        remaining: Any,
        avg_fill_price: Any,
    ) -> bool:
        if status is not OrderStatus.INACTIVE:
            return False
        filled_value = self._safe_float(filled)
        if filled_value is not None and filled_value > 1e-9:
            return False
        avg_value = self._safe_float(avg_fill_price)
        if avg_value is not None and abs(avg_value) > 1e-9:
            return False
        remaining_value = self._safe_float(remaining)
        return remaining_value is None or remaining_value <= 1e-9

    def _is_unconfirmed_empty_inactive_update(
        self,
        order: OrderRecord,
        update: TradeUpdate,
    ) -> bool:
        if not self._is_unconfirmed_empty_inactive_payload(update):
            return False
        if self._has_fill_signal(update=None, order=order):
            return False
        # Commission is execution evidence; an otherwise-empty Inactive that
        # carries it must be handled by the fill/metric path instead of being
        # dropped as a transient status-only update.
        if self._has_commission_evidence(order=order, update=update):
            return False
        return True

    def _has_commission_evidence(
        self,
        *,
        order: OrderRecord | None = None,
        update: TradeUpdate | None = None,
        merged_updates: Mapping[str, Any] | None = None,
    ) -> bool:
        candidates: list[Any] = []
        if order is not None:
            candidates.append(order.commission)
        if merged_updates is not None:
            candidates.append(merged_updates.get("commission"))
        if update is not None:
            candidates.append(update.commission)
            message = update.message if isinstance(update.message, Mapping) else None
            if isinstance(message, Mapping):
                containers: list[Any] = [
                    message.get("commissionReport"),
                    message.get("status"),
                    message.get("execution"),
                ]
                fill_section = message.get("fill")
                if isinstance(fill_section, Mapping):
                    containers.append(fill_section.get("commissionReport"))
                for container in containers:
                    if isinstance(container, Mapping):
                        candidates.append(container.get("commission"))

        for candidate in candidates:
            if candidate is None:
                continue
            if isinstance(candidate, str) and not candidate.strip():
                continue
            if self._extract_numeric_value(candidate) is not None:
                return True
        return False

    def _is_unconfirmed_empty_inactive_payload(
        self, update: TradeUpdate | None
    ) -> bool:
        if update is None:
            return False
        if self._coerce_status(update.status) is not OrderStatus.INACTIVE:
            return False
        if update.rejection_reason:
            return False
        source = self._trade_update_source(update)
        if source and source not in _TRANSIENT_TERMINAL_STATUS_SOURCES:
            return False
        if self._has_fill_signal(update=update):
            return False
        filled_value = self._safe_float(update.filled)
        if filled_value is not None and filled_value > 1e-9:
            return False
        last_fill_value = self._safe_float(update.last_fill_quantity)
        if last_fill_value is not None and last_fill_value > 1e-9:
            return False
        avg_value = self._safe_float(update.avg_fill_price)
        last_price_value = self._safe_float(update.last_fill_price)
        has_price = any(
            value is not None and abs(value) > 1e-9
            for value in (avg_value, last_price_value)
        )
        if has_price:
            return False
        remaining_value = self._safe_float(update.remaining)
        return remaining_value is None or remaining_value <= 1e-9

    def _infer_trade_metric_status(
        self,
        order: OrderRecord,
        updates: Mapping[str, Any],
        aggregated_metrics: Mapping[str, Any] | None,
        update: TradeUpdate | None,
    ) -> OrderStatus | None:
        status_hint: OrderStatus | None = None
        raw_status = updates.get("status")
        if isinstance(raw_status, OrderStatus):
            status_hint = raw_status
        elif isinstance(raw_status, str):
            status_hint = self._coerce_status(raw_status)
        if status_hint is not None:
            return status_hint
        if update is not None:
            update_status = self._coerce_status(update.status)
            if update_status is OrderStatus.FILLED:
                return update_status

        tolerance = 1e-9
        order_quantity_value = self._safe_float(order.quantity)

        filled_candidates: list[Any] = []
        if aggregated_metrics is not None:
            filled_candidates.append(aggregated_metrics.get("filled_quantity"))
        filled_candidates.append(updates.get("filled_quantity"))
        if update is not None:
            filled_candidates.append(update.filled)
        filled_candidates.append(order.filled_quantity)

        filled_reference: float | None = None
        for candidate in filled_candidates:
            filled_value = self._safe_float(candidate)
            if filled_value is None:
                continue
            filled_reference = filled_value
            if (
                order_quantity_value is not None
                and filled_value >= max(order_quantity_value - tolerance, 0.0)
                and filled_value > tolerance
            ):
                return OrderStatus.FILLED

        remaining_candidates: list[Any] = [
            updates.get("remaining_quantity"),
            order.remaining_quantity,
        ]
        if update is not None:
            remaining_candidates.insert(1, update.remaining)

        for candidate in remaining_candidates:
            remaining_value = self._safe_float(candidate)
            if (
                remaining_value is not None
                and remaining_value <= tolerance
                and filled_reference is not None
                and filled_reference > tolerance
            ):
                return OrderStatus.FILLED
        return None

    @staticmethod
    def _extract_numeric_value(value: Any) -> float | None:
        try:
            result = float(value)
        except (TypeError, ValueError):
            text = str(value).strip()
            if not text:
                return None
            text = text.replace(",", ".")
            match = re.search(r"[-+]?\d+(?:\.\d+)?", text)
            if not match:
                return None
            try:
                result = float(match.group(0))
            except (TypeError, ValueError):
                return None
        if not math.isfinite(result):
            return None
        return result

    @staticmethod
    def _coerce_side_hint(value: Any) -> OrderSide | None:
        if value is None:
            return None
        text = str(value).strip().upper()
        if not text:
            return None
        mapping = {
            "BUY": OrderSide.BUY,
            "BOT": OrderSide.BUY,
            "B": OrderSide.BUY,
            "SELL": OrderSide.SELL,
            "SLD": OrderSide.SELL,
            "S": OrderSide.SELL,
            "SHORT": OrderSide.SELL,
        }
        return mapping.get(text)

    @staticmethod
    def _normalize_account(value: Any) -> str | None:
        if value in (None, ""):
            return None
        text = str(value).strip().upper()
        return text or None

    @staticmethod
    def _normalize_symbol_for_match(value: Any) -> str | None:
        if value in (None, ""):
            return None
        text = str(value).strip().upper()
        if not text:
            return None
        month_match = re.match(r"^([A-Z]{1,4})([FGHJKMNQUVXZ])(\d{0,2})?$", text)
        if month_match:
            root = month_match.group(1)
            if _matches_index_future(root):
                text = root
        for alias in _INDEX_FUTURE_ALIASES:
            if text.startswith(alias):
                canonical = _INDEX_FUTURE_CANONICAL.get(alias)
                if canonical:
                    text = canonical + text[len(alias) :]
                break
        letters = "".join(ch for ch in text if ch.isalpha())
        if letters:
            for alias in _INDEX_FUTURE_ALIASES:
                if letters.startswith(alias):
                    canonical = _INDEX_FUTURE_CANONICAL.get(alias)
                    return canonical or alias
        return letters or text

    def _symbol_candidates_for_match(
        self, context: _TradeMatchContext
    ) -> tuple[str, ...]:
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(value: str | None) -> None:
            if value and value not in seen:
                seen.add(value)
                candidates.append(value)

        canonical_roots: set[str] = set()
        for value in (context.symbol, context.trading_class, context.local_symbol):
            normalized = self._normalize_symbol_for_match(value)
            if normalized:
                _add(normalized)
                canonical_roots.add(normalized)

        local_symbol = self._normalize_symbol_for_match(context.local_symbol)
        if local_symbol:
            root = "".join(ch for ch in local_symbol if ch.isalpha())
            if root:
                _add(root)
                canonical_roots.add(root)

        for canonical in tuple(canonical_roots):
            for alias in _INDEX_FUTURE_CANONICAL_TO_ALIASES.get(canonical, ()):
                _add(alias)

        return tuple(candidates)

    def _extract_execution_identifiers(self, update: TradeUpdate) -> tuple[str, ...]:
        """Return stable execution ids used for exec-level de-dup/matching.

        Intentionally excludes ``permId``/``order_identifier`` to avoid cache
        collisions across reused broker order ids.
        """
        direct = self._normalise_identifier(update.adapter_execution_id)
        return (direct,) if direct else ()

    async def _cache_trade_update(self, update: TradeUpdate) -> bool:
        identifiers: list[str] = []
        for identifier in (
            update.adapter_order_id,
            update.client_order_id,
            self._extract_perm_identifier(update),
        ):
            normalised = self._normalise_identifier(identifier)
            if normalised is not None and normalised not in identifiers:
                identifiers.append(normalised)

        for key in self._extract_execution_identifiers(update):
            normalised = self._normalise_identifier(key)
            if normalised is not None and normalised not in identifiers:
                identifiers.append(normalised)

        if not identifiers:
            return False
        async with self._pending_updates_lock:
            for identifier in identifiers:
                cache_key = f"{update.adapter_id}:{identifier}"
                bucket = self._pending_updates.setdefault(cache_key, [])
                bucket.append(update)
        return True

    async def _schedule_unmatched_retry(self, update: TradeUpdate) -> None:
        if getattr(update, "suppress_retry", False):
            return
        keys: list[str] = []
        for identifier in (
            update.adapter_order_id,
            update.client_order_id,
            self._extract_perm_identifier(update),
        ):
            normalised = self._normalise_identifier(identifier)
            if normalised is not None and normalised not in keys:
                keys.append(normalised)
        for key in self._extract_execution_identifiers(update):
            normalised = self._normalise_identifier(key)
            if normalised is not None and normalised not in keys:
                keys.append(normalised)
        if not keys:
            return
        retry_key = f"retry:{update.adapter_id}:{keys[0]}"
        if retry_key in self._unmatched_retry_exhausted:
            return
        task = self._unmatched_retry_tasks.get(retry_key)
        if task is not None:
            if not task.done():
                return
            self._unmatched_retry_tasks.pop(retry_key, None)
        self._unmatched_retry_tasks[retry_key] = asyncio.create_task(
            self._retry_unmatched_update(
                update,
                self._unmatched_retry_attempts,
                self._unmatched_retry_delay,
                retry_key,
            )
        )

    async def _retry_unmatched_update(self, update: TradeUpdate, attempts: int, delay: float, tag: str) -> None:
        try:
            while True:
                changed = self._lifecycle_events.any_record
                try:
                    order = await self._locate_order(update)
                    if order is not None:
                        await self._apply_trade_update(order, update)
                        return
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.exception('Unmatched native update awaits a committed order change')
                await changed.wait()
        finally:
            self._unmatched_retry_tasks.pop(tag, None)

    async def _replay_cached_updates(
        self, order: OrderRecord, identifiers: Iterable[str | None]
    ) -> OrderRecord:
        pending = await self._drain_cached_updates(order.adapter_id, identifiers)
        record = order
        for cached in pending:
            record = await self._apply_trade_update(record, cached)
        return record

    async def _drain_cached_updates(
        self, adapter_id: str, identifiers: Iterable[str | None]
    ) -> list[TradeUpdate]:
        keys: list[str] = []
        for identifier in identifiers:
            normalised = self._normalise_identifier(identifier)
            if normalised is not None and normalised not in keys:
                keys.append(normalised)
        if not keys:
            return []
        async with self._pending_updates_lock:
            drained: list[TradeUpdate] = []
            for key in keys:
                drained.extend(self._pending_updates.pop(f"{adapter_id}:{key}", []))
        unique: list[TradeUpdate] = []
        seen: set[int] = set()
        for item in drained:
            marker = id(item)
            if marker in seen:
                continue
            seen.add(marker)
            unique.append(item)
        return unique

    def _maybe_schedule_market_timeout(self, order: OrderRecord) -> None:
        if order.id is None or self._market_auto_cancel_delay <= 0:
            return
        if not self._is_market_order_type(order.order_type):
            return
        terminal_statuses = {
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.INACTIVE,
        }
        if order.status in terminal_statuses:
            return
        if (order.filled_quantity or 0.0) > 0:
            return
        identifier = self._resolve_broker_identifier(order)
        if identifier is not None and order.id is not None:
            self._market_cancel_exhausted.discard(order.id)
        if order.id in self._market_cancel_exhausted:
            return
        if order.id in self._market_cancel_tasks:
            return
        self._market_cancel_tasks[order.id] = asyncio.create_task(
            self._auto_cancel_market_order(order.id),
            name=f"orders.service.market-timeout.{order.id}",
        )

    def _cancel_market_timeout(self, order_id: int | None) -> None:
        if order_id is None:
            return
        task = self._market_cancel_tasks.pop(order_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _auto_cancel_market_order(self, order_id: int) -> None:
        delay = self._market_auto_cancel_delay
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            record = await self._repository.get_by_id(order_id)
            if record is None:
                return
            if record.status in _TERMINAL_STATUSES:
                self._market_cancel_exhausted.discard(order_id)
                return
            buffered = self._buffered_order_state.get(order_id)
            if buffered is not None:
                if buffered.status in _TERMINAL_STATUSES:
                    self._market_cancel_exhausted.discard(order_id)
                    return
                if (buffered.filled_quantity or 0.0) > 0:
                    self._market_cancel_exhausted.discard(order_id)
                    return
            if (record.filled_quantity or 0.0) > 0:
                self._market_cancel_exhausted.discard(order_id)
                return
            if order_id not in self._market_cancel_sync_attempted:
                with contextlib.suppress(Exception):
                    await self.sync_with_broker(
                        lookback=timedelta(minutes=5),
                        match_window=timedelta(minutes=10),
                    )
                self._market_cancel_sync_attempted.add(order_id)
                refreshed = await self._repository.get_by_id(order_id)
                if refreshed is not None:
                    record = refreshed
            if (
                record.status in _TERMINAL_STATUSES
                or (record.filled_quantity or 0.0) > 0
            ):
                self._market_cancel_exhausted.discard(order_id)
                return
            try:
                await self.cancel_order(
                    order_id,
                    reason="market_auto_timeout",
                    wait_for_identifier=False,
                )
            except Exception:
                LOGGER.warning(
                    "Failed to auto-cancel slow market order",
                    exc_info=True,
                    extra={"orders.id": order_id},
                )
                self._market_cancel_exhausted.add(order_id)
            else:
                self._market_cancel_exhausted.discard(order_id)
                return
        finally:
            self._market_cancel_tasks.pop(order_id, None)

    def _ensure_flush_task(self) -> None:
        task = self._flush_task
        if task is not None and not task.done():
            return
        self._flush_task = asyncio.create_task(
            self._flush_order_updates_loop(),
            name="orders.service.flush-order-updates",
        )

    async def _flush_order_updates_loop(self) -> None:
        try:
            while True:
                await self._flush_event.wait()
                self._flush_event.clear()
                await self._flush_order_updates()
        except asyncio.CancelledError:
            self._flush_event.clear()
            await self._flush_order_updates()
            raise

    async def _buffer_order_update(
        self,
        order: OrderRecord,
        updates: dict[str, Any],
        event_time: datetime,
        update: TradeUpdate,
    ) -> None:
        if order.id is None:
            raise OrderNotFoundError("order is missing a primary key identifier")
        if not updates:
            return
        async with self._pending_order_updates_lock:
            bucket = self._pending_order_updates.setdefault(order.id, [])
            deferred = self._deferred_terminal_updates.pop(order.id, None)
            if deferred is not None:
                wake_task = self._deferred_terminal_flush_tasks.pop(order.id, None)
                if wake_task is not None and not wake_task.done():
                    wake_task.cancel()
                if not bucket:
                    bucket.extend(deferred.buffered)
            base_snapshot = self._snapshot_order(order) if not bucket else None
            entry = _BufferedOrderUpdate(
                order=base_snapshot,
                updates=dict(updates),
                event_time=event_time,
                trade_update=update,
            )
            bucket.append(entry)
        self._flush_event.set()
        self._ensure_flush_task()

    def _snapshot_order(self, order: OrderRecord) -> OrderRecord:
        copier = getattr(order, "model_copy", None)
        if callable(copier):
            return copier()
        return replace(order)

    def _copy_order_with_updates(
        self, order: OrderRecord, updates: Mapping[str, Any]
    ) -> OrderRecord:
        copier = getattr(order, "model_copy", None)
        payload = dict(updates)
        if callable(copier):
            return copier(update=payload)
        try:
            return replace(order, **payload)
        except TypeError:
            clone = replace(order)
            for key, value in payload.items():
                setattr(clone, key, value)
            return clone

    def _trade_update_source(self, update: TradeUpdate | None) -> str:
        if update is None:
            return ""
        message = update.message if isinstance(update.message, Mapping) else None
        source = message.get("source") if isinstance(message, Mapping) else None
        return str(source or "").strip()

    def _status_publish_signature(
        self, record: OrderRecord
    ) -> tuple[tuple[str, Any], ...]:
        payload = self._serialise_record(
            record, datetime(1970, 1, 1, tzinfo=timezone.utc)
        )
        payload.pop("timestamp", None)
        return tuple(sorted(payload.items(), key=lambda item: item[0]))

    def _has_publishable_status_change(
        self,
        *,
        previous_record: OrderRecord | None,
        current_record: OrderRecord,
    ) -> bool:
        if previous_record is None:
            return True
        return self._status_publish_signature(
            previous_record
        ) != self._status_publish_signature(current_record)

    def _has_fill_signal(
        self,
        *,
        update: TradeUpdate | None,
        merged_updates: Mapping[str, Any] | None = None,
        order: OrderRecord | None = None,
    ) -> bool:
        candidates: list[float | None] = []
        if merged_updates is not None:
            candidates.extend(
                [
                    self._safe_float(merged_updates.get("filled_quantity")),
                    self._safe_float(merged_updates.get("remaining_quantity")),
                ]
            )
        if update is not None:
            candidates.extend(
                [
                    self._safe_float(update.filled),
                    self._safe_float(update.last_fill_quantity),
                ]
            )
            message = update.message if isinstance(update.message, Mapping) else None
            if isinstance(message, Mapping):
                if isinstance(message.get("fill"), Mapping) or isinstance(
                    message.get("execution"), Mapping
                ):
                    return True
        if order is not None:
            candidates.append(self._safe_float(order.filled_quantity))
        for value in candidates:
            if value is None:
                continue
            if value > 1e-9:
                return True
        return False

    def _status_priority(self, status: OrderStatus | None) -> int:
        priorities = {
            OrderStatus.UNKNOWN: 0,
            OrderStatus.PENDING_SUBMIT: 10,
            OrderStatus.PRESUBMITTED: 20,
            OrderStatus.SUBMITTED: 30,
            OrderStatus.INACTIVE: 40,
            OrderStatus.API_CANCELLED: 45,
            OrderStatus.CANCELLED: 50,
            OrderStatus.REJECTED: 60,
            OrderStatus.FILLED: 100,
        }
        return priorities.get(status, 0)

    def _confirms_working_ibkr_order(self, order: OrderRecord, update: TradeUpdate) -> bool:
        remaining = self._safe_float(update.remaining)
        return bool(
            order.adapter_id in _IBKR_ADAPTER_IDS
            and update.adapter_id == order.adapter_id
            and order.adapter_order_id
            and self._normalise_identifier(update.adapter_order_id) == order.adapter_order_id
            and order.adapter_order_ref
            and self._extract_perm_identifier(update) == order.adapter_order_ref
            and not order.rejection_reason and not update.rejection_reason
            and self._coerce_status(update.status) in {OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED}
            and self._trade_update_source(update) in {"orderStatusEvent", "trade.orderStatusEvent", "poll.open_orders"}
            and remaining is not None and remaining > 0
        )

    async def _read_ibkr_open_orders_for_inactive_check(self) -> list[TradeUpdate]:
        try:
            async with asyncio.timeout(3):
                client = await self._ensure_ib_client()
                return await client.request_open_orders()
        except Exception as exc:
            LOGGER.warning("Could not verify IBKR Inactive update against open orders: %s", type(exc).__name__)
            return []

    def _merge_status_values(self, current: Any, incoming: Any) -> Any:
        current_status = self._coerce_status(current) if current is not None else None
        incoming_status = (
            self._coerce_status(incoming) if incoming is not None else None
        )
        if incoming_status is None:
            return current
        if current_status is None:
            return incoming_status
        if (
            current_status is OrderStatus.FILLED
            or incoming_status is OrderStatus.FILLED
        ):
            return OrderStatus.FILLED
        if self._is_terminal_order_status(
            current_status
        ) and not self._is_terminal_order_status(incoming_status):
            return current_status
        if self._is_terminal_order_status(
            incoming_status
        ) and not self._is_terminal_order_status(current_status):
            return incoming_status
        if self._status_priority(incoming_status) >= self._status_priority(
            current_status
        ):
            return incoming_status
        return current_status

    def _transient_terminal_status_grace_window(
        self,
        *,
        order: OrderRecord,
        candidate: OrderStatus | None,
    ) -> timedelta:
        if (
            candidate
            in {
                OrderStatus.INACTIVE,
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
            }
            and self._is_market_order_type(order.order_type)
        ):
            return self._transient_market_terminal_status_grace
        return self._transient_terminal_status_grace

    def _should_defer_terminal_status(
        self,
        *,
        order: OrderRecord,
        merged_updates: Mapping[str, Any],
        latest_update: TradeUpdate | None,
        latest_event_time: datetime,
    ) -> bool:
        candidate = self._coerce_status(merged_updates.get("status"))
        if candidate not in {
            OrderStatus.INACTIVE,
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
        }:
            return False
        if self._has_fill_signal(
            update=latest_update, merged_updates=merged_updates, order=order
        ):
            return False
        rejection_reason = merged_updates.get("rejection_reason")
        if rejection_reason not in (None, ""):
            return False
        source = self._trade_update_source(latest_update)
        if (
            latest_update is not None
            and source not in _TRANSIENT_TERMINAL_STATUS_SOURCES
        ):
            return False
        if self._is_terminal_order_status(order.status):
            return False
        grace_window = self._transient_terminal_status_grace_window(
            order=order,
            candidate=candidate,
        )
        return datetime.now(timezone.utc) < (latest_event_time + grace_window)

    def _should_drop_unconfirmed_empty_inactive(
        self,
        *,
        order: OrderRecord,
        merged_updates: Mapping[str, Any],
        latest_update: TradeUpdate | None,
    ) -> bool:
        if not self._is_market_order_type(order.order_type):
            return False
        if (
            self._coerce_status(merged_updates.get("status"))
            is not OrderStatus.INACTIVE
        ):
            return False
        existing_empty_inactive_submission_ack = (
            latest_update is None
            and order.status is OrderStatus.INACTIVE
            and order.rejection_reason in (None, "")
            and not self._has_fill_signal(update=None, order=order)
            and not self._has_commission_evidence(
                order=order,
                merged_updates=merged_updates,
            )
        )
        if (
            self._is_terminal_order_status(order.status)
            and not existing_empty_inactive_submission_ack
        ):
            return False
        if merged_updates.get("rejection_reason") not in (None, ""):
            return False
        source = self._trade_update_source(latest_update)
        if (
            latest_update is not None
            and source not in _TRANSIENT_TERMINAL_STATUS_SOURCES
        ):
            return False
        if self._has_fill_signal(
            update=latest_update, merged_updates=merged_updates, order=order
        ):
            return False
        filled_value = self._safe_float(merged_updates.get("filled_quantity"))
        if filled_value is not None and filled_value > 1e-9:
            return False
        avg_value = self._safe_float(merged_updates.get("avg_fill_price"))
        if avg_value is not None and abs(avg_value) > 1e-9:
            return False
        return True

    def _drop_unconfirmed_empty_inactive_update_fields(
        self,
        order: OrderRecord,
        updates: dict[str, Any],
        *,
        latest_update: TradeUpdate | None,
    ) -> None:
        if not self._should_drop_unconfirmed_empty_inactive(
            order=order,
            merged_updates=updates,
            latest_update=latest_update,
        ):
            return
        updates["status"] = OrderStatus.SUBMITTED
        for key in (
            "filled_quantity",
            "remaining_quantity",
            "avg_fill_price",
            "fill_price",
        ):
            updates.pop(key, None)

    def _schedule_deferred_terminal_flush(
        self, order_id: int, ready_at: datetime
    ) -> None:
        existing = self._deferred_terminal_flush_tasks.pop(order_id, None)
        if existing is not None and not existing.done():
            existing.cancel()

        async def _wake() -> None:
            try:
                delay = max(
                    (ready_at - datetime.now(timezone.utc)).total_seconds(), 0.0
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                self._flush_event.set()
                self._ensure_flush_task()
            except asyncio.CancelledError:
                raise
            finally:
                self._deferred_terminal_flush_tasks.pop(order_id, None)

        self._deferred_terminal_flush_tasks[order_id] = asyncio.create_task(
            _wake(),
            name=f"orders.service.deferred-terminal-flush.{order_id}",
        )

    async def _pull_newly_buffered_updates_for_flush(
        self,
        order_id: int,
        buffered: list[_BufferedOrderUpdate],
    ) -> list[_BufferedOrderUpdate]:
        while True:
            async with self._pending_order_updates_lock:
                extra = self._pending_order_updates.pop(order_id, None)
            if not extra:
                return buffered
            buffered.extend(extra)

    def _merge_buffered_updates(
        self, current: dict[str, Any], incoming: Mapping[str, Any]
    ) -> None:
        zero_allowed = {
            "filled_quantity",
            "remaining_quantity",
            "status",
            "executed_at",
        }
        tolerance = 1e-9
        for key, value in incoming.items():
            if key == "status":
                current[key] = self._merge_status_values(current.get(key), value)
                continue
            existing = current.get(key)
            if value is None:
                if existing is None:
                    current[key] = None
                continue
            if (
                key not in zero_allowed
                and isinstance(value, (int, float))
                and existing is not None
            ):
                try:
                    candidate_float = float(value)
                    existing_float = float(existing)
                except (TypeError, ValueError):
                    candidate_float = None
                    existing_float = None
                if (
                    candidate_float is not None
                    and existing_float is not None
                    and abs(existing_float) > tolerance
                    and abs(candidate_float) <= tolerance
                ):
                    continue
            current[key] = value

    @staticmethod
    def _is_duplicate_adapter_order_id_error(exc: Exception) -> bool:
        origin = getattr(exc, "orig", None) or exc
        message = str(origin).lower()
        if "uq_orders_adapter_order_id" in message:
            return True
        return "adapter_order_id" in message and (
            "duplicate" in message or "unique" in message
        )

    async def _flush_order_updates(self) -> None:
        self._flush_event.clear()
        async with self._pending_order_updates_lock:
            pending = self._pending_order_updates
            if not pending:
                due_now = {
                    order_id: deferred
                    for order_id, deferred in list(
                        self._deferred_terminal_updates.items()
                    )
                    if deferred.ready_at <= datetime.now(timezone.utc)
                }
                if not due_now:
                    return
                pending = {
                    order_id: deferred.buffered
                    for order_id, deferred in due_now.items()
                }
                for order_id in due_now:
                    self._deferred_terminal_updates.pop(order_id, None)
                    wake_task = self._deferred_terminal_flush_tasks.pop(order_id, None)
                    if wake_task is not None and not wake_task.done():
                        wake_task.cancel()
            else:
                due_now = {}
            if not pending:
                return
            self._pending_order_updates = {}

        open_ibkr_orders: list[TradeUpdate] | None = None
        for order_id, buffered in pending.items():
            if not buffered:
                continue
            while True:
                buffered = await self._pull_newly_buffered_updates_for_flush(
                    order_id, buffered
                )
                base_order = next(
                    (item.order for item in buffered if item.order is not None), None
                )
                if base_order is None:
                    base_order = await self._repository.get_by_id(order_id)
                    if base_order is None:
                        break

                merged: dict[str, Any] = {}
                latest_event_time = buffered[0].event_time
                latest_update = buffered[0].trade_update
                latest_status_time = None
                recovered_working_order = None
                inactive_item = None
                for item in buffered:
                    if item.event_time >= latest_event_time:
                        latest_event_time = item.event_time
                        latest_update = item.trade_update
                    if "status" in item.updates:
                        status_order = item.order or base_order
                        if item.updates["status"] is OrderStatus.INACTIVE and (
                            inactive_item is None or item.event_time >= inactive_item.event_time
                        ):
                            inactive_item = item
                        was_inactive = merged.get("status") is OrderStatus.INACTIVE
                        if ((was_inactive or status_order.status is OrderStatus.INACTIVE)
                                and item.updates["status"] in {OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED}
                                and not merged.get("rejection_reason")
                                and (latest_status_time is None or item.event_time >= latest_status_time)
                                and self._confirms_working_ibkr_order(status_order, item.trade_update)):
                            if was_inactive:
                                merged.pop("status")
                            recovered_working_order = status_order
                        latest_status_time = max(latest_status_time or item.event_time, item.event_time)
                    self._merge_buffered_updates(merged, item.updates)

                if not merged:
                    break

                extra_buffered = await self._pull_newly_buffered_updates_for_flush(
                    order_id, []
                )
                if extra_buffered:
                    buffered.extend(extra_buffered)
                    continue

                defer_status = self._should_defer_terminal_status(
                    order=base_order,
                    merged_updates=merged,
                    latest_update=latest_update,
                    latest_event_time=latest_event_time,
                )
                if (
                    not defer_status and merged.get("status") is OrderStatus.INACTIVE
                    and base_order.adapter_id in _IBKR_ADAPTER_IDS
                    and base_order.order_type == OrderType.LIMIT
                    and base_order.status in {OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED, OrderStatus.INACTIVE}
                    and not base_order.rejection_reason and not merged.get("rejection_reason")
                    and inactive_item is not None
                    and self._trade_update_source(inactive_item.trade_update) != "poll.open_orders"
                ):
                    recovery_order = base_order
                    if not base_order.adapter_order_id or not base_order.adapter_order_ref:
                        persisted = await self._repository.get_by_id(order_id)
                        if persisted is not None and (
                            not base_order.adapter_order_id
                            or persisted.adapter_order_id == base_order.adapter_order_id
                        ) and (
                            not base_order.adapter_order_ref
                            or persisted.adapter_order_ref == base_order.adapter_order_ref
                        ):
                            recovery_order = persisted
                    if not recovery_order.adapter_order_id or not recovery_order.adapter_order_ref:
                        break
                    if open_ibkr_orders is None:
                        open_ibkr_orders = await self._read_ibkr_open_orders_for_inactive_check()
                        # A fill or cancellation may have arrived during the broker read.
                        extra_buffered = await self._pull_newly_buffered_updates_for_flush(order_id, [])
                        if extra_buffered:
                            buffered.extend(extra_buffered)
                            continue
                    for snapshot in open_ibkr_orders:
                        observed_at = self._ensure_aware_datetime(snapshot.event_time)
                        if (
                            observed_at is not None and observed_at >= inactive_item.event_time
                            and self._confirms_working_ibkr_order(recovery_order, snapshot)
                        ):
                            merged["status"] = self._coerce_status(snapshot.status)
                            merged["remaining_quantity"] = snapshot.remaining
                            recovered_working_order = recovery_order
                            latest_event_time, latest_update = observed_at, snapshot
                            LOGGER.info(
                                "IBKR open orders confirmed order %s is working after %s reported %s",
                                order_id, self._trade_update_source(inactive_item.trade_update),
                                inactive_item.trade_update.status,
                            )
                            break
                break

            if not merged:
                continue

            if defer_status:
                ready_at = (
                    latest_event_time
                    + self._transient_terminal_status_grace_window(
                        order=base_order,
                        candidate=self._coerce_status(merged.get("status")),
                    )
                )
                self._deferred_terminal_updates[order_id] = _DeferredTerminalUpdate(
                    order=self._snapshot_order(base_order),
                    buffered=buffered,
                    ready_at=ready_at,
                )
                self._schedule_deferred_terminal_flush(order_id, ready_at)
                continue

            if self._should_drop_unconfirmed_empty_inactive(
                order=base_order,
                merged_updates=merged,
                latest_update=latest_update,
            ):
                LOGGER.warning(
                    "Dropping unconfirmed empty Inactive update for market order %s",
                    order_id,
                    extra={
                        "orders.id": order_id,
                        "orders.adapter_order_id": base_order.adapter_order_id,
                    },
                )
                for key in (
                    "status",
                    "filled_quantity",
                    "remaining_quantity",
                    "avg_fill_price",
                ):
                    merged.pop(key, None)
                if not merged:
                    continue

            previous_filled = base_order.filled_quantity or 0.0
            status_before = base_order.status
            recovery_guard = {}
            if recovered_working_order is not None and merged.get("status") in {
                OrderStatus.SUBMITTED, OrderStatus.PRESUBMITTED,
            }:
                recovery_guard["working_recovery_identity"] = (
                    recovered_working_order.adapter_id, recovered_working_order.adapter_order_id,
                    recovered_working_order.adapter_order_ref,
                )
            try:
                updated = await self._repository.update_fields(order_id, merged, **recovery_guard)
            except Exception as exc:
                retried = False
                if "adapter_order_id" in merged and self._is_duplicate_adapter_order_id_error(
                    exc
                ):
                    retry_payload = dict(merged)
                    retry_payload.pop("adapter_order_id", None)
                    if retry_payload:
                        try:
                            updated = await self._repository.update_fields(
                                order_id, retry_payload, **recovery_guard
                            )
                            retried = True
                            LOGGER.warning(
                                "Dropped conflicting adapter_order_id during flush for order %s",
                                order_id,
                                extra={"orders.adapter_order_id": merged.get("adapter_order_id")},
                            )
                        except Exception:
                            retried = False
                if not retried:
                    LOGGER.exception(
                        "Failed to flush buffered trade updates for order %s", order_id
                    )
                    async with self._pending_order_updates_lock:
                        bucket = self._pending_order_updates.setdefault(order_id, [])
                        bucket[:0] = buffered
                    self._flush_event.set()
                    continue
            if updated is None:
                LOGGER.error(
                    "Failed to update order %s during buffered flush; repository returned None",
                    order_id,
                )
                continue

            self._buffered_order_state.pop(order_id, None)

            if updated.status is OrderStatus.FILLED:
                await self._refresh_trade_attribution_for_order(updated)
                refreshed = await self._repository.get_by_id(order_id)
                if refreshed is None:
                    raise OrderExecutionError(
                        f"Unable to reload filled order {order_id} after accounting"
                    )
                updated = refreshed

            status_after = updated.status
            status_changed = status_after != status_before
            if (
                status_after is OrderStatus.INACTIVE and merged.get("status") is OrderStatus.INACTIVE
                and inactive_item is not None and not updated.rejection_reason
            ):
                callback = inactive_item.trade_update
                LOGGER.warning(
                    "Order %s persisted as Inactive without a rejection reason | broker_order_id=%s "
                    "perm_id=%s source=%s event_time=%s reported_status=%s filled=%s remaining=%s",
                    order_id, updated.adapter_order_id, updated.adapter_order_ref,
                    self._trade_update_source(callback), inactive_item.event_time.isoformat(),
                    callback.status, callback.filled, callback.remaining,
                )

            await self._maybe_publish_status(
                updated,
                latest_event_time,
                status_changed,
                latest_update,
                previous_record=base_order,
            )

            current_filled = updated.filled_quantity or 0.0
            fill_delta = max(current_filled - previous_filled, 0.0)
            if fill_delta > 0:
                await self._maybe_publish_fill(
                    updated,
                    latest_event_time,
                    fill_delta,
                    latest_update,
                )
                self._cancel_market_timeout(order_id)
                self._market_cancel_exhausted.discard(order_id)

            if updated.status in {
                OrderStatus.FILLED,
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
                OrderStatus.REJECTED,
                OrderStatus.INACTIVE,
            }:
                self._clear_fill_markers(order_id)
                self._cancel_market_timeout(order_id)
                self._market_cancel_exhausted.discard(order_id)
            else:
                self._maybe_schedule_market_timeout(updated)

    async def _reconcile_market_timeouts_on_startup(self) -> None:
        try:
            try:
                await self.sync_with_broker(
                    lookback=timedelta(minutes=5), match_window=timedelta(minutes=10)
                )
            except Exception:
                pass
            open_orders = await self._repository.list_open_orders()
        except Exception:
            return
        now = datetime.now(timezone.utc)
        for record in open_orders:
            if not self._is_market_order_type(record.order_type):
                continue
            if (record.filled_quantity or 0.0) > 0:
                continue
            if record.status in {
                OrderStatus.FILLED,
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
                OrderStatus.REJECTED,
                OrderStatus.INACTIVE,
            }:
                continue
            ts = record.order_timestamp or now
            elapsed = (now - ts).total_seconds()
            if elapsed >= self._market_auto_cancel_delay and record.id is not None:
                identifier = self._resolve_broker_identifier(record)
                if identifier is None:
                    self._maybe_schedule_market_timeout(record)
                else:
                    try:
                        await self.cancel_order(
                            record.id,
                            reason="market_auto_timeout",
                            wait_for_identifier=False,
                        )
                    except Exception:
                        pass
            else:
                self._maybe_schedule_market_timeout(record)

    async def _apply_trade_update(
        self, order: OrderRecord, update: TradeUpdate
    ) -> OrderRecord:
        if _option_trade_update(update) or not self._matches_managed_stop_update(order, update):
            return order
        _require_legacy_order(order)
        # Aggregated snapshots below may mutate `order` before buffering. Keep
        # the true pre-callback state for change detection and fill deltas.
        previous_record = self._snapshot_order(order)
        updates: dict[str, Any] = {}
        # Passive ledger attribution comes from the native lifecycle callback,
        # never a pre-submission account lookup or a trading prerequisite.
        if not order.account:
            match_context = self._extract_trade_match_context(update)
            native_account = match_context.account if match_context is not None else None
            if native_account:
                updates['account'] = native_account
                order.account = native_account
        incoming_metadata = validate_adapter_metadata(update.adapter_metadata)
        incoming_extensions = incoming_metadata.get("extensions")
        early_readback = self._ib_early_readback(incoming_metadata) if update.adapter_id in _IBKR_ADAPTER_IDS else {}
        if incoming_extensions or early_readback:
            current_metadata = validate_adapter_metadata(order.adapter_metadata)
            merged_metadata = dict(current_metadata)
            if incoming_extensions:
                merged_metadata["extensions"] = {
                    **current_metadata.get("extensions", {}), **incoming_extensions,
                }
            if early_readback:
                merged_metadata["native"] = {
                    **current_metadata.get("native", {}), **early_readback,
                }
            merged_metadata = validate_adapter_metadata(merged_metadata)
            if merged_metadata != current_metadata:
                updates["adapter_metadata"] = merged_metadata
                order.adapter_metadata = merged_metadata
        trade_metric_fields = {"commission", "pnl", "realized_pnl", "unrealized_pnl"}
        trade_metrics_applied = False
        metrics_only = bool(getattr(update, "metrics_only", False))
        if not metrics_only:
            new_status = self._coerce_status(update.status)
            empty_inactive_update = self._is_unconfirmed_empty_inactive_update(
                order, update
            )
            if new_status is not None:
                if new_status is OrderStatus.PENDING_SUBMIT:
                    new_status = OrderStatus.SUBMITTED
                if empty_inactive_update and new_status is OrderStatus.INACTIVE:
                    LOGGER.info(
                        "Ignoring empty Inactive trade update for market order %s",
                        order.id,
                        extra={
                            "orders.id": order.id,
                            "orders.adapter_order_id": order.adapter_order_id,
                            "orders.update_adapter_order_id": update.adapter_order_id,
                        },
                    )
                    new_status = None
                if (
                    order.status is OrderStatus.FILLED
                    and new_status is OrderStatus.INACTIVE
                ):
                    new_status = None
                terminal_statuses = {
                    OrderStatus.FILLED,
                    OrderStatus.CANCELLED,
                    OrderStatus.API_CANCELLED,
                    OrderStatus.REJECTED,
                    OrderStatus.INACTIVE,
                }
                effectively_terminal = order.status in terminal_statuses or (
                    _is_auto_inactive_zombie_reason(order.rejection_reason)
                    and order.status is OrderStatus.SUBMITTED
                )
                recovered_inactive = (order.status is OrderStatus.INACTIVE
                                      and self._confirms_working_ibkr_order(order, update))
                if effectively_terminal and new_status not in terminal_statuses and not recovered_inactive:
                    new_status = None
                if new_status is not None:
                    updates["status"] = new_status

        arrival_time = datetime.now(timezone.utc)

        event_time_raw = update.event_time or arrival_time
        if event_time_raw.tzinfo is None:
            event_time = event_time_raw.replace(tzinfo=timezone.utc)
        else:
            event_time = event_time_raw.astimezone(timezone.utc)
        perm_identifier = self._extract_perm_identifier(update)
        incoming_ib = self._normalise_identifier(update.adapter_order_id)
        current_ib = self._normalise_identifier(order.adapter_order_id)
        if incoming_ib and incoming_ib != current_ib:
            existing_order = await self._repository.get_by_adapter_order_id(
                update.adapter_id, incoming_ib
            )
            if existing_order is None or existing_order.id == order.id:
                updates["adapter_order_id"] = incoming_ib
            elif (not metrics_only and current_ib is None and is_managed_stop(order)
                  and confirms_ibkr_future_stop_identity(order, update, incoming_ib)):
                if await self._repository.restore_managed_stop_order_id(order, existing_order, incoming_ib):
                    order = replace(order, adapter_order_id=incoming_ib, broker_order_id=incoming_ib)
                    LOGGER.info(
                        "Restored native order ID %s for managed stop %s from rejected order %s",
                        incoming_ib, order.id, existing_order.id,
                    )
            else:
                can_reassign = await self._can_reassign_adapter_order_id(
                    existing=existing_order,
                    target=order,
                    identifier=incoming_ib,
                )
                reuse_reason: str | None = None
                if not can_reassign:
                    reuse_reason = self._reuse_reassignment_reason(
                        existing=existing_order,
                        target=order,
                        identifier=incoming_ib,
                        target_perm_id=perm_identifier,
                    )
                    can_reassign = reuse_reason is not None
                if can_reassign and existing_order.id is not None:
                    if reuse_reason:
                        LOGGER.info(
                            "Allowing adapter_order_id reuse during update (adapter_order_id=%s from=%s to=%s reason=%s)",
                            incoming_ib,
                            existing_order.id,
                            order.id,
                            reuse_reason,
                        )
                    try:
                        await self._repository.update_fields(
                            existing_order.id, {"adapter_order_id": None}
                        )
                    except Exception:
                        LOGGER.exception(
                            "Failed to release conflicting adapter_order_id %s from order %s during update",
                            incoming_ib,
                            existing_order.id,
                            extra={
                                "orders.adapter_order_id": incoming_ib,
                                "orders.existing_order_id": existing_order.id,
                                "orders.current_order_id": order.id,
                            },
                        )
                    else:
                        LOGGER.info(
                            "Reassigned adapter_order_id %s from order %s to order %s",
                            incoming_ib,
                            existing_order.id,
                            order.id,
                            extra={
                                "orders.adapter_order_id": incoming_ib,
                                "orders.reassigned_from": existing_order.id,
                                "orders.reassigned_to": order.id,
                            },
                        )
                        updates["adapter_order_id"] = incoming_ib
                else:
                    LOGGER.warning(
                        "Skipped adapter_order_id reassignment during update (adapter_order_id=%s from=%s to=%s)",
                        incoming_ib,
                        existing_order.id,
                        order.id,
                        extra={
                            "orders.adapter_order_id": incoming_ib,
                            "orders.reassigned_from": existing_order.id,
                            "orders.reassigned_to": order.id,
                        },
                    )

        message = update.message if isinstance(update.message, Mapping) else None
        contract = message.get("contract") if isinstance(message, Mapping) else None
        if isinstance(contract, Mapping):
            exchange_value = contract.get("exchange")
            if (
                isinstance(exchange_value, str)
                and exchange_value.strip()
                and not order.exchange
            ):
                updates["exchange"] = exchange_value.strip().upper()
            primary_exchange_value = contract.get("primaryExchange") or contract.get(
                "primary_exchange"
            )
            if (
                isinstance(primary_exchange_value, str)
                and primary_exchange_value.strip()
                and not order.primary_exchange
            ):
                updates["primary_exchange"] = primary_exchange_value.strip().upper()
            local_symbol_value = contract.get("localSymbol") or contract.get(
                "local_symbol"
            )
            if (
                isinstance(local_symbol_value, str)
                and local_symbol_value.strip()
                and not order.local_symbol
            ):
                updates["local_symbol"] = local_symbol_value.strip()
            trading_class_value = contract.get("tradingClass") or contract.get(
                "trading_class"
            )
            if (
                isinstance(trading_class_value, str)
                and trading_class_value.strip()
                and not order.trading_class
            ):
                updates["trading_class"] = trading_class_value.strip()
            last_trade_date_value = (
                contract.get("lastTradeDateOrContractMonth")
                or contract.get("last_trade_date")
                or contract.get("lastTradeDate")
            )
            if (
                isinstance(last_trade_date_value, str)
                and last_trade_date_value.strip()
                and not order.last_trade_date
            ):
                updates["last_trade_date"] = last_trade_date_value.strip()
            if not order.contract_fingerprint:
                con_id_value = self._safe_int(
                    contract.get("conId") or contract.get("con_id")
                )
                if con_id_value is not None:
                    updates["contract_fingerprint"] = f"conid:{con_id_value}"
                elif isinstance(local_symbol_value, str) and local_symbol_value.strip():
                    updates[
                        "contract_fingerprint"
                    ] = f"local:{local_symbol_value.strip().upper()}"

        order_pk = order.id
        last_marker = (
            self._last_trade_event.get(order_pk) if order_pk is not None else None
        )
        out_of_order = False
        if order_pk is not None:
            if last_marker is not None and arrival_time < last_marker:
                out_of_order = True
            else:
                self._last_trade_event[order_pk] = arrival_time

        def _coerce_float(value: Any) -> float | None:
            try:
                return float(value)
            except (TypeError, ValueError):
                return None

        def _has_commission_details(message: Mapping[str, Any] | None) -> bool:
            if not isinstance(message, Mapping):
                return False
            containers: list[Any] = [
                message.get("commissionReport"),
                message.get("status"),
                message.get("execution"),
            ]
            fill_section = message.get("fill")
            if isinstance(fill_section, Mapping):
                containers.append(fill_section.get("commissionReport"))
            for container in containers:
                if not isinstance(container, Mapping):
                    continue
                value = container.get("commission")
                if value is None:
                    continue
                if isinstance(value, str) and not value.strip():
                    continue
                return True
            return False

        def _extract_commission_value(
            message: Mapping[str, Any] | None
        ) -> float | None:
            """Fallback extractor for commission when top-level field is missing.

            Searches common IB payload sections for a usable commission value.
            """
            if not isinstance(message, Mapping):
                return None
            candidates: list[Any] = []
            # Prefer fill-level commission report first
            fill_section = message.get("fill")
            if isinstance(fill_section, Mapping):
                candidates.append(fill_section.get("commissionReport"))
            # Then top-level commission report
            candidates.append(message.get("commissionReport"))
            # Some backends may embed commission on status/execution
            candidates.append(message.get("status"))
            candidates.append(message.get("execution"))

            for container in candidates:
                if not isinstance(container, Mapping):
                    continue
                raw = container.get("commission")
                if raw is None:
                    continue
                if isinstance(raw, str) and not raw.strip():
                    continue
                value = self._extract_numeric_value(raw)
                if value is not None:
                    return value
            return None

        def _has_pnl_details(message: Mapping[str, Any] | None) -> bool:
            if not isinstance(message, Mapping):
                return False
            containers: list[Any] = [
                message.get("commissionReport"),
                message.get("execution"),
            ]
            fill_section = message.get("fill")
            if isinstance(fill_section, Mapping):
                containers.append(fill_section.get("commissionReport"))
            for container in containers:
                if not isinstance(container, Mapping):
                    continue
                for key in (
                    "realizedPNL",
                    "unrealizedPNL",
                    "mktRealizedPNL",
                    "mktUnrealizedPNL",
                    "realized",
                    "unrealized",
                ):
                    value = container.get(key)
                    if value is None:
                        continue
                    try:
                        if abs(float(value)) > 1e-9:
                            return True
                    except (TypeError, ValueError):
                        continue
            return False

        def _extract_pnl_value(
            message: Mapping[str, Any] | None, component: str
        ) -> float | None:
            if not isinstance(message, Mapping):
                return None
            containers: list[Any] = []
            fill_section = message.get("fill")
            if isinstance(fill_section, Mapping):
                containers.append(fill_section.get("commissionReport"))
            containers.append(message.get("commissionReport"))
            containers.append(message.get("status"))
            containers.append(message.get("execution"))
            if component == "realized":
                keys = ("realizedPNL", "mktRealizedPNL", "realized", "realizedPnl")
            else:
                keys = (
                    "unrealizedPNL",
                    "mktUnrealizedPNL",
                    "unrealized",
                    "unrealizedPnl",
                )
            for container in containers:
                if not isinstance(container, Mapping):
                    continue
                for key in keys:
                    raw = container.get(key)
                    if raw is None:
                        continue
                    if isinstance(raw, str) and not raw.strip():
                        continue
                    value = self._extract_numeric_value(raw)
                    if value is not None:
                        return value
            return None

        message_mapping = (
            update.message if isinstance(update.message, Mapping) else None
        )
        fill_level_update = False
        if message_mapping is not None:
            fill_section = message_mapping.get("fill")
            if isinstance(fill_section, Mapping):
                fill_level_update = True
        if update.last_fill_quantity is not None:
            fill_level_update = True
        if metrics_only:
            fill_level_update = False

        fill_recorded = False
        fill_tracked = False
        fill_belongs_to_other_order = False
        prior_filled_total = self._safe_float(order.filled_quantity)
        order_total_quantity = self._safe_float(order.quantity)
        tolerance = 1e-9
        parent_had_prior_fill = bool(
            prior_filled_total is not None
            and prior_filled_total > tolerance
            and (
                order_total_quantity is None
                or prior_filled_total < (order_total_quantity - tolerance)
            )
        )
        last_fill_time: datetime | None = None
        aggregated_metrics: dict[str, Any] | None = None
        aggregated_metric_fields: set[str] = set()
        if fill_level_update and order_pk is not None and not metrics_only:
            try:
                (
                    fill_recorded,
                    last_fill_time,
                    fill_tracked,
                    fill_belongs_to_other_order,
                ) = await self._record_order_fill(
                    order,
                    update,
                    parent_had_prior_fill=parent_had_prior_fill,
                )
            except Exception:
                LOGGER.exception(
                    "Failed to record execution fill",
                    extra={"orders.id": order_pk, "adapter_order_id": order.adapter_order_id},
                )
            if fill_belongs_to_other_order:
                return order
            try:
                aggregated_metrics = await self._repository.aggregate_fill_metrics(
                    order_pk
                )
            except Exception:  # pragma: no cover - defensive logging
                aggregated_metrics = None
                LOGGER.warning(
                    "Failed to aggregate fills for order",
                    extra={"orders.id": order_pk, "adapter_order_id": order.adapter_order_id},
                )
        elif order_pk is not None:
            try:
                (
                    persisted_fill_matched,
                    last_fill_time,
                ) = await self._backfill_existing_fill_metrics_from_update(
                    order,
                    update,
                )
            except Exception:
                persisted_fill_matched = False
                LOGGER.exception(
                    "Failed to backfill existing fill metrics",
                    extra={"orders.id": order_pk, "adapter_order_id": order.adapter_order_id},
                )
            if persisted_fill_matched:
                fill_tracked = True
                try:
                    aggregated_metrics = await self._repository.aggregate_fill_metrics(
                        order_pk
                    )
                except Exception:  # pragma: no cover - defensive logging
                    aggregated_metrics = None
                    LOGGER.warning(
                        "Failed to aggregate fills for order after fill metric backfill",
                        extra={"orders.id": order_pk, "adapter_order_id": order.adapter_order_id},
                    )

        empty_inactive_update = (
            self._is_unconfirmed_empty_inactive_update(order, update)
            if not metrics_only
            else False
        )
        if (
            empty_inactive_update
            and aggregated_metrics is None
            and order_pk is not None
        ):
            try:
                aggregated_metrics = await self._repository.aggregate_fill_metrics(
                    order_pk
                )
            except Exception:  # pragma: no cover - defensive logging
                aggregated_metrics = None
                LOGGER.warning(
                    "Failed to aggregate fills for empty Inactive recovery",
                    extra={"orders.id": order_pk, "adapter_order_id": order.adapter_order_id},
                )

        if aggregated_metrics and not metrics_only:
            pending_status_hint = self._infer_trade_metric_status(
                order,
                updates,
                aggregated_metrics,
                update,
            )
            allow_trade_metrics_initial = self._allow_trade_metric_updates(
                order, pending_status_hint
            )
            metric_updates, last_fill_time = self._build_fill_metric_updates(
                order,
                aggregated_metrics,
                last_fill_time=last_fill_time,
                allow_trade_metrics=allow_trade_metrics_initial,
            )
            updates.update(metric_updates)
            # Authority comes from persisted fills, not from whether the value
            # differed from the order snapshot. An equal aggregate still blocks
            # fallback addition of the same execution's callback.
            if allow_trade_metrics_initial:
                aggregate_commission = self._normalise_commission_value(
                    aggregated_metrics.get("costs_total"),
                    allow_zero=bool(aggregated_metrics.get("commission_authoritative_zero")),
                )
                if aggregate_commission is not None:
                    aggregated_metric_fields.add("commission")
                aggregate_realized = self._safe_float(aggregated_metrics.get("realized_pnl"))
                if (
                    self._allow_order_pnl_metric_updates(order)
                    and aggregate_realized is not None
                    and (abs(aggregate_realized) > 1e-9
                         or aggregated_metrics.get("realized_authoritative_zero") is True)
                ):
                    aggregated_metric_fields.update({"realized_pnl", "pnl"})
            if any(field in metric_updates for field in trade_metric_fields):
                trade_metrics_applied = True
            if metric_updates and order.id is not None:
                await self._persist_metric_snapshot(order.id, metric_updates)
                for key, value in metric_updates.items():
                    try:
                        setattr(order, key, value)
                    except AttributeError:
                        continue

        def _derive_fallback_fill_marker() -> str | None:
            """Attempt to create a deterministic marker when broker data lacks one."""

            epsilon = 1e-9
            event_dt = update.event_time
            if event_dt is not None:
                if event_dt.tzinfo is None:
                    event_dt = event_dt.replace(tzinfo=timezone.utc)
                else:
                    event_dt = event_dt.astimezone(timezone.utc)

            qty = _coerce_float(update.last_fill_quantity)
            if event_dt is not None and qty is not None and abs(qty) > epsilon:
                price_val: float | None = None
                if update.last_fill_price is not None:
                    price_val = _coerce_float(update.last_fill_price)
                if price_val is None and update.avg_fill_price is not None:
                    price_val = _coerce_float(update.avg_fill_price)

                filled_total = (
                    _coerce_float(update.filled) if update.filled is not None else None
                )

                parts = [
                    f"time:{event_dt.isoformat()}",
                    f"qty:{qty:.10g}",
                ]
                if price_val is not None:
                    parts.append(f"price:{price_val:.10g}")
                if filled_total is not None:
                    parts.append(f"filled:{filled_total:.10g}")
                return "|".join(parts)

            commission_map: Mapping[str, Any] | None = None
            if isinstance(message_mapping, Mapping):
                fill_section = message_mapping.get("fill")
                if isinstance(fill_section, Mapping):
                    candidate = fill_section.get("commissionReport")
                    if isinstance(candidate, Mapping):
                        commission_map = candidate
                if commission_map is None:
                    candidate = message_mapping.get("commissionReport")
                    if isinstance(candidate, Mapping):
                        commission_map = candidate

            if commission_map is not None:
                metric_parts: list[str] = []
                for key in (
                    "commission",
                    "realizedPNL",
                    "unrealizedPNL",
                    "mktRealizedPNL",
                    "mktUnrealizedPNL",
                ):
                    value = commission_map.get(key)
                    if value is None:
                        continue
                    coerced = _coerce_float(value)
                    if coerced is None or abs(coerced) <= epsilon:
                        continue
                    metric_parts.append(f"{key}:{coerced:.10g}")

                if not metric_parts:
                    return None

                parts: list[str] = []
                if event_dt is not None:
                    parts.append(f"time:{event_dt.isoformat()}")
                filled_total = _coerce_float(update.filled)
                if filled_total is not None and abs(filled_total) > epsilon:
                    parts.append(f"filled:{filled_total:.10g}")
                parts.extend(metric_parts)
                return "|".join(parts)

            return None

        metric_details_present = _has_commission_details(
            message_mapping
        ) or _has_pnl_details(message_mapping)
        marker_registered = False
        if order_pk is not None and (fill_level_update or metric_details_present):
            marker = self._extract_fill_marker(message_mapping)
            if not marker:
                marker = _derive_fallback_fill_marker()
            if marker:
                marker_registered = self._register_fill_marker(order_pk, marker)
        if metrics_only:
            accumulate_metrics = False
        elif fill_tracked:
            accumulate_metrics = fill_recorded
        else:
            accumulate_metrics = marker_registered and (
                fill_level_update or metric_details_present
            )

        # Backfill monetary metrics when aggregation did not provide them.
        pending_status_hint = self._infer_trade_metric_status(
            order, updates, aggregated_metrics, update
        )
        allow_trade_metrics_now = self._allow_trade_metric_updates(
            order, pending_status_hint
        )
        allow_pnl_metrics_now = self._allow_order_pnl_metric_updates(
            order, pending_status=pending_status_hint
        )
        if allow_trade_metrics_now:
            tolerance = 1e-9
            pnl_details_present = _has_pnl_details(update.message)
            applied_realized = False
            applied_unrealized = False

            realized = update.realized_pnl
            if realized is None:
                realized = _extract_pnl_value(update.message, "realized")
            existing_realized = _coerce_float(order.realized_pnl)
            if (
                allow_pnl_metrics_now
                and realized is not None
                and not out_of_order
                and "realized_pnl" not in aggregated_metric_fields
                and (order.realized_pnl is None or accumulate_metrics)
            ):
                realised_float = _coerce_float(realized)
                if realised_float is not None:
                    allow_update = True
                    incoming_magnitude = abs(realised_float)
                    existing_magnitude = (
                        abs(existing_realized)
                        if existing_realized is not None
                        else None
                    )
                    if incoming_magnitude <= tolerance and order.realized_pnl is None:
                        allow_update = False
                    if incoming_magnitude < tolerance:
                        if not pnl_details_present:
                            allow_update = False
                        elif (
                            existing_magnitude is not None
                            and existing_magnitude >= tolerance
                        ):
                            allow_update = False
                    elif (
                        not pnl_details_present
                        and existing_magnitude is not None
                        and existing_magnitude > incoming_magnitude + tolerance
                    ):
                        allow_update = False
                    if allow_update:
                        if accumulate_metrics:
                            base = (
                                existing_realized
                                if existing_realized is not None
                                else 0.0
                            )
                            updates["realized_pnl"] = base + realised_float
                        else:
                            updates["realized_pnl"] = realized
                        applied_realized = True
                        trade_metrics_applied = True

            unrealized = update.unrealized_pnl
            if unrealized is None:
                unrealized = _extract_pnl_value(update.message, "unrealized")
            existing_unrealized = _coerce_float(order.unrealized_pnl)
            if (
                allow_pnl_metrics_now
                and unrealized is not None
                and not out_of_order
                and "unrealized_pnl" not in aggregated_metric_fields
                and (order.unrealized_pnl is None or accumulate_metrics)
            ):
                unrealised_float = _coerce_float(unrealized)
                if unrealised_float is not None:
                    allow_update = True
                    incoming_magnitude = abs(unrealised_float)
                    existing_magnitude = (
                        abs(existing_unrealized)
                        if existing_unrealized is not None
                        else None
                    )
                    if incoming_magnitude <= tolerance and order.unrealized_pnl is None:
                        allow_update = False
                    if incoming_magnitude < tolerance:
                        if not pnl_details_present:
                            allow_update = False
                        elif (
                            existing_magnitude is not None
                            and existing_magnitude >= tolerance
                        ):
                            allow_update = False
                    elif (
                        not pnl_details_present
                        and existing_magnitude is not None
                        and existing_magnitude > incoming_magnitude + tolerance
                    ):
                        allow_update = False
                    if allow_update:
                        if accumulate_metrics:
                            base = (
                                existing_unrealized
                                if existing_unrealized is not None
                                else 0.0
                            )
                            updates["unrealized_pnl"] = base + unrealised_float
                        else:
                            updates["unrealized_pnl"] = unrealized
                        applied_unrealized = True
                        trade_metrics_applied = True

            if applied_realized or applied_unrealized:
                realised_component = (
                    updates["realized_pnl"] if applied_realized else order.realized_pnl
                )
                unrealised_component = (
                    updates["unrealized_pnl"]
                    if applied_unrealized
                    else order.unrealized_pnl
                )
                realised_float = _coerce_float(realised_component) or 0.0
                unrealised_float = _coerce_float(unrealised_component) or 0.0
                pnl_total = realised_float + unrealised_float
                existing_pnl = _coerce_float(order.pnl)
                if order.pnl is None or (
                    accumulate_metrics
                    and (
                        existing_pnl is None
                        or abs(existing_pnl - pnl_total) > tolerance
                    )
                ):
                    updates["pnl"] = pnl_total
                    trade_metrics_applied = True

            # Apply commission from update, with fallback extraction from message details
            commission_value = update.commission
            if commission_value is None:
                commission_value = _extract_commission_value(update.message)
            existing_commission = _coerce_float(order.commission)
            if (
                commission_value is not None
                and "commission" not in aggregated_metric_fields
                and (order.commission is None or accumulate_metrics)
            ):
                if not out_of_order:
                    commission_float = _coerce_float(commission_value)
                    details_present = _has_commission_details(update.message)
                    authoritative_zero = self._has_authoritative_zero_commission(
                        update.adapter_metadata
                    )
                    allow_update = commission_float is not None
                    if allow_update and commission_float is not None:
                        incoming_magnitude = abs(commission_float)
                        existing_magnitude = (
                            abs(existing_commission)
                            if existing_commission is not None
                            else None
                        )
                        if (
                            incoming_magnitude <= tolerance
                            and order.commission is None
                            and not authoritative_zero
                        ):
                            allow_update = False
                        if incoming_magnitude < tolerance:
                            if authoritative_zero:
                                allow_update = True
                            elif not details_present:
                                allow_update = False
                            elif (
                                existing_magnitude is not None
                                and existing_magnitude >= tolerance
                            ):
                                allow_update = False
                        elif (
                            not details_present
                            and existing_magnitude is not None
                            and existing_magnitude > incoming_magnitude + tolerance
                        ):
                            allow_update = False
                    if allow_update:
                        incoming_value = (
                            commission_float
                            if commission_float is not None
                            else commission_value
                        )
                        normalised_incoming = self._normalise_commission_value(
                            incoming_value,
                            allow_zero=authoritative_zero,
                        )
                        if normalised_incoming is not None:
                            if accumulate_metrics:
                                base = (
                                    existing_commission
                                    if existing_commission is not None
                                    else 0.0
                                )
                                total = base + normalised_incoming
                                combined = self._normalise_commission_value(
                                    total,
                                    allow_zero=authoritative_zero,
                                )
                                if combined is None:
                                    combined = total
                                updates["commission"] = combined
                            else:
                                updates["commission"] = normalised_incoming
                            trade_metrics_applied = True

        if not metrics_only and update.rejection_reason is not None:
            text = str(update.rejection_reason).strip()
            updates["rejection_reason"] = text or None

            def _normalize_status(value: Any) -> OrderStatus | None:
                if isinstance(value, OrderStatus):
                    return value
                if isinstance(value, str):
                    return self._coerce_status(value)
                return None

            failure_statuses = {
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
                OrderStatus.REJECTED,
                OrderStatus.INACTIVE,
            }
            status_hint = _normalize_status(updates.get("status")) or _normalize_status(
                update.status
            )
            if status_hint is None and order.status in failure_statuses:
                status_hint = order.status
            if text and status_hint in failure_statuses:
                current_notes = updates.get("notes", order.notes)
                merged_notes = self._merge_notes(current_notes, text)
                if merged_notes is not None and merged_notes != current_notes:
                    updates["notes"] = merged_notes
                if updates.get("status") is None and order.status not in {
                    OrderStatus.FILLED,
                    OrderStatus.CANCELLED,
                    OrderStatus.API_CANCELLED,
                }:
                    updates["status"] = status_hint or OrderStatus.REJECTED

        if not metrics_only:
            empty_inactive_update = self._is_unconfirmed_empty_inactive_update(
                order, update
            )
            if update.filled is not None and not empty_inactive_update:
                current_filled = updates.get("filled_quantity")
                if current_filled is None:
                    updates["filled_quantity"] = update.filled
                else:
                    filled_float = _coerce_float(update.filled)
                    current_float = _coerce_float(current_filled)
                    if current_float is None:
                        updates["filled_quantity"] = update.filled
                    elif (
                        filled_float is not None and filled_float > current_float + 1e-9
                    ):
                        updates["filled_quantity"] = update.filled

            if update.remaining is not None and not empty_inactive_update:
                current_remaining = updates.get("remaining_quantity")
                if current_remaining is None:
                    updates["remaining_quantity"] = update.remaining
                else:
                    remaining_float = _coerce_float(update.remaining)
                    current_float = _coerce_float(current_remaining)
                    if current_float is None:
                        updates["remaining_quantity"] = update.remaining
                    elif (
                        remaining_float is not None
                        and remaining_float < current_float - 1e-9
                    ):
                        updates["remaining_quantity"] = update.remaining

        status_for_update = updates.get("status")
        filled_signal_candidate = updates.get("filled_quantity", order.filled_quantity)
        filled_signal_value = self._safe_float(filled_signal_candidate)
        update_filled_value = self._safe_float(getattr(update, "filled", None))
        update_last_fill_value = self._safe_float(
            getattr(update, "last_fill_quantity", None)
        )
        has_positive_fill_signal = any(
            value is not None and value > 0.0
            for value in (
                filled_signal_value,
                update_filled_value,
                update_last_fill_value,
            )
        )
        ibkr_limit = order.adapter_id in _IBKR_ADAPTER_IDS and order.order_type == OrderType.LIMIT
        # The submission snapshot and later status callbacks can both carry placeholder counters.
        if (
            ibkr_limit and not has_positive_fill_signal
            and (status_for_update or order.status) in {
                OrderStatus.PENDING_SUBMIT, OrderStatus.PRESUBMITTED, OrderStatus.SUBMITTED, OrderStatus.UNKNOWN,
            }
            and self._safe_float(updates.get("remaining_quantity")) == 0
        ):
            updates.pop("remaining_quantity")
        allowed_for_inference = status_for_update is None or status_for_update in {
            OrderStatus.SUBMITTED,
            OrderStatus.PRESUBMITTED,
            OrderStatus.UNKNOWN,
        }
        if (is_managed_stop(order) and (status_for_update or order.status) in {
                OrderStatus.PRESUBMITTED, OrderStatus.SUBMITTED} and not has_positive_fill_signal):
            # IBKR may report both counters as zero while it is arming the stop.
            allowed_for_inference = False
            updates.pop("remaining_quantity", None)
        if (
            status_for_update
            in {
                OrderStatus.INACTIVE,
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
            }
            and has_positive_fill_signal
        ):
            allowed_for_inference = True
        if metrics_only:
            allowed_for_inference = False
        if allowed_for_inference and order.status in {
            OrderStatus.CANCELLED,
            OrderStatus.API_CANCELLED,
            OrderStatus.REJECTED,
            OrderStatus.INACTIVE,
        }:
            allow_inactive_recovery = False
            if order.status in {
                OrderStatus.INACTIVE,
                OrderStatus.CANCELLED,
                OrderStatus.API_CANCELLED,
            }:
                filled_candidate = updates.get("filled_quantity", order.filled_quantity)
                filled_positive = self._safe_float(filled_candidate)
                last_fill_positive = self._safe_float(
                    getattr(update, "last_fill_quantity", None)
                )
                update_filled_positive = self._safe_float(
                    getattr(update, "filled", None)
                )
                allow_inactive_recovery = any(
                    value is not None and value > 0.0
                    for value in (
                        filled_positive,
                        last_fill_positive,
                        update_filled_positive,
                    )
                )
            if not allow_inactive_recovery:
                allowed_for_inference = False

        aggregated_filled_value = (
            self._safe_float(aggregated_metrics.get("filled_quantity"))
            if aggregated_metrics is not None
            else None
        )
        if (
            empty_inactive_update
            and not has_positive_fill_signal
            and (aggregated_filled_value is None or aggregated_filled_value <= 0.0)
        ):
            allowed_for_inference = False
            for key in (
                "status",
                "filled_quantity",
                "remaining_quantity",
                "avg_fill_price",
                "fill_price",
            ):
                updates.pop(key, None)

        if allowed_for_inference:
            if "filled_quantity" in updates:
                filled_total_raw = updates["filled_quantity"]
            else:
                filled_total_raw = order.filled_quantity
            if "remaining_quantity" in updates:
                remaining_total_raw = updates["remaining_quantity"]
            else:
                remaining_total_raw = order.remaining_quantity

            try:
                quantity_total = (
                    float(order.quantity) if order.quantity is not None else None
                )
            except (TypeError, ValueError):
                quantity_total = None

            try:
                filled_total = (
                    float(filled_total_raw) if filled_total_raw is not None else None
                )
            except (TypeError, ValueError):
                filled_total = None

            try:
                remaining_total = (
                    float(remaining_total_raw)
                    if remaining_total_raw is not None
                    else None
                )
            except (TypeError, ValueError):
                remaining_total = None

            if (
                remaining_total is None
                and quantity_total is not None
                and filled_total is not None
            ):
                remaining_total = quantity_total - filled_total

            tolerance = 1e-9
            filled_reached = (
                quantity_total is not None
                and filled_total is not None
                and filled_total >= max(quantity_total - tolerance, 0.0)
                and filled_total > 0.0
            )
            remaining_exhausted = (
                remaining_total is not None and remaining_total <= 0.0 + tolerance
            )

            if filled_reached:
                updates["status"] = OrderStatus.FILLED
                if order.executed_at is None:
                    updates.setdefault("executed_at", event_time)
            elif (
                remaining_exhausted
                and filled_total is not None
                and filled_total <= tolerance
                and not ibkr_limit
            ):
                updates["status"] = OrderStatus.INACTIVE
                updates["remaining_quantity"] = 0.0
                if "filled_quantity" not in updates and quantity_total is not None:
                    updates["filled_quantity"] = filled_total
                if order.executed_at is None and filled_total > 0.0:
                    updates.setdefault("executed_at", event_time)

        last_fill_time = await self._recover_terminal_status_from_persisted_fills(
            order,
            updates,
            last_fill_time=last_fill_time,
        )

        final_status = updates.get("status") or order.status
        if final_status is OrderStatus.FILLED:
            tolerance = 1e-9
            filled_candidate = updates.get("filled_quantity")
            filled_float = self._safe_float(filled_candidate)
            if filled_float is None or filled_float <= tolerance:
                fallback = self._safe_float(update.filled)
                if fallback is None or fallback <= tolerance:
                    fallback = self._safe_float(order.quantity)
                if fallback is not None and fallback > tolerance:
                    updates["filled_quantity"] = fallback
                    updates["remaining_quantity"] = 0.0
            else:
                updates["remaining_quantity"] = 0.0

        if (
            final_status is OrderStatus.FILLED
            and not trade_metrics_applied
            and not metrics_only
            and order.id is not None
        ):
            final_aggregated = aggregated_metrics
            if final_aggregated is None:
                try:
                    final_aggregated = await self._repository.aggregate_fill_metrics(
                        order.id
                    )
                except Exception:  # pragma: no cover - defensive logging
                    final_aggregated = None
                    LOGGER.warning(
                        "Failed to aggregate fills for order during final metric application",
                        extra={"orders.id": order.id, "adapter_order_id": order.adapter_order_id},
                    )
            if final_aggregated:
                final_metric_updates, last_fill_time = self._build_fill_metric_updates(
                    order,
                    final_aggregated,
                    last_fill_time=last_fill_time,
                    allow_trade_metrics=True,
                )
                trade_only_updates = {
                    key: value
                    for key, value in final_metric_updates.items()
                    if key in trade_metric_fields
                }
                if trade_only_updates:
                    updates.update(trade_only_updates)
                    trade_metrics_applied = True
                    await self._persist_metric_snapshot(order.id, trade_only_updates)
                    for key, value in trade_only_updates.items():
                        try:
                            setattr(order, key, value)
                        except AttributeError:
                            continue

        if not metrics_only and update.avg_fill_price is not None:
            avg_fill_candidate = self._safe_float(update.avg_fill_price)
            if avg_fill_candidate is not None and abs(avg_fill_candidate) > 1e-9:
                if order.avg_fill_price is None and "avg_fill_price" not in updates:
                    updates["avg_fill_price"] = update.avg_fill_price
                if order.fill_price is None and "fill_price" not in updates:
                    updates["fill_price"] = update.avg_fill_price
        elif not metrics_only and update.last_fill_price is not None:
            last_fill_candidate = self._safe_float(update.last_fill_price)
            if last_fill_candidate is not None and abs(last_fill_candidate) > 1e-9:
                if order.fill_price is None and "fill_price" not in updates:
                    updates["fill_price"] = update.last_fill_price

        for monetary_field in ("commission", "realized_pnl", "unrealized_pnl", "pnl"):
            if monetary_field in updates:
                raw_value = self._safe_float(updates[monetary_field])
                rounded = (
                    self._round_commission(raw_value)
                    if monetary_field == "commission"
                    else self._round_currency(raw_value)
                )
                if monetary_field == "commission" and rounded is not None:
                    rounded = abs(rounded)
                updates[monetary_field] = rounded

        if metrics_only and updates:
            allowed_metric_fields = {
                "commission",
                "realized_pnl",
                "unrealized_pnl",
                "pnl",
            }
            updates = {
                key: value
                for key, value in updates.items()
                if key in allowed_metric_fields
            }

        self._drop_unconfirmed_empty_inactive_update_fields(
            order,
            updates,
            latest_update=update,
        )

        if not updates:
            return order

        await self._buffer_order_update(previous_record, updates, event_time, update)

        if order.id is not None:
            for key in self._extract_execution_identifiers(update):
                if not key:
                    continue
                self._exec_match_cache[(update.adapter_id, key)] = order.id
                while len(self._exec_match_cache) > self._exec_match_capacity:
                    self._exec_match_cache.popitem(last=False)

        predicted = self._copy_order_with_updates(order, updates)
        if order.id is not None:
            self._buffered_order_state[order.id] = predicted
            self._lifecycle_events.notify(order.id)
        return predicted

    def _normalise_identifier(self, identifier: str | int | None) -> str | None:
        if identifier is None:
            return None
        text = str(identifier).strip()
        if not text:
            return None
        # IB occasionally emits placeholder identifiers such as 0/0000 when
        # it has not yet assigned a real id. Treat those the same as a missing
        # identifier so we do not overwrite an existing value with a bogus one.
        if text in {"0", "0000"}:
            return None
        return text

    def _resolve_broker_identifier(self, order: OrderRecord | None) -> str | None:
        if order is None:
            return None
        # adapter_order_id is the only identifier guaranteed to belong to the
        # active broker. It is numeric for IBKR and a UUID for Alpaca. Never
        # substitute client_order_id/parent_order_id here: those identifiers
        # live in different namespaces and could cancel the wrong order.
        return self._normalise_identifier(order.adapter_order_id)

    async def _await_broker_identifier(self, order: OrderRecord, *, timeout: float) -> OrderRecord | None:
        if order.id is None or timeout <= 0:
            return order
        deadline, current = time.monotonic()+timeout, order
        while True:
            changed = self._lifecycle_events.waiting(order.id)
            current = self._buffered_order_state.get(order.id) or await self._repository.get_by_id(order.id)
            if current is None or self._resolve_broker_identifier(current) is not None:
                return current
            if current.status in _TERMINAL_STATUSES or (current.filled_quantity or 0) > 0:
                return current
            remaining = deadline-time.monotonic()
            if remaining <= 0:
                return current
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return current

    async def _cancel_record(
        self,
        order: OrderRecord,
        reason: str | None = None,
        *,
        wait_for_identifier: bool = True,
    ) -> OrderRecord:
        _require_legacy_order(order)
        from .managed_stop import is_managed_stop, terminal, verify_terminal
        managed = is_managed_stop(order)
        if order.id is None:
            raise OrderExecutionError("order is missing a primary key identifier")
        if self._exposure_admission is not None and await self._exposure_admission.repository.has_order(order.id):
            from .stock_control import cancel_admitted
            try:
                evidence = await cancel_admitted(self._exposure_admission, order.id, self._guarded_runner_client)
                evidence.require_zero_terminal()
            except OptionDomainError as exc:
                raise OrderExecutionError(str(exc)) from exc
            previous_order = self._snapshot_order(order)
            status = {"CANCELLED": OrderStatus.CANCELLED, "EXPIRED": OrderStatus.CANCELLED,
                      "REJECTED": OrderStatus.REJECTED}[evidence.state.status]
            updates = {"status": status, "remaining_quantity": 0.0}
            if reason:
                updates["notes"] = self._merge_notes(order.notes, reason)
            updated = await self._repository.update_fields(order.id, updates)
            if updated is None:
                raise OrderNotFoundError(f"order {order.id} disappeared during admitted cancellation")
            await self._maybe_publish_status(updated, datetime.now(timezone.utc), True, None, previous_record=previous_order)
            self._clear_fill_markers(order.id)
            self._cancel_market_timeout(order.id)
            return updated
        if (managed and terminal(order)) or (not managed and order.status in _TERMINAL_STATUSES):
            raise OrderExecutionError(
                f"order {order.id} is already in terminal state: {order.status.value if order.status else 'unknown'}"
            )
        event_time = datetime.now(timezone.utc)

        is_crypto_v2 = (
            str(order.asset_class or "").upper()
            in {"CRYPTO_SPOT", "CRYPTO_PERPETUAL"}
        )

        # Synchronize legacy open orders before cancellation. Crypto Spot uses
        # target-scoped V2 reconciliation and must not call the legacy endpoint.
        if not is_crypto_v2:
            try:
                client_pre = await self._ensure_ib_client()
                poll_open = getattr(client_pre, "request_open_orders", None)
                if callable(poll_open):
                    updates = await poll_open()
                    for update in updates or []:
                        try:
                            await self.handle_trade_update(update)
                        except Exception:
                            LOGGER.debug(
                                "Failed to apply open-order update prior to cancel",
                                exc_info=True,
                            )
                    try:
                        await self._flush_order_updates()
                    except Exception:
                        LOGGER.debug(
                            "Order update flush failed after open-order sync", exc_info=True
                        )
                    refreshed = await self._repository.get_by_id(order.id)
                    if refreshed is not None:
                        order = refreshed
            except Exception:
                LOGGER.warning(
                    "Failed to synchronise open orders prior to cancellation", exc_info=True
                )

        identifier = self._resolve_broker_identifier(order)
        if identifier is None and wait_for_identifier:
            awaited = await self._await_broker_identifier(
                order,
                timeout=self._market_cancel_identifier_timeout,
            )
            if awaited is None:
                raise OrderNotFoundError(
                    f"order {order.id} disappeared during cancellation"
                )
            order = awaited
            identifier = self._resolve_broker_identifier(order)
            if identifier is None and (
                (terminal(order) if managed else order.status in _TERMINAL_STATUSES)
                or (not managed and (order.filled_quantity or 0.0) > 0)
            ):
                return order

        if identifier is None:
            if managed or str(order.sec_type or "").upper() == "FUT":
                raise OrderExecutionError("future_order_outcome_unconfirmed_without_broker_identifier")
            LOGGER.warning(
                "Unable to cancel order %s without external identifier; marking as API cancelled",
                order.id,
            )
            fallback_reason = reason or "Cancelled before broker acknowledgement"
            updates: dict[str, Any] = {
                "status": OrderStatus.API_CANCELLED,
                "remaining_quantity": 0.0,
                "rejection_reason": fallback_reason,
            }
            merged_notes = self._merge_notes(order.notes, fallback_reason)
            if merged_notes is not None and merged_notes != (order.notes or "").strip():
                updates["notes"] = merged_notes
            elif fallback_reason:
                updates["notes"] = merged_notes
            previous_order = self._snapshot_order(order)
            updated = await self._repository.update_fields(order.id, updates)
            if updated is None:
                raise OrderNotFoundError(
                    f"failed to update order {order.id} after local cancellation"
                )
            await self._maybe_publish_status(
                updated,
                event_time,
                True,
                None,
                previous_record=previous_order,
            )
            self._clear_fill_markers(order.id)
            self._cancel_market_timeout(order.id)
            return updated

        client = await self._ensure_ib_client()
        native_terminal = None
        try:
            if is_crypto_v2:
                method = getattr(client, "cancel_order_v2", None)
                if not callable(method):
                    raise OrderExecutionError(
                        "Broker Runner client does not support V2 Crypto cancellation"
                    )
                execution_target_id = str(order.execution_target_id or "").strip()
                instrument_id = str(order.instrument_id or "").strip()
                if not instrument_id:
                    raise OrderExecutionError(
                        "Crypto order is missing V2 execution identity"
                    )
                update = BrokerOrderUpdateV2.model_validate(
                    await method(
                        {
                            "commandId": str(uuid4()),
                            "assetClass": order.asset_class,
                            "executionTargetId": execution_target_id,
                            "brokerOrderId": identifier,
                            "instrumentId": instrument_id,
                        }
                    )
                )
                if update.identity.broker_order_id != identifier:
                    raise OrderExecutionError(
                        "Broker V2 cancel acknowledgement identity mismatch"
                    )
                if (
                    (execution_target_id and update.identity.execution_target_id != execution_target_id)
                    or update.instrument_id != instrument_id
                ):
                    raise OrderExecutionError(
                        "Broker V2 cancel acknowledgement target mismatch"
                    )
                if update.status not in {"CANCELLED", "FILLED", "EXPIRED"}:
                    raise OrderExecutionError(
                        "Broker V2 cancellation is pending reconciliation"
                    )
            else:
                if not managed:
                    await client.cancel_order(identifier)
                else:
                    cancel_error = None
                    try:
                        await client.cancel_order(identifier)
                    except IBOrderError as exc:
                        cancel_error = exc
                    native_terminal = await verify_terminal(client, order)
                    if native_terminal is None:
                        raise OrderExecutionError("managed_stop_cancel_terminal_unconfirmed") from cancel_error
        except IBOrderError as exc:
            raise OrderExecutionError(str(exc)) from exc

        refreshed_order = await self._repository.get_by_id(order.id)
        if refreshed_order is not None:
            order = refreshed_order

        aggregated = await self._repository.aggregate_fill_metrics(order.id)
        tolerance = 1e-9
        fill_total = self._safe_float(order.filled_quantity) or 0.0
        if native_terminal is not None:
            fill_total = max(fill_total, self._safe_float(native_terminal.filled) or 0.0)
        if aggregated:
            aggregated_fill = self._safe_float(aggregated.get("filled_quantity"))
            if aggregated_fill is not None:
                fill_total = max(fill_total, aggregated_fill)
        quantity_total = self._safe_float(order.quantity)
        is_effectively_filled = fill_total > tolerance and (
            quantity_total is None or fill_total >= max(quantity_total - tolerance, 0.0)
        )
        if is_effectively_filled or (native_terminal is not None and native_terminal.status == "Filled"):
            updates: dict[str, Any] = {
                "status": OrderStatus.FILLED,
                "filled_quantity": fill_total,
                "remaining_quantity": 0.0,
            }
        else:
            updates = {"status": OrderStatus.CANCELLED}
            if native_terminal is not None:
                updates["filled_quantity"] = fill_total
            if reason:
                updates["rejection_reason"] = reason
        merged_notes = self._merge_notes(order.notes, reason)
        if merged_notes is not None and merged_notes != (order.notes or "").strip():
            updates["notes"] = merged_notes
        elif reason:
            # Reason provided but merged result matches trimmed existing notes; still persist for completeness.
            updates["notes"] = merged_notes

        previous_order = self._snapshot_order(order)
        updated = await self._repository.update_fields(order.id, updates)
        if updated is None:
            raise OrderNotFoundError(
                f"failed to update order {order.id} after cancellation"
            )
        await self._maybe_publish_status(
            updated,
            event_time,
            True,
            None,
            previous_record=previous_order,
        )
        self._clear_fill_markers(order.id)
        self._cancel_market_timeout(order.id)
        return updated

    async def _ensure_ib_client(self) -> BrokerRunnerClient:
        client = self._ib_client
        if client is not None:
            return client
        async with self._ib_lock:
            if self._ib_client is not None:
                return self._ib_client
            supervisor = self._ib_supervisor
            if supervisor is not None:
                try:
                    client = await supervisor.ensure_client()
                except Exception as exc:
                    raise OrderExecutionError("Failed to start IB supervisor") from exc
            else:
                if self._ib_client_factory is None:
                    raise OrderExecutionError("IB client factory is not configured")
                client = self._ib_client_factory()
            self._configure_ib_client_handlers(client)
            self._ib_client = client
        return self._ib_client

    async def _active_adapter_identity(self) -> tuple[str, str]:
        manifest = self._broker_manifest_cache
        if manifest is None:
            try:
                client = await self._ensure_ib_client()
                manifest = await asyncio.wait_for(client.get_manifest(), timeout=2)
                self._broker_manifest_cache = manifest
            except Exception:
                manifest = {}
        return str(manifest.get("adapter_id") or "broker_runner"), str(manifest.get("environment") or "UNKNOWN")

    async def _warmup_ib_client(self) -> None:
        try:
            supervisor = self._ib_supervisor
            if supervisor is not None:
                client = supervisor.get_client()
            else:
                if self._ib_client is not None:
                    client = self._ib_client
                elif self._ib_client_factory is not None:
                    client = self._ib_client_factory()
                else:
                    return None
            self._configure_ib_client_handlers(client)
            self._ib_client = client
        except Exception as exc:
            LOGGER.warning("IB warmup failed: %s", exc)
        return None

    def _configure_ib_client_handlers(self, client: Any) -> None:
        setter = getattr(client, "set_trade_update_handler", None)
        if callable(setter):
            setter(self.handle_trade_update)
        self._add_ib_connection_listener(client)

    def _add_ib_connection_listener(self, client: Any) -> None:
        if self._ib_connection_listener_client is client:
            return
        if self._ib_connection_listener_client is not None:
            self._remove_ib_connection_listener(self._ib_connection_listener_client)
        registrar = getattr(client, "add_connection_listener", None)
        if not callable(registrar):
            return
        try:
            registrar(self._handle_ib_connection_state)
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.debug(
                "Failed to register IB connection listener for orders service",
                exc_info=True,
            )
            return
        self._ib_connection_listener_client = client

    def _remove_ib_connection_listener(self, client: Any) -> None:
        remover = getattr(client, "remove_connection_listener", None)
        if callable(remover):
            with contextlib.suppress(Exception):
                remover(self._handle_ib_connection_state)
        if self._ib_connection_listener_client is client:
            self._ib_connection_listener_client = None

    def _handle_ib_connection_state(
        self, state: str, payload: Mapping[str, Any]
    ) -> None:
        normalized_state = str(state or "").strip().lower()
        if normalized_state in {"connected", "restored"}:
            self._reset_ib_gateway_failure_streak()
        reconnect_reason = str(payload.get("reconnect_reason") or "")
        if normalized_state in {"disconnected", "reconnecting"}:
            asyncio.create_task(
                self._handle_ib_connection_state_failure(normalized_state, payload),
                name=f"orders_ib_{normalized_state}_recovery",
            )
            return
        if normalized_state != "restored" or not reconnect_reason:
            return
        asyncio.create_task(
            self._sync_after_ib_connectivity_restored(payload),
            name="orders_ib_restored_sync",
        )

    async def _handle_ib_connection_state_failure(
        self, state: str, payload: Mapping[str, Any]
    ) -> None:
        reconnect_reason = str(payload.get("reconnect_reason") or "").strip()
        code = payload.get("code")
        reason = reconnect_reason or (f"ib_error_{code}" if code else state)
        exc = OrderExecutionError(f"Broker runner connection state {state}: {reason}")
        await self._handle_ib_gateway_failure(
            exc,
            context=f"connection_state:{state}:{reason}",
        )

    async def _sync_after_ib_connectivity_restored(
        self, payload: Mapping[str, Any]
    ) -> None:
        try:
            updated = await self.sync_with_broker(
                lookback=timedelta(minutes=5),
                match_window=timedelta(minutes=20),
            )
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("orders.sync.restore_schedule_failed")
            return
        LOGGER.info(
            "orders.sync.restore_completed",
            extra={
                "event": "orders.sync.restore_completed",
                "updated_orders": len(updated),
                "ib_error_code": payload.get("code"),
                "reconnect_reason": payload.get("reconnect_reason"),
            },
        )

    async def _resubscribe_after_reconnect(self) -> None:
        """Re-issue status requests after an IB reconnect event."""

        try:
            updated = await self.sync_with_broker()
        except Exception:  # pragma: no cover - defensive logging
            LOGGER.exception("Failed to resynchronise orders after IB reconnect")
            return

        LOGGER.info(
            "orders.resubscribe.completed",
            extra={
                "event": "orders.resubscribe.completed",
                "updated_orders": len(updated),
            },
        )

    def _coerce_status(self, status: str | None) -> OrderStatus | None:
        if not status:
            return None
        try:
            return OrderStatus(status)
        except ValueError:
            try:
                return OrderStatus(status.capitalize())
            except ValueError:
                LOGGER.debug("Unknown order status received: %s", status)
                return OrderStatus.UNKNOWN

    async def _maybe_publish_status(
        self,
        record: OrderRecord,
        event_time: datetime,
        status_changed: bool,
        update: TradeUpdate | None,
        *,
        previous_record: OrderRecord | None = None,
    ) -> None:
        # Commission-only corrections must invalidate performance even when
        # the order status has not changed.
        await self._publish_spec_daily_metrics(record, event_time)
        if not self._has_publishable_status_change(
            previous_record=previous_record,
            current_record=record,
        ):
            LOGGER.debug(
                "Suppressing duplicate order status publish for order_id=%s source=%s",
                record.id,
                self._trade_update_source(update) or "unknown",
            )
            return
        if self._change_signals is not None:
            self._change_signals.notify('orders.cash.native', record.execution_target_id or '*')
        if not self._publisher or not self._settings.enable_status_events:
            return
        payload = self._serialise_record(record, event_time)
        if update and update.message:
            payload["event"] = _strip_account_fields(dict(update.message))
        # Consumers may refresh their read model asynchronously. Never replay
        # the full performance ledger on the order execution callback path.
        accounting_fields = (
            "filled_quantity", "avg_fill_price", "commission", "realized_pnl",
            "entry_order_links", "position_effect", "parent_order_id",
            "adapter_id", "account", "deployment_id", "package_version_id",
        )
        payload["pnl_invalidated"] = (
            previous_record is None
            or any(getattr(previous_record, key, None) != getattr(record, key, None)
                   for key in accounting_fields)
        )
        payload["status_changed"] = status_changed
        await self._publisher.publish(
            self._channel(self._settings.redis_status_channel), payload
        )
        await self._publish_broker_rejection_alert(
            record=record,
            event_time=event_time,
            status_changed=status_changed,
            update=update,
        )

    async def _publish_spec_daily_metrics(
        self, record: OrderRecord, event_time: datetime
    ) -> None:
        """Push server-side daily card totals after a SPEC order changes."""
        cache = getattr(self._repository, "daily_metrics_cache", None)
        if not self._publisher and cache is None:
            return
        deployment_ids: set[int] = set()
        direct_id = self._safe_int(record.deployment_id)
        if direct_id is not None and direct_id > 0:
            deployment_ids.add(direct_id)
        for link in entry_links({"entry_order_links": record.entry_order_links}):
            owner = str(link.get("strategy_id") or link.get("strategyId") or "")
            if owner.startswith("spec-deployment:"):
                identifier = self._safe_int(owner.split(":", 1)[1])
                if identifier is not None and identifier > 0:
                    deployment_ids.add(identifier)
        if not deployment_ids:
            return
        if cache is not None:
            cache.notify(deployment_ids)
            return
        await self._publish_cached_spec_daily_metrics(deployment_ids)

    async def _publish_cached_spec_daily_metrics(self, deployment_ids: set[int]) -> None:
        """Publish an already projected snapshot, never compute in an order callback."""
        if not self._publisher:
            return
        published_at = datetime.now(timezone.utc)
        trading_now = published_at.astimezone(ZoneInfo("America/New_York"))
        day_start = trading_now.replace(hour=0, minute=0, second=0, microsecond=0)
        day_end = day_start + timedelta(days=1)
        try:
            for deployment_id in sorted(deployment_ids):
                metrics = await self._repository.get_spec_deployment_daily_metrics(
                    deployment_id,
                    start_at=day_start.astimezone(timezone.utc),
                    end_at=day_end.astimezone(timezone.utc),
                )
                await self._publisher.publish(
                    self._channel(self._settings.redis_spec_metrics_channel),
                    {
                        "deploymentId": deployment_id,
                        "dailyPnl": metrics["daily_pnl"],
                        "dailyTrades": metrics["daily_trades"],
                        "tradingDate": day_start.date().isoformat(),
                        "updatedAt": published_at.isoformat(),
                        "ledgerRevision": metrics.get("ledger_revision"),
                        "calculationVersion": metrics.get("calculation_version"),
                        "quality": metrics.get("quality"),
                    },
                )
        except Exception:
            LOGGER.exception(
                "Failed to publish SPEC daily metrics for deployments %s", sorted(deployment_ids)
            )
            if getattr(self._repository, "daily_metrics_cache", None) is not None:
                raise

    async def _publish_broker_rejection_alert(
        self,
        *,
        record: OrderRecord,
        event_time: datetime,
        status_changed: bool,
        update: TradeUpdate | None,
    ) -> None:
        if not self._publisher or not status_changed:
            return
        status = record.status
        reason = str(record.rejection_reason or "").strip()
        if status is OrderStatus.REJECTED:
            reason = reason or "Broker rejected order"
        elif status is OrderStatus.INACTIVE and reason:
            pass
        else:
            return
        source = self._trade_update_source(update) or "broker"
        if source.startswith("auto_") and status is OrderStatus.INACTIVE:
            return
        strategy_name = str(
            record.strategy_name
            or record.strategy
            or record.metrics_owner_id
            or "Order"
        ).strip()
        side = record.side.value if record.side else (record.action or "")
        message = (
            f"{strategy_name} {record.symbol} {str(side).upper()} order was rejected by "
            f"adapter {record.adapter_id}: "
            f"{reason}"
        )
        metadata = self._broker_rejection_metadata(record, reason=reason, source=source)
        notification_payload = {
            "id": f"orders-broker-rejected:{record.id or record.command_id or record.adapter_order_id}",
            "title": "Broker adapter order rejected",
            "message": message,
            "level": "error",
            "category": "orders",
            "created_at": event_time.isoformat(),
            "read": False,
            "metadata": metadata,
        }
        alert_payload = {
            "id": notification_payload["id"],
            "rule_id": "orders.adapter.rejected",
            "symbol": record.symbol,
            "level": "critical",
            "message": message,
            "created_at": notification_payload["created_at"],
            "timestamp": event_time.isoformat(),
            "metrics": metadata,
        }
        try:
            await self._publisher.publish(self._channel(_NOTIFICATIONS_CHANNEL), notification_payload)
            await self._publisher.publish(self._channel(_RISK_ALERT_CHANNEL), alert_payload)
        except Exception:
            LOGGER.exception(
                "Failed to publish adapter rejection alert for order_id=%s adapter_order_id=%s",
                record.id,
                record.adapter_order_id,
            )

    def _broker_rejection_metadata(
        self,
        record: OrderRecord,
        *,
        reason: str,
        source: str,
    ) -> dict[str, Any]:
        metadata: dict[str, Any] = {
            "event": "orders.adapter_rejected",
            "orderId": record.id,
            "commandId": record.command_id,
            "clientOrderId": record.client_order_id,
            "adapterId": record.adapter_id,
            "adapterOrderId": record.adapter_order_id,
            "adapterOrderRef": record.adapter_order_ref,
            "symbol": record.symbol,
            "side": record.side.value if record.side else record.action,
            "quantity": record.quantity,
            "status": record.status.value if record.status else None,
            "reason": reason,
            "source": source,
            "strategy": record.strategy,
            "strategyName": record.strategy_name,
            "metricsOwnerId": record.metrics_owner_id,
            "deploymentId": record.deployment_id,
            "decisionTraceId": record.decision_trace_id,
            "intentId": record.command_id,
            "secType": record.sec_type,
            "exchange": record.exchange,
            "localSymbol": record.local_symbol,
            "lastTradeDate": record.last_trade_date,
            "contractFingerprint": record.contract_fingerprint,
        }
        raw_payload = record.raw_payload
        if isinstance(raw_payload, Mapping):
            metadata_payload = raw_payload.get("metadata")
            trace_payload = raw_payload.get("trace")
            if isinstance(trace_payload, Mapping):
                metadata["decisionTraceId"] = (
                    metadata.get("decisionTraceId")
                    or trace_payload.get("decisionTraceId")
                    or trace_payload.get("correlationId")
                )
            if isinstance(metadata_payload, Mapping):
                metadata["deploymentId"] = metadata.get("deploymentId") or metadata_payload.get("deploymentId")
                metadata["strategyName"] = metadata.get("strategyName") or metadata_payload.get("strategyName")
                metadata["strategyId"] = metadata_payload.get("strategyId")
                metadata["signalNodeId"] = metadata_payload.get("signalNodeId")
        return {key: value for key, value in metadata.items() if value not in (None, "")}

    async def _maybe_publish_fill(
        self,
        record: OrderRecord,
        event_time: datetime,
        fill_delta: float,
        update: TradeUpdate | None,
    ) -> None:
        from .copilot_assessment import post_event
        await post_event(self._assessment_gate, record, 'FILL',
            event_time=event_time.isoformat(), fill_delta=fill_delta)
        if self._change_signals is not None:
            self._change_signals.notify('orders.cash.native', record.execution_target_id or '*')
        if not self._publisher or not self._settings.enable_fill_events:
            return
        payload = {
            "id": record.id,
            "command_id": record.command_id,
            "metrics_owner_id": record.metrics_owner_id,
            "adapter_order_id": record.adapter_order_id,
            "symbol": record.symbol,
            "side": record.side.value if record.side is not None else record.action,
            "reduce_only": bool(record.reduce_only),
            "position_effect": (
                record.position_effect.value
                if record.position_effect is not None
                else "CLOSE" if record.reduce_only else "OPEN"
            ),
            "fill_delta": fill_delta,
            "filled_quantity": record.filled_quantity,
            "avg_fill_price": record.avg_fill_price,
            "fill_price": record.fill_price,
            "status": record.status.value if record.status else None,
            "timestamp": event_time.isoformat(),
        }
        if update is not None:
            if update.last_fill_price is not None:
                payload["last_fill_price"] = update.last_fill_price
            if update.last_fill_quantity is not None:
                payload["last_fill_quantity"] = update.last_fill_quantity
        await self._publisher.publish(
            self._channel(self._settings.redis_fill_channel), payload
        )
        await self._publish_spec_daily_metrics(record, event_time)

    async def _publish_sync_completion(
        self,
        *,
        job_id: str,
        status: str,
        updated_count: int,
        started_at: datetime,
        completed_at: datetime,
        trigger: str,
        request_id: str | None,
        error: str | None,
    ) -> None:
        if not self._publisher:
            return
        duration_ms = max(
            int((completed_at - started_at).total_seconds() * 1000),
            0,
        )
        payload: dict[str, Any] = {
            "event": "orders.sync.completed",
            "job_id": job_id,
            "status": status,
            "updated_count": int(updated_count),
            "started_at": started_at.isoformat(),
            "completed_at": completed_at.isoformat(),
            "duration_ms": duration_ms,
            "trigger": trigger,
        }
        if request_id:
            payload["request_id"] = request_id
        if error:
            payload["error"] = error
        try:
            await self._publisher.publish(
                self._channel(self._settings.redis_sync_channel), payload
            )
        except Exception:
            LOGGER.exception("orders.sync.publish_failed")

    def _serialise_record(
        self, record: OrderRecord, event_time: datetime
    ) -> dict[str, Any]:
        payload = {
            "id": record.id,
            "command_id": record.command_id,
            "client_order_id": record.client_order_id,
            "adapter_order_id": record.adapter_order_id,
            "symbol": record.symbol,
            "side": record.side.value if record.side else None,
            "order_type": record.order_type.value if record.order_type else None,
            "limit_price": record.limit_price,
            "stop_price": record.stop_price,
            "status": record.status.value if record.status else None,
            "quantity": record.quantity,
            "filled_quantity": record.filled_quantity,
            "remaining_quantity": record.remaining_quantity,
            "avg_fill_price": record.avg_fill_price,
            "commission": record.commission,
            "pnl": record.pnl,
            "realized_pnl": record.realized_pnl,
            "unrealized_pnl": record.unrealized_pnl,
            "rejection_reason": record.rejection_reason,
            "exchange": record.exchange,
            "sec_type": record.sec_type,
            "order_source": record.order_source.value if record.order_source else None,
            "position_effect": (
                record.position_effect.value
                if isinstance(record.position_effect, PositionEffect)
                else record.position_effect
            ),
            "position_side": record.position_side,
            "position_opened_at": (
                record.position_opened_at.isoformat()
                if record.position_opened_at is not None
                else None
            ),
            "entry_order_links": record.entry_order_links,
            "entry_strategy_ids": record.entry_strategy_ids,
            "entry_strategy_names": record.entry_strategy_names,
            "strategy": record.strategy,
            "strategy_name": record.strategy_name,
            "rule_id": record.rule_id,
            "parent_order_id": record.parent_order_id,
            "metrics_owner_id": record.metrics_owner_id,
            "deployment_id": record.deployment_id,
            "pnl_estimated": False,
            "timestamp": event_time.isoformat(),
        }
        exit_reason_semantic = resolve_exit_reason_semantic(record)
        if exit_reason_semantic is not None:
            payload["exit_reason_semantic"] = exit_reason_semantic
        raw_payload = record.raw_payload
        if isinstance(raw_payload, Mapping):
            signal_id = _extract_signal_id(raw_payload)
            if signal_id is None:
                metadata = raw_payload.get("metadata")
                if isinstance(metadata, Mapping):
                    signal_id = _extract_signal_id(metadata)
            if signal_id is not None:
                payload["signal_id"] = signal_id
        return payload

    def _channel(self, name: str) -> str:
        if self._settings.redis_channel_prefix:
            return f"{self._settings.redis_channel_prefix}{name}"
        return name

