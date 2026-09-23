"""Pydantic schemas for the Risk service API."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.orders import OrderSide
from ati_shared_sdk.common.schemas import RuntimeScoreFactor
from src.risk.engine import OrderEvaluationContext, PositionRiskContext, RiskDecision
from src.risk.models import (
    AtrTrailingConfig,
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
    "AtrTrailingConfigModel",
    "RiskRulePayload",
    "RiskRuleCreatePayload",
    "RiskRuleResponse",
    "RiskScoreFactorModel",
    "RiskScoreEnvelope",
    "ExitSignalModel",
    "RiskSpecRuleSummary",
    "RiskSpecSummaryResponse",
    "OrderEvaluationPayload",
    "OrderEvaluationResponse",
    "PreEntryEvaluationPayload",
    "PreEntryEvaluationResponse",
    "PositionEvaluationPayload",
    "PositionEvaluationResponse",
    "RiskEventModel",
    "RiskPerformanceSummary",
    "ExitIntentPayload",
    "ExitIntentRecord",
    "ExitTemplatePayload",
    "ExitTemplateRecord",
    "ExitSettingsPayload",
    "ExitSymbolSummary",
    "ExitEngineSummaryResponse",
]


_LEVEL_SCORE = {
    RiskEventLevel.INFO: 0.25,
    RiskEventLevel.WARNING: 0.7,
    RiskEventLevel.CRITICAL: 1.0,
}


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
    atr_multiplier: float | None = Field(
        None, description="ATR multiplier used to derive trailing distance"
    )

    def to_domain(self) -> TrailingStopConfig:
        return TrailingStopConfig(**self.model_dump())

    @classmethod
    def from_domain(cls, config: TrailingStopConfig | None) -> "TrailingStopConfigModel | None":
        if config is None:
            return None
        return cls.model_validate(asdict(config))


class AtrTrailingConfigModel(BaseModel):
    multiplier: float | None = Field(None, description="ATR multiplier for stop-loss")
    take_profit_multiplier: float | None = Field(
        None, description="ATR multiplier guiding take-profit management"
    )
    lookback: int | None = Field(None, description="ATR lookback window length")
    bar_minutes: int | None = Field(None, description="Bar size in minutes for ATR feed")
    stream_interval: int | None = Field(
        None, description="Streaming interval in seconds for ATR updates"
    )
    update_throttle: float | None = Field(
        None, description="Minimum seconds between ATR updates"
    )
    delta_threshold: float | None = Field(
        None, description="Minimum ATR delta required to refresh trailing stop"
    )

    def to_domain(self) -> AtrTrailingConfig:
        return AtrTrailingConfig(**self.model_dump())

    @classmethod
    def from_domain(
        cls, config: AtrTrailingConfig | Mapping[str, Any] | None
    ) -> "AtrTrailingConfigModel | None":
        if config is None:
            return None
        if isinstance(config, AtrTrailingConfig):
            data = asdict(config)
        elif isinstance(config, Mapping):
            data = dict(config)
        else:  # pragma: no cover - defensive
            return None
        return cls.model_validate(data)


class RiskRulePayload(BaseModel):
    id: str | None = None
    symbol: str | None = Field(None, description="Symbol this rule applies to; null for global rules")
    enabled: bool = True
    position_limit: PositionLimitModel | None = None
    loss_limit: LossLimitModel | None = None
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    trailing_stop: TrailingStopConfigModel | None = None
    stop_loss_price: float | None = Field(
        None, description="Absolute stop-loss price threshold if configured"
    )
    take_profit_price: float | None = Field(
        None, description="Absolute take-profit price threshold if configured"
    )
    max_loss_percent: float | None = Field(
        None, description="Maximum tolerated percentage loss expressed as 0-1"
    )
    max_time_span: int | None = Field(
        None, description="Maximum holding time in minutes before forced exit"
    )
    auto_trailing: bool = Field(
        False, description="Whether ATR-based trailing logic should be auto-managed"
    )
    atr_params: AtrTrailingConfigModel | None = Field(
        None, description="Optional ATR configuration blob for trailing rules"
    )
    atr_day_percentage: float | None = Field(
        None,
        description="Daily ATR percentage used to tighten exits dynamically",
    )
    session_decay: float | None = Field(
        None,
        description="Multiplier applied to session progress when shrinking targets",
    )
    rule_type: str = Field("fixed", description="Rule classification, e.g. fixed or trailing")
    notes: str | None = None
    min_adx: float | None = Field(
        None, description="Minimum ADX required before orders are permitted"
    )
    max_adx: float | None = Field(
        None, description="Maximum ADX tolerated before orders are blocked"
    )
    min_atr_ratio: float | None = Field(
        None, description="Lower bound for acceptable ATR to price ratio"
    )
    max_atr_ratio: float | None = Field(
        None, description="Upper bound for acceptable ATR to price ratio"
    )
    max_bullish_fractals: int | None = Field(
        None, description="Maximum bullish fractal count allowed for short bias"
    )
    max_bearish_fractals: int | None = Field(
        None, description="Maximum bearish fractal count allowed for long bias"
    )
    db_id: int | None = Field(
        None,
        description="Database-generated identifier for the persisted rule",
    )

    def to_domain(self) -> RiskRule:
        identifier = (
            self.id
            or (str(self.db_id) if self.db_id is not None else None)
            or (self.symbol or str(uuid4()))
        )
        db_identifier = self.db_id
        if db_identifier is None and identifier is not None:
            try:
                db_identifier = int(identifier)
            except (TypeError, ValueError):
                db_identifier = None
        return RiskRule(
            id=str(identifier),
            symbol=self.symbol,
            enabled=self.enabled,
            position_limit=self.position_limit.to_domain() if self.position_limit else None,
            loss_limit=self.loss_limit.to_domain() if self.loss_limit else None,
            stop_loss_offset=self.stop_loss_offset,
            take_profit_offset=self.take_profit_offset,
            stop_loss_price=self.stop_loss_price,
            take_profit_price=self.take_profit_price,
            max_loss_percent=self.max_loss_percent,
            max_time_span=self.max_time_span,
            trailing_stop=self.trailing_stop.to_domain() if self.trailing_stop else None,
            auto_trailing=self.auto_trailing,
            atr_params=self.atr_params.to_domain() if self.atr_params else None,
            atr_day_percentage=self.atr_day_percentage,
            session_decay=self.session_decay,
            rule_type=self.rule_type,
            notes=self.notes,
            min_adx=self.min_adx,
            max_adx=self.max_adx,
            min_atr_ratio=self.min_atr_ratio,
            max_atr_ratio=self.max_atr_ratio,
            max_bullish_fractals=self.max_bullish_fractals,
            max_bearish_fractals=self.max_bearish_fractals,
            db_id=db_identifier,
        )

    @classmethod
    def from_domain(cls, rule: RiskRule) -> "RiskRulePayload":
        return cls(
            id=rule.id,
            symbol=rule.symbol,
            enabled=rule.enabled,
            position_limit=PositionLimitModel.from_domain(rule.position_limit),
            loss_limit=LossLimitModel.from_domain(rule.loss_limit),
            stop_loss_offset=rule.stop_loss_offset,
            take_profit_offset=rule.take_profit_offset,
            trailing_stop=TrailingStopConfigModel.from_domain(rule.trailing_stop),
            stop_loss_price=rule.stop_loss_price,
            take_profit_price=rule.take_profit_price,
            max_loss_percent=rule.max_loss_percent,
            max_time_span=rule.max_time_span,
            auto_trailing=rule.auto_trailing,
            atr_params=AtrTrailingConfigModel.from_domain(rule.atr_params),
            atr_day_percentage=rule.atr_day_percentage,
            session_decay=rule.session_decay,
            rule_type=rule.rule_type,
            notes=rule.notes,
            min_adx=rule.min_adx,
            max_adx=rule.max_adx,
            min_atr_ratio=rule.min_atr_ratio,
            max_atr_ratio=rule.max_atr_ratio,
            max_bullish_fractals=rule.max_bullish_fractals,
            max_bearish_fractals=rule.max_bearish_fractals,
            db_id=rule.db_id,
        )


class RiskRuleResponse(BaseModel):
    rule: RiskRulePayload


class RiskRuleCreatePayload(RiskRulePayload):
    """Schema used when creating a new rule via the REST API."""


class ExitIntentPayload(BaseModel):
    symbol: str
    strategy_id: str | int | None = None
    correlation_id: str | None = None
    decision_trace_id: str | None = None
    action: str
    side: str | None = None
    quantity: float | None = None
    target_position: float | None = None
    reason: str | None = None
    metadata: Mapping[str, Any] | None = None


class ExitIntentRecord(BaseModel):
    id: str
    timestamp: str
    symbol: str | None = None
    strategy_id: str | int | None = None
    correlation_id: str | None = None
    decision_trace_id: str | None = None
    exec_plan_id: str | None = None
    action: str
    side: str | None = None
    quantity: float | None = None
    target_position: float | None = None
    reason: str | None = None
    metadata: Mapping[str, Any] = Field(default_factory=dict)
    simulation: Mapping[str, Any] | None = None
    order: Mapping[str, Any] | None = None


class ExitSettingsPayload(BaseModel):
    rule_id: str | None = None
    symbol: str
    enabled: bool = True
    position_limit: PositionLimitModel | None = None
    loss_limit: LossLimitModel | None = None
    max_time_span: int | None = None
    template_id: str | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    exit_mode: str | None = None
    atr_timeframe: str | None = None
    stop_loss_mode: str | None = None
    take_profit_mode: str | None = None
    trailing_enabled: bool | None = None
    trailing_offset: float | None = None
    break_even_enabled: bool | None = None
    break_even_trigger_r: float | None = None
    partial_take_profits: Sequence[Mapping[str, Any]] | None = None
    exit_cooldown_seconds: float | None = None
    strategy_signal_exit_enabled: bool | None = None
    dom_signal_exit_enabled: bool | None = None
    candle_signal_exit_enabled: bool | None = None
    reverse_signal_policy: str | None = None
    reverse_signal_min_hold_seconds: float | None = None
    reverse_signal_cooldown_seconds: float | None = None
    reverse_signal_confirm_ticks: int | None = None
    reverse_signal_max_triggers_per_window: int | None = None
    reverse_signal_window_seconds: float | None = None
    reverse_signal_min_favorable_pnl: float | None = None
    rule_type: str = "strategy_exit"
    notes: str | None = None


class ExitTemplatePayload(BaseModel):
    id: str | None = None
    name: str
    description: str | None = None
    enabled: bool = True
    exit_mode: str = "fixed_rr"
    atr_timeframe: str | None = "5m"
    stop_loss_mode: str = "fixed_price"
    take_profit_mode: str = "fixed_price"
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    trailing_enabled: bool | None = None
    trailing_offset: float | None = None
    break_even_enabled: bool | None = None
    break_even_trigger_r: float | None = None
    partial_take_profits: Sequence[Mapping[str, Any]] | None = None


class ExitTemplateRecord(BaseModel):
    id: str
    name: str
    description: str | None = None
    enabled: bool = True
    settings: Mapping[str, Any] = Field(default_factory=dict)


class ExitSymbolSummary(BaseModel):
    symbol: str
    settings: Mapping[str, Any]
    runtime: Mapping[str, Any]
    stats: Mapping[str, int]
    order_runner_exit_protection: Mapping[str, Any] = Field(
        default_factory=dict,
        alias="orderRunnerExitProtection",
    )


class ExitEngineSummaryResponse(BaseModel):
    items: Sequence[ExitSymbolSummary] = Field(default_factory=tuple)
    logs: Sequence[Mapping[str, Any]] = Field(default_factory=tuple)
    orders: Sequence[Mapping[str, Any]] = Field(default_factory=tuple)
    intents: Sequence[ExitIntentRecord] = Field(default_factory=tuple)
    timestamp: str | None = None

    id: str | None = Field(
        None,
        description="Optional identifier supplied by the client; generated when omitted",
    )

    def to_domain(self, *, id_factory: Callable[[], str] | None = None) -> RiskRule:
        """Convert the payload to a domain model, generating an id when absent."""

        generator = id_factory or (lambda: uuid4().hex)
        rule_id = self.id or generator()

        base_payload = RiskRulePayload.model_validate(
            {**self.model_dump(), "id": rule_id}
        )
        return base_payload.to_domain()


class OrderEvaluationPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    symbol: str
    side: OrderSide
    quantity: float
    adapter_id: str | None = Field(default=None, alias="adapterId")
    current_position: float | None = None
    account_equity: float | None = None
    entry_price: float | None = Field(default=None, alias="entryPrice")
    stop_price: float | None = Field(default=None, alias="stopPrice")
    risk_distance: float | None = Field(default=None, alias="riskDistance")
    reference_levels: Mapping[str, Any] | None = Field(default=None, alias="referenceLevels")
    metadata: Mapping[str, Any] | None = None
    atr: float | None = None
    local_symbol: str | None = Field(default=None, alias="localSymbol")
    contract_id: int | None = Field(default=None, alias="contractId")
    adx: float | None = None
    atr_ratio: float | None = None
    bullish_fractal_count: int | None = None
    bearish_fractal_count: int | None = None
    workflow_id: str | None = Field(default=None, alias="workflowId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    spec_hash: str | None = Field(default=None, alias="specHash")
    decision_trace_id: str | None = Field(default=None, alias="decisionTraceId")
    risk_management_spec: Mapping[str, Any] | None = Field(default=None, alias="riskManagementSpec")
    exit_engine_spec: Mapping[str, Any] | None = Field(default=None, alias="exitEngineSpec")
    source_package_key: str | None = Field(default=None, alias="sourcePackageKey")
    timestamp: str | None = None
    last_realized_loss_at: str | None = Field(default=None, alias="lastRealizedLossAt")

    def to_context(self, *, fallback_position: float | None = None) -> OrderEvaluationContext:
        current_position = self.current_position
        if current_position is None:
            current_position = fallback_position if fallback_position is not None else 0.0
        return OrderEvaluationContext(
            symbol=self.symbol,
            side=self.side,
            quantity=self.quantity,
            current_position=current_position,
            account_equity=self.account_equity,
            adx=self.adx,
            atr_ratio=self.atr_ratio,
            bullish_fractal_count=self.bullish_fractal_count,
            bearish_fractal_count=self.bearish_fractal_count,
        )


class PreEntryEvaluationPayload(BaseModel):
    signal_id: str | None = Field(default=None, alias="signalId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    symbol: str | None = None
    side: str | None = None
    intended_qty: float | None = Field(default=None, alias="intendedQty")
    entry_style: str | None = Field(default=None, alias="entryStyle")
    timestamp: str | None = None
    decision: Mapping[str, Any] | None = None
    signal_context: Mapping[str, Any] | None = Field(default=None, alias="signalContext")
    features: Mapping[str, Any] | None = None
    trend_features: Mapping[str, Any] | None = Field(default=None, alias="trendFeatures")
    market: Mapping[str, Any] | None = None
    execution: Mapping[str, Any] | None = None
    context: Mapping[str, Any] | None = None
    account: Mapping[str, Any] | None = None
    config: Mapping[str, Any] | None = None


class PreEntryEvaluationResponse(BaseModel):
    signal_id: str | None = Field(default=None, alias="signalId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    symbol: str | None = None
    decision: str
    direction: str
    score: float
    confidence: float
    effective_qty: float = Field(alias="effectiveQty")
    actions: Mapping[str, Any] = Field(default_factory=dict)
    reasons: Sequence[str] = Field(default_factory=tuple)
    diagnostics: Mapping[str, Any] = Field(default_factory=dict)
    scores: Mapping[str, float] = Field(default_factory=dict)
    rule_results: Mapping[str, str] = Field(default_factory=dict, alias="ruleResults")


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
    id: str
    symbol: str
    message: str
    level: RiskEventLevel
    created_at: datetime
    metrics: Mapping[str, Any] | None = None
    actions: Sequence[RiskActionModel] = ()

    @classmethod
    def from_domain(cls, event: RiskEvent) -> "RiskEventModel":
        return cls(
            id=event.rule_id,
            symbol=event.symbol,
            message=event.message,
            level=event.level,
            created_at=event.created_at,
            metrics=dict(event.metrics or {}),
            actions=[RiskActionModel.from_domain(action) for action in event.actions],
        )


class RiskScoreFactorModel(BaseModel):
    name: str
    score: float = Field(..., ge=0.0, le=1.0)
    detail: Mapping[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_runtime(cls, factor: RuntimeScoreFactor) -> "RiskScoreFactorModel":
        return cls(name=factor.name, score=factor.score, detail=factor.detail)


class RiskScoreEnvelope(BaseModel):
    scope: str
    score: float = Field(..., ge=0.0, le=1.0)
    symbol: str | None = None
    reason: str | None = None
    factors: Sequence[RiskScoreFactorModel] = ()


class ExitSignalModel(BaseModel):
    exit_id: str = Field(alias="exitId")
    symbol: str
    action: str
    scope: str
    reason_code: str = Field(alias="reasonCode")
    reason: str | None = None
    target_quantity: float | None = Field(default=None, alias="targetQuantity")

    @classmethod
    def from_event(cls, event: RiskEvent) -> "ExitSignalModel | None":
        if not event.actions:
            return None
        action = event.actions[0]
        if action.action not in {RiskActionType.CLOSE_POSITION, RiskActionType.REDUCE_POSITION}:
            return None
        return cls(
            exitId=event.id,
            symbol=event.symbol,
            action="close" if action.action == RiskActionType.CLOSE_POSITION else "reduce",
            scope=_infer_scope(event.rule_id),
            reasonCode=(event.rule_id or "risk_exit").replace(":", "_"),
            reason=event.message,
            targetQuantity=action.quantity,
        )


class RiskSpecRuleSummary(BaseModel):
    rule_id: str = Field(alias="ruleId")
    scope: str
    symbol: str | None = None
    enabled: bool = True
    rule_type: str = Field(alias="ruleType")
    config: Mapping[str, Any] = Field(default_factory=dict)
    notes: str | None = None


class RiskSpecSummaryResponse(BaseModel):
    spec_version: str = Field(default="risk-spec/v0", alias="specVersion")
    generated_at: str = Field(alias="generatedAt")
    symbol: str | None = None
    strategy_rules: Sequence[RiskSpecRuleSummary] = Field(default_factory=tuple, alias="strategyRules")
    asset_rules: Sequence[RiskSpecRuleSummary] = Field(default_factory=tuple, alias="assetRules")
    global_rules: Sequence[RiskSpecRuleSummary] = Field(default_factory=tuple, alias="globalRules")
    exit_templates: Sequence[RiskSpecRuleSummary] = Field(default_factory=tuple, alias="exitTemplates")
    global_settings: Mapping[str, Any] = Field(default_factory=dict, alias="globalSettings")
    global_status: Mapping[str, Any] = Field(default_factory=dict, alias="globalStatus")
    halt_diagnostics: Mapping[str, Any] = Field(default_factory=dict, alias="haltDiagnostics")
    simulation_settings: Mapping[str, Any] = Field(default_factory=dict, alias="simulationSettings")


def _infer_scope(rule_id: str | None) -> str:
    token = str(rule_id or "").strip().lower()
    if token.startswith("global_") or token.startswith("global:"):
        return "global"
    if token.startswith("target:") or token.startswith("strategy:"):
        return "strategy"
    return "asset"


def _build_score_factors(events: Sequence[RiskEvent]) -> list[RiskScoreFactorModel]:
    factors: list[RiskScoreFactorModel] = []
    for event in events:
        score = _LEVEL_SCORE.get(event.level, 0.5)
        factors.append(
            RiskScoreFactorModel(
                name=event.rule_id,
                score=score,
                detail={
                    "message": event.message,
                    "level": event.level.value,
                    "actions": [action.action.value for action in event.actions],
                },
            )
        )
    return factors


def _derive_risk_score(
    *,
    symbol: str | None,
    events: Sequence[RiskEvent],
    permitted: bool | None = None,
    reason: str | None = None,
) -> RiskScoreEnvelope:
    if not events:
        return RiskScoreEnvelope(
            scope="asset",
            symbol=symbol,
            score=0.0,
            reason=reason,
            factors=(),
        )
    factors = _build_score_factors(events)
    score = max((factor.score for factor in factors), default=0.0)
    if permitted is False:
        score = max(score, 0.8)
    scope = _infer_scope(events[0].rule_id)
    return RiskScoreEnvelope(
        scope=scope,
        symbol=symbol or events[0].symbol,
        score=min(1.0, max(0.0, score)),
        reason=reason or events[0].message,
        factors=factors,
    )


class OrderEvaluationResponse(BaseModel):
    permitted: bool
    reason: str | None = None
    events: Sequence[RiskEventModel] = ()
    risk_score: RiskScoreEnvelope | None = None

    @classmethod
    def from_decision(cls, decision: RiskDecision) -> "OrderEvaluationResponse":
        events = tuple(decision.events)
        return cls(
            permitted=decision.permitted,
            reason=decision.reason,
            events=[RiskEventModel.from_domain(event) for event in events],
            risk_score=_derive_risk_score(
                symbol=events[0].symbol if events else None,
                events=events,
                permitted=decision.permitted,
                reason=decision.reason,
            ),
        )


class PositionEvaluationPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    symbol: str
    quantity: float
    avg_cost: float
    account: str | None = None
    market_price: float | None = None
    market_open: float | None = None
    market_volume: float | None = None
    market_average_volume: float | None = None
    market_high: float | None = None
    market_low: float | None = None
    market_timestamp: datetime | None = Field(default=None, alias="marketTimestamp")
    market_bar_start: datetime | None = Field(default=None, alias="marketBarStart")
    market_bar_end: datetime | None = Field(default=None, alias="marketBarEnd")
    market_timeframe: str | None = Field(default=None, alias="marketTimeframe")
    is_bar_close: bool = Field(default=False, alias="isBarClose")
    confirmed_timeframes: tuple[str, ...] = Field(
        default_factory=tuple, alias="confirmedTimeframes"
    )
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    account_equity: float | None = None
    adx: float | None = None
    atr_ratio: float | None = None
    bullish_fractal_count: int | None = None
    bearish_fractal_count: int | None = None
    daily_atr: float | None = None
    session_progress: float | None = None
    local_symbol: str | None = None
    contract_id: int | None = None
    position_opened_at: datetime | None = Field(default=None, alias="positionOpenedAt")

    def to_context(
        self,
        *,
        fallback_price: float | None = None,
        fallback_unrealized: float | None = None,
    ) -> PositionRiskContext:
        market_price = self.market_price
        if market_price is None:
            market_price = fallback_price
        unrealized = self.unrealized_pnl
        if unrealized is None:
            unrealized = fallback_unrealized
        return PositionRiskContext(
            symbol=self.symbol,
            quantity=self.quantity,
            avg_cost=self.avg_cost,
            market_price=market_price,
            market_open=self.market_open,
            market_volume=self.market_volume,
            market_average_volume=self.market_average_volume,
            market_high=self.market_high,
            market_low=self.market_low,
            market_timestamp=self.market_timestamp,
            market_bar_start=self.market_bar_start,
            market_bar_end=self.market_bar_end,
            market_timeframe=self.market_timeframe,
            is_bar_close=self.is_bar_close,
            confirmed_timeframes=self.confirmed_timeframes,
            unrealized_pnl=unrealized,
            realized_pnl=self.realized_pnl,
            account_equity=self.account_equity,
            account=self.account,
            local_symbol=self.local_symbol,
            contract_id=self.contract_id,
            adx=self.adx,
            atr_ratio=self.atr_ratio,
            bullish_fractal_count=self.bullish_fractal_count,
            bearish_fractal_count=self.bearish_fractal_count,
            daily_atr=self.daily_atr,
            session_progress=self.session_progress,
            position_opened_at=self.position_opened_at,
        )


class PositionEvaluationResponse(BaseModel):
    events: Sequence[RiskEventModel] = ()
    risk_scores: Sequence[RiskScoreEnvelope] = Field(default_factory=tuple, alias="riskScores")
    exit_signals: Sequence[ExitSignalModel] = Field(default_factory=tuple, alias="exitSignals")

    @classmethod
    def from_events(cls, events: Sequence[RiskEvent]) -> "PositionEvaluationResponse":
        event_models = [RiskEventModel.from_domain(event) for event in events]
        risk_scores = [
            _derive_risk_score(symbol=event.symbol, events=(event,), reason=event.message)
            for event in events
        ]
        exit_signals = [
            signal
            for signal in (ExitSignalModel.from_event(event) for event in events)
            if signal is not None
        ]
        return cls(events=event_models, riskScores=risk_scores, exitSignals=exit_signals)


class RiskPerformanceSummary(BaseModel):
    total_events: int
    events_by_level: Mapping[str, int]
    actions: Mapping[str, int]
    last_event_at: datetime | None = None
    tracked_metrics: Mapping[str, float]
    rules: Mapping[str, Any]
    service_health: Mapping[str, int] | None = None

    @classmethod
    def from_snapshot(cls, data: Mapping[str, Any]) -> "RiskPerformanceSummary":
        return cls.model_validate(data)
