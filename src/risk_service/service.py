"""Risk service orchestration layer built on top of the risk engine."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, deque
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Iterable, Mapping, MutableMapping, Protocol, Sequence, TYPE_CHECKING

from sqlalchemy.exc import IntegrityError

from ..orders.models import OrderSource
from ..risk.engine import (
    OrderEvaluationContext,
    PositionRiskContext,
    RiskDecision,
    RiskEngine,
)
from ..risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel, RiskRule
from ..risk.repository import RiskRuleRepository
from ..strategy.orders_client import (
    OrderSubmissionRequest,
    OrdersClientError,
    OrdersClientResponseError,
    OrdersClientUnavailable,
)
from .config import RiskServiceSettings

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .state import RiskStateStore

LOGGER = logging.getLogger(__name__)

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


class Publisher(Protocol):  # pragma: no cover - typing protocol
    async def publish(self, channel: str, message: Mapping[str, object]) -> int:  # noqa: D401
        """Publish a message to the configured Redis channel."""


class OrdersClient(Protocol):  # pragma: no cover - typing protocol
    async def submit_order(
        self, submission: "OrderSubmissionRequest"
    ) -> Mapping[str, object]:  # noqa: D401
        """Submit an order to the downstream orders service."""


@dataclass(slots=True)
class RulePerformance:
    """Aggregated metrics for a single rule."""

    rule_id: str
    event_count: int = 0
    last_event_at: datetime | None = None
    level_counts: Counter[RiskEventLevel] = field(default_factory=Counter)
    action_counts: Counter[RiskActionType] = field(default_factory=Counter)
    metric_totals: MutableMapping[str, float] = field(default_factory=dict)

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
                    rule_id=event.rule_id,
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
    ) -> None:
        self.settings = settings or RiskServiceSettings()
        self.engine = engine or RiskEngine()
        self._publisher = publisher
        self._repository = repository
        self._state_store = state_store
        self._orders_client = orders_client
        self._tracker = RiskPerformanceTracker(
            history_limit=self.settings.event_history_limit,
            tracked_metrics=self.settings.performance_metric_keys,
        )
        self._lock = asyncio.Lock()
        self._order_queue: deque[_PendingOrder] = deque()

    def set_publisher(self, publisher: Publisher | None) -> None:
        self._publisher = publisher

    def set_repository(self, repository: RiskRuleRepository | None) -> None:
        self._repository = repository

    def set_orders_client(self, client: OrdersClient | None) -> None:
        self._orders_client = client

    def set_state_store(self, store: "RiskStateStore" | None) -> None:
        self._state_store = store

    async def startup(self) -> None:
        async with self._lock:
            if self._repository is not None:
                rules = await self._repository.list_rules()
                self.engine.replace_rules(rules)

    async def shutdown(self) -> None:  # pragma: no cover - placeholder for parity
        return None

    async def list_rules(self) -> Sequence[RiskRule]:
        async with self._lock:
            return self.engine.list_rules()

    async def get_rule(self, rule_id: str) -> RiskRule | None:
        async with self._lock:
            return self.engine.get_rule(rule_id)

    async def upsert_rule(self, rule: RiskRule) -> RiskRule:
        async with self._lock:
            if rule.symbol is not None:
                for existing in self.engine.list_rules():
                    if (
                        existing.symbol == rule.symbol
                        and existing.rule_id != rule.rule_id
                    ):
                        raise RiskRuleConflictError(rule.symbol, existing.rule_id)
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
                                rule.symbol, existing.rule_id
                            ) from exc
                    raise RiskRuleConflictError(rule.symbol, rule.rule_id) from exc
            self.engine.upsert_rule(stored)
            return stored

    async def remove_rule(self, rule_id: str) -> None:
        async with self._lock:
            if self._repository is not None:
                await self._repository.delete_rule(rule_id)
            self.engine.remove_rule(rule_id)

    async def evaluate_order(self, context: OrderEvaluationContext) -> RiskDecision:
        async with self._lock:
            decision = self.engine.evaluate_order(context)
            if not decision.permitted and decision.events:
                await self._handle_events(decision.events)
            return decision

    async def resolve_current_position(self, symbol: str) -> float | None:
        store = self._state_store
        if store is None:
            return None
        position = await store.get_position(symbol)
        if position is None:
            return None
        return position.quantity

    async def resolve_market_price(self, symbol: str) -> float | None:
        store = self._state_store
        if store is None:
            return None
        price = await store.get_price(symbol)
        if price is None:
            return None
        return price.best_price()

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
                pending = replace(rule, enabled=False)
                stored = pending
                if self._repository is not None:
                    stored = await self._repository.upsert_rule(pending)
                self.engine.upsert_rule(stored)
                disabled.append(stored)

        if disabled:
            LOGGER.info(
                "Deactivated risk rules after flat positions | symbols=%s rule_ids=%s",
                sorted(symbol_set),
                [rule.rule_id for rule in disabled],
            )

        return tuple(disabled)

    async def evaluate_position(self, context: PositionRiskContext) -> Sequence[RiskEvent]:
        async with self._lock:
            matched_rules = [
                rule.rule_id
                for rule in self.engine.list_rules()
                if rule.enabled and rule.matches(context.symbol)
            ]
            events = self.engine.evaluate_position(context)
            if events:
                for event in events:
                    LOGGER.info(
                        "Position rule triggered | symbol=%s rule_id=%s message=%s metrics=%s checked_rules=%s",
                        context.symbol,
                        event.rule_id,
                        event.message,
                        event.metrics,
                        matched_rules,
                    )
                await self._handle_events(events)
            else:
                LOGGER.debug(
                    "Position evaluation complete | symbol=%s 规则未触发 checked_rules=%s",
                    context.symbol,
                    matched_rules,
                )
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

    async def _handle_events(self, events: Sequence[RiskEvent]) -> None:
        self._tracker.observe(events)
        if self._publisher is not None:
            for event in events:
                await self._publisher.publish(
                    self.settings.alerts_channel,
                    self._serialize_event(event),
                )
            if self.settings.publish_metrics:
                snapshot = self._tracker.snapshot()
                await self._publisher.publish(
                    self.settings.metrics_channel,
                    self._serialize_snapshot(snapshot),
                )
        await self._dispatch_order_actions(events)

    def _serialize_event(self, event: RiskEvent) -> Mapping[str, object]:
        return {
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
        return {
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

    async def _dispatch_order_actions(self, events: Sequence[RiskEvent]) -> None:
        client = self._orders_client
        if client is None:
            return

        for event in events:
            for action in event.actions:
                if action.action not in {
                    RiskActionType.CLOSE_POSITION,
                    RiskActionType.REDUCE_POSITION,
                }:
                    continue
                submission = self._build_order_submission(event, action)
                if submission is None:
                    continue
                self._order_queue.append(
                    _PendingOrder(event=event, action=action, submission=submission)
                )

        if not self._order_queue:
            return

        await self._process_order_queue(client)

    def _build_order_submission(
        self, event: RiskEvent, action: RiskAction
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

        notes = action.description or event.message
        submission = OrderSubmissionRequest(
            symbol=action.symbol,
            side=side,
            quantity=abs(quantity),
            order_source=OrderSource.RISK,
            rule_id=event.rule_id,
            notes=notes,
        )
        return submission

    async def _process_order_queue(self, client: OrdersClient) -> None:
        for _ in range(len(self._order_queue)):
            pending = self._order_queue.popleft()
            try:
                await client.submit_order(pending.submission)
            except OrdersClientUnavailable:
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
                LOGGER.exception(
                    "Orders client failure while submitting risk action | rule_id=%s action=%s",
                    pending.event.rule_id,
                    pending.action.action.value,
                )
                self._order_queue.appendleft(pending)
                break
            except Exception:
                LOGGER.exception(
                    "Unexpected error while submitting risk action | rule_id=%s action=%s",
                    pending.event.rule_id,
                    pending.action.action.value,
                )
                self._order_queue.appendleft(pending)
                break
            else:
                LOGGER.info(
                    "Submitted risk order | rule_id=%s action=%s symbol=%s quantity=%s",
                    pending.event.rule_id,
                    pending.action.action.value,
                    pending.submission.symbol,
                    pending.submission.quantity,
                )


@dataclass(slots=True)
class _PendingOrder:
    event: RiskEvent
    action: RiskAction
    submission: "OrderSubmissionRequest"
