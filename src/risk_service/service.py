"""Risk service orchestration layer built on top of the risk engine."""

from __future__ import annotations

from src.native_strategy_owners import screener_binding_owner

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import partial
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4
from typing import (
    Any,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Literal,
    Mapping,
    MutableMapping,
    Protocol,
    Sequence,
)

import httpx
from redis.exceptions import RedisError

from ati_shared_sdk.common.market_data.aggregation import normalize_interval_token
from ati_shared_sdk.common.market_hours import is_market_open, next_market_open
from sqlalchemy.exc import IntegrityError

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.market_data.bootstrap import (
    MarketDataSubscriptionBootstrapper,
    SubscriptionEnsureResult,
    SubscriptionReleaseResult,
)
from ati_shared_sdk.common.market_data.metrics import SubscriptionHealthMetrics
from ati_shared_sdk.common.market_data.api import (
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
)
from ati_shared_sdk.common.order_runner import (
    ExecutionQuote,
    ExitExecutionIntent,
    build_exit_execution_plan,
)
from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
from ati_shared_sdk.common.orders import OrderSource, OrderStatus, OrderType
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.common.risk.engine import (
    OrderEvaluationContext,
    PositionRiskContext,
    RiskDecision,
    RiskEngine,
    RiskPositionExecutionPolicy,
)
from ati_shared_sdk.common.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel, RiskRule
from ati_shared_sdk.common.risk.repository import RiskRuleRepository
from ati_shared_sdk.common.strategy_orders_api import (
    OrderSubmissionRequest,
    OrdersClientError,
    OrdersClientResponseError,
    OrdersClientUnavailable,
)
from ati_shared_sdk.common.audit import AuditEventReporter
from .account_execution_settings import AccountExecutionSettingsStore, ExecutionSettingsError
from .config import RiskServiceSettings
from .live_position_orders import LivePositionOrders
from .position_protection import BROKER, MANUAL_RECORD, STOP_REASONS, PositionProtection, is_copilot_protection, trailing_points
from .spec_runtime import (
    SpecEEStateStore,
    SpecRiskRuntimeRegistry,
    SpecRuntimeRecord,
    evaluate_exit_v2,
    evaluate_position_risk_v2,
    _record_has_strategy_ee,
)
from .session_risk import NoOvernightPositionSupervisor
from .state import ATR_WARMUP_PERIODS, PositionState, PriceState, RiskStateStore, compute_unrealized_pnl, normalize_position_market_price

LOGGER = logging.getLogger(__name__)

_REVERSE_SIGNAL_POLICIES = {"ignore", "reduce_only", "close_only", "reduce_then_close"}
_AUTO_INACTIVE_ZOMBIE_REASON = "Auto-inactive: zombie order"
_EXECUTION_PREFETCH_TIMEOUT_SECONDS = 0.75
_EXECUTION_PREFETCH_INTERVAL_SECONDS = 2.0
_EXECUTION_POLICY_VALID_SECONDS = 5.0
_EXECUTION_PREFETCH_MAX_TASKS = 16
_EXECUTION_PREFETCH_MAX_ENTRIES = 512


@dataclass(slots=True)
class _PositionExecutionCacheEntry:
    refresh_after: float
    verified_until: float = 0.0
    scope: str | None = None
    policy: RiskPositionExecutionPolicy | None = None


@dataclass(slots=True)
class _SubscriptionCacheEntry:
    """Cached subscription metadata tracked by the risk service."""

    rule_ids: set[str] = field(default_factory=set)
    symbol_state: Mapping[str, Any] | None = None
    subscribers: list[dict[str, Any]] = field(default_factory=list)
    dom_subscribers: list[dict[str, Any]] = field(default_factory=list)
    ticker_subscribers: list[dict[str, Any]] = field(default_factory=list)
    latest_price_subscribers: list[dict[str, Any]] = field(default_factory=list)
    bar_subscribers: list[dict[str, Any]] = field(default_factory=list)

__all__ = [
    "RiskRuleConflictError",
    "RiskService",
    "RiskPerformanceSnapshot",
    "RulePerformance",
]


class RiskRuleConflictError(RuntimeError):
    """Raised when attempting to register two rules for the same symbol."""

    def __init__(self, symbol: str, conflicting_rule_id: str) -> None:
        self.symbol = symbol
        self.conflicting_rule_id = conflicting_rule_id
        message = (
            f"Symbol {symbol!r} is already assigned to risk rule {conflicting_rule_id!r}"
        )
        super().__init__(message)


def _is_auto_inactive_zombie_reason(reason: str | None) -> bool:
    text = str(reason or "").strip().lower()
    if not text:
        return False
    return _AUTO_INACTIVE_ZOMBIE_REASON.lower() in text


class Publisher(Protocol):  # pragma: no cover - typing protocol
    async def publish(self, channel: str, message: Mapping[str, object]) -> int:  # noqa: D401
        """Publish a message to the configured Redis channel."""


class OrdersClient(Protocol):  # pragma: no cover - typing protocol
    async def strategy_positions(self, symbol: str) -> Mapping[str, Any]: ...
    async def list_orders(self, params: Mapping[str, Any]) -> Mapping[str, object]:  # noqa: D401
        """List orders from the downstream orders service."""

    async def submit_order(
        self, submission: "OrderSubmissionRequest"
    ) -> Mapping[str, object]:  # noqa: D401
        """Submit an order to the downstream orders service."""

    async def cancel_order(
        self,
        *,
        id: int | None = None,
        adapter_order_id: str | None = None,
        client_order_id: str | None = None,
        reason: str | None = None,
    ) -> Mapping[str, object]:  # noqa: D401
        """Cancel an order through the downstream orders service."""

class AccountClientProtocol(Protocol):  # pragma: no cover - typing protocol
    async def fetch_positions(self, *, refresh: bool = False) -> Any:  # noqa: D401
        """Fetch account positions from the Account service."""


@dataclass(slots=True)
class RulePerformance:
    """Aggregated metrics for a single rule."""

    id: str
    event_count: int = 0
    last_event_at: datetime | None = None
    level_counts: Counter[RiskEventLevel] = field(default_factory=Counter)
    action_counts: Counter[RiskActionType] = field(default_factory=Counter)
    metric_totals: MutableMapping[str, float] = field(default_factory=dict)

    @property
    def rule_id(self) -> str:
        """Backward-compatible alias for :attr:`id`."""

        return self.id

    def observe(self, event: RiskEvent, *, tracked_metrics: Sequence[str]) -> Mapping[str, float]:
        self.event_count += 1
        if self.last_event_at is None or event.created_at > self.last_event_at:
            self.last_event_at = event.created_at
        self.level_counts[event.level] += 1
        for action in event.actions:
            self.action_counts[action.action] += 1
        increments: dict[str, float] = {}
        if event.metrics:
            for key in tracked_metrics:
                value = event.metrics.get(key)
                if isinstance(value, (int, float)):
                    amount = float(value)
                    self.metric_totals[key] = self.metric_totals.get(key, 0.0) + amount
                    increments[key] = increments.get(key, 0.0) + amount
        return increments


@dataclass(slots=True)
class RiskPerformanceSnapshot:
    """Summary statistics collected from emitted risk events."""

    total_events: int
    events_by_level: Mapping[str, int]
    actions: Mapping[str, int]
    last_event_at: datetime | None
    tracked_metrics: Mapping[str, float]
    rule_metrics: Mapping[str, RulePerformance]


@dataclass(slots=True)
class ExitSymbolStats:
    """Runtime counters for Exit Engine observability per symbol."""

    strategy_signals_processed: int = 0
    exit_price_updates: int = 0
    risk_events: int = 0
    triggered_orders: int = 0
    intercepted_orders: int = 0
    blocked_orders: int = 0


@dataclass(slots=True)
class StrategyTargetState:
    """Latest per-strategy target position for one symbol."""

    strategy_id: str
    symbol: str
    target_position: float
    updated_at: datetime
    action: str


@dataclass(slots=True)
class _SpecPositionManagementCacheEntry:
    """Cached attribution used to arbitrate spec EE vs legacy asset EE."""

    identities: tuple[str, ...]
    refreshed_at: datetime
    source: str
    opened_at: datetime | None = None
    position_signature: tuple[str, float, float, str | None, int | None] | None = None


@dataclass(slots=True)
class _ProtectiveStopState:
    symbol: str
    account: str | None
    side: OrderSide
    quantity: float
    stop_price: float | None
    client_order_id: str | None
    order_id: int | None
    submitted_at: datetime
    updated_at: datetime
    managed_broker_stop: bool = False


@dataclass(slots=True)
class _TakeProfitTargetState:
    symbol: str
    account: str | None
    side: OrderSide
    quantity: float
    target_price: float
    client_order_id: str | None
    order_id: int | None
    submitted_at: datetime
    updated_at: datetime


@dataclass(slots=True)
class _OrderRunnerExitState:
    plan_id: str
    intent_id: str
    symbol: str
    account: str | None
    side: OrderSide
    quantity: float
    attempt: int
    order_id: int | None
    client_order_id: str | None
    limit_price: float | None
    submitted_at: datetime
    updated_at: datetime


@dataclass(slots=True)
class _OrderRunnerExecutionAudit:
    plan_id: str
    intent_id: str | None
    order_spec_id: str | None
    symbol: str
    target_stop_price: float | None
    planned_limit_price: float | None
    pre_exit_price: float | None
    trigger_price: float | None
    attempt: int
    status: str
    fallback_used: bool = False
    shadow: bool = False
    review_required: bool = False
    order_id: int | None = None
    client_order_id: str | None = None
    filled_price: float | None = None
    filled_quantity: float | None = None
    realized_slippage_ticks: float | None = None
    tick_size: float | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def as_dict(self) -> dict[str, Any]:
        return {
            "planId": self.plan_id,
            "intentId": self.intent_id,
            "orderSpecId": self.order_spec_id,
            "symbol": self.symbol,
            "targetStopPrice": self.target_stop_price,
            "plannedLimitPrice": self.planned_limit_price,
            "preExitPrice": self.pre_exit_price,
            "triggerPrice": self.trigger_price,
            "attempt": self.attempt,
            "status": self.status,
            "fallbackUsed": self.fallback_used,
            "shadow": self.shadow,
            "reviewRequired": self.review_required,
            "orderId": self.order_id,
            "clientOrderId": self.client_order_id,
            "filledPrice": self.filled_price,
            "filledQuantity": self.filled_quantity,
            "realizedSlippageTicks": self.realized_slippage_ticks,
            "tickSize": self.tick_size,
            "createdAt": self.created_at.isoformat(),
            "updatedAt": self.updated_at.isoformat(),
        }


@dataclass(slots=True)
class _PendingExitAction:
    event: RiskEvent
    action: RiskAction


class RiskPerformanceTracker:
    """In-memory accumulator for risk service performance statistics."""

    def __init__(self, *, history_limit: int, tracked_metrics: Sequence[str]):
        self._history: deque[RiskEvent] = deque(maxlen=history_limit)
        self._tracked_metrics: tuple[str, ...] = tuple(tracked_metrics)
        self._rule_metrics: dict[str, RulePerformance] = {}
        self._events_by_level: Counter[RiskEventLevel] = Counter()
        self._actions: Counter[RiskActionType] = Counter()
        self._metric_totals: dict[str, float] = {key: 0.0 for key in self._tracked_metrics}
        self._last_event_at: datetime | None = None
        self._total_events = 0

    def observe(self, events: Iterable[RiskEvent]) -> None:
        for event in events:
            self._history.append(event)
            self._total_events += 1
            self._events_by_level[event.level] += 1
            if self._last_event_at is None or event.created_at > self._last_event_at:
                self._last_event_at = event.created_at
            rule_stats = self._rule_metrics.setdefault(
                event.rule_id,
                RulePerformance(
                    id=event.rule_id,
                    metric_totals={key: 0.0 for key in self._tracked_metrics},
                ),
            )
            increments = rule_stats.observe(event, tracked_metrics=self._tracked_metrics)
            for action in event.actions:
                self._actions[action.action] += 1
            for key, amount in increments.items():
                self._metric_totals[key] = self._metric_totals.get(key, 0.0) + amount

    def recent_events(self, limit: int | None = None) -> Sequence[RiskEvent]:
        events = list(self._history)
        if limit is not None:
            events = events[-limit:]
        return tuple(reversed(events))

    def recent_events_for_rule(
        self,
        rule_id: str,
        *,
        limit: int | None = None,
        action_filter: RiskActionType | None = None,
    ) -> Sequence[RiskEvent]:
        if limit is not None and limit <= 0:
            return ()

        matched: list[RiskEvent] = []
        remaining = limit
        for event in reversed(self._history):
            if event.rule_id != rule_id:
                continue
            if action_filter is not None and not any(
                action.action == action_filter for action in event.actions
            ):
                continue
            matched.append(event)
            if remaining is not None:
                remaining -= 1
                if remaining <= 0:
                    break

        return tuple(matched)

    def snapshot(self) -> RiskPerformanceSnapshot:
        return RiskPerformanceSnapshot(
            total_events=self._total_events,
            events_by_level={level.value: count for level, count in self._events_by_level.items()},
            actions={action.value: count for action, count in self._actions.items()},
            last_event_at=self._last_event_at,
            tracked_metrics={key: value for key, value in self._metric_totals.items()},
            rule_metrics=dict(self._rule_metrics),
        )


class RiskService:
    """Manage risk rules, evaluations, and event publication."""

    def __init__(
        self,
        settings: RiskServiceSettings | None = None,
        *,
        engine: RiskEngine | None = None,
        publisher: Publisher | None = None,
        repository: RiskRuleRepository | None = None,
        state_store: "RiskStateStore" | None = None,
        orders_client: OrdersClient | None = None,
        spec_runtime_registry: SpecRiskRuntimeRegistry | None = None,
        spec_ee_state_store: SpecEEStateStore | None = None,
        redis_manager: RedisClientManager | None = None,
        audit_reporter: AuditEventReporter | None = None,
    ) -> None:
        self.settings = settings or RiskServiceSettings()
        self.engine = engine or RiskEngine()
        self._publisher = publisher
        self._repository = repository
        if state_store is None:
            epsilon = self.engine.settings.position_epsilon
            state_store = RiskStateStore(position_epsilon=epsilon)
        self._state_store = state_store
        self._orders_client = orders_client
        self._account_client: AccountClientProtocol | None = None
        self._spec_runtime_registry = spec_runtime_registry
        self._spec_runtime_loader: Callable[[str], Awaitable[bool]] | None = None
        self._spec_runtime_market_loader: Callable[[str], Awaitable[bool]] | None = None
        self._spec_runtime_market_invalidate: Callable[[str], None] | None = None
        self._spec_runtime_snapshot_unavailable: set[str] = set()
        self._spec_runtime_read_failures: dict[str, tuple[datetime, int]] = {}
        self._spec_ee_state_store = spec_ee_state_store
        self._redis_manager = redis_manager
        self._execution_settings_degraded = False
        self._position_execution_policy_cache: dict[tuple[str, str, str], _PositionExecutionCacheEntry] = {}
        self._position_execution_prefetch: dict[tuple[str, str, str], asyncio.Task[None]] = {}
        self._position_execution_prefetch_stopping = False
        self._audit_reporter = audit_reporter
        self._tracker = RiskPerformanceTracker(
            history_limit=self.settings.event_history_limit,
            tracked_metrics=self.settings.performance_metric_keys,
        )
        self._lock = asyncio.Lock()
        self._order_queue_lock = asyncio.Lock()
        self._order_queue: deque[_PendingOrder] = deque()
        self._live_position_orders = LivePositionOrders()
        self._position_protection = PositionProtection(self)
        self._market_data_helper: MarketDataSubscriptionBootstrapper | None = None
        self._market_data_owner_id: str | None = None
        self._market_data_throttles: dict[str, float | None] = {}
        self._market_data_metadata_factory: (
            Callable[[str, str | None, frozenset[str]], Mapping[str, Any]] | None
        ) = None
        self._active_rule_subscriptions: dict[
            tuple[str, str | None], _SubscriptionCacheEntry
        ] = {}
        self._unsupported_rule_subscriptions: dict[
            tuple[str, str | None], str
        ] = {}
        self._subscription_metrics = SubscriptionHealthMetrics()
        self._subscription_refresh_task: asyncio.Task[None] | None = None
        self._subscription_refresh_requested = False
        self._market_subscription_runtime = None
        self._position_subscription_targets: set[tuple[str, str | None]] | None = None
        self._subscription_sync_lock = asyncio.Lock()
        self._missing_price_recovery_in_progress = False
        self._missing_price_recovery_after = float("-inf")
        self._exit_position_epsilon = max(
            0.0, float(getattr(self.settings, "exit_position_epsilon", 0.0) or 0.0)
        )
        self._exit_order_guard_seconds = max(
            1.0, float(getattr(self.settings, "exit_order_guard_seconds", 30.0) or 30.0)
        )
        self._exit_order_guard_stale_seconds = max(
            self._exit_order_guard_seconds,
            float(
                getattr(
                    self.settings,
                    "exit_order_guard_stale_seconds",
                    self._exit_order_guard_seconds,
                )
                or self._exit_order_guard_seconds
            ),
        )
        self._spec_take_profit_order_min_interval_seconds = max(
            1.0,
            float(
                getattr(
                    self.settings,
                    "spec_take_profit_order_min_interval_seconds",
                    15.0,
                )
                or 15.0
            ),
        )
        self._spec_take_profit_order_min_delta = max(
            0.0,
            float(getattr(self.settings, "spec_take_profit_order_min_delta", 0.25) or 0.0),
        )
        self._exit_cooldown_cache: dict[str, datetime] = {}
        self._alert_dedup_seconds = max(
            0.0, float(getattr(self.settings, "alert_dedup_seconds", 0.0) or 0.0)
        )
        self._alert_dedup_cache: dict[str, datetime] = {}
        self._disabled_symbols = frozenset(
            symbol.strip().upper()
            for symbol in getattr(self.settings, "disabled_symbols", ())
            if isinstance(symbol, str) and symbol.strip()
        )
        self._exit_symbol_stats: dict[str, ExitSymbolStats] = {}
        self._order_runner_exit_states: dict[str, _OrderRunnerExitState] = {}
        self._order_runner_execution_audit: dict[str, _OrderRunnerExecutionAudit] = {}
        self._exit_intents: deque[dict[str, Any]] = deque(
            maxlen=max(100, self.settings.event_history_limit * 4)
        )
        self._exit_logs: deque[dict[str, Any]] = deque(
            maxlen=max(100, self.settings.event_history_limit * 6)
        )
        self._exit_orders: deque[dict[str, Any]] = deque(
            maxlen=max(100, self.settings.event_history_limit * 4)
        )
        self._strategy_targets: dict[tuple[str, str], StrategyTargetState] = {}
        self._exit_summary_last_published_at: datetime | None = None
        self._exit_summary_last_signature: str | None = None
        self._exit_summary_position_evaluation_active = False
        self._intent_confirm_cache: dict[str, tuple[int, datetime]] = {}
        self._intent_window_cache: dict[str, deque[datetime]] = {}
        self._intent_cooldown_cache: dict[str, datetime] = {}
        self._strategy_entry_seen_at: dict[str, datetime] = {}
        self._reduce_order_guards: dict[str, _ReduceOrderGuard] = {}
        self._close_order_guards: dict[str, _CloseOrderGuard] = {}
        self._protective_stops: dict[str, _ProtectiveStopState] = {}
        self._take_profit_targets: dict[str, _TakeProfitTargetState] = {}
        self._market_closed_until: dict[str, datetime] = {}
        self._spec_position_cache: dict[
            tuple[str, str | None], _SpecPositionManagementCacheEntry
        ] = {}
        self._spec_position_refresh_tasks: dict[tuple[str, str | None], asyncio.Task[None]] = {}
        self._spec_position_cache_ttl = timedelta(seconds=60)
        self._position_recovery_lock = asyncio.Lock()
        self._position_recovery_attempted_at: dict[str, datetime] = {}
        self._position_restart_requested_at: dict[str, datetime] = {}
        self._session_risk_supervisor = NoOvernightPositionSupervisor(self)
        self._session_calendar_loader: Callable[..., Awaitable[Any]] | None = None
        self._session_runtime = None
        self._session_position_identity = None

    def request_session_review(self):
        if self._session_runtime is not None:
            self._session_runtime.notify()

    def session_positions_changed(self, positions):
        identity = frozenset((position.symbol, position.account, position.contract_id, position.local_symbol,
            position.quantity, position.avg_cost) for position in positions)
        if identity != self._session_position_identity:
            self._session_position_identity = identity
            if self._session_runtime is not None:
                self._session_runtime.signals.notify('risk.strategy.positions')

    def set_session_calendar_loader(self, loader: Callable[..., Awaitable[Any]] | None) -> None:
        self._session_calendar_loader = loader

    async def refresh_session_calendar(self, record: Any, symbol: str, timestamp: datetime) -> None:
        """Use a configured fixed clock, otherwise refresh broker sessions."""
        from ati_shared_sdk.common.session_risk import no_overnight_rule_params
        params = no_overnight_rule_params(record.risk_management_spec)
        if params is not None and params.get('fixedSession') is not None:
            record.metadata['sessionCalendarStatus'] = 'fixed_clock'
            return
        try:
            if self._session_calendar_loader is None:
                raise RuntimeError("BROKER_SESSION_PROVIDER_UNAVAILABLE")
            if not record.metadata.get("sessionCalendarSources"):
                raise RuntimeError("BROKER_SESSION_SOURCE_MISSING")
            rows = await self._session_calendar_loader(record, symbol, timestamp)
            other_rows = [row for row in record.metadata.get("sessionWindows") or []
                if isinstance(row, Mapping) and row.get("symbol")
                and str(row["symbol"]).upper() != symbol.upper()]
            record.metadata["sessionWindows"] = [*other_rows, *rows]
            record.metadata["sessionCalendarStatus"] = "broker_confirmed"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record.metadata["sessionWindows"] = [row for row in record.metadata.get("sessionWindows") or []
                if isinstance(row, Mapping) and row.get("symbol")
                and str(row["symbol"]).upper() != symbol.upper()]
            record.metadata["sessionCalendarStatus"] = "unavailable"
            self._append_exit_log(symbol=symbol, event="risk.no_overnight.calendar_unavailable",
                level="ERROR", details={"reason": str(exc)})

    async def _session_risk_position(self, event: RiskEvent) -> PositionState | None:
        metrics = event.metrics or {}
        matches = [position for position in await self._state_store.list_positions()
            if self._normalize_symbol(position.symbol) == self._normalize_symbol(event.symbol)
            and self._normalize_account(position.account) == self._normalize_account(metrics.get("account"))
            and (metrics.get("contract_id") is None or position.contract_id == metrics.get("contract_id"))
            and (not metrics.get("local_symbol") or position.local_symbol == metrics.get("local_symbol"))]
        return matches[0] if len(matches) == 1 else None

    async def enforce_no_overnight_positions(self, timestamp: datetime | None = None, *, discover=False) -> None:
        """Evaluate session boundaries even when the quote feed is silent."""
        await self._session_risk_supervisor.tick(timestamp, discover=discover)

    def set_publisher(self, publisher: Publisher | None) -> None:
        self._publisher = publisher

    def set_repository(self, repository: RiskRuleRepository | None) -> None:
        self._repository = repository

    def set_orders_client(self, client: OrdersClient | None) -> None:
        self._orders_client = client

    def set_account_client(self, client: AccountClientProtocol | None) -> None:
        self._account_client = client

    def set_spec_runtime_registry(self, registry: SpecRiskRuntimeRegistry | None) -> None:
        self._spec_runtime_registry = registry

    def set_spec_runtime_loader(
        self, loader: Callable[[str], Awaitable[bool]] | None,
        *, market_loader: Callable[[str], Awaitable[bool]] | None = None,
        invalidate_market_snapshot: Callable[[str], None] | None = None,
    ) -> None:
        """Set the authoritative Strategy Spec snapshot loader for Risk/EE rules."""

        self._spec_runtime_loader = loader
        self._spec_runtime_market_loader = market_loader
        self._spec_runtime_market_invalidate = invalidate_market_snapshot

    def invalidate_spec_runtime_market_snapshot(self, symbol: str) -> None:
        if self._spec_runtime_market_invalidate is not None:
            self._spec_runtime_market_invalidate(symbol)

    async def reload_spec_runtime_for_symbols(
        self, symbols: Collection[str],
    ) -> dict[str, bool]:
        """Replace Risk/EE runtime records from Strategy SPEC for each symbol.

        This is the explicit deployment-update path.  Strategy SPEC owns the
        authoritative effective projection, so Risk must fetch and replace its
        in-memory view instead of attempting to merge a version update locally.
        """

        loader = self._spec_runtime_loader
        if loader is None:
            raise RuntimeError("Strategy SPEC runtime loader is unavailable")
        normalized_symbols = tuple(
            dict.fromkeys(
                symbol
                for value in symbols
                if (symbol := self._normalize_symbol(value)) is not None
            )
        )
        if not normalized_symbols:
            raise ValueError("At least one symbol is required to reload Strategy SPEC runtime")
        refreshed: dict[str, bool] = {}
        for symbol in normalized_symbols:
            previous_targets = self._spec_atr_subscription_targets_for_symbol(symbol)
            previous_extended_hours = self._has_extended_hours_exit(symbol)
            invalidate = getattr(self, "_spec_runtime_market_invalidate", None)
            if invalidate is not None:
                invalidate(symbol)
            refreshed[symbol] = await loader(symbol)
            self._spec_runtime_snapshot_unavailable.discard(symbol)
            self._spec_runtime_read_failures.pop(symbol, None)
            if (previous_targets != self._spec_atr_subscription_targets_for_symbol(symbol)
                    or previous_extended_hours != self._has_extended_hours_exit(symbol)):
                self._request_market_data_refresh()
        self.request_session_review()
        return refreshed

    def set_spec_ee_state_store(self, store: SpecEEStateStore | None) -> None:
        self._spec_ee_state_store = store

    def set_audit_reporter(self, reporter: AuditEventReporter | None) -> None:
        self._audit_reporter = reporter

    def set_state_store(self, store: "RiskStateStore" | None) -> None:
        self._state_store = store

    def configure_market_data_helper(
        self,
        helper: MarketDataSubscriptionBootstrapper | None,
        *,
        owner_id: str | None = None,
        throttles: Mapping[str, float | None] | None = None,
        metadata_factory: Callable[[str, str | None, frozenset[str]], Mapping[str, Any]]
        | None = None,
    ) -> None:
        """Configure the bootstrapper used to manage market data subscriptions."""

        changed = helper is not self._market_data_helper or owner_id != self._market_data_owner_id
        self._market_data_helper = helper
        self._market_data_owner_id = owner_id
        self._market_data_throttles = dict(throttles or {})
        self._market_data_metadata_factory = metadata_factory
        if changed and self._market_subscription_runtime is not None:
            self._market_subscription_runtime.notify()

    def _build_subscription_metadata(
        self,
        symbol: str,
        timeframe: str | None,
        rule_ids: Collection[str],
        streams: Collection[str],
    ) -> Mapping[str, Any]:
        factory = self._market_data_metadata_factory
        payload = {}
        try:
            if factory is not None:
                payload = factory(symbol, timeframe, frozenset(rule_ids))
        except Exception:
            LOGGER.exception(
                "Market data metadata factory raised an exception",
                extra={
                    "event": "risk.market_data.metadata_failure",
                    "symbol": symbol,
                    "timeframe": timeframe or "",
                    "rule_count": len(rule_ids),
                },
            )
        metadata = ({str(key): value for key, value in payload.items() if value is not None}
                    if isinstance(payload, Mapping) else {})
        if self._has_extended_hours_exit(symbol) and set(streams) & {"latest_price", "bar", "bars"}:
            metadata["bar_use_rth"] = False
        return metadata

    @staticmethod
    def _coerce_bar_payloads(items: object) -> list[Mapping[str, object]]:
        """Convert historical bar response items into plain mappings."""

        if not isinstance(items, Iterable) or isinstance(items, (str, bytes, bytearray)):
            return []
        bars: list[Mapping[str, object]] = []
        for item in items:
            if isinstance(item, Mapping):
                bars.append(item)
                continue
            model_dump = getattr(item, "model_dump", None)
            if callable(model_dump):
                try:
                    payload = model_dump(mode="python")
                except TypeError:  # pragma: no cover - pydantic compatibility
                    payload = model_dump()
                if isinstance(payload, Mapping):
                    bars.append(payload)
        return bars

    @staticmethod
    def _normalize_atr_timeframe(value: object | None) -> str:
        normalized = normalize_interval_token(str(value or "5m"))
        return normalized or "5m"

    @staticmethod
    def _interval_seconds(value: str) -> int | None:
        match = re.match(r"^(?P<count>\d+)(?P<unit>m|h|d|w|mo|y)$", value)
        if match is None:
            return None
        count = int(match.group("count"))
        unit = match.group("unit")
        factor = {
            "m": 60,
            "h": 3600,
            "d": 86400,
            "w": 604800,
            "mo": 2592000,
            "y": 31536000,
        }.get(unit)
        if factor is None or count <= 0:
            return None
        return count * factor

    def _resolve_atr_subscription_spec(
        self,
        timeframe: object | None,
    ) -> tuple[str, str] | None:
        target_token = self._normalize_atr_timeframe(timeframe)
        target_seconds = self._interval_seconds(target_token)
        if target_seconds is None:
            return None
        return target_token, target_token

    def _rule_uses_atr(self, rule: RiskRule) -> bool:
        if (rule.rule_type or "").strip().lower() != "strategy_exit":
            return False
        config = self._resolve_effective_exit_config(rule)
        modes = (
            config.get("exit_mode"),
            config.get("stop_loss_mode"),
            config.get("take_profit_mode"),
        )
        return any(
            str(mode).strip().lower() in {"atr", "trail_atr", "trailing_atr"}
            for mode in modes
            if mode is not None
        )

    def _rule_atr_timeframe(self, rule: RiskRule) -> str | None:
        atr_params = rule.atr_params
        if isinstance(atr_params, Mapping):
            raw_value = atr_params.get("timeframe") or atr_params.get("bar_timeframe")
            if raw_value is not None:
                return self._normalize_atr_timeframe(raw_value)
        if not self._rule_uses_atr(rule):
            return None
        config = self._resolve_effective_exit_config(rule)
        return self._normalize_atr_timeframe(config.get("atr_timeframe"))

    def atr_targets_for_symbol_and_source(
        self,
        symbol: str,
        source_timeframe: str,
    ) -> tuple[str, ...]:
        normalized_source = self._normalize_atr_timeframe(source_timeframe)
        if not symbol:
            return tuple()
        targets: set[str] = set()
        for rule in self.engine.list_rules():
            if not rule.enabled or not rule.matches(symbol):
                continue
            target_timeframe = self._rule_atr_timeframe(rule)
            if target_timeframe is None:
                continue
            spec = self._resolve_atr_subscription_spec(target_timeframe)
            if spec is None:
                continue
            resolved_target, source_token = spec
            if source_token == normalized_source:
                targets.add(resolved_target)
        registry = self._spec_runtime_registry
        records = registry.records_for_symbol(symbol) if registry is not None else tuple()
        for record in records:
            target_timeframe = self._spec_ee_atr_timeframe(record)
            if target_timeframe is None:
                continue
            spec = self._resolve_atr_subscription_spec(target_timeframe)
            if spec is None:
                continue
            resolved_target, source_token = spec
            if source_token == normalized_source:
                targets.add(resolved_target)
        return tuple(sorted(targets))

    def _spec_ee_atr_timeframe(self, record: Any) -> str | None:
        """Return a SPEC EE ATR timeframe only when its rules actually use ATR."""

        exit_engine_spec = getattr(record, "exit_engine_spec", None)
        strategy_ee = (
            getattr(exit_engine_spec, "strategy_ee_spec", None)
            if exit_engine_spec is not None
            else None
        )
        if strategy_ee is None:
            return None
        layers = getattr(strategy_ee, "layers", None)
        for layer_name in ("risk", "profit", "state"):
            rules = getattr(layers, layer_name, ()) if layers is not None else ()
            for rule in rules or ():
                params = getattr(rule, "params", None)
                semantic = resolve_ee_rule_semantic(
                    getattr(rule, "type", None),
                    params if isinstance(params, Mapping) else None,
                )
                if getattr(rule, "enabled", False) and (
                    semantic in {"hard_stop.atr_multiple", "trailing_stop.atr", "take_profit.atr_multiple"}
                    or (semantic == "protection.staged" and any(
                        (stage.get("reference") or {}).get("mode") == "atr"
                        for stage in (params or {}).get("stages", []) if isinstance(stage, Mapping)))
                ):
                    runtime = getattr(strategy_ee, "runtime", None)
                    return self._normalize_atr_timeframe(
                        getattr(runtime, "timeframe", None)
                    )
        return None

    async def _spec_atr_value(self, record: Any, symbol: str, context=None) -> float | None:
        from ati_shared_sdk.common.ee_engine import extract_ee_atr_period
        timeframe = self._spec_ee_atr_timeframe(record)
        if timeframe is None or self._state_store is None:
            return None
        period = extract_ee_atr_period(record.exit_engine_spec)
        if context is not None and context.position_owner_id is not None:
            return await self._state_store.get_atr(symbol, timeframe, lookback=period,
                contract_id=context.contract_id, local_symbol=context.local_symbol if context.contract_id is None else None)
        return (await self._state_store.get_atr(symbol, timeframe) if period == 14 else
                await self._state_store.get_atr(symbol, timeframe, lookback=period))

    async def update_strategy_atr_bars(self, symbol, bars, *, source_timeframe, target_timeframe,
                                      contract_id=None, local_symbol=None):
        from ati_shared_sdk.common.ee_engine import extract_ee_atr_period
        periods = {14}
        if self._spec_runtime_registry is not None:
            periods.update(extract_ee_atr_period(record.exit_engine_spec)
                           for record in self._spec_runtime_registry.records_for_symbol(symbol)
                           if self._spec_ee_atr_timeframe(record) == target_timeframe)
        result = None
        for period in sorted(periods, reverse=True):
            value = await self._state_store.update_atr_from_bars(symbol, bars,
                source_timeframe=source_timeframe, target_timeframe=target_timeframe, lookback=period)
            if contract_id is not None or local_symbol:
                await self._state_store.update_atr_from_bars(symbol, bars,
                    source_timeframe=source_timeframe, target_timeframe=target_timeframe, lookback=period,
                    contract_id=contract_id, local_symbol=local_symbol)
            if period == 14:
                result = value
        return result

    def _atr_source_identity(self, value) -> dict[str, Any]:
        if hasattr(value, "model_dump"):
            value = value.model_dump()
        if not isinstance(value, Mapping):
            return {}
        return {"contract_id": self._to_int(value.get("contract_id") or value.get("contractId") or value.get("con_id")),
                "local_symbol": self._to_text(value.get("local_symbol") or value.get("localSymbol"))}

    def active_atr_timeframe_for_symbol(self, symbol: str) -> str | None:
        if not symbol:
            return None
        candidates = [
            rule
            for rule in self.engine.list_rules()
            if rule.enabled
            and rule.matches(symbol)
            and self._rule_atr_timeframe(rule) is not None
        ]
        if candidates:
            candidates.sort(
                key=lambda rule: (
                    1 if (rule.rule_type or "").strip().lower() == "strategy_exit" else 0,
                    rule.db_id or 0,
                ),
                reverse=True,
            )
            return self._rule_atr_timeframe(candidates[0])
        # The live-price subscriber asks this method for ATR before entering
        # the SPEC evaluator.  A deployment-owned Strategy EE therefore must
        # participate even when there is no legacy ``strategy_exit`` rule.
        registry = self._spec_runtime_registry
        records = registry.records_for_symbol(symbol) if registry is not None else tuple()
        spec_candidates = [
            (record, self._spec_ee_atr_timeframe(record))
            for record in records
        ]
        spec_candidates = [item for item in spec_candidates if item[1] is not None]
        if not spec_candidates:
            return None
        spec_candidates.sort(
            key=lambda item: self._parse_datetime_value(getattr(item[0], "activated_at", None))
            or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        return spec_candidates[0][1]

    def _atr_history_window(self, target_timeframe: str) -> timedelta:
        seconds = self._interval_seconds(target_timeframe)
        if seconds is None:
            return timedelta(days=1)
        from ati_shared_sdk.common.ee_engine import extract_ee_atr_period
        periods = [extract_ee_atr_period(record.exit_engine_spec)
                   for record in self._spec_runtime_registry.records()
                   if record.exit_engine_spec is not None] if self._spec_runtime_registry is not None else []
        bars_needed = max([14, *periods]) * ATR_WARMUP_PERIODS
        total_seconds = max(seconds * bars_needed, 3600)
        if total_seconds <= 86400:
            return timedelta(days=1)
        if total_seconds <= 7 * 86400:
            return timedelta(days=max(2, math.ceil(total_seconds / 86400)))
        return timedelta(weeks=max(2, math.ceil(total_seconds / 604800)))

    def _atr_subscription_duration(self, target_timeframe: str) -> str:
        window = self._atr_history_window(target_timeframe)
        days = max(1, math.ceil(window.total_seconds() / 86400))
        if days <= 7:
            return f"{days} D"
        weeks = max(1, math.ceil(days / 7))
        return f"{weeks} W"

    async def _seed_atr_from_subscription_cache(
        self,
        *,
        symbol: str,
        target_timeframe: str,
        source_timeframe: str,
    ) -> float | None:
        helper = self._market_data_helper
        store = self._state_store
        normalized_symbol = self._normalize_symbol(symbol)
        source_stream = self._normalize_timeframe(source_timeframe)
        if helper is None or store is None or normalized_symbol is None or source_stream is None:
            return None

        expected_subscription_id = f"{normalized_symbol}|{source_stream}"
        try:
            history_reader = getattr(helper, "list_subscription_history", None)
            subscriptions = (await history_reader(expected_subscription_id) if callable(history_reader)
                             else await helper.list_subscriptions())
        except MarketDataServiceUnavailable as exc:
            LOGGER.warning(
                "Subscription ATR seed unavailable for %s (%s): %s",
                normalized_symbol,
                target_timeframe,
                exc,
            )
            return None
        except Exception:
            LOGGER.exception(
                "Failed to read market-data subscriptions for ATR seed on %s (%s)",
                normalized_symbol,
                target_timeframe,
            )
            return None

        for subscription in subscriptions:
            raw_subscription_id = getattr(subscription, "subscription_id", None)
            subscription_id = str(raw_subscription_id).strip() if raw_subscription_id else ""
            if subscription_id.lower() != expected_subscription_id.lower():
                continue
            bars = self._coerce_bar_payloads(getattr(subscription, "historical_bars", None))
            if not bars:
                continue
            atr = await self.update_strategy_atr_bars(
                normalized_symbol,
                bars,
                source_timeframe=source_timeframe,
                target_timeframe=target_timeframe,
                **self._atr_source_identity(getattr(subscription, "symbol_state", None)),
            )
            if atr is not None:
                return atr
        return None

    async def _seed_atr_from_market_data(
        self,
        *,
        symbol: str,
        target_timeframe: str,
        source_timeframe: str,
    ) -> float | None:
        helper = self._market_data_helper
        store = self._state_store
        normalized_symbol = self._normalize_symbol(symbol)
        source_stream = self._normalize_timeframe(source_timeframe)
        if helper is None or store is None or normalized_symbol is None or source_stream is None:
            return None

        seeded = await self._seed_atr_from_subscription_cache(
            symbol=normalized_symbol,
            target_timeframe=target_timeframe,
            source_timeframe=source_timeframe,
        )
        if seeded is not None:
            return seeded

        end_at = datetime.now(timezone.utc)
        start_at = end_at - self._atr_history_window(target_timeframe)
        try:
            response = await helper.fetch_historical(
                symbol=normalized_symbol,
                timeframe=source_stream,
                start=start_at,
                end=end_at,
            )
        except MarketDataServiceUnavailable as exc:
            LOGGER.warning(
                "Historical ATR seed unavailable for %s (%s): %s",
                normalized_symbol,
                target_timeframe,
                exc,
            )
            return None
        except Exception:
            LOGGER.exception(
                "Failed to seed ATR from historical market data for %s (%s)",
                normalized_symbol,
                target_timeframe,
            )
            return None

        bars = self._coerce_bar_payloads(getattr(response, "items", None))
        if not bars:
            return None
        return await self.update_strategy_atr_bars(
            normalized_symbol,
            bars,
            source_timeframe=source_timeframe,
            target_timeframe=target_timeframe,
        )

    async def seed_atr(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
    ) -> float | None:
        target_timeframe = self._normalize_atr_timeframe(timeframe)
        spec = self._resolve_atr_subscription_spec(target_timeframe)
        if spec is None:
            return None
        resolved_target, source_timeframe = spec
        return await self._seed_atr_from_market_data(
            symbol=symbol,
            target_timeframe=resolved_target,
            source_timeframe=source_timeframe,
        )

    async def seed_daily_atr(
        self,
        *,
        symbol: str,
        timeframe: str | None = "1d",
    ) -> float | None:
        return await self.seed_atr(symbol=symbol, timeframe=timeframe)

    async def startup(self) -> None:
        async with self._lock:
            if self._repository is not None:
                rules = await self._repository.list_rules()
                self.engine.replace_rules(rules)
            disabled_rule_ids = await self._normalize_strategy_exit_enabled_rules_locked()
            if disabled_rule_ids:
                self._append_exit_log(
                    symbol=None,
                    event="exit.rules.normalized",
                    details={
                        "disabled_rule_ids": disabled_rule_ids,
                    },
                )

    @staticmethod
    def _spec_exit_market_session(record: SpecRuntimeRecord, symbol: str) -> str | None:
        return (record.metadata.get("exitMarketSessions") or {}).get(symbol.strip().upper())

    def _has_extended_hours_exit(self, symbol: str) -> bool:
        normalized_symbol = str(symbol or "").strip().upper()
        registry = getattr(self, "_spec_runtime_registry", None)
        return any(
            self._spec_exit_market_session(record, normalized_symbol) == "ETH"
            for record in registry.records_for_symbol(normalized_symbol)
        ) if registry is not None else False

    def _market_data_subscription_open(self, symbol: str, now: datetime | None = None) -> tuple[bool, datetime | None]:
        moment = now or datetime.now(timezone.utc)
        normalized_symbol = str(symbol or "").strip().upper()
        extended_hours = self._has_extended_hours_exit(normalized_symbol)
        crypto_sec_type = None
        if "/" in normalized_symbol:
            crypto_sec_type = (
                "CRYPTO_PERPETUAL"
                if ":" in normalized_symbol
                else "CRYPTO_SPOT"
            )
        market_open = is_market_open(
            moment,
            symbol=symbol,
            sec_type=crypto_sec_type,
            extended_hours=extended_hours,
        )
        if market_open:
            return True, None
        next_open = next_market_open(
            moment,
            symbol=symbol,
            sec_type=crypto_sec_type,
            extended_hours=extended_hours,
        )
        if next_open.tzinfo is None:
            next_open = next_open.replace(tzinfo=timezone.utc)
        else:
            next_open = next_open.astimezone(timezone.utc)
        return False, next_open

    def _record_closed_subscription_window(self, symbol: str, next_open: datetime | None) -> bool:
        symbol_key = symbol.strip().upper()
        if not symbol_key:
            return True
        now = datetime.now(timezone.utc)
        cached_until = self._market_closed_until.get(symbol_key)
        should_log = True
        if (
            cached_until is not None
            and cached_until > now
            and next_open is not None
            and abs((cached_until - next_open).total_seconds()) < 1.0
        ):
            should_log = False
        if next_open is not None:
            self._market_closed_until[symbol_key] = next_open
        return should_log

    async def _normalize_strategy_exit_enabled_rules_locked(self) -> list[str]:
        enabled_rules_by_symbol: dict[str, list[RiskRule]] = {}
        for rule in self.engine.list_rules():
            if (rule.rule_type or "").strip().lower() != "strategy_exit":
                continue
            if not rule.enabled:
                continue
            normalized_symbol = self._normalize_symbol(rule.symbol)
            if not normalized_symbol:
                continue
            enabled_rules_by_symbol.setdefault(normalized_symbol, []).append(rule)
        disabled_rule_ids: list[str] = []
        for rules in enabled_rules_by_symbol.values():
            if len(rules) <= 1:
                continue
            keep = max(
                rules,
                key=lambda candidate: (
                    1
                    if str(
                        self._extract_exit_config_from_notes(candidate.notes).get("template_id")
                        or ""
                    ).strip()
                    else 0,
                    candidate.db_id if candidate.db_id is not None else -1,
                    str(candidate.id),
                ),
            )
            for candidate in rules:
                if candidate.id == keep.id:
                    continue
                pending = replace(candidate, enabled=False)
                deactivated = pending
                if self._repository is not None:
                    deactivated = await self._repository.upsert_rule(pending)
                self.engine.upsert_rule(deactivated)
                disabled_rule_ids.append(deactivated.id)
        return disabled_rule_ids

    def record_subscription_failure(self) -> None:
        """Record a failed attempt to establish a market data subscription."""

        self._subscription_metrics.record_failure()

    def record_subscription_retry(self) -> None:
        """Record a retry attempt for market data subscriptions."""

        self._subscription_metrics.record_retry()

    def service_health_metrics(self) -> Mapping[str, int]:
        """Expose aggregated counters used for monitoring the service health."""

        metrics = dict(self._subscription_metrics.snapshot())
        metrics.update(
            {
                "active_subscriptions": len(self._active_rule_subscriptions),
                "market_data_helper_configured": int(self._market_data_helper is not None),
                "market_data_restore_inflight": int(self._subscription_sync_lock.locked()),
                "position_subscription_targets": len(
                    self._position_subscription_targets or ()
                ),
                "unsupported_subscriptions": len(
                    self._unsupported_rule_subscriptions
                ),
            }
        )
        return metrics

    def _stats_for_symbol(self, symbol: str | None) -> ExitSymbolStats:
        key = self._normalize_symbol(symbol) or "UNKNOWN"
        stats = self._exit_symbol_stats.get(key)
        if stats is None:
            stats = ExitSymbolStats()
            self._exit_symbol_stats[key] = stats
        return stats

    def _append_exit_log(
        self,
        *,
        symbol: str | None,
        event: str,
        level: str = "INFO",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": self._normalize_symbol(symbol),
            "event": event,
            "level": level.upper(),
            "details": dict(details or {}),
        }
        self._exit_logs.append(payload)

    async def _aggregate_target_position(self, symbol: str) -> float:
        normalized = self._normalize_symbol(symbol) or symbol
        async with self._lock:
            values = [
                state.target_position
                for (item_symbol, _), state in self._strategy_targets.items()
                if item_symbol == normalized
            ]
        return float(sum(values))

    async def _apply_target_position_intent(
        self,
        *,
        symbol: str,
        strategy_id: str,
        target_position: float,
        action: str,
    ) -> None:
        normalized_symbol = self._normalize_symbol(symbol) or symbol
        async with self._lock:
            self._strategy_targets[(normalized_symbol, strategy_id)] = StrategyTargetState(
                strategy_id=strategy_id,
                symbol=normalized_symbol,
                target_position=float(target_position),
                updated_at=datetime.now(timezone.utc),
                action=action,
            )
        aggregate_target = await self._aggregate_target_position(normalized_symbol)
        store = self._state_store
        position = await store.get_position(normalized_symbol) if store is not None else None
        current_position = position.quantity if position is not None else 0.0
        if abs(current_position) <= self._exit_position_epsilon:
            return

        if math.copysign(1.0, current_position) == math.copysign(1.0, aggregate_target):
            if abs(aggregate_target) >= abs(current_position):
                return
            reduce_qty = abs(current_position) - abs(aggregate_target)
            if reduce_qty <= self._exit_position_epsilon:
                return
            side = OrderSide.SELL if current_position > 0 else OrderSide.BUY
            event = RiskEvent(
                rule_id=f"target:{normalized_symbol}",
                symbol=normalized_symbol,
                message="Aggregated target requires position reduction",
                level=RiskEventLevel.WARNING,
                created_at=datetime.now(timezone.utc),
                metrics={
                    "current_position": float(current_position),
                    "target_position": float(aggregate_target),
                    "reduce_quantity": float(reduce_qty),
                },
                actions=(
                    RiskAction(
                        action=RiskActionType.REDUCE_POSITION,
                        symbol=normalized_symbol,
                        side=side,
                        quantity=float(reduce_qty),
                        description=f"target_reduce:{action}",
                    ),
                ),
            )
            await self._handle_events((event,))
            return

        side = OrderSide.SELL if current_position > 0 else OrderSide.BUY
        event = RiskEvent(
            rule_id=f"target:{normalized_symbol}",
            symbol=normalized_symbol,
            message="Aggregated target requires flattening opposite exposure",
            level=RiskEventLevel.WARNING,
            created_at=datetime.now(timezone.utc),
            metrics={
                "current_position": float(current_position),
                "target_position": float(aggregate_target),
            },
            actions=(
                RiskAction(
                    action=RiskActionType.CLOSE_POSITION,
                    symbol=normalized_symbol,
                    side=side,
                    quantity=float(abs(current_position)),
                    description=f"target_flatten:{action}",
                ),
            ),
        )
        await self._handle_events((event,))

    @staticmethod
    def _is_immediate_exit_intent(action: str) -> bool:
        token = (action or "").strip().lower()
        return token in {
            "reverse_signal",
            "reverse",
            "close",
            "close_position",
            "flatten",
            "exit",
            "exit_now",
        }

    @staticmethod
    def _extract_exit_config_from_notes(notes: str | None) -> dict[str, Any]:
        if not isinstance(notes, str):
            return {}
        text = notes.strip()
        if not text.startswith("exit_config:"):
            return {}
        raw = text.split(":", 1)[1].strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}

    def _resolve_strategy_exit_rule(
        self,
        rule: RiskRule,
        template_settings: Mapping[str, Any] | None,
    ) -> RiskRule | None:
        if (rule.rule_type or "").strip().lower() != "strategy_exit":
            return None
        if not template_settings:
            return None
        template_id = str(
            self._extract_exit_config_from_notes(rule.notes).get("template_id") or ""
        ).strip()
        template_settings_by_id = (
            {template_id: dict(template_settings)}
            if template_id
            else {}
        )
        resolved_exit_config = self._resolve_effective_exit_config(
            rule,
            template_settings_by_id,
        )
        if not resolved_exit_config:
            return None
        resolved_notes = f"exit_config: {json.dumps(resolved_exit_config, ensure_ascii=False)}"
        updated_rule = replace(
            rule,
            stop_loss_offset=self._to_float(resolved_exit_config.get("stop_loss_offset")),
            take_profit_offset=self._to_float(resolved_exit_config.get("take_profit_offset")),
            stop_loss_price=self._to_float(resolved_exit_config.get("stop_loss_price")),
            take_profit_price=self._to_float(resolved_exit_config.get("take_profit_price")),
            notes=resolved_notes,
        )
        if updated_rule == rule:
            return None
        return updated_rule

    async def _resolve_strategy_exit_control(
        self,
        *,
        symbol: str,
        strategy_id: str,
    ) -> dict[str, Any]:
        normalized = self._normalize_symbol(symbol)
        if not normalized:
            return {}
        strategy_token = self._normalize_strategy_exit_identity(strategy_id)
        async with self._lock:
            candidates = [
                rule
                for rule in self.engine.list_rules()
                if (rule.rule_type or "").strip().lower() == "strategy_exit"
                and self._normalize_symbol(rule.symbol) == normalized
            ]
        if not candidates:
            return {}
        candidates.sort(
            key=lambda rule: (1 if rule.enabled else 0, rule.db_id or 0),
            reverse=True,
        )
        active: RiskRule | None = None
        if strategy_token is not None:
            active = next(
                (
                    item
                    for item in candidates
                    if item.enabled
                    and self._rule_matches_strategy_exit_identity(item, strategy_token)
                ),
                None,
            )
        if active is None:
            active = next((item for item in candidates if item.enabled), None)
        if active is None and strategy_token is not None:
            active = next(
                (
                    item
                    for item in candidates
                    if self._rule_matches_strategy_exit_identity(item, strategy_token)
                ),
                None,
            )
        if active is None:
            active = candidates[0]
        config = self._extract_exit_config_from_notes(active.notes)
        if not isinstance(config, dict):
            return {}
        return config

    @staticmethod
    def _normalize_strategy_exit_identity(value: Any) -> str | None:
        text = str(value or "").strip().lower()
        return text or None

    def _rule_matches_strategy_exit_identity(
        self,
        rule: RiskRule,
        strategy_identity: str,
    ) -> bool:
        target = self._normalize_strategy_exit_identity(strategy_identity)
        if target is None:
            return False
        config = self._extract_exit_config_from_notes(rule.notes)
        candidates = [
            config.get("strategy_id"),
            config.get("metrics_owner_id"),
            config.get("strategy_name"),
            self._strategy_id_from_rule(rule.id),
        ]
        for candidate in candidates:
            if self._normalize_strategy_exit_identity(candidate) == target:
                return True
        return False

    @staticmethod
    def _to_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return number

    @staticmethod
    def _to_int(value: Any) -> int | None:
        if value is None:
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number

    @staticmethod
    def _to_bool(value: Any, *, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            token = value.strip().lower()
            if token in {"1", "true", "yes", "on"}:
                return True
            if token in {"0", "false", "no", "off"}:
                return False
        return default

    @staticmethod
    def _to_text(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @staticmethod
    def _resolve_exit_mode_token(
        rule_value: Any,
        template_value: Any,
        *,
        default: str,
    ) -> str:
        token = str(rule_value or "").strip().lower()
        if not token or token == "inherit":
            template_token = str(template_value or "").strip().lower()
            return template_token or default
        return token

    @staticmethod
    def _effective_exit_scalar(
        raw_mode: str,
        resolved_mode: str,
        *,
        rule_value: Any,
        template_value: Any,
        expected_mode: str,
    ) -> float | None:
        if resolved_mode != expected_mode:
            return None
        if raw_mode in {"", "inherit"}:
            return RiskService._to_float(template_value)
        return RiskService._to_float(rule_value)

    def _template_settings_by_id(self) -> dict[str, dict[str, Any]]:
        return {
            str(candidate.id): self._extract_exit_config_from_notes(candidate.notes)
            for candidate in self.engine.list_rules()
            if (candidate.rule_type or "").strip().lower() == "exit_template"
        }

    def _resolve_effective_exit_config(
        self,
        rule: RiskRule,
        template_settings_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if (rule.rule_type or "").strip().lower() != "strategy_exit":
            return {}
        exit_config = self._extract_exit_config_from_notes(rule.notes)
        if not exit_config:
            return {}

        templates = template_settings_by_id or self._template_settings_by_id()
        template_id = str(exit_config.get("template_id") or "").strip()
        template = dict(templates.get(template_id) or {})

        raw_exit_mode = str(exit_config.get("exit_mode") or "").strip().lower()
        raw_stop_mode = str(exit_config.get("stop_loss_mode") or "").strip().lower()
        raw_take_mode = str(exit_config.get("take_profit_mode") or "").strip().lower()
        raw_atr_timeframe = str(exit_config.get("atr_timeframe") or "").strip().lower()

        effective_atr_timeframe = (
            template.get("atr_timeframe")
            if raw_atr_timeframe in {"", "inherit"}
            else exit_config.get("atr_timeframe")
        )

        resolved = dict(exit_config)
        resolved["template_id"] = template_id or None
        resolved["exit_mode"] = self._resolve_exit_mode_token(
            raw_exit_mode,
            template.get("exit_mode"),
            default="strategy_exit",
        )
        resolved["atr_timeframe"] = self._normalize_atr_timeframe(effective_atr_timeframe)
        resolved["stop_loss_mode"] = self._resolve_exit_mode_token(
            raw_stop_mode,
            template.get("stop_loss_mode"),
            default="offset",
        )
        resolved["take_profit_mode"] = self._resolve_exit_mode_token(
            raw_take_mode,
            template.get("take_profit_mode"),
            default="rr",
        )
        resolved["stop_loss_price"] = self._effective_exit_scalar(
            raw_stop_mode,
            resolved["stop_loss_mode"],
            rule_value=rule.stop_loss_price,
            template_value=template.get("stop_loss_price"),
            expected_mode="fixed_price",
        )
        resolved["take_profit_price"] = self._effective_exit_scalar(
            raw_take_mode,
            resolved["take_profit_mode"],
            rule_value=rule.take_profit_price,
            template_value=template.get("take_profit_price"),
            expected_mode="fixed_price",
        )
        resolved["stop_loss_offset"] = self._effective_exit_scalar(
            raw_stop_mode,
            resolved["stop_loss_mode"],
            rule_value=rule.stop_loss_offset,
            template_value=template.get("stop_loss_offset"),
            expected_mode=resolved["stop_loss_mode"],
        )
        resolved["take_profit_offset"] = self._effective_exit_scalar(
            raw_take_mode,
            resolved["take_profit_mode"],
            rule_value=rule.take_profit_offset,
            template_value=template.get("take_profit_offset"),
            expected_mode=resolved["take_profit_mode"],
        )

        for key in (
            "trailing_enabled",
            "trailing_offset",
            "break_even_enabled",
            "break_even_trigger_r",
            "partial_take_profits",
            "exit_cooldown_seconds",
            "strategy_signal_exit_enabled",
            "dom_signal_exit_enabled",
            "candle_signal_exit_enabled",
            "reverse_signal_policy",
            "reverse_signal_min_hold_seconds",
            "reverse_signal_cooldown_seconds",
            "reverse_signal_confirm_ticks",
            "reverse_signal_max_triggers_per_window",
            "reverse_signal_window_seconds",
            "reverse_signal_min_favorable_pnl",
        ):
            resolved[key] = (
                exit_config.get(key)
                if exit_config.get(key) is not None
                else template.get(key)
            )
        return resolved

    def _resolve_summary_exit_prices(
        self,
        *,
        rule: RiskRule | None,
        exit_config: Mapping[str, Any],
        position: Any,
        price: Any,
        atr_value: float | None,
    ) -> tuple[float | None, float | None]:
        if rule is None and not exit_config:
            return None, None

        position_qty = float(position.quantity) if position is not None else 0.0
        direction = 1.0 if position_qty > 0 else -1.0 if position_qty < 0 else 1.0
        base_price = (
            self._to_float(position.avg_cost if position is not None else None)
            or self._to_float(price.best_price() if price is not None else None)
        )
        exit_mode = str(exit_config.get("exit_mode") or "").strip().lower()
        stop_mode = str(exit_config.get("stop_loss_mode") or "").strip().lower()
        take_mode = str(exit_config.get("take_profit_mode") or "").strip().lower()

        stop_price = (
            self._to_float(exit_config.get("stop_loss_price"))
            if stop_mode == "fixed_price"
            else None
        )
        take_price = (
            self._to_float(exit_config.get("take_profit_price"))
            if take_mode == "fixed_price"
            else None
        )
        stop_offset = (
            self._to_float(exit_config.get("stop_loss_offset"))
            if stop_mode in {"offset", "atr"}
            else None
        )
        take_offset = (
            self._to_float(exit_config.get("take_profit_offset"))
            if take_mode in {"offset", "atr", "rr"}
            else None
        )

        stop_distance = abs(stop_offset) if stop_offset is not None else None
        take_distance = abs(take_offset) if take_offset is not None else None
        uses_atr_for_stop = stop_mode == "atr"
        uses_atr_for_take = take_mode == "atr"

        if stop_price is None and base_price is not None:
            if uses_atr_for_stop and atr_value is not None:
                stop_price = base_price - direction * atr_value * (stop_distance or 1.0)
            elif not uses_atr_for_stop and stop_distance is not None:
                stop_price = base_price - direction * stop_distance

        if take_price is None and base_price is not None:
            if uses_atr_for_take and atr_value is not None:
                take_price = base_price + direction * atr_value * (take_distance or 1.0)
            elif not uses_atr_for_take and take_mode == "rr" and stop_price is not None:
                risk_unit = abs(base_price - stop_price)
                take_price = base_price + direction * risk_unit * (take_distance or 2.0)
            elif take_mode == "offset" and take_distance is not None:
                take_price = base_price + direction * take_distance

        if (
            exit_mode in {"trail_atr", "trailing_atr"}
            and atr_value is not None
            and atr_value > 0
            and abs(position_qty) > 1e-9
            and rule is not None
        ):
            summary_rule = rule
            if (rule.rule_type or "").strip().lower() == "strategy_exit":
                summary_rule = replace(
                    rule,
                    stop_loss_offset=self._to_float(exit_config.get("stop_loss_offset")),
                    take_profit_offset=self._to_float(exit_config.get("take_profit_offset")),
                    stop_loss_price=self._to_float(exit_config.get("stop_loss_price")),
                    take_profit_price=self._to_float(exit_config.get("take_profit_price")),
                    notes=f"exit_config: {json.dumps(dict(exit_config), ensure_ascii=False)}",
                )
            multiplier = self.engine.resolve_atr_multiplier(summary_rule)
            market_price = self._to_float(price.best_price() if price is not None else None) or base_price
            entry_price = self._to_float(position.avg_cost if position is not None else None) or base_price
            if (
                multiplier is not None
                and multiplier > 0
                and market_price is not None
                and entry_price is not None
            ):
                atr_stop_distance = atr_value * multiplier
                candidate_stop = (
                    market_price - atr_stop_distance
                    if position_qty > 0
                    else market_price + atr_stop_distance
                )
                display_context = self._position_execution_context(
                    PositionRiskContext(
                        symbol=str(getattr(position, "symbol", None) or rule.symbol),
                        quantity=position_qty,
                        avg_cost=float(entry_price),
                        market_price=float(market_price),
                        atr_value=float(atr_value),
                        account=getattr(position, "account", None),
                        local_symbol=getattr(position, "local_symbol", None),
                        contract_id=getattr(position, "contract_id", None),
                    ),
                    schedule_refresh=False,
                )
                state_snapshot = self.engine.preview_atr_trailing_state(summary_rule, display_context, update_state=False)
                existing_stop = self._to_float(state_snapshot.get("trailing_stop_price"))
                if position_qty > 0:
                    stop_price = (
                        candidate_stop
                        if existing_stop is None
                        else max(existing_stop, candidate_stop)
                    )
                else:
                    stop_price = (
                        candidate_stop
                        if existing_stop is None
                        else min(existing_stop, candidate_stop)
                    )
                if take_distance is not None and take_distance > 0:
                    take_distance_value = atr_value * take_distance
                    if position_qty > 0:
                        take_price = market_price + take_distance_value
                    else:
                        take_price = market_price - take_distance_value

        return stop_price, take_price

    @staticmethod
    def _is_reverse_signal_action(action: str) -> bool:
        token = (action or "").strip().lower()
        return token in {"reverse_signal", "reverse", "flip", "opposite_signal"}

    @staticmethod
    def _strategy_signal_family(*, strategy_id: Any, metadata: Mapping[str, Any] | None) -> str | None:
        def _pick_token(value: Any) -> str:
            return str(value or "").strip().lower()

        candidates: list[str] = []
        if isinstance(metadata, Mapping):
            candidates.extend(
                [
                    _pick_token(metadata.get("strategy_type")),
                    _pick_token(metadata.get("strategyType")),
                    _pick_token(metadata.get("strategy_name")),
                    _pick_token(metadata.get("strategyName")),
                ]
            )
        candidates.append(_pick_token(strategy_id))
        merged = " ".join(token for token in candidates if token)
        if not merged:
            return None
        if "dom" in merged:
            return "dom"
        if "candle" in merged:
            return "candle"
        return None

    def _strategy_entry_key(self, symbol: str, strategy_id: str) -> str:
        return f"{self._normalize_symbol(symbol)}:{(strategy_id or 'unknown').strip() or 'unknown'}"

    def _note_entry_seen(
        self,
        *,
        symbol: str,
        strategy_id: str,
        action: str,
    ) -> None:
        token = (action or "").strip().lower()
        if token in {
            "entry",
            "open",
            "open_position",
            "add",
            "increase",
            "buy",
            "sell",
        }:
            self._strategy_entry_seen_at[self._strategy_entry_key(symbol, strategy_id)] = datetime.now(
                timezone.utc
            )

    async def _acquire_intent_cooldown(
        self,
        *,
        symbol: str,
        strategy_id: str,
        cooldown_seconds: float,
    ) -> tuple[bool, str]:
        cooldown = max(0.0, float(cooldown_seconds or 0.0))
        if cooldown <= 0:
            return True, "disabled"
        key = f"risk.intent.cooldown:{(strategy_id or 'unknown').strip() or 'unknown'}:{self._normalize_symbol(symbol)}"
        now = datetime.now(timezone.utc)
        redis_manager = self._redis_manager
        if redis_manager is not None:
            try:
                client = await redis_manager.get_client()
                acquired = await client.set(key, now.isoformat(), nx=True, ex=max(1, int(cooldown)))
                if acquired:
                    return True, "redis"
                return False, "redis"
            except Exception:
                pass
        last = self._intent_cooldown_cache.get(key)
        if last is not None and (now - last).total_seconds() < cooldown:
            return False, "memory"
        self._intent_cooldown_cache[key] = now
        return True, "memory"

    async def record_strategy_intent(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        symbol = self._normalize_symbol(str(payload.get("symbol") or ""))
        strategy_id = payload.get("strategy_id")
        correlation_id = str(payload.get("correlation_id") or f"corr-{uuid4().hex[:12]}")
        decision_trace_id = str(
            payload.get("decision_trace_id") or f"dt_{uuid4().hex[:12]}"
        )
        metadata = dict(payload.get("metadata") or {})
        action = str(payload.get("action") or payload.get("intent") or "unknown").strip()
        metadata_exit_intent = self._to_text(
            metadata.get("exit_intent") or metadata.get("exitIntent")
        )
        if (
            metadata_exit_intent
            and self._is_reverse_signal_action(metadata_exit_intent)
            and not self._is_reverse_signal_action(action)
        ):
            action = metadata_exit_intent
        strategy_token = str(strategy_id or "unknown").strip() or "unknown"
        target_position_raw = payload.get("target_position")
        if target_position_raw is None:
            target_position_raw = payload.get("target")
        target_position: float | None = None
        if isinstance(target_position_raw, (int, float)):
            target_position = float(target_position_raw)
        normalised = {
            "id": str(payload.get("id") or f"intent-{datetime.now(timezone.utc).timestamp()}"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "symbol": symbol,
            "strategy_id": strategy_id,
            "correlation_id": correlation_id,
            "decision_trace_id": decision_trace_id,
            "action": action or "unknown",
            "side": payload.get("side"),
            "quantity": payload.get("quantity"),
            "target_position": target_position,
            "reason": payload.get("reason"),
            "metadata": metadata,
        }
        immediate_exit_intent = bool(symbol and self._is_immediate_exit_intent(action))
        async with self._lock:
            self._exit_intents.append(normalised)
            self._stats_for_symbol(symbol).strategy_signals_processed += 1
            self._note_entry_seen(
                symbol=symbol,
                strategy_id=strategy_token,
                action=action,
            )
        self._append_exit_log(
            symbol=symbol,
            event="strategy.intent.received",
            details={
                "strategy_id": strategy_id,
                "action": normalised["action"],
                "side": normalised["side"],
                "quantity": normalised["quantity"],
                "target_position": normalised["target_position"],
            },
        )
        if symbol and target_position is not None and math.isfinite(target_position):
            await self._apply_target_position_intent(
                symbol=symbol,
                strategy_id=strategy_token,
                target_position=target_position,
                action=action or "target_position",
            )
        if immediate_exit_intent:
            control = await self._resolve_strategy_exit_control(
                symbol=symbol,
                strategy_id=strategy_token,
            )
            strategy_signal_enabled = self._to_bool(
                control.get("strategy_signal_exit_enabled"), default=True
            )
            dom_signal_enabled = self._to_bool(
                control.get("dom_signal_exit_enabled"), default=True
            )
            candle_signal_enabled = self._to_bool(
                control.get("candle_signal_exit_enabled"), default=True
            )
            policy = str(control.get("reverse_signal_policy") or "close_only").strip().lower()
            if policy not in _REVERSE_SIGNAL_POLICIES:
                policy = "close_only"
            reverse_signal = self._is_reverse_signal_action(action)
            metadata_payload = payload.get("metadata")
            metadata_mapping = metadata_payload if isinstance(metadata_payload, Mapping) else None
            signal_family = self._strategy_signal_family(
                strategy_id=strategy_id,
                metadata=metadata_mapping,
            )
            store = self._state_store
            position = await store.get_position(symbol) if store is not None else None
            price_state = (
                await store.get_price(
                    symbol,
                    local_symbol=position.local_symbol if position is not None else None,
                    contract_id=position.contract_id if position is not None else None,
                )
                if store is not None
                else None
            )
            market_price = price_state.best_price() if price_state is not None else None
            if market_price is None:
                if metadata_mapping is not None:
                    market_price = (
                        self._to_float(metadata_mapping.get("market_price"))
                        or self._to_float(metadata_mapping.get("last_price"))
                        or self._to_float(metadata_mapping.get("entry_price_hint"))
                    )
                if market_price is None:
                    market_price = self._to_float(payload.get("entry_price_hint"))
            if position is None or abs(position.quantity) <= self._exit_position_epsilon:
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="strategy.intent.ignored",
                    level="WARN",
                    details={
                        "strategy_id": strategy_id,
                        "action": action,
                        "reason": "position_flat_or_unavailable",
                    },
                )
                await self.publish_exit_summary_snapshot()
                return normalised
            if reverse_signal and not strategy_signal_enabled:
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="strategy.intent.ignored",
                    level="WARN",
                    details={
                        "strategy_id": strategy_id,
                        "action": action,
                        "reason": "strategy_signal_exit_disabled",
                        "signal_family": signal_family,
                    },
                )
                await self.publish_exit_summary_snapshot()
                return normalised
            if reverse_signal and signal_family == "dom" and not dom_signal_enabled:
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="strategy.intent.ignored",
                    level="WARN",
                    details={
                        "strategy_id": strategy_id,
                        "action": action,
                        "reason": "dom_signal_exit_disabled",
                        "signal_family": signal_family,
                    },
                )
                await self.publish_exit_summary_snapshot()
                return normalised
            if reverse_signal and signal_family == "candle" and not candle_signal_enabled:
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="strategy.intent.ignored",
                    level="WARN",
                    details={
                        "strategy_id": strategy_id,
                        "action": action,
                        "reason": "candle_signal_exit_disabled",
                        "signal_family": signal_family,
                    },
                )
                await self.publish_exit_summary_snapshot()
                return normalised
            if reverse_signal and policy == "ignore":
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="strategy.intent.ignored",
                    level="WARN",
                    details={
                        "strategy_id": strategy_id,
                        "action": action,
                        "reason": "policy_ignore",
                        "signal_family": signal_family,
                    },
                )
                await self.publish_exit_summary_snapshot()
                return normalised
            if reverse_signal:
                confirm_ticks = self._to_int(control.get("reverse_signal_confirm_ticks")) or 1
                if confirm_ticks < 1:
                    confirm_ticks = 1
                confirm_key = f"{symbol}:{strategy_token}:{action.strip().lower()}"
                now = datetime.now(timezone.utc)
                async with self._lock:
                    count, last_at = self._intent_confirm_cache.get(confirm_key, (0, now))
                    if (now - last_at).total_seconds() > 120:
                        count = 0
                    count += 1
                    self._intent_confirm_cache[confirm_key] = (count, now)
                if count < confirm_ticks:
                    stats = self._stats_for_symbol(symbol)
                    stats.blocked_orders += 1
                    stats.intercepted_orders += 1
                    self._append_exit_log(
                        symbol=symbol,
                        event="strategy.intent.ignored",
                        level="WARN",
                        details={
                            "strategy_id": strategy_id,
                            "action": action,
                            "reason": "confirm_ticks_not_met",
                            "confirm_count": count,
                            "confirm_required": confirm_ticks,
                        },
                    )
                    await self.publish_exit_summary_snapshot()
                    return normalised

                cooldown_seconds = self._to_float(control.get("reverse_signal_cooldown_seconds"))
                if cooldown_seconds is None or cooldown_seconds < 0:
                    cooldown_seconds = 0.0
                allowed, dedup_source = await self._acquire_intent_cooldown(
                    symbol=symbol,
                    strategy_id=strategy_token,
                    cooldown_seconds=cooldown_seconds,
                )
                if not allowed:
                    stats = self._stats_for_symbol(symbol)
                    stats.blocked_orders += 1
                    stats.intercepted_orders += 1
                    self._append_exit_log(
                        symbol=symbol,
                        event="strategy.intent.ignored",
                        level="WARN",
                        details={
                            "strategy_id": strategy_id,
                            "action": action,
                            "reason": "cooldown",
                            "cooldown_seconds": cooldown_seconds,
                            "dedup_source": dedup_source,
                        },
                    )
                    await self.publish_exit_summary_snapshot()
                    return normalised

                window_limit = self._to_int(control.get("reverse_signal_max_triggers_per_window"))
                window_seconds = self._to_float(control.get("reverse_signal_window_seconds")) or 300.0
                if window_limit is not None and window_limit > 0:
                    window_key = f"{symbol}:{strategy_token}:reverse_window"
                    now = datetime.now(timezone.utc)
                    blocked_count: int | None = None
                    async with self._lock:
                        queue = self._intent_window_cache.get(window_key)
                        if queue is None:
                            queue = deque()
                            self._intent_window_cache[window_key] = queue
                        while queue and (now - queue[0]).total_seconds() > window_seconds:
                            queue.popleft()
                        if len(queue) >= window_limit:
                            blocked_count = len(queue)
                            queue.append(now)
                            while queue and (now - queue[0]).total_seconds() > window_seconds:
                                queue.popleft()
                        else:
                            queue.append(now)
                    if blocked_count is not None:
                        stats = self._stats_for_symbol(symbol)
                        stats.blocked_orders += 1
                        stats.intercepted_orders += 1
                        self._append_exit_log(
                            symbol=symbol,
                            event="strategy.intent.ignored",
                            level="WARN",
                            details={
                                "strategy_id": strategy_id,
                                "action": action,
                                "reason": "window_limit",
                                "window_seconds": window_seconds,
                                "window_limit": window_limit,
                                "window_count": blocked_count,
                            },
                        )
                        await self.publish_exit_summary_snapshot()
                        return normalised

                min_hold = self._to_float(control.get("reverse_signal_min_hold_seconds")) or 0.0
                if min_hold > 0:
                    entry_at = self._strategy_entry_seen_at.get(
                        self._strategy_entry_key(symbol, strategy_token)
                    )
                    if entry_at is not None:
                        held_for = (datetime.now(timezone.utc) - entry_at).total_seconds()
                        if held_for < min_hold:
                            stats = self._stats_for_symbol(symbol)
                            stats.blocked_orders += 1
                            stats.intercepted_orders += 1
                            self._append_exit_log(
                                symbol=symbol,
                                event="strategy.intent.ignored",
                                level="WARN",
                                details={
                                    "strategy_id": strategy_id,
                                    "action": action,
                                    "reason": "min_hold_not_met",
                                    "held_for_seconds": held_for,
                                    "min_hold_seconds": min_hold,
                                },
                            )
                            await self.publish_exit_summary_snapshot()
                            return normalised
                min_favorable_pnl = self._to_float(control.get("reverse_signal_min_favorable_pnl")) or 0.0
                if min_favorable_pnl > 0:
                    unrealized_pnl = compute_unrealized_pnl(
                        position.quantity,
                        position.avg_cost,
                        market_price,
                        symbol=symbol,
                        price_scale=price_state.price_scale if price_state is not None else position.price_scale,
                    )
                    if (
                        unrealized_pnl is not None
                        and unrealized_pnl >= 0
                        and unrealized_pnl + 1e-9 < min_favorable_pnl
                    ):
                        stats = self._stats_for_symbol(symbol)
                        stats.blocked_orders += 1
                        stats.intercepted_orders += 1
                        self._append_exit_log(
                            symbol=symbol,
                            event="strategy.intent.ignored",
                            level="WARN",
                            details={
                                "strategy_id": strategy_id,
                                "action": action,
                                "reason": "min_favorable_pnl_not_met",
                                "unrealized_pnl": unrealized_pnl,
                                "min_favorable_pnl": min_favorable_pnl,
                            },
                        )
                        await self.publish_exit_summary_snapshot()
                        return normalised
            side = OrderSide.SELL if position.quantity > 0 else OrderSide.BUY
            requested_quantity = self._to_float(payload.get("quantity"))
            reduce_quantity = float(abs(position.quantity))
            action_type = RiskActionType.CLOSE_POSITION
            if reverse_signal and policy == "reduce_only":
                action_type = RiskActionType.REDUCE_POSITION
                if requested_quantity is not None and requested_quantity > 0:
                    reduce_quantity = min(float(abs(position.quantity)), requested_quantity)
                else:
                    reduce_quantity = max(self._exit_position_epsilon, float(abs(position.quantity)) * 0.5)
            elif reverse_signal and policy == "reduce_then_close":
                if requested_quantity is not None and requested_quantity > 0:
                    reduce_quantity = min(float(abs(position.quantity)), requested_quantity)
                    if reduce_quantity + self._exit_position_epsilon < abs(position.quantity):
                        action_type = RiskActionType.REDUCE_POSITION
                else:
                    half = float(abs(position.quantity)) * 0.5
                    if half > self._exit_position_epsilon:
                        reduce_quantity = half
                        action_type = RiskActionType.REDUCE_POSITION
            event = RiskEvent(
                rule_id=f"intent:{strategy_id or 'unknown'}:{symbol}",
                symbol=symbol,
                message="Strategy intent requested exit",
                level=RiskEventLevel.WARNING,
                created_at=datetime.now(timezone.utc),
                metrics={
                    "intent_action": action,
                    "intent_quantity": reduce_quantity,
                    "reverse_signal_policy": policy,
                    "signal_family": signal_family or "unknown",
                    "origin_strategy_id": (
                        self._to_text(
                            (
                                metadata_mapping.get("origin_strategy_id")
                                if metadata_mapping is not None
                                else None
                            )
                        )
                        or self._to_text(strategy_id)
                    ),
                    "origin_strategy_name": self._to_text(
                        (
                            metadata_mapping.get("origin_strategy_name")
                            if metadata_mapping is not None
                            else None
                        )
                        or (
                            metadata_mapping.get("strategy_name")
                            if metadata_mapping is not None
                            else None
                        )
                    ),
                    "origin_metrics_owner_id": self._to_text(
                        (
                            metadata_mapping.get("origin_metrics_owner_id")
                            if metadata_mapping is not None
                            else None
                        )
                        or (
                            metadata_mapping.get("metrics_owner_id")
                            if metadata_mapping is not None
                            else None
                        )
                        or (
                            metadata_mapping.get("origin_strategy_id")
                            if metadata_mapping is not None
                            else None
                        )
                        or self._to_text(strategy_id)
                    ),
                },
                actions=(
                    RiskAction(
                        action=action_type,
                        symbol=symbol,
                        side=side,
                        quantity=reduce_quantity,
                        description=f"strategy_intent:{action}",
                    ),
                ),
            )
            await self._handle_events((event,))
        await self.publish_exit_summary_snapshot()
        return normalised

    async def list_strategy_intents(
        self,
        *,
        symbol: str | None = None,
        limit: int | None = None,
    ) -> Sequence[Mapping[str, Any]]:
        normalized_symbol = self._normalize_symbol(symbol)
        async with self._lock:
            intents = list(self._exit_intents)
        if normalized_symbol:
            intents = [
                item
                for item in intents
                if self._normalize_symbol(str(item.get("symbol") or "")) == normalized_symbol
            ]
        if limit is not None:
            intents = intents[-max(1, int(limit)) :]
        intents.reverse()
        return tuple(intents)

    async def publish_exit_summary_snapshot(
        self,
        *,
        symbol: str | None = None,
        limit: int = 200,
        force: bool = False,
        evaluate_positions: bool = True,
    ) -> None:
        publisher = self._publisher
        if publisher is None:
            return
        now = datetime.now(timezone.utc)
        if not force and self._exit_summary_last_published_at is not None:
            if (now - self._exit_summary_last_published_at).total_seconds() < 0.5:
                return
        if evaluate_positions:
            await self._evaluate_cached_positions_for_exit_summary(symbol=symbol)
        payload = await self.exit_engine_summary(
            symbol=symbol,
            limit=limit,
            include_details=False,
        )
        push_payload = self._build_exit_summary_push_payload(payload)
        signature = self._publish_signature(
            self._strip_publish_volatility(push_payload),
        )
        if not force and self._exit_summary_last_signature == signature:
            self._exit_summary_last_published_at = now
            return
        await publisher.publish(
            self.settings.exit_summary_channel,
            push_payload,
        )
        self._exit_summary_last_published_at = now
        self._exit_summary_last_signature = signature

    def _build_exit_summary_push_payload(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        compact_items: list[dict[str, Any]] = []
        raw_items = payload.get("items")
        if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes, bytearray)):
            for raw_item in raw_items:
                if not isinstance(raw_item, Mapping):
                    continue
                settings = raw_item.get("settings") if isinstance(raw_item.get("settings"), Mapping) else {}
                runtime = raw_item.get("runtime") if isinstance(raw_item.get("runtime"), Mapping) else {}
                stats = raw_item.get("stats") if isinstance(raw_item.get("stats"), Mapping) else {}
                compact_items.append(
                    {
                        "symbol": raw_item.get("symbol"),
                        "settings": {
                            "rule_id": settings.get("rule_id"),
                            "active_rule_id": settings.get("active_rule_id"),
                            "enabled": settings.get("enabled"),
                            "rule_type": settings.get("rule_type"),
                            "exit_mode": settings.get("exit_mode"),
                            "template_id": settings.get("template_id"),
                        },
                        "runtime": {
                            "strategy_positions": runtime.get("strategy_positions"),
                            "ownership_status": runtime.get("ownership_status"),
                            "ownership_reason": runtime.get("ownership_reason"),
                            "position_qty": runtime.get("position_qty"),
                            "aggregated_target_position": runtime.get("aggregated_target_position"),
                            "target_gap": runtime.get("target_gap"),
                            "local_symbol": runtime.get("local_symbol"),
                            "contract_id": runtime.get("contract_id"),
                            "atr_value": runtime.get("atr_value"),
                            "atr_timeframe": runtime.get("atr_timeframe"),
                            "stop_loss_price": runtime.get("stop_loss_price"),
                            "take_profit_price": runtime.get("take_profit_price"),
                            "daily_atr": runtime.get("daily_atr"),
                        },
                        "stats": {
                            "strategy_signals_processed": stats.get("strategy_signals_processed"),
                            "risk_events": stats.get("risk_events"),
                            "triggered_orders": stats.get("triggered_orders"),
                            "intercepted_orders": stats.get("intercepted_orders"),
                            "blocked_orders": stats.get("blocked_orders"),
                        },
                    }
                )
        return {
            "items": compact_items,
            "logs": [],
            "orders": [],
            "intents": [],
            "timestamp": payload.get("timestamp"),
        }

    def _publish_signature(self, payload: Any) -> str:
        try:
            return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        except Exception:
            return repr(payload)

    def _strip_publish_volatility(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            volatile_keys = {
                "timestamp",
                "publishedAt",
                "published_at",
                "updatedAt",
                "updated_at",
                "generatedAt",
                "generated_at",
                "refreshedAt",
                "refreshed_at",
            }
            return {
                key: self._strip_publish_volatility(item)
                for key, item in value.items()
                if key not in volatile_keys
            }
        if isinstance(value, list):
            return [self._strip_publish_volatility(item) for item in value]
        if isinstance(value, tuple):
            return [self._strip_publish_volatility(item) for item in value]
        return value

    async def _evaluate_cached_positions_for_exit_summary(
        self,
        *,
        symbol: str | None = None,
    ) -> None:
        if self._exit_summary_position_evaluation_active:
            return
        store = self._state_store
        if store is None:
            return
        normalized_symbol = self._normalize_symbol(symbol)
        self._exit_summary_position_evaluation_active = True
        try:
            positions = await store.list_positions()
            for position in positions:
                position_symbol = self._normalize_symbol(position.symbol)
                if not position_symbol:
                    continue
                if normalized_symbol and position_symbol != normalized_symbol:
                    continue
                if abs(float(position.quantity or 0.0)) <= self._exit_position_epsilon:
                    continue
                price = await store.get_price(
                    position.symbol,
                    local_symbol=position.local_symbol,
                    contract_id=position.contract_id,
                )
                if price is None:
                    continue
                now = datetime.now(timezone.utc)
                market_price, price_source = price.best_live_price_with_source(
                    now=now,
                    ticker_stale_seconds=self.settings.price_ticker_stale_seconds,
                    account_stale_seconds=self.settings.price_account_stale_seconds,
                )
                if market_price is None:
                    continue
                market_price, price_factor = normalize_position_market_price(
                    market_price, avg_cost=position.avg_cost, price_scale=position.price_scale,
                )
                atr_timeframe = self.active_atr_timeframe_for_symbol(position.symbol)
                atr_value = (
                    await store.get_atr(position.symbol, atr_timeframe)
                    if atr_timeframe is not None
                    else None
                )
                daily_atr = await store.get_atr(position.symbol, "1d")
                if daily_atr is None:
                    daily_atr = position.daily_atr
                    if daily_atr is None:
                        daily_atr = price.daily_atr
                unrealized = compute_unrealized_pnl(
                    position.quantity,
                    position.avg_cost,
                    market_price,
                    symbol=position.symbol,
                    price_scale=position.price_scale,
                )
                session_progress = position.session_progress
                if session_progress is None:
                    session_progress = price.session_progress
                await self.evaluate_position(
                    PositionRiskContext(
                        symbol=position.symbol,
                        quantity=position.quantity,
                        avg_cost=position.avg_cost,
                        account=position.account,
                        local_symbol=position.local_symbol,
                        contract_id=position.contract_id,
                        market_price=market_price,
                        **price.risk_market_context_fields(price_source, price_factor=price_factor),
                        unrealized_pnl=unrealized,
                        atr_value=atr_value,
                        adx=position.adx,
                        atr_ratio=position.atr_ratio,
                        bullish_fractal_count=position.bullish_fractal_count,
                        bearish_fractal_count=position.bearish_fractal_count,
                        daily_atr=daily_atr,
                        session_progress=session_progress,
                    )
                )
        finally:
            self._exit_summary_position_evaluation_active = False

    async def exit_engine_summary(
        self,
        *,
        symbol: str | None = None,
        limit: int = 100,
        include_details: bool = True,
    ) -> Mapping[str, Any]:
        normalized_symbol = self._normalize_symbol(symbol)
        async with self._lock:
            stats_map = {key: value for key, value in self._exit_symbol_stats.items()}
            log_items = list(self._exit_logs)
            order_runner_audits = list(self._order_runner_execution_audit.values())
        if normalized_symbol:
            stats_map = {
                key: value
                for key, value in stats_map.items()
                if self._normalize_symbol(key) == normalized_symbol
            }
            log_items = [
                item
                for item in log_items
                if self._normalize_symbol(str(item.get("symbol") or "")) == normalized_symbol
            ]
            order_runner_audits = [
                item
                for item in order_runner_audits
                if self._normalize_symbol(item.symbol) == normalized_symbol
            ]

        all_rules = list(self.engine.list_rules())
        template_settings_by_id = {
            str(candidate.id): self._extract_exit_config_from_notes(candidate.notes)
            for candidate in all_rules
            if (candidate.rule_type or "").strip().lower() == "exit_template"
        }
        strategy_rules = [
            rule
            for rule in all_rules
            if (rule.rule_type or "").lower() == "strategy_exit"
        ]
        if normalized_symbol:
            strategy_rules = [
                rule
                for rule in strategy_rules
                if self._normalize_symbol(rule.symbol) == normalized_symbol
            ]
        symbols: list[str] = sorted(
            {
                self._normalize_symbol(rule.symbol) or ""
                for rule in strategy_rules
                if self._normalize_symbol(rule.symbol)
            }
            | {key for key in stats_map.keys() if key}
        )
        symbols_set = set(symbols)
        symbols_set.update(
            {
                symbol
                for (symbol, _strategy_id) in self._strategy_targets.keys()
                if symbol and (not normalized_symbol or symbol == normalized_symbol)
            }
        )
        symbols_set.update(
            {
                self._normalize_symbol(item.symbol) or ""
                for item in order_runner_audits
                if self._normalize_symbol(item.symbol)
            }
        )
        store = self._state_store
        if store is not None:
            for position in await store.list_positions():
                normalized = self._normalize_symbol(position.symbol)
                if normalized:
                    if normalized_symbol and normalized != normalized_symbol:
                        continue
                    symbols_set.add(normalized)
            for price in await store.list_prices():
                normalized = self._normalize_symbol(price.symbol)
                if normalized:
                    if normalized_symbol and normalized != normalized_symbol:
                        continue
                    symbols_set.add(normalized)
        symbols = sorted(symbols_set)

        items: list[dict[str, Any]] = []
        for key in symbols:
            symbol_rules = [
                item
                for item in strategy_rules
                if self._normalize_symbol(item.symbol) == key
            ]
            symbol_rules.sort(key=lambda candidate: (1 if candidate.enabled else 0, candidate.db_id or 0), reverse=True)
            rule = next((candidate for candidate in symbol_rules if candidate.enabled), None)
            if rule is None and symbol_rules:
                rule = symbol_rules[0]
            position = await store.get_position(key) if store is not None else None
            price = await store.get_price(key) if store is not None else None
            aggregate_target = await self._aggregate_target_position(key)
            stats = stats_map.get(key) or ExitSymbolStats()
            exit_config: dict[str, Any] = {}
            if rule is not None and isinstance(rule.notes, str) and rule.notes.strip().startswith("exit_config:"):
                raw = rule.notes.split(":", 1)[1].strip()
                if raw:
                    try:
                        candidate = json.loads(raw)
                        if isinstance(candidate, dict):
                            exit_config = candidate
                    except (TypeError, ValueError):
                        exit_config = {}
            effective_exit_config = (
                self._resolve_effective_exit_config(rule, template_settings_by_id)
                if rule is not None
                else {}
            )
            atr_timeframe = self._normalize_atr_timeframe(
                effective_exit_config.get("atr_timeframe")
                if effective_exit_config
                else exit_config.get("atr_timeframe")
            )
            uses_atr = any(
                str(effective_exit_config.get(field) or "").strip().lower() in {"atr", "trail_atr", "trailing_atr"}
                for field in ("exit_mode", "stop_loss_mode", "take_profit_mode")
            )
            active_atr_value = (
                (await store.get_atr(key, atr_timeframe)) if store is not None and uses_atr else None
            )
            daily_atr_value = None
            if store is not None:
                daily_atr_value = await store.get_atr(key, "1d")
            if daily_atr_value is None and price is not None:
                daily_atr_value = price.daily_atr
            if daily_atr_value is None and position is not None:
                daily_atr_value = position.daily_atr
            spec_runtime_stop_loss: float | None = None
            spec_runtime_take_profit: float | None = None
            spec_record: Any | None = None
            spec_exit_config: dict[str, Any] = {}
            if position is not None and self._spec_ee_state_store is not None:
                spec_context = PositionRiskContext(
                    symbol=position.symbol,
                    quantity=position.quantity,
                    avg_cost=position.avg_cost,
                    market_price=price.best_price() if price is not None else None,
                    atr_value=active_atr_value,
                    account=position.account,
                    local_symbol=position.local_symbol,
                    contract_id=position.contract_id,
                )
                # Summary rendering is also a rule-load boundary.  It must
                # refresh the authoritative SPEC snapshot before exposing
                # asset-level SL/TP values, even while order attribution is
                # temporarily unavailable.
                await self._ensure_spec_position_management_for_context(spec_context)
                require_spec_attribution = self._orders_client is not None
                spec_record = self._resolve_spec_exit_record_for_position(
                    spec_context,
                    require_attribution=require_spec_attribution,
                )
                if spec_record is not None:
                    spec_exit_config = self._summary_exit_config_from_spec_record(spec_record)
                    side = "long" if position.quantity > 0 else "short"
                    ee_context = self._spec_ee_state_store.get_or_create(
                        record=spec_record,
                        symbol=position.symbol,
                        quantity=position.quantity,
                        avg_cost=position.avg_cost,
                        side=side,
                        position_opened_at=self._spec_position_opened_at(spec_context),
                        local_symbol=position.local_symbol,
                        contract_id=position.contract_id,
                    )
                    spec_runtime_stop_loss = self._to_float(
                        ee_context.risk.current_stop_price
                    )
                    spec_runtime_take_profit = self._to_float(
                        ee_context.risk.current_take_profit_price
                    )
            if position is not None:
                expected_side = OrderSide.SELL if position.quantity > 0 else OrderSide.BUY
                normalized_position_symbol = self._normalize_symbol(position.symbol)
                normalized_position_account = self._normalize_account(position.account)
                matching_stops = [
                    state
                    for state in self._protective_stops.values()
                    if self._normalize_symbol(state.symbol) == normalized_position_symbol
                    and self._normalize_account(state.account) == normalized_position_account
                    and state.side is expected_side
                ]
                if matching_stops:
                    latest_stop = max(matching_stops, key=lambda item: item.updated_at)
                    spec_runtime_stop_loss = latest_stop.stop_price
                matching_targets = [
                    state
                    for state in self._take_profit_targets.values()
                    if self._normalize_symbol(state.symbol) == normalized_position_symbol
                    and self._normalize_account(state.account) == normalized_position_account
                    and state.side is expected_side
                ]
                if matching_targets:
                    latest_target = max(matching_targets, key=lambda item: item.updated_at)
                    spec_runtime_take_profit = float(latest_target.target_price)
            active_exit_config = spec_exit_config or effective_exit_config or exit_config
            atr_timeframe = self._normalize_atr_timeframe(active_exit_config.get("atr_timeframe"))
            uses_atr = any(
                str(active_exit_config.get(field) or "").strip().lower() in {"atr", "trail_atr", "trailing_atr"}
                for field in ("exit_mode", "stop_loss_mode", "take_profit_mode")
            )
            active_atr_value = (
                (await store.get_atr(key, atr_timeframe)) if store is not None and uses_atr else None
            )
            computed_stop_loss, computed_take_profit = self._resolve_summary_exit_prices(
                rule=rule,
                exit_config=spec_exit_config or effective_exit_config or exit_config,
                position=position,
                price=price,
                atr_value=active_atr_value,
            )
            resolved_stop_loss = (
                spec_runtime_stop_loss
                if spec_runtime_stop_loss is not None
                else computed_stop_loss
            )
            resolved_take_profit = (
                spec_runtime_take_profit
                if spec_runtime_take_profit is not None
                else computed_take_profit
            )
            active_rule_id = (
                f"spec-ee:{getattr(spec_record, 'strategy_id', '')}:strategy_ee"
                if spec_record is not None
                else (rule.id if rule is not None else None)
            )
            active_rule_enabled = (
                True
                if spec_record is not None
                else (bool(rule.enabled) if rule is not None else False)
            )
            active_stop_loss_offset = (
                self._to_float(active_exit_config.get("stop_loss_offset"))
                if spec_record is not None
                else (rule.stop_loss_offset if rule is not None else None)
            )
            active_take_profit_offset = (
                self._to_float(active_exit_config.get("take_profit_offset"))
                if spec_record is not None
                else (rule.take_profit_offset if rule is not None else None)
            )
            active_stop_loss_price = (
                self._to_float(active_exit_config.get("stop_loss_price"))
                if spec_record is not None
                else (rule.stop_loss_price if rule is not None else None)
            )
            active_take_profit_price = (
                self._to_float(active_exit_config.get("take_profit_price"))
                if spec_record is not None
                else (rule.take_profit_price if rule is not None else None)
            )
            rule_list: list[dict[str, Any]] = []
            for candidate in symbol_rules:
                candidate_config: dict[str, Any] = {}
                if (
                    isinstance(candidate.notes, str)
                    and candidate.notes.strip().startswith("exit_config:")
                ):
                    raw = candidate.notes.split(":", 1)[1].strip()
                    if raw:
                        try:
                            parsed = json.loads(raw)
                            if isinstance(parsed, dict):
                                candidate_config = parsed
                        except (TypeError, ValueError):
                            candidate_config = {}
                rule_list.append(
                    {
                        "rule_id": candidate.id,
                        "enabled": bool(candidate.enabled),
                        "position_limit": (
                            {
                                "max_net": candidate.position_limit.max_net,
                                "max_long": candidate.position_limit.max_long,
                                "max_short": candidate.position_limit.max_short,
                            }
                            if candidate.position_limit is not None
                            else None
                        ),
                        "loss_limit": (
                            {
                                "max_unrealized": candidate.loss_limit.max_unrealized,
                                "max_unrealized_pct": candidate.loss_limit.max_unrealized_pct,
                            }
                            if candidate.loss_limit is not None
                            else None
                        ),
                        "max_time_span": candidate.max_time_span,
                        "stop_loss_price": candidate.stop_loss_price,
                        "take_profit_price": candidate.take_profit_price,
                        "stop_loss_offset": candidate.stop_loss_offset,
                        "take_profit_offset": candidate.take_profit_offset,
                        "rule_type": candidate.rule_type,
                        "exit_mode": candidate_config.get("exit_mode"),
                        "template_id": candidate_config.get("template_id"),
                        "atr_timeframe": self._normalize_atr_timeframe(candidate_config.get("atr_timeframe")),
                        "stop_loss_mode": candidate_config.get("stop_loss_mode"),
                        "take_profit_mode": candidate_config.get("take_profit_mode"),
                        "trailing_enabled": candidate_config.get("trailing_enabled"),
                        "trailing_offset": candidate_config.get("trailing_offset"),
                        "break_even_enabled": candidate_config.get("break_even_enabled"),
                        "break_even_trigger_r": candidate_config.get("break_even_trigger_r"),
                        "partial_take_profits": candidate_config.get("partial_take_profits"),
                        "exit_cooldown_seconds": candidate_config.get("exit_cooldown_seconds"),
                        "strategy_signal_exit_enabled": candidate_config.get(
                            "strategy_signal_exit_enabled"
                        ),
                        "dom_signal_exit_enabled": candidate_config.get(
                            "dom_signal_exit_enabled"
                        ),
                        "candle_signal_exit_enabled": candidate_config.get(
                            "candle_signal_exit_enabled"
                        ),
                        "reverse_signal_policy": candidate_config.get("reverse_signal_policy"),
                        "reverse_signal_min_hold_seconds": candidate_config.get(
                            "reverse_signal_min_hold_seconds"
                        ),
                        "reverse_signal_cooldown_seconds": candidate_config.get(
                            "reverse_signal_cooldown_seconds"
                        ),
                        "reverse_signal_confirm_ticks": candidate_config.get(
                            "reverse_signal_confirm_ticks"
                        ),
                        "reverse_signal_max_triggers_per_window": candidate_config.get(
                            "reverse_signal_max_triggers_per_window"
                        ),
                        "reverse_signal_window_seconds": candidate_config.get(
                            "reverse_signal_window_seconds"
                        ),
                        "reverse_signal_min_favorable_pnl": candidate_config.get(
                            "reverse_signal_min_favorable_pnl"
                        ),
                    }
                )
            items.append(
                {
                    "symbol": key,
                    "settings": {
                        "rule_id": active_rule_id,
                        "active_rule_id": active_rule_id if active_rule_enabled else None,
                        "enabled": active_rule_enabled,
                        "position_limit": (
                            {
                                "max_net": rule.position_limit.max_net,
                                "max_long": rule.position_limit.max_long,
                                "max_short": rule.position_limit.max_short,
                            }
                            if rule is not None and rule.position_limit is not None
                            else None
                        ),
                        "loss_limit": (
                            {
                                "max_unrealized": rule.loss_limit.max_unrealized,
                                "max_unrealized_pct": rule.loss_limit.max_unrealized_pct,
                            }
                            if rule is not None and rule.loss_limit is not None
                            else None
                        ),
                        "max_time_span": rule.max_time_span if rule is not None else None,
                        "stop_loss_price": active_stop_loss_price,
                        "take_profit_price": active_take_profit_price,
                        "stop_loss_offset": active_stop_loss_offset,
                        "take_profit_offset": active_take_profit_offset,
                        "rule_type": active_exit_config.get("rule_type")
                        or (rule.rule_type if rule is not None else None),
                        "exit_mode": active_exit_config.get("exit_mode"),
                        "template_id": active_exit_config.get("template_id"),
                        "atr_timeframe": atr_timeframe if uses_atr else active_exit_config.get("atr_timeframe"),
                        "stop_loss_mode": active_exit_config.get("stop_loss_mode"),
                        "take_profit_mode": active_exit_config.get("take_profit_mode"),
                        "trailing_enabled": active_exit_config.get("trailing_enabled"),
                        "trailing_offset": active_exit_config.get("trailing_offset"),
                        "break_even_enabled": active_exit_config.get("break_even_enabled"),
                        "break_even_trigger_r": active_exit_config.get("break_even_trigger_r"),
                        "partial_take_profits": active_exit_config.get("partial_take_profits"),
                        "exit_cooldown_seconds": active_exit_config.get("exit_cooldown_seconds"),
                        "strategy_signal_exit_enabled": active_exit_config.get("strategy_signal_exit_enabled"),
                        "dom_signal_exit_enabled": active_exit_config.get("dom_signal_exit_enabled"),
                        "candle_signal_exit_enabled": active_exit_config.get("candle_signal_exit_enabled"),
                        "reverse_signal_policy": active_exit_config.get("reverse_signal_policy"),
                        "reverse_signal_min_hold_seconds": active_exit_config.get(
                            "reverse_signal_min_hold_seconds"
                        ),
                        "reverse_signal_cooldown_seconds": active_exit_config.get(
                            "reverse_signal_cooldown_seconds"
                        ),
                        "reverse_signal_confirm_ticks": active_exit_config.get("reverse_signal_confirm_ticks"),
                        "reverse_signal_max_triggers_per_window": active_exit_config.get(
                            "reverse_signal_max_triggers_per_window"
                        ),
                        "reverse_signal_window_seconds": active_exit_config.get(
                            "reverse_signal_window_seconds"
                        ),
                        "reverse_signal_min_favorable_pnl": active_exit_config.get(
                            "reverse_signal_min_favorable_pnl"
                        ),
                        "rules": rule_list,
                    },
                    "runtime": {
                        "position_qty": position.quantity if position is not None else 0.0,
                        "aggregated_target_position": aggregate_target,
                        "target_gap": (
                            (position.quantity - aggregate_target) if position is not None else None
                        ),
                        "avg_cost": position.avg_cost if position is not None else None,
                        "local_symbol": position.local_symbol if position is not None else None,
                        "contract_id": position.contract_id if position is not None else None,
                        "market_price": price.best_price() if price is not None else None,
                        "atr_value": active_atr_value,
                        "atr_timeframe": atr_timeframe if uses_atr else None,
                        "stop_loss_price": resolved_stop_loss,
                        "take_profit_price": resolved_take_profit,
                        "daily_atr": daily_atr_value,
                        "session_progress": (
                            (price.session_progress if price is not None else None)
                            or (position.session_progress if position is not None else None)
                        ),
                        "updated_at": (
                            (price.timestamp.isoformat() if price and price.timestamp else None)
                            or (
                                position.updated_at.isoformat()
                                if position and position.updated_at
                                else None
                            )
                        ),
                    },
                    "stats": {
                        "strategy_signals_processed": stats.strategy_signals_processed,
                        "exit_price_updates": stats.exit_price_updates,
                        "risk_events": stats.risk_events,
                        "triggered_orders": stats.triggered_orders,
                        "intercepted_orders": stats.intercepted_orders,
                        "blocked_orders": stats.blocked_orders,
                    },
                    "orderRunnerExitProtection": self._order_runner_audit_summary_for_symbol(
                        key,
                        order_runner_audits,
                    ),
                }
            )

        from .strategy_positions import projection_supported, summary as strategy_summary
        if projection_supported(self) and store is not None and self._spec_ee_state_store is not None:
            for item in items:
                try:
                    owned = await strategy_summary(self, item["symbol"])
                    item["runtime"]["ownership_status"] = "verified"
                except Exception as exc:
                    owned = []
                    item["runtime"]["ownership_status"] = "unavailable"
                    item["runtime"]["ownership_reason"] = str(exc)
                item["runtime"]["strategy_positions"] = owned
                for field in ("stop_loss_price", "take_profit_price", "atr_value", "atr_timeframe"):
                    item["runtime"][field] = owned[0][field] if len(owned) == 1 else None
                item["settings"] = {"active_rule_id": None, "enabled": bool(owned),
                                    "rule_type": "strategy_positions", "rules": []}
                if len(owned) == 1:
                    owner = owned[0]["owner_id"]
                    record = MANUAL_RECORD if owner == "MANUAL" else self._spec_runtime_registry.resolve_by_strategy_identity(
                        symbol=item["symbol"], identities=[owner])
                    item["settings"].update(self._summary_exit_config_from_spec_record(record))
                    if record is not None:
                        item["settings"]["active_rule_id"] = f"spec-ee:{record.strategy_id}:strategy_ee"

        recent_logs: list[Mapping[str, Any]] = []
        recent_orders: list[Mapping[str, Any]] = []
        recent_intents: list[Any] = []
        if include_details:
            if limit <= 0:
                limit = 100
            recent_logs = log_items[-limit:]
            recent_logs.reverse()
            recent_orders = list(self._exit_orders)[-limit:]
            recent_orders.reverse()
            recent_intents = list(
                await self.list_strategy_intents(symbol=normalized_symbol, limit=limit)
            )
        else:
            compact_settings = (
                "rule_id",
                "active_rule_id",
                "enabled",
                "rule_type",
                "exit_mode",
                "template_id",
            )
            compact_runtime = (
                "strategy_positions", "ownership_status", "ownership_reason",
                "local_symbol",
                "contract_id",
                "stop_loss_price",
                "take_profit_price",
                "atr_value",
            )
            compact_stats = (
                "strategy_signals_processed",
                "exit_price_updates",
                "triggered_orders",
                "intercepted_orders",
            )
            items = [
                {
                    "symbol": item["symbol"],
                    "settings": {
                        key: item["settings"].get(key)
                        for key in compact_settings
                        if item["settings"].get(key) is not None
                    },
                    "runtime": {
                        key: item["runtime"].get(key)
                        for key in compact_runtime
                        if item["runtime"].get(key) is not None
                    },
                    "stats": {
                        key: item["stats"].get(key, 0)
                        for key in compact_stats
                    },
                }
                for item in items
            ]
        return {
            "items": items,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **(
                {
                    "logs": recent_logs,
                    "orders": recent_orders,
                    "intents": recent_intents,
                }
                if include_details
                else {}
            ),
        }

    @staticmethod
    def _exit_record_in_range(
        item: Mapping[str, Any],
        *,
        start: datetime | None,
        end: datetime | None,
    ) -> bool:
        raw = item.get("timestamp")
        if not raw:
            return False
        try:
            value = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return False
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        if start is not None and start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end is not None and end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if start is not None and value < start:
            return False
        if end is not None and value >= end:
            return False
        return True

    async def exit_page_overview(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Mapping[str, Any]:
        """Build the exact, aggregate payload consumed by the Exit Engine page."""
        summary = await self.exit_engine_summary(include_details=True, limit=1)
        async with self._lock:
            all_intents = list(self._exit_intents)
            logs = [
                item
                for item in self._exit_logs
                if self._exit_record_in_range(item, start=start, end=end)
            ]
            intents = [
                item
                for item in all_intents
                if self._exit_record_in_range(item, start=start, end=end)
            ]
            orders = [
                item
                for item in self._exit_orders
                if self._exit_record_in_range(item, start=start, end=end)
            ]

        def event_count(*tokens: str) -> int:
            return sum(
                1
                for item in logs
                if any(token in str(item.get("event") or "").lower() for token in tokens)
            )

        signal_sources: dict[str, dict[str, Any]] = {}
        for item in reversed(all_intents):
            symbol = self._normalize_symbol(str(item.get("symbol") or ""))
            if not symbol:
                continue
            source = signal_sources.setdefault(symbol, {"strategies": [], "action": None})
            strategy_id = str(item.get("strategy_id") or "").strip()
            if strategy_id and strategy_id not in source["strategies"]:
                source["strategies"].append(strategy_id)
            if source["action"] is None and item.get("action"):
                source["action"] = item.get("action")

        rules = list(self.engine.list_rules())
        counts = {"asset_rules": 0, "global_rules": 0, "exit_templates": 0}
        for rule in rules:
            rule_type = str(rule.rule_type or "").strip().lower()
            if rule_type == "exit_template":
                counts["exit_templates"] += 1
            elif rule_type == "strategy_exit" or rule.symbol is not None:
                counts["asset_rules"] += 1
            elif rule_type not in {"strategy_spec", "strategy"}:
                counts["global_rules"] += 1

        runtime_fields = {
            "position_qty",
            "avg_cost",
            "market_price",
            "atr_value",
            "atr_timeframe",
            "stop_loss_price",
            "take_profit_price",
        }
        page_items = [
            {
                "symbol": item["symbol"],
                "settings": item["settings"],
                "runtime": {
                    key: value
                    for key, value in item["runtime"].items()
                    if key in runtime_fields
                },
                "stats": {
                    "triggered_orders": item["stats"].get("triggered_orders", 0),
                    "intercepted_orders": item["stats"].get("intercepted_orders", 0),
                },
            }
            for item in summary["items"]
        ]

        return {
            "items": page_items,
            "metrics": {
                "strategy_signals": max(
                    len(intents),
                    event_count("strategy.intent"),
                ),
                "exit_updates": event_count("update", "price", "settings"),
                "triggered_orders": len(orders),
                "intercepted_orders": event_count("intercept"),
                "blocked_orders": event_count("block", "reject", "ignored"),
            },
            "signal_sources": signal_sources,
            "spec": {
                "spec_version": "risk-spec/v0",
                **counts,
            },
            "timestamp": summary.get("timestamp"),
        }

    async def list_exit_logs_page(
        self,
        *,
        page: int,
        page_size: int,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> Mapping[str, Any]:
        async with self._lock:
            items = [
                item
                for item in reversed(self._exit_logs)
                if self._exit_record_in_range(item, start=start, end=end)
            ]
        total = len(items)
        offset = (page - 1) * page_size
        return {
            "items": items[offset : offset + page_size],
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_next": offset + page_size < total,
        }


    def _order_runner_audit_summary_for_symbol(
        self,
        symbol: str,
        audits: Sequence[_OrderRunnerExecutionAudit],
    ) -> dict[str, Any]:
        normalized_symbol = self._normalize_symbol(symbol)
        items = [
            item
            for item in audits
            if self._normalize_symbol(item.symbol) == normalized_symbol
        ]
        slippage = [
            float(item.realized_slippage_ticks)
            for item in items
            if item.realized_slippage_ticks is not None
        ]
        attempts = [float(item.attempt) for item in items]
        filled = [item for item in items if item.status == "filled"]
        return {
            "planned": len(items),
            "submitted": sum(1 for item in items if item.status in {"submitted", "filled"}),
            "filled": len(filled),
            "shadowPlanned": sum(1 for item in items if item.shadow),
            "reviewRequired": sum(1 for item in items if item.review_required),
            "fallbackUsed": sum(1 for item in items if item.fallback_used),
            "avgAttempts": sum(attempts) / len(attempts) if attempts else 0.0,
            "avgRealizedSlippageTicks": sum(slippage) / len(slippage) if slippage else 0.0,
            "latest": [
                item.as_dict()
                for item in sorted(items, key=lambda audit: audit.updated_at, reverse=True)[:10]
            ],
        }

    async def shutdown(self) -> None:  # pragma: no cover - placeholder for parity
        self._position_execution_prefetch_stopping = True
        await self.stop_live_position_orders()
        position_prefetch = tuple(self._position_execution_prefetch.values())
        for task in position_prefetch:
            task.cancel()
        if position_prefetch:
            await asyncio.gather(*position_prefetch, return_exceptions=True)
        self._position_execution_prefetch.clear()
        refresh_task = self._subscription_refresh_task
        if refresh_task is not None:
            refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await refresh_task
        for task in list(self._spec_position_refresh_tasks.values()):
            task.cancel()
        for task in list(self._spec_position_refresh_tasks.values()):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._spec_position_refresh_tasks.clear()
        async with self._subscription_sync_lock:
            await self._release_all_market_data_subscriptions_locked()
        return None

    async def stop_live_position_orders(self) -> None:
        await self._live_position_orders.stop()

    def _normalize_symbol(self, symbol: str | None) -> str | None:
        if symbol is None:
            return None
        try:
            cleaned = str(symbol).strip().upper()
        except Exception:
            return None
        return cleaned or None

    def is_symbol_disabled(self, symbol: str | None) -> bool:
        normalized = self._normalize_symbol(symbol)
        return bool(normalized and normalized in self._disabled_symbols)

    def _normalize_timeframe(self, timeframe: str | None) -> str | None:
        if timeframe is None:
            return None
        cleaned = timeframe.strip().lower()
        if not cleaned:
            return None
        if cleaned.startswith("bar_"):
            return cleaned
        if cleaned[0].isdigit():
            return f"bar_{cleaned}"
        return cleaned

    def _exit_cooldown_key(self, symbol: str, account: str | None) -> str:
        normalized_symbol = (symbol or "").strip().upper() or symbol
        normalized_account = (account or "").strip().upper() or "default"
        return f"strategy.exit.cooldown:{normalized_account}:{normalized_symbol}"

    def _reduce_order_guard_key(self, symbol: str, account: str | None) -> str:
        normalized_symbol = (symbol or "").strip().upper() or symbol
        normalized_account = (account or "").strip().upper() or "default"
        return f"risk.reduce.guard:{normalized_account}:{normalized_symbol}"

    def _close_order_guard_key(self, symbol: str, account: str | None) -> str:
        normalized_symbol = (symbol or "").strip().upper() or symbol
        normalized_account = (account or "").strip().upper() or "default"
        return f"risk.close.guard:{normalized_account}:{normalized_symbol}"

    def _clear_close_order_guard(self, *, symbol: str, account: str | None) -> None:
        self._close_order_guards.pop(self._close_order_guard_key(symbol, account), None)

    async def _load_close_order_guard_from_redis(self, key: str) -> _CloseOrderGuard | None:
        if self._redis_manager is None:
            return None
        try:
            client = await self._redis_manager.get_client()
            raw = await client.get(key)
        except Exception:
            return None
        if raw is None:
            return None
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", errors="ignore").strip()
        else:
            text = str(raw).strip()
        if not text:
            return None
        try:
            payload = json.loads(text)
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        side_raw = payload.get("side")
        try:
            side = OrderSide(str(side_raw).strip().upper())
        except Exception:
            return None
        submitted_at = payload.get("submitted_at")
        if isinstance(submitted_at, str):
            try:
                parsed = datetime.fromisoformat(submitted_at)
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
        else:
            return None
        observed_position = self._to_float(payload.get("observed_position"))
        if observed_position is None:
            return None
        submitted_quantity = self._to_float(payload.get("submitted_quantity")) or 0.0
        account = payload.get("account")
        if account is not None:
            account = str(account).strip() or None
        return _CloseOrderGuard(
            observed_position=float(observed_position),
            side=side,
            submitted_at=parsed,
            submitted_quantity=max(float(submitted_quantity), 0.0),
            account=account,
        )

    async def _store_close_order_guard_to_redis(self, key: str, guard: _CloseOrderGuard) -> None:
        if self._redis_manager is None:
            return
        ttl = max(1, int(math.ceil(self._exit_order_guard_stale_seconds)))
        payload = {
            "observed_position": float(guard.observed_position),
            "side": guard.side.value,
            "submitted_at": guard.submitted_at.astimezone(timezone.utc).isoformat(),
            "submitted_quantity": max(float(guard.submitted_quantity or 0.0), 0.0),
            "account": guard.account,
        }
        try:
            client = await self._redis_manager.get_client()
            await client.set(key, json.dumps(payload), ex=ttl)
        except Exception:
            return

    async def _delete_close_order_guard_from_redis(self, key: str) -> None:
        if self._redis_manager is None:
            return
        try:
            client = await self._redis_manager.get_client()
            await client.delete(key)
        except Exception:
            return

    def _clear_reduce_order_guard(self, *, symbol: str, account: str | None) -> None:
        self._reduce_order_guards.pop(self._reduce_order_guard_key(symbol, account), None)

    def _resolve_reduce_guard(
        self,
        *,
        symbol: str,
        account: str | None,
    ) -> _ReduceOrderGuard | None:
        primary_key = self._reduce_order_guard_key(symbol, account)
        guard = self._reduce_order_guards.get(primary_key)
        if guard is not None:
            return guard
        if account:
            return self._reduce_order_guards.get(self._reduce_order_guard_key(symbol, None))
        normalized_symbol = (symbol or "").strip().upper()
        suffix = f":{normalized_symbol}"
        candidates = [
            candidate
            for key, candidate in self._reduce_order_guards.items()
            if key.endswith(suffix)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.submitted_at)

    def _close_guard_block_reason(self, age_seconds: float) -> str:
        if age_seconds <= self._exit_order_guard_seconds:
            return "close_guard_active"
        return "close_guard_waiting_position_sync"

    def _is_unfilled_terminal_exit_order(self, order: Mapping[str, Any]) -> bool:
        status = str(order.get("status") or "").strip()
        if status not in {
            OrderStatus.CANCELLED.value,
            OrderStatus.API_CANCELLED.value,
            OrderStatus.INACTIVE.value,
            OrderStatus.REJECTED.value,
        }:
            return False
        filled_quantity = self._to_float(
            order.get("filled_quantity")
            or order.get("filledQuantity")
            or order.get("filled")
        )
        return filled_quantity is None or filled_quantity <= self._exit_position_epsilon

    def _reduce_guard_block_reason(self, age_seconds: float) -> str:
        if age_seconds <= self._exit_order_guard_seconds:
            return "reduce_guard_active"
        return "reduce_guard_waiting_position_sync"

    @staticmethod
    def _apply_position_contract_to_submission(
        submission: "OrderSubmissionRequest",
        position: PositionState | None,
    ) -> None:
        if position is None:
            return
        if position.local_symbol:
            submission.local_symbol = position.local_symbol
        if position.contract_id is None:
            return
        submission.contract_fingerprint = f"conid:{int(position.contract_id)}"
        raw_payload = (
            dict(submission.raw_payload)
            if isinstance(submission.raw_payload, Mapping)
            else {}
        )
        raw_payload.setdefault("contract_id", int(position.contract_id))
        submission.raw_payload = raw_payload

    async def _cancel_conflicting_broker_exit_orders(
        self,
        *,
        symbol: str,
        account: str | None,
        side: OrderSide,
        position: PositionState | None,
        rule_id: str | None,
    ) -> bool:
        client = self._orders_client
        if client is None:
            return True
        cancel_matching = getattr(client, "cancel_matching_exit_orders", None)
        if not callable(cancel_matching):
            return True
        contract_id = position.contract_id if position is not None else None
        local_symbol = position.local_symbol if position is not None else None
        try:
            result = await cancel_matching(
                symbol=symbol,
                account=account,
                side=side.value,
                contract_id=int(contract_id) if contract_id is not None else None,
                local_symbol=local_symbol,
                reason="Cancelled before risk hard close",
            )
        except Exception:
            LOGGER.warning(
                "Failed to cancel conflicting broker exit orders before hard close",
                extra={
                    "event": "risk.close.exit_cleanup_failed",
                    "symbol": symbol,
                    "account": account,
                    "side": side.value,
                    "contract_id": contract_id,
                    "local_symbol": local_symbol,
                    "rule_id": rule_id,
                },
                exc_info=True,
            )
            return False
        if not isinstance(result, Mapping):
            return False
        cancelled = result.get("cancelled") if isinstance(result, Mapping) else None
        failed = result.get("failed") if isinstance(result, Mapping) else None
        if cancelled or failed:
            LOGGER.warning(
                "Cancelled conflicting broker exit orders before hard close",
                extra={
                    "event": "risk.close.exit_cleanup",
                    "symbol": symbol,
                    "account": account,
                    "side": side.value,
                    "contract_id": contract_id,
                    "local_symbol": local_symbol,
                    "rule_id": rule_id,
                    "cancelled": cancelled,
                    "failed": failed,
                },
            )
        return not bool(failed)

    def _resolve_reduce_target_abs(
        self,
        pending: "_PendingOrder",
        *,
        current_position: float,
    ) -> float:
        metrics = pending.event.metrics or {}
        target_value = metrics.get("target_position")
        if isinstance(target_value, (int, float)):
            return max(0.0, abs(float(target_value)))
        fallback = abs(float(current_position)) - abs(float(pending.action.quantity or 0.0))
        return max(0.0, fallback)

    async def _prepare_reduce_order(
        self,
        pending: "_PendingOrder",
    ) -> tuple[bool, str | None]:
        if (pending.event.metrics or {}).get("strategy_position_scope"):
            from .strategy_positions import prepare
            allowed, reason, _account = await prepare(self, pending)
            return allowed, reason
        store = self._state_store
        symbol = pending.submission.symbol
        if store is None:
            return True, None

        position = await store.get_position(symbol)
        if position is None:
            stats = self._stats_for_symbol(symbol)
            stats.blocked_orders += 1
            stats.intercepted_orders += 1
            self._append_exit_log(
                symbol=symbol,
                event="exit.order.blocked",
                level="WARN",
                details={
                    "rule_id": pending.event.rule_id,
                    "reason": "position_unavailable",
                    "action": pending.action.action.value,
                },
            )
            return False, "position_unavailable"

        current_position = float(position.quantity)
        current_abs = abs(current_position)
        target_abs = self._resolve_reduce_target_abs(pending, current_position=current_position)
        epsilon = max(self.engine.settings.position_epsilon, self._exit_position_epsilon)
        now = datetime.now(timezone.utc)
        if self.is_position_snapshot_stale(position, now=now):
            recovered = await self.recover_stale_position_snapshot(
                position,
                reason="reduce_position_snapshot_stale",
            )
            now = datetime.now(timezone.utc)
            if recovered is not None and not self.is_position_snapshot_stale(
                recovered,
                now=now,
            ):
                position = recovered
                current_position = float(position.quantity)
                current_abs = abs(current_position)
                target_abs = self._resolve_reduce_target_abs(
                    pending,
                    current_position=current_position,
                )
            else:
                age_seconds = self._position_snapshot_age_seconds(
                    recovered or position,
                    now=now,
                )
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="exit.order.blocked",
                    level="WARN",
                    details={
                        "rule_id": pending.event.rule_id,
                        "reason": "position_snapshot_stale",
                        "action": pending.action.action.value,
                        "current_position": current_position,
                        "target_abs": target_abs,
                        "position_updated_at": (
                            (recovered or position).updated_at.isoformat()
                            if (recovered or position).updated_at
                            else None
                        ),
                        "position_snapshot_age_seconds": age_seconds,
                        "position_snapshot_stale_seconds": (
                            self.settings.position_snapshot_stale_seconds
                        ),
                    },
                )
                LOGGER.warning(
                    "Skipping risk reduce for %s; position snapshot recovery did not produce a fresh snapshot",
                    symbol,
                    extra={
                        "event": "risk.reduce.blocked",
                        "rule_id": pending.event.rule_id,
                        "symbol": symbol,
                        "reason": "position_snapshot_stale",
                        "current_position": current_position,
                        "target_abs": target_abs,
                        "position_updated_at": (
                            (recovered or position).updated_at.isoformat()
                            if (recovered or position).updated_at
                            else None
                        ),
                        "position_snapshot_age_seconds": age_seconds,
                        "position_snapshot_stale_seconds": (
                            self.settings.position_snapshot_stale_seconds
                        ),
                    },
                )
                return False, "position_snapshot_stale"
        close_guard = self._close_order_guards.get(
            self._close_order_guard_key(symbol, position.account)
        )
        if close_guard is None and position.account:
            close_guard = self._close_order_guards.get(self._close_order_guard_key(symbol, None))
        if close_guard is not None:
            close_guard_age_seconds = (now - close_guard.submitted_at).total_seconds()
            if close_guard_age_seconds <= self._exit_order_guard_stale_seconds:
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                reason = self._close_guard_block_reason(close_guard_age_seconds)
                self._append_exit_log(
                    symbol=symbol,
                    event="exit.order.blocked",
                    level="WARN",
                    details={
                        "rule_id": pending.event.rule_id,
                        "reason": reason,
                        "current_position": current_position,
                        "target_abs": target_abs,
                        "inflight_close_quantity": close_guard.submitted_quantity,
                    },
                )
                LOGGER.warning(
                    "Skipping risk reduce for %s; in-flight close already exists",
                    symbol,
                    extra={
                        "event": "risk.reduce.blocked",
                        "rule_id": pending.event.rule_id,
                        "symbol": symbol,
                        "reason": reason,
                        "current_position": current_position,
                        "target_abs": target_abs,
                        "inflight_close_quantity": close_guard.submitted_quantity,
                    },
                )
                return False, reason
        guard_key = self._reduce_order_guard_key(symbol, position.account)
        guard = self._reduce_order_guards.get(guard_key)

        if current_abs <= target_abs + epsilon:
            self._clear_reduce_order_guard(symbol=symbol, account=position.account)
            stats = self._stats_for_symbol(symbol)
            stats.blocked_orders += 1
            stats.intercepted_orders += 1
            self._append_exit_log(
                symbol=symbol,
                event="exit.order.blocked",
                level="INFO",
                details={
                    "rule_id": pending.event.rule_id,
                    "reason": "position_already_within_limit",
                    "target_abs": target_abs,
                    "current_position": current_position,
                },
            )
            return False, "position_already_within_limit"

        if (
            guard is not None
            and abs(current_position - guard.observed_position) <= epsilon
            and abs(target_abs - guard.target_abs) <= epsilon
        ):
            guard_age_seconds = (now - guard.submitted_at).total_seconds()
            if guard_age_seconds <= self._exit_order_guard_stale_seconds:
                reason = self._reduce_guard_block_reason(guard_age_seconds)
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                self._append_exit_log(
                    symbol=symbol,
                    event="exit.order.blocked",
                    level="WARN",
                    details={
                        "rule_id": pending.event.rule_id,
                        "reason": reason,
                        "current_position": current_position,
                        "target_abs": target_abs,
                        "guard_age_seconds": guard_age_seconds,
                        "guard_stale_after_seconds": self._exit_order_guard_stale_seconds,
                    },
                )
                LOGGER.warning(
                    "Skipping duplicate risk reduce for %s; position has not changed since last reduction submission",
                    symbol,
                    extra={
                        "event": "risk.reduce.blocked",
                        "rule_id": pending.event.rule_id,
                        "symbol": symbol,
                        "reason": reason,
                        "current_position": current_position,
                        "target_abs": target_abs,
                        "guard_age_seconds": guard_age_seconds,
                        "guard_stale_after_seconds": self._exit_order_guard_stale_seconds,
                    },
                )
                return False, reason
            self._clear_reduce_order_guard(symbol=symbol, account=position.account)
            LOGGER.error(
                "Releasing stale reduce guard for %s after %ss with unchanged position; allowing a retry",
                symbol,
                round(guard_age_seconds, 3),
                extra={
                    "event": "risk.reduce.guard_released",
                    "rule_id": pending.event.rule_id,
                    "symbol": symbol,
                    "current_position": current_position,
                    "target_abs": target_abs,
                    "guard_age_seconds": guard_age_seconds,
                    "guard_stale_after_seconds": self._exit_order_guard_stale_seconds,
                },
            )
        elif guard is not None:
            self._clear_reduce_order_guard(symbol=symbol, account=position.account)

        pending.submission.side = OrderSide.SELL if current_position > 0 else OrderSide.BUY
        pending.submission.quantity = current_abs - target_abs
        pending.submission.account = position.account or pending.submission.account
        if position.currency:
            pending.submission.currency = position.currency
        if position.sec_type:
            pending.submission.sec_type = position.sec_type
        self._apply_position_contract_to_submission(pending.submission, position)
        self._apply_risk_exit_route(
            pending.submission,
            sec_type=position.sec_type,
            exchange=position.exchange,
        )
        pending.action = RiskAction(
            action=pending.action.action,
            symbol=pending.action.symbol,
            side=pending.submission.side,
            quantity=pending.submission.quantity,
            description=pending.action.description,
        )
        pending.reduce_guard = _ReduceOrderGuard(
            observed_position=current_position,
            target_abs=target_abs,
            submitted_at=now,
            account=position.account,
        )
        return True, None

    def _pending_close_guard_key(self, pending: "_PendingOrder", account: str | None) -> str:
        metrics = pending.event.metrics or {}
        symbol = pending.submission.symbol
        if metrics.get("risk_rule_type") == "no_overnight_positions":
            contract = metrics.get("contract_id") or metrics.get("local_symbol")
            symbol = f"{symbol}:contract:{contract}"
        return self._close_order_guard_key(symbol, account)

    async def _prepare_session_close_order(self, pending: "_PendingOrder") -> tuple[bool, str | None, str | None]:
        """Use exact contract/account guards for a clock-driven liquidation."""
        position = await self._session_risk_position(pending.event)
        if position is not None and self.is_position_snapshot_stale(position):
            refreshed = await self.refresh_positions_from_account(reason="no_overnight_close_guard")
            position = await self._session_risk_position(pending.event) if refreshed is not None else None
        if position is None or self.is_position_snapshot_stale(position):
            self._append_exit_log(symbol=pending.event.symbol, event="risk.no_overnight.position_unavailable",
                level="ERROR", details={"reason": "fresh_account_contract_snapshot_required"})
            return False, "position_unavailable", None
        epsilon = max(self.engine.settings.position_epsilon, self._exit_position_epsilon)
        if abs(position.quantity) <= epsilon:
            return False, "position_flat", position.account
        side = OrderSide.SELL if position.quantity > 0 else OrderSide.BUY
        try:
            active = await self._list_active_risk_exit_orders(
                symbol=position.symbol, account=position.account, side=side,
                contract_id=position.contract_id, local_symbol=position.local_symbol,
                strict=True,
            )
        except Exception as exc:
            self._append_exit_log(symbol=position.symbol, event="risk.no_overnight.exit_state_unavailable",
                level="ERROR", details={"reason": str(exc)})
            return False, "active_exit_snapshot_unavailable", position.account
        if active:
            self._append_exit_log(symbol=position.symbol, event="risk.no_overnight.exit_pending",
                level="WARN", details={"reason": "active_exit_order_exists", "order_id": active[0].get("id")})
            return False, "active_exit_order_exists", position.account
        key = self._pending_close_guard_key(pending, position.account)
        guard = self._close_order_guards.get(key)
        if guard is None:
            guard = await self._load_close_order_guard_from_redis(key)
        now = datetime.now(timezone.utc)
        if guard is not None and (now - guard.submitted_at).total_seconds() <= self._exit_order_guard_seconds:
            return False, "close_guard_waiting_position_sync", position.account
        if guard is not None:
            self._close_order_guards.pop(key, None)
            await self._delete_close_order_guard_from_redis(key)
        pending.submission.side = side
        pending.submission.quantity = abs(position.quantity)
        pending.submission.account = position.account
        if position.currency:
            pending.submission.currency = position.currency
        if position.sec_type:
            pending.submission.sec_type = position.sec_type
        self._apply_position_contract_to_submission(pending.submission, position)
        self._apply_risk_exit_route(pending.submission, sec_type=position.sec_type, exchange=position.exchange)
        pending.action = replace(pending.action, side=side, quantity=abs(position.quantity))
        pending.close_guard = _CloseOrderGuard(observed_position=position.quantity, side=side,
            submitted_at=now, submitted_quantity=abs(position.quantity), account=position.account)
        return True, None, position.account

    async def _prepare_close_order(
        self,
        pending: "_PendingOrder",
    ) -> tuple[bool, str | None, str | None]:
        if (pending.event.metrics or {}).get("strategy_position_scope"):
            from .strategy_positions import prepare
            return await prepare(self, pending)
        if (pending.event.metrics or {}).get("risk_rule_type") == "no_overnight_positions":
            return await self._prepare_session_close_order(pending)
        store = self._state_store
        symbol = pending.submission.symbol
        if store is None:
            return True, None, None

        position = await store.get_position(symbol)
        if position is None:
            stats = self._stats_for_symbol(symbol)
            stats.blocked_orders += 1
            stats.intercepted_orders += 1
            self._append_exit_log(
                symbol=symbol,
                event="exit.order.blocked",
                level="WARN",
                details={
                    "rule_id": pending.event.rule_id,
                    "reason": "position_flat_or_unavailable",
                },
            )
            LOGGER.warning(
                "Skipping risk close for %s; account position is flat or unavailable",
                symbol,
                extra={
                    "event": "risk.exit.blocked",
                    "rule_id": pending.event.rule_id,
                    "symbol": symbol,
                    "reason": "position_flat_or_unavailable",
                },
            )
            return False, "position_flat_or_unavailable", None

        current_position = float(position.quantity)
        epsilon = max(self.engine.settings.position_epsilon, self._exit_position_epsilon)
        if abs(current_position) <= epsilon:
            clear_key = self._close_order_guard_key(symbol, position.account)
            self._close_order_guards.pop(clear_key, None)
            await self._delete_close_order_guard_from_redis(clear_key)
            stats = self._stats_for_symbol(symbol)
            stats.blocked_orders += 1
            stats.intercepted_orders += 1
            self._append_exit_log(
                symbol=symbol,
                event="exit.order.blocked",
                level="WARN",
                details={
                    "rule_id": pending.event.rule_id,
                    "reason": "position_flat_or_unavailable",
                },
            )
            LOGGER.warning(
                "Skipping risk close for %s; account position is flat or unavailable",
                symbol,
                extra={
                    "event": "risk.exit.blocked",
                    "rule_id": pending.event.rule_id,
                    "symbol": symbol,
                    "reason": "position_flat_or_unavailable",
                },
            )
            return False, "position_flat_or_unavailable", position.account

        now = datetime.now(timezone.utc)
        if self.is_position_snapshot_stale(position, now=now):
            recovered = await self.recover_stale_position_snapshot(
                position,
                reason="close_position_snapshot_stale",
            )
            now = datetime.now(timezone.utc)
            if recovered is not None and not self.is_position_snapshot_stale(
                recovered,
                now=now,
            ):
                position = recovered
                current_position = float(position.quantity)
                if abs(current_position) <= epsilon:
                    clear_key = self._close_order_guard_key(symbol, position.account)
                    self._close_order_guards.pop(clear_key, None)
                    await self._delete_close_order_guard_from_redis(clear_key)
                    stats = self._stats_for_symbol(symbol)
                    stats.blocked_orders += 1
                    stats.intercepted_orders += 1
                    self._append_exit_log(
                        symbol=symbol,
                        event="exit.order.blocked",
                        level="WARN",
                        details={
                            "rule_id": pending.event.rule_id,
                            "reason": "position_flat_or_unavailable",
                        },
                    )
                    return False, "position_flat_or_unavailable", position.account
            else:
                stale_position = recovered or position
                stats = self._stats_for_symbol(symbol)
                stats.blocked_orders += 1
                stats.intercepted_orders += 1
                age_seconds = self._position_snapshot_age_seconds(
                    stale_position,
                    now=now,
                )
                self._append_exit_log(
                    symbol=symbol,
                    event="exit.order.blocked",
                    level="WARN",
                    details={
                        "rule_id": pending.event.rule_id,
                        "reason": "position_snapshot_stale",
                        "current_position": current_position,
                        "position_updated_at": (
                            stale_position.updated_at.isoformat()
                            if stale_position.updated_at
                            else None
                        ),
                        "position_snapshot_age_seconds": age_seconds,
                        "position_snapshot_stale_seconds": (
                            self.settings.position_snapshot_stale_seconds
                        ),
                    },
                )
                LOGGER.warning(
                    "Skipping risk close for %s; position snapshot recovery did not produce a fresh snapshot",
                    symbol,
                    extra={
                        "event": "risk.close.blocked",
                        "rule_id": pending.event.rule_id,
                        "symbol": symbol,
                        "reason": "position_snapshot_stale",
                        "current_position": current_position,
                        "position_updated_at": (
                            stale_position.updated_at.isoformat()
                            if stale_position.updated_at
                            else None
                        ),
                        "position_snapshot_age_seconds": age_seconds,
                        "position_snapshot_stale_seconds": (
                            self.settings.position_snapshot_stale_seconds
                        ),
                    },
                )
                return False, "position_snapshot_stale", position.account

        expected_side = OrderSide.SELL if current_position > 0 else OrderSide.BUY
        close_quantity = abs(current_position)
        resolved_account = position.account or pending.submission.account
        active_exit_orders = await self._list_active_risk_exit_orders(
            symbol=symbol,
            account=resolved_account,
            side=expected_side,
            exclude_command_id=pending.submission.command_id,
        )
        if active_exit_orders:
            stats = self._stats_for_symbol(symbol)
            stats.blocked_orders += 1
            stats.intercepted_orders += 1
            active_order = active_exit_orders[0]
            active_order_id = active_order.get("id")
            active_command_id = active_order.get("command_id")
            self._append_exit_log(
                symbol=symbol,
                event="exit.order.blocked",
                level="WARN",
                details={
                    "rule_id": pending.event.rule_id,
                    "reason": "active_exit_order_exists",
                    "current_position": current_position,
                    "expected_side": expected_side.value,
                    "active_order_id": active_order_id,
                    "active_command_id": active_command_id,
                },
            )
            LOGGER.warning(
                "Skipping duplicate risk close for %s; active risk exit order already exists",
                symbol,
                extra={
                    "event": "risk.close.blocked",
                    "rule_id": pending.event.rule_id,
                    "symbol": symbol,
                    "reason": "active_exit_order_exists",
                    "current_position": current_position,
                    "expected_side": expected_side.value,
                    "active_order_id": active_order_id,
                    "active_command_id": active_command_id,
                },
            )
            return False, "active_exit_order_exists", resolved_account
        reduce_guard = self._resolve_reduce_guard(symbol=symbol, account=resolved_account)
        if reduce_guard is not None:
            reduce_guard_age_seconds = (now - reduce_guard.submitted_at).total_seconds()
            if reduce_guard_age_seconds <= self._exit_order_guard_stale_seconds:
                current_abs = abs(current_position)
                if current_abs > reduce_guard.target_abs + epsilon:
                    reason = self._reduce_guard_block_reason(reduce_guard_age_seconds)
                    stats = self._stats_for_symbol(symbol)
                    stats.blocked_orders += 1
                    stats.intercepted_orders += 1
                    self._append_exit_log(
                        symbol=symbol,
                        event="exit.order.blocked",
                        level="WARN",
                        details={
                            "rule_id": pending.event.rule_id,
                            "reason": reason,
                            "current_position": current_position,
                            "target_abs": reduce_guard.target_abs,
                            "guard_age_seconds": reduce_guard_age_seconds,
                        },
                    )
                    LOGGER.warning(
                        "Skipping risk close for %s; in-flight reduce is still waiting for position sync",
                        symbol,
                        extra={
                            "event": "risk.close.blocked",
                            "rule_id": pending.event.rule_id,
                            "symbol": symbol,
                            "reason": reason,
                            "current_position": current_position,
                            "target_abs": reduce_guard.target_abs,
                            "guard_age_seconds": reduce_guard_age_seconds,
                        },
                    )
                    return False, reason, resolved_account
                self._clear_reduce_order_guard(symbol=symbol, account=reduce_guard.account)
        guard_key = self._close_order_guard_key(symbol, resolved_account)
        guard = self._close_order_guards.get(guard_key)
        if guard is None:
            restored = await self._load_close_order_guard_from_redis(guard_key)
            if restored is not None:
                self._close_order_guards[guard_key] = restored
                guard = restored
        if guard is None:
            fallback_keys: list[str] = []
            if resolved_account:
                fallback_keys.append(self._close_order_guard_key(symbol, None))
            else:
                normalized_symbol = (symbol or "").strip().upper()
                suffix = f":{normalized_symbol}"
                fallback_keys.extend(
                    key for key in self._close_order_guards.keys() if key.endswith(suffix)
                )
            for candidate_key in fallback_keys:
                candidate = self._close_order_guards.get(candidate_key)
                if candidate is None or candidate.side != expected_side:
                    continue
                if guard is None or candidate.submitted_at > guard.submitted_at:
                    guard = candidate
                    guard_key = candidate_key
        if guard is None and self._redis_manager is not None:
            redis_candidate_keys: list[str] = []
            if resolved_account:
                redis_candidate_keys.append(self._close_order_guard_key(symbol, None))
            redis_candidate_keys.append(guard_key)
            for candidate_key in redis_candidate_keys:
                restored = await self._load_close_order_guard_from_redis(candidate_key)
                if restored is None or restored.side != expected_side:
                    continue
                self._close_order_guards[candidate_key] = restored
                if guard is None or restored.submitted_at > guard.submitted_at:
                    guard = restored
                    guard_key = candidate_key
        if guard is not None and guard.side == expected_side:
            guard_age_seconds = (now - guard.submitted_at).total_seconds()
            if guard_age_seconds <= self._exit_order_guard_stale_seconds:
                inflight_quantity = max(float(guard.submitted_quantity or 0.0), 0.0)
                if guard_age_seconds <= self._exit_order_guard_seconds:
                    reason = self._close_guard_block_reason(guard_age_seconds)
                    stats = self._stats_for_symbol(symbol)
                    stats.blocked_orders += 1
                    stats.intercepted_orders += 1
                    self._append_exit_log(
                        symbol=symbol,
                        event="exit.order.blocked",
                        level="WARN",
                        details={
                            "rule_id": pending.event.rule_id,
                            "reason": reason,
                            "current_position": current_position,
                            "expected_side": expected_side.value,
                            "guard_age_seconds": guard_age_seconds,
                            "guard_stale_after_seconds": self._exit_order_guard_stale_seconds,
                            "inflight_quantity": inflight_quantity,
                        },
                    )
                    LOGGER.warning(
                        "Skipping duplicate risk close for %s; close guard cooldown is still active",
                        symbol,
                        extra={
                            "event": "risk.close.blocked",
                            "rule_id": pending.event.rule_id,
                            "symbol": symbol,
                            "reason": reason,
                            "current_position": current_position,
                            "expected_side": expected_side.value,
                            "guard_age_seconds": guard_age_seconds,
                            "guard_stale_after_seconds": self._exit_order_guard_stale_seconds,
                            "inflight_quantity": inflight_quantity,
                        },
                    )
                    return False, reason, resolved_account
            self._close_order_guards.pop(guard_key, None)
            await self._delete_close_order_guard_from_redis(guard_key)
            reason = (
                "no_active_exit_order"
                if guard_age_seconds <= self._exit_order_guard_stale_seconds
                else "close_guard_stale"
            )
            LOGGER.error(
                "Releasing close guard for %s after %ss (%s); allowing a retry",
                symbol,
                round(guard_age_seconds, 3),
                reason,
                extra={
                    "event": "risk.close.guard_released",
                    "rule_id": pending.event.rule_id,
                    "symbol": symbol,
                    "current_position": current_position,
                    "expected_side": expected_side.value,
                    "guard_age_seconds": guard_age_seconds,
                    "guard_stale_after_seconds": self._exit_order_guard_stale_seconds,
                    "reason": reason,
                },
            )
        elif guard is not None:
            self._close_order_guards.pop(guard_key, None)
            await self._delete_close_order_guard_from_redis(guard_key)

        pending.submission.side = expected_side
        pending.submission.quantity = close_quantity
        pending.submission.account = resolved_account
        if position.currency:
            pending.submission.currency = position.currency
        if position.sec_type:
            pending.submission.sec_type = position.sec_type
        self._apply_position_contract_to_submission(pending.submission, position)
        self._apply_risk_exit_route(
            pending.submission,
            sec_type=position.sec_type,
            exchange=position.exchange,
        )
        cleanup_confirmed = await self._cancel_conflicting_broker_exit_orders(
            symbol=symbol,
            account=resolved_account,
            side=expected_side,
            position=position,
            rule_id=pending.event.rule_id,
        )
        if not cleanup_confirmed:
            return False, "broker_exit_cleanup_unconfirmed", resolved_account
        pending.action = RiskAction(
            action=pending.action.action,
            symbol=pending.action.symbol,
            side=expected_side,
            quantity=close_quantity,
            description=pending.action.description,
        )
        pending.close_guard = _CloseOrderGuard(
            observed_position=current_position,
            side=expected_side,
            submitted_at=now,
            submitted_quantity=close_quantity + (
                max(float(guard.submitted_quantity or 0.0), 0.0)
                if guard is not None and guard.side == expected_side
                else 0.0
            ),
            account=resolved_account,
        )
        return True, None, resolved_account

    async def _acquire_exit_cooldown(
        self,
        *,
        rule_id: str,
        symbol: str,
        account: str | None,
        cooldown_seconds: float | None = None,
    ) -> tuple[bool, str]:
        cooldown = max(0.0, float(cooldown_seconds or 0.0))
        if cooldown <= 0:
            return True, "disabled"
        key = self._exit_cooldown_key(symbol, account)
        now = datetime.now(timezone.utc)
        if self._redis_manager is not None:
            try:
                client = await self._redis_manager.get_client()
                acquired = await client.set(
                    key,
                    now.isoformat(),
                    nx=True,
                    ex=int(cooldown),
                )
                if acquired:
                    return True, "redis"
                return False, "redis"
            except Exception:
                pass
        last = self._exit_cooldown_cache.get(key)
        if last is not None and (now - last).total_seconds() < cooldown:
            return False, "memory"
        self._exit_cooldown_cache[key] = now
        return True, "memory"

    async def _resolve_rule_exit_cooldown_seconds(
        self,
        *,
        rule_id: str,
        symbol: str,
    ) -> float:
        normalized = self._normalize_symbol(symbol)
        if not normalized:
            return 0.0
        async with self._lock:
            candidates = [
                rule
                for rule in self.engine.list_rules()
                if rule.id == rule_id
                and self._normalize_symbol(rule.symbol) == normalized
                and (rule.rule_type or "").strip().lower() == "strategy_exit"
            ]
        if not candidates:
            return 0.0
        config = self._extract_exit_config_from_notes(candidates[0].notes)
        cooldown = self._to_float(config.get("exit_cooldown_seconds"))
        if cooldown is None:
            return max(0.0, float(self.engine.settings.exit_cooldown_seconds or 0.0))
        return max(0.0, float(cooldown))

    async def _release_exit_cooldown(self, *, symbol: str, account: str | None) -> None:
        key = self._exit_cooldown_key(symbol, account)
        if self._redis_manager is not None:
            try:
                client = await self._redis_manager.get_client()
                await client.delete(key)
            except Exception:
                pass
        self._exit_cooldown_cache.pop(key, None)

    def _collect_rule_subscription_targets(self) -> dict[tuple[str, str | None], set[str]]:
        targets: dict[tuple[str, str | None], set[str]] = {}
        for configured_symbol, configured_timeframe in (
            self.settings.market_data_rest_instruments or ()
        ):
            symbol = self._normalize_symbol(configured_symbol)
            if not symbol or self.is_symbol_disabled(symbol):
                continue
            timeframe = self._normalize_timeframe(configured_timeframe)
            targets.setdefault((symbol, timeframe), set()).add("configured")
        for rule in self.engine.list_rules():
            if not rule.enabled:
                continue
            symbol = self._normalize_symbol(rule.symbol)
            if not symbol:
                continue
            if self.is_symbol_disabled(symbol):
                continue
            timeframe = None
            target_timeframe = self._rule_atr_timeframe(rule)
            if target_timeframe is not None:
                spec = self._resolve_atr_subscription_spec(target_timeframe)
                if spec is not None:
                    _resolved_target, source_timeframe = spec
                    timeframe = source_timeframe
            timeframe = self._normalize_timeframe(timeframe)
            if timeframe is None:
                continue
            key = (symbol, timeframe)
            bucket = targets.setdefault(key, set())
            bucket.add(rule.id)
        return targets

    def _spec_atr_subscription_targets_for_symbol(
        self, symbol: str,
    ) -> dict[tuple[str, str], set[str]]:
        """Effective SPEC bar dependencies; no guessed clock or asset fallback."""
        registry = self._spec_runtime_registry
        records = registry.records_for_symbol(symbol) if registry is not None else tuple()
        targets: dict[tuple[str, str], set[str]] = {}
        for record in records:
            target_timeframe = self._spec_ee_atr_timeframe(record)
            if target_timeframe is None:
                continue
            spec = self._resolve_atr_subscription_spec(target_timeframe)
            if spec is None:
                continue
            _target, source_timeframe = spec
            stream = self._normalize_timeframe(source_timeframe)
            if stream is None:
                continue
            targets.setdefault((symbol, stream), set()).add(
                f"spec-ee:{getattr(record, 'strategy_id', 'unknown')}:atr"
            )
        return targets

    async def _collect_position_latest_price_subscription_targets(
        self,
    ) -> dict[tuple[str, str | None], set[str]]:
        store = self._state_store
        if store is None:
            return {}
        try:
            positions = await store.list_positions()
        except Exception:
            LOGGER.exception(
                "Failed to list positions for risk market data subscription sync",
                extra={
                    "event": "risk.market_data.subscription_failure",
                    "reason": "position_target_list_failed",
                },
            )
            return {}
        targets: dict[tuple[str, str | None], set[str]] = {}
        epsilon = max(
            float(getattr(self.settings, "exit_position_epsilon", 1e-4) or 0.0),
            0.0,
        )
        for position in positions:
            symbol = self._normalize_symbol(getattr(position, "symbol", None))
            if not symbol:
                continue
            if self.is_symbol_disabled(symbol):
                continue
            quantity = getattr(position, "quantity", None)
            if not isinstance(quantity, (int, float)) or not math.isfinite(float(quantity)):
                continue
            if abs(float(quantity)) < epsilon:
                continue
            targets[(symbol, None)] = {"position"}
            for key, owners in self._spec_atr_subscription_targets_for_symbol(symbol).items():
                targets.setdefault(key, set()).update(owners)
        return targets

    def _update_subscription_cache(
        self,
        key: tuple[str, str | None],
        *,
        rule_ids: Collection[str] | None = None,
        result: SubscriptionEnsureResult | SubscriptionReleaseResult | None = None,
    ) -> None:
        entry = self._active_rule_subscriptions.get(key)
        if entry is None:
            if rule_ids is None and result is None:
                return
            entry = _SubscriptionCacheEntry()
            self._active_rule_subscriptions[key] = entry
        if rule_ids is not None:
            entry.rule_ids = set(rule_ids)
        if result is not None:
            entry.symbol_state = result.symbol_state
            entry.subscribers = list(result.subscribers)
            entry.dom_subscribers = list(result.dom_subscribers)
            entry.ticker_subscribers = list(result.ticker_subscribers)
            entry.latest_price_subscribers = list(
                getattr(result, "latest_price_subscribers", [])
            )
            entry.bar_subscribers = list(result.bar_subscribers)

    def _resolve_throttles(self, symbol: str, timeframe: str | None) -> Mapping[str, float | None]:
        if self._market_data_throttles:
            return self._market_data_throttles
        if self.settings.market_data_dom_throttle_seconds is None and (
            self.settings.market_data_ticker_throttle_seconds is None
            and self.settings.market_data_bar_throttle_seconds is None
        ):
            return {}
        throttles: dict[str, float | None] = {}
        if self.settings.market_data_dom_throttle_seconds is not None:
            throttles["dom"] = self.settings.market_data_dom_throttle_seconds
        if self.settings.market_data_ticker_throttle_seconds is not None:
            throttles["ticker"] = self.settings.market_data_ticker_throttle_seconds
        if self.settings.market_data_bar_throttle_seconds is not None:
            throttles["bar"] = self.settings.market_data_bar_throttle_seconds
        self._market_data_throttles = throttles
        return throttles

    @staticmethod
    def _subscription_status_has_owner(status: object, owner_id: str) -> bool:
        owner_token = str(owner_id or "").strip()
        if not owner_token:
            return False
        subscriber_groups = (
            getattr(status, "subscribers", None),
            getattr(status, "dom_subscribers", None),
            getattr(status, "ticker_subscribers", None),
            getattr(status, "latest_price_subscribers", None),
            getattr(status, "bar_subscribers", None),
        )
        for subscribers in subscriber_groups:
            if not isinstance(subscribers, Sequence) or isinstance(subscribers, (str, bytes, bytearray)):
                continue
            for subscriber in subscribers:
                if isinstance(subscriber, Mapping):
                    candidate = subscriber.get("owner_id") or subscriber.get("source") or subscriber.get("name")
                else:
                    candidate = (
                        getattr(subscriber, "owner_id", None)
                        or getattr(subscriber, "source", None)
                        or getattr(subscriber, "name", None)
                    )
                if str(candidate or "").strip() == owner_token:
                    return True
        return False

    @classmethod
    def _subscription_status_has_stream_owner(
        cls,
        status: object,
        owner_id: str,
        stream: str,
    ) -> bool:
        stream_key = str(stream or "").strip().lower()
        if stream_key in {"bar", "bars"}:
            subscriber_groups = (getattr(status, "bar_subscribers", None),)
        elif stream_key == "latest_price":
            subscriber_groups = (getattr(status, "latest_price_subscribers", None),)
        elif stream_key == "ticker":
            subscriber_groups = (getattr(status, "ticker_subscribers", None),)
        elif stream_key == "dom":
            subscriber_groups = (getattr(status, "dom_subscribers", None),)
        else:
            subscriber_groups = ()
        for subscribers in subscriber_groups:
            if not isinstance(subscribers, Sequence) or isinstance(subscribers, (str, bytes, bytearray)):
                continue
            probe = SimpleNamespace(
                subscribers=subscribers,
                dom_subscribers=[],
                ticker_subscribers=[],
                latest_price_subscribers=[],
                bar_subscribers=[],
            )
            if cls._subscription_status_has_owner(probe, owner_id):
                return True
        return False

    def _subscription_status_matches_key(
        self,
        status: object,
        key: tuple[str, str | None],
    ) -> bool:
        symbol, timeframe = key
        # Market-data exposes bar subscription IDs with the ``bar_`` prefix
        # (for example ``MNQ|bar_5m``), while callers that originate from a
        # rule or a persisted setting may still supply the human-facing form
        # (``5m``).  Normalize here at the external-service boundary so an
        # existing Risk-owned bar stream is not mistaken for a missing owner
        # and force-restarted on every health-monitor pass.
        timeframe = self._normalize_timeframe(timeframe)
        status_symbol = self._normalize_symbol(getattr(status, "symbol", None))
        if status_symbol != symbol:
            return False
        subscription_id = str(getattr(status, "subscription_id", "") or "").strip().upper()
        expected_id = symbol if timeframe is None else f"{symbol}|{timeframe}"
        if subscription_id:
            return subscription_id == expected_id.upper()
        raw_timeframe = getattr(status, "timeframe", None)
        status_timeframe = self._normalize_timeframe(str(raw_timeframe) if raw_timeframe is not None else None)
        return status_timeframe == timeframe

    def _subscription_key_from_status(
        self,
        status: object,
    ) -> tuple[str, str | None] | None:
        symbol = self._normalize_symbol(getattr(status, "symbol", None))
        if not symbol:
            return None
        raw_timeframe = getattr(status, "timeframe", None)
        timeframe = self._normalize_timeframe(
            str(raw_timeframe) if raw_timeframe is not None else None
        )
        return (symbol, timeframe)

    async def _release_undesired_downstream_subscriptions(
        self,
        helper: MarketDataSubscriptionBootstrapper,
        owner_id: str,
        *,
        statuses: Sequence[object],
        desired_keys: set[tuple[str, str | None]],
    ) -> set[tuple[str, str | None]]:
        """Release Risk-owned streams that are no longer backed by a target.

        The local cache is intentionally not authoritative here: after a Risk
        service restart, Market Data can still retain an owner for a position
        that has since become flat.
        """

        released: set[tuple[str, str | None]] = set()
        for status in statuses:
            if not self._subscription_status_has_owner(status, owner_id):
                continue
            key = self._subscription_key_from_status(status)
            if key is None or key in desired_keys or key in released:
                continue
            symbol, timeframe = key
            market_open, _next_open = self._market_data_subscription_open(symbol)
            if not market_open:
                # Closed-market cleanup owns this path and already applies a
                # per-market-window dedupe guard.
                continue
            try:
                result = await helper.release_subscription(
                    owner_id,
                    symbol,
                    timeframe,
                    source=owner_id,
                    streams=frozenset(),
                )
            except Exception:
                self.record_subscription_failure()
                LOGGER.exception(
                    "Failed to release stale Risk market data subscription for %s (%s)",
                    symbol,
                    timeframe,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "reason": "undesired_downstream_release_failed",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                    },
                )
                continue
            if result.success:
                released.add(key)
                self._active_rule_subscriptions.pop(key, None)
                LOGGER.info(
                    "Released Risk market data subscription without an active target | symbol=%s timeframe=%s",
                    symbol,
                    timeframe or "latest_price",
                    extra={
                        "event": "risk.market_data.subscription_released",
                        "reason": "no_active_position_or_rule",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                    },
                )
            else:
                self.record_subscription_failure()
                LOGGER.warning(
                    "Failed to release stale Risk market data subscription for %s (%s): %s",
                    symbol,
                    timeframe,
                    result.error,
                )
        return released

    def _downstream_subscription_has_owner(
        self,
        statuses: Sequence[object],
        key: tuple[str, str | None],
        *,
        owner_id: str,
        stream: str,
    ) -> bool:
        for status in statuses:
            if not self._subscription_status_matches_key(status, key):
                continue
            if stream == "latest_price" and self._has_extended_hours_exit(key[0]):
                metadata = getattr(status, "metadata", None)
                if not isinstance(metadata, Mapping) or metadata.get("bar_use_rth") is not False:
                    # The service also returns per-owner request metadata.
                    # Stream diagnostics can occupy the top-level metadata;
                    # only this owner's explicit ETH request is evidence.
                    owners = getattr(status, "latest_price_subscribers", ()) or ()
                    if not any(
                        self._subscription_status_has_owner(SimpleNamespace(subscribers=[owner]), owner_id)
                        and isinstance((owner.get("metadata") if isinstance(owner, Mapping)
                                        else getattr(owner, "metadata", None)), Mapping)
                        and (owner.get("metadata") if isinstance(owner, Mapping)
                             else owner.metadata).get("bar_use_rth") is False
                        for owner in owners
                    ):
                        continue
            if self._subscription_status_has_stream_owner(status, owner_id, stream):
                return True
        return False

    async def _release_closed_downstream_subscriptions(
        self,
        helper: MarketDataSubscriptionBootstrapper,
        owner_id: str,
        *,
        now: datetime,
        statuses: Sequence[object] | None = None,
    ) -> set[tuple[str, str | None]]:
        if statuses is None:
            try:
                statuses = await helper.list_subscriptions()
            except MarketDataServiceUnavailable:
                raise
            except Exception:
                LOGGER.exception(
                    "Failed to list market data subscriptions for risk closed-market cleanup",
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "reason": "list_subscriptions_failed",
                    },
                )
                return set()

        released: set[tuple[str, str | None]] = set()
        for status in statuses:
            if not self._subscription_status_has_owner(status, owner_id):
                continue
            symbol = self._normalize_symbol(getattr(status, "symbol", None))
            if not symbol:
                continue
            raw_timeframe = getattr(status, "timeframe", None)
            timeframe = self._normalize_timeframe(str(raw_timeframe) if raw_timeframe is not None else None)
            market_open, next_open = self._market_data_subscription_open(symbol, now)
            if market_open:
                continue
            should_release = self._record_closed_subscription_window(symbol, next_open)
            if not should_release:
                continue
            if should_release:
                LOGGER.info(
                    "Releasing risk market data subscription for %s (%s); market is closed",
                    symbol,
                    timeframe or "latest_price",
                    extra={
                        "event": "risk.market_data.subscription_released",
                        "reason": "market_closed",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "next_open_at": next_open.isoformat() if next_open is not None else "",
                    },
                )
            try:
                result = await helper.release_subscription(
                    owner_id,
                    symbol,
                    timeframe,
                    source=owner_id,
                    streams=frozenset(),
                )
            except Exception:
                self.record_subscription_failure()
                LOGGER.exception(
                    "Failed to release closed-market risk subscription for %s (%s)",
                    symbol,
                    timeframe,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "reason": "closed_market_release_failed",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                    },
                )
                continue
            if result.success:
                released.add((symbol, timeframe))
                self._active_rule_subscriptions.pop((symbol, timeframe), None)
            else:
                self.record_subscription_failure()
                LOGGER.warning(
                    "Failed to release closed-market risk subscription for %s (%s): %s",
                    symbol,
                    timeframe,
                    result.error,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "reason": "closed_market_release_rejected",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                    },
                )
        return released

    async def _sync_market_data_subscriptions_locked(
        self,
        *,
        seed_atr_history: bool = True,
        reconcile_downstream: bool = False,
    ) -> bool:
        helper = self._market_data_helper
        owner_id = self._market_data_owner_id
        if helper is None or not owner_id:
            self._active_rule_subscriptions.clear()
            return True

        desired = self._collect_rule_subscription_targets()
        position_price_targets = await self._collect_position_latest_price_subscription_targets()
        for key, target_ids in position_price_targets.items():
            desired.setdefault(key, set()).update(target_ids)
        open_desired: dict[tuple[str, str | None], set[str]] = {}
        closed_desired: set[tuple[str, str | None]] = set()
        now = datetime.now(timezone.utc)
        for key, rule_ids in desired.items():
            symbol, _timeframe = key
            market_open, next_open = self._market_data_subscription_open(symbol, now)
            if market_open:
                open_desired[key] = set(rule_ids)
            else:
                should_release_closed = self._record_closed_subscription_window(symbol, next_open)
                if should_release_closed:
                    closed_desired.add(key)
                    LOGGER.info(
                        "Skipping risk market data subscription for %s (%s); market is closed",
                        symbol,
                        key[1] or "latest_price",
                        extra={
                            "event": "risk.market_data.subscription_skipped",
                            "reason": "market_closed",
                            "symbol": symbol,
                            "timeframe": key[1] or "",
                            "next_open_at": next_open.isoformat() if next_open is not None else "",
                            "rule_count": len(rule_ids),
                        },
                    )
        downstream_statuses: Sequence[object] | None = None
        if reconcile_downstream:
            try:
                downstream_statuses = await helper.list_subscriptions()
            except MarketDataServiceUnavailable:
                raise
            except Exception:
                self.record_subscription_failure()
                LOGGER.exception(
                    "Failed to list market data subscriptions for risk owner reconciliation",
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "reason": "owner_reconciliation_list_failed",
                    },
                )
            if downstream_statuses is not None:
                released_closed = await self._release_closed_downstream_subscriptions(
                    helper,
                    owner_id,
                    now=now,
                    statuses=downstream_statuses,
                )
                await self._release_undesired_downstream_subscriptions(
                    helper,
                    owner_id,
                    statuses=downstream_statuses,
                    desired_keys=set(open_desired) | released_closed,
                )
        throttles_cache: dict[tuple[str, str | None], Mapping[str, float | None]] = {}

        current_keys = set(self._active_rule_subscriptions.keys())
        desired_keys = set(open_desired.keys())
        self._unsupported_rule_subscriptions = {
            key: reason
            for key, reason in self._unsupported_rule_subscriptions.items()
            if key in desired_keys
        }

        to_release = (current_keys - desired_keys) | closed_desired
        to_ensure = desired_keys - set(self._unsupported_rule_subscriptions)

        for symbol, timeframe in to_release:
            key = (symbol, timeframe)
            try:
                result = await helper.release_subscription(
                    owner_id,
                    symbol,
                    timeframe,
                    source=owner_id,
                    streams=frozenset(),
                )
            except Exception:
                LOGGER.exception(
                    "Failed to release market data subscription for %s (%s)",
                    symbol,
                    timeframe,
                )
                continue
            if result.success:
                self._active_rule_subscriptions.pop(key, None)
            else:
                LOGGER.warning(
                    "Failed to release market data subscription for %s (%s): %s",
                    symbol,
                    timeframe,
                    result.error,
                )
                self._update_subscription_cache(key, result=result)

        pending: set[tuple[str, str | None]] = set()

        for symbol, timeframe in sorted(
            to_ensure,
            key=lambda item: (item[0], 1 if item[1] is not None else 0, item[1] or ""),
        ):
            throttles = throttles_cache.get((symbol, timeframe))
            if throttles is None:
                throttles = self._resolve_throttles(symbol, timeframe)
                throttles_cache[(symbol, timeframe)] = throttles
            stream_keys = {
                ("bar" if name in {"bar", "bars"} else name)
                for name in (
                    str(key).strip().lower()
                    for key in (throttles.keys() if throttles else ())
                    if isinstance(key, str)
                )
                if name
            }
            if not stream_keys:
                stream_keys = {"latest_price"}
            if timeframe is not None:
                stream_keys = {"bar"}
            else:
                stream_keys = {"latest_price"} | {
                    stream for stream in stream_keys if stream == "latest_price"
                }
            required_stream = "bar" if timeframe is not None else "latest_price"
            rule_ids = open_desired[(symbol, timeframe)]
            key = (symbol, timeframe)
            force_restart = False
            if downstream_statuses is not None:
                downstream_owner_present = self._downstream_subscription_has_owner(
                    downstream_statuses,
                    key,
                    owner_id=owner_id,
                    stream=required_stream,
                )
                force_restart = not downstream_owner_present
                if force_restart:
                    LOGGER.warning(
                        "Risk market data subscription owner missing downstream; forcing refresh | symbol=%s timeframe=%s owner=%s stream=%s",
                        symbol,
                        timeframe or "",
                        owner_id,
                        required_stream,
                        extra={
                            "event": "risk.market_data.subscription_owner_missing",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "owner": owner_id,
                            "stream": required_stream,
                        },
                    )
                else:
                    cached = self._active_rule_subscriptions.get(key)
                    if cached is not None and cached.rule_ids == set(rule_ids):
                        # The periodic health check already proved the exact
                        # owner/stream exists downstream.  Re-ensuring and then
                        # listing the entire registry again for every healthy
                        # key amplified one health check into several control-
                        # plane requests without adding evidence.
                        continue
                    # The downstream registry is authoritative across Risk
                    # service restarts. Hydrate the local cache instead of
                    # re-subscribing every open position at once.
                    self._update_subscription_cache(key, rule_ids=rule_ids)
                    if timeframe is not None and seed_atr_history:
                        source_token = self._normalize_atr_timeframe(str(timeframe).replace("bar_", ""))
                        for target_token in self.atr_targets_for_symbol_and_source(symbol, source_token):
                            await self._seed_atr_from_subscription_cache(
                                symbol=symbol, target_timeframe=target_token,
                                source_timeframe=source_token,
                            )
                    continue
            source_token = None
            bar_duration = None
            if timeframe is not None:
                source_token = self._normalize_atr_timeframe(str(timeframe).replace("bar_", ""))
                target_tokens = self.atr_targets_for_symbol_and_source(symbol, source_token)
                if target_tokens:
                    durations = [
                        self._atr_subscription_duration(target)
                        for target in target_tokens
                    ]
                    bar_duration = max(durations, key=len) if durations else None
            try:
                metadata_payload = self._build_subscription_metadata(
                    symbol, timeframe, rule_ids, stream_keys
                )
                result = await helper.ensure_subscription(
                    owner_id,
                    symbol,
                    timeframe,
                    None,
                    source=owner_id,
                    streams=stream_keys,
                    bar_duration=bar_duration,
                    metadata=metadata_payload,
                    force_restart=force_restart,
                )
            except MarketDataServiceUnavailable as exc:
                self.record_subscription_failure()
                LOGGER.warning(
                    "Market data service unavailable when ensuring subscription for %s (%s): %s",
                    symbol,
                    timeframe,
                    exc,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "owner": owner_id,
                        "reason": "unavailable",
                    },
                )
                pending.add(key)
                continue
            except MarketDataServiceResponseError as exc:
                self.record_subscription_failure()
                if exc.status_code == 409:
                    reason = exc.detail or "unsupported_by_active_broker_adapter"
                    self._unsupported_rule_subscriptions[key] = reason
                    LOGGER.warning(
                        "Skipping incompatible risk market data subscription for %s (%s): %s",
                        symbol,
                        timeframe,
                        reason,
                        extra={
                            "event": "risk.market_data.subscription_unsupported",
                            "symbol": symbol,
                            "timeframe": timeframe or "",
                            "owner": owner_id,
                            "reason": reason,
                        },
                    )
                    continue
                LOGGER.exception(
                    "Failed to ensure market data subscription for %s (%s)",
                    symbol,
                    timeframe,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "owner": owner_id,
                        "reason": "response_error",
                        "status_code": exc.status_code,
                    },
                )
                pending.add(key)
                continue
            except Exception:
                self.record_subscription_failure()
                LOGGER.exception(
                    "Failed to ensure market data subscription for %s (%s)",
                    symbol,
                    timeframe,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "owner": owner_id,
                        "reason": "unexpected_error",
                    },
                )
                pending.add(key)
                continue

            if result.success:
                self._update_subscription_cache(key, rule_ids=rule_ids, result=result)
                if reconcile_downstream:
                    try:
                        verified_statuses = await helper.list_subscriptions()
                    except Exception:
                        self.record_subscription_failure()
                        LOGGER.exception(
                            "Unable to verify Risk market-data subscription recovery | symbol=%s timeframe=%s",
                            symbol,
                            timeframe or "",
                        )
                        pending.add(key)
                        continue
                    if not self._downstream_subscription_has_owner(
                        verified_statuses,
                        key,
                        owner_id=owner_id,
                        stream=required_stream,
                    ):
                        self.record_subscription_failure()
                        LOGGER.warning(
                            "Risk market-data subscription was accepted but owner is still absent | symbol=%s timeframe=%s owner=%s stream=%s",
                            symbol,
                            timeframe or "",
                            owner_id,
                            required_stream,
                            extra={
                                "event": "risk.market_data.subscription_recovery_unverified",
                                "symbol": symbol,
                                "timeframe": timeframe or "",
                                "owner": owner_id,
                                "stream": required_stream,
                            },
                        )
                        pending.add(key)
                        continue
                if timeframe is not None:
                    source_token = self._normalize_atr_timeframe(str(timeframe).replace("bar_", ""))
                    target_tokens = self.atr_targets_for_symbol_and_source(symbol, source_token)
                    for target_token in target_tokens:
                        seed_bars = self._coerce_bar_payloads(getattr(result, "historical_bars", None))
                        seeded = None
                        if seed_bars and self._state_store is not None:
                            seeded = await self.update_strategy_atr_bars(
                                symbol,
                                seed_bars,
                                source_timeframe=source_token,
                                target_timeframe=target_token,
                                **self._atr_source_identity(getattr(result, "symbol_state", None)),
                            )
                        if seeded is None and seed_atr_history:
                            existing_atr = (
                                await self._state_store.get_atr(symbol, target_token)
                                if self._state_store is not None
                                else None
                            )
                            if existing_atr is not None:
                                seeded = existing_atr
                        if seeded is None and seed_atr_history:
                            await self._seed_atr_from_market_data(
                                symbol=symbol,
                                target_timeframe=target_token,
                                source_timeframe=source_token,
                            )
            else:
                self.record_subscription_failure()
                LOGGER.warning(
                    "Failed to ensure market data subscription for %s (%s): %s",
                    symbol,
                    timeframe,
                    result.error,
                    extra={
                        "event": "risk.market_data.subscription_failure",
                        "symbol": symbol,
                        "timeframe": timeframe or "",
                        "owner": owner_id,
                        "reason": "rejected",
                    },
                )
                if key in self._active_rule_subscriptions:
                    self._update_subscription_cache(key, rule_ids=rule_ids, result=result)
                pending.add(key)

        return not pending

    async def refresh_market_data_subscriptions(
        self,
        *,
        seed_atr_history: bool = True,
        reconcile_downstream: bool = False,
    ) -> bool:
        async with self._subscription_sync_lock:
            return await self._sync_market_data_subscriptions_locked(
                seed_atr_history=seed_atr_history,
                reconcile_downstream=reconcile_downstream,
            )

    async def recover_market_data_subscriptions(self, *, reason: str) -> bool:
        """One restoration per actual source; failures await another source."""
        try:
            if await self.refresh_market_data_subscriptions(reconcile_downstream=True):
                return True
        except asyncio.CancelledError:
            raise
        except Exception:
            self.record_subscription_failure()
            LOGGER.exception('Risk market-data restoration failed; awaiting source | reason=%s', reason)
        finally:
            if self._market_subscription_runtime is not None:
                self._market_subscription_runtime.arm()
        LOGGER.error('Risk market-data unavailable; awaiting source | reason=%s', reason)
        targets = self._collect_rule_subscription_targets()
        position_targets = await self._collect_position_latest_price_subscription_targets()
        for key, owners in position_targets.items():
            targets.setdefault(key, set()).update(owners)
        events = []
        for (symbol, timeframe), owners in sorted(
            targets.items(), key=lambda item: (item[0][0], item[0][1] or "")
        ):
            market_open, _next_open = self._market_data_subscription_open(symbol)
            if not market_open:
                continue
            events.append(
                RiskEvent(
                    rule_id="system:market-data-subscription",
                    symbol=symbol,
                    message="Risk protection has no healthy market-data subscription",
                    level=RiskEventLevel.CRITICAL,
                    created_at=datetime.now(timezone.utc),
                    metrics={
                        "reason": reason,
                        "timeframe": timeframe or "latest_price",
                        "attempts": 1,
                        "owners": ",".join(sorted(owners)),
                    },
                    actions=(
                        RiskAction(
                            action=RiskActionType.ALERT,
                            symbol=symbol,
                            description="risk_market_data_subscription_unavailable",
                        ),
                    ),
                )
            )
        await self._handle_events(events)
        return False

    def request_market_data_refresh(self) -> None:
        self._request_market_data_refresh()

    def request_market_data_refresh_for_positions(
        self,
        positions: Sequence[object],
    ) -> None:
        targets: set[tuple[str, str | None]] = set()
        epsilon = max(
            float(getattr(self.settings, "exit_position_epsilon", 1e-4) or 0.0),
            0.0,
        )
        for position in positions:
            symbol = self._normalize_symbol(getattr(position, "symbol", None))
            if not symbol:
                continue
            if self.is_symbol_disabled(symbol):
                continue
            quantity = getattr(position, "quantity", None)
            if not isinstance(quantity, (int, float)) or not math.isfinite(float(quantity)):
                continue
            if abs(float(quantity)) < epsilon:
                continue
            targets.add((symbol, None))
        if self._position_subscription_targets == targets:
            return
        self._position_subscription_targets = targets
        self._request_market_data_refresh()

    def _request_market_data_refresh(self) -> None:
        if self._market_data_helper is None or not self._market_data_owner_id:
            return
        if (
            not self._collect_rule_subscription_targets()
            and not self._active_rule_subscriptions
            and self._state_store is None
        ):
            return
        self._subscription_refresh_requested = True
        task = self._subscription_refresh_task
        if task is not None and not task.done():
            return
        loop = asyncio.get_running_loop()
        self._subscription_refresh_task = loop.create_task(
            self._run_subscription_refresh_loop()
        )

    async def _run_subscription_refresh_loop(self) -> None:
        try:
            while self._subscription_refresh_requested:
                self._subscription_refresh_requested = False
                await self.recover_market_data_subscriptions(reason="refresh_requested")
        finally:
            self._subscription_refresh_task = None

    async def _release_all_market_data_subscriptions_locked(self) -> None:
        helper = self._market_data_helper
        owner_id = self._market_data_owner_id
        if helper is None or not owner_id:
            self._active_rule_subscriptions.clear()
            return
        for symbol, timeframe in list(self._active_rule_subscriptions.keys()):
            key = (symbol, timeframe)
            try:
                result = await helper.release_subscription(
                    owner_id,
                    symbol,
                    timeframe,
                    source=owner_id,
                    streams=frozenset(),
                )
                if result.success:
                    self._active_rule_subscriptions.pop(key, None)
                else:
                    LOGGER.warning(
                        "Failed to release market data subscription for %s (%s): %s",
                        symbol,
                        timeframe,
                        result.error,
                    )
                    self._update_subscription_cache(key, result=result)
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception(
                    "Failed to release market data subscription for %s (%s)",
                    symbol,
                    timeframe,
                )
        self._active_rule_subscriptions.clear()

    async def list_rules(self) -> Sequence[RiskRule]:
        async with self._lock:
            return self.engine.list_rules()

    async def get_rule(self, rule_id: str) -> RiskRule | None:
        async with self._lock:
            return self.engine.get_rule(rule_id)

    async def upsert_rule(self, rule: RiskRule) -> RiskRule:
        async with self._lock:
            if rule.symbol is not None:
                allow_multi_per_symbol = (
                    (rule.rule_type or "").strip().lower() == "strategy_exit"
                )
                for existing in self.engine.list_rules():
                    if allow_multi_per_symbol and (existing.rule_type or "").strip().lower() == "strategy_exit":
                        continue
                    if (
                        existing.symbol == rule.symbol
                        and existing.id != rule.id
                        and existing.db_id is not None
                        and existing.db_id != rule.db_id
                    ):
                        raise RiskRuleConflictError(rule.symbol, existing.id)
            stored = rule
            if self._repository is not None:
                try:
                    stored = await self._repository.upsert_rule(rule)
                except IntegrityError as exc:
                    if rule.symbol is None:
                        raise
                    for existing in self.engine.list_rules():
                        if existing.symbol == rule.symbol:
                            raise RiskRuleConflictError(
                                rule.symbol, existing.id
                            ) from exc
                    raise RiskRuleConflictError(rule.symbol, rule.id) from exc
            self.engine.upsert_rule(stored)
            disabled_rule_ids: list[str] = []
            normalized_symbol = self._normalize_symbol(stored.symbol)
            stored_exit_config = (
                self._extract_exit_config_from_notes(stored.notes)
                if (stored.rule_type or "").lower() == "strategy_exit"
                else {}
            )
            stored_has_template_id = bool(
                str(stored_exit_config.get("template_id") or "").strip()
            )
            stored_has_strategy_owner = bool(
                str(
                    stored_exit_config.get("strategy_id")
                    or stored_exit_config.get("metrics_owner_id")
                    or ""
                ).strip()
            )
            if (
                (stored.rule_type or "").lower() == "strategy_exit"
                and stored.enabled
                and stored_has_strategy_owner
                and not stored_has_template_id
            ):
                pending = replace(stored, enabled=False)
                if self._repository is not None:
                    stored = await self._repository.upsert_rule(pending)
                else:
                    stored = pending
                self.engine.upsert_rule(stored)
            if (
                normalized_symbol
                and (stored.rule_type or "").lower() == "strategy_exit"
                and stored.enabled
            ):
                for existing in self.engine.list_rules():
                    if existing.id == stored.id or not existing.enabled:
                        continue
                    if (existing.rule_type or "").strip().lower() != "strategy_exit":
                        continue
                    if self._normalize_symbol(existing.symbol) != normalized_symbol:
                        continue
                    pending = replace(existing, enabled=False)
                    deactivated = pending
                    if self._repository is not None:
                        deactivated = await self._repository.upsert_rule(pending)
                    self.engine.upsert_rule(deactivated)
                    disabled_rule_ids.append(deactivated.id)
            if (
                normalized_symbol
                and (stored.rule_type or "").lower() == "strategy_exit"
            ):
                self._stats_for_symbol(stored.symbol).exit_price_updates += 1
                self._append_exit_log(
                    symbol=stored.symbol,
                    event="exit.settings.updated",
                    details={
                        "rule_id": stored.id,
                        "stop_loss_price": stored.stop_loss_price,
                        "take_profit_price": stored.take_profit_price,
                        "stop_loss_offset": stored.stop_loss_offset,
                        "take_profit_offset": stored.take_profit_offset,
                        "enabled": stored.enabled,
                        "disabled_rule_ids": disabled_rule_ids,
                    },
                )
        self._request_market_data_refresh()
        await self.publish_exit_summary_snapshot()
        return stored

    async def remove_rule(self, rule_id: str) -> None:
        async with self._lock:
            if self._repository is not None:
                await self._repository.delete_rule(rule_id)
            self.engine.remove_rule(rule_id)
        self._request_market_data_refresh()
        await self.publish_exit_summary_snapshot()

    async def evaluate_order(self, context: OrderEvaluationContext) -> RiskDecision:
        decision: RiskDecision
        events_to_handle: Sequence[RiskEvent] = ()
        async with self._lock:
            decision = self.engine.evaluate_order(context)
            if not decision.permitted and decision.events:
                events_to_handle = tuple(decision.events)

        if events_to_handle:
            await self._handle_events(events_to_handle)

        return decision

    async def preview_order_events(self, context: OrderEvaluationContext) -> Sequence[RiskEvent]:
        async with self._lock:
            return tuple(self.engine.evaluate_order(context).events)

    async def resolve_current_position(
        self,
        symbol: str,
        *,
        local_symbol: str | None = None,
        contract_id: int | None = None,
    ) -> float | None:
        store = self._state_store
        if store is None:
            return None
        position = await store.get_position(
            symbol,
            local_symbol=local_symbol,
            contract_id=contract_id,
        )
        if position is None:
            return None
        return position.quantity

    async def resolve_open_positions_by_symbol(self) -> dict[str, float]:
        store = self._state_store
        if store is None:
            return {}
        positions = await store.list_positions()
        result: dict[str, float] = {}
        seen: set[tuple[str, str | None, int | None, str | None]] = set()
        for position in positions:
            symbol = str(position.symbol or "").strip().upper()
            if not symbol:
                continue
            key = (
                symbol,
                str(position.local_symbol).strip().upper() if position.local_symbol else None,
                int(position.contract_id) if position.contract_id is not None else None,
                str(position.account).strip() if position.account else None,
            )
            if key in seen:
                continue
            seen.add(key)
            result[symbol] = result.get(symbol, 0.0) + float(position.quantity or 0.0)
        return result

    async def resolve_market_price(self, symbol: str) -> float | None:
        store = self._state_store
        if store is None:
            return None
        price = await store.get_price(symbol)
        if price is None:
            return None
        now = datetime.now(timezone.utc)
        return price.best_latest_price_if_fresh(
            now=now,
            stale_seconds=self.settings.price_ticker_stale_seconds,
        )

    def request_spec_position_management_refresh(self, position: PositionState) -> None:
        from .strategy_positions import projection_supported
        if projection_supported(self):
            return  # Native positions already carry exact opening-lot attribution.
        key = self._spec_position_cache_key(position.symbol, position.account)
        existing = self._spec_position_cache.get(key)
        position_signature = self._spec_position_signature(position)
        if (
            existing is not None
            and existing.position_signature == position_signature
            and datetime.now(timezone.utc) - existing.refreshed_at < self._spec_position_cache_ttl
        ):
            return
        current = self._spec_position_refresh_tasks.get(key)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self.refresh_spec_position_management(position),
            name=f"risk-spec-position-refresh:{key[0]}",
        )
        self._spec_position_refresh_tasks[key] = task

        def _cleanup(done: asyncio.Task[None]) -> None:
            self._spec_position_refresh_tasks.pop(key, None)
            with contextlib.suppress(BaseException):
                done.result()

        task.add_done_callback(_cleanup)

    async def refresh_spec_position_management(self, position: PositionState) -> None:
        registry = self._spec_runtime_registry
        normalized_symbol = self._normalize_symbol(position.symbol)
        key = self._spec_position_cache_key(position.symbol, position.account)
        if registry is None or not normalized_symbol:
            self._spec_position_cache.pop(key, None)
            return
        spec_records = registry.records_for_symbol(normalized_symbol)
        if not spec_records:
            self._spec_position_cache.pop(key, None)
            return
        position_signature = self._spec_position_signature(position)
        previous = self._spec_position_cache.get(key)
        identities, opened_at = await self._load_open_position_strategy_identity_snapshot(position)
        # Orders can briefly return an empty page while it reconciles with the
        # broker.  Do not erase an already-confirmed SPEC owner for the same
        # position lifecycle: doing so temporarily disables that deployment's
        # EE and makes SL/TP disappear until the next attribution refresh.
        # Changed quantity/cost requires fresh attribution. The live native
        # path tracks each deployment's surviving lots independently.
        if (
            not identities
            and previous is not None
            and previous.identities
            and self._same_spec_position_lifecycle(
                previous.position_signature,
                position_signature,
            )
        ):
            identities = set(previous.identities)
            opened_at = previous.opened_at
            LOGGER.warning(
                "Retaining confirmed SPEC position attribution after empty Orders snapshot",
                extra={
                    "event": "risk.spec_position.attribution_retained",
                    "symbol": normalized_symbol,
                    "account": self._normalize_account(position.account),
                    "identities": sorted(identities),
                },
            )
            attribution_source = "orders:retained"
        else:
            attribution_source = "orders"
        self._spec_position_cache[key] = _SpecPositionManagementCacheEntry(
            identities=tuple(sorted(identities)),
            refreshed_at=datetime.now(timezone.utc),
            source=attribution_source,
            opened_at=opened_at,
            position_signature=position_signature,
        )

    async def _ensure_spec_position_management_for_context(
        self, context: PositionRiskContext
    ) -> None:
        normalized_symbol = self._normalize_symbol(context.symbol)
        if not normalized_symbol:
            return
        loader = self._spec_runtime_loader
        market_loader = getattr(self, "_spec_runtime_market_loader", None)
        if market_loader is not None and context.signal_batch_id is None:
            loader = market_loader
        if loader is not None:
            # A load is an authoritative snapshot replacement, not a retry
            # loop.  Only an explicit empty snapshot permits legacy asset EE.
            try:
                previous_targets = self._spec_atr_subscription_targets_for_symbol(normalized_symbol)
                previous_extended_hours = self._has_extended_hours_exit(normalized_symbol)
                await loader(normalized_symbol)
                self._spec_runtime_snapshot_unavailable.discard(normalized_symbol)
                self._spec_runtime_read_failures.pop(normalized_symbol, None)
                if (previous_targets != self._spec_atr_subscription_targets_for_symbol(normalized_symbol)
                        or previous_extended_hours != self._has_extended_hours_exit(normalized_symbol)):
                    # Position arrival can restore latest_price while the HTTP
                    # SPEC snapshot is still in flight.  Its later ATR dependency
                    # is a source change even when the position never changes.
                    self._request_market_data_refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._spec_runtime_snapshot_unavailable.add(normalized_symbol)
                # Keep first failure and periodic counts, never one traceback
                # per market event. The unavailable gate is always set above.
                now = datetime.now(timezone.utc)
                previous = self._spec_runtime_read_failures.get(normalized_symbol)
                count = (previous[1] if previous else 0) + 1
                if previous is None or (now - previous[0]).total_seconds() >= 60:
                    LOGGER.exception(
                        "Unable to load effective Strategy SPEC Risk/EE snapshot | symbol=%s failures=%s",
                        normalized_symbol, count,
                    )
                    self._spec_runtime_read_failures[normalized_symbol] = (now, 0)
                else:
                    self._spec_runtime_read_failures[normalized_symbol] = (previous[0], count)
                return
        registry = self._spec_runtime_registry
        records = (
            registry.records_for_symbol(normalized_symbol)
            if registry is not None
            else tuple()
        )
        from .strategy_positions import projection_supported
        if projection_supported(self):
            return  # Native surviving lots own attribution in the live runtime.
        has_strategy_exit_rule = any(
            (rule.rule_type or "").strip().lower() == "strategy_exit"
            for rule in self.engine.iter_rules_for_symbol(normalized_symbol)
        )
        if not records and not has_strategy_exit_rule:
            return
        cache_key = self._spec_position_cache_key(context.symbol, context.account)
        cache_entry = self._spec_position_cache.get(cache_key)
        position = PositionState(
            symbol=context.symbol,
            account=context.account,
            quantity=context.quantity,
            avg_cost=context.avg_cost,
            local_symbol=context.local_symbol,
            contract_id=context.contract_id,
        )
        position_signature = self._spec_position_signature(position)
        now = datetime.now(timezone.utc)
        if (
            cache_entry is not None
            and cache_entry.position_signature == position_signature
            and now - cache_entry.refreshed_at <= self._spec_position_cache_ttl
        ):
            return
        if records:
            current = self._spec_position_refresh_tasks.get(cache_key)
            if current is not None and not current.done():
                await asyncio.shield(current)
                cache_entry = self._spec_position_cache.get(cache_key)
                if (
                    cache_entry is not None
                    and cache_entry.position_signature == position_signature
                    and datetime.now(timezone.utc) - cache_entry.refreshed_at
                    <= self._spec_position_cache_ttl
                ):
                    return
            await self.refresh_spec_position_management(position)
            return
        if (
            cache_entry is not None
            and now - cache_entry.refreshed_at <= self._spec_position_cache_ttl
        ):
            return
        identities, opened_at = await self._load_open_position_strategy_identity_snapshot(position)
        self._spec_position_cache[cache_key] = _SpecPositionManagementCacheEntry(
            identities=tuple(sorted(identities)),
            refreshed_at=datetime.now(timezone.utc),
            source="orders",
            opened_at=opened_at,
            position_signature=position_signature,
        )

    async def _load_open_position_strategy_identities(self, position: PositionState) -> set[str]:
        identities, _opened_at = await self._load_open_position_strategy_identity_snapshot(position)
        return identities

    async def _load_open_position_strategy_identity_snapshot(
        self,
        position: PositionState,
    ) -> tuple[set[str], datetime | None]:
        registry = self._spec_runtime_registry
        if registry is not None and callable(getattr(self._orders_client, "get_order_for_spec_exit", None)):
            # Attribution precedes rule selection. Restricting this ledger to
            # reverse-signal deployments hides the actual opening fill when its
            # owner uses only price exits (or ML), and revives an older owner's
            # lifecycle, SL and TP for the same symbol.
            records = registry.records_for_symbol(position.symbol)
            if records:
                from .spec_exit_scope import scoped_orders
                try:
                    verified = {}
                    for record in records:
                        for item in await scoped_orders(self, record, position):
                            verified[item["id"]] = item
                except Exception:
                    pass  # Existing quote protection retains baseline behavior.
                else:
                    identities, _quantity, opened_at = self._collect_current_position_strategy_identities(
                        items=list(verified.values()), side="BUY" if position.quantity > 0 else "SELL",
                        remaining=abs(position.quantity), account=position.account,
                    )
                    return identities, opened_at
        client = self._orders_client
        if client is None:
            return set(), None
        list_orders = getattr(client, "list_orders", None)
        if not callable(list_orders):
            return set(), None
        side = "BUY" if position.quantity > 0 else "SELL"
        remaining = abs(float(position.quantity or 0.0))
        if remaining <= self._exit_position_epsilon:
            return set(), None
        base_params: dict[str, Any] = {
            "symbol": position.symbol,
            "status": [OrderStatus.FILLED.value],
            "page": 1,
            "page_size": 100,
            "include_deleted": False,
        }
        identities: set[str] = set()
        accumulated = 0.0
        params = dict(base_params)
        try:
            payload = await list_orders(params)
        except Exception:
            LOGGER.warning(
                "Failed to refresh spec position management cache for %s",
                position.symbol,
                exc_info=True,
            )
            return set(), None
        items = payload.get("items") if isinstance(payload, Mapping) else None
        if not isinstance(items, list):
            items = []
        loaded_identities, loaded_quantity, opened_at = self._collect_current_position_strategy_identities(
            items=items,
            side=side,
            remaining=remaining,
            account=position.account,
        )
        identities.update(loaded_identities)
        accumulated += loaded_quantity
        return identities, opened_at

    def _collect_current_position_strategy_identities(
        self,
        *,
        items: Sequence[Mapping[str, Any]],
        side: str,
        remaining: float,
        account: str | None,
    ) -> tuple[set[str], float, datetime | None]:
        """Recover the current position owner from a newest-first order page.

        Orders is paginated newest-first.  Treating that page as a complete
        historical ledger is incorrect once a symbol has more than one page of
        fills: old unmatched lots can cancel the current opening lots.  Walk
        backwards instead, using only opens of the current side and closes that
        increase the amount that must be traced further back.
        """

        normalized_account = self._normalize_account(account)
        needed = abs(float(remaining))
        expected_side = side.strip().upper()
        close_side = "SELL" if expected_side == "BUY" else "BUY"
        # Legacy read-only fallback: preserve every contributing owner. A mixed
        # position has no single owner; live execution uses the native lot view.
        first_open_identities: set[str] = set()
        collected = 0.0
        opened_at: datetime | None = None
        ordered_items = sorted(
            (item for item in items if isinstance(item, Mapping)),
            key=lambda item: (
                self._parse_datetime_value(
                    self._order_mapping_value(item, "executed_at", "executedAt")
                    or self._order_mapping_value(item, "order_timestamp", "orderTimestamp")
                    or self._order_mapping_value(item, "created_at", "createdAt")
                )
                or datetime.min.replace(tzinfo=timezone.utc),
                str(item.get("id") or item.get("order_id") or ""),
            ),
            reverse=True,
        )
        for item in ordered_items:
            item_account = self._normalize_account(
                self._to_text(self._order_mapping_value(item, "account"))
            )
            if item_account is not None and normalized_account is not None and item_account != normalized_account:
                continue
            item_side = str(item.get("side") or item.get("action") or "").strip().upper()
            quantity = self._to_float(
                self._order_mapping_value(item, "filled_quantity", "filledQuantity", "filled")
                or self._order_mapping_value(item, "quantity", "qty")
            )
            if quantity is None or quantity <= 0:
                continue
            effect = str(
                self._order_mapping_value(item, "position_effect", "positionEffect") or ""
            ).strip().upper()
            if item_side == expected_side and effect not in {"CLOSE", "REDUCE"}:
                used = min(needed, quantity)
                if used <= self._exit_position_epsilon:
                    continue
                first_open_identities.update(
                    self._order_strategy_identity_candidates(item)
                )
                collected += used
                needed -= used
                item_opened_at = self._parse_datetime_value(
                    self._order_mapping_value(item, "position_opened_at", "positionOpenedAt")
                    or self._order_mapping_value(item, "executed_at", "executedAt")
                    or self._order_mapping_value(item, "order_timestamp", "orderTimestamp")
                    or self._order_mapping_value(item, "created_at", "createdAt")
                )
                if isinstance(item_opened_at, datetime) and (
                    opened_at is None or item_opened_at < opened_at
                ):
                    opened_at = item_opened_at
                if needed <= self._exit_position_epsilon:
                    break
            elif item_side == close_side and effect in {"CLOSE", "REDUCE"}:
                needed += quantity
        return first_open_identities, collected, opened_at

    def _collect_open_position_strategy_identities(
        self,
        *,
        items: Sequence[Mapping[str, Any]],
        side: str,
        remaining: float,
        account: str | None,
        ) -> tuple[set[str], float, datetime | None]:
        normalized_account = self._normalize_account(account)
        lots: list[dict[str, Any]] = []
        ordered_items = sorted(
            (item for item in items if isinstance(item, Mapping)),
            key=lambda item: (
                self._parse_datetime_value(
                    self._order_mapping_value(item, "executed_at", "executedAt")
                    or self._order_mapping_value(item, "order_timestamp", "orderTimestamp")
                    or self._order_mapping_value(item, "created_at", "createdAt")
                )
                or datetime.min.replace(tzinfo=timezone.utc),
                str(item.get("id") or item.get("order_id") or ""),
            ),
        )
        for item in ordered_items:
            item_account = self._normalize_account(self._to_text(self._order_mapping_value(item, "account")))
            if item_account is not None and normalized_account is not None and item_account != normalized_account:
                continue
            item_side = str(item.get("side") or item.get("action") or "").strip().upper()
            quantity = self._to_float(
                self._order_mapping_value(item, "filled_quantity", "filledQuantity", "filled")
                or self._order_mapping_value(item, "quantity", "qty")
            )
            if quantity is None or quantity <= 0:
                continue
            item_opened_at = self._parse_datetime_value(
                self._order_mapping_value(item, "position_opened_at", "positionOpenedAt")
                or self._order_mapping_value(item, "executed_at", "executedAt")
                or self._order_mapping_value(item, "order_timestamp", "orderTimestamp")
                or self._order_mapping_value(item, "created_at", "createdAt")
            )
            signed_remaining = quantity if item_side == "BUY" else -quantity if item_side == "SELL" else 0.0
            if abs(signed_remaining) <= self._exit_position_epsilon:
                continue
            while lots and abs(signed_remaining) > self._exit_position_epsilon:
                lot = lots[0]
                lot_remaining = float(lot.get("remaining") or 0.0)
                if lot_remaining == 0 or (lot_remaining > 0) == (signed_remaining > 0):
                    break
                matched = min(abs(lot_remaining), abs(signed_remaining))
                if lot_remaining > 0:
                    lot["remaining"] = lot_remaining - matched
                    signed_remaining += matched
                else:
                    lot["remaining"] = lot_remaining + matched
                    signed_remaining -= matched
                if abs(float(lot.get("remaining") or 0.0)) <= self._exit_position_epsilon:
                    lots.pop(0)
            if abs(signed_remaining) > self._exit_position_epsilon:
                lots.append(
                    {
                        "remaining": signed_remaining,
                        "opened_at": item_opened_at,
                        "identities": self._order_strategy_identity_candidates(item),
                    }
                )

        target_sign = 1.0 if side == "BUY" else -1.0
        matching_lots = [
            lot
            for lot in lots
            if (float(lot.get("remaining") or 0.0) > 0) == (target_sign > 0)
        ]
        identities: set[str] = set()
        accumulated = 0.0
        opened_at: datetime | None = None
        for lot in reversed(matching_lots):
            lot_quantity = abs(float(lot.get("remaining") or 0.0))
            if lot_quantity <= self._exit_position_epsilon:
                continue
            identities.update(str(identity) for identity in lot.get("identities") or () if str(identity or "").strip())
            item_opened_at = lot.get("opened_at")
            if isinstance(item_opened_at, datetime) and (
                opened_at is None or item_opened_at > opened_at
            ):
                opened_at = item_opened_at
            accumulated += lot_quantity
            if accumulated + self._exit_position_epsilon >= remaining:
                break
        return identities, accumulated, opened_at

    @staticmethod
    def _order_mapping_value(order: Mapping[str, Any], *keys: str) -> Any:
        sources: list[Mapping[str, Any]] = [order]
        raw_payload = order.get("raw_payload") or order.get("rawPayload")
        if isinstance(raw_payload, Mapping):
            sources.append(raw_payload)
            metadata = raw_payload.get("metadata")
            if isinstance(metadata, Mapping):
                sources.append(metadata)
        metadata = order.get("metadata")
        if isinstance(metadata, Mapping):
            sources.append(metadata)
        for source in sources:
            for key in keys:
                if key in source:
                    return source[key]
        return None

    def _order_strategy_identity_candidates(self, order: Mapping[str, Any]) -> tuple[str, ...]:
        candidates: list[str] = []
        sources: list[Mapping[str, Any]] = [order]
        raw_payload = order.get("raw_payload") or order.get("rawPayload")
        if isinstance(raw_payload, Mapping):
            sources.append(raw_payload)
            metadata = raw_payload.get("metadata")
            if isinstance(metadata, Mapping):
                sources.append(metadata)
        for source in sources:
            for key in (
                "metrics_owner_id",
                "metricsOwnerId",
                "strategy",
                "strategy_id",
                "strategyId",
                "strategy_name",
                "strategyName",
                "workflow_id",
                "workflowId",
            ):
                value = self._to_text(source.get(key))
                if value:
                    candidates.append(value)
            deployment_id = self._to_text(source.get("deployment_id") or source.get("deploymentId"))
            if deployment_id:
                candidates.append(deployment_id)
                candidates.append(f"spec-deployment:{deployment_id}")
            package_id = self._to_text(source.get("package_id") or source.get("packageId"))
            if package_id:
                candidates.append(f"spec-package:{package_id}")
        return tuple(dict.fromkeys(candidates))

    def _spec_position_cache_key(self, symbol: str | None, account: str | None) -> tuple[str, str | None]:
        return (
            self._normalize_symbol(symbol) or "",
            self._normalize_account(account),
        )

    @staticmethod
    def _spec_position_signature(
        position: PositionState,
    ) -> tuple[str, float, float, str | None, int | None]:
        side = "long" if float(position.quantity or 0.0) > 0 else "short"
        local_symbol = str(position.local_symbol or "").strip().upper() or None
        contract_id = int(position.contract_id) if position.contract_id is not None else None
        return (
            side,
            round(abs(float(position.quantity or 0.0)), 9),
            round(float(position.avg_cost or 0.0), 9),
            local_symbol,
            contract_id,
        )

    @staticmethod
    def _same_spec_position_lifecycle(
        previous: tuple[str, float, float, str | None, int | None],
        current: tuple[str, float, float, str | None, int | None],
    ) -> bool:
        """An unchanged fallback snapshot can retain proof; a changed one must reload it."""

        return (
            previous == current
        )

    @staticmethod
    def _normalize_account(account: str | None) -> str | None:
        text = str(account or "").strip().upper()
        return text or None

    @staticmethod
    def _parse_datetime_value(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _resolve_spec_exit_record_for_position(
        self,
        context: PositionRiskContext,
        *,
        require_attribution: bool = False,
    ):
        if context.position_owner_id == "MANUAL" and context.position_lifecycle_id:
            return MANUAL_RECORD
        registry = self._spec_runtime_registry
        normalized_symbol = self._normalize_symbol(context.symbol)
        if (
            registry is None
            or not normalized_symbol
            or normalized_symbol in self._spec_runtime_snapshot_unavailable
        ):
            return None
        records = registry.records_for_symbol(normalized_symbol)
        if not records:
            return None
        if context.position_owner_id is not None:
            record = registry.resolve_by_strategy_identity(symbol=normalized_symbol, identities=[context.position_owner_id])
            if record is not None and (record.workflow_id != context.position_workflow_id
                                       or record.spec_hash != context.position_spec_hash):
                return None
            return record
        cache_key = self._spec_position_cache_key(context.symbol, context.account)
        cache_entry = self._spec_position_cache.get(cache_key)
        if (
            cache_entry is not None
            and datetime.now(timezone.utc) - cache_entry.refreshed_at <= self._spec_position_cache_ttl
            and cache_entry.identities
        ):
            matched = registry.resolve_by_strategy_identity(
                symbol=normalized_symbol,
                identities=cache_entry.identities,
            )
            if matched is not None:
                return matched
            if require_attribution:
                return None
            if self._identities_include_spec_position(cache_entry.identities):
                return None
        if require_attribution:
            return None
        if len(records) == 1:
            return records[0]
        return None

    @staticmethod
    def _identities_include_spec_position(identities: Sequence[str]) -> bool:
        for identity in identities:
            token = str(identity or "").strip().lower()
            if (
                token.startswith(("spec-deployment:","screener-binding:"))
                or token.startswith("spec-package:")
                or token.startswith("wf-")
                or "__wf-" in token
            ):
                return True
        return False

    def _context_has_spec_position_identity(self, context: PositionRiskContext) -> bool:
        cache_key = self._spec_position_cache_key(context.symbol, context.account)
        cache_entry = self._spec_position_cache.get(cache_key)
        if (
            cache_entry is None
            or datetime.now(timezone.utc) - cache_entry.refreshed_at > self._spec_position_cache_ttl
        ):
            return False
        return self._identities_include_spec_position(cache_entry.identities)

    @staticmethod
    def _format_price(value: float | None) -> str:
        if value is None:
            return "n/a"
        return f"{value:.4f}".rstrip("0").rstrip(".")

    @staticmethod
    def _append_note_part(notes: str | None, part: str | None, *, limit: int = 1024) -> str | None:
        text = str(part or "").strip()
        if not text:
            return notes
        current = str(notes or "").strip()
        if current and text in current:
            return current[:limit]
        combined = text if not current else f"{current} | {text}"
        return combined[:limit]

    def _find_spec_ee_rule(self, record: Any, ee_rule_id: str) -> tuple[str | None, str | None, dict[str, Any]]:
        ee_spec = getattr(record, "exit_engine_spec", None)
        strategy_ee = getattr(ee_spec, "strategy_ee_spec", None) if ee_spec is not None else None
        layers = getattr(strategy_ee, "layers", None) if strategy_ee is not None else None
        if layers is None:
            return None, None, {}
        for layer_name in ("risk", "profit", "state"):
            for rule in getattr(layers, layer_name, []) or []:
                rule_id = str(getattr(rule, "rule_id", "") or "").strip()
                params = getattr(rule, "params", None)
                params_map = dict(params or {}) if isinstance(params, Mapping) else {}
                if rule_id != ee_rule_id:
                    continue
                return (
                    layer_name,
                    self._to_text(getattr(rule, "type", None)),
                    params_map,
                )
        return None, None, {}

    def _spec_ee_runtime_timeframe_seconds(self, record: Any) -> int | None:
        ee_spec = getattr(record, "exit_engine_spec", None)
        strategy_ee = getattr(ee_spec, "strategy_ee_spec", None) if ee_spec is not None else None
        runtime = getattr(strategy_ee, "runtime", None) if strategy_ee is not None else None
        timeframe = getattr(runtime, "timeframe", None) if runtime is not None else None
        token = normalize_interval_token(str(timeframe or ""))
        if not token:
            return None
        unit = token[-1].lower()
        try:
            amount = int(token[:-1])
        except ValueError:
            return None
        if amount <= 0:
            return None
        if unit == "s":
            return amount
        if unit == "m":
            return amount * 60
        if unit == "h":
            return amount * 3600
        if unit == "d":
            return amount * 86400
        return None

    def _summary_exit_config_from_spec_record(self, record: Any) -> dict[str, Any]:
        ee_spec = getattr(record, "exit_engine_spec", None)
        strategy_ee = getattr(ee_spec, "strategy_ee_spec", None) if ee_spec is not None else None
        if strategy_ee is None:
            return {}
        runtime = getattr(strategy_ee, "runtime", None)
        layers = getattr(strategy_ee, "layers", None)
        if layers is None:
            return {}

        config: dict[str, Any] = {
            "rule_type": "strategy_ee",
            "exit_mode": "strategy_ee",
            "template_id": self._to_text(getattr(strategy_ee, "template_id", None)),
            "atr_timeframe": self._normalize_atr_timeframe(
                getattr(runtime, "timeframe", None) if runtime is not None else None
            ),
        }

        for rule in getattr(layers, "risk", []) or []:
            if not getattr(rule, "enabled", False):
                continue
            params = getattr(rule, "params", None)
            params_map = dict(params or {}) if isinstance(params, Mapping) else {}
            semantic = resolve_ee_rule_semantic(getattr(rule, "type", None), params_map)
            if semantic == "hard_stop.atr_multiple":
                config["stop_loss_mode"] = "atr"
                config["stop_loss_offset"] = self._to_float(params_map.get("value"))
                break
            if semantic == "hard_stop.fixed_points":
                config["stop_loss_mode"] = "offset"
                config["stop_loss_offset"] = self._to_float(params_map.get("value"))
                break

        for rule in getattr(layers, "profit", []) or []:
            if not getattr(rule, "enabled", False):
                continue
            params = getattr(rule, "params", None)
            params_map = dict(params or {}) if isinstance(params, Mapping) else {}
            semantic = resolve_ee_rule_semantic(getattr(rule, "type", None), params_map)
            if semantic == "take_profit.rr":
                rr_value = self._to_float(params_map.get("rr"))
                config["take_profit_mode"] = "rr"
                config["take_profit_offset"] = rr_value
                continue
            if semantic == "trailing_stop.atr":
                config["trailing_enabled"] = True
                config["trailing_offset"] = self._to_float(params_map.get("atrMultiple"))

        return {key: value for key, value in config.items() if value is not None}

    def _spec_position_opened_at(self, context: PositionRiskContext) -> datetime | None:
        if context.position_opened_at is not None:
            return self._parse_datetime_value(context.position_opened_at)
        cache_key = self._spec_position_cache_key(context.symbol, context.account)
        cache_entry = self._spec_position_cache.get(cache_key)
        if (
            cache_entry is None
            or datetime.now(timezone.utc) - cache_entry.refreshed_at > self._spec_position_cache_ttl
        ):
            return None
        return cache_entry.opened_at

    def _spec_market_bar_relation(
        self,
        context: PositionRiskContext,
        opened_at: datetime | None,
    ) -> str:
        """Classify a completed market bar relative to the position entry."""

        if opened_at is None:
            return "unknown"
        start = self._parse_datetime_value(getattr(context, "market_bar_start", None))
        end = self._parse_datetime_value(getattr(context, "market_bar_end", None))
        market_timestamp = self._parse_datetime_value(context.market_timestamp)
        timeframe = normalize_interval_token(str(context.market_timeframe or ""))
        interval_seconds = self._interval_seconds(timeframe) if timeframe else None
        if start is None and end is not None and interval_seconds is not None:
            start = end - timedelta(seconds=interval_seconds)
        elif end is None and start is not None and interval_seconds is not None:
            end = start + timedelta(seconds=interval_seconds)

        if start is not None and end is not None:
            if end <= opened_at:
                return "pre_entry"
            if start >= opened_at:
                return "post_entry"
            return "overlap"
        # Compatibility with older callers that supplied only the bar
        # timestamp.  Keep the previous pre-entry behavior when bounds are
        # unavailable.
        if market_timestamp is not None and market_timestamp <= opened_at:
            return "pre_entry"
        if not context.is_bar_close:
            return "unknown"
        return "post_entry" if market_timestamp is not None else "unknown"

    def _spec_ee_holding_metrics(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
        opened_at: datetime | None = None,
    ) -> tuple[int | None, int | None]:
        if opened_at is None:
            opened_at = self._spec_position_opened_at(context)
        if opened_at is None:
            return 0, None
        event_time = self._parse_datetime_value(
            getattr(context, "market_bar_end", None) if context.is_bar_close else None
        ) or self._parse_datetime_value(context.market_timestamp)
        if event_time is None:
            # A completed bar without an event clock cannot certify a holding
            # duration. Keep untimed legacy quote callers' wall-clock behavior.
            if context.is_bar_close:
                return 0, None
            event_time = datetime.now(timezone.utc)
        holding_seconds = max(0, int((event_time - opened_at).total_seconds()))
        timeframe_seconds = self._spec_ee_runtime_timeframe_seconds(record)
        if timeframe_seconds is None or timeframe_seconds <= 0:
            return 0, holding_seconds
        return holding_seconds // timeframe_seconds, holding_seconds

    def _format_spec_exit_message(
        self,
        *,
        ee_rule_id: str,
        action_type: str,
        reason: str,
        side: str,
        quantity: float,
        context: PositionRiskContext,
        action: Mapping[str, Any],
        explanation: Mapping[str, Any],
        rule_layer: str | None,
        rule_type: str | None,
        rule_params: Mapping[str, Any],
    ) -> tuple[str, dict[str, float | int | str]]:
        market_price = self._to_float(context.market_price)
        entry_price = self._to_float(context.avg_cost)
        target_price = self._to_float(action.get("targetPrice") or action.get("target_price"))
        def explanation_float(*keys: str) -> float | None:
            for key in keys:
                if key in explanation:
                    value = self._to_float(explanation.get(key))
                    if value is not None:
                        return value
            return None

        rule_mode = self._to_text(rule_params.get("mode"))
        rule_unit = self._to_text(rule_params.get("unit"))
        rule_semantic = resolve_ee_rule_semantic(rule_type, rule_params)
        trigger_mode = self._to_text(rule_params.get("triggerMode") or rule_params.get("trigger_mode"))
        monitor_timeframe = self._to_text(
            rule_params.get("monitorTimeframe")
            or rule_params.get("monitor_timeframe")
            or rule_params.get("timeframe")
        )
        rule_value = self._to_float(
            rule_params.get("value")
            or rule_params.get("atrMultiple")
            or rule_params.get("maxGivebackPercent")
            or rule_params.get("givebackPercent")
        )
        rr_value = self._to_float(rule_params.get("rr") or explanation.get("rr"))
        at_rr = self._to_float(explanation.get("atRR") or rule_params.get("atRR"))
        initial_risk_points = explanation_float("initialRiskPoints", "initial_risk_points")
        take_profit_points = explanation_float("takeProfitPoints", "take_profit_points")
        max_loss_points = explanation_float("maxLossPoints", "max_loss_points")
        max_holding_bars = explanation_float("maxHoldingBars", "max_holding_bars")
        holding_bars = explanation_float("holdingBars", "holding_bars")
        max_data_age_seconds = explanation_float("maxDataAgeSeconds", "max_data_age_seconds")
        data_age_seconds = explanation_float("dataAgeSeconds", "data_age_seconds")
        stop_source = self._to_text(explanation.get("sourceStop") or explanation.get("source_stop"))
        stop_source_rule_id = self._to_text(
            explanation.get("sourceStopRuleId") or explanation.get("source_stop_rule_id")
        )
        close_percent = self._to_float(action.get("closePercent") or action.get("close_percent") or explanation.get("closePercent"))
        activate_at_rr = self._to_float(rule_params.get("activateAtRR"))
        atr_value = self._to_float(context.atr_value)
        current_rr = explanation_float("currentRR", "current_rr")
        mfe_points = explanation_float("mfePoints", "mfe_points")
        min_mfe_atr_multiple = explanation_float("minMfeAtrMultiple", "min_mfe_atr_multiple")
        min_mfe_points = explanation_float("minMfePoints", "min_mfe_points")
        unrealized_points = explanation_float("unrealizedPnLPoints", "unrealized_pnl_points")
        allowed_profit_points = explanation_float("allowedProfitPoints", "allowed_profit_points")
        giveback_points = explanation_float("givebackPoints", "giveback_points")
        if reason in {"required_reference_stop_missing", "required_reference_take_profit_missing",
                      "invalid_reference_stop", "invalid_reference_take_profit"}:
            # A liquidation price is not a configured stop threshold.
            target_price = None
        breach_points: float | None = None
        if market_price is not None and target_price is not None:
            breach_points = (
                target_price - market_price
                if side == "long"
                else market_price - target_price
            )

        details: list[str] = []
        threshold_label = "target threshold"
        if rule_semantic and rule_semantic.startswith("hard_stop."):
            threshold_label = "hard stop threshold"
        elif rule_semantic and rule_semantic.startswith("take_profit."):
            threshold_label = "take profit threshold"
        elif rule_semantic and rule_semantic.startswith("partial_take_profit."):
            threshold_label = "partial take profit threshold"
        elif rule_semantic == "max_unrealized_loss.points":
            threshold_label = "max loss threshold"
        elif rule_semantic == "profit_giveback.percent":
            threshold_label = "giveback threshold"

        if target_price is not None:
            if rule_semantic and rule_semantic.startswith(("take_profit.", "partial_take_profit.")):
                comparator = ">=" if side == "long" else "<="
            elif rule_semantic == "profit_giveback.percent":
                comparator = "<=" if side == "long" else ">="
            elif rule_semantic == "max_unrealized_loss.points":
                comparator = "<=" if side == "long" else ">="
            else:
                comparator = "<=" if side == "long" else ">="
            calculation = ""
            if entry_price is not None:
                if rule_semantic == "hard_stop.atr_multiple":
                    raw_stop_threshold = explanation_float(
                        "rawStopThresholdPrice",
                        "raw_stop_threshold_price",
                    )
                    stop_was_calculated_from_snapshot_atr = (
                        atr_value is not None
                        and rule_value is not None
                        and raw_stop_threshold is not None
                        and target_price is not None
                        and stop_source != "currentStopPrice"
                    )
                    if stop_was_calculated_from_snapshot_atr:
                        risk_points = atr_value * rule_value
                        operator = "-" if side == "long" else "+"
                        calculation = (
                            f" (entry {self._format_price(entry_price)} {operator} "
                            f"snapshot ATR {self._format_price(atr_value)} * {self._format_price(rule_value)} "
                            f"= raw stop {self._format_price(raw_stop_threshold)}; "
                            f"risk distance {self._format_price(risk_points)} points"
                        )
                        if not math.isclose(
                            raw_stop_threshold,
                            target_price,
                            rel_tol=0.0,
                            abs_tol=1e-9,
                        ):
                            calculation += (
                                f"; effective stop {self._format_price(target_price)} "
                                "after price normalization"
                            )
                        calculation += ")"
                elif rule_semantic == "max_unrealized_loss.points" and max_loss_points is not None:
                    operator = "-" if side == "long" else "+"
                    calculation = (
                        f" (entry {self._format_price(entry_price)} {operator} "
                        f"max loss {self._format_price(max_loss_points)} points)"
                    )
                elif rule_semantic == "hard_stop.fixed_points":
                    if rule_value is not None:
                        operator = "-" if side == "long" else "+"
                        calculation = (
                            f" (entry {self._format_price(entry_price)} {operator} "
                            f"{self._format_price(rule_value)} points)"
                        )
                elif rule_semantic and rule_semantic.startswith(("take_profit.", "partial_take_profit.")) and take_profit_points is not None:
                    operator = "+" if side == "long" else "-"
                    if initial_risk_points is not None and (rr_value is not None or at_rr is not None):
                        ratio_value = rr_value if rr_value is not None else at_rr
                        calculation = (
                            f" (entry {self._format_price(entry_price)} {operator} "
                            f"initial risk {self._format_price(initial_risk_points)} * RR {self._format_price(ratio_value)} "
                            f"= {self._format_price(take_profit_points)} points)"
                        )
                    else:
                        calculation = (
                            f" (entry {self._format_price(entry_price)} {operator} "
                            f"{self._format_price(take_profit_points)} points)"
                        )
                elif rule_semantic == "profit_giveback.percent" and allowed_profit_points is not None:
                    operator = "+" if side == "long" else "-"
                    calculation = (
                        f" (entry {self._format_price(entry_price)} {operator} "
                        f"retained profit {self._format_price(allowed_profit_points)} points)"
                    )
            details.append(
                f"{side.upper()} market price {self._format_price(market_price)} {comparator} "
                f"{threshold_label} {self._format_price(target_price)}{calculation}"
            )
        else:
            details.append(
                f"{side.upper()} market price {self._format_price(market_price)} triggered {reason}"
            )
        if breach_points is not None:
            details.append(f"breach {self._format_price(max(breach_points, 0.0))} points")
        if stop_source == "currentStopPrice" and target_price is not None:
            source_detail = f"active stored stop {self._format_price(target_price)}"
            if stop_source_rule_id:
                source_detail += f" from rule {stop_source_rule_id}"
            details.append(f"trigger source: {source_detail}")
        if rule_semantic == "profit_giveback.percent":
            giveback_detail: list[str] = []
            if mfe_points is not None:
                giveback_detail.append(f"MFE {self._format_price(mfe_points)} points")
            if min_mfe_points is not None:
                giveback_detail.append(f"activation threshold {self._format_price(min_mfe_points)} points")
            if unrealized_points is not None:
                giveback_detail.append(f"current profit {self._format_price(unrealized_points)} points")
            if allowed_profit_points is not None:
                giveback_detail.append(
                    f"allowed retained profit {self._format_price(allowed_profit_points)} points"
                )
            if giveback_points is not None:
                giveback_detail.append(f"giveback {self._format_price(giveback_points)} points")
            if giveback_detail:
                details.append("; ".join(giveback_detail))
        elif rule_semantic and rule_semantic.startswith("take_profit."):
            take_profit_detail: list[str] = []
            if current_rr is not None and rr_value is not None:
                take_profit_detail.append(f"currentRR {self._format_price(current_rr)} >= rr {self._format_price(rr_value)}")
            if initial_risk_points is not None:
                take_profit_detail.append(f"initial risk {self._format_price(initial_risk_points)} points")
            if take_profit_points is not None:
                take_profit_detail.append(f"target profit {self._format_price(take_profit_points)} points")
            if unrealized_points is not None:
                take_profit_detail.append(f"current profit {self._format_price(unrealized_points)} points")
            if take_profit_detail:
                details.append("; ".join(take_profit_detail))
        elif rule_semantic and rule_semantic.startswith("partial_take_profit."):
            partial_detail: list[str] = []
            if current_rr is not None and at_rr is not None:
                partial_detail.append(f"currentRR {self._format_price(current_rr)} >= atRR {self._format_price(at_rr)}")
            if close_percent is not None:
                partial_detail.append(f"closePercent {self._format_price(close_percent)}")
            if initial_risk_points is not None:
                partial_detail.append(f"initial risk {self._format_price(initial_risk_points)} points")
            if take_profit_points is not None:
                partial_detail.append(f"target profit {self._format_price(take_profit_points)} points")
            if partial_detail:
                details.append("; ".join(partial_detail))
        elif rule_semantic == "max_unrealized_loss.points":
            loss_detail: list[str] = []
            if unrealized_points is not None:
                loss_detail.append(f"current PnL {self._format_price(unrealized_points)} points")
            if max_loss_points is not None:
                loss_detail.append(f"max loss {self._format_price(max_loss_points)} points")
            if loss_detail:
                details.append("; ".join(loss_detail))
        elif rule_semantic == "time_stop.not_profitable":
            time_detail: list[str] = []
            if holding_bars is not None and max_holding_bars is not None:
                time_detail.append(f"holdingBars {self._format_price(holding_bars)} >= maxHoldingBars {self._format_price(max_holding_bars)}")
            if unrealized_points is not None:
                time_detail.append(f"current PnL {self._format_price(unrealized_points)} points <= 0")
            if time_detail:
                details.append("; ".join(time_detail))
        elif rule_semantic == "stale_data.freeze_or_exit":
            stale_detail: list[str] = []
            if data_age_seconds is not None and max_data_age_seconds is not None:
                stale_detail.append(f"dataAgeSeconds {self._format_price(data_age_seconds)} > maxDataAgeSeconds {self._format_price(max_data_age_seconds)}")
            stale_detail.append(f"conclusion {action_type}")
            details.append("; ".join(stale_detail))

        params_detail: list[str] = []
        if rule_layer:
            params_detail.append(f"layer={rule_layer}")
        if rule_type:
            params_detail.append(f"type={rule_type}")
        if rule_mode:
            params_detail.append(f"mode={rule_mode}")
        if rule_unit:
            params_detail.append(f"unit={rule_unit}")
        if rule_value is not None:
            label = "maxGivebackPercent" if rule_semantic == "profit_giveback.percent" else "value"
            suffix = "%" if rule_semantic == "profit_giveback.percent" else ""
            params_detail.append(f"{label}={self._format_price(rule_value)}{suffix}")
        if rr_value is not None:
            params_detail.append(f"rr={self._format_price(rr_value)}")
        if at_rr is not None:
            params_detail.append(f"atRR={self._format_price(at_rr)}")
        if close_percent is not None:
            params_detail.append(f"closePercent={self._format_price(close_percent)}")
        if max_loss_points is not None:
            params_detail.append(f"maxLossPoints={self._format_price(max_loss_points)}")
        if max_holding_bars is not None:
            params_detail.append(f"maxHoldingBars={self._format_price(max_holding_bars)}")
        if max_data_age_seconds is not None:
            params_detail.append(f"maxDataAgeSeconds={self._format_price(max_data_age_seconds)}")
        if activate_at_rr is not None:
            params_detail.append(f"activateAtRR={self._format_price(activate_at_rr)}")
        if min_mfe_atr_multiple is not None:
            params_detail.append(f"minMfeAtrMultiple={self._format_price(min_mfe_atr_multiple)}")
        if trigger_mode:
            params_detail.append(f"triggerMode={trigger_mode}")
        if monitor_timeframe:
            params_detail.append(f"monitorTimeframe={monitor_timeframe}")
        if params_detail:
            details.append("rule params: " + ", ".join(params_detail))

        runtime_context: list[str] = []
        if atr_value is not None:
            runtime_context.append(f"snapshotATR={self._format_price(atr_value)}")
        if current_rr is not None:
            runtime_context.append(f"currentRR={self._format_price(current_rr)}")
        runtime_context.append(f"quantity={self._format_price(quantity)}")
        details.append("runtime context: " + ", ".join(runtime_context))

        metrics: dict[str, float | int | str] = {
            "position_side": side,
        }
        if rule_layer:
            metrics["ee_rule_layer"] = rule_layer
        if rule_type:
            metrics["ee_rule_type"] = rule_type
        if rule_mode:
            metrics["rule_mode"] = rule_mode
        if rule_unit:
            metrics["rule_unit"] = rule_unit
        if trigger_mode:
            metrics["ee_trigger_mode"] = trigger_mode
        if monitor_timeframe:
            metrics["ee_monitor_timeframe"] = monitor_timeframe
        if getattr(context, "market_timeframe", None):
            metrics["market_timeframe"] = str(context.market_timeframe)
        if getattr(context, "market_high", None) is not None:
            metrics["market_high"] = float(context.market_high)
        if getattr(context, "market_low", None) is not None:
            metrics["market_low"] = float(context.market_low)
        if getattr(context, "is_bar_close", False):
            metrics["is_bar_close"] = 1
        confirmed = getattr(context, "confirmed_timeframes", ())
        if confirmed:
            metrics["confirmed_timeframes"] = ",".join(str(item) for item in confirmed)
        if rule_value is not None:
            metrics["rule_value"] = rule_value
            if rule_semantic == "profit_giveback.percent":
                metrics["max_giveback_percent"] = rule_value
        if activate_at_rr is not None:
            metrics["activate_at_rr"] = activate_at_rr
        if current_rr is not None:
            metrics["current_rr"] = current_rr
        if rr_value is not None:
            metrics["rr"] = rr_value
        if at_rr is not None:
            metrics["at_rr"] = at_rr
        if initial_risk_points is not None:
            metrics["initial_risk_points"] = initial_risk_points
        if take_profit_points is not None:
            metrics["take_profit_points"] = take_profit_points
        if max_loss_points is not None:
            metrics["max_loss_points"] = max_loss_points
        if max_holding_bars is not None:
            metrics["max_holding_bars"] = max_holding_bars
        if holding_bars is not None:
            metrics["holding_bars"] = holding_bars
        if max_data_age_seconds is not None:
            metrics["max_data_age_seconds"] = max_data_age_seconds
        if data_age_seconds is not None:
            metrics["data_age_seconds"] = data_age_seconds
        if close_percent is not None:
            metrics["close_percent"] = close_percent
        if mfe_points is not None:
            metrics["mfe_points"] = mfe_points
        if min_mfe_atr_multiple is not None:
            metrics["min_mfe_atr_multiple"] = min_mfe_atr_multiple
        if min_mfe_points is not None:
            metrics["min_mfe_points"] = min_mfe_points
        if unrealized_points is not None:
            metrics["unrealized_pnl_points"] = unrealized_points
        if allowed_profit_points is not None:
            metrics["allowed_profit_points"] = allowed_profit_points
        if giveback_points is not None:
            metrics["giveback_points"] = giveback_points
        if target_price is not None:
            metrics["target_price"] = target_price
            if rule_semantic and rule_semantic.startswith("hard_stop."):
                metrics["stop_threshold"] = target_price
            if rule_semantic and rule_semantic.startswith(("take_profit.", "partial_take_profit.")):
                metrics["take_profit_threshold"] = target_price
            if rule_semantic == "max_unrealized_loss.points":
                metrics["max_loss_threshold"] = target_price
            if rule_semantic == "profit_giveback.percent":
                metrics["giveback_threshold"] = target_price
        if breach_points is not None:
            metrics["breach_points"] = max(breach_points, 0.0)
        if stop_source:
            metrics["stop_source"] = stop_source
        if stop_source_rule_id:
            metrics["stop_source_rule_id"] = stop_source_rule_id

        message = (
            f"Strategy EE {ee_rule_id} requested {action_type}: {reason}. "
            + "; ".join(details)
        )
        return message, metrics

    def _spec_ee_state_redis_key(self, record: Any, context: PositionRiskContext) -> str:
        symbol = self._normalize_symbol(context.symbol) or "unknown"
        identity = (
            f"conid:{int(context.contract_id)}"
            if context.contract_id is not None
            else f"local:{str(context.local_symbol or context.symbol).strip().upper()}"
        )
        return "risk:spec-ee-state:" + ":".join(
            (
                symbol,
                str(getattr(record, "workflow_id", "")),
                str(getattr(record, "strategy_id", "")),
                str(getattr(record, "spec_hash", "")),
                identity,
                self._spec_runtime_owner_id(record) or "legacy",
                context.position_lifecycle_id or "",
            )
        )

    async def _restore_spec_ee_state(
        self, *, record: Any, context: PositionRiskContext, strict: bool = False
    ) -> None:
        store = self._spec_ee_state_store
        manager = self._redis_manager
        if store is None or manager is None:
            return
        try:
            client = await manager.get_client()
            raw = await client.get(self._spec_ee_state_redis_key(record, context))
            if raw is None:
                return
            payload = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
            if strict:
                from ati_shared_sdk.common.ee_engine import EEContext
                validated = EEContext.model_validate(payload)
                receipts = validated.orders.get("strategySignalReceipts")
                if receipts is not None and (not isinstance(receipts, list)
                        or any(not isinstance(item, str) for item in receipts)):
                    raise ValueError("invalid strategy signal receipts")
            if isinstance(payload, Mapping):
                store.restore(
                    record=record,
                    symbol=context.symbol,
                    quantity=context.quantity,
                    avg_cost=context.avg_cost,
                    side="long" if context.quantity > 0 else "short",
                    snapshot=payload,
                    position_opened_at=self._spec_position_opened_at(context),
                    local_symbol=context.local_symbol,
                    position_lifecycle_id=context.position_lifecycle_id, contract_id=context.contract_id,
                )
        except Exception as exc:
            LOGGER.exception("Failed to restore durable Strategy EE state | symbol=%s", context.symbol)
            if strict:
                raise RuntimeError("strategy_signal_state_restore_failed") from exc

    async def _persist_spec_ee_state(
        self, *, record: Any, context: PositionRiskContext, strict: bool = False
    ) -> None:
        store = self._spec_ee_state_store
        manager = self._redis_manager
        if store is None or manager is None:
            return
        try:
            ee_context = store.get_or_create(
                record=record,
                symbol=context.symbol,
                quantity=context.quantity,
                avg_cost=context.avg_cost,
                side="long" if context.quantity > 0 else "short",
                local_symbol=context.local_symbol,
                position_lifecycle_id=context.position_lifecycle_id, position_opened_at=self._spec_position_opened_at(context), contract_id=context.contract_id,
            )
            client = await manager.get_client()
            acknowledged = await client.set(
                self._spec_ee_state_redis_key(record, context),
                json.dumps(ee_context.model_dump(by_alias=True, mode="json")),
                # Receipts protect the whole opening lifecycle, including delayed
                # replay after restart. Flat-position cleanup owns their deletion.
                ex=None if ee_context.orders.get("strategySignalReceipts") or trailing_points(record)
                or (is_copilot_protection(record) and ee_context.orders.get("copilotTrailMode")) else 60 * 60,
            )
            if strict and acknowledged is not True:
                raise RuntimeError("EE state write was not acknowledged")
        except Exception as exc:
            LOGGER.exception("Failed to persist Strategy EE state | symbol=%s", context.symbol)
            if strict:
                raise RuntimeError("strategy_signal_receipt_persistence_failed") from exc

    async def clear_spec_ee_state_for_flat_symbols(self, symbols: Iterable[str]) -> None:
        """Clear durable EE state only after the position subscription reports flat."""

        normalized_symbols = {
            self._normalize_symbol(symbol)
            for symbol in symbols
            if self._normalize_symbol(symbol)
        }
        for symbol in normalized_symbols:
            await self._clear_spec_ee_state_for_symbol(symbol)
        if normalized_symbols:
            self._spec_position_cache = {
                key: value
                for key, value in self._spec_position_cache.items()
                if key[0] not in normalized_symbols
            }

    async def _clear_spec_ee_state_for_symbol(self, symbol: str) -> None:
        normalized_symbol = self._normalize_symbol(symbol)
        if not normalized_symbol:
            return
        if self._spec_ee_state_store is not None:
            self._spec_ee_state_store.clear_for_symbol(normalized_symbol)
        if self._redis_manager is None:
            return
        try:
            client = await self._redis_manager.get_client()
            keys = [
                key
                async for key in client.scan_iter(
                    match=f"risk:spec-ee-state:{normalized_symbol}:*"
                )
            ]
            if keys:
                await client.delete(*keys)
        except Exception:
            LOGGER.exception("Failed to clear durable Strategy EE state | symbol=%s", normalized_symbol)

    async def _evaluate_spec_exit_decision(
        self,
        context: PositionRiskContext,
        *,
        extended_hours_only: bool = False,
    ) -> tuple[Any | None, Mapping[str, Any] | None, str | None]:
        if context.market_price is None:
            return None, None, None
        record = self._resolve_spec_exit_record_for_position(context)
        if record is None or (
            extended_hours_only and self._spec_exit_market_session(record, context.symbol) != "ETH"
        ):
            return None, None, None
        if record is MANUAL_RECORD:
            from .position_protection import crossing, manual_levels
            levels = await manual_levels(self, context)
            return record, crossing(context, levels.get("sl"), levels.get("tp")), f"manual-ee:{uuid4().hex[:12]}"
        # Resolve ATR from the owning deployment after order attribution.  It
        # is the authoritative value for multi-deployment symbols and also
        # covers direct/API evaluations whose caller did not prefill ATR.
        atr_timeframe = self._spec_ee_atr_timeframe(record)
        if atr_timeframe is not None and self._state_store is not None:
            owned_atr = await self._spec_atr_value(record, context.symbol, context)
            if context.position_owner_id is not None or owned_atr is not None:
                context.atr_value = owned_atr
        side = "long" if context.quantity > 0 else "short"
        decision_trace_id = f"spec-ee:{record.strategy_id}:{uuid4().hex[:12]}"
        opened_at = self._spec_position_opened_at(context)
        market_bar_relation = self._spec_market_bar_relation(context, opened_at)
        if (context.is_bar_close and market_bar_relation in {"pre_entry", "overlap"}
                and context.signal_batch_id is None):
            # A completed aggregate bar that was already in progress when the
            # position opened cannot prove that its stop crossing happened
            # after entry.  This matters for low-latency 5s latest-price
            # bars: a fill at 16:15:03 followed by the 16:15:00-16:15:05
            # bar-close update must not create a protective exit three seconds
            # later from a price path that is not causally observable.  Wait
            # for the first bar whose full interval is post-entry.
            LOGGER.info(
                "Skipping Strategy spec EE evaluation with pre-entry/overlap market snapshot | "
                "symbol=%s market_timestamp=%s bar_start=%s bar_end=%s position_opened_at=%s",
                context.symbol,
                context.market_timestamp.isoformat() if context.market_timestamp else None,
                context.market_bar_start.isoformat() if context.market_bar_start else None,
                context.market_bar_end.isoformat() if context.market_bar_end else None,
                opened_at.isoformat(),
                extra={
                    "event": "risk.spec_ee.non_post_entry_market_snapshot",
                    "symbol": context.symbol,
                    "market_timestamp": (
                        context.market_timestamp.isoformat()
                        if context.market_timestamp
                        else None
                    ),
                    "market_bar_start": (
                        context.market_bar_start.isoformat()
                        if context.market_bar_start
                        else None
                    ),
                    "market_bar_end": (
                        context.market_bar_end.isoformat()
                        if context.market_bar_end
                        else None
                    ),
                    "position_opened_at": opened_at.isoformat(),
                },
            )
            return record, None, decision_trace_id
        from .spec_exit_receipts import (
            admission_supported, boundary_id, find_order, prepare_receipt, read_receipt,
            replay_decision, stored_order_receipt,
        )
        signal_requested = context.signal_batch_id is not None
        quote_attribution = None
        # Completed quote bars and signal batches share one selected boundary
        # intent. A later quote boundary remains a distinct EE evaluation.
        if (context.signal_batch_id is None
                and context.is_bar_close and context.market_bar_end is not None
                and opened_at is not None and context.market_bar_end > opened_at
                and context.account and (context.contract_id or context.local_symbol)
                and record.metadata.get("runtimeKind") == "non_ml"
                and self._resolve_spec_exit_record_for_position(context, require_attribution=True) is record):
            from .strategy_signal_bridge import reverse_rules
            if reverse_rules(record) and await admission_supported(self):
                from .strategy_signal_bridge import _opening_route
                try:
                    opening = await _opening_route(self, context, opened_at, record)
                except Exception:
                    opening = None
                if opening is not None and len(opening[3]) <= 1:
                    quote_attribution = opening
                    context.signal_batch_id = boundary_id(record, context, opened_at)
                    context.signal_spec_key = record.key
        await self._restore_spec_ee_state(
            record=record, context=context, strict=signal_requested,
        )
        from .entry_references import restore as restore_entry_references
        await restore_entry_references(self, record, context)
        if record.metadata.get("kind") == "copilot_order_protection" and context.position_lifecycle_id:
            await self._position_protection.apply_copilot_levels(record, context)
        if context.signal_batch_id is not None:
            try:
                receipt = await read_receipt(self, context.signal_batch_id)
            except RuntimeError:
                if signal_requested:
                    raise
                receipt = None
            if receipt is None:
                try:
                    receipt = stored_order_receipt(self, await find_order(self, context.signal_batch_id, record=record, context=context))
                except RuntimeError:
                    if signal_requested:
                        raise
                    # Read outage is not proof of dispatch uncertainty. Reuse
                    # the same durable Orders key, never a fresh legacy key.
                    receipt = None
            if receipt is not None:
                return record, await replay_decision(self, record, context, receipt,
                    attribution=quote_attribution, allow_lookup_failure=not signal_requested), decision_trace_id

        before_signal_evaluation = None
        if context.signal_batch_id is not None:
            before_signal_evaluation = self._spec_ee_state_store.get_or_create(
                record=record, symbol=context.symbol, quantity=context.quantity,
                avg_cost=context.avg_cost, side=side, position_opened_at=opened_at,
                local_symbol=context.local_symbol, position_lifecycle_id=context.position_lifecycle_id, contract_id=context.contract_id,
            ).model_dump(by_alias=True, mode="json")

        async def admit_signal_close(decision: Mapping[str, Any]) -> Mapping[str, Any] | None:
            if context.signal_batch_id is None:
                return decision
            try:
                receipt = await prepare_receipt(self, record, context, decision, durable=signal_requested,
                                                attribution=quote_attribution)
            except Exception:
                # A failed intent write must not consume a partial-TP marker.
                self._spec_ee_state_store.restore(
                    record=record, symbol=context.symbol, quantity=context.quantity,
                    avg_cost=context.avg_cost, side=side, position_opened_at=opened_at,
                    local_symbol=context.local_symbol, position_lifecycle_id=context.position_lifecycle_id, contract_id=context.contract_id,
                    snapshot=before_signal_evaluation,
                )
                raise
            if receipt is None:
                await self._persist_spec_ee_state(record=record, context=context, strict=signal_requested)
                return decision
            ee_context = self._spec_ee_state_store.get_or_create(
                record=record, symbol=context.symbol, quantity=context.quantity,
                avg_cost=context.avg_cost, side=side, position_opened_at=opened_at,
                local_symbol=context.local_symbol, position_lifecycle_id=context.position_lifecycle_id, contract_id=context.contract_id,
            )
            receipts = list(ee_context.orders.get("strategySignalReceipts") or [])
            if context.signal_batch_id not in receipts:
                ee_context.orders["strategySignalReceipts"] = receipts + [context.signal_batch_id]
            await self._persist_spec_ee_state(record=record, context=context, strict=signal_requested)
            return await replay_decision(self, record, context, receipt,
                    attribution=quote_attribution, allow_lookup_failure=not signal_requested)

        virtual_take_profit_breach = await self._virtual_futures_take_profit_breach_decision(
            record=record,
            context=context,
        )
        if virtual_take_profit_breach is not None:
            admitted = await admit_signal_close(virtual_take_profit_breach)
            return record, admitted, decision_trace_id
        market_high = context.market_high
        market_low = context.market_low
        if market_bar_relation in {"pre_entry", "overlap"}:
            # A completed bar that started before this position cannot prove
            # that its high/low was reached during the position lifetime.
            market_high = None
            market_low = None
        holding_bars, holding_seconds = self._spec_ee_holding_metrics(
            record=record,
            context=context,
            opened_at=opened_at,
        )
        position_risk_decision = evaluate_position_risk_v2(
            record=record,
            symbol=context.symbol,
            quantity=context.quantity,
            avg_cost=context.avg_cost,
            market_price=context.market_price,
            holding_seconds=holding_seconds,
            position_opened_at=opened_at,
            timestamp=context.market_timestamp,
            # Session Risk uses the independent wall-clock supervisor, which
            # cancels pending entries and refreshes Account before flattening.
            include_session_risk=False,
        )
        if position_risk_decision is not None:
            admitted = await admit_signal_close(position_risk_decision)
            return record, admitted, decision_trace_id
        if not _record_has_strategy_ee(record):
            return record, None, decision_trace_id
        try:
            decision = evaluate_exit_v2(
                record=record,
                symbol=context.symbol,
                quantity=context.quantity,
                avg_cost=context.avg_cost,
                market_price=context.market_price,
                market_high=market_high,
                market_open=context.market_open if market_bar_relation not in {"pre_entry", "overlap"} else None,
                market_volume=context.market_volume,
                market_average_volume=context.market_average_volume,
                market_timestamp=context.market_bar_end or context.market_timestamp,
                market_low=market_low,
                atr=context.atr_value,
                side=side,
                decision_trace_id=decision_trace_id,
                state_store=self._spec_ee_state_store,
                holding_bars=holding_bars,
                holding_seconds=holding_seconds,
                position_opened_at=opened_at,
                market_timeframe=context.market_timeframe,
                is_bar_close=context.is_bar_close,
                confirmed_timeframes=context.confirmed_timeframes,
                signal_action=context.signal_action,
                signal_side=context.signal_side,
                signal_route_key=context.signal_route_key,
                signal_route_episode_id=context.signal_route_episode_id,
                owner_route_key=context.owner_route_key,
                entry_route_episode_id=context.entry_route_episode_id,
                local_symbol=context.local_symbol,
                position_lifecycle_id=context.position_lifecycle_id, contract_id=context.contract_id,
            )
            if context.signal_batch_id is None:
                await self._persist_spec_ee_state(record=record, context=context)
        except Exception:
            LOGGER.exception(
                "Strategy spec EE evaluation failed | symbol=%s strategy_id=%s",
                context.symbol,
                record.strategy_id,
            )
            return record, None, decision_trace_id
        admitted = await admit_signal_close(decision)
        return record, admitted, decision_trace_id

    def _spec_exit_event_from_decision(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
        decision: Mapping[str, Any],
        decision_trace_id: str,
    ) -> RiskEvent | None:
        action = decision.get("action") if isinstance(decision, Mapping) else None
        if not isinstance(action, Mapping):
            return None
        action_type = str(action.get("type") or "").strip().upper()
        if action_type not in {"EXIT_POSITION", "PARTIAL_EXIT"}:
            return None
        side = "long" if context.quantity > 0 else "short"
        quantity = abs(float(context.quantity or 0.0))
        if action_type == "PARTIAL_EXIT":
            from .spec_exit_receipts import close_fraction
            try:
                quantity *= close_fraction(action)
            except ValueError:
                LOGGER.error("Rejecting invalid Strategy EE partial-exit closePercent | symbol=%s", context.symbol)
                return None
        if quantity <= self._exit_position_epsilon:
            return None
        owner_id = self._spec_runtime_owner_id(record)
        if owner_id is None:
            LOGGER.error(
                "Skipping Strategy spec EE exit because deployment identity is missing | symbol=%s strategy_id=%s",
                context.symbol,
                getattr(record, "strategy_id", None),
            )
            return None
        order_side = OrderSide.SELL if context.quantity > 0 else OrderSide.BUY
        source = decision.get("source") if isinstance(decision.get("source"), Mapping) else {}
        ee_rule_id = str(source.get("ruleId") or source.get("rule_id") or "strategy_ee").strip()
        reason = str(action.get("reason") or decision.get("reason") or action_type).strip()
        explanation = decision.get("explanation") if isinstance(decision.get("explanation"), Mapping) else {}
        rule_layer, rule_type, rule_params = self._find_spec_ee_rule(record, ee_rule_id)
        rule_semantic = resolve_ee_rule_semantic(rule_type, rule_params)
        target_price = self._to_float(
            action.get("targetPrice") or action.get("target_price")
        )
        if rule_semantic in {
            "hard_stop.fixed_points",
            "hard_stop.percent",
            "hard_stop.atr_multiple",
        } and target_price is not None:
            # A hard stop is a loss-side threshold.  Never turn a malformed or
            # contaminated stop target on the profit side into a close order.
            inverted = (
                context.quantity > 0 and target_price >= float(context.avg_cost)
            ) or (
                context.quantity < 0 and target_price <= float(context.avg_cost)
            )
            if inverted:
                LOGGER.error(
                    "Rejecting inverted Strategy EE hard-stop exit | symbol=%s rule=%s side=%s avg_cost=%s target_price=%s",
                    context.symbol,
                    ee_rule_id,
                    side,
                    context.avg_cost,
                    target_price,
                    extra={
                        "event": "risk.spec_ee.inverted_hard_stop_rejected",
                        "symbol": context.symbol,
                        "rule_id": ee_rule_id,
                        "avg_cost": context.avg_cost,
                        "target_price": target_price,
                    },
                )
                return None
        message, detail_metrics = self._format_spec_exit_message(
            ee_rule_id=ee_rule_id,
            action_type=action_type,
            reason=reason,
            side=side,
            quantity=quantity,
            context=context,
            action=action,
            explanation=explanation,
            rule_layer=rule_layer,
            rule_type=rule_type,
            rule_params=rule_params,
        )
        metrics: dict[str, float | int | str | None] = {
            "origin_strategy_id": ('copilot' if record.metadata.get('kind') == 'copilot_order_protection'
                                   else record.strategy_id if record.metadata.get('kind') == 'screener_binding' else owner_id),
            "origin_metrics_owner_id": owner_id,
            "origin_strategy_name": self._to_text(record.metadata.get("strategyName"))
            or self._to_text(record.metadata.get("strategy_name")),
            "workflow_id": record.workflow_id,
            "spec_hash": record.spec_hash,
            "decision_trace_id": decision_trace_id,
            "ee_rule_id": ee_rule_id,
            "ee_action_type": action_type,
            "ee_reason": reason,
            "copilot_context_notes": record.metadata.get('orderContextNotes') if record.metadata.get('kind') == 'copilot_order_protection' else None,
            **dict(decision.get("_specExitIntent") or {}),
            "account": context.account,
            "contract_id": context.contract_id,
            "local_symbol": context.local_symbol,
            "market_price": context.market_price,
            "market_session": self._spec_exit_market_session(record, context.symbol),
            "avg_cost": context.avg_cost,
            "position": context.quantity,
            "atr_value": context.atr_value,
            **detail_metrics,
            **(dict(decision.get("metrics") or {}) if source.get("ruleType") == "no_overnight_positions" else {}),
        }
        if getattr(context, "position_lifecycle_id", None):
            from .strategy_positions import scope
            metrics["strategy_position_scope"] = scope(context)
            metrics["expected_position_opened_at"] = context.position_opened_at.isoformat()
            metrics["expected_position_side"] = "LONG" if context.quantity > 0 else "SHORT"
        if source.get("ruleType") == "no_overnight_positions":
            metrics["runtime_exit_trigger_type"] = "risk"
            metrics["runtime_exit_trigger_id"] = ee_rule_id
            metrics["risk_rule_type"] = "no_overnight_positions"
            metrics["account"] = context.account
            metrics["local_symbol"] = context.local_symbol
            metrics["contract_id"] = context.contract_id
        deployment_id = self._to_int(record.metadata.get("deploymentId") or record.metadata.get("deployment_id"))
        if deployment_id is not None:
            metrics["deployment_id"] = deployment_id
        event_level = (
            RiskEventLevel.CRITICAL
            if rule_semantic == "stale_data.freeze_or_exit" or source.get("ruleType") == "no_overnight_positions"
            else RiskEventLevel.INFO
        )
        return RiskEvent(
            rule_id=f"spec-ee:{record.strategy_id}:{ee_rule_id}",
            symbol=context.symbol,
            message=message,
            level=event_level,
            created_at=datetime.now(timezone.utc),
            metrics=metrics,
            actions=(
                RiskAction(
                    action=(
                        RiskActionType.CLOSE_POSITION
                        if action_type == "EXIT_POSITION"
                        else RiskActionType.REDUCE_POSITION
                    ),
                    symbol=context.symbol,
                    side=order_side,
                    quantity=quantity,
                    description=message,
                ),
            ),
        )

    def _spec_runtime_owner_id(self, record: Any) -> str | None:
        metadata = getattr(record, "metadata", {})
        if not isinstance(metadata, Mapping):
            return None
        deployment_id = self._to_int(metadata.get("deploymentId") or metadata.get("deployment_id"))
        if deployment_id is None:
            if record is MANUAL_RECORD:
                return "MANUAL"
            owner = str(metadata.get('metricsOwnerId') or '')
            if metadata.get('kind') == 'screener_binding' and screener_binding_owner(owner):
                return owner
            if metadata.get('kind') == 'copilot_order_protection' and owner.startswith('copilot-plan:'):
                return owner
            return None
        return f"spec-deployment:{deployment_id}"

    async def _virtual_futures_take_profit_breach_decision(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
    ) -> Mapping[str, Any] | None:
        """Turn a crossed virtual futures TP into an executable full exit."""

        if is_copilot_protection(record) and self._spec_ee_state_store is not None:
            from .copilot_trail_mode import mode_override
            from .position_protection import ee_state
            state = ee_state(self, record, context)
            if state.risk.reference_trailing_points or mode_override(state) is not None:
                # Explicit fixed modes share the SDK's quote fence and
                # stop/partial/final selection instead of the legacy fast path.
                return None
        elif trailing_points(record):
            return None  # The EE tests the armed target before moving it on the new quote.
        if self._spec_ee_state_store is None or self._state_store is None:
            return None
        position_state = await self._state_store.get_position(
            context.symbol,
            local_symbol=context.local_symbol,
            contract_id=context.contract_id,
        )
        if not self._is_futures_position(position_state) and (
            not context.position_lifecycle_id or (await self._position_protection.routing(context))[1] != BROKER
        ):
            return None
        side = "long" if context.quantity > 0 else "short"
        ee_context = self._spec_ee_state_store.get_or_create(
            record=record,
            symbol=context.symbol,
            quantity=context.quantity,
            avg_cost=context.avg_cost,
            side=side,
            position_opened_at=context.position_opened_at,
            local_symbol=context.local_symbol,
            position_lifecycle_id=context.position_lifecycle_id, contract_id=context.contract_id,
        )
        target_price = self._to_float(ee_context.risk.current_take_profit_price)
        market_price = self._to_float(context.market_price)
        if target_price is None or market_price is None:
            return None
        crossed = (
            market_price >= target_price
            if context.quantity > 0
            else market_price <= target_price
        )
        if not crossed:
            return None
        copilot = record.metadata.get('kind') == 'copilot_order_protection'
        return {
            "action": {
                "type": "EXIT_POSITION",
                "reason": "take_profit_reference_price" if copilot else "virtual_futures_take_profit_crossed",
                "targetPrice": target_price,
                "quantity": abs(float(context.quantity)),
            },
            "source": {
                "layer": "profit",
                # The virtual futures target is the same selected order TP,
                # so its later quote must retain the original exit identity.
                "ruleId": "copilot-target" if copilot else "virtual_futures_take_profit",
                "priority": 100,
            },
            "explanation": {
                "marketPrice": market_price,
                "entryPrice": context.avg_cost,
                "takeProfitThresholdPrice": target_price,
                "takeProfitRole": "virtual_market_trigger",
            },
        }

    def _protective_stop_key(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
    ) -> str:
        identity = self._spec_runtime_owner_id(record)
        if identity is None:
            raise ValueError("Strategy spec runtime record is missing deployment identity")
        return ":".join(
            [
                self._normalize_account(context.account) or "-",
                self._normalize_symbol(context.symbol) or "",
                identity,
                *([str(context.contract_id or context.local_symbol or ""), context.position_lifecycle_id]
                  if context.position_lifecycle_id else []),
            ]
        )

    def _take_profit_target_key(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
    ) -> str:
        return f"{self._protective_stop_key(record=record, context=context)}:tp"

    @staticmethod
    def _is_futures_position(position_state: PositionState | None) -> bool:
        if position_state is None:
            return False
        return (position_state.sec_type or "").strip().upper() == "FUT"

    async def _find_legacy_spec_stop(self, record, context, now):
        """Find an existing automatic stop for a triggered exit handoff."""
        client = self._orders_client
        if not callable(getattr(client, 'list_orders', None)) or not any(
            callable(getattr(client, name, None))
            for name in ('get_order_for_spec_exit', 'get_order')
        ):
            return None
        if (not context.account or not (context.contract_id or context.local_symbol)
                or context.position_opened_at is None):
            return None
        payload = await client.list_orders({'symbol': context.symbol, 'status': [
            OrderStatus.SUBMITTED.value, OrderStatus.PRESUBMITTED.value,
            OrderStatus.PENDING_SUBMIT.value, OrderStatus.UNKNOWN.value],
            'exclude_options': True, 'include_deleted': False, 'page': 1, 'page_size': 100})
        items = payload.get('items') if isinstance(payload, Mapping) else None
        if not isinstance(items, list) or len(items) >= 100:
            raise RuntimeError('native_protection_snapshot_incomplete')
        candidates = []
        owner = self._spec_runtime_owner_id(record)
        side = OrderSide.SELL if context.quantity > 0 else OrderSide.BUY
        for item in items:
            value = item.model_dump(mode='json') if callable(getattr(item, 'model_dump', None)) else item
            if not isinstance(value, Mapping):
                continue
            # The list API deliberately omits account, contract and owner proof.
            # Verify the order against the current contract and owner before
            # using it in a handoff.
            verified = callable(getattr(client, 'get_order_for_spec_exit', None))
            if verified:
                if value.get('order_type') != 'STP' or value.get('side') != side.value:
                    continue
                from .spec_exit_scope import verified_detail
                value = await verified_detail(self, record, context, value)
                if value is None:
                    continue
            if (value.get('account') != context.account or value.get('metrics_owner_id') != owner
                    or value.get('order_type') != 'STP' or value.get('side') != side.value
                    or not (value.get('reduce_only') in (True, 1) or value.get('position_effect') == 'CLOSE')):
                continue
            if not verified:
                if context.contract_id and value.get('contract_fingerprint') != f'conid:{context.contract_id}':
                    continue
                if not context.contract_id and value.get('local_symbol') != context.local_symbol:
                    continue
            if value.get('source') == 'native_future_protection':
                if (value.get('sec_type') != 'FUT' or not value.get('adapter_order_id')
                        or not value.get('parent_order_id')):
                    continue
                if verified:
                    parent = await verified_detail(self, record, context, {'id': value['parent_order_id']})
                else:
                    parent = await client.get_order(int(value['parent_order_id']))
                parent = parent.model_dump(mode='json') if callable(getattr(parent, 'model_dump', None)) else parent
                if not isinstance(parent, Mapping):
                    continue
                if (parent.get('account') != context.account or parent.get('metrics_owner_id') != owner
                        or self._parse_datetime_value(parent.get('executed_at')) != context.position_opened_at):
                    continue
            else:
                raw = value.get('raw_payload')
                metadata = raw.get('metadata') if isinstance(raw, Mapping) else None
                if (value.get('order_source') != OrderSource.RISK.value or not isinstance(metadata, Mapping)
                        or metadata.get('protective_stop') is not True
                        or self._parse_datetime_value(metadata.get('expected_position_opened_at'))
                        != context.position_opened_at):
                    continue
                if context.position_lifecycle_id:
                    scope = metadata.get('strategy_position_scope')
                    if not isinstance(scope, Mapping) or scope.get('positionId') != context.position_lifecycle_id:
                        continue
            quantity = self._to_float(value.get('quantity'))
            if quantity is None or not math.isfinite(quantity) or quantity <= 0:
                continue
            stop = self._to_float(value.get('stop_price'))
            if stop is None or not math.isfinite(stop) or stop <= 0:
                continue
            candidates.append(_ProtectiveStopState(context.symbol, context.account, side, quantity,
                stop, value.get('client_order_id'), int(value['id']), now, now))
        if len(candidates) == 1:
            self._append_exit_log(symbol=context.symbol, event='exit.stop.native_adopted',
                details={'order_id': candidates[0].order_id, 'stop_price': candidates[0].stop_price})
            return candidates[0]
        if candidates:
            raise RuntimeError('native_protection_snapshot_ambiguous')
        return None

    async def _protective_position_is_current(self, context: PositionRiskContext) -> bool:
        """Recheck Account before creating protection from an older quote event."""
        if getattr(self, '_account_client', None) is None:
            return True  # Standalone runtimes have only their supplied state store.
        positions = await self.refresh_positions_from_account(reason='protective_order_admission')
        if positions is None:
            return False
        matching = [position for position in positions
                    if self._normalize_symbol(position.symbol) == self._normalize_symbol(context.symbol)
                    and self._normalize_account(position.account) == self._normalize_account(context.account)
                    and (context.contract_id is None or position.contract_id == context.contract_id)
                    and (context.contract_id is not None or not context.local_symbol
                         or position.local_symbol == context.local_symbol)]
        epsilon = self._exit_position_epsilon
        if len(matching) == 1 and context.position_lifecycle_id:
            from .strategy_positions import contexts
            position = matching[0]
            try:
                owned = await contexts(self, replace(context, quantity=position.quantity,
                    avg_cost=position.avg_cost, position_owner_id=None, position_lifecycle_id=None), refresh=True)
            except Exception:
                return False
            return any(row.position_lifecycle_id == context.position_lifecycle_id
                       and row.position_owner_id == context.position_owner_id
                       and abs(row.quantity - context.quantity) <= epsilon
                       and row.position_entry_links == context.position_entry_links for row in owned)
        if (len(matching) == 1 and math.isfinite(matching[0].quantity)
                and abs(matching[0].quantity) > epsilon
                and abs(matching[0].quantity - context.quantity) <= epsilon):
            return True
        self._append_exit_log(symbol=context.symbol, event='exit.protective_order.blocked', level='WARN',
                              details={'reason': 'position_changed_before_protection'})
        return False

    async def _handle_spec_take_profit_decision(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
        decision: Mapping[str, Any],
        decision_trace_id: str,
        defer_order_io: bool = False,
    ) -> None:
        action = decision.get("action") if isinstance(decision.get("action"), Mapping) else None
        if not isinstance(action, Mapping):
            return
        action_type = str(action.get("type") or "").strip().upper()
        if action_type not in {"PLACE_TAKE_PROFIT", "MOVE_TAKE_PROFIT"}:
            return
        target_price = self._to_float(action.get("targetPrice") or action.get("target_price"))
        if target_price is None or not math.isfinite(target_price):
            return
        if abs(context.quantity) <= self._exit_position_epsilon:
            return
        if self._spec_runtime_owner_id(record) is None:
            LOGGER.error(
                "Skipping Strategy spec EE take-profit target because deployment identity is missing | symbol=%s strategy_id=%s",
                context.symbol,
                getattr(record, "strategy_id", None),
            )
            return
        key = self._take_profit_target_key(record=record, context=context)
        existing = self._take_profit_targets.get(key)
        now = datetime.now(timezone.utc)
        min_delta = self._spec_take_profit_order_min_delta
        min_interval_seconds = self._spec_take_profit_order_min_interval_seconds
        existing_cancelled = False
        position_state = await self._state_store.get_position(
            context.symbol, local_symbol=context.local_symbol, contract_id=context.contract_id)
        if self._is_futures_position(position_state) or (
            context.position_lifecycle_id and (await self._position_protection.routing(context))[1] == BROKER
        ):
            if existing is not None and (existing.order_id is not None or existing.client_order_id):
                if defer_order_io:
                    self._live_position_orders.enqueue(
                        self._live_position_order_scope(context),
                        partial(self._handle_spec_take_profit_decision, record=record, context=replace(context),
                                decision=decision, decision_trace_id=decision_trace_id),
                        target_key="take_profit",
                    )
                    return
                if not await self._cancel_tracked_take_profit_target(
                    record=record, context=context, reason="switch_to_virtual_take_profit",
                ):
                    return
                existing = None
            if existing is not None:
                if abs(float(target_price) - existing.target_price) < min_delta:
                    self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=existing.target_price)
                    return
                if (now - existing.updated_at).total_seconds() < min_interval_seconds:
                    LOGGER.debug(
                        "Skipping virtual futures take-profit target move due to throttle | key=%s current=%s target=%s",
                        key,
                        existing.target_price,
                        target_price,
                    )
                    self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=existing.target_price)
                    return
                submitted_at = existing.submitted_at
            else:
                submitted_at = now
            order_side = OrderSide.SELL if context.quantity > 0 else OrderSide.BUY
            self._take_profit_targets[key] = _TakeProfitTargetState(
                symbol=context.symbol,
                account=context.account,
                side=order_side,
                quantity=abs(float(context.quantity)),
                target_price=float(target_price),
                client_order_id=None,
                order_id=None,
                submitted_at=submitted_at,
                updated_at=now,
            )
            self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=float(target_price))
            self._append_exit_log(
                symbol=context.symbol,
                event="exit.take_profit.tracked",
                details={
                    "action": action_type,
                    "target_price": target_price,
                    "execution_mode": "virtual_market_trigger",
                    "sec_type": position_state.sec_type if position_state else None,
                },
            )
            return
        if defer_order_io:
            context = self._bind_protective_order_position_context(context)
            if context is None:
                return
            self._live_position_orders.enqueue(
                self._live_position_order_scope(context),
                partial(self._handle_spec_take_profit_decision, record=record, context=replace(context),
                        decision=decision, decision_trace_id=decision_trace_id),
            )
            return
        client = self._orders_client
        if client is None:
            return
        # Validate before modifying/cancelling existing protection. Freeze the
        # evaluated episode so a cancellation await cannot age out its cache.
        context = self._bind_protective_order_position_context(context)
        if context is None:
            return
        if existing is not None:
            if abs(float(target_price) - existing.target_price) < min_delta:
                self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=existing.target_price)
                return
            if (now - existing.updated_at).total_seconds() < min_interval_seconds:
                LOGGER.debug(
                    "Skipping take-profit target move due to throttle | key=%s current=%s target=%s",
                    key,
                    existing.target_price,
                    target_price,
                )
                self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=existing.target_price)
                return
            if not await self._cancel_tracked_take_profit_target(
                record=record, context=context, reason="spec_ee_move_take_profit",
            ):
                self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=existing.target_price)
                return
            existing_cancelled = True
            position_state = await self._state_store.get_position(
                context.symbol, contract_id=context.contract_id, local_symbol=context.local_symbol,
            )
            if position_state is None or position_state.quantity * context.quantity <= 0:
                return
            context = replace(context, quantity=position_state.quantity)
        if not await self._protective_position_is_current(context):
            return
        submission = self._build_spec_take_profit_submission(
            record=record,
            context=context,
            decision=decision,
            decision_trace_id=decision_trace_id,
            target_price=target_price,
            position_state=position_state,
        )
        # Reserve the stable client identity before the transport await. A lost
        # response must not create a new protective order on the next quote.
        self._take_profit_targets[key] = _TakeProfitTargetState(
            symbol=submission.symbol, account=submission.account, side=submission.side,
            quantity=float(submission.quantity), target_price=float(target_price),
            client_order_id=submission.client_order_id, order_id=None,
            submitted_at=now, updated_at=now,
        )
        try:
            response = await client.submit_order(submission)
        except OrdersClientError as exc:
            if isinstance(exc, OrdersClientResponseError) and 400 <= exc.status_code < 500 and exc.status_code not in {408, 409, 429}:
                self._take_profit_targets.pop(key, None)
            LOGGER.exception(
                "Failed to submit take-profit target | symbol=%s rule_id=%s target=%s",
                context.symbol,
                submission.rule_id,
                target_price,
            )
            if existing is not None and not existing_cancelled:
                self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=existing.target_price)
            return
        order_id = self._to_int(response.get("id")) if isinstance(response, Mapping) else None
        status = self._to_text(response.get("status")) if isinstance(response, Mapping) else None
        if isinstance(response, Mapping) and self._is_unfilled_terminal_exit_order(response):
            self._take_profit_targets.pop(key, None)
            self._append_exit_log(symbol=context.symbol, event="exit.protection.rejected",
                                  level="ERROR", details={"order_id": order_id, "status": status})
            return
        accepted_quantity = self._to_float(response.get("quantity")) if isinstance(response, Mapping) else None
        if accepted_quantity is None or not math.isfinite(accepted_quantity) or accepted_quantity <= 0:
            accepted_quantity = float(submission.quantity)
        self._take_profit_targets[key] = _TakeProfitTargetState(
            symbol=submission.symbol,
            account=submission.account,
            side=submission.side,
            quantity=accepted_quantity,
            target_price=float(target_price),
            client_order_id=submission.client_order_id,
            order_id=order_id,
            submitted_at=now,
            updated_at=now,
        )
        self._sync_spec_ee_take_profit_state(record=record, context=context, target_price=float(target_price))
        self._append_exit_log(
            symbol=context.symbol,
            event="exit.take_profit.submitted",
            details={
                "rule_id": submission.rule_id,
                "action": action_type,
                "target_price": target_price,
                "order_id": order_id,
                "status": status,
            },
        )

    @staticmethod
    def _order_identifier(order_id: int | None, client_order_id: str | None) -> dict[str, Any]:
        # Orders accepts exactly one identifier, even when both refer to the same order.
        return {"id": order_id} if order_id is not None else {"client_order_id": client_order_id}

    async def _read_tracked_exit_order(self, state: Any) -> Mapping[str, Any] | None:
        """Recover a terminal response by its exact ID; absence never releases a reservation."""
        list_orders = getattr(self._orders_client, "list_orders", None)
        if not callable(list_orders):
            return None
        page = 1
        try:
            while True:
                payload = await list_orders({"symbol": state.symbol, "include_deleted": True,
                                             "page": page, "page_size": 100})
                items = payload.get("items") if isinstance(payload, Mapping) else None
                if not isinstance(items, list):
                    return None
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    matched = (self._to_int(item.get("id")) == state.order_id
                               if state.order_id is not None else
                               item.get("client_order_id") == state.client_order_id)
                    if matched:
                        return item
                total = self._to_int(payload.get("total"))
                if len(items) < 100 or total is None or page * 100 >= total:
                    return None
                page += 1
        except OrdersClientError:
            return None

    async def _cancel_tracked_exit_order(
        self,
        *,
        states: MutableMapping[str, Any],
        key: str,
        context: PositionRiskContext,
        reason: str,
    ) -> bool:
        state = states.get(key)
        if state is None:
            return True
        if state.order_id is None and not state.client_order_id:
            states.pop(key, None)  # Virtual stops have no broker quantity reservation.
            return True
        client = self._orders_client
        cancel_order = getattr(client, "cancel_order", None)
        if not callable(cancel_order):
            return False
        try:
            result = await cancel_order(
                **self._order_identifier(state.order_id, state.client_order_id),
                reason=reason,
            )
        except OrdersClientError:
            # Keep the known broker order. A timeout/rejection is not cancellation.
            LOGGER.warning(
                "Protective exit handoff blocked; cancellation unconfirmed | symbol=%s order_id=%s",
                state.symbol, state.order_id, exc_info=True,
            )
            result = await self._read_tracked_exit_order(state)
        if not isinstance(result, Mapping):
            return False
        status = str(result.get("status") or "")
        filled = self._to_float(result.get("filled_quantity", result.get("filledQuantity", result.get("filled", 0))))
        if filled is None or not math.isfinite(filled) or filled < 0:
            return False
        terminal = status in {
            OrderStatus.CANCELLED.value, OrderStatus.API_CANCELLED.value,
            OrderStatus.FILLED.value, OrderStatus.INACTIVE.value, OrderStatus.REJECTED.value,
        }
        if status == OrderStatus.INACTIVE.value and (
            getattr(state, "managed_broker_stop", False) or _is_auto_inactive_zombie_reason(result.get("rejection_reason"))
        ):
            return False
        if not terminal:
            return False
        # Read after cancellation, rather than reusing the event's partial-fill snapshot.
        positions = await self.refresh_positions_from_account(reason="protective_exit_handoff")
        if positions is None:
            return False
        matching = [p for p in positions
                    if self._normalize_symbol(p.symbol) == self._normalize_symbol(context.symbol)
                    and self._normalize_account(p.account) == self._normalize_account(context.account)
                    and (context.contract_id is None or p.contract_id == context.contract_id)
                    and (context.contract_id is not None or not context.local_symbol or p.local_symbol == context.local_symbol)]
        if len(matching) > 1:
            return False
        quantity = float(matching[0].quantity) if matching else 0.0
        if context.position_owner_id is not None and matching:
            from .strategy_positions import contexts
            net = replace(context, quantity=quantity, avg_cost=matching[0].avg_cost,
                          position_owner_id=None, position_lifecycle_id=None)
            try:
                owned = await contexts(self, net, refresh=True)
            except Exception:
                return False
            quantity = next((row.quantity for row in owned
                             if row.position_lifecycle_id == context.position_lifecycle_id), 0.0)
        epsilon = self._exit_position_epsilon
        if abs(quantity) <= epsilon or quantity * context.quantity <= 0:
            states.pop(key, None)
            return False  # This event belongs to the old position, never reverse it.
        remaining_capacity = max(0.0, float(state.quantity) - filled)
        if status == OrderStatus.FILLED.value or abs(quantity) > remaining_capacity + epsilon:
            return False  # Filled stop and account projection have not converged.
        states.pop(key, None)
        return True

    async def _cancel_tracked_protective_stop(
        self, *, record: Any, context: PositionRiskContext, reason: str,
    ) -> tuple[bool, int | None]:
        from .protective_stop_recovery import stop_lock

        key = self._protective_stop_key(record=record, context=context)
        async with stop_lock(self, key):
            existing = self._protective_stops.get(key)
            if existing is None:
                bound = replace(context, position_opened_at=self._spec_position_opened_at(context))
                try:
                    existing = await self._position_protection.find_managed(record, bound)
                    if existing is None:
                        existing = await self._find_legacy_spec_stop(record, bound, datetime.now(timezone.utc))
                except (OrdersClientError, RuntimeError):
                    LOGGER.warning("Existing stop discovery unavailable before market exit", exc_info=True)
                    return False, None
                if existing is not None:
                    self._protective_stops[key] = existing
            released = await self._cancel_tracked_exit_order(
                states=self._protective_stops, key=key, context=context, reason=reason,
            )
            return released, existing.order_id if existing is not None else None

    async def _cancel_tracked_take_profit_target(
        self, *, record: Any, context: PositionRiskContext, reason: str,
    ) -> bool:
        return await self._cancel_tracked_exit_order(
            states=self._take_profit_targets,
            key=self._take_profit_target_key(record=record, context=context),
            context=context, reason=reason,
        )

    def _bind_protective_order_position_context(
        self, context: PositionRiskContext
    ) -> PositionRiskContext | None:
        try:
            metadata = self._protective_order_position_metadata(context)
        except ValueError as exc:
            LOGGER.warning("Protective order blocked | symbol=%s reason=%s", context.symbol, exc)
            self._append_exit_log(
                symbol=context.symbol, event="exit.protective_order.blocked", level="WARN",
                details={"reason": str(exc)},
            )
            return None
        return replace(context, position_opened_at=self._parse_datetime_value(
            metadata["expected_position_opened_at"]
        ))

    def _protective_order_position_metadata(
        self, context: PositionRiskContext
    ) -> dict[str, Any]:
        """Bind protective orders to the evaluated position, never legacy FIFO."""
        opened_at = self._spec_position_opened_at(context)
        if opened_at is None or not math.isfinite(context.quantity) or context.quantity == 0:
            raise ValueError("protective_order_position_lifecycle_unavailable")
        metadata = {
            "expected_position_opened_at": opened_at.isoformat(),
            "expected_position_side": "LONG" if context.quantity > 0 else "SHORT",
        }
        if getattr(context, "position_lifecycle_id", None):
            from .strategy_positions import scope
            metadata["strategy_position_scope"] = scope(context)
        return metadata

    def _build_spec_take_profit_submission(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
        decision: Mapping[str, Any],
        decision_trace_id: str,
        target_price: float,
        position_state: PositionState | None = None,
    ) -> "OrderSubmissionRequest":
        source = decision.get("source") if isinstance(decision.get("source"), Mapping) else {}
        action = decision.get("action") if isinstance(decision.get("action"), Mapping) else {}
        explanation = decision.get("explanation") if isinstance(decision.get("explanation"), Mapping) else {}
        ee_rule_id = self._to_text(source.get("ruleId") or source.get("rule_id")) or "strategy_ee_take_profit"
        order_side = OrderSide.SELL if context.quantity > 0 else OrderSide.BUY
        metadata = getattr(record, "metadata", {}) if isinstance(getattr(record, "metadata", None), Mapping) else {}
        owner_id = self._spec_runtime_owner_id(record)
        if owner_id is None:
            raise ValueError("Strategy spec runtime record is missing deployment identity")
        strategy_id = self._to_text(getattr(record, "strategy_id", None))
        deployment_id = self._to_int(metadata.get("deploymentId") or metadata.get("deployment_id"))
        workflow_id = self._to_text(getattr(record, "workflow_id", None))
        spec_hash = self._to_text(getattr(record, "spec_hash", None))
        command_id = f"risk-tp:{context.symbol}:{uuid4().hex[:20]}"
        client_order_id = f"risk-tp-{uuid4().hex[:20]}"
        notes = (
            f"Strategy EE {ee_rule_id} requested {action.get('type')}: "
            f"{action.get('reason') or 'take_profit_target'}"
        )
        extra_kwargs: dict[str, Any] = {}
        if workflow_id:
            extra_kwargs["workflow_id"] = workflow_id
        if spec_hash:
            extra_kwargs["spec_hash"] = spec_hash
        if decision_trace_id:
            extra_kwargs["decision_trace_id"] = decision_trace_id
            extra_kwargs["correlation_id"] = decision_trace_id
        if ee_rule_id:
            extra_kwargs["ee_rule_id"] = ee_rule_id
        extra_kwargs["deployment_id"] = deployment_id
        extra_kwargs["metrics_owner_id"] = owner_id
        extra_kwargs["strategy"] = owner_id
        if context.account:
            extra_kwargs["account"] = context.account
        if position_state is not None:
            if position_state.sec_type:
                extra_kwargs["sec_type"] = position_state.sec_type
            if position_state.currency:
                extra_kwargs["currency"] = position_state.currency
        raw_payload = {
            "metadata": {
                "close_position": True,
                "reduce_only": True,
                "take_profit_target": True,
                **self._protective_order_position_metadata(context),
                "target_price": target_price,
                "market_price": context.market_price,
                "avg_cost": context.avg_cost,
                "position": context.quantity,
                "current_rr": explanation.get("currentRR"),
                "mfe_points": explanation.get("mfePoints"),
                "take_profit_role": explanation.get("takeProfitRole"),
                "metrics_owner_id": owner_id,
                "strategy_id": owner_id,
                "runtime_exit_trigger_type": "protective_order",
                "runtime_exit_trigger_id": ee_rule_id,
            }
        }
        submission = OrderSubmissionRequest(
            symbol=context.symbol,
            side=order_side,
            quantity=abs(float(context.quantity)),
            order_type=OrderType.LIMIT,
            limit_price=float(target_price),
            order_source=OrderSource.RISK,
            command_id=command_id,
            client_order_id=client_order_id,
            rule_id=f"spec-ee:{strategy_id}:{ee_rule_id}" if strategy_id else ee_rule_id,
            notes=notes,
            position_effect="CLOSE",
            outside_rth=(True if self._spec_exit_market_session(record, context.symbol) == "ETH"
                and position_state is not None
                and (position_state.sec_type or "").upper() == "STK" else None),
            raw_payload=raw_payload,
            **extra_kwargs,
        )
        if position_state is not None:
            self._apply_position_contract_to_submission(submission, position_state)
            self._apply_risk_exit_route(
                submission,
                sec_type=position_state.sec_type,
                exchange=position_state.exchange,
            )
        return submission

    def _shadowed_strategy_exit_rule_ids(self, context: PositionRiskContext) -> tuple[str, ...]:
        registry = self._spec_runtime_registry
        normalized_symbol = self._normalize_symbol(context.symbol)
        if not normalized_symbol:
            return tuple()
        if normalized_symbol in self._spec_runtime_snapshot_unavailable:
            # A transport/projection failure is not evidence that the strategy
            # has no SPEC.  Do not silently substitute asset EE in that state.
            return tuple(
                rule.id
                for rule in self.engine.iter_rules_for_symbol(normalized_symbol)
                if (rule.rule_type or "").strip().lower() == "strategy_exit"
            )
        records = (
            registry.records_for_symbol(normalized_symbol)
            if registry is not None
            else tuple()
        )
        risk_only_records = bool(records) and not any(_record_has_strategy_ee(record) for record in records)
        records = tuple(record for record in records if _record_has_strategy_ee(record))
        matched_record = (
            self._resolve_spec_exit_record_for_position(context)
            if records
            else None
        )
        if matched_record is not None and not _record_has_strategy_ee(matched_record):
            matched_record = None
        if risk_only_records:
            return tuple()
        shadow_all_strategy_exit = (
            matched_record is not None
            or self._context_has_spec_position_identity(context)
        )
        if not records and not shadow_all_strategy_exit:
            return tuple()
        shadowed: list[str] = []
        for rule in self.engine.iter_rules_for_symbol(normalized_symbol):
            if (rule.rule_type or "").strip().lower() != "strategy_exit":
                continue
            if shadow_all_strategy_exit or self._strategy_exit_rule_is_anonymous_asset_rule(rule):
                shadowed.append(rule.id)
        if shadowed:
            LOGGER.info(
                "Shadowing legacy asset EE because strategy spec EE owns position | symbol=%s account=%s shadowed_rules=%s matched_strategy=%s",
                normalized_symbol,
                context.account,
                shadowed,
                matched_record.strategy_id if matched_record is not None else None,
                extra={
                    "event": "risk.ee.legacy_asset_shadowed",
                    "symbol": normalized_symbol,
                    "account": context.account,
                    "shadowed_rule_ids": shadowed,
                    "matched_strategy_id": matched_record.strategy_id if matched_record is not None else None,
                },
            )
        return tuple(shadowed)

    def _strategy_exit_rule_is_anonymous_asset_rule(self, rule: RiskRule) -> bool:
        config = self._extract_exit_config_from_notes(rule.notes)
        for key in ("strategy_id", "metrics_owner_id", "strategy_name"):
            if self._to_text(config.get(key)):
                return False
        return self._strategy_id_from_rule(rule.id) is None

    async def deactivate_rules_for_symbols(
        self, symbols: Iterable[str]
    ) -> Sequence[RiskRule]:
        """Disable any active rules that target the provided symbols."""

        symbol_set = {str(symbol) for symbol in symbols if symbol}
        if not symbol_set:
            return ()

        disabled: list[RiskRule] = []
        async with self._lock:
            for rule in self.engine.list_rules():
                if not rule.enabled:
                    continue
                if rule.symbol is None or rule.symbol not in symbol_set:
                    continue
                if (rule.rule_type or "").strip().lower() == "strategy_exit":
                    continue
                pending = replace(rule, enabled=False)
                stored = pending
                if self._repository is not None:
                    stored = await self._repository.upsert_rule(pending)
                self.engine.upsert_rule(stored)
                disabled.append(stored)

        if disabled:
            self._request_market_data_refresh()

        if disabled:
            LOGGER.info(
                "Deactivated risk rules after flat positions | symbols=%s rule_ids=%s",
                sorted(symbol_set),
                [rule.id for rule in disabled],
            )

        return tuple(disabled)

    async def evaluate_strategy_signals(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from .strategy_signal_bridge import evaluate_strategy_signals
        return await evaluate_strategy_signals(self, payload)

    async def _position_evaluation_session(
        self, context: PositionRiskContext,
    ) -> Literal["RTH", "ETH"] | None:
        """Use the matched live contract and the wall clock, even for delayed quotes."""
        if self._state_store is None:
            return "RTH"
        position = await self._state_store.get_position(
            context.symbol, local_symbol=context.local_symbol, contract_id=context.contract_id,
        )
        if (
            position is None
            or self._normalize_symbol(position.symbol) != self._normalize_symbol(context.symbol)
            or (context.account is not None
                and self._normalize_account(position.account) != self._normalize_account(context.account))
            or (context.contract_id is not None and position.contract_id != context.contract_id)
            or (context.contract_id is None and context.local_symbol
                and self._normalize_symbol(position.local_symbol) != self._normalize_symbol(context.local_symbol))
        ):
            # Standalone/supplied evaluations may have no matching live contract.
            return "RTH"
        market = {"symbol": position.symbol, "exchange": position.exchange, "sec_type": position.sec_type}
        now = datetime.now(timezone.utc)
        if is_market_open(now, **market):
            return "RTH"
        if (position.sec_type or "").upper() == "STK" and is_market_open(now, **market, extended_hours=True):
            return "ETH"
        return None

    def _position_execution_lifecycle(self, context: PositionRiskContext) -> tuple[str, str, str] | None:
        actual = str(context.account or "").strip()
        contract = (
            f"conid:{context.contract_id}" if context.contract_id else
            f"symbol:{context.local_symbol.strip()}" if context.local_symbol and context.local_symbol.strip() else ""
        )
        lifecycle = context.position_lifecycle_id
        if not lifecycle and context.position_opened_at is not None:
            opened_at = self._parse_datetime_value(context.position_opened_at)
            lifecycle = f"opened:{opened_at.isoformat()}" if opened_at else None
        if not actual or not contract or not lifecycle:
            return None
        # Do not retain native account identifiers in the policy cache key or
        # expose them as the engine's state identity.
        return hashlib.sha256(actual.encode()).hexdigest(), contract, str(lifecycle)

    async def _read_position_execution_policy(
        self, account: str | None,
    ) -> tuple[str | None, RiskPositionExecutionPolicy | None]:
        from .global_state import GlobalRiskCache

        cache = GlobalRiskCache(self._redis_manager)
        binding = await cache.verified_position_execution_account(account)
        if binding is None:
            return None, None  # A definitive unbound result is not a transport failure.
        account_id, scope = binding
        store = AccountExecutionSettingsStore(await self._redis_manager.get_client())
        record = await store.read_record(account_id)
        if await cache.verified_position_execution_account(account) != binding:
            return None, None  # The binding changed during the read.
        return scope, RiskPositionExecutionPolicy(**record.settings.model_dump()) if record else None

    async def _prefetch_position_execution_policy(
        self, key: tuple[str, str, str], account: str | None, entry: _PositionExecutionCacheEntry,
    ) -> None:
        try:
            scope, policy = await asyncio.wait_for(
                self._read_position_execution_policy(account), timeout=_EXECUTION_PREFETCH_TIMEOUT_SECONDS,
            )
            entry.scope = scope
            entry.policy = policy
            entry.verified_until = monotonic() + _EXECUTION_POLICY_VALID_SECONDS
            self._execution_settings_degraded = False
        except (TimeoutError, ExecutionSettingsError, RedisError, RuntimeError, OSError):
            if not self._execution_settings_degraded:
                LOGGER.warning("Account execution settings refresh unavailable; existing protection continues")
                self._execution_settings_degraded = True
            # No refresh extends an old proof. Existing native lifecycle state
            # remains usable without the account policy after this proof expires.
        finally:
            entry.refresh_after = monotonic() + _EXECUTION_PREFETCH_INTERVAL_SECONDS
            self._position_execution_prefetch.pop(key, None)

    def _position_execution_context(
        self, context: PositionRiskContext, *, schedule_refresh: bool = True,
    ) -> PositionRiskContext:
        """Return immediately; the optional Redis reads never gate position evaluation."""
        key = self._position_execution_lifecycle(context)
        now = monotonic()
        entry = self._position_execution_policy_cache.get(key) if key is not None else None
        if (
            key is not None and schedule_refresh and self._redis_manager is not None
            and not self._position_execution_prefetch_stopping
            and key not in self._position_execution_prefetch
            and len(self._position_execution_prefetch) < _EXECUTION_PREFETCH_MAX_TASKS
            and (entry is None or now >= entry.refresh_after)
        ):
            if entry is None:
                if len(self._position_execution_policy_cache) >= _EXECUTION_PREFETCH_MAX_ENTRIES:
                    stale = next((item for item in self._position_execution_policy_cache
                                  if item not in self._position_execution_prefetch), None)
                    if stale is not None:
                        self._position_execution_policy_cache.pop(stale)
                entry = _PositionExecutionCacheEntry(refresh_after=now)
                self._position_execution_policy_cache[key] = entry
            self._position_execution_prefetch[key] = asyncio.create_task(
                self._prefetch_position_execution_policy(key, context.account, entry)
            )
        scope = entry.scope if entry is not None and now < entry.verified_until else None
        return replace(context, execution_policy=entry.policy if scope else None, execution_scope=scope,
                       execution_identity=(scope, key[1], key[2]) if scope and key else None,
                       execution_native_identity=key)

    async def evaluate_position(
        self, context: PositionRiskContext, *, defer_order_io: bool = False, _spec_prepared: bool = False,
    ) -> Sequence[RiskEvent]:
        if abs(context.quantity) <= self.engine.settings.position_epsilon:
            if context.symbol:
                await self.deactivate_rules_for_symbols([context.symbol])
            return ()
        session = await self._position_evaluation_session(context)
        if session is None:
            return ()
        if not _spec_prepared:
            await self._ensure_spec_position_management_for_context(context)
        extended_hours_only = session == "ETH"
        if extended_hours_only and not self._has_extended_hours_exit(context.symbol):
            return ()
        from .strategy_positions import contexts, projection_supported
        if context.position_owner_id is None and projection_supported(self):
            try:
                owned = await contexts(self, context)
            except Exception as exc:
                self._append_exit_log(symbol=context.symbol, event="exit.ownership.unavailable", level="ERROR",
                                      details={"reason": str(exc)})
                return ()
            events = []
            if not extended_hours_only:
                net_context = context
                # One authoritative surviving lot can identify the entire net
                # position. Unattributed or mixed lots retain legacy policy.
                if (len(owned) == 1 and owned[0].position_lifecycle_id and
                        math.isclose(owned[0].quantity, context.quantity, abs_tol=self._exit_position_epsilon)):
                    net_context = replace(context, position_lifecycle_id=owned[0].position_lifecycle_id,
                                          position_opened_at=owned[0].position_opened_at)
                net_context = self._position_execution_context(net_context)
                async with self._lock:
                    net_events = tuple(self.engine.evaluate_position(net_context, excluded_rule_ids=tuple(
                        rule.id for rule in self.engine.iter_rules_for_symbol(context.symbol)
                        if (rule.rule_type or "").lower() == "strategy_exit")))
                if len(owned) == 1 and owned[0].position_owner_id == "MANUAL" and context.contract_id:
                    from .position_protection import manual_fixed_rules
                    scoped = {rule.id for rule in manual_fixed_rules(self, owned[0])}
                    net_events = tuple(event for event in net_events if event.rule_id not in scoped or not (
                        (event.metrics or {}).keys() & {"stop_threshold", "take_profit_threshold"}
                    ))
                if net_events:
                    if defer_order_io:
                        self._enqueue_live_position_events(context, net_events)
                    else:
                        await self._handle_events(net_events)
                    events.extend(net_events)
                    if any(self._has_close_action(event) for event in net_events):
                        return tuple(events)
            for owned_context in owned:
                events.extend(await self.evaluate_position(
                    owned_context, defer_order_io=defer_order_io, _spec_prepared=True,
                ))
            return tuple(events)
        if defer_order_io and not context.is_bar_close:
            opened_at = self._spec_position_opened_at(context)
            quote_time = self._parse_datetime_value(context.market_timestamp)
            if opened_at is not None and quote_time is not None and quote_time < opened_at:
                return ()  # A queued quote may precede a position that has since reopened.
        if not context.position_owner_id and not extended_hours_only:
            context = self._position_execution_context(context)
        matched_rules: Sequence[str] = ()
        events: Sequence[RiskEvent] = ()
        async with self._lock:
            if context.signal_spec_key is not None:
                signal_owner = self._resolve_spec_exit_record_for_position(context, require_attribution=True)
                if signal_owner is None or signal_owner.key != context.signal_spec_key:
                    return ()
            template_settings_by_id = {
                str(candidate.id): self._extract_exit_config_from_notes(candidate.notes)
                for candidate in self.engine.list_rules()
                if (candidate.rule_type or "").strip().lower() == "exit_template"
            }
            for rule in self.engine.iter_rules_for_symbol(context.symbol):
                exit_config = self._extract_exit_config_from_notes(rule.notes)
                if not exit_config:
                    continue
                template_id = str(exit_config.get("template_id") or "").strip()
                if not template_id:
                    continue
                resolved_rule = self._resolve_strategy_exit_rule(
                    rule, template_settings_by_id.get(template_id)
                )
                if resolved_rule is not None:
                    self.engine.upsert_rule(resolved_rule)
            matched_rules = tuple(
                rule.id for rule in self.engine.iter_rules_for_symbol(context.symbol)
            )
            spec_record, spec_decision, spec_decision_trace_id = await self._evaluate_spec_exit_decision(
                context, extended_hours_only=extended_hours_only,
            )
            spec_exit_event = (
                self._spec_exit_event_from_decision(
                    record=spec_record,
                    context=context,
                    decision=spec_decision,
                    decision_trace_id=spec_decision_trace_id,
                )
                if spec_record is not None
                and isinstance(spec_decision, Mapping)
                and spec_decision_trace_id is not None
                else None
            )
            shadowed_rule_ids = self._shadowed_strategy_exit_rule_ids(context)
            if spec_exit_event is not None:
                # This feature migrates only the legacy engine fallback knobs.
                # Do not add prerequisites to native SPEC protective handoffs.
                context = replace(context, execution_policy=None)
            legacy_events = () if context.position_owner_id or extended_hours_only else tuple(
                self.engine.evaluate_position(
                    context,
                    excluded_rule_ids=shadowed_rule_ids,
                )
            )
            events = (
                ((spec_exit_event,) if spec_exit_event is not None else tuple())
                + legacy_events
            )

        broker_stop_target = None
        if events:
            if spec_exit_event is not None and (spec_exit_event.metrics or {}).get("ee_reason") in STOP_REASONS:
                if (await self._position_protection.routing(context))[1] == BROKER:
                    # IBKR owns the price trigger. Other exit decisions still
                    # use the cancellation/position recheck before dispatch.
                    metrics = spec_exit_event.metrics or {}
                    broker_stop_target = metrics.get("target_price") or metrics.get("stop_threshold")
                    events = tuple(event for event in events if event is not spec_exit_event)
                    spec_exit_event = None
        if events:
            # Bind queued exits to the evaluated lifecycle before any cancellation
            # or position refresh can replace the cached position with a new lot.
            opened_at = self._spec_position_opened_at(context)
            if opened_at is not None:
                context = replace(context, position_opened_at=opened_at)
                events = tuple(replace(event, metrics={
                    **(event.metrics or {}),
                    "expected_position_opened_at": opened_at.isoformat(),
                    "expected_position_side": "LONG" if context.quantity > 0 else "SHORT",
                }) for event in events)
            for event in events:
                LOGGER.info(
                    "Position rule triggered | symbol=%s rule_id=%s message=%s metrics=%s checked_rules=%s",
                    context.symbol,
                    event.rule_id,
                    event.message,
                    event.metrics,
                    matched_rules,
                )
            exit_record = spec_record if spec_exit_event is not None else None
            if defer_order_io:
                self._enqueue_live_position_events(context, events, record=exit_record)
            else:
                events = await self._deliver_position_events(context, events, record=exit_record)
        else:
            try:
                summaries = []
                for rule_id in matched_rules:
                    rule = self.engine.get_rule(rule_id)
                    if rule is None:
                        continue
                    summaries.append(
                        {
                            "id": rule_id,
                            "enabled": rule.enabled,
                            "sl_offset": rule.stop_loss_offset,
                            "tp_offset": rule.take_profit_offset,
                            "sl_price": rule.stop_loss_price,
                            "tp_price": rule.take_profit_price,
                        }
                    )
                spread = None
                try:
                    if context.market_price is not None:
                        spread = float(context.market_price) - float(context.avg_cost)
                except Exception:
                    spread = None
                LOGGER.info(
                    "Position evaluation complete | symbol=%s price=%s avg_cost=%s quantity=%s spread=%s checked_rules=%s rule_configs=%s",
                    context.symbol,
                    context.market_price,
                    context.avg_cost,
                    context.quantity,
                    spread,
                    matched_rules,
                    summaries,
                )
            except Exception:
                LOGGER.debug(
                    "Position evaluation complete | symbol=%s 规则未触发 checked_rules=%s",
                    context.symbol,
                    matched_rules,
                )

        if (
            spec_record is not None
            and isinstance(spec_decision, Mapping)
            and spec_exit_event is None
        ):
            # The EE already persists initial, break-even and trailing stop
            # thresholds. PLACE_STOP/MOVE_STOP only update those thresholds;
            # a stop dispatches a close when the evaluator emits EXIT_POSITION.
            await self._handle_spec_take_profit_decision(
                record=spec_record,
                context=context,
                decision=spec_decision,
                decision_trace_id=spec_decision_trace_id or "",
                defer_order_io=defer_order_io,
            )

        if spec_record is not None and spec_exit_event is None:
            from .position_protection import desired_stop
            target = broker_stop_target if broker_stop_target is not None else await desired_stop(self, spec_record, context)
            self._position_protection.schedule(spec_record, context, target)

        return events

    @staticmethod
    def _live_position_order_scope(context: PositionRiskContext) -> tuple:
        return (context.symbol, context.account, context.contract_id or context.local_symbol,
                context.position_lifecycle_id or context.position_opened_at)

    def _enqueue_live_position_events(
        self, context: PositionRiskContext, events: Sequence[RiskEvent], *, record: Any = None,
    ) -> None:
        exit_key = tuple(
            ((event.metrics or {}).get("spec_exit_key") or event.rule_id, action.action)
            for event in events for action in event.actions
            if action.action in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}
        )
        scope = self._live_position_order_scope(context)
        if not exit_key:
            scope = (*scope, "alerts")
            exit_key = tuple(event.rule_id for event in events)
        self._live_position_orders.enqueue(
            scope,
            partial(self._deliver_position_events, replace(context), events, record=record, retry_handoff=True),
            exit_key=exit_key,
        )

    async def _deliver_position_events(
        self, context: PositionRiskContext, events: Sequence[RiskEvent], *, record: Any = None,
        retry_handoff: bool = False,
    ) -> Sequence[RiskEvent]:
        if record is not None:
            predecessor_id = None
            delays = (0.0, 0.25, 0.75) if retry_handoff else (0.0,)
            for delay in delays:
                if delay:
                    await asyncio.sleep(delay)
                stop_released, released_id = await self._cancel_tracked_protective_stop(
                    record=record, context=context, reason="spec_ee_exit_position",
                )
                predecessor_id = released_id or predecessor_id
                if stop_released and await self._cancel_tracked_take_profit_target(
                    record=record, context=context, reason="spec_ee_exit_position",
                ):
                    break
            else:
                # Preserve any PREPARED receipt and suppress legacy closes in this batch.
                self._append_exit_log(
                    symbol=context.symbol, event="exit.order.blocked", level="WARN",
                    details={"reason": "protective_exit_handoff_unconfirmed"},
                )
                return ()
            if predecessor_id is not None:
                events = tuple(replace(event, metrics={
                    **(event.metrics or {}), "protective_order_id": predecessor_id,
                }) for event in events)
        await self._handle_events(events)
        return events

    async def list_recent_events(self, limit: int | None = None) -> Sequence[RiskEvent]:
        async with self._lock:
            return self._tracker.recent_events(limit)

    async def list_recent_events_for_rule(
        self,
        rule_id: str,
        *,
        limit: int | None = None,
        action: RiskActionType | None = None,
    ) -> Sequence[RiskEvent]:
        async with self._lock:
            return self._tracker.recent_events_for_rule(
                rule_id, limit=limit, action_filter=action
            )

    async def performance_snapshot(self) -> RiskPerformanceSnapshot:
        async with self._lock:
            return self._tracker.snapshot()

    async def record_external_events(self, events: Sequence[RiskEvent]) -> None:
        if not events:
            return
        metrics_snapshot: RiskPerformanceSnapshot | None = None
        async with self._lock:
            self._tracker.observe(events)
            if self._publisher is not None and self.settings.publish_metrics:
                metrics_snapshot = self._tracker.snapshot()
        if self._publisher is not None and self.settings.publish_metrics and metrics_snapshot is not None:
            await self._publisher.publish(
                self.settings.metrics_channel,
                self._serialize_snapshot(metrics_snapshot),
            )

    def _alert_signature(self, event: RiskEvent) -> str:
        actions_key = ",".join(sorted(action.action.value for action in event.actions))
        if any(
            action.action in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}
            for action in event.actions
        ):
            metrics = event.metrics or {}
            stable_parts = [
                str(event.rule_id or "").strip(),
                self._normalize_symbol(event.symbol),
                event.level.value,
                actions_key,
                self._to_text(metrics.get("ee_rule_id")) or "",
                self._to_text(metrics.get("ee_action_type")) or "",
                self._to_text(metrics.get("ee_reason")) or "",
                self._to_text(metrics.get("origin_metrics_owner_id")) or "",
                self._to_text(metrics.get("deployment_id")) or "",
                str((metrics.get("strategy_position_scope") or {}).get("positionId") or ""),
            ]
            return ":".join(stable_parts)
        return f"{event.rule_id}:{event.symbol}:{event.level.value}:{event.message}:{actions_key}"

    def _has_close_action(self, event: RiskEvent) -> bool:
        return any(action.action is RiskActionType.CLOSE_POSITION for action in event.actions)

    async def _position_is_flat(self, symbol: str) -> bool:
        store = self._state_store
        if store is None:
            return False
        position = await store.get_position(symbol)
        if position is None:
            return True
        epsilon = max(self.engine.settings.position_epsilon, self._exit_position_epsilon)
        return abs(position.quantity) <= epsilon

    def _position_snapshot_age_seconds(
        self,
        position: PositionState,
        *,
        now: datetime | None = None,
    ) -> float | None:
        if position.updated_at is None:
            return None
        current = now or datetime.now(timezone.utc)
        return max((current - position.updated_at).total_seconds(), 0.0)

    def is_position_snapshot_stale(
        self,
        position: PositionState,
        *,
        now: datetime | None = None,
    ) -> bool:
        stale_after = self.settings.position_snapshot_stale_seconds
        if stale_after is None or stale_after <= 0:
            return False
        age_seconds = self._position_snapshot_age_seconds(position, now=now)
        if age_seconds is None:
            return False
        return age_seconds >= stale_after

    def _position_recovery_key(self, position: PositionState) -> str:
        symbol = str(position.symbol or "").strip().upper()
        local_symbol = str(position.local_symbol or "").strip().upper()
        contract_id = str(position.contract_id or "").strip()
        return "|".join((symbol, local_symbol, contract_id))

    async def recover_stale_position_snapshot(
        self,
        position: PositionState,
        *,
        reason: str,
    ) -> PositionState | None:
        store = self._state_store
        key = self._position_recovery_key(position)
        now = datetime.now(timezone.utc)
        cooldown = max(
            0.0,
            float(
                getattr(
                    self.settings,
                    "position_snapshot_recovery_cooldown_seconds",
                    15.0,
                )
                or 0.0
            ),
        )
        async with self._position_recovery_lock:
            attempted_at = self._position_recovery_attempted_at.get(key)
            if (
                attempted_at is not None
                and cooldown > 0
                and (now - attempted_at).total_seconds() < cooldown
            ):
                LOGGER.info(
                    "Position snapshot recovery is cooling down for %s",
                    position.symbol,
                    extra={
                        "event": "risk.position.recovery_cooldown",
                        "symbol": position.symbol,
                        "reason": reason,
                        "last_attempted_at": attempted_at.isoformat(),
                        "cooldown_seconds": cooldown,
                    },
                )
                if store is None:
                    return None
                return await store.get_position(
                    position.symbol,
                    local_symbol=position.local_symbol,
                    contract_id=position.contract_id,
                )
            self._position_recovery_attempted_at[key] = now

            if store is None:
                await self._request_risk_service_restart(
                    symbol=position.symbol,
                    reason=f"{reason}:state_store_unavailable",
                )
                return None

            client = self._account_client
            if client is None:
                await self._request_risk_service_restart(
                    symbol=position.symbol,
                    reason=f"{reason}:account_client_unavailable",
                )
                return await store.get_position(
                    position.symbol,
                    local_symbol=position.local_symbol,
                    contract_id=position.contract_id,
                )

            try:
                snapshot = await client.fetch_positions(refresh=True)
                if isinstance(snapshot, Mapping):
                    payload: Mapping[str, object] = snapshot
                elif hasattr(snapshot, "model_dump"):
                    payload = snapshot.model_dump(mode="python")
                else:
                    payload = dict(snapshot)  # type: ignore[arg-type]
                await store.update_account_prices(payload)
                positions = await store.update_positions(payload)
                self.request_market_data_refresh_for_positions(positions)
            except Exception as exc:
                LOGGER.warning(
                    "Failed to recover stale position snapshot for %s",
                    position.symbol,
                    exc_info=True,
                    extra={
                        "event": "risk.position.recovery_failed",
                        "symbol": position.symbol,
                        "reason": reason,
                        "error": str(exc),
                    },
                )
                await self._request_risk_service_restart(
                    symbol=position.symbol,
                    reason=f"{reason}:account_refresh_failed",
                )
                return await store.get_position(
                    position.symbol,
                    local_symbol=position.local_symbol,
                    contract_id=position.contract_id,
                )

            refreshed = await store.get_position(
                position.symbol,
                local_symbol=position.local_symbol,
                contract_id=position.contract_id,
            )
            if refreshed is not None and not self.is_position_snapshot_stale(refreshed):
                LOGGER.info(
                    "Recovered stale position snapshot for %s",
                    position.symbol,
                    extra={
                        "event": "risk.position.recovery_succeeded",
                        "symbol": position.symbol,
                        "reason": reason,
                        "position_updated_at": (
                            refreshed.updated_at.isoformat()
                            if refreshed.updated_at
                            else None
                        ),
                    },
                )
                return refreshed

            LOGGER.warning(
                "Position snapshot for %s is still stale after account refresh",
                position.symbol,
                extra={
                    "event": "risk.position.recovery_failed",
                    "symbol": position.symbol,
                    "reason": reason,
                    "position_updated_at": (
                        refreshed.updated_at.isoformat()
                        if refreshed is not None and refreshed.updated_at
                        else None
                    ),
                },
            )
            await self._request_risk_service_restart(
                symbol=position.symbol,
                reason=f"{reason}:snapshot_still_stale",
            )
            return refreshed

    async def refresh_positions_from_account(
        self,
        *,
        reason: str,
    ) -> tuple[PositionState, ...] | None:
        """Hydrate positions directly after a fill, independent of Redis pushes."""

        store = self._state_store
        client = self._account_client
        if store is None or client is None:
            LOGGER.error(
                "Cannot refresh positions from account service | reason=%s",
                reason,
                extra={
                    "event": "risk.positions.refresh_failed",
                    "reason": reason,
                    "state_store_available": store is not None,
                    "account_client_available": client is not None,
                },
            )
            return None
        try:
            snapshot = await client.fetch_positions(refresh=True)
            if isinstance(snapshot, Mapping):
                payload: Mapping[str, object] = snapshot
            elif hasattr(snapshot, "model_dump"):
                payload = snapshot.model_dump(mode="python")
            else:
                payload = dict(snapshot)  # type: ignore[arg-type]
            await store.update_account_prices(payload)
            positions = await store.update_positions(payload)
            self.request_market_data_refresh_for_positions(positions)
            return positions
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning(
                "Failed to refresh positions from account service | reason=%s",
                reason,
                exc_info=True,
                extra={
                    "event": "risk.positions.refresh_failed",
                    "reason": reason,
                    "error": str(exc),
                },
            )
            return None

    async def publish_position_sync_alert(
        self,
        *,
        symbol: str,
        reason: str,
        attempts: int,
    ) -> None:
        """Publish a user-visible critical alert when fill state cannot converge."""

        event = RiskEvent(
            rule_id="system:position-sync",
            symbol=self._normalize_symbol(symbol) or "UNKNOWN",
            message="Broker fill was received but the protected position state did not refresh",
            level=RiskEventLevel.CRITICAL,
            created_at=datetime.now(timezone.utc),
            metrics={"reason": reason, "attempts": attempts},
            actions=(
                RiskAction(
                    action=RiskActionType.ALERT,
                    symbol=self._normalize_symbol(symbol) or "UNKNOWN",
                    description="position_state_unavailable_after_fill",
                ),
            ),
        )
        await self._handle_events((event,))

    async def recover_missing_live_market_price(
        self,
        position: PositionState,
        *,
        reason: str,
        restart_on_failure: bool = True,
    ) -> "PriceState | None":
        store = self._state_store
        if store is None:
            if restart_on_failure:
                await self._request_risk_service_restart(
                    symbol=position.symbol,
                    reason=f"{reason}:state_store_unavailable",
                )
            return None

        # Reconciliation covers all positions. Repeated monitor/bar callbacks
        # must not start parallel reconciliations or replace the full target set
        # with the one position whose price is missing.
        loop = asyncio.get_running_loop()
        if (not self._missing_price_recovery_in_progress
                and loop.time() >= self._missing_price_recovery_after):
            self._missing_price_recovery_in_progress = True
            try:
                await self.recover_market_data_subscriptions(reason=f"{reason}:live_price_unavailable")
            finally:
                self._missing_price_recovery_in_progress = False
                # Source/registry and subscription-loss events still bypass this
                # rate limit via MarketSubscriptionRuntime.
                self._missing_price_recovery_after = loop.time() + 30

        price = await store.get_price(
            position.symbol,
            local_symbol=position.local_symbol,
            contract_id=position.contract_id,
        )
        if price is not None:
            market_price = price.best_live_price(
                now=datetime.now(timezone.utc),
                ticker_stale_seconds=self.settings.price_ticker_stale_seconds,
                account_stale_seconds=self.settings.price_account_stale_seconds,
            )
            if market_price is not None:
                LOGGER.info(
                    "Recovered live market-data price for %s",
                    position.symbol,
                    extra={
                        "event": "risk.position.live_price_recovery_succeeded",
                        "symbol": position.symbol,
                        "reason": reason,
                    },
                )
                return price

        return price

    async def _request_risk_service_restart(
        self,
        *,
        symbol: str,
        reason: str,
    ) -> bool:
        restart_url = str(
            getattr(self.settings, "position_snapshot_restart_url", "") or ""
        ).strip()
        if not restart_url:
            LOGGER.warning(
                "Risk restart URL is not configured for stale position recovery",
                extra={
                    "event": "risk.position.restart_unconfigured",
                    "symbol": symbol,
                    "reason": reason,
                },
            )
            return False

        key = str(symbol or "").strip().upper()
        now = datetime.now(timezone.utc)
        cooldown = max(
            0.0,
            float(
                getattr(
                    self.settings,
                    "position_snapshot_restart_cooldown_seconds",
                    300.0,
                )
                or 0.0
            ),
        )
        requested_at = self._position_restart_requested_at.get(key)
        if (
            requested_at is not None
            and cooldown > 0
            and (now - requested_at).total_seconds() < cooldown
        ):
            LOGGER.warning(
                "Risk restart request is cooling down for %s",
                symbol,
                extra={
                    "event": "risk.position.restart_cooldown",
                    "symbol": symbol,
                    "reason": reason,
                    "last_requested_at": requested_at.isoformat(),
                    "cooldown_seconds": cooldown,
                },
            )
            return False
        self._position_restart_requested_at[key] = now

        payload = {
            "reason": reason,
            "source": "risk:position_snapshot_recovery",
        }
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.post(restart_url, json=payload)
                response.raise_for_status()
        except Exception as exc:
            LOGGER.warning(
                "Failed to request risk service restart for stale position snapshot",
                exc_info=True,
                extra={
                    "event": "risk.position.restart_failed",
                    "symbol": symbol,
                    "reason": reason,
                    "restart_url": restart_url,
                    "error": str(exc),
                },
            )
            return False

        LOGGER.error(
            "Requested risk service restart after stale position recovery failed",
            extra={
                "event": "risk.position.restart_requested",
                "symbol": symbol,
                "reason": reason,
                "restart_url": restart_url,
            },
        )
        return True

    def _prune_alert_cache(self, cutoff: datetime) -> None:
        if not self._alert_dedup_cache:
            return
        stale_keys = [
            key for key, timestamp in self._alert_dedup_cache.items() if timestamp < cutoff
        ]
        for key in stale_keys:
            self._alert_dedup_cache.pop(key, None)

    async def _should_suppress_event(self, event: RiskEvent) -> bool:
        if (event.metrics or {}).get("risk_rule_type") == "no_overnight_positions":
            # Execution guards own deduplication.  Alert throttling must never
            # suppress a retry after a rejected/unfilled session liquidation.
            return await self._session_risk_position(event) is None
        if self._has_close_action(event) and await self._position_is_flat(event.symbol):
            return True
        if self._alert_dedup_seconds <= 0:
            return False
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=self._alert_dedup_seconds)
        self._prune_alert_cache(cutoff)
        signature = self._alert_signature(event)
        last_seen = self._alert_dedup_cache.get(signature)
        if last_seen is not None and last_seen >= cutoff:
            return True
        self._alert_dedup_cache[signature] = now
        return False

    async def _handle_events(self, events: Sequence[RiskEvent]) -> None:
        if not events:
            await self._dispatch_order_actions(events)
            return

        filtered: list[RiskEvent] = []
        for event in events:
            if await self._should_suppress_event(event):
                continue
            filtered.append(event)

        if not filtered:
            return

        for event in filtered:
            self._stats_for_symbol(event.symbol).risk_events += 1
            self._append_exit_log(
                symbol=event.symbol,
                event="risk.event",
                level=event.level.value,
                details={
                    "rule_id": event.rule_id,
                    "message": event.message,
                    "actions": [action.action.value for action in event.actions],
                },
            )

        metrics_snapshot: RiskPerformanceSnapshot | None = None
        async with self._lock:
            self._tracker.observe(filtered)
            if self._publisher is not None and self.settings.publish_metrics:
                metrics_snapshot = self._tracker.snapshot()

        await self._dispatch_order_actions(filtered)
        if self._publisher is not None:
            for event in filtered:
                await self._publisher.publish(
                    self.settings.alerts_channel,
                    self._serialize_event(event),
                )
            if self.settings.publish_metrics and metrics_snapshot is not None:
                await self._publisher.publish(
                    self.settings.metrics_channel,
                    self._serialize_snapshot(metrics_snapshot),
                )

        await self.publish_exit_summary_snapshot(evaluate_positions=False)

    def _serialize_event(self, event: RiskEvent) -> Mapping[str, object]:
        return {
            "id": event.id,
            "rule_id": event.rule_id,
            "symbol": event.symbol,
            "message": event.message,
            "level": event.level.value,
            "created_at": event.created_at.isoformat(),
            "metrics": dict(event.metrics or {}),
            "actions": [
                {
                    "action": action.action.value,
                    "symbol": action.symbol,
                    "side": action.side.value if action.side else None,
                    "quantity": action.quantity,
                    "description": action.description,
                }
                for action in event.actions
            ],
        }

    def _serialize_snapshot(self, snapshot: RiskPerformanceSnapshot) -> Mapping[str, object]:
        payload = {
            "total_events": snapshot.total_events,
            "events_by_level": dict(snapshot.events_by_level),
            "actions": dict(snapshot.actions),
            "last_event_at": snapshot.last_event_at.isoformat()
            if snapshot.last_event_at
            else None,
            "tracked_metrics": dict(snapshot.tracked_metrics),
            "rules": {
                rule_id: {
                    "events": metrics.event_count,
                    "last_event_at": metrics.last_event_at.isoformat()
                    if metrics.last_event_at
                    else None,
                    "levels": {level.value: count for level, count in metrics.level_counts.items()},
                    "actions": {action.value: count for action, count in metrics.action_counts.items()},
                    "metrics": dict(metrics.metric_totals),
                }
                for rule_id, metrics in snapshot.rule_metrics.items()
            },
        }
        health_metrics = self.service_health_metrics()
        if health_metrics:
            payload["service_health"] = health_metrics
        return payload

    async def _dispatch_order_actions(self, events: Sequence[RiskEvent]) -> None:
        client = self._orders_client
        if client is None:
            return

        dedupe_keys: set[tuple[str, RiskActionType]] = set()
        prioritized_actions: dict[str, _PendingExitAction] = {}

        for event in events:
            for action in event.actions:
                if action.action not in {
                    RiskActionType.CLOSE_POSITION,
                    RiskActionType.REDUCE_POSITION,
                }:
                    continue
                if event.rule_id:
                    dedupe_key = (event.rule_id, action.action)
                    if dedupe_key in dedupe_keys:
                        LOGGER.debug(
                            "Skipping duplicate risk order action | rule_id=%s action=%s event_id=%s",
                            event.rule_id,
                            action.action.value,
                            event.id,
                        )
                        continue
                    dedupe_keys.add(dedupe_key)
                symbol_key = (action.symbol or "").strip().upper()
                existing = prioritized_actions.get(symbol_key)
                if existing is None:
                    prioritized_actions[symbol_key] = _PendingExitAction(event=event, action=action)
                    continue
                if existing.action.action is RiskActionType.CLOSE_POSITION:
                    LOGGER.info(
                        "Skipping lower-priority exit action because close already selected | rule_id=%s symbol=%s event_id=%s",
                        event.rule_id,
                        action.symbol,
                        event.id,
                    )
                    continue
                if action.action is RiskActionType.CLOSE_POSITION:
                    LOGGER.info(
                        "Replacing reduce with close for symbol | previous_rule_id=%s rule_id=%s symbol=%s",
                        existing.event.rule_id,
                        event.rule_id,
                        action.symbol,
                    )
                    prioritized_actions[symbol_key] = _PendingExitAction(event=event, action=action)
                    continue
                existing_qty = float(existing.action.quantity or 0.0)
                candidate_qty = float(action.quantity or 0.0)
                if candidate_qty > existing_qty + 1e-9:
                    prioritized_actions[symbol_key] = _PendingExitAction(event=event, action=action)

        for pending_action in prioritized_actions.values():
            event = pending_action.event
            action = pending_action.action
            position: PositionState | None = None
            store = self._state_store
            if store is not None and action.symbol:
                try:
                    position = (await self._session_risk_position(event)
                                if (event.metrics or {}).get("risk_rule_type") == "no_overnight_positions"
                                else await store.get_position(action.symbol))
                    if (event.metrics or {}).get("risk_rule_type") == "no_overnight_positions" and position is None:
                        self._append_exit_log(symbol=action.symbol, event="risk.no_overnight.position_ambiguous",
                            level="ERROR", details={"reason": "account_contract_snapshot_missing"})
                        continue
                except Exception:  # pragma: no cover - defensive guard
                    LOGGER.exception(
                        "Failed to resolve position metadata for risk action | rule_id=%s symbol=%s",
                        event.rule_id,
                        action.symbol,
                    )
            submission = self._build_order_submission(
                event,
                action,
                position=position,
            )
            if submission is None:
                continue
            if (event.metrics or {}).get("risk_rule_type") == "no_overnight_positions" and any(
                pending.event.rule_id == event.rule_id
                and pending.submission.symbol == submission.symbol
                and pending.submission.account == submission.account
                and (pending.event.metrics or {}).get("contract_id") == (event.metrics or {}).get("contract_id")
                and (pending.event.metrics or {}).get("local_symbol") == (event.metrics or {}).get("local_symbol")
                for pending in self._order_queue
            ):
                # Reuse the same command/idempotency key after an uncertain
                # transport result rather than appending a new close request.
                continue
            self._order_queue.append(
                _PendingOrder(event=event, action=action, submission=submission)
            )

        if not self._order_queue:
            return

        await self._process_order_queue(client)

        close_rule_ids: set[str] = set()
        for event in events:
            if event.rule_id and any(
                action.action is RiskActionType.CLOSE_POSITION for action in event.actions
            ):
                close_rule_ids.add(event.rule_id)
        for rule_id in close_rule_ids:
            await self._deactivate_rule_after_exit(rule_id)

    @staticmethod
    def _build_risk_submission_ids(
        event: RiskEvent,
        action: RiskAction,
    ) -> tuple[str, str]:
        identity = (event.metrics or {}).get("spec_exit_key")
        if (event.metrics or {}).get("spec_exit_admission") == "v1" and identity:
            return f"risk-spec-ee:{identity}", f"rsee-{str(identity)[:32]}"
        seed = "|".join(
            (
                str(event.rule_id or "").strip(),
                str(event.symbol or "").strip().upper(),
                str(action.action.value if action.action is not None else "").strip(),
                str(action.side.value if action.side is not None else "").strip(),
                event.created_at.isoformat(),
            )
        )
        digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:20]
        symbol = (action.symbol or event.symbol or "UNKNOWN").strip().upper() or "UNKNOWN"
        return (
            f"risk:{symbol}:{digest}",
            f"risk-{digest}",
        )

    def _sync_spec_ee_take_profit_state(
        self,
        *,
        record: Any,
        context: PositionRiskContext,
        target_price: float,
    ) -> None:
        if self._spec_ee_state_store is None:
            return
        side = "long" if context.quantity > 0 else "short"
        ee_context = self._spec_ee_state_store.get_or_create(
            record=record,
            symbol=context.symbol,
            quantity=context.quantity,
            avg_cost=context.avg_cost,
            side=side,
            local_symbol=context.local_symbol,
            position_lifecycle_id=context.position_lifecycle_id, position_opened_at=self._spec_position_opened_at(context), contract_id=context.contract_id,
        )
        ee_context.risk.current_take_profit_price = float(target_price)

    async def _list_active_risk_exit_orders(
        self,
        *,
        symbol: str,
        account: str | None,
        side: OrderSide,
        exclude_command_id: str | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
        strict: bool = False,
    ) -> list[Mapping[str, Any]]:
        client = self._orders_client
        if client is None:
            if strict:
                raise RuntimeError("Orders client unavailable")
            return []
        list_orders = getattr(client, "list_orders", None)
        if not callable(list_orders):
            if strict:
                raise RuntimeError("Orders snapshot unavailable")
            return []
        params: dict[str, Any] = {
            "symbol": symbol,
            "order_source": OrderSource.RISK.value,
            "status": [
                OrderStatus.PENDING_SUBMIT.value,
                OrderStatus.SUBMITTED.value,
                OrderStatus.PRESUBMITTED.value,
            ],
            "include_deleted": True,
            "page": 1,
            "page_size": 20,
        }
        try:
            payload = await list_orders(params)
        except Exception:
            if strict:
                raise
            LOGGER.warning(
                "Failed to inspect active risk exit orders for %s",
                symbol,
                exc_info=True,
            )
            return []
        items = payload.get("items") if isinstance(payload, Mapping) else None
        if not isinstance(items, list):
            if strict:
                raise RuntimeError("Invalid Orders snapshot")
            return []
        active: list[Mapping[str, Any]] = []
        excluded_command_id = str(exclude_command_id or "").strip()
        expected_side = side.value
        normalized_account = str(account or "").strip().upper()
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if strict:
                if self._normalize_account(self._to_text(self._order_mapping_value(item, "account"))) != self._normalize_account(account):
                    continue
                if contract_id is not None and self._to_int(self._order_mapping_value(item, "contract_id", "contractId", "con_id", "conId")) != contract_id:
                    continue
                if contract_id is None and local_symbol and self._to_text(self._order_mapping_value(item, "local_symbol", "localSymbol")) != local_symbol:
                    continue
            command_id = str(item.get("command_id") or "").strip()
            if excluded_command_id and command_id == excluded_command_id:
                continue
            rejection_reason = str(item.get("rejection_reason") or "").strip()
            if _is_auto_inactive_zombie_reason(rejection_reason):
                continue
            notes = str(item.get("notes") or "").strip()
            if _is_auto_inactive_zombie_reason(notes):
                continue
            item_side = str(item.get("side") or item.get("action") or "").strip().upper()
            if item_side and item_side != expected_side:
                continue
            item_account = str(item.get("account") or "").strip().upper()
            if normalized_account and item_account and item_account != normalized_account:
                continue
            raw_payload = item.get("raw_payload")
            metadata = raw_payload.get("metadata") if isinstance(raw_payload, Mapping) else None
            close_position = False
            reduce_only = False
            if isinstance(metadata, Mapping):
                close_position = bool(metadata.get("close_position"))
                reduce_only = bool(metadata.get("reduce_only"))
            if not close_position and not reduce_only:
                continue
            active.append(item)
        return active

    def _build_order_submission(
        self,
        event: RiskEvent,
        action: RiskAction,
        *,
        position: PositionState | None = None,
    ) -> "OrderSubmissionRequest" | None:
        side = action.side
        quantity = action.quantity
        if side is None:
            LOGGER.warning(
                "Risk order action missing side; skipping submission | rule_id=%s action=%s symbol=%s",
                event.rule_id,
                action.action.value,
                action.symbol,
            )
            return None
        if quantity is None or quantity <= 0:
            LOGGER.warning(
                "Risk order action missing quantity; skipping submission | rule_id=%s action=%s symbol=%s quantity=%s",
                event.rule_id,
                action.action.value,
                action.symbol,
                quantity,
            )
            return None

        rule = self.engine.get_rule(event.rule_id)
        rule_label: str | None = None
        note_parts: list[str] = []
        if rule is not None:
            rule_label = self._derive_rule_strategy_name(rule)
            descriptor = rule_label
            if descriptor:
                note_parts.append(descriptor)
            rule_note = (rule.notes or "").strip()
            if rule_note and rule_note != descriptor:
                note_parts.append(rule_note)

        if event.message:
            text = str(event.message).strip()
            if text and text not in note_parts:
                note_parts.append(text)
        elif action.description:
            text = str(action.description).strip()
            if text and text not in note_parts:
                note_parts.append(text)

        rule_code = self._derive_risk_order_code(event, action)

        if rule is not None and (rule.rule_type or "").lower() == "strategy_exit":
            trigger_map = {
                "TP": "strategy_exit_take_profit",
                "SL": "strategy_exit_stop_loss",
                "TIME": "strategy_exit_timeout",
            }
            trigger_tag = trigger_map.get((rule_code or "").upper()) or "strategy_exit"
            if trigger_tag not in note_parts:
                note_parts.append(trigger_tag)

        if (event.metrics or {}).get('copilot_context_notes'):
            note_parts.append(str(event.metrics['copilot_context_notes']))
        notes = " | ".join(note_parts) if note_parts else None

        extra_kwargs: dict[str, object] = {}
        strategy_id: str | None = None
        strategy_name: str | None = None
        metrics_owner_id: str | None = None
        if rule is not None and (rule.rule_type or "").strip().lower() == "strategy_exit":
            config = self._extract_exit_config_from_notes(rule.notes)
            strategy_id = self._to_text(config.get("strategy_id"))
            strategy_name = self._to_text(config.get("strategy_name"))
            metrics_owner_id = self._to_text(config.get("metrics_owner_id")) or strategy_id
            if strategy_id is None:
                strategy_id = self._strategy_id_from_rule(rule.id)
                metrics_owner_id = metrics_owner_id or strategy_id
        elif event.rule_id.startswith("intent:"):
            metrics = event.metrics or {}
            strategy_id = self._to_text(metrics.get("origin_strategy_id"))
            strategy_name = self._to_text(metrics.get("origin_strategy_name"))
            metrics_owner_id = (
                self._to_text(metrics.get("origin_metrics_owner_id"))
                or strategy_id
            )
        elif event.rule_id.startswith("spec-ee:"):
            metrics = event.metrics or {}
            strategy_id = self._to_text(metrics.get("origin_strategy_id"))
            strategy_name = self._to_text(metrics.get("origin_strategy_name"))
            metrics_owner_id = self._to_text(metrics.get("origin_metrics_owner_id"))
            workflow_id = self._to_text(metrics.get("workflow_id"))
            spec_hash = self._to_text(metrics.get("spec_hash"))
            decision_trace_id = self._to_text(metrics.get("decision_trace_id"))
            ee_rule_id = self._to_text(metrics.get("ee_rule_id"))
            deployment_id = self._to_int(metrics.get("deployment_id"))
            if workflow_id:
                extra_kwargs["workflow_id"] = workflow_id
            if spec_hash:
                extra_kwargs["spec_hash"] = spec_hash
            if decision_trace_id:
                extra_kwargs["decision_trace_id"] = decision_trace_id
            if ee_rule_id:
                extra_kwargs["ee_rule_id"] = ee_rule_id
            if deployment_id is not None:
                extra_kwargs["deployment_id"] = deployment_id
        if strategy_id:
            extra_kwargs["strategy"] = strategy_id
        if strategy_name:
            extra_kwargs["strategy_name"] = strategy_name
        if metrics_owner_id:
            extra_kwargs["metrics_owner_id"] = metrics_owner_id
        if position is not None:
            if position.account:
                extra_kwargs["account"] = position.account
            sec_type_value = (position.sec_type or "").strip().upper()
            if sec_type_value:
                extra_kwargs["sec_type"] = sec_type_value
            exchange_value = (position.exchange or "").strip().upper()
            extra_kwargs.update(self._risk_exit_route_kwargs(sec_type_value, exchange_value))
            currency_value = (position.currency or "").strip().upper()
            if currency_value:
                extra_kwargs["currency"] = currency_value

        metadata: dict[str, Any] = {}
        if (event.metrics or {}).get("strategy_position_scope"):
            metadata["strategy_position_scope"] = event.metrics["strategy_position_scope"]
        if action.action in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}:
            metadata["close_position"] = True
            metadata["reduce_only"] = True
            metrics = event.metrics or {}
            for key in (
                "stop_threshold",
                "take_profit_threshold",
                "market_price",
                "avg_cost",
                "position",
                "daily_atr",
                "atr_value",
                "target_price",
                "stop_threshold",
                "breach_points",
                "rule_value",
                "max_giveback_percent",
                "activate_at_rr",
                "current_rr",
                "rr",
                "at_rr",
                "initial_risk_points",
                "take_profit_points",
                "max_loss_points",
                "max_loss_threshold",
                "max_holding_bars",
                "holding_bars",
                "max_data_age_seconds",
                "data_age_seconds",
                "close_percent",
                "mfe_points",
                "min_mfe_atr_multiple",
                "min_mfe_points",
                "unrealized_pnl_points",
                "allowed_profit_points",
                "giveback_points",
                "giveback_threshold",
            ):
                value = self._to_float(metrics.get(key))
                if value is not None:
                    metadata[key] = value
            if metrics.get("spec_exit_admission") == "v1":
                for key in ("spec_exit_admission", "spec_exit_key", "spec_exit_target_remaining",
                            "spec_exit_max_close_quantity", "spec_exit_initial_quantity",
                            "spec_exit_entry_order_ids", "spec_exit_entry_adapter_id", "spec_exit_receipt"):
                    metadata[key] = metrics.get(key)
            for lifecycle_key in ("expected_position_opened_at", "expected_position_side"):
                lifecycle_value = self._to_text(metrics.get(lifecycle_key))
                if lifecycle_value:
                    metadata[lifecycle_key] = lifecycle_value
            predecessor_id = self._to_int(metrics.get("protective_order_id"))
            if predecessor_id is not None:
                metadata["protective_order_id"] = predecessor_id
            ee_rule_id = self._to_text(metrics.get("ee_rule_id"))
            ee_action_type = self._to_text(metrics.get("ee_action_type"))
            if ee_rule_id and ee_action_type:
                metadata["runtime_exit_trigger_type"] = metrics.get("runtime_exit_trigger_type") or "exit_engine"
                metadata["runtime_exit_trigger_id"] = metrics.get("runtime_exit_trigger_id") or f"{ee_rule_id}:{ee_action_type}"
            entry_price_hint = None
            if position is not None:
                entry_price_hint = self._to_float(position.avg_cost)
            if entry_price_hint is None:
                entry_price_hint = self._to_float(
                    metrics.get("avg_cost")
                    or metrics.get("entry_price")
                    or metrics.get("entry_price_hint")
                )
            if entry_price_hint is not None:
                metadata["entry_price_hint"] = entry_price_hint
            if metrics_owner_id:
                metadata["metrics_owner_id"] = metrics_owner_id
                metadata["strategy_id"] = metrics_owner_id
        if metadata:
            extra_kwargs["raw_payload"] = {"metadata": metadata}
        if metadata.get("spec_exit_admission") == "v1":
            extra_kwargs["account"] = metrics.get("account")
            extra_kwargs["local_symbol"] = metrics.get("local_symbol")
            if metrics.get("contract_id") is not None:
                extra_kwargs["contract_fingerprint"] = f"conid:{int(metrics['contract_id'])}"
                extra_kwargs["raw_payload"]["contract_id"] = int(metrics["contract_id"])

        submission = OrderSubmissionRequest(
            symbol=action.symbol,
            side=side,
            quantity=abs(quantity),
            order_source=OrderSource.RISK,
            command_id=None,
            client_order_id=None,
            rule_id=rule_label or event.rule_id or rule_code,
            notes=notes,
            position_effect=(
                "CLOSE"
                if action.action is RiskActionType.CLOSE_POSITION
                else "REDUCE"
                if action.action is RiskActionType.REDUCE_POSITION
                else None
            ),
            **extra_kwargs,
        )
        if submission.sec_type.upper() == "STK" and (event.metrics or {}).get("market_session") == "ETH":
            submission.outside_rth = True
        if action.action in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}:
            command_id, client_order_id = self._build_risk_submission_ids(event, action)
            submission.command_id = command_id
            submission.client_order_id = client_order_id
            if not self._apply_order_runner_exit_plan(
                submission=submission,
                event=event,
                action=action,
                position=position,
            ):
                return None
        return submission

    def _apply_order_runner_exit_plan(
        self,
        *,
        submission: "OrderSubmissionRequest",
        event: RiskEvent,
        action: RiskAction,
        position: PositionState | None,
    ) -> bool:
        if not str(event.rule_id or "").startswith("spec-ee:"):
            return True
        metrics = event.metrics or {}
        order_spec = metrics.get("order_spec") or metrics.get("orderSpec")
        if not isinstance(order_spec, Mapping):
            return True
        exit_protection = order_spec.get("exitProtection") or order_spec.get("exit_protection")
        if not isinstance(exit_protection, Mapping) or not self._to_bool(exit_protection.get("enabled"), default=False):
            return True
        target_price = self._to_float(
            metrics.get("target_price")
            or metrics.get("stop_threshold")
            or metrics.get("take_profit_threshold")
        )
        market_price = self._to_float(metrics.get("market_price"))
        if target_price is None or market_price is None:
            self._append_exit_log(
                symbol=submission.symbol,
                event="order_runner.exit.rejected",
                level="WARN",
                details={
                    "reason": "missing_target_or_market_price",
                    "rule_id": event.rule_id,
                    "target_price": target_price,
                    "market_price": market_price,
                },
            )
            return False
        side = action.side.value if isinstance(action.side, OrderSide) else str(action.side or "").strip().upper()
        if side not in {"BUY", "SELL"}:
            return False
        position_side = self._to_text(metrics.get("position_side"))
        if position_side is None:
            position_side = "long" if side == "SELL" else "short"
        position_side = position_side.strip().upper()
        if position_side not in {"LONG", "SHORT"}:
            position_side = "LONG" if side == "SELL" else "SHORT"
        intent_id = (
            self._to_text(metrics.get("intent_id"))
            or self._to_text(metrics.get("decision_trace_id"))
            or f"risk-exit-{uuid4().hex[:20]}"
        )
        order_spec_id = self._to_text(
            order_spec.get("orderSpecId")
            or order_spec.get("order_spec_id")
            or metrics.get("order_spec_id")
        )
        intent = ExitExecutionIntent.model_validate(
            {
                "intentId": intent_id,
                "symbol": submission.symbol,
                "side": side,
                "quantity": abs(float(action.quantity or submission.quantity or 0.0)),
                "positionSide": position_side,
                "targetStopPrice": target_price,
                "triggerPrice": market_price,
                "reason": action.description or event.message,
                "decisionTraceId": self._to_text(metrics.get("decision_trace_id")),
                "metricsOwnerId": self._to_text(metrics.get("origin_metrics_owner_id"))
                or self._to_text(metrics.get("metrics_owner_id")),
                "positionGroupId": getattr(position, "position_group_id", None),
                "orderSpecId": order_spec_id,
            }
        )
        quote = ExecutionQuote.model_validate(
            {
                "symbol": submission.symbol,
                "last": market_price,
                "bid": self._to_float(metrics.get("bid") or metrics.get("best_bid")),
                "ask": self._to_float(metrics.get("ask") or metrics.get("best_ask")),
            }
        )
        attempt = max(1, int(self._to_float(metrics.get("order_runner_attempt")) or 1))
        plan = build_exit_execution_plan(
            order_spec=order_spec,
            intent=intent,
            quote=quote,
            runtime_adapter="live",
            attempt=attempt,
        )
        action_plan = plan.actions[0] if plan.actions else None
        if plan.status in {"rejected", "review_required"} or action_plan is None:
            if plan.status == "review_required":
                self._record_order_runner_audit_plan(
                    plan=plan,
                    action_plan=action_plan,
                    symbol=submission.symbol,
                    shadow=False,
                    review_required=True,
                    status="review_required",
                )
            self._append_exit_log(
                symbol=submission.symbol,
                event=f"order_runner.exit.{plan.status}",
                level="WARN",
                details={
                    "reason": plan.reason,
                    "plan_id": plan.plan_id,
                    "intent_id": plan.intent_id,
                    "order_spec_id": plan.order_spec_id,
                    "actions": [item.model_dump(by_alias=True) for item in plan.actions],
                    "trace": plan.trace,
                },
            )
            return False
        if action_plan.type != "SUBMIT_ORDER" or action_plan.order_type is None:
            return False
        submission.order_type = OrderType(action_plan.order_type)
        submission.limit_price = action_plan.limit_price
        submission.stop_price = None
        submission.tif = action_plan.time_in_force or submission.tif
        submission.exec_plan_id = plan.plan_id
        submission.order_spec_id = plan.order_spec_id
        submission.intent_id = intent.intent_id
        submission.intent_type = "risk_ee_exit"
        submission.pricing_policy = "order_runner_exit_protection"
        submission.pricing_trace_json = plan.model_dump(by_alias=True)
        submission.notes = self._append_note_part(
            submission.notes,
            self._format_order_runner_exit_note(
                plan=plan,
                action_plan=action_plan,
                metrics=metrics,
            ),
            limit=1536,
        )
        metadata = self._submission_metadata(submission)
        metadata.update(
            {
                "order_runner": True,
                "exec_plan_id": plan.plan_id,
                "order_spec_id": plan.order_spec_id,
                "target_stop_price": plan.target_stop_price,
                "pre_exit_price": plan.pre_exit_price,
                "trigger_price": plan.trigger_price,
                "attempt": plan.attempt,
                "order_type": action_plan.order_type,
                "limit_price": action_plan.limit_price,
                "fallback_used": bool(action_plan.metadata.get("fallback_used")),
                "runner_trace": plan.trace,
            }
        )
        key = self._order_runner_exit_key(
            symbol=submission.symbol,
            account=submission.account,
            metrics_owner_id=self._to_text(metrics.get("origin_metrics_owner_id"))
            or self._to_text(metrics.get("metrics_owner_id"))
            or submission.strategy,
        )
        existing_state = self._order_runner_exit_states.get(key)
        if plan.attempt > 1 and existing_state is not None:
            if existing_state.order_id is not None:
                metadata["cancel_previous_order_id"] = existing_state.order_id
            if existing_state.client_order_id:
                metadata["cancel_previous_client_order_id"] = existing_state.client_order_id
            metadata["previous_exec_plan_id"] = existing_state.plan_id
            metadata["previous_attempt"] = existing_state.attempt
        self._set_submission_metadata(submission, metadata)
        now = datetime.now(timezone.utc)
        self._order_runner_exit_states[key] = _OrderRunnerExitState(
            plan_id=plan.plan_id,
            intent_id=intent.intent_id,
            symbol=submission.symbol,
            account=submission.account,
            side=submission.side,
            quantity=float(submission.quantity),
            attempt=plan.attempt,
            order_id=None,
            client_order_id=submission.client_order_id,
            limit_price=submission.limit_price,
            submitted_at=now,
            updated_at=now,
        )
        self._record_order_runner_audit_plan(
            plan=plan,
            action_plan=action_plan,
            symbol=submission.symbol,
            shadow=False,
            review_required=False,
            status="planned",
        )
        self._append_exit_log(
            symbol=submission.symbol,
            event="order_runner.exit.planned",
            details={
                "plan_id": plan.plan_id,
                "intent_id": intent.intent_id,
                "order_spec_id": plan.order_spec_id,
                "order_type": action_plan.order_type,
                "limit_price": action_plan.limit_price,
                "attempt": plan.attempt,
                "target_stop_price": plan.target_stop_price,
                "pre_exit_price": plan.pre_exit_price,
                "trigger_price": plan.trigger_price,
            },
        )
        return True

    def _format_order_runner_exit_note(
        self,
        *,
        plan: Any,
        action_plan: Any,
        metrics: Mapping[str, Any],
    ) -> str:
        parts = [
            "OrderRunner ExitProtection",
            f"plan={self._to_text(getattr(plan, 'plan_id', None)) or '-'}",
            f"spec={self._to_text(getattr(plan, 'order_spec_id', None)) or '-'}",
            f"adapter={self._to_text(getattr(plan, 'runtime_adapter', None)) or 'live'}",
            f"status={self._to_text(getattr(plan, 'status', None)) or '-'}",
            f"attempt={int(self._to_float(getattr(plan, 'attempt', None)) or 1)}",
        ]
        action_type = self._to_text(getattr(action_plan, "order_type", None))
        if action_type:
            parts.append(f"orderType={action_type}")
        limit_price = self._to_float(getattr(action_plan, "limit_price", None))
        if limit_price is not None:
            parts.append(f"limit={self._format_price(limit_price)}")
        for label, attr in (
            ("target", "target_stop_price"),
            ("preExit", "pre_exit_price"),
            ("trigger", "trigger_price"),
        ):
            value = self._to_float(getattr(plan, attr, None))
            if value is not None:
                parts.append(f"{label}={self._format_price(value)}")
        tick_size = self._to_float(getattr(plan, "tick_size", None))
        if tick_size is not None:
            parts.append(f"tick={self._format_price(tick_size)}")
        metadata = getattr(action_plan, "metadata", None)
        if isinstance(metadata, Mapping) and metadata.get("fallback_used") is not None:
            parts.append(f"fallbackUsed={bool(metadata.get('fallback_used'))}")
        trace = getattr(plan, "trace", None)
        if isinstance(trace, Mapping):
            formula = self._to_text(trace.get("formula") or trace.get("limitFormula"))
            if formula:
                parts.append(f"formula={formula}")
            widen = self._to_float(trace.get("widenTicks") or trace.get("widen_ticks"))
            if widen is not None:
                parts.append(f"widenTicks={self._format_price(widen)}")
            initial_slippage = self._to_float(
                trace.get("initialSlippageTicks") or trace.get("initial_slippage_ticks")
            )
            if initial_slippage is not None:
                parts.append(f"initialSlippageTicks={self._format_price(initial_slippage)}")
        trigger_mode = self._to_text(metrics.get("ee_trigger_mode"))
        monitor_timeframe = self._to_text(metrics.get("ee_monitor_timeframe"))
        market_timeframe = self._to_text(metrics.get("market_timeframe"))
        confirmed_timeframes = self._to_text(metrics.get("confirmed_timeframes"))
        if trigger_mode or monitor_timeframe or market_timeframe or confirmed_timeframes:
            timeframe_parts = []
            if trigger_mode:
                timeframe_parts.append(f"eeTrigger={trigger_mode}")
            if monitor_timeframe:
                timeframe_parts.append(f"monitorTf={monitor_timeframe}")
            if market_timeframe:
                timeframe_parts.append(f"marketTf={market_timeframe}")
            if metrics.get("is_bar_close") is not None:
                timeframe_parts.append(f"barClose={bool(self._to_float(metrics.get('is_bar_close')))}")
            if confirmed_timeframes:
                timeframe_parts.append(f"confirmedTf={confirmed_timeframes}")
            parts.append("timeframe[" + ", ".join(timeframe_parts) + "]")
        return "; ".join(parts)

    def _record_order_runner_audit_plan(
        self,
        *,
        plan: Any,
        action_plan: Any | None,
        symbol: str,
        shadow: bool,
        review_required: bool,
        status: str,
    ) -> None:
        now = datetime.now(timezone.utc)
        existing = self._order_runner_execution_audit.get(plan.plan_id)
        audit = existing or _OrderRunnerExecutionAudit(
            plan_id=plan.plan_id,
            intent_id=getattr(plan, "intent_id", None),
            order_spec_id=getattr(plan, "order_spec_id", None),
            symbol=self._normalize_symbol(symbol) or symbol,
            target_stop_price=self._to_float(getattr(plan, "target_stop_price", None)),
            planned_limit_price=None,
            pre_exit_price=self._to_float(getattr(plan, "pre_exit_price", None)),
            trigger_price=self._to_float(getattr(plan, "trigger_price", None)),
            attempt=int(getattr(plan, "attempt", 1) or 1),
            status=status,
            fallback_used=False,
            shadow=shadow,
            review_required=review_required,
            tick_size=self._to_float(getattr(plan, "tick_size", None)),
            created_at=now,
            updated_at=now,
        )
        audit.status = status
        audit.shadow = shadow
        audit.review_required = review_required
        audit.updated_at = now
        if action_plan is not None:
            audit.planned_limit_price = self._to_float(getattr(action_plan, "limit_price", None))
            metadata = getattr(action_plan, "metadata", None)
            if isinstance(metadata, Mapping):
                audit.fallback_used = bool(metadata.get("fallback_used"))
        self._order_runner_execution_audit[plan.plan_id] = audit

    def record_order_runner_fill(self, payload: Mapping[str, Any]) -> bool:
        metadata = payload.get("metadata")
        if isinstance(metadata, str):
            try:
                parsed = json.loads(metadata)
            except (TypeError, ValueError):
                parsed = {}
            metadata = parsed if isinstance(parsed, Mapping) else {}
        if not isinstance(metadata, Mapping):
            metadata = {}
        pricing_trace = (
            payload.get("pricing_trace_json")
            or payload.get("pricingTrace")
            or payload.get("pricingTraceJson")
            or metadata.get("pricing_trace_json")
            or metadata.get("pricingTrace")
            or metadata.get("runner_trace")
        )
        if isinstance(pricing_trace, str):
            try:
                parsed_trace = json.loads(pricing_trace)
            except (TypeError, ValueError):
                parsed_trace = {}
            pricing_trace = parsed_trace if isinstance(parsed_trace, Mapping) else {}
        if not isinstance(pricing_trace, Mapping):
            pricing_trace = {}
        plan_id = self._to_text(
            payload.get("exec_plan_id")
            or payload.get("execPlanId")
            or metadata.get("exec_plan_id")
            or metadata.get("execPlanId")
            or pricing_trace.get("planId")
        )
        if not plan_id:
            return False
        if not (
            metadata.get("order_runner")
            or payload.get("pricing_policy") == "order_runner_exit_protection"
            or pricing_trace
        ):
            return False
        now = datetime.now(timezone.utc)
        target = self._to_float(
            metadata.get("target_stop_price")
            or metadata.get("targetStopPrice")
            or pricing_trace.get("targetStopPrice")
        )
        tick_size = self._to_float(pricing_trace.get("tickSize"))
        fill_price = self._to_float(
            payload.get("fill_price")
            or payload.get("fillPrice")
            or payload.get("avg_fill_price")
            or payload.get("avgFillPrice")
            or payload.get("price")
        )
        filled_quantity = self._to_float(
            payload.get("filled_quantity")
            or payload.get("filledQuantity")
            or payload.get("quantity")
            or payload.get("filled")
        )
        audit = self._order_runner_execution_audit.get(plan_id)
        if audit is None:
            audit = _OrderRunnerExecutionAudit(
                plan_id=plan_id,
                intent_id=self._to_text(pricing_trace.get("intentId") or payload.get("intent_id") or payload.get("intentId")),
                order_spec_id=self._to_text(
                    payload.get("order_spec_id")
                    or payload.get("orderSpecId")
                    or metadata.get("order_spec_id")
                    or metadata.get("orderSpecId")
                    or pricing_trace.get("orderSpecId")
                ),
                symbol=self._normalize_symbol(str(payload.get("symbol") or metadata.get("symbol") or pricing_trace.get("symbol") or "")) or "",
                target_stop_price=target,
                planned_limit_price=self._to_float(metadata.get("limit_price") or metadata.get("limitPrice")),
                pre_exit_price=self._to_float(metadata.get("pre_exit_price") or metadata.get("preExitPrice") or pricing_trace.get("preExitPrice")),
                trigger_price=self._to_float(metadata.get("trigger_price") or metadata.get("triggerPrice") or pricing_trace.get("triggerPrice")),
                attempt=int(self._to_float(metadata.get("attempt") or pricing_trace.get("attempt")) or 1),
                status="planned",
                fallback_used=bool(metadata.get("fallback_used") or metadata.get("fallbackUsed")),
                tick_size=tick_size,
                created_at=now,
                updated_at=now,
            )
        audit.status = "filled"
        audit.filled_price = fill_price
        audit.filled_quantity = filled_quantity
        audit.order_id = int(self._to_float(payload.get("order_id") or payload.get("orderId") or payload.get("id")) or audit.order_id or 0) or audit.order_id
        audit.client_order_id = self._to_text(payload.get("client_order_id") or payload.get("clientOrderId") or audit.client_order_id)
        audit.tick_size = tick_size or audit.tick_size
        if audit.target_stop_price is None:
            audit.target_stop_price = target
        if audit.target_stop_price is not None and fill_price is not None and audit.tick_size and audit.tick_size > 0:
            audit.realized_slippage_ticks = round(abs(fill_price - audit.target_stop_price) / audit.tick_size, 6)
        audit.updated_at = now
        self._order_runner_execution_audit[plan_id] = audit
        self._append_exit_log(
            symbol=audit.symbol,
            event="order_runner.exit.filled",
            details=audit.as_dict(),
        )
        return True

    def _order_runner_deployment_id(self, metrics: Mapping[str, object]) -> str | None:
        return self._to_text(
            metrics.get("deployment_id")
            or metrics.get("deploymentId")
            or metrics.get("spec_deployment_id")
            or metrics.get("specDeploymentId")
            or metrics.get("origin_deployment_id")
            or metrics.get("originDeploymentId")
        )

    @staticmethod
    def _order_runner_exit_key(
        *,
        symbol: str,
        account: str | None,
        metrics_owner_id: str | None,
    ) -> str:
        return ":".join(
            (
                str(account or "-").strip().upper() or "-",
                str(symbol or "").strip().upper(),
                str(metrics_owner_id or "-").strip(),
            )
        )

    @staticmethod
    def _submission_metadata(submission: "OrderSubmissionRequest") -> dict[str, Any]:
        raw_payload = submission.raw_payload if isinstance(submission.raw_payload, Mapping) else {}
        metadata = raw_payload.get("metadata") if isinstance(raw_payload, Mapping) else None
        return dict(metadata) if isinstance(metadata, Mapping) else {}

    @staticmethod
    def _set_submission_metadata(
        submission: "OrderSubmissionRequest",
        metadata: Mapping[str, Any],
    ) -> None:
        raw_payload = dict(submission.raw_payload) if isinstance(submission.raw_payload, Mapping) else {}
        raw_payload["metadata"] = dict(metadata)
        submission.raw_payload = raw_payload

    @staticmethod
    def _risk_exit_route_kwargs(
        sec_type: str | None,
        exchange: str | None,
    ) -> dict[str, str]:
        sec_type_value = (sec_type or "").strip().upper()
        exchange_value = (exchange or "").strip().upper()
        if sec_type_value == "STK":
            if exchange_value and exchange_value != "SMART":
                return {"exchange": "SMART", "primary_exchange": exchange_value}
            return {"exchange": "SMART"}
        if exchange_value:
            return {"exchange": exchange_value}
        return {}

    @classmethod
    def _apply_risk_exit_route(
        cls,
        submission: "OrderSubmissionRequest",
        *,
        sec_type: str | None,
        exchange: str | None,
    ) -> None:
        route = cls._risk_exit_route_kwargs(sec_type, exchange)
        if "exchange" in route:
            submission.exchange = route["exchange"]
        if "primary_exchange" in route:
            submission.primary_exchange = route["primary_exchange"]

    async def _deactivate_rule_after_exit(self, rule_id: str) -> None:
        disabled_symbol: str | None = None
        async with self._lock:
            rule = self.engine.get_rule(rule_id)
            if rule is None or not rule.enabled:
                return
            rule_type = (rule.rule_type or "").strip().lower()
            if rule_type in {"strategy_exit", "exit_template"}:
                LOGGER.debug(
                    "Skip auto-disable after exit for persistent rule | rule_id=%s type=%s symbol=%s",
                    rule_id,
                    rule_type,
                    rule.symbol,
                )
                return
            pending = replace(rule, enabled=False)
            stored = pending
            if self._repository is not None:
                stored = await self._repository.upsert_rule(pending)
            self.engine.upsert_rule(stored)
            disabled_symbol = stored.symbol
        self._request_market_data_refresh()
        LOGGER.info(
            "Deactivated risk rule after exit order | rule_id=%s symbol=%s",
            rule_id,
            disabled_symbol,
        )

    @staticmethod
    def _derive_risk_order_code(event: RiskEvent, action: RiskAction) -> str:
        """Map a risk event to a coarse-grained order classification."""

        message = (event.message or "").lower()
        description = (action.description or "").lower()
        combined = f"{message} {description}".strip()
        metrics = event.metrics or {}
        market_price = metrics.get("market_price")
        avg_cost = metrics.get("avg_cost")
        position = metrics.get("position")
        if (
            isinstance(market_price, (int, float))
            and isinstance(avg_cost, (int, float))
            and isinstance(position, (int, float))
        ):
            directional_spread = (float(market_price) - float(avg_cost)) * float(position)
            if directional_spread < -1e-9:
                if (
                    any(keyword in combined for keyword in ("take-profit", "take profit"))
                    or "take_profit_threshold" in metrics
                ):
                    return "SL"
        if "trailing stop" in combined:
            pnl = metrics.get("unrealized_pnl")
            if isinstance(pnl, (int, float)):
                if pnl > 0:
                    return "TP"
                if pnl < 0:
                    return "SL"
            if (
                isinstance(market_price, (int, float))
                and isinstance(avg_cost, (int, float))
                and isinstance(position, (int, float))
            ):
                delta = (market_price - avg_cost) * position
                if delta > 0:
                    return "TP"
        if any(keyword in combined for keyword in ("take-profit", "take profit")):
            return "TP"
        if any(keyword in combined for keyword in ("stop-loss", "stop loss", "stop threshold")):
            return "SL"
        if any(keyword in combined for keyword in ("time limit", "held for", "timeout")):
            return "TIME"
        if "stop_threshold" in metrics:
            return "SL"
        if "take_profit_threshold" in metrics:
            return "TP"
        metric_keys = " ".join(metrics.keys()).lower()
        if "take_profit" in metric_keys:
            return "TP"
        if "time" in metric_keys and "span" in metric_keys:
            return "TIME"
        return "EXIT"

    @staticmethod
    def _derive_rule_strategy_name(rule: RiskRule) -> str:
        note = (rule.notes or "").strip()
        if note:
            if note.startswith("exit_config:"):
                payload = note.removeprefix("exit_config:").strip()
                config: dict[str, Any] = {}
                try:
                    candidate = json.loads(payload)
                    if isinstance(candidate, dict):
                        config = candidate
                except Exception:
                    config = {}
                template_name = str(config.get("template_name") or "").strip()
                if template_name:
                    return f"Exit Template: {template_name}"[:180]
                exit_mode = str(config.get("exit_mode") or "").strip()
                if exit_mode:
                    mode_label = " ".join(exit_mode.replace("_", " ").split()).title()
                    if mode_label:
                        return f"Exit Rule: {mode_label}"[:180]
            compact = " ".join(note.replace("\n", " ").split())
            if compact:
                return compact[:180]
        rule_type = (rule.rule_type or "").strip()
        if rule_type:
            cleaned = " ".join(rule_type.split("_"))
            cleaned = cleaned.strip()
            if cleaned:
                return f"{cleaned.title()} Risk Rule"
        return f"Risk Rule {rule.id}"

    @staticmethod
    def _strategy_id_from_rule(rule_id: str | None) -> str | None:
        text = str(rule_id or "").strip()
        if not text:
            return None
        if not text.endswith(":fixed-exit"):
            return None
        prefix = text[: -len(":fixed-exit")]
        if ":" not in prefix:
            return None
        candidate = prefix.split(":", 1)[0].strip()
        return candidate or None

    @staticmethod
    def _is_submission_market_open(submission: "OrderSubmissionRequest") -> tuple[bool, datetime | None]:
        now = datetime.now(timezone.utc)
        extended_hours = submission.sec_type.upper() == "STK" and submission.outside_rth is True
        market_open = is_market_open(
            now,
            symbol=submission.symbol,
            exchange=submission.exchange,
            sec_type=submission.sec_type,
            extended_hours=extended_hours,
        )
        if market_open:
            return True, None
        next_open = next_market_open(
            now,
            symbol=submission.symbol,
            exchange=submission.exchange,
            sec_type=submission.sec_type,
            extended_hours=extended_hours,
        )
        if next_open.tzinfo is None:
            next_open = next_open.replace(tzinfo=timezone.utc)
        else:
            next_open = next_open.astimezone(timezone.utc)
        return False, next_open

    def _session_exit_market_open(self, pending: "_PendingOrder") -> tuple[bool, datetime | None]:
        metrics = pending.event.metrics or {}
        if metrics.get("risk_rule_type") == "no_overnight_positions":
            opened = self._parse_datetime_value(metrics.get("executionSessionOpen") or metrics.get("sessionOpen"))
            closed = self._parse_datetime_value(metrics.get("executionSessionClose") or metrics.get("sessionClose"))
            now = datetime.now(timezone.utc)
            if opened is not None and closed is not None and opened <= now < closed:
                # These bounds come from the selected, qualified broker session.
                # A generic stock-hours check must not turn ETH back into RTH.
                return True, None
        return self._is_submission_market_open(pending.submission)

    async def _prepare_extended_hours_exit(self, pending: "_PendingOrder") -> bool:
        """US stock ETH exits require an explicit outside-RTH limit order.

        Keep an existing execution-plan limit. For triggered TP use its target;
        other market exits use a fresh executable-side quote, never a stale mark
        or the original stop threshold after the market has crossed it.
        """
        submission = pending.submission
        if (submission.sec_type.upper() != "STK" or submission.outside_rth is not True
                or is_market_open(datetime.now(timezone.utc), symbol=submission.symbol,
                                  exchange=submission.exchange, sec_type=submission.sec_type)):
            return True
        if submission.order_type is OrderType.LIMIT:
            return submission.limit_price is not None and math.isfinite(submission.limit_price) and submission.limit_price > 0
        if submission.order_type is not OrderType.MARKET:
            return False
        metrics = pending.event.metrics or {}
        limit = self._to_float(metrics.get("take_profit_threshold"))
        if limit is None and self._state_store is not None:
            price = await self._state_store.get_price(submission.symbol,
                local_symbol=submission.local_symbol,
                contract_id=self._to_int(metrics.get("contract_id")))
            now = datetime.now(timezone.utc)
            if (price is not None and price.timestamp is not None
                    and 0 <= (now - price.timestamp).total_seconds() <= (self.settings.price_ticker_stale_seconds or 5.0)):
                limit = self._to_float(price.bid if submission.side is OrderSide.SELL else price.ask)
                if limit is None or not math.isfinite(limit) or limit <= 0:
                    limit = price.best_ticker_price_if_fresh(now=now,
                        stale_seconds=self.settings.price_ticker_stale_seconds or 5.0)
        if limit is None or not math.isfinite(limit) or limit <= 0:
            self._append_exit_log(symbol=submission.symbol, event="exit.order.blocked", level="WARN",
                details={"rule_id": pending.event.rule_id, "reason": "eth_exit_quote_unavailable"})
            return False
        rounding = ROUND_FLOOR if submission.side is OrderSide.SELL else ROUND_CEILING
        # Stock smart-route prices are quoted in cents. Round away from the
        # executable quote so a binary floating-point tail cannot strand it.
        submission.limit_price = float(Decimal(str(round(limit, 8))).quantize(Decimal("0.01"), rounding=rounding))
        submission.order_type = OrderType.LIMIT
        submission.tif = submission.tif or "DAY"
        self._append_exit_log(symbol=submission.symbol, event="exit.eth.limit", details={
            "rule_id": pending.event.rule_id, "limit_price": submission.limit_price,
            "outside_rth": True})
        return True

    async def _process_order_queue(self, client: OrdersClient) -> None:
        async with self._order_queue_lock:
            while True:
                try:
                    pending = self._order_queue.popleft()
                except IndexError:
                    break
                cooldown_account: str | None = None
                if pending.action.action in {
                    RiskActionType.CLOSE_POSITION,
                    RiskActionType.REDUCE_POSITION,
                }:
                    symbol = pending.submission.symbol
                    exit_cooldown_seconds = await self._resolve_rule_exit_cooldown_seconds(
                        rule_id=pending.event.rule_id,
                        symbol=symbol,
                    )
                if pending.action.action is RiskActionType.CLOSE_POSITION:
                    allowed, _reason, cooldown_account = await self._prepare_close_order(pending)
                    if not allowed:
                        continue
                    allowed, dedup_source = await self._acquire_exit_cooldown(
                        rule_id=pending.event.rule_id,
                        symbol=symbol,
                        account=cooldown_account,
                        cooldown_seconds=exit_cooldown_seconds,
                    )
                    if not allowed:
                        stats = self._stats_for_symbol(symbol)
                        stats.blocked_orders += 1
                        stats.intercepted_orders += 1
                        self._append_exit_log(
                            symbol=symbol,
                            event="exit.order.blocked",
                            level="WARN",
                            details={
                                "rule_id": pending.event.rule_id,
                                "reason": "cooldown",
                                "dedup": dedup_source,
                            },
                        )
                        LOGGER.warning(
                            "Skipping risk close for %s; exit cooldown active",
                            symbol,
                            extra={
                                "event": "risk.exit.blocked",
                                "rule_id": pending.event.rule_id,
                                "symbol": symbol,
                                "reason": "cooldown",
                                "dedup": dedup_source,
                            },
                        )
                        continue
                elif pending.action.action is RiskActionType.REDUCE_POSITION:
                    allowed, _reason = await self._prepare_reduce_order(pending)
                    if not allowed:
                        continue
                    allowed, dedup_source = await self._acquire_exit_cooldown(
                        rule_id=pending.event.rule_id,
                        symbol=symbol,
                        account=pending.submission.account,
                        cooldown_seconds=exit_cooldown_seconds,
                    )
                    if not allowed:
                        stats = self._stats_for_symbol(symbol)
                        stats.blocked_orders += 1
                        stats.intercepted_orders += 1
                        self._append_exit_log(
                            symbol=symbol,
                            event="exit.order.blocked",
                            level="WARN",
                            details={
                                "rule_id": pending.event.rule_id,
                                "reason": "cooldown",
                                "dedup": dedup_source,
                            },
                        )
                        LOGGER.warning(
                            "Skipping risk reduce for %s; exit cooldown active",
                            symbol,
                            extra={
                                "event": "risk.exit.blocked",
                                "rule_id": pending.event.rule_id,
                                "symbol": symbol,
                                "reason": "cooldown",
                                "dedup": dedup_source,
                            },
                        )
                        continue
                if pending.action.action in {
                    RiskActionType.CLOSE_POSITION,
                    RiskActionType.REDUCE_POSITION,
                }:
                    market_open, next_open = self._session_exit_market_open(pending)
                    if not market_open:
                        symbol_key = (pending.submission.symbol or "").strip().upper()
                        now = datetime.now(timezone.utc)
                        should_log = True
                        cached_until = self._market_closed_until.get(symbol_key)
                        if (
                            cached_until is not None
                            and cached_until > now
                            and next_open is not None
                            and abs((cached_until - next_open).total_seconds()) < 1.0
                        ):
                            should_log = False
                        if next_open is not None:
                            self._market_closed_until[symbol_key] = next_open
                        stats = self._stats_for_symbol(pending.submission.symbol)
                        stats.blocked_orders += 1
                        stats.intercepted_orders += 1
                        details: dict[str, Any] = {
                            "rule_id": pending.event.rule_id,
                            "reason": "market_closed",
                            "action": pending.action.action.value,
                        }
                        if next_open is not None:
                            details["next_open_at"] = next_open.isoformat()
                        self._append_exit_log(
                            symbol=pending.submission.symbol,
                            event="exit.order.blocked",
                            level="WARN",
                            details=details,
                        )
                        if should_log:
                            LOGGER.warning(
                                "Skipping risk order for %s; market is closed",
                                pending.submission.symbol,
                                extra={
                                    "event": "risk.exit.blocked",
                                    "rule_id": pending.event.rule_id,
                                    "symbol": pending.submission.symbol,
                                    "reason": "market_closed",
                                    "action": pending.action.action.value,
                                    "next_open_at": next_open.isoformat()
                                    if next_open is not None
                                    else None,
                                },
                            )
                        continue
                if not await self._prepare_extended_hours_exit(pending):
                    await self._release_exit_cooldown(symbol=pending.submission.symbol,
                        account=cooldown_account or pending.submission.account)
                    continue
                if not await self._cancel_previous_order_runner_exit_order(client, pending):
                    if pending.action.action in {
                        RiskActionType.CLOSE_POSITION,
                        RiskActionType.REDUCE_POSITION,
                    }:
                        await self._release_exit_cooldown(
                            symbol=pending.submission.symbol,
                            account=cooldown_account or pending.submission.account,
                        )
                    continue
                try:
                    response = await client.submit_order(pending.submission)
                except OrdersClientUnavailable:
                    if pending.action.action in {
                        RiskActionType.CLOSE_POSITION,
                        RiskActionType.REDUCE_POSITION,
                    }:
                        await self._release_exit_cooldown(
                            symbol=pending.submission.symbol,
                            account=cooldown_account or pending.submission.account,
                        )
                    LOGGER.warning(
                        "Orders service unavailable; will retry risk action | rule_id=%s action=%s symbol=%s quantity=%s",
                        pending.event.rule_id,
                        pending.action.action.value,
                        pending.submission.symbol,
                        pending.submission.quantity,
                    )
                    self._order_queue.appendleft(pending)
                    break
                except OrdersClientResponseError as exc:
                    if pending.action.action in {
                        RiskActionType.CLOSE_POSITION,
                        RiskActionType.REDUCE_POSITION,
                    }:
                        await self._release_exit_cooldown(
                            symbol=pending.submission.symbol,
                            account=cooldown_account or pending.submission.account,
                        )
                    LOGGER.error(
                        "Orders service rejected risk action | rule_id=%s action=%s symbol=%s quantity=%s status=%s detail=%s",
                        pending.event.rule_id,
                        pending.action.action.value,
                        pending.submission.symbol,
                        pending.submission.quantity,
                        getattr(exc, "status_code", None),
                        getattr(exc, "detail", None),
                    )
                except OrdersClientError:
                    if pending.action.action in {
                        RiskActionType.CLOSE_POSITION,
                        RiskActionType.REDUCE_POSITION,
                    }:
                        await self._release_exit_cooldown(
                            symbol=pending.submission.symbol,
                            account=cooldown_account or pending.submission.account,
                        )
                    LOGGER.exception(
                        "Orders client failure while submitting risk action | rule_id=%s action=%s",
                        pending.event.rule_id,
                        pending.action.action.value,
                    )
                    self._order_queue.appendleft(pending)
                    break
                except Exception:
                    if pending.action.action in {
                        RiskActionType.CLOSE_POSITION,
                        RiskActionType.REDUCE_POSITION,
                    }:
                        await self._release_exit_cooldown(
                            symbol=pending.submission.symbol,
                            account=cooldown_account or pending.submission.account,
                        )
                    LOGGER.exception(
                        "Unexpected error while submitting risk action | rule_id=%s action=%s",
                        pending.event.rule_id,
                        pending.action.action.value,
                    )
                    self._order_queue.appendleft(pending)
                    break
                else:
                    response_is_unfilled_terminal = (
                        isinstance(response, Mapping)
                        and self._is_unfilled_terminal_exit_order(response)
                    )
                    if (
                        response_is_unfilled_terminal
                        and pending.action.action
                        in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}
                    ):
                        await self._release_exit_cooldown(
                            symbol=pending.submission.symbol,
                            account=cooldown_account or pending.submission.account,
                        )
                    if (
                        pending.action.action is RiskActionType.CLOSE_POSITION
                        and pending.close_guard is not None
                        and not response_is_unfilled_terminal
                    ):
                        close_guard_key = self._pending_close_guard_key(
                            pending, pending.close_guard.account,
                        )
                        self._close_order_guards[close_guard_key] = pending.close_guard
                        await self._store_close_order_guard_to_redis(
                            close_guard_key,
                            pending.close_guard,
                        )
                    if (
                        pending.action.action is RiskActionType.REDUCE_POSITION
                        and pending.reduce_guard is not None
                        and not response_is_unfilled_terminal
                    ):
                        self._reduce_order_guards[
                            self._reduce_order_guard_key(
                                pending.submission.symbol,
                                pending.reduce_guard.account,
                            )
                        ] = pending.reduce_guard
                    if response_is_unfilled_terminal:
                        self._stats_for_symbol(pending.submission.symbol).blocked_orders += 1
                    else:
                        self._stats_for_symbol(pending.submission.symbol).triggered_orders += 1
                    order_id = response.get("id") if isinstance(response, Mapping) else None
                    order_status = response.get("status") if isinstance(response, Mapping) else None
                    self._exit_orders.append(
                        {
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                            "symbol": pending.submission.symbol,
                            "rule_id": pending.event.rule_id,
                            "action": pending.action.action.value,
                            "side": pending.submission.side.value,
                            "quantity": pending.submission.quantity,
                            "order_id": order_id,
                            "status": order_status,
                        }
                    )
                    self._append_exit_log(
                        symbol=pending.submission.symbol,
                        event="exit.order.rejected" if response_is_unfilled_terminal else "exit.order.submitted",
                        level="ERROR" if response_is_unfilled_terminal else "INFO",
                        details={
                            "rule_id": pending.event.rule_id,
                            "action": pending.action.action.value,
                            "quantity": pending.submission.quantity,
                            "order_id": order_id,
                            "status": order_status,
                            "reason": response.get("rejection_reason") if isinstance(response, Mapping) else None,
                        },
                    )
                    if not response_is_unfilled_terminal:
                        self._record_order_runner_submission_ack(
                            pending=pending,
                            order_id=order_id,
                            order_status=order_status,
                        )
                    LOGGER.log(
                        logging.WARNING if response_is_unfilled_terminal else logging.INFO,
                        "Risk order response | rule_id=%s action=%s symbol=%s quantity=%s status=%s",
                        pending.event.rule_id,
                        pending.action.action.value,
                        pending.submission.symbol,
                        pending.submission.quantity,
                        order_status,
                    )

    async def _cancel_previous_order_runner_exit_order(
        self,
        client: OrdersClient,
        pending: "_PendingOrder",
    ) -> bool:
        metadata = self._submission_metadata(pending.submission)
        if not metadata.get("order_runner"):
            return True
        previous_order_id = self._to_int(metadata.get("cancel_previous_order_id"))
        previous_client_order_id = self._to_text(metadata.get("cancel_previous_client_order_id"))
        if previous_order_id is None and not previous_client_order_id:
            return True
        try:
            result = await client.cancel_order(
                **self._order_identifier(previous_order_id, previous_client_order_id),
                reason="order_runner_replace",
            )
        except OrdersClientError:
            self._append_exit_log(
                symbol=pending.submission.symbol,
                event="order_runner.exit.replace_cancel_failed",
                level="WARN",
                details={
                    "previous_order_id": previous_order_id,
                    "previous_client_order_id": previous_client_order_id,
                    "exec_plan_id": pending.submission.exec_plan_id,
                },
            )
            LOGGER.warning(
                "Failed to cancel previous order-runner exit order before replacement | symbol=%s order_id=%s client_order_id=%s",
                pending.submission.symbol,
                previous_order_id,
                previous_client_order_id,
                exc_info=True,
            )
            return False
        if not isinstance(result, Mapping) or not self._is_unfilled_terminal_exit_order(result):
            self._append_exit_log(
                symbol=pending.submission.symbol, event="order_runner.exit.replace_cancel_unconfirmed",
                level="WARN", details={"previous_order_id": previous_order_id},
            )
            return False
        self._append_exit_log(
            symbol=pending.submission.symbol,
            event="order_runner.exit.previous_cancelled",
            details={
                "previous_order_id": previous_order_id,
                "previous_client_order_id": previous_client_order_id,
                "exec_plan_id": pending.submission.exec_plan_id,
            },
        )
        return True

    def _record_order_runner_submission_ack(
        self,
        *,
        pending: "_PendingOrder",
        order_id: Any,
        order_status: Any,
    ) -> None:
        submission = pending.submission
        if not submission.exec_plan_id:
            return
        metadata = self._submission_metadata(submission)
        if not metadata.get("order_runner"):
            return
        metrics_owner_id = (
            self._to_text(metadata.get("metrics_owner_id"))
            or self._to_text(metadata.get("strategy_id"))
            or str(submission.metrics_owner_id or "").strip()
            or submission.strategy
        )
        key = self._order_runner_exit_key(
            symbol=submission.symbol,
            account=submission.account,
            metrics_owner_id=metrics_owner_id,
        )
        state = self._order_runner_exit_states.get(key)
        if state is None or state.plan_id != submission.exec_plan_id:
            return
        parsed_order_id = self._to_int(order_id)
        now = datetime.now(timezone.utc)
        self._order_runner_exit_states[key] = replace(
            state,
            order_id=parsed_order_id,
            client_order_id=submission.client_order_id,
            updated_at=now,
        )
        audit = self._order_runner_execution_audit.get(submission.exec_plan_id)
        if audit is not None:
            audit.status = "submitted"
            audit.order_id = parsed_order_id
            audit.client_order_id = submission.client_order_id
            audit.updated_at = now
        self._append_exit_log(
            symbol=submission.symbol,
            event="order_runner.exit.submitted",
            details={
                "plan_id": submission.exec_plan_id,
                "order_id": parsed_order_id,
                "status": self._to_text(order_status),
                "attempt": state.attempt,
                "limit_price": state.limit_price,
            },
        )


@dataclass(slots=True)
class _PendingOrder:
    event: RiskEvent
    action: RiskAction
    submission: "OrderSubmissionRequest"
    close_guard: "_CloseOrderGuard | None" = None
    reduce_guard: "_ReduceOrderGuard | None" = None


@dataclass(slots=True)
class _ReduceOrderGuard:
    observed_position: float
    target_abs: float
    submitted_at: datetime
    account: str | None = None


@dataclass(slots=True)
class _CloseOrderGuard:
    observed_position: float
    side: OrderSide
    submitted_at: datetime
    submitted_quantity: float = 0.0
    account: str | None = None

