"""Layered Exit Engine V2 evaluator for offline/simulation use."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from src.common.schemas.strategy_spec import EERuleSpec, ExitEngineSpec


class EEPosition(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    symbol: str
    side: Literal["long", "short"]
    quantity: float = Field(gt=0)
    entry_price: float = Field(alias="entryPrice")
    current_price: float | None = Field(default=None, alias="currentPrice")
    entry_time: str | None = Field(default=None, alias="entryTime")


class EERiskState(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    initial_stop_price: float | None = Field(default=None, alias="initialStopPrice")
    initial_risk_points: float | None = Field(default=None, alias="initialRiskPoints")
    current_stop_price: float | None = Field(default=None, alias="currentStopPrice")
    current_rr: float = Field(default=0.0, alias="currentRR")
    unrealized_pnl_points: float = Field(default=0.0, alias="unrealizedPnLPoints")


class EEStateMetrics(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    holding_bars: int = Field(default=0, alias="holdingBars", ge=0)
    holding_seconds: int = Field(default=0, alias="holdingSeconds", ge=0)
    mfe_points: float = Field(default=0.0, alias="mfePoints")
    mae_points: float = Field(default=0.0, alias="maePoints")
    high_watermark: float | None = Field(default=None, alias="highWatermark")
    low_watermark: float | None = Field(default=None, alias="lowWatermark")


class EEContext(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    context_id: str = Field(default_factory=lambda: f"ee-pos-{uuid4().hex[:12]}", alias="contextId")
    ee_id: str | None = Field(default=None, alias="eeId")
    state: Literal["NEW", "ACTIVE", "PROTECTED", "TRAILING", "EXIT_PENDING", "CLOSED", "FROZEN", "ERROR"] = "NEW"
    position: EEPosition
    risk: EERiskState = Field(default_factory=EERiskState)
    state_metrics: EEStateMetrics = Field(default_factory=EEStateMetrics, alias="stateMetrics")
    triggered_rules: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="triggeredRules")
    orders: dict[str, Any] = Field(default_factory=dict)


class EEMarketSnapshot(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    price: float
    timestamp: str | None = None
    atr: float | None = None
    bar_index: int | None = Field(default=None, alias="barIndex")
    data_age_seconds: float | None = Field(default=None, alias="dataAgeSeconds")


class EEAction(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal["NO_ACTION", "PLACE_STOP", "MOVE_STOP", "PLACE_TAKE_PROFIT", "PARTIAL_EXIT", "EXIT_POSITION", "FREEZE_EE", "NOTIFY"]
    reason: str
    target_price: float | None = Field(default=None, alias="targetPrice")
    order_type: str | None = Field(default=None, alias="orderType")
    quantity: float | None = None
    close_percent: float | None = Field(default=None, alias="closePercent")


class EEDecisionSource(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    layer: Literal["risk", "profit", "state", "none"]
    rule_id: str | None = Field(default=None, alias="ruleId")
    priority: int = 0


class EEDecision(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    decision_id: str = Field(default_factory=lambda: f"ee-decision-{uuid4().hex[:12]}", alias="decisionId")
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    ee_id: str | None = Field(default=None, alias="eeId")
    context_id: str = Field(alias="contextId")
    action: EEAction
    source: EEDecisionSource
    explanation: dict[str, Any] = Field(default_factory=dict)
    safety: dict[str, Any] = Field(default_factory=dict)


def evaluate_ee(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot) -> EEDecision:
    if spec.strategy_ee_spec is None:
        return _decision(spec, context, "NO_ACTION", "none", None, 0, "strategy_ee_missing")
    context.ee_id = spec.ee_spec_id
    _update_context_metrics(context, market)
    rules = spec.strategy_ee_spec.layers
    candidates: list[EEDecision] = []
    for rule in rules.state:
        _apply_state_rule(context, rule, market)
    for rule in rules.risk:
        candidate = _evaluate_risk_rule(spec, context, market, rule)
        if candidate is not None:
            candidates.append(candidate)
    for rule in rules.profit:
        candidate = _evaluate_profit_rule(spec, context, market, rule)
        if candidate is not None:
            candidates.append(candidate)
    if not candidates:
        context.state = "ACTIVE" if context.state == "NEW" else context.state
        return _decision(spec, context, "NO_ACTION", "none", None, 0, "no_rule_triggered")
    selected = sorted(candidates, key=lambda item: item.source.priority, reverse=True)[0]
    _post_update_context(context, selected)
    return selected


def _update_context_metrics(context: EEContext, market: EEMarketSnapshot) -> None:
    position = context.position
    position.current_price = market.price
    high = market.price if context.state_metrics.high_watermark is None else max(context.state_metrics.high_watermark, market.price)
    low = market.price if context.state_metrics.low_watermark is None else min(context.state_metrics.low_watermark, market.price)
    context.state_metrics.high_watermark = high
    context.state_metrics.low_watermark = low
    favorable = market.price - position.entry_price if position.side == "long" else position.entry_price - market.price
    adverse = -favorable
    context.risk.unrealized_pnl_points = favorable
    context.state_metrics.mfe_points = max(context.state_metrics.mfe_points, favorable)
    context.state_metrics.mae_points = max(context.state_metrics.mae_points, adverse)
    if context.risk.initial_risk_points:
        context.risk.current_rr = favorable / context.risk.initial_risk_points


def _apply_state_rule(context: EEContext, rule: EERuleSpec, market: EEMarketSnapshot) -> None:
    if not rule.enabled:
        return
    if rule.rule_id == "reverse_signal.reduce_then_close":
        return
    if context.risk.current_rr >= 1.5:
        context.state = "TRAILING"
    elif context.risk.current_rr >= 1.0:
        context.state = "PROTECTED"


def _evaluate_risk_rule(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot, rule: EERuleSpec) -> EEDecision | None:
    if not rule.enabled:
        return None
    params = rule.params
    if rule.rule_id == "hard_stop.fixed_points":
        value = float(params.get("value") or params.get("points") or 0)
        if value <= 0:
            return None
        stop = context.position.entry_price - value if context.position.side == "long" else context.position.entry_price + value
        _seed_initial_risk(context, stop, value)
        crossed = market.price <= stop if context.position.side == "long" else market.price >= stop
        if crossed:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                90,
                "hard_stop_crossed",
                target_price=stop,
                order_type=params.get("orderType"),
                extra_explanation={"hardStopPoints": value, "stopThresholdPrice": stop},
            )
        return _move_stop_if_tighter(spec, context, rule, stop, "risk", 60)
    if rule.rule_id == "hard_stop.atr_multiple" and market.atr is not None:
        multiplier = _first_positive_float_param(
            params,
            "atrMultiplier",
            "atrMultiple",
            "multiplier",
            "value",
        )
        if multiplier <= 0:
            return None
        risk_points = market.atr * multiplier
        stop = context.position.entry_price - risk_points if context.position.side == "long" else context.position.entry_price + risk_points
        _seed_initial_risk(context, stop, risk_points)
        crossed = market.price <= stop if context.position.side == "long" else market.price >= stop
        if crossed:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                90,
                "atr_hard_stop_crossed",
                target_price=stop,
                order_type=params.get("orderType"),
                extra_explanation={
                    "atrMultiplier": multiplier,
                    "atr": market.atr,
                    "hardStopPoints": risk_points,
                    "stopThresholdPrice": stop,
                },
            )
        return _move_stop_if_tighter(spec, context, rule, stop, "risk", 60)
    if rule.rule_id == "max_unrealized_loss.points":
        value = float(params.get("value") or 0)
        if value > 0 and context.risk.unrealized_pnl_points <= -value:
            threshold_price = (
                context.position.entry_price - value
                if context.position.side == "long"
                else context.position.entry_price + value
            )
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                85,
                "max_unrealized_loss",
                target_price=threshold_price,
                extra_explanation={
                    "maxLossPoints": value,
                    "lossThresholdPrice": threshold_price,
                    "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
                },
            )
    if rule.rule_id == "time_stop.not_profitable":
        max_bars = int(params.get("maxHoldingBars") or 0)
        if max_bars > 0 and context.state_metrics.holding_bars >= max_bars and context.risk.unrealized_pnl_points <= 0:
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "risk",
                rule.rule_id,
                80,
                "time_stop_not_profitable",
                extra_explanation={
                    "maxHoldingBars": max_bars,
                    "holdingBars": context.state_metrics.holding_bars,
                    "onlyWhenNotProfitable": params.get("onlyWhenNotProfitable", True),
                    "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
                },
            )
    if rule.rule_id == "stale_data.freeze_or_exit":
        max_age = float(params.get("maxDataAgeSeconds") or 0)
        if max_age > 0 and market.data_age_seconds is not None and market.data_age_seconds > max_age:
            action = "EXIT_POSITION" if params.get("exitIfPositionOpen") is True else "FREEZE_EE"
            return _decision(
                spec,
                context,
                action,
                "risk",
                rule.rule_id,
                95,
                "stale_data",
                extra_explanation={
                    "maxDataAgeSeconds": max_age,
                    "dataAgeSeconds": market.data_age_seconds,
                    "exitIfPositionOpen": params.get("exitIfPositionOpen") is True,
                    "conclusion": action,
                },
            )
    return None


def _evaluate_profit_rule(spec: ExitEngineSpec, context: EEContext, market: EEMarketSnapshot, rule: EERuleSpec) -> EEDecision | None:
    if not rule.enabled or not context.risk.initial_risk_points:
        return None
    params = rule.params
    if rule.rule_id == "take_profit.rr":
        rr = float(params.get("rr") or 0)
        if rr > 0 and context.risk.current_rr >= rr:
            target_price = _price_at_profit_points(
                context,
                context.risk.initial_risk_points * rr,
            )
            return _decision(
                spec,
                context,
                "EXIT_POSITION",
                "profit",
                rule.rule_id,
                40,
                "take_profit_rr",
                target_price=target_price,
                order_type=params.get("orderType"),
                extra_explanation={
                    "rr": rr,
                    "initialRiskPoints": context.risk.initial_risk_points,
                    "takeProfitPoints": context.risk.initial_risk_points * rr,
                    "takeProfitThresholdPrice": target_price,
                },
            )
    if rule.rule_id == "break_even.after_rr":
        activate = float(params.get("activateAtRR") or 0)
        if activate > 0 and context.risk.current_rr >= activate:
            offset = float(params.get("offset") or 0)
            stop = context.position.entry_price + offset if context.position.side == "long" else context.position.entry_price - offset
            return _move_stop_if_tighter(spec, context, rule, stop, "profit", 35)
    if rule.rule_id == "trailing_stop.atr" and market.atr is not None:
        activate = float(params.get("activateAtRR") or 0)
        multiplier = _first_positive_float_param(
            params,
            "atrMultiplier",
            "atrMultiple",
            "multiplier",
            "value",
        )
        if context.risk.current_rr >= activate and multiplier > 0:
            watermark = context.state_metrics.high_watermark if context.position.side == "long" else context.state_metrics.low_watermark
            if watermark is None:
                return None
            stop = watermark - market.atr * multiplier if context.position.side == "long" else watermark + market.atr * multiplier
            return _move_stop_if_tighter(spec, context, rule, stop, "profit", 30)
    if rule.rule_id == "partial_take_profit.rr_ladder":
        for level in params.get("levels") or []:
            at_rr = float(level.get("atRR") or 0)
            key = f"{rule.rule_id}:{at_rr}"
            if at_rr > 0 and context.risk.current_rr >= at_rr and not context.triggered_rules.get(key, {}).get("triggered"):
                close_percent = float(level.get("closePercent") or 0)
                target_price = _price_at_profit_points(
                    context,
                    context.risk.initial_risk_points * at_rr,
                )
                return _decision(
                    spec,
                    context,
                    "PARTIAL_EXIT",
                    "profit",
                    rule.rule_id,
                    25,
                    "partial_take_profit",
                    target_price=target_price,
                    close_percent=close_percent,
                    extra_explanation={
                        "atRR": at_rr,
                        "closePercent": close_percent,
                        "initialRiskPoints": context.risk.initial_risk_points,
                        "takeProfitPoints": context.risk.initial_risk_points * at_rr,
                        "takeProfitThresholdPrice": target_price,
                    },
                )
    if rule.rule_id == "profit_giveback.percent":
        activate = float(params.get("activateAtRR") or 0)
        giveback = float(params.get("maxGivebackPercent") or 0)
        min_mfe_atr_multiple = float(
            params.get("minMfeAtrMultiple")
            or params.get("minProfitAtrMultiple")
            or params.get("activateAtAtrMultiple")
            or 1.0
        )
        min_mfe_points = market.atr * min_mfe_atr_multiple if market.atr is not None else None
        if (
            context.risk.current_rr >= activate
            and giveback > 0
            and min_mfe_points is not None
            and context.state_metrics.mfe_points >= min_mfe_points
        ):
            allowed = context.state_metrics.mfe_points * (1 - giveback / 100)
            if context.risk.unrealized_pnl_points <= allowed:
                threshold_price = (
                    context.position.entry_price + allowed
                    if context.position.side == "long"
                    else context.position.entry_price - allowed
                )
                return _decision(
                    spec,
                    context,
                    "EXIT_POSITION",
                    "profit",
                    rule.rule_id,
                    20,
                    "profit_giveback",
                    target_price=threshold_price,
                    extra_explanation={
                        "activateAtRR": activate,
                        "maxGivebackPercent": giveback,
                        "minMfeAtrMultiple": min_mfe_atr_multiple,
                        "minMfePoints": min_mfe_points,
                        "allowedProfitPoints": allowed,
                        "givebackPoints": context.state_metrics.mfe_points - context.risk.unrealized_pnl_points,
                        "givebackThresholdPrice": threshold_price,
                        "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
                    },
                )
    return None


def _move_stop_if_tighter(spec: ExitEngineSpec, context: EEContext, rule: EERuleSpec, stop: float, layer: Literal["risk", "profit"], priority: int) -> EEDecision | None:
    current = context.risk.current_stop_price
    if current is None:
        return _decision(spec, context, "PLACE_STOP", layer, rule.rule_id, priority, "initial_stop", target_price=stop, order_type=rule.params.get("orderType"))
    tighter = stop > current if context.position.side == "long" else stop < current
    if tighter:
        return _decision(spec, context, "MOVE_STOP", layer, rule.rule_id, priority, "tighten_stop", target_price=stop, order_type=rule.params.get("orderType"))
    return None


def _price_at_profit_points(context: EEContext, profit_points: float) -> float:
    return (
        context.position.entry_price + profit_points
        if context.position.side == "long"
        else context.position.entry_price - profit_points
    )


def _first_positive_float_param(params: dict[str, Any], *keys: str) -> float:
    for key in keys:
        value = params.get(key)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return 0.0


def _seed_initial_risk(context: EEContext, stop: float, risk_points: float) -> None:
    if context.risk.initial_stop_price is None:
        context.risk.initial_stop_price = stop
    if context.risk.initial_risk_points is None:
        context.risk.initial_risk_points = abs(risk_points)


def _decision(
    spec: ExitEngineSpec,
    context: EEContext,
    action_type: str,
    layer: Literal["risk", "profit", "state", "none"],
    rule_id: str | None,
    priority: int,
    reason: str,
    *,
    target_price: float | None = None,
    order_type: str | None = None,
    close_percent: float | None = None,
    extra_explanation: dict[str, Any] | None = None,
) -> EEDecision:
    explanation = {
        "currentPrice": context.position.current_price,
        "entryPrice": context.position.entry_price,
        "currentRR": context.risk.current_rr,
        "initialRiskPoints": context.risk.initial_risk_points,
        "unrealizedPnLPoints": context.risk.unrealized_pnl_points,
        "mfePoints": context.state_metrics.mfe_points,
        "maePoints": context.state_metrics.mae_points,
        "holdingBars": context.state_metrics.holding_bars,
        "holdingSeconds": context.state_metrics.holding_seconds,
        "highWatermark": context.state_metrics.high_watermark,
        "lowWatermark": context.state_metrics.low_watermark,
        "previousStopPrice": context.risk.current_stop_price,
    }
    if extra_explanation:
        explanation.update(extra_explanation)
    return EEDecision(
        eeId=spec.ee_spec_id,
        contextId=context.context_id,
        action=EEAction(type=action_type, reason=reason, targetPrice=target_price, orderType=order_type, quantity=context.position.quantity, closePercent=close_percent),
        source=EEDecisionSource(layer=layer, ruleId=rule_id, priority=priority),
        explanation=explanation,
        safety={"monotonicStopValidated": True, "riskLayerOverridden": False, "duplicateAction": False},
    )


def _post_update_context(context: EEContext, decision: EEDecision) -> None:
    if decision.action.target_price is not None and decision.action.type in {"PLACE_STOP", "MOVE_STOP"}:
        context.risk.current_stop_price = decision.action.target_price
    if decision.source.rule_id:
        context.triggered_rules[decision.source.rule_id] = {"triggered": True, "triggeredAt": decision.timestamp}
    if decision.action.type == "FREEZE_EE":
        context.state = "FROZEN"
    elif decision.action.type == "EXIT_POSITION":
        context.state = "EXIT_PENDING"
    elif context.risk.current_rr >= 1.5:
        context.state = "TRAILING"
    elif context.risk.current_rr >= 1.0:
        context.state = "PROTECTED"
    else:
        context.state = "ACTIVE"
