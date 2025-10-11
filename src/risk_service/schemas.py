"""Pydantic schemas for the Risk service API."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, Field

from ..orders.models import OrderSide
from ..risk.engine import OrderEvaluationContext, PositionRiskContext, RiskDecision
from ..risk.models import (
    LossLimit,
    PositionLimit,
    RiskAction,
    RiskActionType,
    RiskEvent,
    RiskEventLevel,
    RiskRule,
    TrailingStopConfig,
)

__all__ = [
    "PositionLimitModel",
    "LossLimitModel",
    "TrailingStopConfigModel",
    "RiskRulePayload",
    "RiskRuleResponse",
    "OrderEvaluationPayload",
    "OrderEvaluationResponse",
    "PositionEvaluationPayload",
    "RiskEventModel",
    "RiskPerformanceSummary",
]


class PositionLimitModel(BaseModel):
    max_net: float | None = None
    max_long: float | None = None
    max_short: float | None = None

    def to_domain(self) -> PositionLimit:
        return PositionLimit(**self.model_dump())

    @classmethod
    def from_domain(cls, limit: PositionLimit | None) -> "PositionLimitModel | None":
        if limit is None:
            return None
        return cls.model_validate(asdict(limit))


class LossLimitModel(BaseModel):
    max_unrealized: float | None = None
    max_unrealized_pct: float | None = Field(None, description="Percentage expressed as 0-1 range")

    def to_domain(self) -> LossLimit:
        return LossLimit(**self.model_dump())

    @classmethod
    def from_domain(cls, limit: LossLimit | None) -> "LossLimitModel | None":
        if limit is None:
            return None
        return cls.model_validate(asdict(limit))


class TrailingStopConfigModel(BaseModel):
    price_distance: float | None = None
    percent: float | None = Field(None, description="Percentage expressed as 0-1 range")

    def to_domain(self) -> TrailingStopConfig:
        return TrailingStopConfig(**self.model_dump())

    @classmethod
    def from_domain(cls, config: TrailingStopConfig | None) -> "TrailingStopConfigModel | None":
        if config is None:
            return None
        return cls.model_validate(asdict(config))


class RiskRulePayload(BaseModel):
    rule_id: str
    symbol: str | None = Field(None, description="Symbol this rule applies to; null for global rules")
    enabled: bool = True
    position_limit: PositionLimitModel | None = None
    loss_limit: LossLimitModel | None = None
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    trailing_stop: TrailingStopConfigModel | None = None
    notes: str | None = None

    def to_domain(self) -> RiskRule:
        return RiskRule(
            rule_id=self.rule_id,
            symbol=self.symbol,
            enabled=self.enabled,
            position_limit=self.position_limit.to_domain() if self.position_limit else None,
            loss_limit=self.loss_limit.to_domain() if self.loss_limit else None,
            stop_loss_offset=self.stop_loss_offset,
            take_profit_offset=self.take_profit_offset,
            trailing_stop=self.trailing_stop.to_domain() if self.trailing_stop else None,
            notes=self.notes,
        )

    @classmethod
    def from_domain(cls, rule: RiskRule) -> "RiskRulePayload":
        return cls(
            rule_id=rule.rule_id,
            symbol=rule.symbol,
            enabled=rule.enabled,
            position_limit=PositionLimitModel.from_domain(rule.position_limit),
            loss_limit=LossLimitModel.from_domain(rule.loss_limit),
            stop_loss_offset=rule.stop_loss_offset,
            take_profit_offset=rule.take_profit_offset,
            trailing_stop=TrailingStopConfigModel.from_domain(rule.trailing_stop),
            notes=rule.notes,
        )


class RiskRuleResponse(BaseModel):
    rule: RiskRulePayload


class OrderEvaluationPayload(BaseModel):
    symbol: str
    side: OrderSide
    quantity: float
    current_position: float = 0.0
    account_equity: float | None = None

    def to_context(self) -> OrderEvaluationContext:
        return OrderEvaluationContext(**self.model_dump())


class RiskActionModel(BaseModel):
    action: RiskActionType
    symbol: str
    side: OrderSide | None = None
    quantity: float | None = None
    description: str | None = None

    @classmethod
    def from_domain(cls, action: RiskAction) -> "RiskActionModel":
        return cls(
            action=action.action,
            symbol=action.symbol,
            side=action.side,
            quantity=action.quantity,
            description=action.description,
        )


class RiskEventModel(BaseModel):
    rule_id: str
    symbol: str
    message: str
    level: RiskEventLevel
    created_at: datetime
    metrics: Mapping[str, Any] | None = None
    actions: Sequence[RiskActionModel] = ()

    @classmethod
    def from_domain(cls, event: RiskEvent) -> "RiskEventModel":
        return cls(
            rule_id=event.rule_id,
            symbol=event.symbol,
            message=event.message,
            level=event.level,
            created_at=event.created_at,
            metrics=dict(event.metrics or {}),
            actions=[RiskActionModel.from_domain(action) for action in event.actions],
        )


class OrderEvaluationResponse(BaseModel):
    permitted: bool
    reason: str | None = None
    events: Sequence[RiskEventModel] = ()

    @classmethod
    def from_decision(cls, decision: RiskDecision) -> "OrderEvaluationResponse":
        return cls(
            permitted=decision.permitted,
            reason=decision.reason,
            events=[RiskEventModel.from_domain(event) for event in decision.events],
        )


class PositionEvaluationPayload(BaseModel):
    symbol: str
    quantity: float
    avg_cost: float
    market_price: float | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    account_equity: float | None = None

    def to_context(self) -> PositionRiskContext:
        return PositionRiskContext(**self.model_dump())


class RiskPerformanceSummary(BaseModel):
    total_events: int
    events_by_level: Mapping[str, int]
    actions: Mapping[str, int]
    last_event_at: datetime | None = None
    tracked_metrics: Mapping[str, float]
    rules: Mapping[str, Any]

    @classmethod
    def from_snapshot(cls, data: Mapping[str, Any]) -> "RiskPerformanceSummary":
        return cls.model_validate(data)
