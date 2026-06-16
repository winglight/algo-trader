"""Runtime registry and evaluators for Strategy Spec Risk/EE payloads."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from src.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, EEStateMetrics, ee_signal_context_from_action, evaluate_ee
from src.common.orders import OrderSide
from src.common.schemas.strategy_spec import ExitEngineSpec, RiskManagementSpec
from src.risk.engine import RiskDecision
from src.risk.models import RiskAction, RiskActionType, RiskEvent, RiskEventLevel


@dataclass(slots=True)
class SpecRuntimeRecord:
    workflow_id: str
    strategy_id: str
    spec_hash: str
    risk_management_spec: RiskManagementSpec | None = None
    exit_engine_spec: ExitEngineSpec | None = None
    activated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    source_package_key: str | None = None
    status: str = "running"
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.workflow_id, self.strategy_id, self.spec_hash)


class SpecRiskRuntimeRegistry:
    """In-memory Strategy Spec runtime registry owned by the Risk service."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str, str], SpecRuntimeRecord] = {}

    def register(self, record: SpecRuntimeRecord) -> None:
        deployment_id = _normalize_token(
            record.metadata.get("deploymentId") or record.metadata.get("deployment_id")
        )
        if deployment_id:
            stale_keys = [
                key
                for key, existing in self._records.items()
                if _normalize_token(
                    existing.metadata.get("deploymentId")
                    or existing.metadata.get("deployment_id")
                )
                == deployment_id
                and key != record.key
            ]
            for key in stale_keys:
                self._records.pop(key, None)
        self._records[record.key] = record

    def unregister(
        self,
        *,
        workflow_id: str,
        strategy_id: str,
        spec_hash: str,
    ) -> SpecRuntimeRecord | None:
        return self._records.pop((workflow_id, strategy_id, spec_hash), None)

    def resolve(
        self,
        *,
        workflow_id: str | None,
        strategy_id: str | None,
        spec_hash: str | None,
    ) -> SpecRuntimeRecord | None:
        if not workflow_id or not strategy_id or not spec_hash:
            return None
        return self._records.get((workflow_id, strategy_id, spec_hash))

    def records(self) -> tuple[SpecRuntimeRecord, ...]:
        return tuple(self._records.values())

    def records_for_symbol(self, symbol: str) -> tuple[SpecRuntimeRecord, ...]:
        normalized = _normalize_token(symbol).upper()
        if not normalized:
            return tuple()
        return tuple(
            record
            for record in self._records.values()
            if _record_has_strategy_ee(record)
            and _record_symbol(record).upper() == normalized
        )

    def resolve_by_strategy_identity(
        self,
        *,
        symbol: str,
        identities: Sequence[str],
    ) -> SpecRuntimeRecord | None:
        normalized_symbol = _normalize_token(symbol).upper()
        identity_set = {
            _normalize_token(identity).lower()
            for identity in identities
            if _normalize_token(identity)
        }
        if not normalized_symbol or not identity_set:
            return None
        matches: list[SpecRuntimeRecord] = []
        for record in self.records_for_symbol(normalized_symbol):
            candidates = {
                _normalize_token(record.strategy_id).lower(),
                _normalize_token(record.metadata.get("metricsOwnerId")).lower(),
                _normalize_token(record.metadata.get("metrics_owner_id")).lower(),
                _normalize_token(record.metadata.get("deploymentId")).lower(),
                _normalize_token(record.metadata.get("deployment_id")).lower(),
            }
            deployment_id = _normalize_token(record.metadata.get("deploymentId"))
            if deployment_id:
                candidates.add(f"spec-deployment:{deployment_id}".lower())
            if identity_set.intersection(candidate for candidate in candidates if candidate):
                matches.append(record)
        if not matches:
            return None
        return max(matches, key=_record_activated_at_sort_key)


def _normalize_token(value: Any) -> str:
    return str(value or "").strip()


def _record_activated_at_sort_key(record: SpecRuntimeRecord) -> datetime:
    token = _normalize_token(record.activated_at)
    if not token:
        return datetime.min.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _record_symbol(record: SpecRuntimeRecord) -> str:
    metadata = record.metadata if isinstance(record.metadata, Mapping) else {}
    return _normalize_token(
        metadata.get("symbolOverride")
        or metadata.get("symbol_override")
        or metadata.get("symbol")
    )


def _record_has_strategy_ee(record: SpecRuntimeRecord) -> bool:
    ee_spec = record.exit_engine_spec
    if ee_spec is None or not ee_spec.enabled:
        return False
    return ee_spec.strategy_ee_spec is not None


class SpecEEStateStore:
    """In-memory EE state store scoped to a local Risk service runtime."""

    def __init__(self) -> None:
        self._states: dict[tuple[str, str, str, str], EEContext] = {}

    @staticmethod
    def _position_side(quantity: float, side: str | None) -> str:
        position_side = side or ("long" if quantity >= 0 else "short")
        return "long" if str(position_side).lower() != "short" else "short"

    @staticmethod
    def _same_position(
        existing: EEContext,
        *,
        quantity: float,
        avg_cost: float,
        side: str,
    ) -> bool:
        return (
            existing.position.side == side
            and abs(existing.position.quantity - abs(float(quantity))) <= 1e-9
            and abs(existing.position.entry_price - float(avg_cost)) <= 1e-9
        )

    @staticmethod
    def _build_context(
        *,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str,
    ) -> EEContext:
        return EEContext(
            position=EEPosition(
                symbol=symbol,
                side=side,
                quantity=abs(float(quantity)),
                entryPrice=float(avg_cost),
            )
        )

    @staticmethod
    def _position_identity_key(
        *,
        symbol: str,
        local_symbol: str | None,
        contract_id: int | None,
    ) -> str:
        if contract_id is not None:
            return f"CONID:{int(contract_id)}"
        normalized_local = str(local_symbol or "").strip().upper()
        if normalized_local:
            return f"LOCAL:{normalized_local}"
        return symbol.upper()

    def _state_key(
        self,
        *,
        record: SpecRuntimeRecord,
        symbol: str,
        local_symbol: str | None,
        contract_id: int | None,
    ) -> tuple[str, str, str, str]:
        return (
            record.workflow_id,
            record.strategy_id,
            record.spec_hash,
            self._position_identity_key(
                symbol=symbol,
                local_symbol=local_symbol,
                contract_id=contract_id,
            ),
        )

    def get_or_create(
        self,
        *,
        record: SpecRuntimeRecord,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str | None,
        local_symbol: str | None = None,
        contract_id: int | None = None,
    ) -> EEContext:
        key = self._state_key(
            record=record,
            symbol=symbol,
            local_symbol=local_symbol,
            contract_id=contract_id,
        )
        position_side = self._position_side(quantity, side)
        existing = self._states.get(key)
        if existing is not None and self._same_position(
            existing,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
        ):
            return existing
        context = self._build_context(
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
        )
        self._states[key] = context
        return context

    def replace(
        self,
        *,
        record: SpecRuntimeRecord,
        symbol: str,
        quantity: float,
        avg_cost: float,
        side: str | None,
        local_symbol: str | None = None,
        contract_id: int | None = None,
    ) -> EEContext:
        position_side = self._position_side(quantity, side)
        context = self._build_context(
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=position_side,
        )
        self._states[
            self._state_key(
                record=record,
                symbol=symbol,
                local_symbol=local_symbol,
                contract_id=contract_id,
            )
        ] = context
        return context


def build_spec_runtime_record(payload: Mapping[str, Any]) -> SpecRuntimeRecord:
    risk_payload = payload.get("riskManagementSpec")
    ee_payload = payload.get("exitEngineSpec")
    return SpecRuntimeRecord(
        workflow_id=str(payload.get("workflowId") or "").strip(),
        strategy_id=str(payload.get("strategyId") or "").strip(),
        spec_hash=str(payload.get("specHash") or "").strip(),
        risk_management_spec=RiskManagementSpec.model_validate(risk_payload)
        if isinstance(risk_payload, Mapping)
        else None,
        exit_engine_spec=ExitEngineSpec.model_validate(ee_payload)
        if isinstance(ee_payload, Mapping)
        else None,
        activated_at=str(payload.get("activatedAt") or datetime.now(timezone.utc).isoformat()),
        source_package_key=str(payload.get("sourcePackageKey") or "").strip() or None,
        status=str(payload.get("status") or "running").strip() or "running",
        metadata=dict(payload.get("metadata") or {}) if isinstance(payload.get("metadata"), Mapping) else {},
    )


def evaluate_order_v2(
    *,
    record: SpecRuntimeRecord,
    symbol: str,
    side: OrderSide,
    quantity: float,
    decision_trace_id: str | None,
    entry_price: float | None = None,
    stop_price: float | None = None,
    atr: float | None = None,
    legacy_events: Sequence[RiskEvent] = (),
) -> RiskDecision:
    spec = record.risk_management_spec
    legacy_blocking_events = tuple(
        event
        for event in legacy_events
        if any(action.action is RiskActionType.BLOCK_ORDER for action in event.actions)
    )
    if legacy_blocking_events:
        return RiskDecision(
            permitted=False,
            reason="; ".join(event.message for event in legacy_blocking_events),
            events=legacy_blocking_events,
        )
    if spec is None or not spec.enabled:
        return _blocked(
            rule_id="risk.spec.missing",
            symbol=symbol,
            message="strategy risk spec is missing or disabled",
            decision_trace_id=decision_trace_id,
            metrics=_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
        )
    events: list[RiskEvent] = []
    unsupported: list[str] = []
    for rule in spec.rules.get("order", []):
        if not isinstance(rule, Mapping) or rule.get("enabled") is False:
            continue
        rule_type = str(rule.get("type") or rule.get("ruleType") or rule.get("rule_id") or rule.get("ruleId") or "").strip()
        params = dict(rule.get("params") or rule.get("config") or {}) if isinstance(rule.get("params") or rule.get("config"), Mapping) else {}
        rule_id = str(rule.get("ruleId") or rule.get("rule_id") or rule_type or "risk.order.rule").strip()
        if rule_type == "max_order_quantity":
            max_quantity = _float_param(params, "maxQuantity", "max_quantity", "value")
            if max_quantity is not None and quantity > max_quantity:
                events.append(
                    _event(
                        rule_id=rule_id,
                        symbol=symbol,
                        message=f"order quantity {quantity:g} exceeds max {max_quantity:g}",
                        level=RiskEventLevel.CRITICAL,
                        decision_trace_id=decision_trace_id,
                        metrics={
                            **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
                            "quantity": quantity,
                            "maxQuantity": max_quantity,
                            "side": side.value,
                        },
                    )
                )
        elif rule_type == "max_risk_per_trade":
            max_risk = _float_param(
                params,
                "maxRiskPerTrade",
                "max_risk_per_trade",
                "maxRisk",
                "value",
            )
            estimated_risk = _estimate_order_risk(
                record=record,
                symbol=symbol,
                quantity=quantity,
                entry_price=entry_price,
                stop_price=stop_price,
                atr=atr,
                params=params,
            )
            if max_risk is not None and estimated_risk is not None and estimated_risk > max_risk:
                events.append(
                    _event(
                        rule_id=rule_id,
                        symbol=symbol,
                        message=f"estimated order risk {estimated_risk:g} exceeds max {max_risk:g}",
                        level=RiskEventLevel.CRITICAL,
                        decision_trace_id=decision_trace_id,
                        metrics={
                            **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
                            "estimatedRisk": estimated_risk,
                            "maxRiskPerTrade": max_risk,
                            "quantity": quantity,
                            "entryPrice": entry_price,
                            "stopPrice": stop_price,
                            "atr": atr,
                            "side": side.value,
                        },
                    )
                )
            elif max_risk is not None and estimated_risk is None:
                events.append(
                    _event(
                        rule_id=rule_id,
                        symbol=symbol,
                        message="max risk per trade could not be evaluated: missing stop distance inputs",
                        level=RiskEventLevel.WARNING,
                        decision_trace_id=decision_trace_id,
                        metrics={
                            **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
                            "maxRiskPerTrade": max_risk,
                            "quantity": quantity,
                            "entryPrice": entry_price,
                            "stopPrice": stop_price,
                            "atr": atr,
                            "side": side.value,
                        },
                    )
                )
        elif rule_type == "max_notional":
            max_notional = _float_param(params, "maxNotional", "max_notional", "value")
            notional = abs(quantity * entry_price) if entry_price is not None else None
            if max_notional is not None and notional is not None and notional > max_notional:
                events.append(
                    _event(
                        rule_id=rule_id,
                        symbol=symbol,
                        message=f"order notional {notional:g} exceeds max {max_notional:g}",
                        level=RiskEventLevel.CRITICAL,
                        decision_trace_id=decision_trace_id,
                        metrics={
                            **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
                            "notional": notional,
                            "maxNotional": max_notional,
                            "quantity": quantity,
                            "entryPrice": entry_price,
                            "side": side.value,
                        },
                    )
                )
        elif rule_type == "cooldown_after_order":
            # Strategy Spec service enforces entry cooldown before invoking final
            # order risk. The Risk runtime must recognize the rule so strict
            # fallback policies do not reject a spec whose cooldown did not hit.
            continue
        elif rule_type:
            unsupported.append(rule_id)
    if unsupported and str(spec.fallback_policy.get("whenRuleUnsupported") or "") == "reject_spec":
        events.append(
            _event(
                rule_id="risk.spec.unsupported_rule",
                symbol=symbol,
                message=f"unsupported strategy risk rules: {', '.join(unsupported)}",
                level=RiskEventLevel.CRITICAL,
                decision_trace_id=decision_trace_id,
                metrics={
                    **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
                    "unsupportedRules": ",".join(unsupported),
                },
            )
        )
    if events:
        return RiskDecision(
            permitted=False,
            reason="; ".join(event.message for event in events),
            events=tuple(events),
        )
    audit_events = tuple(
        _event(
            rule_id="risk.spec.shadowed_asset_rules",
            symbol=symbol,
            message="strategy risk spec shadowed legacy asset rules",
            level=RiskEventLevel.INFO,
            decision_trace_id=decision_trace_id,
            metrics={
                **_runtime_metrics(record, shadowed_asset_rules=len(legacy_events)),
            },
        )
        for _ in [0]
        if legacy_events and spec.fallback_policy.get("emitAuditEvent") is True
    )
    return RiskDecision(permitted=True, events=audit_events)


def evaluate_exit_v2(
    *,
    record: SpecRuntimeRecord,
    symbol: str,
    quantity: float,
    avg_cost: float,
    market_price: float,
    atr: float | None = None,
    side: str | None = None,
    decision_trace_id: str | None = None,
    state_store: SpecEEStateStore | None = None,
    holding_bars: int | None = None,
    holding_seconds: int | None = None,
    signal_action: str | None = None,
    signal_side: str | None = None,
    local_symbol: str | None = None,
    contract_id: int | None = None,
) -> dict[str, Any]:
    ee_spec = record.exit_engine_spec
    if ee_spec is None or not ee_spec.enabled:
        return {
            "permitted": False,
            "reason": "strategy exit engine spec is missing or disabled",
            "decisionTraceId": decision_trace_id,
            "workflowId": record.workflow_id,
            "strategyId": record.strategy_id,
            "specHash": record.spec_hash,
        }
    if ee_spec.strategy_ee_spec is None:
        fallback = str(ee_spec.fallback_policy.get("whenStrategyEEMissing") or "")
        if fallback != "use_legacy_asset_ee" or ee_spec.legacy_asset_ee_spec is None:
            return {
                "permitted": False,
                "reason": "strategy exit engine spec is missing or disabled",
                "decisionTraceId": decision_trace_id,
                "workflowId": record.workflow_id,
                "strategyId": record.strategy_id,
                "specHash": record.spec_hash,
            }
        context = EEContext(
            position=EEPosition(
                symbol=symbol,
                side="long" if str(side or ("long" if quantity >= 0 else "short")).lower() != "short" else "short",
                quantity=abs(float(quantity)),
                entryPrice=float(avg_cost),
                currentPrice=float(market_price),
            )
        )
        snapshot_signal_action, snapshot_signal_side = ee_signal_context_from_action(signal_action, signal_side)
        decision = evaluate_ee(
            ee_spec,
            context,
            EEMarketSnapshot(
                price=float(market_price),
                atr=atr,
                signalAction=snapshot_signal_action,
                signalSide=snapshot_signal_side,
            ),
        )
        payload = decision.model_dump(by_alias=True, mode="json")
        payload.update(
            {
                "permitted": True,
                "decisionTraceId": decision_trace_id,
                "workflowId": record.workflow_id,
                "strategyId": record.strategy_id,
                "specHash": record.spec_hash,
            }
        )
        payload["source"] = {
            **dict(payload.get("source") or {}),
            "layer": "none",
            "ruleId": "legacy_asset_ee",
            "priority": 0,
        }
        payload["explanation"] = {
            **dict(payload.get("explanation") or {}),
            "fallbackUsed": True,
            "fallbackPolicy": fallback,
            "legacyAssetEESpec": ee_spec.legacy_asset_ee_spec.model_dump(by_alias=True, mode="json"),
        }
        return payload
    context = (
        state_store.get_or_create(
            record=record,
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=side,
            local_symbol=local_symbol,
            contract_id=contract_id,
        )
        if state_store is not None
        else EEContext(
            position=EEPosition(
                symbol=symbol,
                side="long" if str(side or ("long" if quantity >= 0 else "short")).lower() != "short" else "short",
                quantity=abs(float(quantity)),
                entryPrice=float(avg_cost),
            )
        )
    )
    if context.state == "NEW" and holding_bars == 0 and holding_seconds is None:
        context.state_metrics = EEStateMetrics()
    if (
        state_store is not None
        and holding_seconds is not None
        and context.state_metrics.holding_seconds > max(0, int(holding_seconds))
    ):
        context = state_store.replace(
            record=record,
            symbol=symbol,
            quantity=quantity,
            avg_cost=avg_cost,
            side=side,
            local_symbol=local_symbol,
            contract_id=contract_id,
        )
    if holding_bars is not None:
        context.state_metrics.holding_bars = max(0, int(holding_bars))
        if holding_bars == 0 and holding_seconds is None:
            context.state_metrics.holding_seconds = 0
    if holding_seconds is not None:
        context.state_metrics.holding_seconds = max(0, int(holding_seconds))
    snapshot_signal_action, snapshot_signal_side = ee_signal_context_from_action(signal_action, signal_side)
    decision = evaluate_ee(
        ee_spec,
        context,
        EEMarketSnapshot(
            price=float(market_price),
            atr=atr,
            signalAction=snapshot_signal_action,
            signalSide=snapshot_signal_side,
        ),
    )
    payload = decision.model_dump(by_alias=True, mode="json")
    payload.update(
        {
            "permitted": True,
            "decisionTraceId": decision_trace_id,
            "workflowId": record.workflow_id,
            "strategyId": record.strategy_id,
            "specHash": record.spec_hash,
        }
    )
    return payload


def _blocked(
    *,
    rule_id: str,
    symbol: str,
    message: str,
    decision_trace_id: str | None,
    metrics: Mapping[str, Any],
) -> RiskDecision:
    event = _event(
        rule_id=rule_id,
        symbol=symbol,
        message=message,
        level=RiskEventLevel.CRITICAL,
        decision_trace_id=decision_trace_id,
        metrics=metrics,
    )
    return RiskDecision(permitted=False, reason=message, events=(event,))


def _event(
    *,
    rule_id: str,
    symbol: str,
    message: str,
    level: RiskEventLevel,
    decision_trace_id: str | None,
    metrics: Mapping[str, Any],
) -> RiskEvent:
    return RiskEvent(
        rule_id=rule_id,
        symbol=symbol,
        message=message,
        level=level,
        created_at=datetime.now(timezone.utc),
        metrics={**dict(metrics), "decisionTraceId": decision_trace_id},
        actions=(
            RiskAction(
                action=RiskActionType.BLOCK_ORDER if level == RiskEventLevel.CRITICAL else RiskActionType.ALERT,
                symbol=symbol,
                description=message,
            ),
        ),
    )


def _float_param(params: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = params.get(key)
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return None


def _estimate_order_risk(
    *,
    record: SpecRuntimeRecord,
    symbol: str,
    quantity: float,
    entry_price: float | None,
    stop_price: float | None,
    atr: float | None,
    params: Mapping[str, Any],
) -> float | None:
    point_value = _float_param(params, "pointValue", "point_value", "contractMultiplier")
    if point_value is None:
        point_value = _default_point_value(symbol)
    stop_distance = _float_param(params, "stopDistancePoints", "stop_distance_points", "stopPoints")
    if stop_distance is None and entry_price is not None and stop_price is not None:
        stop_distance = abs(float(entry_price) - float(stop_price))
    if stop_distance is None and atr is not None:
        atr_multiple = _risk_stop_atr_multiple(record)
        if atr_multiple is not None:
            stop_distance = float(atr) * atr_multiple
    if stop_distance is None or stop_distance <= 0 or point_value is None or point_value <= 0:
        return None
    return abs(float(quantity)) * float(stop_distance) * float(point_value)


def _risk_stop_atr_multiple(record: SpecRuntimeRecord) -> float | None:
    ee_spec = record.exit_engine_spec
    strategy_ee = ee_spec.strategy_ee_spec if ee_spec is not None else None
    if strategy_ee is None:
        return None
    for rule in strategy_ee.layers.risk:
        if not rule.enabled:
            continue
        params = dict(rule.params or {})
        rule_id = str(rule.rule_id or "")
        rule_type = str(rule.type or "")
        if rule_id == "hard_stop.atr_multiple" or rule_type in {"hardStop", "hard_stop"}:
            mode = str(params.get("mode") or "").strip()
            unit = str(params.get("unit") or "").strip()
            value = _float_param(params, "value", "atrMultiple", "atr_multiple")
            if value is not None and (mode == "atr_multiple" or unit == "atr" or rule_id == "hard_stop.atr_multiple"):
                return value
    return None


def _default_point_value(symbol: str) -> float | None:
    root = "".join(ch for ch in str(symbol or "").upper() if ch.isalpha())
    return {
        "MNQ": 2.0,
        "NQ": 20.0,
        "MES": 5.0,
        "ES": 50.0,
        "M2K": 5.0,
        "RTY": 50.0,
        "MYM": 0.5,
        "YM": 5.0,
    }.get(root)


def _runtime_metrics(record: SpecRuntimeRecord, *, shadowed_asset_rules: int) -> dict[str, Any]:
    return {
        "workflowId": record.workflow_id,
        "strategyId": record.strategy_id,
        "specHash": record.spec_hash,
        "shadowedAssetRules": shadowed_asset_rules,
        "sourcePackageKey": record.source_package_key,
    }
